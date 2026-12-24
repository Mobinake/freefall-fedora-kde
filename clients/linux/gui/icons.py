"""Vector SVG icon factory for Freefall's Linux floating GUI.

Matches Theme.swift and BuddyViews.swift: signature teardrop DropShape with
white inner stroke, state tints, inner state glyphs, and optional private lock badge.
"""

from __future__ import annotations

import math
from pathlib import Path

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import (
    QBrush,
    QColor,
    QGuiApplication,
    QIcon,
    QLinearGradient,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
)

try:
    from PySide6.QtSvg import QSvgRenderer

    _HAS_QT_SVG = True
except ImportError:  # pragma: no cover - fallback when QtSvg is absent
    QSvgRenderer = None  # type: ignore[assignment]
    _HAS_QT_SVG = False

# Freefall dark-glass palette (matches app/Sources/FreefallClient/UI/Theme.swift)
CANOPY = "#FF7246"
CANOPY_HI = "#FF9C73"
CANOPY_DEEP = "#F0582B"
HOLD = "#FFBB2E"
HOLD_DEEP = "#E8A010"
CUTAWAY = "#FF5577"
LANDED = "#38C98B"
LIVE = "#22C89B"
SKY = "#7EAFFF"
SKYDIVE_BLUE = "#3B82F6"
SKYDIVE_BLUE_HI = "#60A5FA"
SKYDIVE_BLUE_DEEP = "#2563EB"
SKYDIVE_STOP_BG = "#1E222B"

SURFACE_HEX = "#1E2028"
SURFACE_RGBA = (30, 32, 40, 232)
SUNKEN_HEX = "#15171C"
BORDER_RGBA = (255, 255, 255, 28)
INK = "#F3F4F7"
INK2 = "#A4A9B5"
INK3 = "#6D7380"

_CACHE: dict[tuple[object, ...], QPixmap] = {}


def state_color(state: str) -> str:
    if state in ("connecting", "waiting", "paused"):
        return HOLD
    if state == "error":
        return CUTAWAY
    if state == "done":
        return LANDED
    if state == "live":
        return LIVE
    return CANOPY


def _state_gradient(state: str) -> tuple[str, str, str]:
    if state in ("connecting", "waiting", "paused"):
        return ("#FFD06B", HOLD, HOLD_DEEP)
    if state == "error":
        return ("#FF7A94", CUTAWAY, "#D93256")
    if state == "done":
        return ("#63DCA6", LANDED, "#20A56D")
    if state == "live":
        return ("#FF8C66", CANOPY, LIVE)
    return (CANOPY_HI, CANOPY, CANOPY_DEEP)


def _device_pixel_ratio() -> float:
    app = QGuiApplication.instance()
    if app is None:
        return 1.0
    screen = app.primaryScreen()
    if screen is None:
        return 1.0
    return max(1.0, float(screen.devicePixelRatio()))


def _drop_glyph_svg(state: str) -> str:
    if state in ("waiting", "paused"):
        return (
            '<rect x="13.2" y="12.5" width="2.1" height="7" rx="0.9" fill="#FFFFFF"/>'
            '<rect x="16.7" y="12.5" width="2.1" height="7" rx="0.9" fill="#FFFFFF"/>'
        )
    if state == "error":
        return (
            '<rect x="15.0" y="11.2" width="2.0" height="5.8" rx="1.0" fill="#FFFFFF"/>'
            '<circle cx="16.0" cy="19.3" r="1.2" fill="#FFFFFF"/>'
        )
    if state == "done":
        return (
            '<path d="M12.3 16.3 L14.9 18.8 L19.8 13.5" fill="none" stroke="#FFFFFF" '
            'stroke-width="2.1" stroke-linecap="round" stroke-linejoin="round"/>'
        )
    if state == "live":
        return (
            '<circle cx="16.0" cy="16.0" r="1.8" fill="#FFFFFF"/>'
            '<path d="M12.7 12.9 A4.5 4.5 0 0 0 12.7 19.1 M19.3 12.9 A4.5 4.5 0 0 1 19.3 19.1" '
            'fill="none" stroke="#FFFFFF" stroke-width="1.6" stroke-linecap="round"/>'
            '<path d="M10.4 10.6 A7.8 7.8 0 0 0 10.4 21.4 M21.6 10.6 A7.8 7.8 0 0 1 21.6 21.4" '
            'fill="none" stroke="#FFFFFF" stroke-width="1.2" stroke-linecap="round" opacity="0.72"/>'
        )
    if state == "listening":
        return (
            '<rect x="12.2" y="14.2" width="1.8" height="3.6" rx="0.9" fill="#FFFFFF"/>'
            '<rect x="15.1" y="11.8" width="1.8" height="8.4" rx="0.9" fill="#FFFFFF"/>'
            '<rect x="18.0" y="13.8" width="1.8" height="4.4" rx="0.9" fill="#FFFFFF"/>'
        )
    if state == "thinking":
        return (
            '<circle cx="12.4" cy="16.0" r="1.35" fill="#FFFFFF" opacity="0.95"/>'
            '<circle cx="16.0" cy="16.0" r="1.35" fill="#FFFFFF"/>'
            '<circle cx="19.6" cy="16.0" r="1.35" fill="#FFFFFF" opacity="0.8"/>'
        )
    if state == "working":
        return (
            '<path d="M16.9 11.1 L12.7 16.6 H15.8 L15.0 20.9 L19.3 15.2 H16.2 Z" '
            'fill="#FFFFFF"/>'
        )
    if state == "connecting":
        return (
            '<path d="M12.4 16 A3.6 3.6 0 0 1 18.8 13.8" fill="none" stroke="#FFFFFF" '
            'stroke-width="1.8" stroke-linecap="round"/>'
            '<circle cx="16.0" cy="16.0" r="1.3" fill="#FFFFFF"/>'
        )
    # idle / ready: clean open ring with subtle spark dot
    return (
        '<circle cx="16.0" cy="16.0" r="3.4" fill="none" stroke="#FFFFFF" '
        'stroke-width="1.6" opacity="0.9"/>'
        '<circle cx="16.0" cy="16.0" r="1.1" fill="#FFFFFF"/>'
    )


def _drop_svg(state: str, private: bool) -> str:
    c0, c1, c2 = _state_gradient(state)
    glyph = _drop_glyph_svg(state)
    lock_badge = ""
    if private:
        lock_badge = (
            '<g transform="translate(17.5, 17.5)">'
            '<circle cx="5" cy="5" r="5.2" fill="#1E2028" stroke="#FFFFFF" stroke-width="0.9" opacity="0.98"/>'
            '<path d="M3.4 4.7 V3.6 A1.6 1.6 0 0 1 6.6 3.6 V4.7" fill="none" '
            'stroke="#7EAFFF" stroke-width="1.1" stroke-linecap="round"/>'
            '<rect x="2.7" y="4.6" width="4.6" height="3.4" rx="0.9" fill="#7EAFFF"/>'
            '</g>'
        )
    # Exact DropShape from BuddyViews.swift: tip (3,3), tangent to circle r=9 at (16,16).
    drop_d = "M 3 3 L 18.43 7.34 A 9 9 0 1 1 7.34 18.43 Z"
    return (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 28 28">'
        '<defs>'
        '<linearGradient id="g" x1="0" y1="0" x2="1" y2="1">'
        f'<stop offset="0%" stop-color="{c0}"/>'
        f'<stop offset="52%" stop-color="{c1}"/>'
        f'<stop offset="100%" stop-color="{c2}"/>'
        '</linearGradient>'
        '</defs>'
        f'<path d="{drop_d}" fill="url(#g)"/>'
        '<ellipse cx="12.5" cy="12.3" rx="4.0" ry="2.5" fill="#FFFFFF" opacity="0.30" '
        'transform="rotate(-45 12.5 12.3)"/>'
        f'<path d="{drop_d}" fill="none" stroke="#FFFFFF" stroke-width="1.55" '
        'stroke-linejoin="round" opacity="0.95"/>'
        f'{glyph}'
        f'{lock_badge}'
        '</svg>'
    )


def _ui_svg(name: str, color: str) -> str:
    stroke = f'stroke="{color}" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round" fill="none"'
    fill = f'fill="{color}"'
    paths: dict[str, str] = {
        "send": f'<path d="M5 12 H19 M13 6 L19 12 L13 18" {stroke}/>',
        "stop": f'<rect x="6.5" y="6.5" width="11" height="11" rx="2.5" {fill}/>',
        "settings": (
            f'<circle cx="12" cy="12" r="3.1" {stroke}/>'
            f'<path d="M12 2.8 L13.4 5.1 L16 4.7 L16.9 7.2 L19.4 8.2 L18.9 10.8 '
            f'L21.2 12 L18.9 13.2 L19.4 15.8 L16.9 16.8 L16 19.3 L13.4 18.9 '
            f'L12 21.2 L10.6 18.9 L8 19.3 L7.1 16.8 L4.6 15.8 L5.1 13.2 '
            f'L2.8 12 L5.1 10.8 L4.6 8.2 L7.1 7.2 L8 4.7 L10.6 5.1 Z" '
            f'stroke="{color}" stroke-width="1.5" stroke-linejoin="round" fill="none"/>'
        ),
        "mic": (
            f'<rect x="9" y="3.5" width="6" height="11" rx="3" {stroke}/>'
            f'<path d="M5.5 11 A6.5 6.5 0 0 0 18.5 11" {stroke}/>'
            f'<path d="M12 17.5 V21 M8.8 21 H15.2" {stroke}/>'
        ),
        "live": (
            f'<circle cx="12" cy="12" r="2.1" {fill}/>'
            f'<path d="M8.5 8.5 A5 5 0 0 0 8.5 15.5 M15.5 8.5 A5 5 0 0 1 15.5 15.5" {stroke}/>'
            f'<path d="M5.3 5.3 A9.5 9.5 0 0 0 5.3 18.7 M18.7 5.3 A9.5 9.5 0 0 1 18.7 18.7" {stroke}/>'
        ),
        "drive": (
            f'<path d="M5.5 3.5 L18.5 11.2 L12.4 12.6 L15.4 19.4 L12.7 20.6 L9.7 13.8 L5.5 18.0 Z" {stroke}/>'
        ),
        "speaker": (
            f'<path d="M4.5 9.5 H8.2 L13 5.2 V18.8 L8.2 14.5 H4.5 Z" {stroke}/>'
            f'<path d="M16.2 9.2 A4.2 4.2 0 0 1 16.2 14.8" {stroke}/>'
            f'<path d="M18.9 6.6 A7.8 7.8 0 0 1 18.9 17.4" {stroke}/>'
        ),
        "speaker_off": (
            f'<path d="M4.5 9.5 H8.2 L13 5.2 V18.8 L8.2 14.5 H4.5 Z" {stroke}/>'
            f'<path d="M16.5 9.5 L20.8 14.5 M20.8 9.5 L16.5 14.5" {stroke}/>'
        ),
        "optional": (
            f'<circle cx="12" cy="12" r="7.2" stroke="{color}" stroke-width="1.6" fill="none" opacity="0.72"/>'
            f'<path d="M8.8 12 H15.2" stroke="{color}" stroke-width="1.6" stroke-linecap="round" opacity="0.72"/>'
        ),
        "refresh": (
            f'<path d="M20 12 A8 8 0 1 1 17.4 6.1" {stroke}/>'
            f'<path d="M20 4.5 V8.8 H15.7" {stroke}/>'
        ),
        "chevron-down": f'<path d="M6.5 9.5 L12 15 L17.5 9.5" {stroke}/>',
        "expand": f'<path d="M6.5 9.5 L12 15 L17.5 9.5" {stroke}/>',
        "collapse": f'<path d="M6.5 14.5 L12 9 L17.5 14.5" {stroke}/>',
        "copy": (
            f'<rect x="9" y="9" width="10" height="10" rx="2" {stroke}/>'
            f'<path d="M6 15 H5.5 A1.5 1.5 0 0 1 4 13.5 V5.5 A1.5 1.5 0 0 1 5.5 4 H13.5 '
            f'A1.5 1.5 0 0 1 15 5.5 V6" {stroke}/>'
        ),
        "lock": (
            f'<rect x="5" y="10.5" width="14" height="9.5" rx="2.2" {stroke}/>'
            f'<path d="M8 10.5 V7.8 A4 4 0 0 1 16 7.8 V10.5" {stroke}/>'
        ),
        "eye": (
            f'<path d="M2.5 12 C5.2 7.2 8.4 5 12 5 C15.6 5 18.8 7.2 21.5 12 '
            f'C18.8 16.8 15.6 19 12 19 C8.4 19 5.2 16.8 2.5 12 Z" {stroke}/>'
            f'<circle cx="12" cy="12" r="2.8" {stroke}/>'
        ),
        "check": f'<path d="M5.5 12.5 L10 17 L18.5 7.5" {stroke}/>',
        "x": f'<path d="M6.5 6.5 L17.5 17.5 M17.5 6.5 L6.5 17.5" {stroke}/>',
        "close": f'<path d="M7 7 L17 17 M17 7 L7 17" {stroke}/>',
        "alert": (
            f'<path d="M12 3.8 L21 19.2 H3 Z" {stroke}/>'
            f'<path d="M12 9.4 V13.6" {stroke}/>'
            f'<circle cx="12" cy="16.4" r="0.95" {fill}/>'
        ),
        "terminal": (
            f'<rect x="3" y="4.5" width="18" height="15" rx="2.6" {stroke}/>'
            f'<path d="M7.5 9.5 L10.5 12 L7.5 14.5 M12.5 14.5 H16.5" {stroke}/>'
        ),
        "doctor": (
            f'<path d="M3.5 12 H7.5 L9.8 6.5 L13.8 17.5 L16.2 12 H20.5" {stroke}/>'
        ),
        "play": f'<path d="M8 5.8 L18.5 12 L8 18.2 Z" {fill}/>',
        "tray": (
            f'<rect x="3.5" y="4.5" width="17" height="15" rx="2.5" {stroke}/>'
            f'<path d="M3.5 14.5 H20.5" {stroke}/>'
        ),
        "dot": f'<circle cx="12" cy="12" r="4.2" {fill}/>',
        "key": (
            f'<circle cx="8.5" cy="14" r="3.6" {stroke}/>'
            f'<path d="M11.2 11.4 L19.5 4.8 M16.8 7 L19 9.2" {stroke}/>'
        ),
        "quit": (
            f'<path d="M12 3.8 V11.5" {stroke}/>'
            f'<path d="M7.2 6.8 A7.2 7.2 0 1 0 16.8 6.8" {stroke}/>'
        ),
        "shield": (
            f'<path d="M12 3.2 L19.2 6.1 V11.4 C19.2 16 16.1 19.6 12 21 '
            f'C7.9 19.6 4.8 16 4.8 11.4 V6.1 Z" {stroke}/>'
        ),
        "shield_alert": (
            f'<path d="M12 3.2 L19.2 6.1 V11.4 C19.2 16 16.1 19.6 12 21 '
            f'C7.9 19.6 4.8 16 4.8 11.4 V6.1 Z" fill="{color}" opacity="0.22"/>'
            f'<path d="M12 3.2 L19.2 6.1 V11.4 C19.2 16 16.1 19.6 12 21 '
            f'C7.9 19.6 4.8 16 4.8 11.4 V6.1 Z" {stroke}/>'
            f'<path d="M12 8.2 V12.6" {stroke}/>'
            f'<circle cx="12" cy="15.8" r="1.05" {fill}/>'
        ),
        "resize_grip": (
            f'<path d="M19.5 8.5 L8.5 19.5 M19.5 13.5 L13.5 19.5 M19.5 18.2 L18.2 19.5" '
            f'stroke="{color}" stroke-width="1.6" stroke-linecap="round" fill="none"/>'
        ),
    }
    body = paths.get(name, paths["dot"])
    return f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24">{body}</svg>'


def _render_svg(svg: str, size: int) -> QPixmap:
    dpr = _device_pixel_ratio()
    px_size = max(1, int(round(size * dpr)))
    pixmap = QPixmap(px_size, px_size)
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
    if _HAS_QT_SVG and QSvgRenderer is not None:
        renderer = QSvgRenderer(svg.encode("utf-8"))
        renderer.render(painter, QRectF(0, 0, px_size, px_size))
    painter.end()
    pixmap.setDevicePixelRatio(dpr)
    return pixmap


def _fallback_drop_pixmap(state: str, size: int) -> QPixmap:
    dpr = _device_pixel_ratio()
    px_size = max(1, int(round(size * dpr)))
    pixmap = QPixmap(px_size, px_size)
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    scale = px_size / 28.0
    painter.scale(scale, scale)
    c0, c1, c2 = _state_gradient(state)
    grad = QLinearGradient(3, 3, 25, 25)
    grad.setColorAt(0.0, QColor(c0))
    grad.setColorAt(0.5, QColor(c1))
    grad.setColorAt(1.0, QColor(c2))
    path = QPainterPath()
    path.moveTo(3, 3)
    path.lineTo(18.43, 7.34)
    a0 = math.degrees(math.atan2(7.34 - 16.0, 18.43 - 16.0))
    a1 = math.degrees(math.atan2(18.43 - 16.0, 7.34 - 16.0))
    span = -((a1 - a0) % 360.0)
    path.arcTo(QRectF(7.0, 7.0, 18.0, 18.0), -a0, span)
    path.closeSubpath()
    painter.setBrush(QBrush(grad))
    painter.setPen(QPen(QColor(255, 255, 255, 240), 1.5))
    painter.drawPath(path)
    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(QColor("#FFFFFF"))
    painter.drawEllipse(QPointF(16, 16), 2.2, 2.2)
    painter.end()
    pixmap.setDevicePixelRatio(dpr)
    return pixmap


def drop_pixmap(state: str = "idle", size: int = 28, private: bool = False) -> QPixmap:
    """Return a HiDPI QPixmap of the Freefall teardrop buddy for a given state."""
    dpr = _device_pixel_ratio()
    key = ("drop", state, size, bool(private), round(dpr, 2))
    cached = _CACHE.get(key)
    if cached is not None:
        return cached
    if _HAS_QT_SVG:
        pixmap = _render_svg(_drop_svg(state, private), size)
    else:
        pixmap = _fallback_drop_pixmap(state, size)
    _CACHE[key] = pixmap
    return pixmap


def drop_icon(state: str = "idle", size: int = 28, private: bool = False) -> QIcon:
    """Return a QIcon of the Freefall teardrop buddy."""
    return QIcon(drop_pixmap(state, size=size, private=private))


def ui_pixmap(name: str, color: str = INK, size: int = 16) -> QPixmap:
    """Return a HiDPI QPixmap of a crisp vector UI icon."""
    dpr = _device_pixel_ratio()
    key = ("ui", name, color, size, round(dpr, 2))
    cached = _CACHE.get(key)
    if cached is not None:
        return cached
    pixmap = _render_svg(_ui_svg(name, color), size)
    _CACHE[key] = pixmap
    return pixmap


def ui_icon(name: str, color: str = INK, size: int = 16) -> QIcon:
    """Return a QIcon of a crisp vector UI icon."""
    return QIcon(ui_pixmap(name, color=color, size=size))


# Fallback matching clients/linux/packaging/freefall.svg & app/scripts/make_icon.swift
_APP_ICON_FALLBACK_SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 256 256" width="256" height="256">'
    '<defs>'
    '<clipPath id="squircleClip"><rect x="25" y="25" width="206" height="206" rx="46.35" ry="46.35"/></clipPath>'
    '<linearGradient id="bgGrad" x1="25" y1="25" x2="231" y2="231" gradientUnits="userSpaceOnUse">'
    '<stop offset="0%" stop-color="#1C233B"/><stop offset="55%" stop-color="#12172A"/>'
    '<stop offset="100%" stop-color="#0B0E1A"/></linearGradient>'
    '<radialGradient id="glowGrad" cx="136.24" cy="140.36" r="119.48" gradientUnits="userSpaceOnUse">'
    '<stop offset="0%" stop-color="#FF6233" stop-opacity="0.34"/>'
    '<stop offset="45%" stop-color="#FF6233" stop-opacity="0.10"/>'
    '<stop offset="100%" stop-color="#FF6233" stop-opacity="0"/></radialGradient>'
    '<radialGradient id="dropGlow" cx="15" cy="17.5" r="13.5" gradientUnits="userSpaceOnUse">'
    '<stop offset="0%" stop-color="#FF4514" stop-opacity="0.42"/>'
    '<stop offset="55%" stop-color="#FF4514" stop-opacity="0.16"/>'
    '<stop offset="100%" stop-color="#FF4514" stop-opacity="0"/></radialGradient>'
    '<linearGradient id="dropGrad" x1="3" y1="3" x2="23" y2="24" gradientUnits="userSpaceOnUse">'
    '<stop offset="0%" stop-color="#FF9666"/><stop offset="52%" stop-color="#FF6233"/>'
    '<stop offset="100%" stop-color="#DF4216"/></linearGradient>'
    '<clipPath id="dropClip"><path d="M 3 3 L 18.43 7.34 A 9 9 0 1 1 7.34 18.43 Z"/></clipPath>'
    '</defs>'
    '<rect x="25" y="28" width="206" height="206" rx="46.35" ry="46.35" fill="#000000" fill-opacity="0.16"/>'
    '<rect x="25" y="25" width="206" height="206" rx="46.35" ry="46.35" fill="#0E1222"/>'
    '<g clip-path="url(#squircleClip)">'
    '<rect x="25" y="25" width="206" height="206" rx="46.35" ry="46.35" fill="url(#bgGrad)"/>'
    '<rect x="25" y="25" width="206" height="206" rx="46.35" ry="46.35" fill="url(#glowGrad)"/>'
    '<g transform="translate(53.84 53.84) scale(5.297143)">'
    '<circle cx="15" cy="17.5" r="13.5" fill="url(#dropGlow)"/>'
    '<path d="M 3 3 L 18.43 7.34 A 9 9 0 1 1 7.34 18.43 Z" transform="translate(0 0.9)" fill="#FF4514" fill-opacity="0.22"/>'
    '<g clip-path="url(#dropClip)">'
    '<path d="M 3 3 L 18.43 7.34 A 9 9 0 1 1 7.34 18.43 Z" fill="url(#dropGrad)"/>'
    '<ellipse cx="13.6" cy="13.8" rx="4.2" ry="2.4" fill="#FFFFFF" fill-opacity="0.34" transform="rotate(-45 13.6 13.8)"/>'
    '</g>'
    '<path d="M 3 3 L 18.43 7.34 A 9 9 0 1 1 7.34 18.43 Z" fill="none" stroke="#FFFFFF" stroke-opacity="0.25" stroke-width="0.242" stroke-linejoin="round"/>'
    '</g>'
    '<rect x="25" y="25" width="206" height="206" rx="46.35" ry="46.35" fill="none" stroke="#FFFFFF" stroke-opacity="0.14" stroke-width="2.05"/>'
    '</g></svg>'
)


def _app_icon_svg() -> str:
    here = Path(__file__).resolve().parent
    candidates = (
        here.parent / "packaging" / "freefall.svg",
        here.parent / "icons" / "hicolor" / "scalable" / "apps" / "freefall.svg",
        here.parent.parent / "icons" / "hicolor" / "scalable" / "apps" / "freefall.svg",
        Path.home() / ".local" / "share" / "icons" / "hicolor" / "scalable" / "apps" / "freefall.svg",
    )
    for path in candidates:
        try:
            if path.is_file():
                text = path.read_text(encoding="utf-8")
                if "<svg" in text:
                    return text
        except OSError:
            continue
    return _APP_ICON_FALLBACK_SVG


def app_pixmap(size: int = 64) -> QPixmap:
    """Return a HiDPI QPixmap of the official Freefall application icon."""
    dpr = _device_pixel_ratio()
    key = ("app", size, round(dpr, 2))
    cached = _CACHE.get(key)
    if cached is not None:
        return cached
    if _HAS_QT_SVG:
        pixmap = _render_svg(_app_icon_svg(), size)
    else:
        pixmap = _fallback_drop_pixmap("idle", size)
    _CACHE[key] = pixmap
    return pixmap


def app_icon(size: int = 64) -> QIcon:
    """Return a QIcon of the official Freefall application icon."""
    return QIcon(app_pixmap(size=size))
