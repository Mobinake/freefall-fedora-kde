"""Bounded text-only turn history and conditional BEFORE crop helpers.

Keeps only the last K turns as alternating assistant/user text messages (never
images) and produces a small clamped JPEG crop of the previous frame around the
last spatial action only when the resulting screen change was small (< 3%).
"""

from __future__ import annotations

import math
import re
from collections import deque
from dataclasses import dataclass, field
from io import BytesIO
from typing import Iterator

from PIL import Image

from ..providers.base import Message
from ..types import Frame

SPATIAL_ACTION_VERBS = frozenset({"click", "double", "drag", "move", "scroll"})
BEFORE_CROP_AREA_THRESHOLD = 0.03
BEFORE_CROP_SIZE = 384
BEFORE_CROP_QUALITY = 65
BEFORE_CROP_LABEL = "BEFORE crop around last action"
NOW_IMAGE_LABEL = "Image 1 (NOW — use ONLY this image for coordinates)"
BEFORE_IMAGE_LABEL = f"Image 2 ({BEFORE_CROP_LABEL})"

_VERB_RE = re.compile(r"^\s*([A-Za-z_]+(?:\.[A-Za-z_]+)?)")


def _extract_verb(line: str) -> str:
    m = _VERB_RE.match(line)
    return m.group(1).lower() if m else ""


def changed_area_ratio(rect: object, width: int, height: int) -> float | None:
    """Return the fraction of frame pixels covered by `changed_rect`, or None if unknown."""
    if rect is None:
        return None
    if not isinstance(rect, list):
        return None
    if not rect:
        return 0.0
    if len(rect) != 4:
        return None
    if not all(isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) for v in rect):
        return None
    area = max(0.0, float(rect[2])) * max(0.0, float(rect[3]))
    total = max(1.0, float(width) * float(height))
    return min(1.0, area / total)


def format_turn_outcome(
    *,
    changed_rect: object = None,
    width: int = 0,
    height: int = 0,
    area_ratio: float | None = None,
    os_outcomes: list[str] | None = None,
    errors: list[str] | None = None,
) -> str:
    """Build a compact structured outcome string for one completed turn."""
    parts: list[str] = []
    if os_outcomes:
        parts.extend(os_outcomes)
    if errors:
        parts.extend(f"error={e}" for e in errors)
    ratio = area_ratio if area_ratio is not None else changed_area_ratio(changed_rect, width, height)
    if (
        isinstance(changed_rect, list)
        and len(changed_rect) == 4
        and all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in changed_rect)
    ):
        coords = ",".join(str(int(round(v))) for v in changed_rect)
        pct = f" ({(ratio or 0.0) * 100:.1f}%)" if ratio is not None else ""
        parts.append(f"changed_rect=[{coords}]{pct}")
    elif ratio is not None and ratio == 0.0:
        parts.append("no_change")
    elif not parts:
        parts.append("ok")
    return "; ".join(parts)


@dataclass
class TurnRecord:
    """Compact text-only summary of one planner turn."""

    turn: int
    actions: list[str]
    outcome: str
    last_spatial_xy: tuple[int, int] | None = None
    changed_area_ratio: float | None = None
    action_verbs: list[str] = field(default_factory=list)


class TurnHistory:
    """Rolling window of the last `maxlen` turns as alternating text messages."""

    def __init__(self, maxlen: int = 4) -> None:
        if maxlen < 0:
            raise ValueError(f"maxlen must be >= 0, got {maxlen}")
        self._entries: deque[TurnRecord] = deque(maxlen=maxlen)

    @property
    def maxlen(self) -> int | None:
        return self._entries.maxlen

    def append(self, record: TurnRecord) -> None:
        self._entries.append(record)

    def clear(self) -> None:
        self._entries.clear()

    def last(self) -> TurnRecord | None:
        return self._entries[-1] if self._entries else None

    def __len__(self) -> int:
        return len(self._entries)

    def __iter__(self) -> Iterator[TurnRecord]:
        return iter(self._entries)

    def to_messages(self) -> list[Message]:
        """Return alternating `[Message('assistant', ...), Message('user', ...)]` text pairs."""
        messages: list[Message] = []
        for entry in self._entries:
            assistant_text = "\n".join(entry.actions) if entry.actions else "(no actions)"
            user_text = f"[Turn {entry.turn} outcome] {entry.outcome}"
            messages.append(Message("assistant", assistant_text))
            messages.append(Message("user", user_text))
        return messages


def should_attach_before_crop(entry: TurnRecord | None) -> bool:
    """True only when `entry` ran a spatial action with valid (x, y) and `< 3%` change."""
    if entry is None:
        return False
    xy = entry.last_spatial_xy
    if not isinstance(xy, tuple) or len(xy) != 2:
        return False
    if not all(isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) for v in xy):
        return False
    ratio = entry.changed_area_ratio
    if ratio is None or not math.isfinite(ratio) or ratio >= BEFORE_CROP_AREA_THRESHOLD:
        return False
    verbs = [v.lower() for v in entry.action_verbs] if entry.action_verbs else [_extract_verb(a) for a in entry.actions]
    return any(v in SPATIAL_ACTION_VERBS for v in verbs)


def make_before_crop(
    prev_frame: Frame | None,
    xy: tuple[int, int] | None,
    size: int = BEFORE_CROP_SIZE,
    quality: int = BEFORE_CROP_QUALITY,
) -> Frame | None:
    """Crop a clamped `size x size` JPEG box centered around `(x, y)` from `prev_frame`."""
    if prev_frame is None or not prev_frame.jpeg or xy is None or size <= 0:
        return None
    if len(xy) != 2 or not all(
        isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) for v in xy
    ):
        return None
    try:
        with Image.open(BytesIO(prev_frame.jpeg)) as img:
            w, h = img.size
            if w <= 0 or h <= 0:
                return None
            cx, cy = int(round(xy[0])), int(round(xy[1]))
            half = size // 2
            if w <= size:
                left, right = 0, w
            else:
                left = max(0, min(cx - half, w - size))
                right = left + size
            if h <= size:
                top, bottom = 0, h
            else:
                top = max(0, min(cy - half, h - size))
                bottom = top + size
            if right <= left or bottom <= top:
                return None
            crop = img.crop((left, top, right, bottom))
            if crop.mode != "RGB":
                crop = crop.convert("RGB")
            buf = BytesIO()
            crop.save(buf, format="JPEG", quality=quality)
            jpeg = buf.getvalue()
            cw, ch = crop.size
    except Exception:
        # why: an unreadable previous JPEG must skip the optional BEFORE crop rather than abort the turn.
        return None
    return Frame(
        jpeg=jpeg,
        width=cw,
        height=ch,
        t=prev_frame.t,
        seq=prev_frame.seq,
        changed=False,
        label=BEFORE_CROP_LABEL,
        meta={"crop_box": [left, top, right, bottom], "source_seq": prev_frame.seq},
    )
