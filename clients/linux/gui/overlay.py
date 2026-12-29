"""Native Wayland (layer-shell-qt) & click-through visual overlay for Freefall."""

from __future__ import annotations

import math
import os
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from PySide6.QtCore import QObject, QPointF, QRectF, Qt, QTimer
from PySide6.QtGui import (
    QColor,
    QFont,
    QFontMetricsF,
    QGuiApplication,
    QPainter,
    QPainterPath,
    QPen,
    QPolygonF,
    QRegion,
    QScreen,
)
from PySide6.QtWidgets import QWidget

_LAYER_SHELL_PLUGIN_PATHS: tuple[str, ...] = (
    "/usr/lib64/qt6/plugins/wayland-shell-integration/liblayer-shell.so",
    "/usr/lib/x86_64-linux-gnu/qt6/plugins/wayland-shell-integration/liblayer-shell.so",
    "/usr/lib/qt6/plugins/wayland-shell-integration/liblayer-shell.so",
)

_LAYER_SHELL_QML_PATHS: tuple[str, ...] = (
    "/usr/lib64/qt6/qml/org/kde/layershell/libLayerShellQtQml.so",
    "/usr/lib/x86_64-linux-gnu/qt6/qml/org/kde/layershell/libLayerShellQtQml.so",
    "/usr/lib/qt6/qml/org/kde/layershell/libLayerShellQtQml.so",
)

_DEFAULT_COLOR = "#4285ff"
_DEFAULT_TTL_MS = 6000
_RIPPLE_DURATION_MS = 550

_NAMED_COLORS: dict[str, str] = {
    "red": "#ff4d5a",
    "orange": "#ff8c38",
    "yellow": "#ffd23f",
    "green": "#38c98b",
    "mint": "#4de3b6",
    "teal": "#2ec4c4",
    "cyan": "#3ad0ff",
    "blue": "#4285ff",
    "indigo": "#5f6cff",
    "purple": "#9d6cff",
    "pink": "#ff6bb5",
    "brown": "#b07d56",
    "gray": "#9aa3b2",
    "white": "#f3f4f7",
    "black": "#141720",
}


def is_layer_shell_available() -> bool:
    """Return True when layer-shell-qt plugin/QML and PySide6 QtQuick/QtQml are available."""
    try:
        import PySide6.QtQml  # noqa: F401, PLC0415
        import PySide6.QtQuick  # noqa: F401, PLC0415
    except ImportError:
        return False

    if any(Path(p).is_file() for p in _LAYER_SHELL_QML_PATHS):
        return True
    if any(Path(p).is_file() for p in _LAYER_SHELL_PLUGIN_PATHS):
        return True
    for raw_dir in os.environ.get("QML2_IMPORT_PATH", "").split(":"):
        if raw_dir and (Path(raw_dir) / "org" / "kde" / "layershell" / "qmldir").is_file():
            return True
    return False


def is_wayland_platform() -> bool:
    """Return True when the active Qt QPA platform is Wayland."""
    app = QGuiApplication.instance()
    if app is None:
        return False
    return str(QGuiApplication.platformName() or "").strip().lower().startswith("wayland")


def resolve_color(raw: str | None, *, default: str = _DEFAULT_COLOR, alpha: int = 235) -> QColor:
    """Resolve a Freefall draw color name or #RRGGBB[AA] hex string into a QColor."""
    if not raw:
        c = QColor(default)
        c.setAlpha(alpha)
        return c
    token = str(raw).strip().lower()
    if token in _NAMED_COLORS:
        c = QColor(_NAMED_COLORS[token])
        c.setAlpha(alpha)
        return c
    if token.startswith("#") and len(token) == 7:
        c = QColor(token)
        if c.isValid():
            c.setAlpha(alpha)
            return c
    if token.startswith("#") and len(token) == 9:
        # Freefall hex uses #RRGGBBAA whereas QColor expects #AARRGGBB.
        rrggbb = token[1:7]
        aa = token[7:9]
        c = QColor(f"#{aa}{rrggbb}")
        if c.isValid():
            return c
    c = QColor(default)
    c.setAlpha(alpha)
    return c


def logical_from_frame(
    x: float,
    y: float,
    w: float,
    h: float,
    frame_size: tuple[int, int] | list[int] | None,
    logical_size: tuple[float, float] | list[float] | None,
    dpr: float = 1.0,
    *,
    region: tuple[float, float, float, float] | list[float] | None = None,
    screen_origin: tuple[float, float] = (0.0, 0.0),
) -> tuple[float, float, float, float]:
    """Map frame pixel rect (x, y, w, h) into overlay-local logical coordinates.

    Handles Wayland fractional scaling (e.g. DPR 1.0, 1.25, 1.5) and downscaled
    screenshot frames (`--max-width`) consistently:
    - When `region` is provided, maps frame pixels into `region` logical space
      relative to `screen_origin`.
    - Otherwise, when `logical_size` is provided, scales directly from
      `frame_size` to `logical_size` (Qt logical coordinates already include DPR).
    - When `logical_size` is omitted, falls back to dividing frame pixels by `dpr`.
    """
    safe_dpr = max(0.25, float(dpr or 1.0))
    if frame_size and len(frame_size) >= 2:
        fw = max(1.0, float(frame_size[0]))
        fh = max(1.0, float(frame_size[1]))
    elif logical_size and len(logical_size) >= 2:
        fw = max(1.0, float(logical_size[0]) * safe_dpr)
        fh = max(1.0, float(logical_size[1]) * safe_dpr)
    else:
        return (float(x) / safe_dpr, float(y) / safe_dpr, float(w) / safe_dpr, float(h) / safe_dpr)

    if region and len(region) >= 4 and float(region[2]) > 0 and float(region[3]) > 0:
        ox, oy = float(screen_origin[0]), float(screen_origin[1])
        sx = float(region[2]) / fw
        sy = float(region[3]) / fh
        lx = (float(region[0]) - ox) + float(x) * sx
        ly = (float(region[1]) - oy) + float(y) * sy
        return (lx, ly, float(w) * sx, float(h) * sy)

    if logical_size and len(logical_size) >= 2 and float(logical_size[0]) > 0 and float(logical_size[1]) > 0:
        lw, lh = float(logical_size[0]), float(logical_size[1])
        sx = lw / fw
        sy = lh / fh
        return (float(x) * sx, float(y) * sy, float(w) * sx, float(h) * sy)

    return (float(x) / safe_dpr, float(y) / safe_dpr, float(w) / safe_dpr, float(h) / safe_dpr)


def logical_point_from_frame(
    x: float,
    y: float,
    frame_size: tuple[int, int] | list[int] | None,
    logical_size: tuple[float, float] | list[float] | None,
    dpr: float = 1.0,
    *,
    region: tuple[float, float, float, float] | list[float] | None = None,
    screen_origin: tuple[float, float] = (0.0, 0.0),
) -> tuple[float, float]:
    """Map a single frame pixel point (x, y) into overlay-local logical coordinates."""
    lx, ly, _, _ = logical_from_frame(
        x,
        y,
        0.0,
        0.0,
        frame_size,
        logical_size,
        dpr,
        region=region,
        screen_origin=screen_origin,
    )
    return lx, ly


def _now_ms() -> float:
    return time.monotonic() * 1000.0


def _shape_bounds_in_frame(item: DrawItem) -> tuple[float, float, float, float] | None:
    a = item.args
    verb = item.verb
    if verb in ("box", "highlight", "ellipse"):
        if all(k in a for k in ("x", "y", "w", "h")):
            return (float(a["x"]), float(a["y"]), float(a["w"]), float(a["h"]))
    elif verb == "circle":
        if all(k in a for k in ("x", "y", "r")):
            r = float(a["r"])
            return (float(a["x"]) - r, float(a["y"]) - r, r * 2.0, r * 2.0)
    elif verb in ("line", "arrow"):
        if all(k in a for k in ("x1", "y1", "x2", "y2")):
            x1, y1, x2, y2 = float(a["x1"]), float(a["y1"]), float(a["x2"]), float(a["y2"])
            return (min(x1, x2), min(y1, y2), max(1.0, abs(x2 - x1)), max(1.0, abs(y2 - y1)))
    elif verb == "stroke":
        pts = a.get("pts") or []
        if pts:
            xs = [float(p[0]) for p in pts]
            ys = [float(p[1]) for p in pts]
            return (min(xs), min(ys), max(1.0, max(xs) - min(xs)), max(1.0, max(ys) - min(ys)))
    elif verb in ("pen", "marker"):
        if "x" in a and "y" in a:
            cx, cy = float(a["x"]), float(a["y"])
            xs, ys = [cx], [cy]
            for dx, dy in a.get("moves") or []:
                cx += float(dx)
                cy += float(dy)
                xs.append(cx)
                ys.append(cy)
            return (min(xs), min(ys), max(1.0, max(xs) - min(xs)), max(1.0, max(ys) - min(ys)))
    elif verb in ("step", "label", "card", "text"):
        if "x" in a and "y" in a:
            return (float(a["x"]), float(a["y"]), 40.0, 24.0)
    return None


def _rects_intersect(a: tuple[float, float, float, float], b: tuple[float, float, float, float]) -> bool:
    return a[0] < b[0] + b[2] and a[0] + a[2] > b[0] and a[1] < b[1] + b[3] and a[1] + a[3] > b[1]


@dataclass
class DrawItem:
    """One active drawing primitive on the overlay."""

    item_id: str
    verb: str
    args: dict[str, Any]
    frame_size: tuple[int, int] | None = None
    region: tuple[float, float, float, float] | None = None
    color: str | None = None
    width: float = 3.0
    keep: bool = False
    created_ms: float = 0.0
    expires_ms: float | None = None


@dataclass
class ClickRipple:
    """Transient visual click feedback ring."""

    x: float
    y: float
    frame_size: tuple[int, int] | None = None
    region: tuple[float, float, float, float] | None = None
    created_ms: float = 0.0
    duration_ms: float = _RIPPLE_DURATION_MS


@dataclass
class AnswerBubble:
    """Progressive or final answer bubble displayed on the overlay."""

    text: str
    is_partial: bool = False
    x: float | None = None
    y: float | None = None
    frame_size: tuple[int, int] | None = None
    region: tuple[float, float, float, float] | None = None
    color: str | None = None
    created_ms: float = 0.0
    expires_ms: float | None = None


@dataclass
class OverlayState:
    """Pure state model shared by Wayland layer-shell and QWidget fallback renderers."""

    items: list[DrawItem] = field(default_factory=list)
    ripples: list[ClickRipple] = field(default_factory=list)
    answer_bubble: AnswerBubble | None = None
    _next_seq: int = 0

    def has_content(self) -> bool:
        return bool(self.items or self.ripples or self.answer_bubble is not None)

    def clear(self) -> None:
        self.items.clear()
        self.ripples.clear()
        self.answer_bubble = None

    def clear_strokes(self) -> None:
        self.items.clear()
        self.answer_bubble = None

    def erase(
        self,
        *,
        target_id: str | None = None,
        rect: tuple[float, float, float, float] | None = None,
    ) -> int:
        before = len(self.items)
        if target_id:
            self.items = [it for it in self.items if it.item_id != target_id]
        elif rect is not None:
            kept: list[DrawItem] = []
            for it in self.items:
                bounds = _shape_bounds_in_frame(it)
                if bounds is not None and _rects_intersect(bounds, rect):
                    continue
                kept.append(it)
            self.items = kept
        return before - len(self.items)

    def apply_draw(
        self,
        verb: str,
        args: dict[str, Any],
        *,
        frame_size: tuple[int, int] | list[int] | None = None,
        region: tuple[float, float, float, float] | list[float] | None = None,
        element: dict[str, Any] | None = None,
        now_ms: float | None = None,
    ) -> None:
        now = _now_ms() if now_ms is None else float(now_ms)
        v = str(verb or "").strip().lower()
        merged_args = dict(args or {})

        fsize = (int(frame_size[0]), int(frame_size[1])) if frame_size and len(frame_size) >= 2 else None
        reg = (
            (float(region[0]), float(region[1]), float(region[2]), float(region[3]))
            if region and len(region) >= 4
            else None
        )

        if v == "clear":
            self.clear()
            return

        if v == "erase":
            if merged_args.get("id"):
                self.erase(target_id=str(merged_args["id"]))
            elif all(k in merged_args for k in ("x", "y", "w", "h")):
                self.erase(
                    rect=(
                        float(merged_args["x"]),
                        float(merged_args["y"]),
                        float(merged_args["w"]),
                        float(merged_args["h"]),
                    )
                )
            return

        if element and isinstance(element, dict):
            ex = float(element.get("x", 0))
            ey = float(element.get("y", 0))
            ew = max(1.0, float(element.get("w", 1)))
            eh = max(1.0, float(element.get("h", 1)))
            cx = ex + ew / 2.0
            cy = ey + eh / 2.0
            if v in ("box", "highlight", "ellipse") and "x" not in merged_args:
                merged_args.update(x=ex, y=ey, w=ew, h=eh)
            elif v == "circle" and "x" not in merged_args:
                merged_args.update(x=cx, y=cy, r=max(16.0, max(ew, eh) / 2.0 + 6.0))
            elif v == "arrow" and "x1" not in merged_args:
                merged_args.update(x1=max(0.0, ex - 60.0), y1=max(0.0, ey - 36.0), x2=cx, y2=cy)
            elif v in ("step", "label", "card", "answer") and "x" not in merged_args:
                merged_args.update(x=ex, y=ey)

        if v == "answer":
            keep = bool(merged_args.get("keep"))
            text = str(merged_args.get("text") or "").strip()
            if text:
                self.answer_bubble = AnswerBubble(
                    text=text,
                    is_partial=False,
                    x=float(merged_args["x"]) if "x" in merged_args else None,
                    y=float(merged_args["y"]) if "y" in merged_args else None,
                    frame_size=fsize,
                    region=reg,
                    color=merged_args.get("color"),
                    created_ms=now,
                    expires_ms=None if keep else (now + 9000.0),
                )
            return

        keep = bool(merged_args.get("keep"))
        raw_id = merged_args.get("id")
        if raw_id:
            item_id = str(raw_id)
        else:
            self._next_seq += 1
            item_id = f"_anon_{self._next_seq}"

        default_width = 14.0 if v == "marker" else (2.5 if v == "pen" else 3.0)
        width = float(merged_args.get("width", default_width))
        item = DrawItem(
            item_id=item_id,
            verb=v,
            args=merged_args,
            frame_size=fsize,
            region=reg,
            color=merged_args.get("color"),
            width=width,
            keep=keep,
            created_ms=now,
            expires_ms=None if keep else (now + float(_DEFAULT_TTL_MS)),
        )
        # Replace any existing drawing sharing @id.
        self.items = [it for it in self.items if it.item_id != item_id]
        self.items.append(item)

    def apply_ink_draw(
        self,
        shape: str,
        params: dict[str, Any],
        *,
        color: str | None = None,
        ttl_ms: int | None = None,
        frame_size: tuple[int, int] | list[int] | None = None,
        region: tuple[float, float, float, float] | list[float] | None = None,
        now_ms: float | None = None,
    ) -> None:
        now = _now_ms() if now_ms is None else float(now_ms)
        s = str(shape or "").strip().lower()
        if s == "clear":
            self.clear()
            return
        verb = "box" if s == "rect" else s
        args = dict(params or {})
        if color:
            args["color"] = color
        self.apply_draw(verb, args, frame_size=frame_size, region=region, now_ms=now)
        if ttl_ms is not None and self.items:
            if ttl_ms > 0:
                self.items[-1].expires_ms = now + float(ttl_ms)
                self.items[-1].keep = False
            else:
                self.items[-1].expires_ms = None
                self.items[-1].keep = True

    def apply_say_partial(self, text: str, *, withdrawn: bool = False, now_ms: float | None = None) -> None:
        now = _now_ms() if now_ms is None else float(now_ms)
        if withdrawn or not text.strip():
            if self.answer_bubble is not None and self.answer_bubble.is_partial:
                self.answer_bubble = None
            return
        self.answer_bubble = AnswerBubble(
            text=text,
            is_partial=True,
            created_ms=now,
            expires_ms=None,
        )

    def apply_say_complete(self, text: str, *, now_ms: float | None = None) -> None:
        now = _now_ms() if now_ms is None else float(now_ms)
        cleaned = text.strip()
        if not cleaned:
            if self.answer_bubble is not None and self.answer_bubble.is_partial:
                self.answer_bubble = None
            return
        if self.answer_bubble is not None and self.answer_bubble.is_partial:
            self.answer_bubble = AnswerBubble(
                text=cleaned,
                is_partial=False,
                created_ms=now,
                expires_ms=now + 6500.0,
            )

    def add_click_ripple(
        self,
        x: float,
        y: float,
        *,
        frame_size: tuple[int, int] | list[int] | None = None,
        region: tuple[float, float, float, float] | list[float] | None = None,
        now_ms: float | None = None,
    ) -> None:
        now = _now_ms() if now_ms is None else float(now_ms)
        fsize = (int(frame_size[0]), int(frame_size[1])) if frame_size and len(frame_size) >= 2 else None
        reg = (
            (float(region[0]), float(region[1]), float(region[2]), float(region[3]))
            if region and len(region) >= 4
            else None
        )
        self.ripples.append(ClickRipple(x=float(x), y=float(y), frame_size=fsize, region=reg, created_ms=now))

    def prune_expired(self, now_ms: float | None = None) -> bool:
        now = _now_ms() if now_ms is None else float(now_ms)
        changed = False

        kept_items = [it for it in self.items if it.expires_ms is None or now < it.expires_ms]
        if len(kept_items) != len(self.items):
            self.items = kept_items
            changed = True

        kept_ripples = [r for r in self.ripples if now - r.created_ms < r.duration_ms]
        if len(kept_ripples) != len(self.ripples):
            self.ripples = kept_ripples
            changed = True

        if (
            self.answer_bubble is not None
            and self.answer_bubble.expires_ms is not None
            and now >= self.answer_bubble.expires_ms
        ):
            self.answer_bubble = None
            changed = True

        return changed


def _smooth_path(points: list[QPointF]) -> QPainterPath:
    path = QPainterPath()
    if not points:
        return path
    path.moveTo(points[0])
    if len(points) == 2:
        path.lineTo(points[1])
        return path
    for i in range(1, len(points) - 1):
        mid_x = (points[i].x() + points[i + 1].x()) / 2.0
        mid_y = (points[i].y() + points[i + 1].y()) / 2.0
        path.quadTo(points[i], QPointF(mid_x, mid_y))
    path.lineTo(points[-1])
    return path


def _draw_label_pill(painter: QPainter, x: float, y: float, text: str, color: QColor) -> None:
    if not text:
        return
    font = QFont("Inter", 10, QFont.Weight.DemiBold)
    painter.setFont(font)
    fm = QFontMetricsF(font)
    rect_w = min(280.0, fm.horizontalAdvance(text) + 16.0)
    rect_h = fm.height() + 8.0
    pill = QRectF(x, max(4.0, y - rect_h - 4.0), rect_w, rect_h)
    bg = QColor(20, 23, 32, 224)
    border = QColor(color)
    border.setAlpha(185)
    painter.setPen(QPen(border, 1.2))
    painter.setBrush(bg)
    painter.drawRoundedRect(pill, 7.0, 7.0)
    painter.setPen(QColor("#F3F4F7"))
    painter.drawText(pill.adjusted(8.0, 0.0, -8.0, 0.0), Qt.AlignmentFlag.AlignVCenter, text)


def render_overlay(
    painter: QPainter,
    state: OverlayState,
    logical_size: tuple[float, float],
    dpr: float,
    now_ms: float,
    screen_origin: tuple[float, float] = (0.0, 0.0),
) -> None:
    """Render all active overlay primitives, click ripples, and progressive bubble."""
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    painter.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)

    lw, lh = float(logical_size[0]), float(logical_size[1])

    for item in state.items:
        elapsed = max(0.0, now_ms - item.created_ms)
        appear = min(1.0, elapsed / 140.0)
        fade = 1.0
        if item.expires_ms is not None:
            rem = max(0.0, item.expires_ms - now_ms)
            if rem < 450.0:
                fade = rem / 450.0
        alpha_scale = max(0.05, appear * fade)

        base_alpha = 115 if item.verb == "marker" else 235
        color = resolve_color(item.color, alpha=int(base_alpha * alpha_scale))
        fill = QColor(color)
        fill.setAlpha(int(38 * alpha_scale))

        def map_rect(
            rx: float, ry: float, rw: float, rh: float, _it: DrawItem = item
        ) -> tuple[float, float, float, float]:
            return logical_from_frame(
                rx,
                ry,
                rw,
                rh,
                _it.frame_size,
                (lw, lh),
                dpr,
                region=_it.region,
                screen_origin=screen_origin,
            )

        def map_pt(px: float, py: float, _it: DrawItem = item) -> QPointF:
            mx, my = logical_point_from_frame(
                px,
                py,
                _it.frame_size,
                (lw, lh),
                dpr,
                region=_it.region,
                screen_origin=screen_origin,
            )
            return QPointF(mx, my)

        a = item.args
        v = item.verb
        pen = QPen(color, item.width, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin)

        if v in ("box", "highlight"):
            x, y, w, h = map_rect(float(a["x"]), float(a["y"]), float(a["w"]), float(a["h"]))
            painter.setPen(pen)
            painter.setBrush(fill)
            painter.drawRoundedRect(QRectF(x, y, w, h), 8.0, 8.0)
            if a.get("label"):
                _draw_label_pill(painter, x, y, str(a["label"]), color)

        elif v == "ellipse":
            x, y, w, h = map_rect(float(a["x"]), float(a["y"]), float(a["w"]), float(a["h"]))
            painter.setPen(pen)
            painter.setBrush(fill)
            painter.drawEllipse(QRectF(x, y, w, h))
            if a.get("label"):
                _draw_label_pill(painter, x, y, str(a["label"]), color)

        elif v == "circle":
            cx, cy, r, _ = map_rect(float(a["x"]), float(a["y"]), float(a["r"]), float(a["r"]))
            scale = 0.85 + 0.15 * appear
            rr = max(4.0, r * scale)
            painter.setPen(pen)
            painter.setBrush(fill)
            painter.drawEllipse(QPointF(cx, cy), rr, rr)
            if a.get("label"):
                _draw_label_pill(painter, cx - rr, cy - rr, str(a["label"]), color)

        elif v in ("line", "arrow"):
            p1 = map_pt(float(a["x1"]), float(a["y1"]))
            p2 = map_pt(float(a["x2"]), float(a["y2"]))
            painter.setPen(pen)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            if v == "line" or a.get("straight"):
                painter.drawLine(p1, p2)
                tangent_angle = math.atan2(p2.y() - p1.y(), p2.x() - p1.x())
            else:
                ctrl = QPointF((p1.x() + p2.x()) / 2.0, min(p1.y(), p2.y()) - 28.0)
                path = QPainterPath(p1)
                path.quadTo(ctrl, p2)
                painter.drawPath(path)
                tangent_angle = math.atan2(p2.y() - ctrl.y(), p2.x() - ctrl.x())
            if v == "arrow":
                head_len = 12.0 + item.width
                spread = math.pi / 6.5
                a1 = QPointF(
                    p2.x() - head_len * math.cos(tangent_angle - spread),
                    p2.y() - head_len * math.sin(tangent_angle - spread),
                )
                a2 = QPointF(
                    p2.x() - head_len * math.cos(tangent_angle + spread),
                    p2.y() - head_len * math.sin(tangent_angle + spread),
                )
                painter.setBrush(color)
                painter.drawPolygon(QPolygonF([p2, a1, a2]))
            if a.get("label"):
                _draw_label_pill(painter, p1.x(), p1.y(), str(a["label"]), color)

        elif v in ("stroke", "pen", "marker"):
            raw_pts: list[tuple[float, float]] = []
            if v == "stroke":
                raw_pts = [(float(p[0]), float(p[1])) for p in a.get("pts") or []]
            elif "x" in a and "y" in a:
                cx, cy = float(a["x"]), float(a["y"])
                raw_pts.append((cx, cy))
                for dx, dy in a.get("moves") or []:
                    cx += float(dx)
                    cy += float(dy)
                    raw_pts.append((cx, cy))
            if len(raw_pts) >= 2:
                pts = [map_pt(px, py) for px, py in raw_pts]
                speed = float(a.get("speed", 1600.0))
                if v in ("pen", "marker") and speed > 0:
                    total_len = sum(
                        math.hypot(pts[i + 1].x() - pts[i].x(), pts[i + 1].y() - pts[i].y())
                        for i in range(len(pts) - 1)
                    )
                    allowed_len = max(12.0, (elapsed / 1000.0) * speed)
                    if allowed_len < total_len:
                        clipped = [pts[0]]
                        acc = 0.0
                        for i in range(len(pts) - 1):
                            seg = math.hypot(pts[i + 1].x() - pts[i].x(), pts[i + 1].y() - pts[i].y())
                            if acc + seg <= allowed_len:
                                clipped.append(pts[i + 1])
                                acc += seg
                            else:
                                ratio = (allowed_len - acc) / max(1e-6, seg)
                                clipped.append(
                                    QPointF(
                                        pts[i].x() + (pts[i + 1].x() - pts[i].x()) * ratio,
                                        pts[i].y() + (pts[i + 1].y() - pts[i].y()) * ratio,
                                    )
                                )
                                break
                        pts = clipped
                painter.setPen(pen)
                painter.setBrush(Qt.BrushStyle.NoBrush)
                painter.drawPath(_smooth_path(pts))

        elif v == "step":
            pt = map_pt(float(a["x"]), float(a["y"]))
            badge_r = 14.0
            painter.setPen(QPen(QColor(255, 255, 255, int(220 * alpha_scale)), 1.5))
            painter.setBrush(color)
            painter.drawEllipse(pt, badge_r, badge_r)
            painter.setFont(QFont("Inter", 10, QFont.Weight.Bold))
            painter.setPen(QColor("#FFFFFF"))
            painter.drawText(
                QRectF(pt.x() - badge_r, pt.y() - badge_r, badge_r * 2.0, badge_r * 2.0),
                Qt.AlignmentFlag.AlignCenter,
                str(a.get("n", 1)),
            )
            if a.get("label"):
                _draw_label_pill(painter, pt.x() + badge_r + 6.0, pt.y() + badge_r, str(a["label"]), color)

        elif v in ("label", "text"):
            pt = map_pt(float(a["x"]), float(a["y"]))
            _draw_label_pill(painter, pt.x(), pt.y() + 26.0, str(a.get("text") or ""), color)

        elif v == "card":
            pt = map_pt(float(a["x"]), float(a["y"]))
            text = str(a.get("text") or "")
            font = QFont("Inter", 11)
            painter.setFont(font)
            fm = QFontMetricsF(font)
            card_w = min(360.0, max(180.0, lw * 0.28))
            bound = fm.boundingRect(
                QRectF(0.0, 0.0, card_w - 24.0, 400.0),
                Qt.TextFlag.TextWordWrap,
                text,
            )
            card_h = max(42.0, bound.height() + 20.0)
            cx = min(max(8.0, pt.x()), max(8.0, lw - card_w - 8.0))
            cy = min(max(8.0, pt.y()), max(8.0, lh - card_h - 8.0))
            rect = QRectF(cx, cy, card_w, card_h)
            painter.setPen(QPen(QColor(255, 255, 255, int(48 * alpha_scale)), 1.0))
            painter.setBrush(QColor(22, 24, 33, int(234 * alpha_scale)))
            painter.drawRoundedRect(rect, 12.0, 12.0)
            painter.setPen(QColor(243, 244, 247, int(245 * alpha_scale)))
            painter.drawText(rect.adjusted(12.0, 10.0, -12.0, -10.0), Qt.TextFlag.TextWordWrap, text)

    for ripple in state.ripples:
        progress = max(0.0, min(1.0, (now_ms - ripple.created_ms) / max(1.0, ripple.duration_ms)))
        pt = QPointF(
            *logical_point_from_frame(
                ripple.x,
                ripple.y,
                ripple.frame_size,
                (lw, lh),
                dpr,
                region=ripple.region,
                screen_origin=screen_origin,
            )
        )
        radius = 8.0 + progress * 26.0
        alpha = int(210 * (1.0 - progress))
        c = QColor("#4285ff")
        c.setAlpha(alpha)
        painter.setPen(QPen(c, 2.5))
        fill = QColor(c)
        fill.setAlpha(int(48 * (1.0 - progress)))
        painter.setBrush(fill)
        painter.drawEllipse(pt, radius, radius)

    bubble = state.answer_bubble
    if bubble is not None and bubble.text:
        font = QFont("Inter", 11)
        painter.setFont(font)
        fm = QFontMetricsF(font)
        card_w = min(460.0, max(220.0, lw * 0.34))
        bound = fm.boundingRect(
            QRectF(0.0, 0.0, card_w - 28.0, 520.0),
            Qt.TextFlag.TextWordWrap,
            bubble.text,
        )
        card_h = max(46.0, bound.height() + 24.0)
        if bubble.x is not None and bubble.y is not None:
            bx, by = logical_point_from_frame(
                bubble.x,
                bubble.y,
                bubble.frame_size,
                (lw, lh),
                dpr,
                region=bubble.region,
                screen_origin=screen_origin,
            )
            bx = min(max(12.0, bx), max(12.0, lw - card_w - 12.0))
            by = min(max(12.0, by), max(12.0, lh - card_h - 12.0))
        else:
            bx = max(12.0, (lw - card_w) / 2.0)
            by = max(12.0, lh - card_h - 36.0)
        rect = QRectF(bx, by, card_w, card_h)
        border_color = QColor("#5EA8FF") if bubble.is_partial else QColor(255, 255, 255, 56)
        painter.setPen(QPen(border_color, 1.2))
        painter.setBrush(QColor(20, 23, 32, 238))
        painter.drawRoundedRect(rect, 13.0, 13.0)
        painter.setPen(QColor("#F3F4F7"))
        painter.drawText(rect.adjusted(14.0, 12.0, -14.0, -12.0), Qt.TextFlag.TextWordWrap, bubble.text)


class _FallbackOverlayWidget(QWidget):
    """Frameless translucent click-through QWidget overlay for xcb / offscreen."""

    def __init__(self, state: OverlayState, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._state = state
        self.setWindowTitle("Freefall Overlay")
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
            | Qt.WindowType.WindowTransparentForInput
            | Qt.WindowType.WindowDoesNotAcceptFocus
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setMask(QRegion())

    def sync_screen(self, screen: QScreen | None) -> None:
        target = screen or QGuiApplication.primaryScreen()
        if target is None:
            return
        geo = target.geometry()
        self.setGeometry(geo)
        self.setMask(QRegion())

    def paintEvent(self, _event) -> None:  # noqa: N802
        if not self._state.has_content():
            return
        painter = QPainter(self)
        screen = self.screen() or QGuiApplication.primaryScreen()
        dpr = float(screen.devicePixelRatio()) if screen is not None else float(self.devicePixelRatioF() or 1.0)
        origin = (float(self.x()), float(self.y()))
        render_overlay(
            painter,
            self._state,
            (float(self.width()), float(self.height())),
            dpr,
            _now_ms(),
            screen_origin=origin,
        )


def _create_layer_shell_window(state: OverlayState, screen: QScreen | None) -> tuple[Any, Any] | None:
    """Create a Wayland layer-shell-qt QML overlay window when org.kde.layershell is available."""
    try:
        from PySide6.QtQml import QQmlApplicationEngine, qmlRegisterType  # noqa: PLC0415
        from PySide6.QtQuick import QQuickPaintedItem  # noqa: PLC0415
    except ImportError:
        return None

    class _OverlayPaintedItem(QQuickPaintedItem):
        def __init__(self, parent=None) -> None:
            super().__init__(parent)
            self.setOpaquePainting(False)
            self.setAcceptedMouseButtons(Qt.MouseButton.NoButton)

        def paint(self, painter: QPainter) -> None:  # noqa: N802
            if not state.has_content():
                return
            win = self.window()
            dpr = float(win.effectiveDevicePixelRatio()) if win is not None else 1.0
            scr = win.screen() if win is not None else QGuiApplication.primaryScreen()
            origin = (float(scr.geometry().x()), float(scr.geometry().y())) if scr is not None else (0.0, 0.0)
            render_overlay(
                painter,
                state,
                (float(self.width()), float(self.height())),
                dpr,
                _now_ms(),
                screen_origin=origin,
            )

    qmlRegisterType(_OverlayPaintedItem, "FreefallOverlay", 1, 0, "OverlayCanvasItem")
    qml = b"""
import QtQuick 2.15
import QtQuick.Window 2.15
import org.kde.layershell 1.0 as LayerShell
import FreefallOverlay 1.0

Window {
    id: overlayRoot
    visible: false
    color: "transparent"
    flags: Qt.FramelessWindowHint | Qt.WindowTransparentForInput | Qt.WindowDoesNotAcceptFocus
    LayerShell.Window.layer: LayerShell.Window.LayerOverlay
    LayerShell.Window.anchors: LayerShell.Window.AnchorTop | LayerShell.Window.AnchorBottom | LayerShell.Window.AnchorLeft | LayerShell.Window.AnchorRight
    LayerShell.Window.keyboardInteractivity: LayerShell.Window.KeyboardInteractivityNone
    LayerShell.Window.exclusionZone: -1
    LayerShell.Window.scope: "freefall-overlay"

    OverlayCanvasItem {
        id: canvasItem
        objectName: "overlayCanvas"
        anchors.fill: parent
    }
}
"""
    engine = QQmlApplicationEngine()
    engine.loadData(qml)
    roots = engine.rootObjects()
    if not roots:
        return None
    root_win = roots[0]
    root_win.setMask(QRegion())
    if screen is not None and hasattr(root_win, "setScreen"):
        root_win.setScreen(screen)
    canvas = root_win.findChild(QObject, "overlayCanvas")
    return engine, (root_win, canvas)


class SkydiveOverlayWindow(QObject):
    """Click-through screen overlay supporting Wayland layer-shell-qt and xcb/offscreen fallback."""

    def __init__(self, *, screen: QScreen | None = None, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.state = OverlayState()
        self._screen = screen or QGuiApplication.primaryScreen()
        self._qml_engine: Any = None
        self._qml_window: Any = None
        self._qml_canvas: Any = None
        self._widget: _FallbackOverlayWidget | None = None
        self._backend = "widget"

        if is_wayland_platform() and is_layer_shell_available():
            created = _create_layer_shell_window(self.state, self._screen)
            if created is not None:
                self._qml_engine, (self._qml_window, self._qml_canvas) = created
                self._backend = "layer-shell"

        if self._qml_window is None:
            self._widget = _FallbackOverlayWidget(self.state)
            self._widget.sync_screen(self._screen)

        self._tick_timer = QTimer(self)
        self._tick_timer.setInterval(33)
        self._tick_timer.timeout.connect(self._on_tick)

    @property
    def backend_name(self) -> str:
        return self._backend

    @property
    def widget(self) -> QWidget | None:
        return self._widget

    def is_visible(self) -> bool:
        if self._qml_window is not None:
            return bool(self._qml_window.isVisible())
        if self._widget is not None:
            return bool(self._widget.isVisible())
        return False

    def logical_size(self) -> tuple[float, float]:
        if self._qml_window is not None:
            return (float(self._qml_window.width()), float(self._qml_window.height()))
        if self._widget is not None:
            return (float(self._widget.width()), float(self._widget.height()))
        return (1280.0, 800.0)

    def device_pixel_ratio(self) -> float:
        scr = self._screen or QGuiApplication.primaryScreen()
        if scr is not None:
            return float(scr.devicePixelRatio())
        return 1.0

    def set_screen(self, screen: QScreen | None) -> None:
        self._screen = screen or QGuiApplication.primaryScreen()
        if self._qml_window is not None and self._screen is not None:
            self._qml_window.setScreen(self._screen)
            self._qml_window.setMask(QRegion())
        elif self._widget is not None:
            self._widget.sync_screen(self._screen)

    def _sync_visibility_and_repaint(self) -> None:
        active = self.state.has_content()
        if active:
            if self._qml_window is not None:
                if not self._qml_window.isVisible():
                    self._qml_window.show()
                self._qml_window.setMask(QRegion())
                if self._qml_canvas is not None:
                    self._qml_canvas.update()
            elif self._widget is not None:
                self._widget.sync_screen(self._screen)
                if not self._widget.isVisible():
                    self._widget.show()
                self._widget.setMask(QRegion())
                self._widget.update()
            if not self._tick_timer.isActive():
                self._tick_timer.start()
        else:
            self._tick_timer.stop()
            if self._qml_window is not None:
                self._qml_window.hide()
            elif self._widget is not None:
                self._widget.hide()

    def _on_tick(self) -> None:
        self.state.prune_expired(_now_ms())
        if not self.state.has_content():
            self._sync_visibility_and_repaint()
            return
        if self._qml_canvas is not None:
            self._qml_canvas.update()
        elif self._widget is not None:
            self._widget.update()

    def apply_draw_event(self, ev: dict[str, Any]) -> None:
        self.state.apply_draw(
            str(ev.get("verb") or ""),
            dict(ev.get("args") or {}),
            frame_size=ev.get("frame"),
            region=ev.get("region"),
            element=ev.get("element"),
        )
        self._sync_visibility_and_repaint()

    def apply_ink_event(self, ev: dict[str, Any]) -> None:
        self.state.apply_ink_draw(
            str(ev.get("shape") or ""),
            dict(ev.get("params") or {}),
            color=ev.get("color"),
            ttl_ms=ev.get("ttl_ms"),
            frame_size=ev.get("frame"),
            region=ev.get("region"),
        )
        self._sync_visibility_and_repaint()

    def apply_say_partial(self, text: str, *, withdrawn: bool = False) -> None:
        self.state.apply_say_partial(text, withdrawn=withdrawn)
        self._sync_visibility_and_repaint()

    def apply_say_complete(self, text: str) -> None:
        self.state.apply_say_complete(text)
        self._sync_visibility_and_repaint()

    def add_click_ripple(
        self,
        x: float,
        y: float,
        *,
        frame_size: tuple[int, int] | list[int] | None = None,
        region: tuple[float, float, float, float] | list[float] | None = None,
    ) -> None:
        self.state.add_click_ripple(x, y, frame_size=frame_size, region=region)
        self._sync_visibility_and_repaint()

    def clear(self) -> None:
        self.state.clear()
        self._sync_visibility_and_repaint()

    def close(self) -> None:
        self._tick_timer.stop()
        if self._qml_window is not None:
            self._qml_window.close()
        if self._widget is not None:
            self._widget.close()
