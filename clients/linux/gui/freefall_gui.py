#!/usr/bin/env python3
"""Floating desktop GUI for Freefall on Linux (PySide6 / Qt 6).

Inspired by Freefall's macOS Drop buddy pill, expandable command popover,
confirm countdown pill, and dark translucent glass palette.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import shutil
import sys
import threading
import time
from pathlib import Path
from typing import Any

# Allow running directly as `python3 clients/linux/gui/freefall_gui.py`
_GUI_DIR = Path(__file__).resolve().parent
if str(_GUI_DIR) not in sys.path:
    sys.path.insert(0, str(_GUI_DIR))

import config_store  # noqa: E402


def _configure_qt_platform(argv: list[str]) -> None:
    """Prefer XWayland (xcb) on KDE Plasma Wayland for exact drag & stay-on-top."""
    if "QT_QPA_PLATFORM" in os.environ:
        return
    if "--smoke-screenshot" in argv and not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        return
    if "--wayland" in argv:
        os.environ["QT_QPA_PLATFORM"] = "wayland"
        return
    if os.environ.get("DISPLAY"):
        os.environ["QT_QPA_PLATFORM"] = "xcb"


_configure_qt_platform(sys.argv[1:])

from PySide6.QtCore import (  # noqa: E402
    QEvent,
    QPoint,
    QProcess,
    QProcessEnvironment,
    QRectF,
    QSize,
    Qt,
    QTimer,
    Signal,
)
from PySide6.QtGui import (  # noqa: E402
    QAction,
    QColor,
    QCursor,
    QFont,
    QGuiApplication,
    QIcon,
    QKeySequence,
    QPainter,
    QPen,
    QRadialGradient,
    QShortcut,
)
from PySide6.QtWidgets import (  # noqa: E402
    QAbstractItemView,
    QApplication,
    QButtonGroup,
    QCheckBox,
    QComboBox,
    QDialog,
    QDoubleSpinBox,
    QFrame,
    QGraphicsDropShadowEffect,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMenu,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QSystemTrayIcon,
    QVBoxLayout,
    QWidget,
)

import apps_catalog  # noqa: E402
import icons  # noqa: E402
import voice_stt  # noqa: E402

WINDOW_WIDTH = 360
SHADOW_MARGIN = 12
PILL_HEIGHT = 48
TIMELINE_MAX_HEIGHT = 170

PROVIDER_PRESETS: tuple[str, ...] = (
    "openrouter:deepseek/deepseek-v4.1-flash-1214",
    "openrouter:anthropic/claude-haiku-5.5",
    "fake:demo",
)

DECIDER_PRESETS: tuple[str, ...] = (
    "jev:openrouter:typesafe/jev-1.16",
    "jev:openrouter:typesafe/jev-1.14",
    "local",
)

STT_PRESETS: tuple[str, ...] = (
    "openrouter:openai/whisper-large-v3-turbo",
    "openrouter:openai/gpt-4o-mini-transcribe",
    "openrouter:nvidia/parakeet-tdt-0.6b-v3",
    "openrouter:mistralai/voxtral-mini-transcribe-3-1",
    "whisper-local",
    "off",
)

STT_LANGUAGES: tuple[tuple[str, str], ...] = (
    ("", "Auto-detect"),
    ("es", "Spanish (es)"),
    ("en", "English (en)"),
    ("pt", "Portuguese (pt)"),
    ("fr", "French (fr)"),
    ("de", "German (de)"),
    ("it", "Italian (it)"),
)

APPS_CACHE_TTL_S = 30.0

_PLAIN_CMD_RE = re.compile(r"^(\S+)\s+ok=(true|false)(?:\s+(.*))?$")

_APP_STYLESHEET = """
QWidget {
    font-family: "Inter", "Noto Sans", "Sans Serif";
    color: #F3F4F7;
}
QToolTip {
    background-color: #15171C;
    color: #F3F4F7;
    border: 1px solid rgba(255, 255, 255, 42);
    border-radius: 6px;
    padding: 4px 8px;
    font-size: 11px;
}
QMenu {
    background-color: rgba(30, 32, 40, 244);
    color: #F3F4F7;
    border: 1px solid rgba(255, 255, 255, 34);
    border-radius: 10px;
    padding: 6px;
}
QMenu::item {
    padding: 6px 14px;
    border-radius: 6px;
    font-size: 12px;
}
QMenu::item:selected {
    background-color: rgba(255, 114, 70, 56);
}
QMenu::separator {
    height: 1px;
    background: rgba(255, 255, 255, 24);
    margin: 4px 8px;
}
QScrollArea {
    background: transparent;
    border: none;
}
QScrollBar:vertical {
    background: transparent;
    width: 6px;
    margin: 2px 0;
}
QScrollBar::handle:vertical {
    background: rgba(255, 255, 255, 52);
    border-radius: 3px;
    min-height: 20px;
}
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {
    height: 0px;
}
"""


def _glass_card_style(name: str, radius: int) -> str:
    return (
        f"QFrame#{name} {{"
        "  background-color: rgba(30, 32, 40, 232);"
        "  border: 1px solid rgba(255, 255, 255, 28);"
        f"  border-radius: {radius}px;"
        "}"
    )


def _apply_shadow(widget: QWidget, blur: int = 22, y_offset: int = 6, alpha: int = 125) -> None:
    effect = QGraphicsDropShadowEffect(widget)
    effect.setBlurRadius(blur)
    effect.setOffset(0, y_offset)
    effect.setColor(QColor(0, 0, 0, alpha))
    widget.setGraphicsEffect(effect)


def _find_freefall_backend() -> tuple[str, list[str], bool] | None:
    """Locate (program, prefix_args, is_appimage) for running Freefall."""
    env_appimage = os.environ.get("FREEFALL_APPIMAGE", "").strip()
    if env_appimage:
        p = Path(env_appimage)
        if p.is_file() and os.access(p, os.X_OK):
            return str(p), [], True

    repo_appimage = _GUI_DIR.parents[2] / ".scratch" / "appimage" / "Freefall-x86_64.AppImage"
    if repo_appimage.is_file() and os.access(repo_appimage, os.X_OK):
        return str(repo_appimage), [], True

    system_bin = shutil.which("freefall-linux")
    if system_bin:
        return system_bin, [], False

    return None


def _touch_stop_file() -> None:
    """Best-effort belt-and-suspenders stop signal via ~/.freefall/stop."""
    stop_path = Path.home() / ".freefall" / "stop"
    try:
        stop_path.parent.mkdir(parents=True, exist_ok=True)
        stop_path.touch(exist_ok=True)
    except OSError:
        pass


def _parse_plain_line(line: str) -> dict[str, Any] | None:
    """Best-effort parser for non-JSON stdout lines from freefall-linux."""
    s = line.strip()
    if not s:
        return None
    if s.startswith("say: "):
        return {"event": "say", "text": s[5:].strip()}
    if s.startswith("stopped: "):
        return {"event": "stopped", "text": s[9:].strip()}
    if s.startswith("error: "):
        return {"event": "error", "message": s[7:].strip()}
    if s.startswith("session "):
        return {"event": "session", "text": s}
    if s.startswith("brain verified:"):
        return {"event": "log", "text": s, "level": "ok"}
    if s.startswith("log: ") or s.startswith("capture: "):
        return {"event": "log", "text": s}
    match = _PLAIN_CMD_RE.match(s)
    if match:
        cmd_id, ok_str, err = match.groups()
        return {
            "event": "command.result",
            "cmd_id": cmd_id,
            "ok": ok_str == "true",
            "error": (err or "").strip(),
        }
    return None


class IconButton(QPushButton):
    """Compact circular/rounded SVG icon button."""

    def __init__(
        self,
        icon_name: str,
        tooltip: str = "",
        *,
        size: int = 26,
        icon_size: int = 14,
        color: str = icons.INK2,
        hover_bg: str = "rgba(255, 255, 255, 22)",
        pressed_bg: str = "rgba(255, 255, 255, 36)",
        bg: str = "transparent",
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
        self.set_appearance(icon_name, color=color, bg=bg, hover_bg=hover_bg, pressed_bg=pressed_bg)

    def set_appearance(
        self,
        icon_name: str | None = None,
        *,
        color: str | None = None,
        bg: str = "transparent",
        hover_bg: str = "rgba(255, 255, 255, 22)",
        pressed_bg: str = "rgba(255, 255, 255, 36)",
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
            f"  border: none;"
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
        self.setFixedSize(34, 34)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)

    def set_state(self, state: str, private: bool) -> None:
        self._state = state
        self._private = private
        self.update()

    def set_phase(self, phase: float) -> None:
        self._phase = phase
        if self._state in ("listening", "thinking", "working", "connecting", "waiting"):
            self.update()

    def paintEvent(self, _event) -> None:  # noqa: N802
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
        cx, cy = self.width() / 2.0, self.height() / 2.0
        pulse = 0.5 + 0.5 * math.sin(self._phase * 2.0 * math.pi)

        accent = QColor(icons.state_color(self._state))
        if self._state in ("listening", "working", "connecting", "waiting"):
            glow_alpha = int(52 + 62 * pulse)
            glow_r = 14.5 + 2.4 * pulse
        elif self._state == "thinking":
            glow_alpha = int(42 + 40 * pulse)
            glow_r = 14.0 + 1.5 * pulse
        elif self._state in ("error", "done"):
            glow_alpha = 68
            glow_r = 14.5
        else:
            glow_alpha = 26
            glow_r = 13.5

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
            rr = 10.5 + 5.5 * pulse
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


class ConfirmRing(QWidget):
    """Amber countdown progress ring for confirm.request."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._remaining = 5.0
        self._total = 5.0
        self.setFixedSize(26, 26)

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
            "  background-color: #15171C;"
            "  border: 1px solid rgba(126, 175, 255, 110);"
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
            "QListWidget {"
            "  background: transparent;"
            "  border: none;"
            "  outline: none;"
            "}"
            "QListWidget::item {"
            "  border-radius: 7px;"
            "  padding: 2px;"
            "}"
            "QListWidget::item:selected {"
            "  background-color: rgba(126, 175, 255, 48);"
            "}"
            "QListWidget::item:hover {"
            "  background-color: rgba(255, 255, 255, 16);"
            "}"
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
            empty_item.setSizeHint(QSize(max(120, width - 16), 34))
            empty_lbl = QLabel("No matching apps")
            empty_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
            empty_lbl.setStyleSheet("color: #6D7380; font-size: 11px;")
            self.list_widget.addItem(empty_item)
            self.list_widget.setItemWidget(empty_item, empty_lbl)
            self.setFixedSize(max(200, width), 44)
            return

        fallback_icon = icons.ui_icon("terminal", icons.INK3, 18)
        visible_count = min(len(entries), 60)
        for entry in entries[:visible_count]:
            item = QListWidgetItem()
            item.setData(Qt.ItemDataRole.UserRole, entry.exec_token)
            item.setSizeHint(QSize(max(120, width - 16), 34))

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
        row_h = 34
        height = min(240, max(44, min(visible_count, 7) * row_h + 12))
        self.setFixedSize(max(200, width), height)

    def move_selection(self, delta: int) -> None:
        count = self.list_widget.count()
        if count == 0 or not self._entries:
            return
        cur = self.list_widget.currentRow()
        if cur < 0:
            nxt = 0
        else:
            nxt = max(0, min(count - 1, cur + delta))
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


class SettingsDialog(QDialog):
    """Settings modal for provider, decider, voice STT, API key (0600 secrets.env), and max width."""

    def __init__(
        self,
        cfg: dict[str, Any],
        *,
        focus_key: bool = False,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("Freefall Settings")
        self.setWindowIcon(icons.app_icon(64))
        self.setModal(True)
        self.setMinimumWidth(440)
        self._saved_config: dict[str, Any] | None = None
        self._pii_padding = config_store.clamp_pii_padding(
            cfg.get("pii_redaction_padding", config_store.DEFAULT_PII_PADDING)
        )
        self._pii_proc: QProcess | None = None
        self._pii_stdout_buf = ""
        self._pii_stderr_lines: list[str] = []
        self._pii_last_error = ""
        self._pii_action = ""
        self._pii_closing = False

        self.setStyleSheet(
            """
            QDialog {
                background-color: #1E2028;
                color: #F3F4F7;
            }
            QLabel {
                color: #F3F4F7;
                font-size: 12px;
            }
            QLabel#muted {
                color: #A4A9B5;
                font-size: 11px;
            }
            QLabel#errorLabel {
                color: #FF5577;
                font-size: 11px;
            }
            QComboBox, QLineEdit, QSpinBox, QDoubleSpinBox {
                background-color: #15171C;
                color: #F3F4F7;
                border: 1px solid rgba(255, 255, 255, 34);
                border-radius: 8px;
                padding: 7px 10px;
                font-size: 12px;
            }
            QComboBox:focus, QLineEdit:focus, QSpinBox:focus, QDoubleSpinBox:focus {
                border: 1px solid rgba(255, 114, 70, 180);
            }
            QComboBox QAbstractItemView {
                background-color: #15171C;
                color: #F3F4F7;
                selection-background-color: rgba(255, 114, 70, 90);
                border: 1px solid rgba(255, 255, 255, 34);
            }
            QCheckBox {
                color: #A4A9B5;
                font-size: 11px;
                spacing: 6px;
            }
            QPushButton#primary {
                background-color: #FF7246;
                color: #FFFFFF;
                border: none;
                border-radius: 8px;
                padding: 7px 16px;
                font-size: 12px;
                font-weight: 600;
            }
            QPushButton#primary:hover {
                background-color: #FF885F;
            }
            QPushButton#secondary {
                background-color: rgba(255, 255, 255, 18);
                color: #F3F4F7;
                border: 1px solid rgba(255, 255, 255, 28);
                border-radius: 8px;
                padding: 7px 14px;
                font-size: 12px;
            }
            QPushButton#secondary:hover {
                background-color: rgba(255, 255, 255, 30);
            }
            """
        )

        root = QVBoxLayout(self)
        root.setContentsMargins(18, 16, 18, 16)
        root.setSpacing(12)

        header = QHBoxLayout()
        logo = QLabel()
        logo.setPixmap(icons.app_pixmap(22))
        title = QLabel("Freefall Settings")
        title.setStyleSheet("font-size: 15px; font-weight: 600;")
        header.addWidget(logo)
        header.addSpacing(6)
        header.addWidget(title)
        header.addStretch()
        root.addLayout(header)

        # Provider
        prov_lbl = QLabel("Model Provider")
        prov_lbl.setStyleSheet("font-weight: 600;")
        self.provider_box = QComboBox()
        self.provider_box.setEditable(True)
        for preset in PROVIDER_PRESETS:
            self.provider_box.addItem(preset)
        self.provider_box.setCurrentText(str(cfg.get("provider", config_store.DEFAULT_PROVIDER)))
        root.addWidget(prov_lbl)
        root.addWidget(self.provider_box)

        # Decider
        dec_lbl = QLabel("Safety Decider")
        dec_lbl.setStyleSheet("font-weight: 600;")
        self.decider_box = QComboBox()
        self.decider_box.setEditable(True)
        for preset in DECIDER_PRESETS:
            self.decider_box.addItem(preset)
        self.decider_box.setCurrentText(str(cfg.get("decider", config_store.DEFAULT_DECIDER)))
        root.addWidget(dec_lbl)
        root.addWidget(self.decider_box)

        # Voice input (STT model + language)
        stt_lbl = QLabel("Voice Input (STT Model)")
        stt_lbl.setStyleSheet("font-weight: 600;")
        self.stt_box = QComboBox()
        self.stt_box.setEditable(True)
        for preset in STT_PRESETS:
            self.stt_box.addItem(preset)
        self.stt_box.setCurrentText(str(cfg.get("stt", config_store.DEFAULT_STT)))
        root.addWidget(stt_lbl)
        root.addWidget(self.stt_box)

        lang_row = QHBoxLayout()
        lang_lbl = QLabel("Voice Language")
        lang_lbl.setStyleSheet("font-weight: 600;")
        self.stt_lang_box = QComboBox()
        for code, label in STT_LANGUAGES:
            self.stt_lang_box.addItem(label, code)
        cur_lang = str(cfg.get("stt_language", config_store.DEFAULT_STT_LANGUAGE)).strip()
        lang_idx = self.stt_lang_box.findData(cur_lang)
        self.stt_lang_box.setCurrentIndex(lang_idx if lang_idx >= 0 else 0)
        self.stt_lang_box.setFixedWidth(180)
        lang_row.addWidget(lang_lbl)
        lang_row.addStretch()
        lang_row.addWidget(self.stt_lang_box)
        root.addLayout(lang_row)

        # OpenRouter API key
        key_lbl = QLabel("OpenRouter API Key")
        key_lbl.setStyleSheet("font-weight: 600;")
        self.key_input = QLineEdit()
        self.key_input.setEchoMode(QLineEdit.EchoMode.Password)
        status = config_store.secret_status("OPENROUTER_API_KEY")
        if status.source == "file":
            self.key_input.setPlaceholderText(f"Saved ({status.masked}) — leave blank to keep")
        elif status.source == "env":
            self.key_input.setPlaceholderText(f"Using environment ({status.masked})")
        else:
            self.key_input.setPlaceholderText("sk-or-v1-...")
        key_hint = QLabel(
            "Stored in ~/.config/freefall/secrets.env with mode 0600 (never passed on argv)."
        )
        key_hint.setObjectName("muted")
        key_hint.setWordWrap(True)

        self.remove_key_cb = QCheckBox("Remove saved OpenRouter API key")
        file_has_key = False
        try:
            file_has_key = bool(config_store.read_secrets().get("OPENROUTER_API_KEY"))
        except (OSError, ValueError):
            file_has_key = False
        self.remove_key_cb.setEnabled(file_has_key)
        self.remove_key_cb.toggled.connect(self._on_remove_toggled)

        root.addWidget(key_lbl)
        root.addWidget(self.key_input)
        root.addWidget(key_hint)
        root.addWidget(self.remove_key_cb)

        # Max screenshot width
        width_row = QHBoxLayout()
        width_lbl = QLabel("Max Screenshot Width")
        width_lbl.setStyleSheet("font-weight: 600;")
        width_hint = QLabel("1280 for faster models, 1920 default")
        width_hint.setObjectName("muted")
        width_col = QVBoxLayout()
        width_col.setSpacing(2)
        width_col.addWidget(width_lbl)
        width_col.addWidget(width_hint)

        self.max_width_spin = QSpinBox()
        self.max_width_spin.setRange(config_store.MAX_WIDTH_MIN, config_store.MAX_WIDTH_MAX)
        self.max_width_spin.setSingleStep(64)
        self.max_width_spin.setSuffix(" px")
        self.max_width_spin.setValue(config_store.clamp_max_width(cfg.get("max_width", 1920)))
        self.max_width_spin.setFixedWidth(120)
        width_row.addLayout(width_col)
        width_row.addStretch()
        width_row.addWidget(self.max_width_spin)
        root.addLayout(width_row)

        # Local PII redaction
        pii_divider = QFrame()
        pii_divider.setFixedHeight(1)
        pii_divider.setStyleSheet("background-color: rgba(255, 255, 255, 22); border: none;")
        root.addWidget(pii_divider)

        pii_lbl = QLabel("Local PII Redaction")
        pii_lbl.setStyleSheet("font-weight: 600;")
        root.addWidget(pii_lbl)

        self.pii_checkbox = QCheckBox(
            "Redact sensitive info (PII) locally before sending screenshots"
        )
        self.pii_checkbox.setStyleSheet("color: #F3F4F7; font-size: 12px; spacing: 6px;")
        self.pii_checkbox.setChecked(
            config_store.normalize_pii_redaction(cfg.get("pii_redaction")) == "on"
        )
        root.addWidget(self.pii_checkbox)

        self.pii_model_box = QComboBox()
        self.pii_model_box.setEditable(True)
        for spec, label, _filename, _size in config_store.PII_MODEL_CHOICES:
            self.pii_model_box.addItem(f"{spec} — {label}", spec)
        cur_pii_model = str(cfg.get("pii_redaction_model", config_store.DEFAULT_PII_MODEL)).strip()
        pii_idx = self.pii_model_box.findData(cur_pii_model)
        if pii_idx >= 0:
            self.pii_model_box.setCurrentIndex(pii_idx)
        else:
            self.pii_model_box.setCurrentText(cur_pii_model or config_store.DEFAULT_PII_MODEL)
        self.pii_model_box.currentTextChanged.connect(lambda _text: self._refresh_pii_status())
        root.addWidget(self.pii_model_box)

        pii_ctrl_row = QHBoxLayout()
        pii_ctrl_row.setSpacing(8)
        thr_lbl = QLabel("Confidence")
        thr_lbl.setObjectName("muted")
        self.pii_threshold_spin = QDoubleSpinBox()
        self.pii_threshold_spin.setRange(0.01, 1.00)
        self.pii_threshold_spin.setSingleStep(0.05)
        self.pii_threshold_spin.setDecimals(2)
        self.pii_threshold_spin.setValue(
            min(1.00, max(0.01, config_store.clamp_pii_threshold(cfg.get("pii_redaction_threshold"))))
        )
        self.pii_threshold_spin.setFixedWidth(84)
        self.pii_status_label = QLabel("")
        self.pii_status_label.setObjectName("muted")
        self.pii_status_label.setWordWrap(True)
        self.pii_model_btn = QPushButton("Download Model")
        self.pii_model_btn.setObjectName("secondary")
        self.pii_model_btn.clicked.connect(self._on_pii_model_action)
        pii_ctrl_row.addWidget(thr_lbl)
        pii_ctrl_row.addWidget(self.pii_threshold_spin)
        pii_ctrl_row.addWidget(self.pii_status_label, 1)
        pii_ctrl_row.addWidget(self.pii_model_btn)
        root.addLayout(pii_ctrl_row)

        self.pii_license_label = QLabel(
            "Model: screenpipe/pii-image-redactor (CC BY-NC 4.0, non-commercial; "
            "downloaded on demand, runs locally)."
        )
        self.pii_license_label.setObjectName("muted")
        self.pii_license_label.setWordWrap(True)
        root.addWidget(self.pii_license_label)

        self._refresh_pii_status()

        self.error_label = QLabel("")
        self.error_label.setObjectName("errorLabel")
        self.error_label.setWordWrap(True)
        self.error_label.setVisible(False)
        root.addWidget(self.error_label)

        buttons = QHBoxLayout()
        buttons.addStretch()
        cancel_btn = QPushButton("Cancel")
        cancel_btn.setObjectName("secondary")
        cancel_btn.clicked.connect(self.reject)
        save_btn = QPushButton("Save")
        save_btn.setObjectName("primary")
        save_btn.setDefault(True)
        save_btn.clicked.connect(self._on_save)
        buttons.addWidget(cancel_btn)
        buttons.addWidget(save_btn)
        root.addLayout(buttons)

        if focus_key:
            self.key_input.setFocus()

    def _on_remove_toggled(self, checked: bool) -> None:
        self.key_input.setEnabled(not checked)
        if checked:
            self.key_input.clear()

    def _selected_pii_model(self) -> str:
        text = self.pii_model_box.currentText().strip()
        idx = self.pii_model_box.findText(text)
        if idx >= 0:
            data = self.pii_model_box.itemData(idx)
            if isinstance(data, str) and data.strip():
                return data.strip()
        return text or config_store.DEFAULT_PII_MODEL

    @staticmethod
    def _is_catalog_pii_model(spec: str) -> bool:
        return any(spec == item_spec for item_spec, _, _, _ in config_store.PII_MODEL_CHOICES)

    def _refresh_pii_status(self) -> None:
        if self._pii_proc is not None:
            return
        spec = self._selected_pii_model()
        is_catalog = self._is_catalog_pii_model(spec)
        installed = config_store.pii_model_installed(spec)
        if is_catalog:
            self.pii_model_btn.setEnabled(True)
            if installed:
                self.pii_status_label.setText("Installed")
                self.pii_model_btn.setText("Remove Model")
            else:
                self.pii_status_label.setText("Not downloaded")
                self.pii_model_btn.setText("Download Model")
        else:
            self.pii_model_btn.setEnabled(False)
            self.pii_model_btn.setText("Custom path")
            self.pii_status_label.setText("Local file ready" if installed else "Local file missing")

    def _on_pii_model_action(self) -> None:
        if self._pii_proc is not None:
            return
        spec = self._selected_pii_model()
        if not self._is_catalog_pii_model(spec):
            self._refresh_pii_status()
            return
        backend = _find_freefall_backend()
        if backend is None or not backend[2]:
            self.pii_status_label.setText("AppImage required to manage models")
            return
        program = backend[0]
        action = "remove" if config_store.pii_model_installed(spec) else "install"
        self._pii_action = action
        self._pii_stdout_buf = ""
        self._pii_stderr_lines = []
        self._pii_last_error = ""
        self.pii_model_btn.setEnabled(False)
        self.pii_model_box.setEnabled(False)
        self.pii_status_label.setText("Downloading 0%" if action == "install" else "Removing...")

        proc = QProcess(self)
        proc.setProcessChannelMode(QProcess.ProcessChannelMode.SeparateChannels)
        proc.readyReadStandardOutput.connect(self._on_pii_stdout_ready)
        proc.readyReadStandardError.connect(self._on_pii_stderr_ready)
        proc.errorOccurred.connect(self._on_pii_process_error)
        proc.finished.connect(self._on_pii_process_finished)
        self._pii_proc = proc
        proc.start(program, ["pii-model", action, spec])

    def _handle_pii_output_line(self, line: str) -> None:
        s = line.strip()
        if not s:
            return
        if s == "needs-runtime":
            self.pii_status_label.setText("ONNX runtime missing — rebuild AppImage")
        elif s.startswith("progress "):
            raw = s[len("progress "):].strip()
            try:
                pct = max(0, min(100, int(round(float(raw) * 100))))
                self.pii_status_label.setText(f"Downloading {pct}%")
            except ValueError:
                pass
        elif s == "ready":
            self.pii_status_label.setText("Installed")
            self.pii_model_btn.setText("Remove Model")
        elif s == "missing":
            self.pii_status_label.setText("Not downloaded")
            self.pii_model_btn.setText("Download Model")
        elif s.startswith("error "):
            self._pii_last_error = s[len("error "):].strip()
            self.pii_status_label.setText(f"Error: {self._pii_last_error}")

    def _on_pii_stdout_ready(self) -> None:
        if self._pii_proc is None:
            return
        chunk = bytes(self._pii_proc.readAllStandardOutput()).decode("utf-8", errors="replace")
        self._pii_stdout_buf += chunk
        while "\n" in self._pii_stdout_buf:
            line, self._pii_stdout_buf = self._pii_stdout_buf.split("\n", 1)
            self._handle_pii_output_line(line)

    def _on_pii_stderr_ready(self) -> None:
        if self._pii_proc is None:
            return
        chunk = bytes(self._pii_proc.readAllStandardError()).decode("utf-8", errors="replace")
        for line in chunk.splitlines():
            s = line.strip()
            if s:
                self._pii_stderr_lines.append(s)

    def _on_pii_process_error(self, error: QProcess.ProcessError) -> None:
        if self._pii_closing:
            return
        if error == QProcess.ProcessError.FailedToStart:
            self._pii_last_error = "failed to launch pii-model command"
            self.pii_status_label.setText(f"Error: {self._pii_last_error}")
            self._cleanup_pii_proc()

    def _on_pii_process_finished(self, exit_code: int, _exit_status: QProcess.ExitStatus) -> None:
        if self._pii_stdout_buf.strip():
            self._handle_pii_output_line(self._pii_stdout_buf)
            self._pii_stdout_buf = ""
        last_err = self._pii_last_error or (self._pii_stderr_lines[-1] if self._pii_stderr_lines else "")
        self._cleanup_pii_proc()
        if self._pii_closing:
            return
        if exit_code != 0:
            msg = last_err or f"exit code {exit_code}"
            self.pii_status_label.setText(f"Error: {msg}")
        else:
            self._refresh_pii_status()

    def _cleanup_pii_proc(self) -> None:
        proc = self._pii_proc
        self._pii_proc = None
        if proc is not None:
            proc.deleteLater()
        self.pii_model_box.setEnabled(True)
        self.pii_model_btn.setEnabled(self._is_catalog_pii_model(self._selected_pii_model()))

    def _stop_pii_process(self) -> None:
        self._pii_closing = True
        proc = self._pii_proc
        if proc is None:
            return
        if proc.state() != QProcess.ProcessState.NotRunning:
            proc.terminate()
            if not proc.waitForFinished(300):
                proc.kill()
                proc.waitForFinished(200)
        self._cleanup_pii_proc()

    def done(self, result: int) -> None:
        self._stop_pii_process()
        super().done(result)

    def closeEvent(self, event) -> None:  # noqa: N802
        self._stop_pii_process()
        super().closeEvent(event)

    def _on_save(self) -> None:
        provider = self.provider_box.currentText().strip() or config_store.DEFAULT_PROVIDER
        decider = self.decider_box.currentText().strip() or config_store.DEFAULT_DECIDER
        stt = self.stt_box.currentText().strip() or "off"
        stt_language = str(self.stt_lang_box.currentData() or "").strip()
        max_width = int(self.max_width_spin.value())
        pii_redaction = "on" if self.pii_checkbox.isChecked() else "off"
        pii_model = self._selected_pii_model()
        pii_threshold = round(float(self.pii_threshold_spin.value()), 2)
        new_key = self.key_input.text().strip()
        try:
            config_store.write_config(
                provider,
                decider,
                max_width,
                stt=stt,
                stt_language=stt_language,
                pii_redaction=pii_redaction,
                pii_redaction_model=pii_model,
                pii_redaction_threshold=pii_threshold,
                pii_redaction_padding=self._pii_padding,
            )
            if self.remove_key_cb.isChecked():
                config_store.write_secrets({"OPENROUTER_API_KEY": None})
            elif new_key:
                config_store.write_secrets({"OPENROUTER_API_KEY": new_key})
        except (OSError, ValueError) as exc:
            self.error_label.setText(f"Could not save settings: {exc}")
            self.error_label.setVisible(True)
            return
        self._saved_config = {
            "provider": provider,
            "decider": decider,
            "max_width": max_width,
            "stt": stt,
            "stt_language": stt_language,
            "pii_redaction": pii_redaction,
            "pii_redaction_model": pii_model,
            "pii_redaction_threshold": pii_threshold,
            "pii_redaction_padding": self._pii_padding,
        }
        self.accept()

    def saved_config(self) -> dict[str, Any] | None:
        return self._saved_config


class FreefallWindow(QWidget):
    """Frameless floating buddy pill with expandable command popover."""

    state_changed = Signal(str, bool)
    transcript_ready = Signal(int, str, str)

    def __init__(self, *, fake_default: bool = False, start_expanded: bool = False) -> None:
        super().__init__()
        self.setWindowTitle("Freefall")
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)

        self._cfg = self._load_config_safe()
        self._state = "idle"
        self._detail = ""
        self._mode = "dry-run"
        self._fake_mode = fake_default
        self._expanded = False
        self._running = False
        self._is_doctor = False
        self._drag_offset: QPoint | None = None
        self._stdout_buf = ""
        self._stderr_buf = ""
        self._stderr_lines: list[str] = []
        self._pending_confirm_id: str | None = None
        self._confirm_deadline = 0.0
        self._confirm_total = 5.0
        self._timeline_rows: list[QWidget] = []
        self._last_answer = ""
        self._answer_is_error = False

        self._process: QProcess | None = None
        self._anim_phase = 0.0
        self._anim_timer = QTimer(self)
        self._anim_timer.setInterval(65)
        self._anim_timer.timeout.connect(self._on_anim_tick)
        self._anim_timer.start()

        self._confirm_timer = QTimer(self)
        self._confirm_timer.setInterval(100)
        self._confirm_timer.timeout.connect(self._on_confirm_tick)

        self._recorder = voice_stt.VoiceRecorder()
        self._voice_recording = False
        self._voice_transcribing = False
        self._voice_gen = 0
        self._voice_timer = QTimer(self)
        self._voice_timer.setInterval(250)
        self._voice_timer.timeout.connect(self._on_voice_tick)
        self.transcript_ready.connect(self._on_transcript_ready)

        self._apps_cache: list[apps_catalog.AppEntry] = []
        self._apps_cache_ts = 0.0
        self._app_picker = AppPickerPopup(self)
        self._app_picker.app_selected.connect(self._on_app_picked)

        self._build_ui()
        self._refresh_key_banner()
        self._refresh_status_display()
        self.set_expanded(start_expanded, adjust_pos=False)
        self._place_top_right()

        # Esc cancels voice recording, closes app picker, or cancels confirm countdown.
        self._esc_shortcut = QShortcut(QKeySequence(Qt.Key.Key_Escape), self)
        self._esc_shortcut.activated.connect(self._on_escape_pressed)
        self._voice_ctrl_space = QShortcut(QKeySequence("Ctrl+Space"), self)
        self._voice_ctrl_space.activated.connect(self.toggle_voice_input)
        self._voice_f8 = QShortcut(QKeySequence(Qt.Key.Key_F8), self)
        self._voice_f8.activated.connect(self.toggle_voice_input)

    def _load_config_safe(self) -> dict[str, Any]:
        try:
            return config_store.read_config()
        except (OSError, ValueError):
            return {
                "provider": config_store.DEFAULT_PROVIDER,
                "decider": config_store.DEFAULT_DECIDER,
                "max_width": config_store.DEFAULT_MAX_WIDTH,
                "stt": config_store.DEFAULT_STT,
                "stt_language": config_store.DEFAULT_STT_LANGUAGE,
                "pii_redaction": config_store.DEFAULT_PII_REDACTION,
                "pii_redaction_model": config_store.DEFAULT_PII_MODEL,
                "pii_redaction_threshold": config_store.DEFAULT_PII_THRESHOLD,
                "pii_redaction_padding": config_store.DEFAULT_PII_PADDING,
            }

    def _is_private(self) -> bool:
        return self._mode == "background" and bool(self.private_input.text().strip())

    def _active_provider(self) -> str:
        return "fake:demo" if self._fake_mode else str(self._cfg.get("provider", config_store.DEFAULT_PROVIDER))

    def _active_decider(self) -> str:
        return "local" if self._fake_mode else str(self._cfg.get("decider", config_store.DEFAULT_DECIDER))

    def _build_ui(self) -> None:
        outer = QVBoxLayout(self)
        outer.setContentsMargins(SHADOW_MARGIN, SHADOW_MARGIN, SHADOW_MARGIN, SHADOW_MARGIN)
        outer.setSpacing(6)
        outer.setAlignment(Qt.AlignmentFlag.AlignTop | Qt.AlignmentFlag.AlignRight)

        # ---- 1. Compact Floating Buddy Pill ----
        self.pill = QFrame()
        self.pill.setObjectName("buddyPill")
        self.pill.setFixedHeight(PILL_HEIGHT)
        self.pill.setMinimumWidth(288)
        self.pill.setMaximumWidth(WINDOW_WIDTH)
        self.pill.setStyleSheet(_glass_card_style("buddyPill", PILL_HEIGHT // 2))
        _apply_shadow(self.pill, blur=20, y_offset=6, alpha=130)

        pill_row = QHBoxLayout(self.pill)
        pill_row.setContentsMargins(8, 0, 8, 0)
        pill_row.setSpacing(7)

        self.drop_badge = DropBadge(self.pill)
        pill_row.addWidget(self.drop_badge)

        text_col = QVBoxLayout()
        text_col.setContentsMargins(0, 4, 0, 5)
        text_col.setSpacing(1)
        text_col.setAlignment(Qt.AlignmentFlag.AlignVCenter)
        self.status_label = QLabel("Ready")
        self.status_label.setStyleSheet("font-size: 12.5px; font-weight: 600; color: #F3F4F7;")
        self.subtitle_label = QLabel("")
        self.subtitle_label.setStyleSheet("font-size: 10px; color: #A4A9B5;")
        self.subtitle_label.setMaximumWidth(155)
        text_col.addWidget(self.status_label)
        text_col.addWidget(self.subtitle_label)
        pill_row.addLayout(text_col, 1)

        self.pii_pill_badge = QLabel()
        self.pii_pill_badge.setFixedSize(20, 20)
        self.pii_pill_badge.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.pii_pill_badge.setPixmap(icons.ui_pixmap("shield", icons.LANDED, 13))
        self.pii_pill_badge.setToolTip("PII Shield ON — local screenshot redaction active")
        self.pii_pill_badge.setStyleSheet(
            "background-color: rgba(56, 201, 139, 36);"
            "border: 1px solid rgba(56, 201, 139, 130);"
            "border-radius: 10px;"
        )
        self.pii_pill_badge.setVisible(False)
        pill_row.addWidget(self.pii_pill_badge)

        self.pill_stop_btn = IconButton(
            "stop",
            "Stop current run",
            size=26,
            icon_size=11,
            color="#FFFFFF",
            bg=icons.CUTAWAY,
            hover_bg="#FF6B8A",
        )
        self.pill_stop_btn.setVisible(False)
        self.pill_stop_btn.clicked.connect(self.stop_run)
        pill_row.addWidget(self.pill_stop_btn)

        self.expand_btn = IconButton("expand", "Expand / collapse", size=26, icon_size=14, color=icons.INK2)
        self.expand_btn.clicked.connect(lambda: self.set_expanded(not self._expanded))
        pill_row.addWidget(self.expand_btn)

        self.settings_btn = IconButton("settings", "Settings", size=26, icon_size=14, color=icons.INK2)
        self.settings_btn.clicked.connect(lambda: self.open_settings(focus_key=False))
        pill_row.addWidget(self.settings_btn)

        self.hide_btn = IconButton("close", "Hide to system tray", size=24, icon_size=12, color=icons.INK3)
        self.hide_btn.clicked.connect(self.hide)
        pill_row.addWidget(self.hide_btn)

        outer.addWidget(self.pill, 0, Qt.AlignmentFlag.AlignRight)

        # ---- 2. Expandable Command Popover ----
        self.popover = QFrame()
        self.popover.setObjectName("commandPopover")
        self.popover.setFixedWidth(WINDOW_WIDTH)
        self.popover.setStyleSheet(_glass_card_style("commandPopover", 14))
        _apply_shadow(self.popover, blur=24, y_offset=8, alpha=145)

        pop = QVBoxLayout(self.popover)
        pop.setContentsMargins(12, 12, 12, 10)
        pop.setSpacing(9)

        # Missing API key banner
        self.key_banner = QFrame()
        self.key_banner.setObjectName("keyBanner")
        self.key_banner.setStyleSheet(
            "QFrame#keyBanner {"
            "  background-color: #15171C;"
            "  border: 1px solid rgba(255, 187, 46, 150);"
            "  border-radius: 10px;"
            "}"
        )
        kb = QHBoxLayout(self.key_banner)
        kb.setContentsMargins(10, 8, 8, 8)
        kb.setSpacing(8)
        kb_icon = QLabel()
        kb_icon.setPixmap(icons.ui_pixmap("alert", icons.HOLD, 15))
        self.key_banner_label = QLabel("Missing API key")
        self.key_banner_label.setStyleSheet("font-size: 11.5px; color: #F3F4F7;")
        self.key_banner_label.setWordWrap(True)
        set_key_btn = QPushButton("Set API Key")
        set_key_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        set_key_btn.setStyleSheet(
            "QPushButton {"
            "  background-color: #FFBB2E;"
            "  color: #15171C;"
            "  border: none;"
            "  border-radius: 7px;"
            "  padding: 5px 9px;"
            "  font-size: 11px;"
            "  font-weight: 700;"
            "}"
            "QPushButton:hover { background-color: #FFC959; }"
        )
        set_key_btn.clicked.connect(lambda: self.open_settings(focus_key=True))
        kb.addWidget(kb_icon, 0, Qt.AlignmentFlag.AlignTop)
        kb.addWidget(self.key_banner_label, 1)
        kb.addWidget(set_key_btn, 0, Qt.AlignmentFlag.AlignVCenter)
        self.key_banner.setVisible(False)
        pop.addWidget(self.key_banner)

        # Prompt input bar
        self.prompt_frame = QFrame()
        self.prompt_frame.setObjectName("promptFrame")
        self.prompt_frame.setStyleSheet(
            "QFrame#promptFrame {"
            "  background-color: #15171C;"
            "  border: 1px solid rgba(255, 255, 255, 28);"
            "  border-radius: 10px;"
            "}"
        )
        pr = QHBoxLayout(self.prompt_frame)
        pr.setContentsMargins(10, 5, 5, 5)
        pr.setSpacing(6)
        self.prompt_input = QLineEdit()
        self.prompt_input.setPlaceholderText("Ask or speak a task...")
        self.prompt_input.setStyleSheet(
            "QLineEdit { background: transparent; border: none; color: #F3F4F7; font-size: 12.5px; padding: 3px 0; }"
        )
        self.prompt_input.returnPressed.connect(self.submit_prompt)
        self.mic_btn = IconButton(
            "mic",
            "Speak a task (Ctrl+Space or F8)",
            size=30,
            icon_size=15,
            color=icons.INK2,
            hover_bg="rgba(255, 255, 255, 24)",
            pressed_bg="rgba(255, 255, 255, 36)",
            radius=8,
        )
        self.mic_btn.clicked.connect(self.toggle_voice_input)
        self.send_btn = IconButton(
            "send",
            "Send",
            size=30,
            icon_size=15,
            color="#FFFFFF",
            bg=icons.CANOPY,
            hover_bg="#FF885F",
            pressed_bg=icons.CANOPY_DEEP,
            radius=8,
        )
        self.send_btn.clicked.connect(self._on_send_or_stop_clicked)
        pr.addWidget(self.prompt_input, 1)
        pr.addWidget(self.mic_btn)
        pr.addWidget(self.send_btn)
        pop.addWidget(self.prompt_frame)

        # Mode segmented pills + Fake chip
        mode_row = QHBoxLayout()
        mode_row.setSpacing(4)
        self._mode_group = QButtonGroup(self)
        self._mode_group.setExclusive(True)
        self._mode_buttons: dict[str, QPushButton] = {}
        for key, label in (("dry-run", "Dry-run"), ("background", "Background"), ("guide", "Guide")):
            btn = QPushButton(label)
            btn.setCheckable(True)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.setFixedHeight(26)
            btn.clicked.connect(lambda _checked, m=key: self._set_mode(m))
            self._mode_group.addButton(btn)
            self._mode_buttons[key] = btn
            mode_row.addWidget(btn, 1)
        self._mode_buttons["dry-run"].setChecked(True)

        self.fake_chip = QPushButton("Fake")
        self.fake_chip.setCheckable(True)
        self.fake_chip.setChecked(self._fake_mode)
        self.fake_chip.setCursor(Qt.CursorShape.PointingHandCursor)
        self.fake_chip.setFixedHeight(26)
        self.fake_chip.setToolTip("Offline demo mode (fake:demo + local, no API key needed)")
        self.fake_chip.toggled.connect(self._on_fake_toggled)
        mode_row.addWidget(self.fake_chip)
        pop.addLayout(mode_row)
        self._style_mode_buttons()

        # Private app input (visible when Background mode is selected)
        self.private_row = QFrame()
        self.private_row.setObjectName("privateRow")
        self.private_row.setStyleSheet(
            "QFrame#privateRow {"
            "  background-color: #15171C;"
            "  border: 1px solid rgba(126, 175, 255, 80);"
            "  border-radius: 8px;"
            "}"
        )
        priv_layout = QHBoxLayout(self.private_row)
        priv_layout.setContentsMargins(8, 3, 4, 3)
        priv_layout.setSpacing(6)
        priv_icon = QLabel()
        priv_icon.setPixmap(icons.ui_pixmap("lock", icons.SKY, 13))
        self.private_input = QLineEdit()
        self.private_input.setPlaceholderText("Search or type target app (e.g. firefox, pid:1234)")
        self.private_input.setStyleSheet(
            "QLineEdit { background: transparent; border: none; color: #F3F4F7; font-size: 11.5px; padding: 2px 0; }"
        )
        self.private_input.textChanged.connect(self._on_private_text_changed)
        self.private_input.installEventFilter(self)
        self.private_chevron_btn = IconButton(
            "chevron-down",
            "Show installed apps",
            size=22,
            icon_size=13,
            color=icons.INK2,
            radius=6,
        )
        self.private_chevron_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.private_chevron_btn.clicked.connect(self._toggle_app_picker)
        priv_layout.addWidget(priv_icon)
        priv_layout.addWidget(self.private_input, 1)
        priv_layout.addWidget(self.private_chevron_btn)
        self.private_row.setVisible(False)
        pop.addWidget(self.private_row)

        # Consent banner
        self.consent_banner = QFrame()
        self.consent_banner.setObjectName("consentBanner")
        self.consent_banner.setStyleSheet(
            "QFrame#consentBanner {"
            "  background-color: #15171C;"
            "  border: 1px solid rgba(255, 187, 46, 150);"
            "  border-radius: 10px;"
            "}"
        )
        cb = QVBoxLayout(self.consent_banner)
        cb.setContentsMargins(10, 8, 10, 8)
        cb.setSpacing(6)
        cb_head = QHBoxLayout()
        cb_icon = QLabel()
        cb_icon.setPixmap(icons.ui_pixmap("shield", icons.HOLD, 14))
        cb_title = QLabel("Allow sharing with these recipients?")
        cb_title.setStyleSheet("font-size: 11.5px; font-weight: 600;")
        cb_head.addWidget(cb_icon)
        cb_head.addWidget(cb_title, 1)
        cb.addLayout(cb_head)
        self.consent_recipients_label = QLabel("")
        self.consent_recipients_label.setStyleSheet("font-size: 11px; color: #A4A9B5;")
        self.consent_recipients_label.setWordWrap(True)
        cb.addWidget(self.consent_recipients_label)
        cb_btns = QHBoxLayout()
        cb_btns.addStretch()
        consent_cancel = QPushButton("Cancel")
        consent_cancel.setCursor(Qt.CursorShape.PointingHandCursor)
        consent_cancel.setStyleSheet(self._pill_btn_style(filled=True, text_color=icons.INK))
        consent_cancel.clicked.connect(lambda: self._reply_consent(False))
        consent_allow = QPushButton("Allow")
        consent_allow.setCursor(Qt.CursorShape.PointingHandCursor)
        consent_allow.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        consent_allow.setAutoDefault(False)
        consent_allow.setDefault(False)
        consent_allow.setStyleSheet(self._pill_btn_style(filled=True, bg=icons.CANOPY, text_color="#FFFFFF"))
        consent_allow.clicked.connect(lambda: self._reply_consent(True))
        cb_btns.addWidget(consent_cancel)
        cb_btns.addWidget(consent_allow)
        cb.addLayout(cb_btns)
        self.consent_banner.setVisible(False)
        pop.addWidget(self.consent_banner)

        # Confirm countdown pill (click-only Allow now; no Return shortcut!)
        self.confirm_banner = QFrame()
        self.confirm_banner.setObjectName("confirmBanner")
        self.confirm_banner.setStyleSheet(
            "QFrame#confirmBanner {"
            "  background-color: #15171C;"
            "  border: 1px solid rgba(255, 187, 46, 170);"
            "  border-radius: 17px;"
            "}"
        )
        cf = QHBoxLayout(self.confirm_banner)
        cf.setContentsMargins(6, 5, 6, 5)
        cf.setSpacing(7)
        self.confirm_ring = ConfirmRing(self.confirm_banner)
        self.confirm_summary_label = QLabel("")
        self.confirm_summary_label.setStyleSheet("font-size: 11.5px; font-weight: 600; color: #F3F4F7;")
        self.confirm_summary_label.setWordWrap(True)
        confirm_cancel = QPushButton("Cancel")
        confirm_cancel.setCursor(Qt.CursorShape.PointingHandCursor)
        confirm_cancel.setAutoDefault(False)
        confirm_cancel.setDefault(False)
        confirm_cancel.setStyleSheet(self._pill_btn_style(filled=True, text_color=icons.INK))
        confirm_cancel.clicked.connect(lambda: self._reply_confirm(False))
        self.confirm_allow_btn = QPushButton("Allow now")
        self.confirm_allow_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.confirm_allow_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.confirm_allow_btn.setAutoDefault(False)
        self.confirm_allow_btn.setDefault(False)
        self.confirm_allow_btn.setStyleSheet(
            self._pill_btn_style(filled=False, text_color=icons.CANOPY)
        )
        self.confirm_allow_btn.clicked.connect(lambda: self._reply_confirm(True))
        cf.addWidget(self.confirm_ring)
        cf.addWidget(self.confirm_summary_label, 1)
        cf.addWidget(confirm_cancel)
        cf.addWidget(self.confirm_allow_btn)
        self.confirm_banner.setVisible(False)
        pop.addWidget(self.confirm_banner)

        # Live Answer / Say card
        self.answer_card = QFrame()
        self.answer_card.setObjectName("answerCard")
        self.answer_card.setStyleSheet(
            "QFrame#answerCard {"
            "  background-color: #15171C;"
            "  border: 1px solid rgba(255, 255, 255, 22);"
            "  border-radius: 10px;"
            "}"
        )
        ac = QVBoxLayout(self.answer_card)
        ac.setContentsMargins(10, 8, 10, 8)
        ac.setSpacing(5)
        ac_head = QHBoxLayout()
        self.answer_title = QLabel("Answer")
        self.answer_title.setStyleSheet("font-size: 10.5px; font-weight: 600; color: #A4A9B5;")
        self.copy_btn = IconButton("copy", "Copy text", size=22, icon_size=13, color=icons.INK2)
        self.copy_btn.clicked.connect(self._copy_answer)
        dismiss_btn = IconButton("x", "Dismiss", size=22, icon_size=11, color=icons.INK3)
        dismiss_btn.clicked.connect(lambda: self.answer_card.setVisible(False) or self._refit())
        ac_head.addWidget(self.answer_title)
        ac_head.addStretch()
        ac_head.addWidget(self.copy_btn)
        ac_head.addWidget(dismiss_btn)
        ac.addLayout(ac_head)
        self.answer_text = QLabel("")
        self.answer_text.setTextFormat(Qt.TextFormat.PlainText)
        self.answer_text.setWordWrap(True)
        self.answer_text.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.answer_text.setStyleSheet("font-size: 12px; color: #F3F4F7;")
        ac.addWidget(self.answer_text)
        self.answer_card.setVisible(False)
        pop.addWidget(self.answer_card)

        # Compact Step / Command Timeline
        self.timeline_scroll = QScrollArea()
        self.timeline_scroll.setWidgetResizable(True)
        self.timeline_scroll.setMaximumHeight(TIMELINE_MAX_HEIGHT)
        self.timeline_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.timeline_container = QWidget()
        self.timeline_container.setStyleSheet("background: transparent;")
        self.timeline_layout = QVBoxLayout(self.timeline_container)
        self.timeline_layout.setContentsMargins(2, 2, 2, 2)
        self.timeline_layout.setSpacing(4)
        self.timeline_layout.addStretch()
        self.timeline_scroll.setWidget(self.timeline_container)
        self.timeline_scroll.setVisible(False)
        pop.addWidget(self.timeline_scroll)

        # Subtle hairline divider
        divider = QFrame()
        divider.setFixedHeight(1)
        divider.setStyleSheet("background-color: rgba(255, 255, 255, 22); border: none;")
        pop.addWidget(divider)

        # Action footer
        footer = QHBoxLayout()
        footer.setContentsMargins(0, 0, 0, 0)
        footer.setSpacing(6)

        self.doctor_btn = QPushButton("Check System")
        self.doctor_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.doctor_btn.setIcon(icons.ui_icon("doctor", icons.SKY, 13))
        self.doctor_btn.setIconSize(QSize(13, 13))
        self.doctor_btn.setStyleSheet(
            "QPushButton {"
            "  background-color: rgba(255, 255, 255, 14);"
            "  color: #F3F4F7;"
            "  border: 1px solid rgba(255, 255, 255, 20);"
            "  border-radius: 7px;"
            "  padding: 4px 8px;"
            "  font-size: 11px;"
            "  font-weight: 500;"
            "}"
            "QPushButton:hover { background-color: rgba(255, 255, 255, 26); }"
        )
        self.doctor_btn.clicked.connect(self.run_doctor)
        footer.addWidget(self.doctor_btn)

        self.pii_popover_badge = QLabel("PII Shield")
        self.pii_popover_badge.setToolTip(
            "PII Shield ON — screenshots are redacted locally before leaving your device."
        )
        self.pii_popover_badge.setStyleSheet(
            "QLabel {"
            "  background-color: rgba(56, 201, 139, 36);"
            "  color: #38C98B;"
            "  border: 1px solid rgba(56, 201, 139, 130);"
            "  border-radius: 7px;"
            "  padding: 3px 6px;"
            "  font-size: 9.5px;"
            "  font-weight: 600;"
            "}"
        )
        self.pii_popover_badge.setVisible(False)
        footer.addWidget(self.pii_popover_badge)

        self.model_chip = QPushButton("")
        self.model_chip.setCursor(Qt.CursorShape.PointingHandCursor)
        self.model_chip.setToolTip("Click to change model & API key")
        self.model_chip.setStyleSheet(
            "QPushButton {"
            "  background-color: rgba(255, 255, 255, 10);"
            "  color: #A4A9B5;"
            "  border: 1px solid rgba(255, 255, 255, 18);"
            "  border-radius: 7px;"
            "  padding: 4px 8px;"
            "  font-size: 10.5px;"
            "}"
            "QPushButton:hover { color: #F3F4F7; background-color: rgba(255, 255, 255, 20); }"
        )
        self.model_chip.clicked.connect(lambda: self.open_settings(focus_key=False))
        footer.addWidget(self.model_chip, 1)

        self.quit_btn = IconButton("quit", "Quit Freefall", size=24, icon_size=13, color=icons.INK3)
        self.quit_btn.clicked.connect(self.quit_app)
        footer.addWidget(self.quit_btn)

        pop.addLayout(footer)
        outer.addWidget(self.popover, 0, Qt.AlignmentFlag.AlignRight)

    def _pill_btn_style(
        self,
        *,
        filled: bool,
        text_color: str,
        bg: str = "rgba(255, 255, 255, 22)",
    ) -> str:
        base_bg = bg if filled else "transparent"
        hover_bg = "rgba(255, 114, 70, 34)" if not filled else bg
        return (
            f"QPushButton {{"
            f"  background-color: {base_bg};"
            f"  color: {text_color};"
            f"  border: none;"
            f"  border-radius: 11px;"
            f"  padding: 4px 10px;"
            f"  font-size: 11px;"
            f"  font-weight: 600;"
            f"}}"
            f"QPushButton:hover {{ background-color: {hover_bg}; }}"
        )

    def _style_mode_buttons(self) -> None:
        for key, btn in self._mode_buttons.items():
            active = key == self._mode
            if active:
                btn.setStyleSheet(
                    "QPushButton {"
                    "  background-color: rgba(255, 114, 70, 215);"
                    "  color: #FFFFFF;"
                    "  border: none;"
                    "  border-radius: 7px;"
                    "  font-size: 11px;"
                    "  font-weight: 600;"
                    "  padding: 0 8px;"
                    "}"
                )
            else:
                btn.setStyleSheet(
                    "QPushButton {"
                    "  background-color: #15171C;"
                    "  color: #A4A9B5;"
                    "  border: 1px solid rgba(255, 255, 255, 20);"
                    "  border-radius: 7px;"
                    "  font-size: 11px;"
                    "  font-weight: 500;"
                    "  padding: 0 8px;"
                    "}"
                    "QPushButton:hover { color: #F3F4F7; background-color: rgba(255, 255, 255, 18); }"
                )
        if self._fake_mode:
            self.fake_chip.setStyleSheet(
                "QPushButton {"
                "  background-color: rgba(56, 201, 139, 55);"
                "  color: #38C98B;"
                "  border: 1px solid rgba(56, 201, 139, 150);"
                "  border-radius: 7px;"
                "  font-size: 11px;"
                "  font-weight: 600;"
                "  padding: 0 9px;"
                "}"
            )
        else:
            self.fake_chip.setStyleSheet(
                "QPushButton {"
                "  background-color: #15171C;"
                "  color: #9AA0AC;"
                "  border: 1px solid rgba(255, 255, 255, 18);"
                "  border-radius: 7px;"
                "  font-size: 11px;"
                "  font-weight: 500;"
                "  padding: 0 9px;"
                "}"
                "QPushButton:hover { color: #F3F4F7; }"
            )

    def _set_mode(self, mode: str) -> None:
        self._mode = mode
        is_bg = mode == "background"
        self.private_row.setVisible(is_bg)
        if is_bg:
            self._ensure_apps_catalog(refresh_running=True)
        else:
            self._hide_app_picker()
        self._style_mode_buttons()
        self._refresh_status_display()
        self._refit()

    def _on_fake_toggled(self, checked: bool) -> None:
        self._fake_mode = bool(checked)
        self._style_mode_buttons()
        self._refresh_key_banner()
        self._refresh_status_display()
        self._refit()

    def _active_stt(self) -> str:
        return str(self._cfg.get("stt", config_store.DEFAULT_STT)).strip() or "off"

    def _active_stt_language(self) -> str:
        return str(self._cfg.get("stt_language", config_store.DEFAULT_STT_LANGUAGE)).strip()

    def _active_pii_redaction(self) -> str:
        return config_store.normalize_pii_redaction(self._cfg.get("pii_redaction"))

    def _active_pii_model(self) -> str:
        return str(self._cfg.get("pii_redaction_model", config_store.DEFAULT_PII_MODEL)).strip() or config_store.DEFAULT_PII_MODEL

    def _active_pii_threshold(self) -> float:
        return config_store.clamp_pii_threshold(self._cfg.get("pii_redaction_threshold"))

    def _active_pii_padding(self) -> int:
        return config_store.clamp_pii_padding(self._cfg.get("pii_redaction_padding"))

    def _refresh_key_banner(self) -> None:
        if self._fake_mode:
            self.key_banner.setVisible(False)
            return
        provider = self._active_provider()
        ok, key_name = config_store.has_key_for_provider(provider)
        if not ok and key_name:
            self.key_banner_label.setText(f"{key_name} is not set for {config_store.short_model_name(provider)}.")
            self.key_banner.setVisible(True)
            return
        stt_key = voice_stt.stt_needs_key(self._active_stt())
        if stt_key and not config_store.secret_status(stt_key).is_set:
            self.key_banner_label.setText(f"{stt_key} is not set for voice input.")
            self.key_banner.setVisible(True)
            return
        self.key_banner.setVisible(False)

    def _refresh_status_display(self) -> None:
        word = config_store.STATE_DISPLAY_WORD.get(self._state, "Ready")
        private = self._is_private()
        self.status_label.setText(word)
        model_short = config_store.short_model_name(self._active_provider())
        self.model_chip.setText(model_short)
        subtitle = self._detail.strip() if self._detail.strip() else model_short
        metrics = self.subtitle_label.fontMetrics()
        self.subtitle_label.setText(metrics.elidedText(subtitle, Qt.TextElideMode.ElideRight, 150))
        self.drop_badge.set_state(self._state, private=private)
        pii_on = self._active_pii_redaction() == "on"
        self.pii_pill_badge.setVisible(pii_on)
        self.pii_popover_badge.setVisible(pii_on)

        self.pill_stop_btn.setVisible(self._running)
        if self._running:
            self.send_btn.set_appearance(
                "stop",
                color="#FFFFFF",
                bg=icons.CUTAWAY,
                hover_bg="#FF6B8A",
                pressed_bg="#D93256",
            )
            self.send_btn.setToolTip("Stop current run")
        else:
            self.send_btn.set_appearance(
                "send",
                color="#FFFFFF",
                bg=icons.CANOPY,
                hover_bg="#FF885F",
                pressed_bg=icons.CANOPY_DEEP,
            )
            self.send_btn.setToolTip("Send prompt")

        self.state_changed.emit(self._state, private)

    def _set_state(self, state: str, detail: str | None = None) -> None:
        self._state = state if state in config_store.CANONICAL_STATES else "idle"
        if detail is not None:
            self._detail = detail
        self._refresh_status_display()

    def _refit(self) -> None:
        self.popover.adjustSize()
        self.adjustSize()
        self._clamp_to_screen()

    def set_expanded(self, expanded: bool, *, adjust_pos: bool = True) -> None:
        old_right = self.x() + self.width()
        self._expanded = bool(expanded)
        if not self._expanded:
            self._hide_app_picker()
        self.popover.setVisible(self._expanded)
        self.expand_btn.set_appearance("collapse" if self._expanded else "expand", color=icons.INK2)
        self.adjustSize()
        if adjust_pos:
            self.move(old_right - self.width(), self.y())
            self._clamp_to_screen()

    def _place_top_right(self) -> None:
        screen = QGuiApplication.primaryScreen()
        if screen is None:
            return
        geo = screen.availableGeometry()
        self.adjustSize()
        x = geo.right() - self.width() - 16
        y = geo.top() + 18
        self.move(x, y)

    def _clamp_to_screen(self) -> None:
        screen = QGuiApplication.screenAt(self.geometry().center()) or QGuiApplication.primaryScreen()
        if screen is None:
            return
        geo = screen.availableGeometry()
        x = max(geo.left() + 4, min(self.x(), geo.right() - self.width() - 4))
        y = max(geo.top() + 4, min(self.y(), geo.bottom() - self.height() - 4))
        if x != self.x() or y != self.y():
            self.move(x, y)

    def _on_anim_tick(self) -> None:
        self._anim_phase = (self._anim_phase + 0.05) % 1.0
        self.drop_badge.set_phase(self._anim_phase)

    def _on_confirm_tick(self) -> None:
        if not self.confirm_banner.isVisible():
            self._confirm_timer.stop()
            return
        remaining = self._confirm_deadline - time.monotonic()
        if remaining <= 0:
            self._confirm_timer.stop()
            self._pending_confirm_id = None
            self.confirm_banner.setVisible(False)
            self._refit()
            return
        self.confirm_ring.set_progress(remaining, self._confirm_total)

    def _on_escape_pressed(self) -> None:
        if self._voice_recording or self._voice_transcribing:
            self.stop_voice_input(cancel=True)
            return
        if self._app_picker.isVisible():
            self._hide_app_picker()
            return
        if self.confirm_banner.isVisible():
            self._reply_confirm(False)

    # ---- Installed Apps Picker (Background Mode) ----
    def _ensure_apps_catalog(self, *, refresh_running: bool = False) -> list[apps_catalog.AppEntry]:
        now = time.monotonic()
        if not self._apps_cache or (now - self._apps_cache_ts) >= APPS_CACHE_TTL_S:
            self._apps_cache = apps_catalog.discover_installed_apps()
            self._apps_cache_ts = now
        elif refresh_running:
            self._apps_cache = apps_catalog.refresh_running_flags(self._apps_cache)
        return self._apps_cache

    def _show_app_picker(self, *, refresh_running: bool = False) -> None:
        if self._mode != "background" or not self.private_row.isVisible():
            return
        entries = self._ensure_apps_catalog(refresh_running=refresh_running)
        filtered = apps_catalog.filter_apps(entries, self.private_input.text())
        width = max(240, self.private_row.width())
        self._app_picker.populate(filtered, width)
        anchor = self.private_row.mapToGlobal(QPoint(0, self.private_row.height() + 4))
        screen = QGuiApplication.screenAt(anchor) or QGuiApplication.primaryScreen()
        if screen is not None:
            geo = screen.availableGeometry()
            x = max(geo.left() + 4, min(anchor.x(), geo.right() - self._app_picker.width() - 4))
            y = anchor.y()
            if y + self._app_picker.height() > geo.bottom() - 4:
                above_y = self.private_row.mapToGlobal(QPoint(0, 0)).y() - self._app_picker.height() - 4
                y = max(geo.top() + 4, above_y)
            anchor = QPoint(x, y)
        self._app_picker.move(anchor)
        self._app_picker.show()
        self._app_picker.raise_()

    def _hide_app_picker(self) -> None:
        if self._app_picker.isVisible():
            self._app_picker.hide()

    def _toggle_app_picker(self) -> None:
        if self._app_picker.isVisible():
            self._hide_app_picker()
        else:
            self.private_input.setFocus()
            self._show_app_picker(refresh_running=True)

    def _on_private_text_changed(self, _text: str) -> None:
        self._refresh_status_display()
        if self._mode == "background" and self.private_input.hasFocus():
            self._show_app_picker(refresh_running=False)

    def _on_app_picked(self, exec_token: str) -> None:
        self.private_input.blockSignals(True)
        self.private_input.setText(exec_token)
        self.private_input.blockSignals(False)
        self._refresh_status_display()
        self._hide_app_picker()
        self.private_input.setFocus()

    def _on_private_focus_out(self) -> None:
        try:
            if not self.private_input.isVisible() or self.private_input.hasFocus():
                return
            if self._app_picker.isVisible() and self._app_picker.geometry().contains(QCursor.pos()):
                return
            self._hide_app_picker()
        except RuntimeError:
            pass

    def eventFilter(self, obj, event) -> bool:  # noqa: N802
        if obj is self.private_input:
            etype = event.type()
            if etype == QEvent.Type.MouseButtonPress:
                self._show_app_picker(refresh_running=True)
            elif etype == QEvent.Type.FocusIn:
                self._show_app_picker(refresh_running=True)
            elif etype == QEvent.Type.FocusOut:
                QTimer.singleShot(140, self._on_private_focus_out)
            elif etype == QEvent.Type.KeyPress:
                key = event.key()
                if key == Qt.Key.Key_Down:
                    if not self._app_picker.isVisible():
                        self._show_app_picker(refresh_running=True)
                    else:
                        self._app_picker.move_selection(1)
                    return True
                if key == Qt.Key.Key_Up and self._app_picker.isVisible():
                    self._app_picker.move_selection(-1)
                    return True
                if key in (Qt.Key.Key_Return, Qt.Key.Key_Enter) and self._app_picker.isVisible():
                    picked = self._app_picker.selected_exec_token()
                    if picked:
                        self._on_app_picked(picked)
                    else:
                        self._hide_app_picker()
                    return True
                if key == Qt.Key.Key_Escape and self._app_picker.isVisible():
                    self._hide_app_picker()
                    return True
        return super().eventFilter(obj, event)

    # ---- Voice Input (STT) ----
    def _set_mic_idle_appearance(self) -> None:
        self.mic_btn.setEnabled(not self._voice_transcribing)
        self.mic_btn.set_appearance(
            "mic",
            color=icons.INK2,
            bg="transparent",
            hover_bg="rgba(255, 255, 255, 24)",
            pressed_bg="rgba(255, 255, 255, 36)",
        )
        self.mic_btn.setToolTip("Speak a task (Ctrl+Space or F8)")

    def toggle_voice_input(self) -> None:
        if self._voice_recording:
            self.stop_voice_input(cancel=False)
        else:
            self.start_voice_input()

    def start_voice_input(self) -> None:
        if self._running or self._voice_transcribing or self._voice_recording:
            return
        stt_spec = self._active_stt()
        try:
            vendor, _ = voice_stt.parse_stt_spec(stt_spec)
        except ValueError as exc:
            self._show_answer(str(exc), title="Voice input", is_error=True)
            return
        if vendor == "off":
            self._show_answer(
                "Voice input is disabled in Settings (STT = off).",
                title="Voice input",
                is_error=True,
            )
            return
        key_name = voice_stt.stt_needs_key(stt_spec)
        if key_name and not config_store.secret_status(key_name).is_set:
            self._refresh_key_banner()
            self.set_expanded(True)
            self.open_settings(focus_key=True)
            return
        try:
            self._recorder.start()
        except voice_stt.SttError as exc:
            self._set_state("error", "Mic unavailable")
            self._show_answer(str(exc), title="Voice input", is_error=True)
            return
        self._voice_gen += 1
        self._voice_recording = True
        if not self._expanded:
            self.set_expanded(True)
        self.mic_btn.set_appearance(
            "stop",
            color="#FFFFFF",
            bg=icons.CUTAWAY,
            hover_bg="#FF6B8A",
            pressed_bg="#D93256",
        )
        self.mic_btn.setToolTip("Stop & transcribe (Esc to cancel)")
        self._set_state("listening", "Listening… 0:00 · Esc cancels")
        self._voice_timer.start()

    def _on_voice_tick(self) -> None:
        if not self._voice_recording:
            self._voice_timer.stop()
            return
        elapsed = self._recorder.elapsed_seconds()
        secs = int(elapsed)
        mins, rem = divmod(secs, 60)
        self._set_state("listening", f"Listening… {mins}:{rem:02d} · Esc cancels")
        if elapsed >= voice_stt.MAX_RECORD_SECONDS:
            self.stop_voice_input(cancel=False)

    def stop_voice_input(self, *, cancel: bool = False) -> None:
        self._voice_timer.stop()
        if cancel:
            self._voice_gen += 1
            if self._voice_recording:
                self._voice_recording = False
                self._recorder.cancel()
            self._voice_transcribing = False
            self._set_mic_idle_appearance()
            self._set_state("idle", "")
            return
        if not self._voice_recording:
            return
        self._voice_recording = False
        wav_path = self._recorder.stop()
        if wav_path is None:
            self._set_mic_idle_appearance()
            self._set_state("idle", "No speech captured")
            return
        gen = self._voice_gen
        self._voice_transcribing = True
        self.mic_btn.setEnabled(False)
        self.mic_btn.set_appearance(
            "mic",
            color=icons.INK3,
            bg="rgba(255, 255, 255, 14)",
        )
        self._set_state("thinking", "Transcribing…")
        stt_spec = self._active_stt()
        lang = self._active_stt_language()
        env = config_store.build_child_env(
            provider=self._active_provider(),
            decider=self._active_decider(),
            stt=stt_spec,
            stt_language=lang,
        )

        def _worker() -> None:
            text = ""
            err = ""
            try:
                text = voice_stt.transcribe_file(wav_path, stt_spec, language=lang, env=env)
            except (voice_stt.SttError, ValueError, OSError) as exc:
                err = str(exc)
            finally:
                try:
                    wav_path.unlink(missing_ok=True)
                except OSError:
                    pass
            self.transcript_ready.emit(gen, text, err)

        threading.Thread(target=_worker, name="freefall-stt", daemon=True).start()

    def _on_transcript_ready(self, gen: int, text: str, err: str) -> None:
        if gen != self._voice_gen:
            return
        self._voice_transcribing = False
        self._set_mic_idle_appearance()
        if err:
            self._set_state("error", "Voice error")
            self._show_answer(err, title="Voice input", is_error=True)
            return
        cleaned = text.strip()
        if not cleaned:
            self._set_state("idle", "No speech detected")
            self._show_answer("No speech detected.", title="Voice input", is_error=False)
            return
        self.prompt_input.setText(cleaned)
        if self._mode == "background" and not self.private_input.text().strip():
            self._set_state("idle", "Select target app")
        self.submit_prompt()

    # ---- Dragging ----
    def mousePressEvent(self, event) -> None:  # noqa: N802
        if event.button() == Qt.MouseButton.LeftButton:
            pill_geo = self.pill.geometry()
            if pill_geo.contains(event.position().toPoint()):
                self._drag_offset = event.globalPosition().toPoint() - self.frameGeometry().topLeft()
                event.accept()
                return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event) -> None:  # noqa: N802
        if self._drag_offset is not None and (event.buttons() & Qt.MouseButton.LeftButton):
            self._hide_app_picker()
            target = event.globalPosition().toPoint() - self._drag_offset
            self.move(target)
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802
        if self._drag_offset is not None:
            self._drag_offset = None
            self._clamp_to_screen()
            event.accept()
            return
        super().mouseReleaseEvent(event)

    # ---- Answer & Timeline ----
    def _show_answer(self, text: str, *, title: str = "Answer", is_error: bool = False) -> None:
        self._last_answer = text
        self._answer_is_error = is_error
        self.answer_title.setText(title)
        self.answer_title.setStyleSheet(
            f"font-size: 10.5px; font-weight: 600; color: {icons.CUTAWAY if is_error else icons.INK2};"
        )
        self.answer_card.setStyleSheet(
            "QFrame#answerCard {"
            "  background-color: #15171C;"
            f"  border: 1px solid {'rgba(255, 85, 119, 130)' if is_error else 'rgba(255, 255, 255, 22)'};"
            "  border-radius: 10px;"
            "}"
        )
        self.answer_text.setText(text)
        self.answer_card.setVisible(True)
        if not self._expanded:
            self.set_expanded(True)
        else:
            self._refit()

    def _copy_answer(self) -> None:
        if not self._last_answer:
            return
        QApplication.clipboard().setText(self._last_answer)
        self.copy_btn.set_appearance("check", color=icons.LANDED)
        QTimer.singleShot(1100, lambda: self.copy_btn.set_appearance("copy", color=icons.INK2))

    def _clear_timeline(self) -> None:
        for row in self._timeline_rows:
            self.timeline_layout.removeWidget(row)
            row.deleteLater()
        self._timeline_rows.clear()
        self.timeline_scroll.setVisible(False)

    def _append_timeline(self, icon_name: str, color: str, tag: str, text: str) -> None:
        row = QWidget()
        layout = QHBoxLayout(row)
        layout.setContentsMargins(4, 2, 4, 2)
        layout.setSpacing(6)
        glyph = QLabel()
        glyph.setPixmap(icons.ui_pixmap(icon_name, color, 12))
        glyph.setFixedSize(14, 14)
        layout.addWidget(glyph, 0, Qt.AlignmentFlag.AlignTop)

        body = QLabel(f"<span style='color:#F3F4F7; font-weight:600;'>{self._escape_html(tag)}</span> "
                      f"<span style='color:#A4A9B5;'>{self._escape_html(text)}</span>" if tag else self._escape_html(text))
        body.setWordWrap(True)
        body.setStyleSheet("font-size: 11px; color: #A4A9B5;")
        layout.addWidget(body, 1)

        insert_pos = max(0, self.timeline_layout.count() - 1)
        self.timeline_layout.insertWidget(insert_pos, row)
        self._timeline_rows.append(row)
        if len(self._timeline_rows) > 40:
            old = self._timeline_rows.pop(0)
            self.timeline_layout.removeWidget(old)
            old.deleteLater()
        self.timeline_scroll.setVisible(True)
        # Keep newest step visible.
        QTimer.singleShot(
            10,
            lambda: self.timeline_scroll.verticalScrollBar().setValue(
                self.timeline_scroll.verticalScrollBar().maximum()
            ),
        )
        self._refit()

    @staticmethod
    def _escape_html(text: str) -> str:
        return (
            text.replace("&", "&amp;")
            .replace("<", "&lt;")
            .replace(">", "&gt;")
        )

    # ---- Settings ----
    def open_settings(self, *, focus_key: bool = False) -> None:
        dlg = SettingsDialog(self._cfg, focus_key=focus_key, parent=self)
        if dlg.exec() == QDialog.DialogCode.Accepted:
            saved = dlg.saved_config()
            if saved is not None:
                self._cfg = saved
                self._refresh_key_banner()
                self._refresh_status_display()
                self._refit()

    # ---- Process Execution ----
    def _on_send_or_stop_clicked(self) -> None:
        if self._running:
            self.stop_run()
        else:
            self.submit_prompt()

    def submit_prompt(self) -> None:
        if self._running or self._voice_transcribing:
            return
        text = self.prompt_input.text().strip()
        if not text:
            self.prompt_input.setFocus()
            return
        if self._mode == "background" and not self.private_input.text().strip():
            self._show_answer(
                "Background mode needs a target app name in the Private app field.",
                title="Target app required",
                is_error=True,
            )
            self.private_input.setFocus()
            return
        if not self._fake_mode:
            ok, key_name = config_store.has_key_for_provider(self._active_provider())
            if not ok and key_name:
                self._refresh_key_banner()
                self.set_expanded(True)
                self.open_settings(focus_key=True)
                return

        backend = _find_freefall_backend()
        if backend is None:
            self._set_state("error", "Freefall binary not found")
            self._show_answer(
                "Could not find Freefall-x86_64.AppImage or freefall-linux on PATH.\n"
                "Set FREEFALL_APPIMAGE or build the AppImage first.",
                title="Binary missing",
                is_error=True,
            )
            return

        program, prefix_args, _is_appimage = backend
        max_width = config_store.clamp_max_width(self._cfg.get("max_width", 1920))
        args = [
            *prefix_args,
            "--events-json",
            "--confirm-stdin",
            "--mode",
            self._mode,
            "--text",
            text,
            "--max-width",
            str(max_width),
        ]
        if self._fake_mode:
            args.append("--fake")
        if self._mode == "background":
            args.extend(["--private", self.private_input.text().strip()])

        child_env = config_store.build_child_env(
            provider=self._active_provider(),
            decider=self._active_decider(),
            stt=self._active_stt(),
            stt_language=self._active_stt_language(),
            pii_redaction=self._active_pii_redaction(),
            pii_redaction_model=self._active_pii_model(),
            pii_redaction_threshold=self._active_pii_threshold(),
            pii_redaction_padding=self._active_pii_padding(),
        )

        self._clear_timeline()
        self.answer_card.setVisible(False)
        self.consent_banner.setVisible(False)
        self.confirm_banner.setVisible(False)
        self._is_doctor = False
        self._set_state("connecting", "Starting...")
        self._start_process(program, args, child_env)

    def run_doctor(self) -> None:
        if self._running:
            self._show_answer("Wait for the current run to finish (or stop it) before running Doctor.", title="Busy")
            return
        backend = _find_freefall_backend()
        if backend is None:
            self._set_state("error", "Freefall binary not found")
            self._show_answer(
                "Could not find Freefall-x86_64.AppImage to run doctor.",
                title="Binary missing",
                is_error=True,
            )
            return
        program, _prefix_args, is_appimage = backend
        if not is_appimage:
            self._show_answer(
                "Doctor runs via the bundled AppImage. Set FREEFALL_APPIMAGE to run it.",
                title="Doctor unavailable",
                is_error=True,
            )
            return
        child_env = config_store.build_child_env(
            provider=self._active_provider(),
            decider=self._active_decider(),
            stt=self._active_stt(),
            stt_language=self._active_stt_language(),
            pii_redaction=self._active_pii_redaction(),
            pii_redaction_model=self._active_pii_model(),
            pii_redaction_threshold=self._active_pii_threshold(),
            pii_redaction_padding=self._active_pii_padding(),
        )
        self._clear_timeline()
        self.answer_card.setVisible(False)
        self._is_doctor = True
        self.set_expanded(True)
        self._set_state("thinking", "Running doctor...")
        self._start_process(program, ["doctor"], child_env)

    def _start_process(self, program: str, args: list[str], env_map: dict[str, str]) -> None:
        self._stdout_buf = ""
        self._stderr_buf = ""
        self._stderr_lines = []
        proc = QProcess(self)
        proc.setProcessChannelMode(QProcess.ProcessChannelMode.SeparateChannels)
        qenv = QProcessEnvironment()
        for k, v in env_map.items():
            qenv.insert(k, v)
        proc.setProcessEnvironment(qenv)
        proc.readyReadStandardOutput.connect(self._on_stdout_ready)
        proc.readyReadStandardError.connect(self._on_stderr_ready)
        proc.finished.connect(self._on_process_finished)
        proc.errorOccurred.connect(self._on_process_error)
        self._process = proc
        self._running = True
        self._refresh_status_display()
        proc.start(program, args)

    def _write_stdin_json(self, payload: dict[str, Any]) -> None:
        if self._process is None or self._process.state() != QProcess.ProcessState.Running:
            return
        data = (json.dumps(payload, separators=(",", ":")) + "\n").encode("utf-8")
        self._process.write(data)

    def _reply_consent(self, approved: bool) -> None:
        self.consent_banner.setVisible(False)
        self._write_stdin_json({"op": "consent", "approved": bool(approved)})
        self._append_timeline(
            "check" if approved else "x",
            icons.LANDED if approved else icons.CUTAWAY,
            "consent",
            "Approved" if approved else "Denied",
        )
        if not approved:
            self._set_state("paused", "Cancelled")
        self._refit()

    def _reply_confirm(self, approved: bool) -> None:
        self._confirm_timer.stop()
        self.confirm_banner.setVisible(False)
        payload: dict[str, Any] = {"op": "confirm", "approved": bool(approved)}
        if self._pending_confirm_id:
            payload["confirm_id"] = self._pending_confirm_id
        self._pending_confirm_id = None
        self._write_stdin_json(payload)
        self._append_timeline(
            "check" if approved else "x",
            icons.LANDED if approved else icons.HOLD,
            "confirm",
            "Allowed now" if approved else "Cancelled",
        )
        self._refit()

    def stop_run(self) -> None:
        if not self._running:
            return
        self._write_stdin_json({"op": "stop"})
        if not self._is_doctor:
            _touch_stop_file()
        self._set_state("paused", "Stopping...")
        proc = self._process
        if proc is not None and proc.state() == QProcess.ProcessState.Running:
            QTimer.singleShot(
                1800,
                lambda p=proc: p.terminate() if p.state() == QProcess.ProcessState.Running else None,
            )

    def _on_stdout_ready(self) -> None:
        if self._process is None:
            return
        chunk = bytes(self._process.readAllStandardOutput()).decode("utf-8", errors="replace")
        self._stdout_buf += chunk
        while "\n" in self._stdout_buf:
            line, self._stdout_buf = self._stdout_buf.split("\n", 1)
            self._handle_stdout_line(line)

    def _on_stderr_ready(self) -> None:
        if self._process is None:
            return
        chunk = bytes(self._process.readAllStandardError()).decode("utf-8", errors="replace")
        self._stderr_buf += chunk
        while "\n" in self._stderr_buf:
            line, self._stderr_buf = self._stderr_buf.split("\n", 1)
            cleaned = line.strip()
            if cleaned:
                self._stderr_lines.append(cleaned)
                if len(self._stderr_lines) > 25:
                    self._stderr_lines.pop(0)

    def _handle_stdout_line(self, line: str) -> None:
        s = line.strip()
        if not s:
            return
        if self._is_doctor:
            lower = s.lower()
            if any(tok in lower for tok in ("fail", "error", "missing")):
                self._append_timeline("x", icons.CUTAWAY, "", s)
            elif any(tok in lower for tok in ("warn", "optional")):
                self._append_timeline("alert", icons.HOLD, "", s)
            elif any(tok in lower for tok in ("ok", "pass", "ready", "available")):
                self._append_timeline("check", icons.LANDED, "", s)
            else:
                self._append_timeline("dot", icons.SKY, "", s)
            return

        event = config_store.parse_event_line(s)
        if event is None:
            event = _parse_plain_line(s)
        if event is None:
            return
        self._dispatch_event(event)

    def _dispatch_event(self, ev: dict[str, Any]) -> None:
        kind = ev.get("event", "")

        if kind in ("label", "label.updated", "computer.label.updated", "state"):
            raw = str(ev.get("label") or ev.get("state") or "")
            detail = str(ev.get("detail") or "")
            self._set_state(config_store.map_label_to_state(raw), detail or None)
            return

        if kind in ("session", "session.created"):
            detail = str(ev.get("session") or ev.get("text") or "Connected")
            provider = str(ev.get("provider") or "").strip()
            timeline_text = f"{detail} ({config_store.short_model_name(provider)})" if provider else detail
            self._set_state("thinking", config_store.short_model_name(provider) if provider else "Connected")
            self._append_timeline("dot", icons.SKY, "session", timeline_text)
            return

        if kind == "consent.required":
            recipients = ev.get("recipients") or []
            if isinstance(recipients, list):
                rec_text = "\n".join(f"• {r}" for r in recipients) if recipients else str(ev.get("text") or "")
            else:
                rec_text = str(recipients)
            self.consent_recipients_label.setText(rec_text or "Check recipients before continuing.")
            self.consent_banner.setVisible(True)
            self._set_state("waiting", "Consent required")
            self.set_expanded(True)
            return

        if kind == "confirm.request":
            raw_cid = ev.get("confirm_id") or ev.get("id")
            self._pending_confirm_id = str(raw_cid) if raw_cid else None
            summary = str(ev.get("summary") or ev.get("action") or "Proceed with action?")
            raw_secs = ev.get("countdown_s")
            if raw_secs is None:
                raw_secs = ev.get("seconds") or ev.get("timeout") or 5.0
            try:
                parsed_secs = float(raw_secs)
            except (TypeError, ValueError):
                parsed_secs = 0.0
            if not math.isfinite(parsed_secs):
                parsed_secs = 0.0
            seconds = max(1.0, min(60.0, parsed_secs)) if parsed_secs > 0 else 1.0
            self._confirm_total = seconds
            self._confirm_deadline = time.monotonic() + seconds
            self.confirm_summary_label.setText(summary)
            self.confirm_ring.set_progress(seconds, seconds)
            self.confirm_banner.setVisible(True)
            self._confirm_timer.start()
            self._set_state("waiting", summary)
            self.set_expanded(True)
            return

        if kind == "say":
            text = str(ev.get("text") or ev.get("message") or "").strip()
            if text:
                self._show_answer(text, title="Answer", is_error=False)
                self._append_timeline("dot", icons.SKY, "say", text)
            return

        if kind == "command.result":
            cmd_id = str(ev.get("cmd_id") or ev.get("id") or "cmd")
            ok = bool(ev.get("ok", True))
            err = str(ev.get("error") or ev.get("detail") or "").strip()
            self._append_timeline(
                "check" if ok else "x",
                icons.LANDED if ok else icons.CUTAWAY,
                cmd_id,
                err if err else ("ok" if ok else "failed"),
            )
            return

        if kind == "task.updated":
            state_raw = str(ev.get("state") or "")
            title = str(ev.get("title") or ev.get("detail") or "").strip()
            mapped = config_store.map_label_to_state(state_raw)
            if state_raw.lower() == "done":
                self._set_state("done", title or "Completed")
            elif state_raw.lower() == "stopped":
                self._set_state("paused", title or "Stopped")
            elif mapped != "idle":
                self._set_state(mapped, title or None)
            return

        if kind == "stopped":
            msg = str(ev.get("reason") or ev.get("text") or "Stopped")
            self._set_state("paused", msg)
            self._append_timeline("alert", icons.HOLD, "stopped", msg)
            return

        if kind == "done":
            exit_code = ev.get("exit_code", 0)
            if exit_code == 0 and self._state not in ("paused", "error"):
                self._set_state("done", "Completed")
            return

        if kind == "error":
            msg = str(ev.get("message") or ev.get("error") or "Unknown error").strip()
            self._set_state("error", msg)
            self._show_answer(msg, title="What happened", is_error=True)
            self._append_timeline("x", icons.CUTAWAY, "error", msg)
            return

        if kind == "log":
            msg = str(ev.get("text") or "").strip()
            if msg:
                level = ev.get("level")
                self._append_timeline(
                    "check" if level == "ok" else "dot",
                    icons.LANDED if level == "ok" else icons.INK3,
                    "",
                    msg,
                )

    def _on_process_error(self, error: QProcess.ProcessError) -> None:
        if error == QProcess.ProcessError.FailedToStart:
            self._running = False
            self._process = None
            self._set_state("error", "Failed to start")
            self._show_answer(
                "Could not launch the Freefall binary. Verify it is executable.",
                title="Launch failed",
                is_error=True,
            )

    def _on_process_finished(self, exit_code: int, _exit_status: QProcess.ExitStatus) -> None:
        self._pending_confirm_id = None
        if self._stdout_buf.strip():
            self._handle_stdout_line(self._stdout_buf)
            self._stdout_buf = ""
        if self._stderr_buf.strip():
            self._stderr_lines.append(self._stderr_buf.strip())
            self._stderr_buf = ""

        self._confirm_timer.stop()
        self.confirm_banner.setVisible(False)
        self.consent_banner.setVisible(False)
        self._running = False
        self._process = None

        if exit_code == 0:
            if self._is_doctor:
                self._set_state("done", "Doctor passed")
            elif self._state not in ("paused", "error"):
                self._set_state("done", "Done")
        else:
            err_tail = "\n".join(self._stderr_lines[-5:]).strip()
            if "unknown argument --events-json" in err_tail:
                err_tail = (
                    f"{err_tail}\n\n"
                    "This Freefall binary does not yet support --events-json / --confirm-stdin. "
                    "Rebuild the AppImage with the updated Linux client."
                )
            msg = err_tail or f"Exited with code {exit_code}."
            self._set_state("error", self._stderr_lines[-1] if self._stderr_lines else f"Exit {exit_code}")
            self._show_answer(msg, title="What happened", is_error=True)

        self._refresh_status_display()
        self._refit()

    def hideEvent(self, event) -> None:  # noqa: N802
        self._hide_app_picker()
        super().hideEvent(event)

    def shutdown_process(self) -> None:
        self._voice_gen += 1
        self._voice_timer.stop()
        self._voice_transcribing = False
        if self._voice_recording:
            self._voice_recording = False
            self._recorder.cancel()
        else:
            self._recorder.cleanup()
        self._hide_app_picker()
        proc = self._process
        if proc is None:
            return
        if proc.state() == QProcess.ProcessState.Running:
            self._write_stdin_json({"op": "stop"})
            proc.waitForBytesWritten(200)
            proc.closeWriteChannel()
            if not proc.waitForFinished(800):
                proc.terminate()
                if not proc.waitForFinished(1500):
                    proc.kill()
                    proc.waitForFinished(500)
        proc.deleteLater()
        self._process = None
        self._running = False

    def quit_app(self) -> None:
        self.shutdown_process()
        QApplication.quit()

    def closeEvent(self, event) -> None:  # noqa: N802
        self.shutdown_process()
        super().closeEvent(event)


class TrayController:
    """System tray integration mirroring live buddy state."""

    def __init__(self, window: FreefallWindow) -> None:
        self.window = window
        self.tray = QSystemTrayIcon(icons.drop_icon("idle", 22), window)
        self.tray.setToolTip("Freefall — Ready")

        menu = QMenu()
        show_act = QAction("Show / Hide Freefall", menu)
        show_act.triggered.connect(self.toggle_visibility)
        voice_act = QAction("Voice Prompt (Mic)", menu)
        voice_act.triggered.connect(self._start_voice_prompt)
        stop_act = QAction("Stop current run", menu)
        stop_act.triggered.connect(window.stop_run)
        settings_act = QAction("Settings...", menu)
        settings_act.triggered.connect(lambda: (window.show(), window.raise_(), window.open_settings()))
        doctor_act = QAction("Run Doctor", menu)
        doctor_act.triggered.connect(lambda: (window.show(), window.raise_(), window.run_doctor()))
        quit_act = QAction("Quit", menu)
        quit_act.triggered.connect(window.quit_app)

        menu.addAction(show_act)
        menu.addAction(voice_act)
        menu.addAction(stop_act)
        menu.addSeparator()
        menu.addAction(settings_act)
        menu.addAction(doctor_act)
        menu.addSeparator()
        menu.addAction(quit_act)

        self.tray.setContextMenu(menu)
        self.tray.activated.connect(self._on_activated)
        window.state_changed.connect(self._on_state_changed)
        self.tray.show()

    def _start_voice_prompt(self) -> None:
        self.window.show()
        self.window.raise_()
        self.window.activateWindow()
        self.window.set_expanded(True)
        self.window.start_voice_input()

    def toggle_visibility(self) -> None:
        if self.window.isVisible():
            self.window.hide()
        else:
            self.window.show()
            self.window.raise_()
            self.window.activateWindow()

    def _on_activated(self, reason: QSystemTrayIcon.ActivationReason) -> None:
        if reason in (
            QSystemTrayIcon.ActivationReason.Trigger,
            QSystemTrayIcon.ActivationReason.DoubleClick,
        ):
            self.toggle_visibility()

    def _on_state_changed(self, state: str, private: bool) -> None:
        self.tray.setIcon(icons.drop_icon(state, 22, private=private))
        word = config_store.STATE_DISPLAY_WORD.get(state, "Ready")
        suffix = " (Private)" if private else ""
        self.tray.setToolTip(f"Freefall — {word}{suffix}")


def _parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Freefall floating desktop GUI (Linux)")
    parser.add_argument("--wayland", action="store_true", help="Force native Wayland QPA instead of xcb")
    parser.add_argument("--fake", action="store_true", help="Start with Fake demo mode enabled")
    parser.add_argument("--doctor", action="store_true", help="Run system doctor immediately on launch")
    parser.add_argument("--expanded", action="store_true", help="Start with the command popover expanded")
    parser.add_argument("--smoke-screenshot", metavar="PATH", help="Render GUI to PNG and exit")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(sys.argv[1:] if argv is None else argv)
    app = QApplication(sys.argv[:1])
    app.setApplicationName("Freefall")
    app.setDesktopFileName("ai.freefall.app")
    app.setWindowIcon(icons.app_icon(64))
    app.setQuitOnLastWindowClosed(False)
    app.setStyleSheet(_APP_STYLESHEET)

    window = FreefallWindow(
        fake_default=args.fake,
        start_expanded=bool(args.expanded or args.smoke_screenshot or args.doctor),
    )
    app.aboutToQuit.connect(window.shutdown_process)

    tray: TrayController | None = None
    if not args.smoke_screenshot and QSystemTrayIcon.isSystemTrayAvailable():
        tray = TrayController(window)
    _ = tray  # keep reference alive for the app lifetime

    window.show()
    if args.smoke_screenshot:
        out_path = Path(args.smoke_screenshot)
        out_path.parent.mkdir(parents=True, exist_ok=True)

        def _capture() -> None:
            app.processEvents()
            pixmap = window.grab()
            ok = pixmap.save(str(out_path), "PNG")
            window.close()
            app.exit(0 if ok and out_path.is_file() and out_path.stat().st_size > 0 else 1)

        QTimer.singleShot(120, _capture)
        return app.exec()

    if args.doctor:
        QTimer.singleShot(150, window.run_doctor)

    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
