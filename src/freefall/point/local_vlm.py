"""Stateless local VLM coordinate grounder (Holo2-4B / OpenAI-compatible HTTP).

Sends a single screenshot frame and a single target description to a local
OpenAI-compatible `/v1/chat/completions` endpoint, parses normalized 0..1000
coordinates, maps them into active-frame pixel space, and dispatches a gated
Freefall mouse command (`click X Y`, `double X Y`, or `click X Y right`).

Multi-monitor note: dispatched commands stay in active-frame pixel coordinates
because the Rust client applies `monitor_rect` once. `PointResult.global_xy`
records the translated global desktop coordinates for telemetry and debugging.
"""

from __future__ import annotations

import asyncio
import base64
import json
import math
import re
import time
from collections.abc import Awaitable, Callable
from io import BytesIO
from typing import Any
from urllib.parse import urlsplit

import httpx
from PIL import Image, UnidentifiedImageError

from ..brain import zoom_grounding
from ..config import _is_loopback
from .dexter import PointerError, PointResult

DEFAULT_LOCAL_GROUNDER_URL = "http://127.0.0.1:8089/v1/chat/completions"
DEFAULT_LOCAL_GROUNDER_TIMEOUT_S = 4.0
DEFAULT_LOCAL_GROUNDER_MODEL = "holo2-4b"
DEFAULT_LOCAL_GROUNDER_MAX_WIDTH = 1280
DEFAULT_LOCAL_GROUNDER_JPEG_QUALITY = 85


def prepare_grounder_jpeg(
    jpeg: bytes,
    *,
    max_width: int = DEFAULT_LOCAL_GROUNDER_MAX_WIDTH,
    quality: int = DEFAULT_LOCAL_GROUNDER_JPEG_QUALITY,
) -> bytes:
    """Downscale wide screenshots proportionally for faster, cooler local VLM inference.

    Uses Pillow LANCZOS resampling (never ImageMath). Returns the original bytes
    when max_width <= 0, the image already fits, or decoding fails.
    """
    if not jpeg or max_width <= 0:
        return jpeg
    try:
        with Image.open(BytesIO(jpeg)) as img:
            w, h = img.size
            if w <= max_width or w <= 0 or h <= 0:
                return jpeg
            new_h = max(1, int(round(h * max_width / w)))
            resized = img.convert("RGB").resize((max_width, new_h), Image.Resampling.LANCZOS)
            buf = BytesIO()
            resized.save(buf, format="JPEG", quality=int(quality))
            return buf.getvalue()
    except (UnidentifiedImageError, OSError, ValueError):
        return jpeg


_SYSTEM_PROMPT = (
    "You are a UI coordinate grounder. Return the center of the target element "
    'in normalized coordinates from 0 to 1000 as JSON: {"x": X, "y": Y}. '
    "Reply with JSON only."
)

_FENCE_RE = re.compile(r"```(?:json)?\s*(.*?)\s*```", re.DOTALL | re.IGNORECASE)
_JSON_OBJ_RE = re.compile(r"\{[^{}]*(?:\{[^{}]*\}[^{}]*)*\}")
_POINT_TAG_RE = re.compile(r"<point\b([^>]*)/?>", re.IGNORECASE)
_ATTR_RE = re.compile(r"""\b([xy])\s*=\s*["']?([^"'\s/>]+)["']?""", re.IGNORECASE)
_CALL_RE = re.compile(
    r"\b(?:click|double_click|right_click|double|point)\s*\(\s*([^,)]+)\s*,\s*([^)]+)\s*\)",
    re.IGNORECASE,
)
_BRACKET_PAIR_RE = re.compile(r"\[\s*([^\[\]]+?)\s*\]")
_PAREN_PAIR_RE = re.compile(r"\(\s*([^()]+?)\s*\)")

_DOUBLE_RE = re.compile(r"\b(?:double[\s_-]*click|doble\s+cli[ck])\b", re.IGNORECASE)
_RIGHT_RE = re.compile(r"\b(?:right[\s_-]*click|cli[ck]\s+derecho|bot[oó]n\s+derecho)\b", re.IGNORECASE)


def check_local_vlm_url(url: str, *, allow_remote_http: bool = False) -> str:
    """Validate a local VLM endpoint URL without echoing secrets or credentials."""
    if not isinstance(url, str) or not url.strip():
        raise PointerError("local grounder url must not be empty")
    raw = url.strip()
    try:
        parts = urlsplit(raw)
        host = parts.hostname
        _ = parts.port  # raises ValueError on malformed port
    except ValueError:
        raise PointerError("local grounder url is not a valid URL") from None
    # why: check credentials before scheme/host errors so userinfo never leaks.
    prefix = raw.split("?", 1)[0].split("#", 1)[0]
    authority = prefix.split("://", 1)[-1].split("/", 1)[0]
    if parts.username is not None or parts.password is not None or "@" in parts.netloc or "@" in authority:
        raise PointerError("local grounder url must not contain credentials")
    if parts.scheme not in ("http", "https") or not host:
        raise PointerError("local grounder url must be an http:// or https:// URL with a hostname")
    if parts.scheme == "http" and not _is_loopback(host) and not allow_remote_http:
        raise PointerError(
            "local grounder url uses cleartext http:// to a non-loopback host; "
            "use loopback, https://, or set allow_remote_http=True"
        )
    return raw


def _valid_norm_number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    num = float(value)
    if not math.isfinite(num) or num < 0.0 or num > 1000.0:
        return None
    return num


def _parse_norm_token(token: str) -> float | None:
    stripped = token.strip()
    if not stripped:
        return None
    lowered = stripped.lower()
    if lowered in ("true", "false", "nan", "inf", "+inf", "-inf", "infinity", "+infinity", "-infinity"):
        return None
    try:
        num = float(stripped)
    except ValueError:
        return None
    if not math.isfinite(num) or num < 0.0 or num > 1000.0:
        return None
    return num


def _reject_json_constant(token: str) -> None:
    raise ValueError(f"non-finite JSON constant: {token}")


def _to_pixel(x: float, y: float, width: int, height: int) -> tuple[int, int]:
    px = max(0, min(width - 1, int(round(x * width / 1000.0))))
    py = max(0, min(height - 1, int(round(y * height / 1000.0))))
    return (px, py)


def _coords_from_json_obj(obj: Any) -> tuple[float, float] | None:
    if not isinstance(obj, dict):
        return None
    if "x" in obj and "y" in obj:
        x = _valid_norm_number(obj["x"])
        y = _valid_norm_number(obj["y"])
        return (x, y) if x is not None and y is not None else None
    for key in ("point", "coordinates"):
        if key not in obj:
            continue
        val = obj[key]
        if isinstance(val, list) and len(val) == 2:
            x = _valid_norm_number(val[0])
            y = _valid_norm_number(val[1])
            return (x, y) if x is not None and y is not None else None
        if isinstance(val, dict) and "x" in val and "y" in val:
            x = _valid_norm_number(val["x"])
            y = _valid_norm_number(val["y"])
            return (x, y) if x is not None and y is not None else None
        return None
    return None


def _has_coord_key(obj: Any) -> bool:
    return isinstance(obj, dict) and (("x" in obj and "y" in obj) or "point" in obj or "coordinates" in obj)


def _parse_pair_text(inner: str) -> tuple[float, float] | None:
    parts = [p.strip() for p in inner.split(",")]
    if len(parts) != 2:
        return None
    x = _parse_norm_token(parts[0])
    y = _parse_norm_token(parts[1])
    return (x, y) if x is not None and y is not None else None


def _parse_candidate(text: str) -> tuple[float, float] | None:
    stripped = text.strip()
    if not stripped:
        return None

    # 1. Full JSON or embedded JSON object.
    try:
        whole = json.loads(stripped, parse_constant=_reject_json_constant)
    except ValueError:
        whole = None
    if whole is not None:
        if _has_coord_key(whole):
            return _coords_from_json_obj(whole)
        if isinstance(whole, list) and len(whole) == 2:
            x = _valid_norm_number(whole[0])
            y = _valid_norm_number(whole[1])
            return (x, y) if x is not None and y is not None else None
        return None

    for match in _JSON_OBJ_RE.finditer(stripped):
        raw_obj = match.group(0)
        try:
            obj = json.loads(raw_obj, parse_constant=_reject_json_constant)
        except ValueError:
            # why: avoid falling through to bracket regex when JSON contains NaN/Infinity.
            if any(k in raw_obj for k in ('"x"', '"y"', '"point"', '"coordinates"')):
                return None
            continue
        if _has_coord_key(obj):
            return _coords_from_json_obj(obj)

    # 2. XML-like <point x="500" y="250"> tag.
    tag_match = _POINT_TAG_RE.search(stripped)
    if tag_match:
        attrs = {k.lower(): v for k, v in _ATTR_RE.findall(tag_match.group(1))}
        if "x" not in attrs or "y" not in attrs:
            return None
        x = _parse_norm_token(attrs["x"])
        y = _parse_norm_token(attrs["y"])
        return (x, y) if x is not None and y is not None else None

    # 3. Function-call syntax such as click(500, 250).
    call_match = _CALL_RE.search(stripped)
    if call_match:
        x = _parse_norm_token(call_match.group(1))
        y = _parse_norm_token(call_match.group(2))
        return (x, y) if x is not None and y is not None else None

    # 4. Bracketed pair [500, 250].
    for bracket_match in _BRACKET_PAIR_RE.finditer(stripped):
        inner = bracket_match.group(1)
        if "," in inner:
            return _parse_pair_text(inner)

    # 5. Parenthesized pair (500, 250).
    for paren_match in _PAREN_PAIR_RE.finditer(stripped):
        inner = paren_match.group(1)
        if "," in inner:
            return _parse_pair_text(inner)

    return None


def parse_holo2_coords(text: str, width: int, height: int) -> tuple[int, int] | None:
    """Parse normalized 0..1000 Holo2/Qwen-VL coordinates into active-frame pixels."""
    if not isinstance(text, str) or not text.strip():
        return None
    if isinstance(width, bool) or isinstance(height, bool) or width <= 0 or height <= 0:
        return None

    fences = [m.group(1) for m in _FENCE_RE.finditer(text)]
    for block in fences:
        parsed = _parse_candidate(block)
        if parsed is not None:
            return _to_pixel(parsed[0], parsed[1], width, height)
    if fences:
        # why: if a code fence was present and invalid, only fall back when non-fence text exists.
        outside = _FENCE_RE.sub("", text).strip()
        if not outside:
            return None
        parsed = _parse_candidate(outside)
        return _to_pixel(parsed[0], parsed[1], width, height) if parsed is not None else None

    parsed = _parse_candidate(text)
    if parsed is None:
        return None
    return _to_pixel(parsed[0], parsed[1], width, height)


def apply_monitor_offset(
    px: int,
    py: int,
    monitor_rect: list[int] | tuple[int, ...] | None,
    frame_size: tuple[int, int],
) -> tuple[int, int]:
    """Translate active-frame pixels to global desktop pixels for multi-monitor telemetry."""
    if not monitor_rect or len(monitor_rect) != 4:
        return (px, py)
    if not frame_size or len(frame_size) != 2:
        return (px, py)
    fw, fh = frame_size
    mx, my, mw, mh = monitor_rect
    if (
        isinstance(fw, bool)
        or isinstance(fh, bool)
        or fw <= 0
        or fh <= 0
        or any(isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) for v in (mx, my, mw, mh))
        or mw <= 0
        or mh <= 0
    ):
        return (px, py)
    return (int(round(mx + px * mw / fw)), int(round(my + py * mh / fh)))


def _infer_verb(instruction: str) -> str:
    if _DOUBLE_RE.search(instruction):
        return "double"
    if _RIGHT_RE.search(instruction):
        return "right"
    return "click"


def _format_line(verb: str, px: int, py: int) -> str:
    if verb == "double":
        return f"double {px} {py}"
    if verb == "right":
        return f"click {px} {py} right"
    return f"click {px} {py}"


def _extract_content(data: Any) -> str | None:
    if not isinstance(data, dict):
        return None
    choices = data.get("choices")
    if not isinstance(choices, list) or not choices:
        return None
    first = choices[0]
    if not isinstance(first, dict):
        return None
    message = first.get("message")
    if not isinstance(message, dict):
        return None
    content = message.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = [item["text"] for item in content if isinstance(item, dict) and isinstance(item.get("text"), str)]
        return "".join(parts) if parts else None
    return None


class LocalVLMGrounder:
    """Stateless pointer lane backed by a local Holo2-4B OpenAI-compatible endpoint."""

    name = "local_vlm"

    def __init__(
        self,
        url: str = DEFAULT_LOCAL_GROUNDER_URL,
        *,
        model: str = DEFAULT_LOCAL_GROUNDER_MODEL,
        timeout_s: float = DEFAULT_LOCAL_GROUNDER_TIMEOUT_S,
        max_width: int = DEFAULT_LOCAL_GROUNDER_MAX_WIDTH,
        guard: Callable[[bytes], None] | None = None,
        post_fn: Callable[[str, dict[str, Any], dict[str, str]], Awaitable[Any]] | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        zoom_refine: bool = True,
        allow_remote_http: bool = False,
        api_key: str | None = None,
    ) -> None:
        self.url = check_local_vlm_url(url, allow_remote_http=allow_remote_http)
        if isinstance(timeout_s, bool) or not math.isfinite(timeout_s) or timeout_s <= 0:
            raise PointerError(f"local grounder timeout_s must be greater than 0, got {timeout_s!r}")
        if isinstance(max_width, bool) or not isinstance(max_width, int) or max_width <= 0:
            raise PointerError(f"local grounder max_width must be greater than 0, got {max_width!r}")
        self.model = model
        self.timeout_s = float(timeout_s)
        self.max_width = max_width
        self.guard = guard
        self._post_fn = post_fn
        self._transport = transport
        self.zoom_refine = zoom_refine
        self._api_key = api_key

    def _build_payload(self, instruction: str, jpeg: bytes, *, zoomed: bool = False) -> dict[str, Any]:
        b64 = base64.b64encode(jpeg).decode("ascii")
        user_text = (
            f"Locate the exact target inside this 2x zoomed crop for: {instruction}"
            if zoomed
            else f"Locate the target element for: {instruction}"
        )
        return {
            "model": self.model,
            "messages": [
                {"role": "system", "content": _SYSTEM_PROMPT},
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": user_text},
                        {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}},
                    ],
                },
            ],
            "temperature": 0.0,
            "max_tokens": 64,
            "stream": False,
        }

    async def _query(
        self,
        instruction: str,
        jpeg: bytes,
        width: int,
        height: int,
        *,
        zoomed: bool = False,
    ) -> tuple[tuple[int, int] | None, str | None, str | None, str, float]:
        payload = self._build_payload(instruction, jpeg, zoomed=zoomed)
        headers = {"Content-Type": "application/json"}
        if self._api_key:
            headers["Authorization"] = f"Bearer {self._api_key}"
        t0 = time.perf_counter()
        try:
            async with asyncio.timeout(self.timeout_s):
                if self._post_fn is not None:
                    raw = await self._post_fn(self.url, payload, headers)
                    if isinstance(raw, httpx.Response):
                        raw.raise_for_status()
                        data = raw.json()
                    else:
                        data = raw
                else:
                    # why: bypass system proxies on loopback so local screenshots never leave the host.
                    trust_env = not _is_loopback(urlsplit(self.url).hostname)
                    async with httpx.AsyncClient(
                        trust_env=trust_env,
                        follow_redirects=False,
                        timeout=httpx.Timeout(self.timeout_s),
                        transport=self._transport,
                    ) as client:
                        resp = await client.post(self.url, json=payload, headers=headers)
                        resp.raise_for_status()
                        data = resp.json()
        except (TimeoutError, httpx.TimeoutException):
            ms = (time.perf_counter() - t0) * 1000.0
            return None, "timeout", "timeout", "grounder request timed out", ms
        except httpx.HTTPStatusError as exc:
            ms = (time.perf_counter() - t0) * 1000.0
            return None, "error", "server_error", f"HTTP {exc.response.status_code}", ms
        except (httpx.ConnectError, ConnectionError, OSError) as exc:
            ms = (time.perf_counter() - t0) * 1000.0
            return None, "error", "connection_error", type(exc).__name__, ms
        except httpx.HTTPError as exc:
            ms = (time.perf_counter() - t0) * 1000.0
            return None, "error", "server_error", type(exc).__name__, ms
        except ValueError:
            ms = (time.perf_counter() - t0) * 1000.0
            return None, "error", "invalid_response", "invalid JSON response", ms

        ms = (time.perf_counter() - t0) * 1000.0
        content = _extract_content(data)
        if content is None:
            return None, "error", "invalid_response", "missing choices content", ms
        coords = parse_holo2_coords(content, width, height)
        if coords is None:
            return None, "impossible", "parse_error", "unparseable coordinates", ms
        return coords, None, None, "", ms

    async def point(
        self,
        instruction: str,
        *,
        frames,
        dispatch: Callable[[str], Awaitable[bool]],
        should_stop: Callable[[], bool] = lambda: False,
        stop_after_press: bool = False,
    ) -> PointResult:
        if not instruction or not instruction.strip():
            return PointResult(
                status="error", detail="empty instruction", target=instruction, fallback_reason="invalid_instruction"
            )
        if should_stop():
            return PointResult(status="stopped", detail="interrupted", target=instruction)

        frame = frames.newest()
        if frame is None or not getattr(frame, "jpeg", b""):
            return PointResult(status="error", detail="no frame", target=instruction, fallback_reason="no_frame")

        fw, fh = frame.width, frame.height
        if fw <= 0 or fh <= 0:
            return PointResult(
                status="error", detail="invalid frame size", target=instruction, fallback_reason="no_frame"
            )

        if self.guard is not None:
            try:
                self.guard(frame.jpeg)
            except Exception as exc:
                return PointResult(
                    status="error",
                    detail=f"frame guard: {exc}",
                    target=instruction,
                    fallback_reason="guard_blocked",
                )

        meta = frame.meta if isinstance(getattr(frame, "meta", None), dict) else {}
        monitor_rect = meta.get("monitor_rect")
        verb = _infer_verb(instruction)

        # why: send a 1280px frame by default to stay under 4s cold on 8 GB Vulkan GPUs
        # while mapping Holo2's 0..1000 reply directly back to full active-frame (fw, fh).
        query_jpeg = prepare_grounder_jpeg(frame.jpeg, max_width=self.max_width)
        t_start = time.perf_counter()
        coords, err_status, fallback_reason, detail, grounder_ms = await self._query(
            instruction,
            query_jpeg,
            fw,
            fh,
            zoomed=False,
        )
        if coords is None:
            return PointResult(
                status=err_status or "error",
                detail=detail,
                inference_ms=[grounder_ms],
                grounder_ms=grounder_ms,
                target=instruction,
                fallback_reason=fallback_reason,
            )

        px, py = coords
        global_xy = apply_monitor_offset(px, py, monitor_rect, (fw, fh))
        line = _format_line(verb, px, py)

        ok = await dispatch(line)
        first_press_ms = (time.perf_counter() - t_start) * 1000.0
        lines = [line]
        inference_ms = [grounder_ms]

        if not ok:
            return PointResult(
                status="stopped",
                detail="command not run",
                steps=1,
                inference_ms=inference_ms,
                lines=lines,
                first_press_ms=first_press_ms,
                grounder_ms=grounder_ms,
                resolved_xy=(px, py),
                global_xy=global_xy,
                target=instruction,
            )

        if stop_after_press:
            return PointResult(
                status="pressed",
                steps=1,
                inference_ms=inference_ms,
                lines=lines,
                first_press_ms=first_press_ms,
                grounder_ms=grounder_ms,
                resolved_xy=(px, py),
                global_xy=global_xy,
                target=instruction,
            )

        after_frame = frames.newest()
        after_meta = (
            after_frame.meta if after_frame is not None and isinstance(getattr(after_frame, "meta", None), dict) else {}
        )
        changed_rect = after_meta.get("changed_rect") if after_frame is not None else None

        should_zoom = self.zoom_refine and zoom_grounding.should_zoom_refine(
            verb=verb,
            changed_rect=changed_rect,
            low_confidence=False,
            attempts=0,
            stopped=should_stop(),
            has_frame=bool(frame.jpeg),
            is_pixel_action=True,
        )
        if should_zoom:
            crop = zoom_grounding.make_zoom_crop(frame.jpeg, (px, py), (fw, fh))
            if crop is not None:
                z_coords, _, z_fallback, _, z_ms = await self._query(
                    instruction,
                    crop.jpeg,
                    crop.zoom_size[0],
                    crop.zoom_size[1],
                    zoomed=True,
                )
                inference_ms.append(z_ms)
                total_ms = grounder_ms + z_ms
                if z_coords is None:
                    return PointResult(
                        status="done",
                        steps=1,
                        inference_ms=inference_ms,
                        lines=lines,
                        first_press_ms=first_press_ms,
                        grounder_ms=total_ms,
                        resolved_xy=(px, py),
                        global_xy=global_xy,
                        target=instruction,
                        fallback_reason=z_fallback,
                        zoom_refined=False,
                    )
                rx, ry = zoom_grounding.remap_zoom_point(z_coords[0], z_coords[1], crop, (fw, fh))
                refined_line = _format_line(verb, rx, ry)
                if should_stop():
                    return PointResult(
                        status="stopped",
                        detail="interrupted",
                        steps=1,
                        inference_ms=inference_ms,
                        lines=lines,
                        first_press_ms=first_press_ms,
                        grounder_ms=total_ms,
                        resolved_xy=(px, py),
                        global_xy=global_xy,
                        target=instruction,
                        zoom_refined=False,
                    )
                zoom_ok = await dispatch(refined_line)
                lines.append(refined_line)
                refined_global = apply_monitor_offset(rx, ry, monitor_rect, (fw, fh))
                return PointResult(
                    status="done" if zoom_ok else "stopped",
                    detail="" if zoom_ok else "command not run",
                    steps=2,
                    inference_ms=inference_ms,
                    lines=lines,
                    first_press_ms=first_press_ms,
                    grounder_ms=total_ms,
                    resolved_xy=(rx, ry) if zoom_ok else (px, py),
                    global_xy=refined_global if zoom_ok else global_xy,
                    target=instruction,
                    zoom_refined=True,
                )

        return PointResult(
            status="done",
            steps=1,
            inference_ms=inference_ms,
            lines=lines,
            first_press_ms=first_press_ms,
            grounder_ms=grounder_ms,
            resolved_xy=(px, py),
            global_xy=global_xy,
            target=instruction,
        )
