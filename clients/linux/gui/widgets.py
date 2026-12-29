"""Reusable dark-glass PySide6 widgets and visual helpers for the Freefall Linux GUI."""

from __future__ import annotations

import math

from PySide6.QtCore import QPoint, QRectF, QSize, Qt, Signal
from PySide6.QtGui import QColor, QFont, QIcon, QPainter, QPen, QRadialGradient
from PySide6.QtWidgets import (
    QAbstractItemView,
    QFrame,
    QGraphicsDropShadowEffect,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

import apps_catalog
import icons


def _glass_card_style(name: str, radius: int, border_rgba: str = "255, 255, 255, 34") -> str:
    return (
        f"QFrame#{name} {{"
        "  background-color: rgba(22, 24, 33, 242);"
        f"  border: 1px solid rgba({border_rgba});"
        f"  border-radius: {radius}px;"
        "}"
    )


def _apply_shadow(widget: QWidget, blur: int = 24, y_offset: int = 7, alpha: int = 135) -> None:
    effect = QGraphicsDropShadowEffect(widget)
    effect.setBlurRadius(blur)
    effect.setOffset(0, y_offset)
    effect.setColor(QColor(0, 0, 0, alpha))
    widget.setGraphicsEffect(effect)


class IconButton(QPushButton):
    """Compact circular/rounded SVG icon button."""

    def __init__(
        self,
        icon_name: str,
        tooltip: str = "",
        *,
        size: int = 28,
        icon_size: int = 14,
        color: str = icons.INK2,
        hover_bg: str = "rgba(255, 255, 255, 24)",
        pressed_bg: str = "rgba(255, 255, 255, 38)",
        bg: str = "transparent",
        border: str = "none",
        radius: int | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._icon_name = icon_name
        self._icon_color = color
        self._icon_px = icon_size
        self._radius = (size // 2) if radius is None else radius
        self.setFixedSize(size, size)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        if tooltip:
            self.setToolTip(tooltip)
        self.set_appearance(
            icon_name,
            color=color,
            bg=bg,
            hover_bg=hover_bg,
            pressed_bg=pressed_bg,
            border=border,
        )

    def set_appearance(
        self,
        icon_name: str | None = None,
        *,
        color: str | None = None,
        bg: str = "transparent",
        hover_bg: str = "rgba(255, 255, 255, 24)",
        pressed_bg: str = "rgba(255, 255, 255, 38)",
        border: str = "none",
    ) -> None:
        if icon_name is not None:
            self._icon_name = icon_name
        if color is not None:
            self._icon_color = color
        self.setIcon(icons.ui_icon(self._icon_name, self._icon_color, self._icon_px))
        self.setIconSize(QSize(self._icon_px, self._icon_px))
        self.setStyleSheet(
            f"QPushButton {{"
            f"  background-color: {bg};"
            f"  border: {border};"
            f"  border-radius: {self._radius}px;"
            f"  padding: 0px;"
            f"}}"
            f"QPushButton:hover {{ background-color: {hover_bg}; }}"
            f"QPushButton:pressed {{ background-color: {pressed_bg}; }}"
            f"QPushButton:disabled {{ opacity: 0.45; }}"
        )


class DropBadge(QWidget):
    """Animated teardrop buddy widget with pulsing state glow halo."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._state = "idle"
        self._private = False
        self._phase = 0.0
        self.setFixedSize(36, 36)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)

    def set_state(self, state: str, private: bool) -> None:
        self._state = state
        self._private = private
        self.update()

    def set_phase(self, phase: float) -> None:
        self._phase = phase
        if self._state in ("live", "listening", "thinking", "working", "connecting", "waiting"):
            self.update()

    def paintEvent(self, _event) -> None:  # noqa: N802
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
        cx, cy = self.width() / 2.0, self.height() / 2.0
        pulse = 0.5 + 0.5 * math.sin(self._phase * 2.0 * math.pi)

        if self._state == "live":
            # Dual coral + emerald aura so Live mode reads unmistakably alive.
            coral = QColor(icons.CANOPY)
            emerald = QColor(icons.LIVE)
            for col, base_r, amp_r, alpha_base in (
                (emerald, 13.5, 4.0, 92),
                (coral, 11.5, 3.0, 74),
            ):
                grad = QRadialGradient(cx, cy, base_r + amp_r * pulse)
                hi = QColor(col)
                hi.setAlpha(int(alpha_base + 52 * pulse))
                zero = QColor(col)
                zero.setAlpha(0)
                grad.setColorAt(0.25, hi)
                grad.setColorAt(1.0, zero)
                painter.setBrush(grad)
                painter.setPen(Qt.PenStyle.NoPen)
                rr = base_r + amp_r * pulse
                painter.drawEllipse(QRectF(cx - rr, cy - rr, rr * 2, rr * 2))

            ring_alpha = int(165 * (1.0 - pulse))
            ring_r = 11.0 + 6.0 * pulse
            painter.setPen(QPen(QColor(emerald.red(), emerald.green(), emerald.blue(), ring_alpha), 1.6))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawEllipse(QRectF(cx - ring_r, cy - ring_r, ring_r * 2, ring_r * 2))
        else:
            accent = QColor(icons.state_color(self._state))
            if self._state in ("listening", "working", "connecting", "waiting"):
                glow_alpha = int(52 + 62 * pulse)
                glow_r = 15.0 + 2.5 * pulse
            elif self._state == "thinking":
                glow_alpha = int(42 + 40 * pulse)
                glow_r = 14.5 + 1.5 * pulse
            elif self._state in ("error", "done"):
                glow_alpha = 68
                glow_r = 15.0
            else:
                glow_alpha = 28
                glow_r = 14.0

            grad = QRadialGradient(cx, cy, glow_r)
            accent_hi = QColor(accent)
            accent_hi.setAlpha(glow_alpha)
            accent_zero = QColor(accent)
            accent_zero.setAlpha(0)
            grad.setColorAt(0.2, accent_hi)
            grad.setColorAt(1.0, accent_zero)
            painter.setBrush(grad)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.drawEllipse(QRectF(cx - glow_r, cy - glow_r, glow_r * 2, glow_r * 2))

            if self._state == "listening":
                ring_alpha = int(130 * (1.0 - pulse))
                ring_pen = QPen(QColor(accent.red(), accent.green(), accent.blue(), ring_alpha), 1.4)
                painter.setPen(ring_pen)
                painter.setBrush(Qt.BrushStyle.NoBrush)
                rr = 11.0 + 5.5 * pulse
                painter.drawEllipse(QRectF(cx - rr, cy - rr, rr * 2, rr * 2))

        pixmap = icons.drop_pixmap(self._state, size=28, private=self._private)
        draw_size = 28.0
        dy = -0.8 * pulse if self._state in ("thinking", "working") else 0.0
        painter.drawPixmap(
            QRectF(cx - draw_size / 2.0, cy - draw_size / 2.0 + dy, draw_size, draw_size),
            pixmap,
            QRectF(pixmap.rect()),
        )
        painter.end()


class SkydiveOrbBadge(QWidget):
    """Animated glowing blue orb/cloud badge for Skydive-style active voice & acting states."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._mode = "listening"  # "starting" | "listening" | "acting" | "speaking" | "muted"
        self._phase = 0.0
        self.setFixedSize(32, 32)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)

    def set_mode(self, mode: str) -> None:
        self._mode = mode or "listening"
        self.update()

    def set_phase(self, phase: float) -> None:
        self._phase = phase
        if self.isVisible():
            self.update()

    def paintEvent(self, _event) -> None:  # noqa: N802
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        cx, cy = self.width() / 2.0, self.height() / 2.0
        pulse = 0.5 + 0.5 * math.sin(self._phase * 2.0 * math.pi)
        base_color = QColor(icons.HOLD if self._mode == "muted" else icons.SKYDIVE_BLUE)
        hi_color = QColor("#FFD06B" if self._mode == "muted" else icons.SKYDIVE_BLUE_HI)

        glow_r = 12.5 + (3.2 if self._mode in ("acting", "starting", "speaking") else 2.2) * pulse
        glow = QRadialGradient(cx, cy, glow_r)
        hi = QColor(base_color)
        hi.setAlpha(int(120 + 70 * pulse))
        zero = QColor(base_color)
        zero.setAlpha(0)
        glow.setColorAt(0.15, hi)
        glow.setColorAt(1.0, zero)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(glow)
        painter.drawEllipse(QRectF(cx - glow_r, cy - glow_r, glow_r * 2.0, glow_r * 2.0))

        # Core orb with soft top-left specular highlight.
        orb_r = 8.4 + (1.0 * pulse if self._mode == "acting" else 0.5 * pulse)
        core = QRadialGradient(cx - 2.4, cy - 2.8, orb_r * 1.45)
        core.setColorAt(0.0, QColor("#E0F2FE" if self._mode != "muted" else "#FFF3C4"))
        core.setColorAt(0.38, hi_color)
        core.setColorAt(1.0, QColor(icons.SKYDIVE_BLUE_DEEP if self._mode != "muted" else icons.HOLD_DEEP))
        painter.setBrush(core)
        painter.setPen(QPen(QColor(255, 255, 255, 115), 0.9))
        painter.drawEllipse(QRectF(cx - orb_r, cy - orb_r, orb_r * 2.0, orb_r * 2.0))

        # Subtle floating cloud silhouette inside the orb while acting or listening.
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(255, 255, 255, 225))
        dy = -0.7 * pulse if self._mode == "acting" else 0.0
        painter.drawEllipse(QRectF(cx - 4.4, cy - 1.1 + dy, 4.2, 3.6))
        painter.drawEllipse(QRectF(cx - 2.1, cy - 3.0 + dy, 4.5, 4.4))
        painter.drawEllipse(QRectF(cx + 0.5, cy - 1.3 + dy, 4.0, 3.7))
        painter.drawRoundedRect(QRectF(cx - 4.0, cy + 0.4 + dy, 8.2, 2.3), 1.1, 1.1)
        painter.end()


class VoiceWaveformWidget(QWidget):
    """Compact 5-bar animated voice waveform driven by live microphone RMS level."""

    _BAR_WEIGHTS: tuple[float, ...] = (0.48, 0.78, 1.0, 0.76, 0.50)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._level = 0.0
        self._phase = 0.0
        self.setFixedSize(28, 20)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)

    def current_level(self) -> float:
        return self._level

    def set_level(self, level: float) -> None:
        prev = self._level
        clamped = max(0.0, min(1.0, float(level)))
        if clamped >= self._level:
            self._level = clamped
        else:
            # Smooth exponential decay so bars feel organic between frames.
            # why: snap near-zero decay to 0.0 so silent 33 Hz frames stop triggering repaints.
            decayed = max(clamped, self._level * 0.72)
            self._level = 0.0 if decayed < 0.005 else decayed
        if self._level != prev:
            self.update()

    def set_phase(self, phase: float) -> None:
        self._phase = phase
        if self.isVisible():
            self._level *= 0.90
            self.update()

    def paintEvent(self, _event) -> None:  # noqa: N802
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        bar_w = 3.0
        gap = 2.6
        total_w = len(self._BAR_WEIGHTS) * bar_w + (len(self._BAR_WEIGHTS) - 1) * gap
        x0 = (self.width() - total_w) / 2.0
        cy = self.height() / 2.0
        max_h = self.height() - 4.0
        painter.setPen(Qt.PenStyle.NoPen)
        for idx, weight in enumerate(self._BAR_WEIGHTS):
            wave = 0.5 + 0.5 * math.sin((self._phase * 2.0 * math.pi) + idx * 0.85)
            idle_h = 3.5 + 2.5 * wave
            amp_h = max_h * weight * self._level
            h = max(3.0, min(max_h, max(idle_h, amp_h)))
            color = QColor(icons.SKYDIVE_BLUE_HI if self._level > 0.25 else "#93C5FD")
            painter.setBrush(color)
            painter.drawRoundedRect(
                QRectF(x0 + idx * (bar_w + gap), cy - h / 2.0, bar_w, h),
                1.5,
                1.5,
            )
        painter.end()


class ConfirmRing(QWidget):
    """Amber countdown progress ring for confirm.request."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._remaining = 5.0
        self._total = 5.0
        self.setFixedSize(28, 28)

    def set_progress(self, remaining: float, total: float) -> None:
        self._remaining = max(0.0, remaining)
        self._total = max(0.1, total)
        self.update()

    def paintEvent(self, _event) -> None:  # noqa: N802
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        rect = QRectF(2.5, 2.5, self.width() - 5.0, self.height() - 5.0)
        painter.setPen(QPen(QColor(255, 255, 255, 36), 2.3))
        painter.drawEllipse(rect)

        ratio = max(0.0, min(1.0, self._remaining / self._total))
        pen = QPen(QColor(icons.HOLD), 2.3, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap)
        painter.setPen(pen)
        painter.drawArc(rect, 90 * 16, int(-ratio * 360 * 16))

        secs = int(math.ceil(self._remaining))
        painter.setPen(QColor(icons.INK))
        font = painter.font()
        font.setPointSize(9)
        font.setWeight(QFont.Weight.DemiBold)
        painter.setFont(font)
        painter.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter, str(secs))
        painter.end()


class ResizeGripHandle(QWidget):
    """Bottom-right diagonal drag-resize grip icon for the floating popover."""

    resize_started = Signal()
    resize_delta = Signal(int, int)
    resize_finished = Signal()
    reset_requested = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._hovered = False
        self._press_global: QPoint | None = None
        self.setFixedSize(24, 24)
        self.setCursor(Qt.CursorShape.SizeFDiagCursor)
        self.setToolTip("Drag to resize floating window (double-click to reset size)")

    def enterEvent(self, event) -> None:  # noqa: N802
        self._hovered = True
        self.update()
        super().enterEvent(event)

    def leaveEvent(self, event) -> None:  # noqa: N802
        self._hovered = False
        self.update()
        super().leaveEvent(event)

    def mousePressEvent(self, event) -> None:  # noqa: N802
        if event.button() == Qt.MouseButton.LeftButton:
            self._press_global = event.globalPosition().toPoint()
            self.resize_started.emit()
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event) -> None:  # noqa: N802
        if self._press_global is not None and (event.buttons() & Qt.MouseButton.LeftButton):
            delta = event.globalPosition().toPoint() - self._press_global
            self.resize_delta.emit(delta.x(), delta.y())
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802
        if self._press_global is not None:
            self._press_global = None
            self.resize_finished.emit()
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def mouseDoubleClickEvent(self, event) -> None:  # noqa: N802
        if event.button() == Qt.MouseButton.LeftButton:
            self._press_global = None
            self.reset_requested.emit()
            event.accept()
            return
        super().mouseDoubleClickEvent(event)

    def paintEvent(self, _event) -> None:  # noqa: N802
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
        color = icons.INK if self._hovered else icons.INK3
        pix = icons.ui_pixmap("resize_grip", color, 16)
        painter.drawPixmap(self.width() - 18, self.height() - 18, pix)
        painter.end()


class PillResizeHandle(QWidget):
    """Right-edge horizontal drag handle to resize the collapsed floating pill."""

    resize_started = Signal()
    resize_delta = Signal(int, int)
    resize_finished = Signal()
    reset_requested = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._hovered = False
        self._press_global: QPoint | None = None
        self.setFixedSize(14, 28)
        self.setCursor(Qt.CursorShape.SizeHorCursor)
        self.setToolTip("Drag to resize width (double-click to reset size)")

    def enterEvent(self, event) -> None:  # noqa: N802
        self._hovered = True
        self.update()
        super().enterEvent(event)

    def leaveEvent(self, event) -> None:  # noqa: N802
        self._hovered = False
        self.update()
        super().leaveEvent(event)

    def mousePressEvent(self, event) -> None:  # noqa: N802
        if event.button() == Qt.MouseButton.LeftButton:
            self._press_global = event.globalPosition().toPoint()
            self.resize_started.emit()
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event) -> None:  # noqa: N802
        if self._press_global is not None and (event.buttons() & Qt.MouseButton.LeftButton):
            delta = event.globalPosition().toPoint() - self._press_global
            self.resize_delta.emit(delta.x(), 0)
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802
        if self._press_global is not None:
            self._press_global = None
            self.resize_finished.emit()
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def mouseDoubleClickEvent(self, event) -> None:  # noqa: N802
        if event.button() == Qt.MouseButton.LeftButton:
            self._press_global = None
            self.reset_requested.emit()
            event.accept()
            return
        super().mouseDoubleClickEvent(event)

    def paintEvent(self, _event) -> None:  # noqa: N802
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        color = QColor(icons.INK if self._hovered else icons.INK3)
        color.setAlpha(210 if self._hovered else 120)
        painter.setBrush(color)
        painter.setPen(Qt.PenStyle.NoPen)
        cx = self.width() / 2.0
        for dy in (-5.0, 0.0, 5.0):
            painter.drawEllipse(QRectF(cx - 1.3, self.height() / 2.0 + dy - 1.3, 2.6, 2.6))
        painter.end()


class AppPickerPopup(QFrame):
    """Dark-glass anchored popup listing installed applications with live filtering."""

    app_selected = Signal(str)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("appPickerPopup")
        self.setWindowFlags(
            Qt.WindowType.Tool
            | Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
        )
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self._entries: list[apps_catalog.AppEntry] = []

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        card = QFrame()
        card.setObjectName("appPickerCard")
        card.setStyleSheet(
            "QFrame#appPickerCard {"
            "  background-color: #141720;"
            "  border: 1px solid rgba(126, 175, 255, 118);"
            "  border-radius: 10px;"
            "}"
        )
        card_layout = QVBoxLayout(card)
        card_layout.setContentsMargins(4, 4, 4, 4)
        card_layout.setSpacing(0)

        self.list_widget = QListWidget()
        self.list_widget.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.list_widget.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.list_widget.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.list_widget.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.list_widget.setUniformItemSizes(True)
        self.list_widget.setStyleSheet(
            "QListWidget { background: transparent; border: none; outline: none; }"
            "QListWidget::item { border-radius: 7px; padding: 2px; }"
            "QListWidget::item:selected { background-color: rgba(126, 175, 255, 48); }"
            "QListWidget::item:hover { background-color: rgba(255, 255, 255, 16); }"
        )
        self.list_widget.itemClicked.connect(self._on_item_clicked)
        card_layout.addWidget(self.list_widget)
        outer.addWidget(card)

    def populate(self, entries: list[apps_catalog.AppEntry], width: int) -> None:
        self._entries = entries
        self.list_widget.clear()
        if not entries:
            empty_item = QListWidgetItem()
            empty_item.setFlags(Qt.ItemFlag.NoItemFlags)
            empty_item.setSizeHint(QSize(max(140, width - 16), 34))
            empty_lbl = QLabel("No matching apps")
            empty_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
            empty_lbl.setStyleSheet("color: #6D7380; font-size: 11px;")
            self.list_widget.addItem(empty_item)
            self.list_widget.setItemWidget(empty_item, empty_lbl)
            self.setFixedSize(max(240, width), 44)
            return

        fallback_icon = icons.ui_icon("terminal", icons.INK3, 18)
        visible_count = min(len(entries), 60)
        for entry in entries[:visible_count]:
            item = QListWidgetItem()
            item.setData(Qt.ItemDataRole.UserRole, entry.exec_token)
            item.setSizeHint(QSize(max(140, width - 16), 36))

            row = QWidget()
            row.setStyleSheet("background: transparent;")
            rl = QHBoxLayout(row)
            rl.setContentsMargins(6, 2, 6, 2)
            rl.setSpacing(8)

            icon_lbl = QLabel()
            icon_lbl.setFixedSize(20, 20)
            qicon = QIcon.fromTheme(entry.icon_name) if entry.icon_name else QIcon()
            if qicon.isNull():
                qicon = fallback_icon
            icon_lbl.setPixmap(qicon.pixmap(18, 18))
            rl.addWidget(icon_lbl)

            text_col = QVBoxLayout()
            text_col.setContentsMargins(0, 0, 0, 0)
            text_col.setSpacing(0)
            name_lbl = QLabel(entry.display_name)
            name_lbl.setTextFormat(Qt.TextFormat.PlainText)
            name_lbl.setStyleSheet("font-size: 11.5px; font-weight: 500; color: #F3F4F7;")
            tok_lbl = QLabel(entry.exec_token)
            tok_lbl.setTextFormat(Qt.TextFormat.PlainText)
            tok_lbl.setStyleSheet("font-size: 9.5px; color: #6D7380;")
            text_col.addWidget(name_lbl)
            text_col.addWidget(tok_lbl)
            rl.addLayout(text_col, 1)

            if entry.running:
                dot = QLabel("running")
                dot.setStyleSheet(
                    "font-size: 9.5px; font-weight: 600; color: #38C98B;"
                    "background-color: rgba(56, 201, 139, 32);"
                    "border-radius: 6px; padding: 2px 6px;"
                )
                rl.addWidget(dot)

            self.list_widget.addItem(item)
            self.list_widget.setItemWidget(item, row)

        self.list_widget.setCurrentRow(0)
        row_h = 36
        height = min(252, max(44, min(visible_count, 7) * row_h + 12))
        self.setFixedSize(max(240, width), height)

    def move_selection(self, delta: int) -> None:
        count = self.list_widget.count()
        if count == 0 or not self._entries:
            return
        cur = self.list_widget.currentRow()
        nxt = 0 if cur < 0 else max(0, min(count - 1, cur + delta))
        self.list_widget.setCurrentRow(nxt)
        item = self.list_widget.item(nxt)
        if item is not None:
            self.list_widget.scrollToItem(item)

    def selected_exec_token(self) -> str | None:
        if not self._entries:
            return None
        item = self.list_widget.currentItem()
        if item is None:
            return None
        val = item.data(Qt.ItemDataRole.UserRole)
        return str(val) if val else None

    def _on_item_clicked(self, item: QListWidgetItem) -> None:
        val = item.data(Qt.ItemDataRole.UserRole)
        if val:
            self.app_selected.emit(str(val))
