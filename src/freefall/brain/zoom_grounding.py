"""Coarse-to-Fine 2x pixel zoom grounding for missed or low-confidence clicks.

Operates purely on JPEG screenshots with Pillow so it works identically across
Qt, GTK, Electron, WebGL, and unknown windows with zero AT-SPI dependency.
Uses standard Pillow crop/resize APIs and asyncio.timeout only.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from io import BytesIO

from PIL import Image, UnidentifiedImageError

from ..providers.base import Message

ZOOM_ACTION_VERBS = frozenset({"click", "double"})
DEFAULT_CROP_SIZE = (640, 360)
DEFAULT_ZOOM_SCALE = 2.0
DEFAULT_JPEG_QUALITY = 85
MAX_ZOOM_REFINEMENTS = 1
ZOOM_QUERY_TIMEOUT_S = 10.0

ZOOM_SYSTEM_PROMPT = (
    "You are a precision UI target refiner. Look ONLY at the provided 2x zoomed screenshot crop "
    "and locate the exact center of the target UI control described by the task.\n"
    "Reply with EXACTLY ONE line:\n"
    "- click X Y\n"
    "- double X Y\n"
    "- none\n"
    "Use integer pixel coordinates in the zoomed crop image space (0 <= X < zoom_w, 0 <= Y < zoom_h). "
    "Reply with `none` if no clear clickable target is visible in the crop."
)

_ZOOM_CMD_RE = re.compile(
    r"^\s*(click|double)\s+(-?\d+(?:\.\d+)?)\s+(-?\d+(?:\.\d+)?)\s*$",
    re.IGNORECASE,
)
_ZOOM_NONE_RE = re.compile(r"^\s*none\s*$", re.IGNORECASE)


@dataclass(frozen=True)
class ZoomCrop:
    """2x zoomed JPEG crop and its deterministic mapping back to the full frame."""

    jpeg: bytes
    crop_rect: tuple[int, int, int, int]  # (x0, y0, cw, ch) in full-frame pixels
    zoom_size: tuple[int, int]  # (zw, zh) in zoomed image pixels
    scale: float = DEFAULT_ZOOM_SCALE


def make_zoom_crop(
    jpeg: bytes,
    target_xy: tuple[float, float],
    frame_size: tuple[int, int],
    *,
    crop_size: tuple[int, int] = DEFAULT_CROP_SIZE,
    scale: float = DEFAULT_ZOOM_SCALE,
    quality: int = DEFAULT_JPEG_QUALITY,
) -> ZoomCrop | None:
    """Extract a clamped centered crop around `target_xy` and upscale it by `scale`.

    Returns None when inputs are empty, corrupt, or degenerate.
    """
    if not jpeg or not isinstance(jpeg, (bytes, bytearray)):
        return None
    fw, fh = frame_size
    crop_w, crop_h = crop_size
    if fw <= 0 or fh <= 0 or crop_w <= 0 or crop_h <= 0:
        return None
    if not math.isfinite(scale) or scale <= 0:
        return None
    tx, ty = target_xy
    if not (math.isfinite(tx) and math.isfinite(ty)):
        return None

    try:
        with Image.open(BytesIO(jpeg)) as opened:
            img = opened.convert("RGB")
            img_w, img_h = img.size
            if img_w <= 0 or img_h <= 0:
                return None
            # why: clamp to decoded image bounds so Pillow crop never pads black borders.
            bound_w = min(fw, img_w)
            bound_h = min(fh, img_h)
            cw = max(1, min(crop_w, bound_w))
            ch = max(1, min(crop_h, bound_h))
            x0 = int(round(tx)) - cw // 2
            y0 = int(round(ty)) - ch // 2
            x0 = max(0, min(bound_w - cw, x0))
            y0 = max(0, min(bound_h - ch, y0))

            cropped = img.crop((x0, y0, x0 + cw, y0 + ch))
            zw = max(1, int(round(cw * scale)))
            zh = max(1, int(round(ch * scale)))
            if (zw, zh) != (cw, ch):
                zoomed = cropped.resize((zw, zh), Image.Resampling.LANCZOS)
            else:
                zoomed = cropped

            buf = BytesIO()
            zoomed.save(buf, format="JPEG", quality=int(quality))
    except (UnidentifiedImageError, OSError, ValueError):
        return None

    actual_scale = float(scale)
    return ZoomCrop(
        jpeg=buf.getvalue(),
        crop_rect=(x0, y0, cw, ch),
        zoom_size=(zw, zh),
        scale=actual_scale,
    )


def frame_to_zoom_point(
    fx: float,
    fy: float,
    crop: ZoomCrop,
) -> tuple[int, int]:
    """Map a full-frame coordinate `(fx, fy)` into zoomed crop pixel coordinates."""
    if not (math.isfinite(fx) and math.isfinite(fy)):
        raise ValueError("coordinates must be finite numbers")
    x0, y0, cw, ch = crop.crop_rect
    zw, zh = crop.zoom_size
    if cw <= 0 or ch <= 0 or zw <= 0 or zh <= 0:
        raise ValueError("crop dimensions must be positive")
    sx = zw / cw
    sy = zh / ch
    zx = int(round((float(fx) - x0) * sx))
    zy = int(round((float(fy) - y0) * sy))
    return (
        max(0, min(zw - 1, zx)),
        max(0, min(zh - 1, zy)),
    )


def remap_zoom_point(
    zx: float,
    zy: float,
    crop: ZoomCrop,
    frame_size: tuple[int, int],
) -> tuple[int, int]:
    """Deterministically remap zoomed crop coordinates back to clamped full-frame pixels."""
    if not (math.isfinite(zx) and math.isfinite(zy)):
        raise ValueError("zoom coordinates must be finite numbers")
    fw, fh = frame_size
    x0, y0, cw, ch = crop.crop_rect
    zw, zh = crop.zoom_size
    if fw <= 0 or fh <= 0:
        raise ValueError("frame_size must be positive")
    if cw <= 0 or ch <= 0 or zw <= 0 or zh <= 0:
        raise ValueError("crop dimensions must be positive")
    # why: derive effective scale from zw/cw and zh/ch to prevent rounding drift
    # and clamp within both the crop region and full-frame pixel bounds.
    sx = zw / cw
    sy = zh / ch
    min_x = max(0, x0)
    max_x = min(fw - 1, x0 + cw - 1)
    min_y = max(0, y0)
    max_y = min(fh - 1, y0 + ch - 1)
    fx = int(round(x0 + float(zx) / sx))
    fy = int(round(y0 + float(zy) / sy))
    return (
        max(min_x, min(max_x, fx)),
        max(min_y, min(max_y, fy)),
    )


def should_zoom_refine(
    *,
    verb: str,
    changed_rect: object,
    low_confidence: bool = False,
    attempts: int = 0,
    max_attempts: int = MAX_ZOOM_REFINEMENTS,
    stopped: bool = False,
    has_frame: bool = True,
    is_pixel_action: bool = True,
    error: str | None = None,
) -> bool:
    """Return True when a pixel click/double warrants a single zoom refinement pass.

    Explicitly ignores `changed_rect is None` unless `low_confidence=True`, so
    frames or test harnesses that omit change metadata never trigger extra calls.
    """
    if stopped or not has_frame or error is not None or not is_pixel_action:
        return False
    if verb.lower() not in ZOOM_ACTION_VERBS:
        return False
    if max_attempts <= 0 or attempts >= max_attempts:
        return False
    if low_confidence:
        return True
    return isinstance(changed_rect, list) and len(changed_rect) == 0


def build_zoom_messages(
    task: str,
    original_cmd: str,
    crop: ZoomCrop,
    attempt_xy_zoom: tuple[int, int],
) -> list[Message]:
    """Build a compact stateless prompt for one zoom refinement query."""
    zw, zh = crop.zoom_size
    ax, ay = attempt_xy_zoom
    user = (
        f"Task: {task}\n"
        f"Previous action had no visible effect: {original_cmd}\n"
        f"In this {zw}x{zh} zoomed crop (scale {crop.scale:g}x), the previous attempt was at ({ax}, {ay}).\n"
        f"Reply with `click X Y` or `double X Y` (0 <= X < {zw}, 0 <= Y < {zh}), or `none`."
    )
    return [Message("system", ZOOM_SYSTEM_PROMPT), Message("user", user)]


def parse_zoom_action(text: str, crop: ZoomCrop) -> tuple[str, int, int] | None:
    """Parse a single `click x y` or `double x y` reply inside zoomed image bounds."""
    if not text:
        return None
    zw, zh = crop.zoom_size
    if zw <= 0 or zh <= 0:
        return None
    for raw_line in text.splitlines():
        line = raw_line.strip().strip("`").strip()
        if not line:
            continue
        if _ZOOM_NONE_RE.match(line):
            return None
        match = _ZOOM_CMD_RE.match(line)
        if not match:
            continue
        verb = match.group(1).lower()
        x = float(match.group(2))
        y = float(match.group(3))
        if not (math.isfinite(x) and math.isfinite(y)):
            return None
        if x < 0 or y < 0 or x > zw or y > zh:
            return None
        zx = min(zw - 1, int(round(x)))
        zy = min(zh - 1, int(round(y)))
        return verb, zx, zy
    return None
