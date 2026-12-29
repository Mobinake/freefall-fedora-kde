"""Floating desktop window, expandable command popover, doctor renderer, and geometry helpers."""

from __future__ import annotations

import time
from typing import Any

from PySide6.QtCore import (
    QEvent,
    QPoint,
    QProcess,
    QSize,
    Qt,
    QTimer,
    Signal,
)
from PySide6.QtGui import (
    QCursor,
    QGuiApplication,
    QKeySequence,
    QShortcut,
)
from PySide6.QtWidgets import (
    QApplication,
    QButtonGroup,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

import apps_catalog
import config_store
import doctor_parser
import global_hotkey
import icons
import overlay
import voice_stt
from process_bridge import (
    _DOCTOR_SECTION_DISPLAY,
    _DOCTOR_SECTION_ORDER,
    ProcessBridge,
    _facade_attr,
    _find_freefall_backend,
    _GuiSessionLog,
    _is_tcp_port_open,
    _sample_doctor_report,
)
from settings_dialog import SettingsDialog
from voice_controller import VoiceController
from widgets import (
    AppPickerPopup,
    ConfirmRing,
    DropBadge,
    IconButton,
    PillResizeHandle,
    ResizeGripHandle,
    SkydiveOrbBadge,
    VoiceWaveformWidget,
    _apply_shadow,
    _glass_card_style,
)

WINDOW_WIDTH = 480
RESIZE_WIDTH_MIN = config_store.WINDOW_WIDTH_MIN
RESIZE_WIDTH_MAX = 1100
RESIZE_HEIGHT_MIN = 320
RESIZE_HEIGHT_MAX = 900
SHADOW_MARGIN = 12
PILL_HEIGHT = 50
COLLAPSED_PILL_MIN_WIDTH = 340
TIMELINE_MAX_HEIGHT = 310
TIMELINE_MAX_ROWS = 200
APPS_CACHE_TTL_S = 30.0

_GUI_STATES: frozenset[str] = frozenset((*config_store.CANONICAL_STATES, "live"))
_STATE_WORDS: dict[str, str] = {
    **config_store.STATE_DISPLAY_WORD,
    "live": "Live",
}

_MODE_LABELS: dict[str, str] = {
    "drive": "Drive",
    "dry-run": "Dry-run",
    "background": "Background",
    "guide": "Guide",
}

_APP_STYLESHEET = """
QWidget {
    font-family: "Inter", "Noto Sans", "Sans Serif";
    color: #F3F4F7;
}
QToolTip {
    background-color: #141720;
    color: #F3F4F7;
    border: 1px solid rgba(255, 255, 255, 48);
    border-radius: 7px;
    padding: 5px 9px;
    font-size: 11px;
}
QMenu {
    background-color: rgba(24, 27, 36, 246);
    color: #F3F4F7;
    border: 1px solid rgba(255, 255, 255, 38);
    border-radius: 10px;
    padding: 6px;
}
QMenu::item {
    padding: 6px 14px;
    border-radius: 6px;
    font-size: 12px;
}
QMenu::item:selected {
    background-color: rgba(255, 114, 70, 62);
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
    background: rgba(255, 255, 255, 58);
    border-radius: 3px;
    min-height: 22px;
}
QScrollBar::handle:vertical:hover {
    background: rgba(255, 255, 255, 86);
}
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {
    height: 0px;
}
"""


def clamp_window_to_screen(
    x: int,
    y: int,
    width: int,
    height: int,
    screen_geo: Any,
    margin: int = 4,
) -> tuple[int, int]:
    """Clamp a floating rectangle strictly inside the target screen geometry."""
    left = int(screen_geo.left()) + margin
    top = int(screen_geo.top()) + margin
    right = int(screen_geo.right()) - int(width) - margin
    bottom = int(screen_geo.bottom()) - int(height) - margin
    clamped_x = left if right < left else max(left, min(int(x), right))
    clamped_y = top if bottom < top else max(top, min(int(y), bottom))
    return clamped_x, clamped_y


def _clamp_popover_size(
    width: int,
    height: int,
    avail_w: int | None = None,
    avail_h: int | None = None,
) -> tuple[int, int]:
    """Clamp floating popover width and optional height (0 = auto-fit)."""
    max_w = RESIZE_WIDTH_MAX
    if avail_w is not None and avail_w > 0:
        max_w = max(RESIZE_WIDTH_MIN, min(RESIZE_WIDTH_MAX, int(avail_w) - 24))
    default_w = _facade_attr("WINDOW_WIDTH", WINDOW_WIDTH)
    w_in = default_w if int(width or 0) <= 0 else int(width)
    clamped_w = max(RESIZE_WIDTH_MIN, min(max_w, w_in))

    h_in = int(height or 0)
    if h_in <= 0:
        return clamped_w, 0
    max_h = RESIZE_HEIGHT_MAX
    if avail_h is not None and avail_h > 0:
        max_h = max(RESIZE_HEIGHT_MIN, min(RESIZE_HEIGHT_MAX, int(avail_h) - 60))
    clamped_h = max(RESIZE_HEIGHT_MIN, min(max_h, h_in))
    return clamped_w, clamped_h


class FreefallWindow(QWidget):
    """Frameless floating buddy pill with expandable command popover and Live mode."""

    state_changed = Signal(str, bool)
    transcript_ready = Signal(int, str, str, float, int)

    _live_level_sig = Signal(float, bool)
    _live_speech_start_sig = Signal()
    _live_speech_audio_sig = Signal(bytes)
    _live_speech_discarded_sig = Signal()
    _live_interim_sig = Signal(bytes, float, int)
    _live_interim_result_sig = Signal(int, int, str, float, int)
    _live_utterance_sig = Signal(bytes, float, int)
    _live_mic_error_sig = Signal(str)
    _live_stt_result_sig = Signal(int, str, float, int, int)
    _live_stt_error_sig = Signal(int, str, int)
    _live_tts_state_sig = Signal(bool)
    _live_cue_state_sig = Signal(bool)
    _live_audio_chunk_sig = Signal(str)
    _stale_brain_done_sig = Signal(bool, str)

    def __init__(
        self,
        *,
        start_expanded: bool = False,
        initial_mode: str = "dry-run",
        smoke_live_preview: bool = False,
        smoke_doctor_sample: bool = False,
        warmup_tts: bool = True,
    ) -> None:
        super().__init__()
        self._warmup_tts = bool(warmup_tts)
        self.setWindowTitle("Freefall")
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)

        self._log = _GuiSessionLog()
        self._cfg = self._load_config_safe()
        self._state = "idle"
        self._detail = ""
        self._mode = initial_mode if initial_mode in _MODE_LABELS else "dry-run"
        self._active_run_mode: str = self._effective_run_mode()
        self._expanded = False
        self._running = False
        self._stop_requested = False
        self._is_doctor = False
        self._drag_offset: QPoint | None = None
        default_w = _facade_attr("WINDOW_WIDTH", WINDOW_WIDTH)
        self._resize_start_size: tuple[int, int] = (default_w, 0)
        avail_w, avail_h = self._available_screen_size()
        self._popover_width, self._popover_height = _clamp_popover_size(
            int(self._cfg.get("window_width", 0) or 0),
            int(self._cfg.get("window_height", 0) or 0),
            avail_w=avail_w,
            avail_h=avail_h,
        )
        self._stdout_buf = ""
        self._stderr_buf = ""
        self._stderr_lines: list[str] = []
        self._pending_confirm_id: str | None = None
        self._confirm_deadline = 0.0
        self._confirm_total = 5.0
        self._timeline_rows: list[QWidget] = []
        self._last_answer = ""
        self._answer_is_error = False
        self._mode_card_dismissed = False
        self._turn_actions = 0
        self._turn_said = False
        self._last_run_request: tuple[str, str] | None = None  # ("task", prompt) | ("live", "")
        self._resetting_brain = False
        self._brain_reset_purpose = "retry"

        # Doctor state
        self._doctor_raw_lines: list[str] = []
        self._doctor_report: doctor_parser.DoctorReport | None = None
        self._doctor_show_optional = False

        # Controllers for subprocess bridge & voice/Live lifecycle
        self._process_bridge = ProcessBridge(self)
        self._voice = VoiceController(self)
        self._voice.init_window_state(smoke_live_preview=smoke_live_preview)

        self._process: QProcess | None = None
        self._anim_phase = 0.0
        self._anim_timer = QTimer(self)
        self._anim_timer.setInterval(65)
        self._anim_timer.timeout.connect(self._on_anim_tick)
        self._anim_timer.start()

        self._confirm_timer = QTimer(self)
        self._confirm_timer.setInterval(100)
        self._confirm_timer.timeout.connect(self._on_confirm_tick)

        self.transcript_ready.connect(self._on_transcript_ready)
        self._live_level_sig.connect(self._on_live_level)
        self._live_speech_start_sig.connect(self._on_live_speech_start)
        self._live_speech_audio_sig.connect(self._on_live_speech_audio)
        self._live_speech_discarded_sig.connect(self._on_live_speech_discarded)
        self._live_interim_sig.connect(self._on_live_interim)
        self._live_interim_result_sig.connect(self._on_live_interim_result)
        self._live_utterance_sig.connect(self._on_live_utterance)
        self._live_mic_error_sig.connect(self._on_live_mic_error)
        self._live_stt_result_sig.connect(self._on_live_stt_result)
        self._live_stt_error_sig.connect(self._on_live_stt_error)
        self._live_tts_state_sig.connect(self._on_live_tts_state)
        self._live_cue_state_sig.connect(self._on_cue_state)
        self._live_audio_chunk_sig.connect(self._on_live_audio_chunk)
        self._stale_brain_done_sig.connect(self._on_stale_brain_reset_done)

        self._apps_cache: list[apps_catalog.AppEntry] = []
        self._apps_cache_ts = 0.0
        self._app_picker = AppPickerPopup(self)
        self._app_picker.app_selected.connect(self._on_app_picked)
        self._overlay = overlay.SkydiveOverlayWindow(parent=self)

        self._build_ui()
        self._apply_window_dimensions()
        self._set_mode(self._mode)
        self._refresh_key_banner()
        self._refresh_live_bar()
        self._refresh_status_display()
        self._update_mode_card()

        if self._live_preview:
            self._live_phase = "listening"
            self._live_last_transcript = 'You: "Open Brave and go to YouTube"'
            self.live_level_bar.setValue(46)
            self._refresh_live_bar()
            self._set_state("live", "Listening (Live)")

        if smoke_doctor_sample:
            self._render_doctor_report(_sample_doctor_report())

        self.set_expanded(start_expanded, adjust_pos=False)
        self._place_top_right()

        self._esc_shortcut = QShortcut(QKeySequence(Qt.Key.Key_Escape), self)
        self._esc_shortcut.activated.connect(self._on_escape_pressed)
        self._voice_ctrl_space = QShortcut(QKeySequence("Ctrl+Space"), self)
        self._voice_ctrl_space.activated.connect(self.toggle_voice_input)
        self._voice_f8 = QShortcut(QKeySequence(Qt.Key.Key_F8), self)
        self._voice_f8.activated.connect(self.toggle_voice_input)
        self._live_shortcut = QShortcut(QKeySequence("Ctrl+Shift+L"), self)
        self._live_shortcut.activated.connect(self.toggle_live_mode)

        hotkey_trigger = str(
            self._cfg.get("global_hotkey", config_store.DEFAULT_GLOBAL_HOTKEY)
        ).strip() or config_store.DEFAULT_GLOBAL_HOTKEY
        self._global_hotkey = global_hotkey.GlobalHotkeyManager(
            trigger=hotkey_trigger,
            on_log=lambda msg: self._log.write("hotkey", msg),
            parent=self,
        )
        self._global_hotkey.activated.connect(self._on_global_voice_hotkey)
        self._global_hotkey.start()

        self._log.write(
            "startup",
            f"Freefall GUI started (mode={self._mode}, "
            f"provider={self._active_provider()}, tts_available={self._speaker.is_available()})",
        )

    def _load_config_safe(self) -> dict[str, Any]:
        try:
            return config_store.read_config()
        except (OSError, ValueError):
            return {
                "provider": config_store.DEFAULT_PROVIDER,
                "decider": config_store.DEFAULT_DECIDER,
                "confirmations": config_store.DEFAULT_CONFIRMATIONS,
                "confirm_close": config_store.DEFAULT_CONFIRM_CLOSE,
                "max_width": config_store.DEFAULT_MAX_WIDTH,
                "mouse_speed": config_store.DEFAULT_MOUSE_SPEED,
                "wayland_physical_takeover": config_store.DEFAULT_WAYLAND_PHYSICAL_TAKEOVER,
                "stt": config_store.DEFAULT_STT,
                "stt_language": config_store.DEFAULT_STT_LANGUAGE,
                "voice_engine": config_store.DEFAULT_VOICE_ENGINE,
                "live_provider": config_store.DEFAULT_LIVE_PROVIDER,
                "vad_backend": config_store.DEFAULT_VAD_BACKEND,
                "tts": config_store.DEFAULT_TTS,
                "tts_enabled": config_store.DEFAULT_TTS_ENABLED,
                "tts_rate": config_store.DEFAULT_TTS_RATE,
                "window_width": config_store.DEFAULT_WINDOW_WIDTH,
                "window_height": config_store.DEFAULT_WINDOW_HEIGHT,
                "pii_redaction": config_store.DEFAULT_PII_REDACTION,
                "pii_redaction_model": config_store.DEFAULT_PII_MODEL,
                "pii_redaction_threshold": config_store.DEFAULT_PII_THRESHOLD,
                "pii_redaction_padding": config_store.DEFAULT_PII_PADDING,
            }

    def _is_private(self) -> bool:
        return self._mode == "background" and bool(self.private_input.text().strip())

    def _active_provider(self) -> str:
        return str(self._cfg.get("provider", config_store.DEFAULT_PROVIDER))

    def _active_decider(self) -> str:
        return str(self._cfg.get("decider", config_store.DEFAULT_DECIDER))

    def _active_confirmations(self) -> bool:
        val = self._cfg.get("confirmations", config_store.DEFAULT_CONFIRMATIONS)
        return val if isinstance(val, bool) else config_store.DEFAULT_CONFIRMATIONS

    def _active_confirm_close(self) -> bool:
        val = self._cfg.get("confirm_close", config_store.DEFAULT_CONFIRM_CLOSE)
        return val if isinstance(val, bool) else config_store.DEFAULT_CONFIRM_CLOSE

    def _active_stt(self) -> str:
        return str(self._cfg.get("stt", config_store.DEFAULT_STT)).strip() or "off"

    def _active_stt_language(self) -> str:
        return str(self._cfg.get("stt_language", config_store.DEFAULT_STT_LANGUAGE)).strip()

    def _active_voice_engine(self) -> str:
        return config_store.normalize_voice_engine(
            self._cfg.get("voice_engine", config_store.DEFAULT_VOICE_ENGINE)
        )

    def _active_live_provider(self) -> str:
        return config_store.normalize_live_provider(
            self._cfg.get("live_provider", config_store.DEFAULT_LIVE_PROVIDER)
        )

    def _active_vad_backend(self) -> str:
        return config_store.normalize_vad_backend(
            self._cfg.get("vad_backend", config_store.DEFAULT_VAD_BACKEND)
        )

    def _active_mouse_speed(self) -> str:
        return config_store.normalize_mouse_speed(
            self._cfg.get("mouse_speed", config_store.DEFAULT_MOUSE_SPEED)
        )

    def _active_wayland_physical_takeover(self) -> bool:
        return config_store.normalize_wayland_physical_takeover(
            self._cfg.get(
                "wayland_physical_takeover",
                config_store.DEFAULT_WAYLAND_PHYSICAL_TAKEOVER,
            )
        )

    def _build_ui(self) -> None:
        outer = QVBoxLayout(self)
        outer.setContentsMargins(SHADOW_MARGIN, SHADOW_MARGIN, SHADOW_MARGIN, SHADOW_MARGIN)
        outer.setSpacing(7)
        outer.setAlignment(Qt.AlignmentFlag.AlignTop | Qt.AlignmentFlag.AlignRight)

        # ---- 1. Compact Floating Buddy Pill ----
        self.pill = QFrame()
        self.pill.setObjectName("buddyPill")
        self.pill.setFixedHeight(PILL_HEIGHT)
        self.pill.setMinimumWidth(COLLAPSED_PILL_MIN_WIDTH)
        self.pill.setMaximumWidth(max(COLLAPSED_PILL_MIN_WIDTH, self._popover_width))
        self.pill.setStyleSheet(_glass_card_style("buddyPill", PILL_HEIGHT // 2))
        _apply_shadow(self.pill, blur=22, y_offset=6, alpha=138)

        pill_row = QHBoxLayout(self.pill)
        pill_row.setContentsMargins(8, 0, 5, 0)
        pill_row.setSpacing(4)

        self.drop_badge = DropBadge(self.pill)
        pill_row.addWidget(self.drop_badge)

        self.skydive_orb = SkydiveOrbBadge(self.pill)
        self.skydive_orb.setVisible(False)
        pill_row.addWidget(self.skydive_orb)

        text_col = QVBoxLayout()
        text_col.setContentsMargins(0, 3, 0, 3)
        text_col.setSpacing(1)
        text_col.setAlignment(Qt.AlignmentFlag.AlignVCenter)

        self.pill_input = QLineEdit()
        self.pill_input.setObjectName("pillInput")
        self.pill_input.setPlaceholderText("Control computer")
        self.pill_input.setStyleSheet(
            "QLineEdit#pillInput {"
            "  background: transparent;"
            "  border: none;"
            "  color: #F3F4F7;"
            "  font-size: 12.5px;"
            "  font-weight: 500;"
            "  padding: 2px 0;"
            "}"
        )
        self.pill_input.setMinimumWidth(110)
        self.pill_input.returnPressed.connect(self._submit_pill_input)
        text_col.addWidget(self.pill_input)

        self.pill_task_label = QLabel("")
        self.pill_task_label.setTextFormat(Qt.TextFormat.PlainText)
        self.pill_task_label.setStyleSheet("font-size: 12.2px; font-weight: 600; color: #F3F4F7;")
        self.pill_task_label.setMaximumWidth(215)
        self.pill_task_label.setCursor(Qt.CursorShape.IBeamCursor)
        self.pill_task_label.setToolTip("Click to type a mid-flight correction")
        self.pill_task_label.installEventFilter(self)
        self.pill_task_label.setVisible(False)
        text_col.addWidget(self.pill_task_label)

        # Keep status_label / subtitle_label for state tracking & backward compatibility.
        self.status_label = QLabel("Ready")
        self.status_label.setStyleSheet("font-size: 10.5px; font-weight: 600; color: #F3F4F7;")
        self.status_label.setVisible(False)
        self.subtitle_label = QLabel("")
        self.subtitle_label.setStyleSheet("font-size: 10.2px; color: #A4A9B5;")
        self.subtitle_label.setMaximumWidth(205)
        self.subtitle_label.setVisible(False)
        text_col.addWidget(self.status_label)
        text_col.addWidget(self.subtitle_label)
        pill_row.addLayout(text_col, 1)

        self.pill_waveform = VoiceWaveformWidget(self.pill)
        self.pill_waveform.setVisible(False)
        pill_row.addWidget(self.pill_waveform)

        self.pill_live_stop_btn = IconButton(
            "stop",
            "Stop live session",
            size=26,
            icon_size=10,
            color="#FFFFFF",
            bg=icons.SKYDIVE_STOP_BG,
            border="1px solid rgba(255, 255, 255, 58)",
            hover_bg="#323846",
            pressed_bg="#141820",
        )
        self.pill_live_stop_btn.setVisible(False)
        self.pill_live_stop_btn.clicked.connect(self._on_stop_clicked)
        pill_row.addWidget(self.pill_live_stop_btn)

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
        self.pill_stop_btn.clicked.connect(self._on_stop_clicked)
        pill_row.addWidget(self.pill_stop_btn)

        # Dual voice buttons right next to each other on the floating pill.
        self.pill_mic_btn = IconButton(
            "mic",
            "Speak to Freefall (Ctrl+Space)",
            size=28,
            icon_size=14,
            color=icons.INK2,
            bg="rgba(255, 255, 255, 10)",
            border="1px solid rgba(255, 255, 255, 20)",
            hover_bg="rgba(255, 255, 255, 26)",
        )
        self.pill_mic_btn.clicked.connect(self.toggle_voice_input)
        pill_row.addWidget(self.pill_mic_btn)

        self.live_pill_btn = IconButton(
            "live",
            "Speak to Freefall (Ctrl+Space)",
            size=28,
            icon_size=15,
            color=icons.LIVE,
            bg="rgba(34, 200, 155, 26)",
            border="1px solid rgba(34, 200, 155, 92)",
            hover_bg="rgba(34, 200, 155, 48)",
            pressed_bg="rgba(34, 200, 155, 72)",
        )
        self.live_pill_btn.clicked.connect(self.toggle_live_mode)
        pill_row.addWidget(self.live_pill_btn)

        self.expand_btn = IconButton("expand", "Expand / collapse", size=26, icon_size=14, color=icons.INK2)
        self.expand_btn.clicked.connect(lambda: self.set_expanded(not self._expanded, user_initiated=True))
        pill_row.addWidget(self.expand_btn)

        self.tts_toggle_btn = IconButton(
            "speaker" if self._tts_enabled else "speaker_off",
            "Toggle spoken replies (TTS)",
            size=26,
            icon_size=14,
            color=icons.LIVE if self._tts_enabled else icons.INK3,
        )
        self.tts_toggle_btn.clicked.connect(self._toggle_header_tts)
        pill_row.addWidget(self.tts_toggle_btn)

        self.settings_btn = IconButton("settings", "Settings", size=26, icon_size=14, color=icons.INK2)
        self.settings_btn.clicked.connect(lambda: self.open_settings(focus_key=False))
        pill_row.addWidget(self.settings_btn)

        self.hide_btn = IconButton("close", "Hide to system tray", size=24, icon_size=12, color=icons.INK3)
        self.hide_btn.clicked.connect(self.hide)
        pill_row.addWidget(self.hide_btn)

        self.pill_resize_handle = PillResizeHandle(self.pill)
        self.pill_resize_handle.resize_started.connect(self._on_resize_started)
        self.pill_resize_handle.resize_delta.connect(self._on_pill_resize_delta)
        self.pill_resize_handle.resize_finished.connect(self._on_resize_finished)
        self.pill_resize_handle.reset_requested.connect(self._reset_window_geometry)
        pill_row.addWidget(self.pill_resize_handle)

        outer.addWidget(self.pill, 0, Qt.AlignmentFlag.AlignRight)

        # ---- 1b. Compact Live Status Sub-Chip (visible even when popover is collapsed) ----
        self.pill_subchip = QFrame()
        self.pill_subchip.setObjectName("pillSubchip")
        self.pill_subchip.setStyleSheet(
            "QFrame#pillSubchip {"
            "  background-color: rgba(20, 23, 32, 236);"
            "  border: 1px solid rgba(255, 255, 255, 28);"
            "  border-radius: 12px;"
            "}"
        )
        _apply_shadow(self.pill_subchip, blur=14, y_offset=4, alpha=110)
        sc_row = QHBoxLayout(self.pill_subchip)
        sc_row.setContentsMargins(10, 4, 10, 4)
        sc_row.setSpacing(6)
        self.subchip_dot = QLabel()
        self.subchip_dot.setFixedSize(8, 8)
        self.subchip_dot.setStyleSheet(
            f"background-color: {icons.SKYDIVE_BLUE_HI}; border-radius: 4px;"
        )
        self.subchip_label = QLabel("Listening")
        self.subchip_label.setTextFormat(Qt.TextFormat.PlainText)
        self.subchip_label.setStyleSheet("font-size: 11px; font-weight: 500; color: #D8DEE9;")
        self.subchip_label.setMaximumWidth(280)
        self.slow_conn_badge = QLabel("Slow connection")
        self.slow_conn_badge.setStyleSheet(
            "font-size: 10px; font-weight: 700; color: #1A1408;"
            f"background-color: {icons.HOLD};"
            "border-radius: 8px; padding: 1px 7px;"
        )
        self.slow_conn_badge.setVisible(False)
        sc_row.addWidget(self.subchip_dot)
        sc_row.addWidget(self.subchip_label)
        sc_row.addWidget(self.slow_conn_badge)
        self.pill_subchip.setVisible(False)
        outer.addWidget(self.pill_subchip, 0, Qt.AlignmentFlag.AlignRight)

        # ---- 1c. Detached Floating Cards (Approval / Consent / Answer, visible when collapsed) ----
        self.floating_cards = QWidget()
        self.floating_cards.setStyleSheet("background: transparent;")
        self.floating_cards.setMinimumWidth(min(380, self._popover_width))
        self.floating_cards.setMaximumWidth(self._popover_width)
        fc_layout = QVBoxLayout(self.floating_cards)
        # why: inner margins prevent clipping rounded borders and drop shadows on child cards.
        fc_layout.setContentsMargins(6, 2, 6, 8)
        fc_layout.setSpacing(8)
        self.floating_cards.setVisible(False)
        outer.addWidget(self.floating_cards, 0, Qt.AlignmentFlag.AlignRight)

        # Consent banner (detached below pill)
        self.consent_banner = QFrame(self.floating_cards)
        self.consent_banner.setObjectName("consentBanner")
        self.consent_banner.setStyleSheet(
            "QFrame#consentBanner {"
            "  background-color: rgba(20, 23, 32, 246);"
            "  border: 1px solid rgba(255, 187, 46, 175);"
            "  border-radius: 14px;"
            "}"
        )
        _apply_shadow(self.consent_banner, blur=20, y_offset=6, alpha=140)
        cb = QVBoxLayout(self.consent_banner)
        cb.setContentsMargins(12, 10, 12, 10)
        cb.setSpacing(7)
        cb_head = QHBoxLayout()
        cb_icon = QLabel()
        cb_icon.setPixmap(icons.ui_pixmap("shield_alert", icons.HOLD, 17))
        cb_title = QLabel("Allow sharing with these recipients?")
        cb_title.setStyleSheet("font-size: 12px; font-weight: 700; color: #F3F4F7;")
        cb_head.addWidget(cb_icon)
        cb_head.addWidget(cb_title, 1)
        cb.addLayout(cb_head)
        self.consent_recipients_label = QLabel("")
        self.consent_recipients_label.setStyleSheet("font-size: 11.2px; color: #C2C7D2;")
        self.consent_recipients_label.setWordWrap(True)
        cb.addWidget(self.consent_recipients_label)
        cb_btns = QHBoxLayout()
        cb_btns.addStretch()
        consent_cancel = QPushButton("Dismiss")
        consent_cancel.setCursor(Qt.CursorShape.PointingHandCursor)
        consent_cancel.setStyleSheet(self._pill_btn_style(filled=True, text_color=icons.INK))
        consent_cancel.clicked.connect(lambda: self._reply_consent(False))
        consent_allow = QPushButton("Approve")
        consent_allow.setCursor(Qt.CursorShape.PointingHandCursor)
        consent_allow.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        consent_allow.setAutoDefault(False)
        consent_allow.setDefault(False)
        consent_allow.setStyleSheet(
            self._pill_btn_style(filled=True, bg=icons.SKYDIVE_BLUE_DEEP, text_color="#FFFFFF")
        )
        consent_allow.clicked.connect(lambda: self._reply_consent(True))
        cb_btns.addWidget(consent_cancel)
        cb_btns.addWidget(consent_allow)
        cb.addLayout(cb_btns)
        self.consent_banner.setVisible(False)
        fc_layout.addWidget(self.consent_banner)

        # Skydive-style inline Approval Card (click-only Approve; Return/Space blocked!)
        self.confirm_banner = QFrame(self.floating_cards)
        self.confirm_banner.setObjectName("confirmBanner")
        self.confirm_banner.setStyleSheet(
            "QFrame#confirmBanner {"
            "  background-color: rgba(20, 23, 32, 246);"
            "  border: 1px solid rgba(255, 187, 46, 190);"
            "  border-radius: 15px;"
            "}"
        )
        _apply_shadow(self.confirm_banner, blur=22, y_offset=7, alpha=145)
        cf = QVBoxLayout(self.confirm_banner)
        cf.setContentsMargins(13, 11, 13, 10)
        cf.setSpacing(8)
        cf_top = QHBoxLayout()
        cf_top.setSpacing(9)
        self.confirm_shield_icon = QLabel()
        self.confirm_shield_icon.setPixmap(icons.ui_pixmap("shield_alert", icons.HOLD, 22))
        self.confirm_shield_icon.setFixedSize(24, 24)
        cf_text_col = QVBoxLayout()
        cf_text_col.setContentsMargins(0, 0, 0, 0)
        cf_text_col.setSpacing(2)
        self.confirm_summary_label = QLabel("")
        self.confirm_summary_label.setTextFormat(Qt.TextFormat.PlainText)
        self.confirm_summary_label.setStyleSheet("font-size: 12.2px; font-weight: 700; color: #F3F4F7;")
        self.confirm_summary_label.setWordWrap(True)
        self.confirm_reason_label = QLabel("")
        self.confirm_reason_label.setTextFormat(Qt.TextFormat.PlainText)
        self.confirm_reason_label.setStyleSheet("font-size: 11px; color: #B8BECB;")
        self.confirm_reason_label.setWordWrap(True)
        self.confirm_reason_label.setVisible(False)
        cf_text_col.addWidget(self.confirm_summary_label)
        cf_text_col.addWidget(self.confirm_reason_label)
        self.confirm_ring = ConfirmRing(self.confirm_banner)
        cf_top.addWidget(self.confirm_shield_icon, 0, Qt.AlignmentFlag.AlignTop)
        cf_top.addLayout(cf_text_col, 1)
        cf_top.addWidget(self.confirm_ring, 0, Qt.AlignmentFlag.AlignTop)
        cf.addLayout(cf_top)

        cf_btns = QHBoxLayout()
        cf_btns.setSpacing(7)
        cf_btns.addStretch()
        self.confirm_dismiss_btn = QPushButton("Dismiss")
        self.confirm_dismiss_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.confirm_dismiss_btn.setAutoDefault(False)
        self.confirm_dismiss_btn.setDefault(False)
        self.confirm_dismiss_btn.setStyleSheet(self._pill_btn_style(filled=True, text_color=icons.INK))
        self.confirm_dismiss_btn.clicked.connect(lambda: self._reply_confirm(False))
        self.confirm_allow_btn = QPushButton("Approve")
        self.confirm_allow_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.confirm_allow_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.confirm_allow_btn.setAutoDefault(False)
        self.confirm_allow_btn.setDefault(False)
        self.confirm_allow_btn.setStyleSheet(
            f"QPushButton {{"
            f"  background-color: {icons.SKYDIVE_BLUE_DEEP};"
            f"  color: #FFFFFF;"
            f"  border: none;"
            f"  border-radius: 11px;"
            f"  padding: 5px 14px;"
            f"  font-size: 11.2px;"
            f"  font-weight: 700;"
            f"}}"
            f"QPushButton:hover {{ background-color: {icons.SKYDIVE_BLUE}; }}"
        )
        self.confirm_allow_btn.clicked.connect(lambda: self._reply_confirm(True))
        cf_btns.addWidget(self.confirm_dismiss_btn)
        cf_btns.addWidget(self.confirm_allow_btn)
        cf.addLayout(cf_btns)
        self.confirm_banner.setVisible(False)
        fc_layout.addWidget(self.confirm_banner)

        # Same-screen floating Answer / Say / Error card
        self.answer_card = QFrame(self.floating_cards)
        self.answer_card.setObjectName("answerCard")
        self.answer_card.setStyleSheet(
            "QFrame#answerCard {"
            "  background-color: rgba(20, 23, 32, 246);"
            "  border: 1px solid rgba(255, 255, 255, 28);"
            "  border-radius: 13px;"
            "}"
        )
        _apply_shadow(self.answer_card, blur=20, y_offset=6, alpha=135)
        ac = QVBoxLayout(self.answer_card)
        ac.setContentsMargins(12, 9, 10, 10)
        ac.setSpacing(6)
        ac_head = QHBoxLayout()
        self.answer_title = QLabel("Answer")
        self.answer_title.setStyleSheet("font-size: 10.5px; font-weight: 700; color: #A4A9B5;")
        self.copy_btn = IconButton("copy", "Copy text", size=22, icon_size=13, color=icons.INK2)
        self.copy_btn.clicked.connect(self._copy_answer)
        dismiss_btn = IconButton("x", "Dismiss", size=22, icon_size=11, color=icons.INK3)
        dismiss_btn.clicked.connect(self._dismiss_answer)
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

        self.retry_brain_btn = QPushButton("Reset brain & Retry")
        self.retry_brain_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.retry_brain_btn.setIcon(icons.ui_icon("refresh", "#15171C", 13))
        self.retry_brain_btn.setIconSize(QSize(13, 13))
        self.retry_brain_btn.setStyleSheet(
            "QPushButton {"
            "  background-color: #FFBB2E;"
            "  color: #15171C;"
            "  border: none;"
            "  border-radius: 7px;"
            "  padding: 5px 11px;"
            "  font-size: 11px;"
            "  font-weight: 700;"
            "}"
            "QPushButton:hover { background-color: #FFC959; }"
            "QPushButton:disabled { opacity: 0.6; }"
        )
        self.retry_brain_btn.clicked.connect(self._on_reset_brain_and_retry)
        self.retry_brain_btn.setVisible(False)
        ac.addWidget(self.retry_brain_btn, 0, Qt.AlignmentFlag.AlignLeft)
        self.answer_card.setVisible(False)
        fc_layout.addWidget(self.answer_card)

        # ---- 2. Expandable Command Popover ----
        self.popover = QFrame()
        self.popover.setObjectName("commandPopover")
        self.popover.setFixedWidth(self._popover_width)
        self.popover.setStyleSheet(_glass_card_style("commandPopover", 16))
        _apply_shadow(self.popover, blur=26, y_offset=9, alpha=150)

        pop = QVBoxLayout(self.popover)
        pop.setContentsMargins(12, 12, 12, 11)
        pop.setSpacing(9)

        # Missing API key banner
        self.key_banner = QFrame()
        self.key_banner.setObjectName("keyBanner")
        self.key_banner.setStyleSheet(
            "QFrame#keyBanner {"
            "  background-color: #141720;"
            "  border: 1px solid rgba(255, 187, 46, 155);"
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
            "  padding: 5px 10px;"
            "  font-size: 11px;"
            "  font-weight: 700;"
            "}"
            "QPushButton:hover { background-color: #FFC959; }"
        )
        set_key_btn.clicked.connect(
            lambda: self.open_settings(focus_key=True, focus_key_env=getattr(self, "_missing_key_env", None))
        )
        kb.addWidget(kb_icon, 0, Qt.AlignmentFlag.AlignTop)
        kb.addWidget(self.key_banner_label, 1)
        kb.addWidget(set_key_btn, 0, Qt.AlignmentFlag.AlignVCenter)
        self.key_banner.setVisible(False)
        pop.addWidget(self.key_banner)

        # Always-On Live Control Bar
        self.live_bar = QFrame()
        self.live_bar.setObjectName("liveBar")
        self.live_bar.setStyleSheet(
            "QFrame#liveBar {"
            "  background-color: qlineargradient(x1:0, y1:0, x2:1, y2:1, "
            "    stop:0 rgba(34, 200, 155, 34), stop:1 rgba(255, 114, 70, 26));"
            "  border: 1px solid rgba(34, 200, 155, 138);"
            "  border-radius: 12px;"
            "}"
        )
        lb = QVBoxLayout(self.live_bar)
        lb.setContentsMargins(10, 9, 10, 9)
        lb.setSpacing(6)

        lb_top = QHBoxLayout()
        lb_top.setSpacing(6)
        self.live_dot = QLabel()
        self.live_dot.setPixmap(icons.ui_pixmap("live", icons.LIVE, 14))
        self.live_status_label = QLabel("Starting Live...")
        self.live_status_label.setStyleSheet("font-size: 12px; font-weight: 700; color: #F3F4F7;")
        self.live_mode_badge = QLabel("Live · Drive")
        self.live_mode_badge.setStyleSheet(
            "font-size: 10px; font-weight: 600; color: #22C89B;"
            "background-color: rgba(34, 200, 155, 34);"
            "border: 1px solid rgba(34, 200, 155, 92);"
            "border-radius: 7px; padding: 2px 7px;"
        )
        lb_top.addWidget(self.live_dot)
        lb_top.addWidget(self.live_status_label, 1)
        lb_top.addWidget(self.live_mode_badge)
        lb.addLayout(lb_top)

        self.live_level_bar = QProgressBar()
        self.live_level_bar.setRange(0, 100)
        self.live_level_bar.setValue(0)
        self.live_level_bar.setTextVisible(False)
        self.live_level_bar.setFixedHeight(6)
        self.live_level_bar.setStyleSheet(
            "QProgressBar {"
            "  background-color: rgba(0, 0, 0, 110);"
            "  border: none;"
            "  border-radius: 3px;"
            "}"
            "QProgressBar::chunk {"
            "  background: qlineargradient(x1:0, y1:0, x2:1, y2:0, "
            "    stop:0 #22C89B, stop:0.65 #FFBB2E, stop:1 #FF7246);"
            "  border-radius: 3px;"
            "}"
        )
        lb.addWidget(self.live_level_bar)

        self.live_transcript_label = QLabel("Speak naturally — say \"stop\" or \"para\" anytime to cancel.")
        self.live_transcript_label.setTextFormat(Qt.TextFormat.PlainText)
        self.live_transcript_label.setWordWrap(True)
        self.live_transcript_label.setStyleSheet("font-size: 11px; color: #D2D6E0;")
        lb.addWidget(self.live_transcript_label)

        lb_btns = QHBoxLayout()
        lb_btns.setSpacing(6)
        self.live_mute_btn = QPushButton("Mute Mic")
        self.live_mute_btn.setCheckable(True)
        self.live_mute_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.live_mute_btn.setIcon(icons.ui_icon("mic", icons.INK, 12))
        self.live_mute_btn.setIconSize(QSize(12, 12))
        self.live_mute_btn.clicked.connect(self._toggle_live_mute)

        self.live_tts_btn = QPushButton("Spoken Replies")
        self.live_tts_btn.setCheckable(True)
        self.live_tts_btn.setChecked(self._live_tts_enabled)
        self.live_tts_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.live_tts_btn.setIcon(icons.ui_icon("speaker" if self._live_tts_enabled else "speaker_off", icons.INK, 12))
        self.live_tts_btn.setIconSize(QSize(12, 12))
        self.live_tts_btn.clicked.connect(self._toggle_live_tts)

        self.live_end_btn = QPushButton("End Live")
        self.live_end_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.live_end_btn.setStyleSheet(
            "QPushButton {"
            "  background-color: rgba(255, 85, 119, 215);"
            "  color: #FFFFFF;"
            "  border: none;"
            "  border-radius: 7px;"
            "  padding: 5px 11px;"
            "  font-size: 11px;"
            "  font-weight: 700;"
            "}"
            "QPushButton:hover { background-color: #FF6B8A; }"
        )
        self.live_end_btn.clicked.connect(self.stop_live_mode)

        lb_btns.addWidget(self.live_mute_btn)
        lb_btns.addWidget(self.live_tts_btn)
        lb_btns.addStretch()
        lb_btns.addWidget(self.live_end_btn)
        lb.addLayout(lb_btns)
        self.live_bar.setVisible(False)
        pop.addWidget(self.live_bar)

        # Prompt input bar
        self.prompt_frame = QFrame()
        self.prompt_frame.setObjectName("promptFrame")
        self.prompt_frame.setStyleSheet(
            "QFrame#promptFrame {"
            "  background-color: #13161E;"
            "  border: 1px solid rgba(255, 255, 255, 30);"
            "  border-radius: 11px;"
            "}"
        )
        pr = QHBoxLayout(self.prompt_frame)
        pr.setContentsMargins(11, 5, 5, 5)
        pr.setSpacing(6)
        self.prompt_input = QLineEdit()
        self.prompt_input.setPlaceholderText("Ask or speak a task...")
        self.prompt_input.setStyleSheet(
            "QLineEdit { background: transparent; border: none; color: #F3F4F7; font-size: 12.5px; padding: 4px 0; }"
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

        # Complete mode row: Drive, Dry-run, Background, Guide
        mode_row = QHBoxLayout()
        mode_row.setSpacing(5)
        self._mode_group = QButtonGroup(self)
        self._mode_group.setExclusive(True)
        self._mode_buttons: dict[str, QPushButton] = {}
        for key, label in (
            ("drive", "Drive"),
            ("dry-run", "Dry-run"),
            ("background", "Background"),
            ("guide", "Guide"),
        ):
            btn = QPushButton(label)
            btn.setCheckable(True)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.setFixedHeight(28)
            if key == "drive":
                btn.setIcon(icons.ui_icon("drive", icons.INK, 12))
                btn.setIconSize(QSize(12, 12))
            btn.clicked.connect(lambda _checked, m=key: self._set_mode(m, user_initiated=True))
            self._mode_group.addButton(btn)
            self._mode_buttons[key] = btn
            mode_row.addWidget(btn, 1)
        self._mode_buttons[self._mode].setChecked(True)
        pop.addLayout(mode_row)
        self._style_mode_buttons()

        # Private app input (visible when Background mode is selected)
        self.private_row = QFrame()
        self.private_row.setObjectName("privateRow")
        self.private_row.setStyleSheet(
            "QFrame#privateRow {"
            "  background-color: #13161E;"
            "  border: 1px solid rgba(126, 175, 255, 92);"
            "  border-radius: 9px;"
            "}"
        )
        priv_layout = QHBoxLayout(self.private_row)
        priv_layout.setContentsMargins(9, 4, 5, 4)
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

        # Dynamic Mode Info & Guide Card
        self.mode_card = QFrame()
        self.mode_card.setObjectName("modeCard")
        self.mode_card.setStyleSheet(
            "QFrame#modeCard {"
            "  background-color: #141720;"
            "  border: 1px solid rgba(255, 255, 255, 24);"
            "  border-radius: 11px;"
            "}"
        )
        mc = QVBoxLayout(self.mode_card)
        mc.setContentsMargins(12, 10, 12, 10)
        mc.setSpacing(7)
        mc_head = QHBoxLayout()
        mc_head.setSpacing(7)
        self.mode_card_icon = QLabel()
        self.mode_card_icon.setFixedSize(16, 16)
        self.mode_card_title = QLabel("")
        self.mode_card_title.setStyleSheet("font-size: 12px; font-weight: 700; color: #F3F4F7;")
        self.mode_card_tag = QLabel("")
        self.mode_card_tag.setStyleSheet(
            "font-size: 9.5px; font-weight: 600; color: #A4A9B5;"
            "background-color: rgba(255, 255, 255, 16);"
            "border-radius: 6px; padding: 2px 6px;"
        )
        mc_head.addWidget(self.mode_card_icon)
        mc_head.addWidget(self.mode_card_title)
        mc_head.addStretch()
        mc_head.addWidget(self.mode_card_tag)
        mc.addLayout(mc_head)

        self.mode_card_body = QLabel("")
        self.mode_card_body.setTextFormat(Qt.TextFormat.RichText)
        self.mode_card_body.setWordWrap(True)
        self.mode_card_body.setStyleSheet("font-size: 11.2px; color: #B8BECB; line-height: 1.38;")
        mc.addWidget(self.mode_card_body)

        self.mode_examples_layout = QVBoxLayout()
        self.mode_examples_layout.setContentsMargins(0, 2, 0, 0)
        self.mode_examples_layout.setSpacing(4)
        mc.addLayout(self.mode_examples_layout)
        self._mode_example_widgets: list[QWidget] = []
        pop.addWidget(self.mode_card)

        # Structured Doctor Summary Banner
        self.doctor_summary_banner = QFrame()
        self.doctor_summary_banner.setObjectName("doctorSummaryBanner")
        self.doctor_summary_banner.setStyleSheet(
            "QFrame#doctorSummaryBanner {"
            "  background-color: #141720;"
            "  border: 1px solid rgba(56, 201, 139, 128);"
            "  border-radius: 10px;"
            "}"
        )
        ds = QVBoxLayout(self.doctor_summary_banner)
        ds.setContentsMargins(10, 8, 10, 8)
        ds.setSpacing(5)
        ds_top = QHBoxLayout()
        ds_top.setSpacing(7)
        self.doctor_summary_icon = QLabel()
        self.doctor_summary_icon.setFixedSize(16, 16)
        self.doctor_summary_label = QLabel("")
        self.doctor_summary_label.setWordWrap(True)
        self.doctor_summary_label.setStyleSheet("font-size: 11.8px; font-weight: 700; color: #F3F4F7;")
        self.doctor_optional_btn = QPushButton("Show optional (0)")
        self.doctor_optional_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.doctor_optional_btn.setStyleSheet(
            "QPushButton {"
            "  background-color: rgba(255, 255, 255, 16);"
            "  color: #C2C7D2;"
            "  border: 1px solid rgba(255, 255, 255, 24);"
            "  border-radius: 6px;"
            "  padding: 3px 8px;"
            "  font-size: 10.5px;"
            "  font-weight: 600;"
            "}"
            "QPushButton:hover { color: #FFFFFF; background-color: rgba(255, 255, 255, 28); }"
        )
        self.doctor_optional_btn.clicked.connect(self._toggle_doctor_optional)
        self.doctor_close_btn = IconButton("x", "Close Check System", size=20, icon_size=11, color=icons.INK3)
        self.doctor_close_btn.clicked.connect(self._dismiss_doctor)
        ds_top.addWidget(self.doctor_summary_icon)
        ds_top.addWidget(self.doctor_summary_label, 1)
        ds_top.addWidget(self.doctor_optional_btn)
        ds_top.addWidget(self.doctor_close_btn)
        ds.addLayout(ds_top)

        self.doctor_fix_label = QLabel("")
        self.doctor_fix_label.setTextFormat(Qt.TextFormat.PlainText)
        self.doctor_fix_label.setWordWrap(True)
        self.doctor_fix_label.setStyleSheet("font-size: 10.8px; color: #FFD06B;")
        self.doctor_fix_label.setVisible(False)
        ds.addWidget(self.doctor_fix_label)
        self.doctor_summary_banner.setVisible(False)
        pop.addWidget(self.doctor_summary_banner)

        # Scrollable Timeline / Structured Doctor List
        self.timeline_scroll = QScrollArea()
        self.timeline_scroll.setWidgetResizable(True)
        self.timeline_scroll.setMaximumHeight(TIMELINE_MAX_HEIGHT)
        self.timeline_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.timeline_container = QWidget()
        self.timeline_container.setStyleSheet("background: transparent;")
        self.timeline_layout = QVBoxLayout(self.timeline_container)
        self.timeline_layout.setContentsMargins(2, 2, 4, 2)
        self.timeline_layout.setSpacing(4)
        self.timeline_layout.addStretch()
        self.timeline_scroll.setWidget(self.timeline_container)
        self.timeline_scroll.setVisible(False)
        pop.addWidget(self.timeline_scroll, 1)

        # Keeps divider/footer anchored at bottom when user drags height taller without timeline rows.
        self._popover_flex_spacer = QWidget()
        self._popover_flex_spacer.setStyleSheet("background: transparent;")
        self._popover_flex_spacer.setVisible(False)
        pop.addWidget(self._popover_flex_spacer, 1)

        # Hairline divider
        divider = QFrame()
        divider.setFixedHeight(1)
        divider.setStyleSheet("background-color: rgba(255, 255, 255, 24); border: none;")
        pop.addWidget(divider)

        # Action footer
        footer = QHBoxLayout()
        footer.setContentsMargins(0, 0, 0, 0)
        footer.setSpacing(7)

        self.doctor_btn = QPushButton("Check System")
        self.doctor_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.doctor_btn.setIcon(icons.ui_icon("doctor", icons.SKY, 13))
        self.doctor_btn.setIconSize(QSize(13, 13))
        self.doctor_btn.setStyleSheet(
            "QPushButton {"
            "  background-color: rgba(255, 255, 255, 16);"
            "  color: #F3F4F7;"
            "  border: 1px solid rgba(255, 255, 255, 24);"
            "  border-radius: 7px;"
            "  padding: 5px 10px;"
            "  font-size: 11px;"
            "  font-weight: 600;"
            "}"
            "QPushButton:hover { background-color: rgba(255, 255, 255, 28); }"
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
        self.model_chip.setStyleSheet(
            "QPushButton {"
            "  background-color: rgba(255, 255, 255, 10);"
            "  color: #B2B8C5;"
            "  border: 1px solid rgba(255, 255, 255, 20);"
            "  border-radius: 7px;"
            "  padding: 5px 9px;"
            "  font-size: 10.6px;"
            "  text-align: left;"
            "}"
            "QPushButton:hover { color: #F3F4F7; background-color: rgba(255, 255, 255, 20); }"
        )
        self.model_chip.clicked.connect(lambda: self.open_settings(focus_key=False))
        footer.addWidget(self.model_chip, 1)

        self.quit_btn = IconButton("quit", "Quit Freefall", size=26, icon_size=13, color=icons.INK3)
        self.quit_btn.clicked.connect(self.quit_app)
        footer.addWidget(self.quit_btn)

        self.resize_grip = ResizeGripHandle(self.popover)
        self.resize_grip.resize_started.connect(self._on_resize_started)
        self.resize_grip.resize_delta.connect(self._on_resize_delta)
        self.resize_grip.resize_finished.connect(self._on_resize_finished)
        self.resize_grip.reset_requested.connect(self._reset_window_geometry)
        footer.addWidget(self.resize_grip, 0, Qt.AlignmentFlag.AlignBottom | Qt.AlignmentFlag.AlignRight)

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
            f"  padding: 4px 11px;"
            f"  font-size: 11px;"
            f"  font-weight: 600;"
            f"}}"
            f"QPushButton:hover {{ background-color: {hover_bg}; }}"
        )

    def _style_mode_buttons(self) -> None:
        for key, btn in self._mode_buttons.items():
            active = key == self._mode
            if key == "drive":
                btn.setIcon(icons.ui_icon("drive", "#FFFFFF" if active else icons.INK2, 12))
            if active:
                bg = "rgba(255, 114, 70, 228)" if key != "guide" else "rgba(126, 175, 255, 215)"
                text_col = "#FFFFFF" if key != "guide" else "#10131A"
                btn.setStyleSheet(
                    "QPushButton {"
                    f"  background-color: {bg};"
                    f"  color: {text_col};"
                    "  border: none;"
                    "  border-radius: 7px;"
                    "  font-size: 11px;"
                    "  font-weight: 700;"
                    "  padding: 0 8px;"
                    "}"
                )
            else:
                btn.setStyleSheet(
                    "QPushButton {"
                    "  background-color: #13161E;"
                    "  color: #AEB4C2;"
                    "  border: 1px solid rgba(255, 255, 255, 22);"
                    "  border-radius: 7px;"
                    "  font-size: 11px;"
                    "  font-weight: 500;"
                    "  padding: 0 8px;"
                    "}"
                    "QPushButton:hover { color: #F3F4F7; background-color: rgba(255, 255, 255, 18); }"
                )

    def _clear_mode_examples(self) -> None:
        for w in self._mode_example_widgets:
            self.mode_examples_layout.removeWidget(w)
            w.deleteLater()
        self._mode_example_widgets.clear()

    def _add_example_pills(self, prompts: list[str]) -> None:
        self._clear_mode_examples()
        if not prompts:
            return
        row = QHBoxLayout()
        row.setContentsMargins(0, 2, 0, 0)
        row.setSpacing(6)
        for text in prompts:
            chip = QPushButton(text)
            chip.setCursor(Qt.CursorShape.PointingHandCursor)
            chip.setToolTip("Click to load this prompt")
            chip.setStyleSheet(
                "QPushButton {"
                "  background-color: rgba(255, 255, 255, 14);"
                "  color: #DCE0EA;"
                "  border: 1px solid rgba(255, 255, 255, 24);"
                "  border-radius: 8px;"
                "  padding: 4px 8px;"
                "  font-size: 10.4px;"
                "  text-align: left;"
                "}"
                "QPushButton:hover {"
                "  background-color: rgba(255, 114, 70, 44);"
                "  border-color: rgba(255, 114, 70, 145);"
                "  color: #FFFFFF;"
                "}"
            )
            chip.clicked.connect(lambda _c=False, p=text: self._fill_example_prompt(p))
            row.addWidget(chip)
        row.addStretch()
        container = QWidget()
        container.setStyleSheet("background: transparent;")
        container.setLayout(row)
        self.mode_examples_layout.addWidget(container)
        self._mode_example_widgets.append(container)

    def _fill_example_prompt(self, text: str) -> None:
        self.prompt_input.setText(text)
        self.prompt_input.setFocus()
        self.prompt_input.setCursorPosition(len(text))

    def _effective_run_mode(self) -> str:
        return self._mode

    def _update_mode_card(self) -> None:
        mode = self._mode
        if mode == "drive":
            self.mode_card_icon.setPixmap(icons.ui_pixmap("drive", icons.CANOPY, 14))
            self.mode_card_title.setText("Drive Mode")
            self.mode_card_tag.setText("Full control")
            self.mode_card_body.setText(
                "Controls your desktop through Wayland RemoteDesktop portal with "
                "safety confirmations before risky clicks. Press <b>Meta+Esc</b> "
                "anytime for emergency stop."
            )
            self._add_example_pills(["Describe what is on screen", "Open YouTube in Brave"])
        elif mode == "dry-run":
            self.mode_card_icon.setPixmap(icons.ui_pixmap("shield", icons.LANDED, 14))
            self.mode_card_title.setText("Dry-run Preview")
            self.mode_card_tag.setText("Plan only · Safe")
            self.mode_card_body.setText(
                "Sees the screen and plans every step so you can verify what Freefall "
                "would do — posts <b>zero clicks or keystrokes</b>."
            )
            self._add_example_pills(["Describe what is on screen", "Find the Settings button"])
        elif mode == "background":
            self.mode_card_icon.setPixmap(icons.ui_pixmap("lock", icons.SKY, 14))
            self.mode_card_title.setText("Background Mode")
            self.mode_card_tag.setText("Single app · Pointer-free")
            self.mode_card_body.setText(
                "Automates one chosen app through Linux AT-SPI accessibility without "
                "moving your mouse pointer or stealing focus. Pick a target app above."
            )
            self._add_example_pills(["List visible buttons", "Summarize this window"])
        else:
            self.mode_card_icon.setPixmap(icons.ui_pixmap("eye", icons.SKY, 14))
            self.mode_card_title.setText("Guide Mode & Quick Start")
            self.mode_card_tag.setText("No clicks")
            self.mode_card_body.setText(
                "Points, highlights, and explains steps on screen without clicking.<br>"
                "<br>"
                "<b>Quick Guide</b><br>"
                "• <b>Live Hands-Free</b>: click the live icon (<b>Ctrl+Shift+L</b>) to talk "
                "continuously; say <b>\"stop\"</b> or <b>\"para\"</b> to cancel.<br>"
                "• <b>Push-to-Talk</b>: click the mic icon (<b>Ctrl+Space</b> / <b>F8</b>).<br>"
                "• <b>Emergency Stop</b>: press <b>Meta+Esc</b> anytime.<br>"
                "• <b>Modes</b>: <b>Drive</b> (control), <b>Dry-run</b> (plan only), "
                "<b>Background</b> (one app), <b>Guide</b> (explain)."
            )
            self._add_example_pills(["Show me how to search here", "Explain what is on my screen"])

        show_card = (
            not self._running
            and not self._live_active
            and not self._live_preview
            and not self._mode_card_dismissed
            and self._doctor_report is None
            and self.answer_card.isHidden()
            and self.timeline_scroll.isHidden()
        )
        self.mode_card.setVisible(show_card)

    def _set_mode(self, mode: str, *, user_initiated: bool = False) -> None:
        if mode not in _MODE_LABELS:
            return
        self._mode = mode
        btn = self._mode_buttons.get(mode)
        if btn is not None and not btn.isChecked():
            btn.setChecked(True)
        is_bg = mode == "background"
        self.private_row.setVisible(is_bg)
        if is_bg:
            self._ensure_apps_catalog(refresh_running=True)
        else:
            self._hide_app_picker()
        if user_initiated:
            self._mode_card_dismissed = False
            if self._doctor_report is not None and not self._running:
                self._dismiss_doctor(refit=False)
            elif not self.answer_card.isHidden() and not self._running and not self._live_active:
                self.answer_card.setVisible(False)
                self.retry_brain_btn.setVisible(False)
            if not self._running and not self._live_active:
                self._clear_timeline()
        self._style_mode_buttons()
        self._refresh_live_bar()
        self._update_mode_card()
        self._refresh_status_display()
        self._refit()

    def _active_pii_redaction(self) -> str:
        return config_store.normalize_pii_redaction(self._cfg.get("pii_redaction"))

    def _active_pii_model(self) -> str:
        return str(self._cfg.get("pii_redaction_model", config_store.DEFAULT_PII_MODEL)).strip() or config_store.DEFAULT_PII_MODEL

    def _active_pii_threshold(self) -> float:
        return config_store.clamp_pii_threshold(self._cfg.get("pii_redaction_threshold"))

    def _active_pii_padding(self) -> int:
        return config_store.clamp_pii_padding(self._cfg.get("pii_redaction_padding"))

    def _refresh_key_banner(self) -> None:
        self._missing_key_env: str | None = None
        provider = self._active_provider()
        ok, key_name = config_store.has_key_for_provider(provider)
        if not ok and key_name:
            self._missing_key_env = key_name
            self.key_banner_label.setText(f"{key_name} is not set for {config_store.short_model_name(provider)}.")
            self.key_banner.setVisible(True)
            return
        stt_key = voice_stt.stt_needs_key(self._active_stt())
        if stt_key and not config_store.secret_status(stt_key).is_set:
            self._missing_key_env = stt_key
            self.key_banner_label.setText(f"{stt_key} is not set for voice input.")
            self.key_banner.setVisible(True)
            return
        self.key_banner.setVisible(False)

    def _refresh_status_display(self) -> None:
        word = _STATE_WORDS.get(self._state, "Ready")
        private = self._is_private()
        self.status_label.setText(word)

        provider = self._active_provider()
        decider = self._active_decider()
        stt = self._active_stt()
        lang = self._active_stt_language() or "auto"
        model_short = config_store.short_model_name(provider)
        chip_avail = max(110, self._popover_width - 215)
        chip_text = self.model_chip.fontMetrics().elidedText(
            model_short, Qt.TextElideMode.ElideRight, chip_avail
        )
        self.model_chip.setText(chip_text)
        tts_spec = str(self._cfg.get("tts", config_store.DEFAULT_TTS)).strip() or "off"
        tts_state = "on" if self._tts_enabled else "off"
        self.model_chip.setToolTip(
            f"Provider: {provider}\nDecider: {decider}\nSTT: {stt} ({lang})\n"
            f"TTS: {tts_spec} ({tts_state})\nClick to edit settings"
        )
        self._refresh_tts_toggle_btn()

        full_subtitle = self._detail.strip() if self._detail.strip() else model_short
        sub_avail = 200 if self._expanded else 135
        self.subtitle_label.setText(
            self.subtitle_label.fontMetrics().elidedText(
                full_subtitle, Qt.TextElideMode.ElideRight, sub_avail
            )
        )
        self.subtitle_label.setToolTip(full_subtitle)
        self.drop_badge.set_state(self._state, private=private)
        pii_on = self._active_pii_redaction() == "on"
        self.pii_pill_badge.setVisible(pii_on)
        self.pii_popover_badge.setVisible(pii_on)

        live_visible = self._live_active or self._live_preview
        self._refresh_skydive_pill(live_visible)

        if live_visible:
            self.live_pill_btn.set_appearance(
                "live",
                color="#FFFFFF",
                bg=icons.SKYDIVE_BLUE,
                border="1px solid rgba(255, 255, 255, 90)",
                hover_bg=icons.SKYDIVE_BLUE_HI,
                pressed_bg=icons.SKYDIVE_BLUE_DEEP,
            )
            self.live_pill_btn.setToolTip("End Live hands-free mode (Ctrl+Space / Ctrl+Shift+L)")
        else:
            self.live_pill_btn.set_appearance(
                "live",
                color=icons.LIVE,
                bg="rgba(34, 200, 155, 26)",
                border="1px solid rgba(34, 200, 155, 92)",
                hover_bg="rgba(34, 200, 155, 48)",
                pressed_bg="rgba(34, 200, 155, 72)",
            )
            self.live_pill_btn.setToolTip("Speak to Freefall (Ctrl+Space)")

        self.pill_stop_btn.setVisible(self._running and not self._live_active)
        if self._running and not self._live_active:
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
            self.send_btn.setToolTip("Send task to Live session" if self._live_active else "Send prompt")

        self.state_changed.emit(self._state, private)

    def _set_state(self, state: str, detail: str | None = None) -> None:
        self._state = state if state in _GUI_STATES else "idle"
        if detail is not None:
            self._detail = detail
        self._refresh_status_display()

    def _available_screen_size(self) -> tuple[int | None, int | None]:
        screen = QGuiApplication.screenAt(self.geometry().center()) or QGuiApplication.primaryScreen()
        if screen is None:
            return None, None
        geo = screen.availableGeometry()
        return int(geo.width()), int(geo.height())

    def _sync_popover_spacer(self) -> None:
        if not hasattr(self, "_popover_flex_spacer"):
            return
        self._popover_flex_spacer.setVisible(
            self._popover_height > 0 and self.timeline_scroll.isHidden()
        )

    def _apply_window_dimensions(self) -> None:
        avail_w, avail_h = self._available_screen_size()
        self._popover_width, self._popover_height = _clamp_popover_size(
            self._popover_width,
            self._popover_height,
            avail_w=avail_w,
            avail_h=avail_h,
        )
        self.popover.setFixedWidth(self._popover_width)
        if hasattr(self, "floating_cards"):
            self.floating_cards.setMinimumWidth(min(380, self._popover_width))
            self.floating_cards.setMaximumWidth(self._popover_width)
        self.pill.setMaximumWidth(max(COLLAPSED_PILL_MIN_WIDTH, self._popover_width))
        if self._popover_height > 0:
            self.popover.setFixedHeight(self._popover_height)
        else:
            self.popover.setMinimumHeight(0)
            self.popover.setMaximumHeight(16777215)
        self._sync_popover_spacer()
        self._update_timeline_height()
        self._refresh_status_display()

    def _on_resize_started(self) -> None:
        self._hide_app_picker()
        cur_h = self._popover_height if self._popover_height > 0 else self.popover.height()
        self._resize_start_size = (self._popover_width, max(RESIZE_HEIGHT_MIN, cur_h))

    def _on_resize_delta(self, dx: int, dy: int) -> None:
        start_w, start_h = self._resize_start_size
        avail_w, avail_h = self._available_screen_size()
        # Keep top-left anchored while dragging bottom-right corner.
        new_w, new_h = _clamp_popover_size(
            max(RESIZE_WIDTH_MIN, start_w + dx),
            max(RESIZE_HEIGHT_MIN, start_h + dy),
            avail_w=avail_w,
            avail_h=avail_h,
        )
        if (new_w, new_h) == (self._popover_width, self._popover_height):
            return
        top_left = self.pos()
        self._popover_width = new_w
        self._popover_height = new_h
        self._apply_window_dimensions()
        self.adjustSize()
        self.move(top_left)

    def _on_pill_resize_delta(self, dx: int, _dy: int) -> None:
        start_w, _start_h = self._resize_start_size
        avail_w, avail_h = self._available_screen_size()
        new_w, _ = _clamp_popover_size(
            max(RESIZE_WIDTH_MIN, start_w + dx),
            0,
            avail_w=avail_w,
            avail_h=avail_h,
        )
        if new_w == self._popover_width:
            return
        top_left = self.pos()
        self._popover_width = new_w
        self._apply_window_dimensions()
        self.adjustSize()
        self.move(top_left)

    def _on_resize_finished(self) -> None:
        self._clamp_to_screen()
        self._save_window_geometry()

    def _save_window_geometry(self, *, reset: bool = False) -> None:
        cfg = self._load_config_safe()
        save_w = 0 if reset else int(self._popover_width)
        save_h = 0 if reset else int(self._popover_height)
        try:
            config_store.write_config(
                str(cfg.get("provider", config_store.DEFAULT_PROVIDER)),
                str(cfg.get("decider", config_store.DEFAULT_DECIDER)),
                config_store.clamp_max_width(cfg.get("max_width", config_store.DEFAULT_MAX_WIDTH)),
                stt=str(cfg.get("stt", config_store.DEFAULT_STT)),
                stt_language=str(cfg.get("stt_language", config_store.DEFAULT_STT_LANGUAGE)),
                tts=str(cfg.get("tts", config_store.DEFAULT_TTS)),
                tts_enabled=bool(cfg.get("tts_enabled", config_store.DEFAULT_TTS_ENABLED)),
                tts_rate=config_store.clamp_tts_rate(cfg.get("tts_rate", config_store.DEFAULT_TTS_RATE)),
                window_width=save_w,
                window_height=save_h,
            )
            self._cfg["window_width"] = save_w
            self._cfg["window_height"] = save_h
            self._log.write("ui", f"Saved window geometry ({save_w}x{save_h})")
        except (OSError, ValueError) as exc:
            self._log.write("ui", f"Could not save window geometry: {exc}")

    def _reset_window_geometry(self) -> None:
        self._popover_width = _facade_attr("WINDOW_WIDTH", WINDOW_WIDTH)
        self._popover_height = 0
        self._apply_window_dimensions()
        self._refit()
        self._save_window_geometry(reset=True)

    def _update_timeline_height(self) -> None:
        avail_w, avail_h = self._available_screen_size()
        del avail_w
        if self._popover_height > 0:
            # Allow timeline to expand freely inside the user-resized popover.
            clamped = max(120, self._popover_height - 160)
        elif avail_h is None:
            clamped = TIMELINE_MAX_HEIGHT
        else:
            clamped = max(180, min(TIMELINE_MAX_HEIGHT, avail_h - 320))
        self.timeline_scroll.setMaximumHeight(clamped)
        if self._doctor_report is not None:
            content_h = self.timeline_container.sizeHint().height() + 8
            self.timeline_scroll.setMinimumHeight(min(clamped, max(160, content_h)))
        else:
            self.timeline_scroll.setMinimumHeight(0)
        self._sync_popover_spacer()

    def _sync_floating_cards_visibility(self) -> None:
        if not hasattr(self, "floating_cards"):
            return
        # why: check isHidden() instead of isVisible() because child.isVisible() is False while parent is hidden.
        any_visible = (
            not self.consent_banner.isHidden()
            or not self.confirm_banner.isHidden()
            or not self.answer_card.isHidden()
        )
        self.floating_cards.setVisible(any_visible)

    def _refit(self) -> None:
        self._sync_floating_cards_visibility()
        self._update_timeline_height()
        if self._popover_height <= 0:
            self.popover.adjustSize()
        self.adjustSize()
        self._clamp_to_screen()

    def _refresh_skydive_pill(self, live_visible: bool) -> None:
        if not hasattr(self, "pill_input"):
            return
        phase = self._live_phase if live_visible else "idle"
        show_orb = live_visible and phase in ("starting", "listening", "hearing", "transcribing", "acting", "speaking", "muted")
        self.drop_badge.setVisible(not show_orb)
        self.skydive_orb.setVisible(show_orb)
        if show_orb:
            self.skydive_orb.set_mode(phase if phase in ("starting", "acting", "speaking", "muted") else "listening")

        is_acting = live_visible and phase == "acting" and bool(self._live_task_title)
        show_input = not is_acting or self.pill_input.hasFocus()
        self.pill_task_label.setVisible(is_acting and not show_input)
        self.pill_input.setVisible(show_input)
        if is_acting:
            elided = self.pill_task_label.fontMetrics().elidedText(
                self._live_task_title, Qt.TextElideMode.ElideRight, 210
            )
            self.pill_task_label.setText(elided)
            self.pill_task_label.setToolTip(f"{self._live_task_title}\nClick to type a correction")

        if not live_visible:
            self.pill_input.setPlaceholderText("Control computer")
            self.pill_input.setReadOnly(False)
            self.pill_waveform.setVisible(False)
            self.pill_live_stop_btn.setVisible(False)
            self.pill_subchip.setVisible(False)
            return

        if phase == "starting":
            self.pill_input.setPlaceholderText("Starting voice...")
            self.pill_input.setReadOnly(False)
            self.pill_waveform.setVisible(False)
        elif phase in ("listening", "hearing", "transcribing", "speaking"):
            self.pill_input.setPlaceholderText("Talk or type")
            self.pill_input.setReadOnly(False)
            self.pill_waveform.setVisible(True)
        elif phase == "acting":
            self.pill_input.setPlaceholderText("Steer or talk...")
            self.pill_input.setReadOnly(False)
            self.pill_waveform.setVisible(True)
        else:
            self.pill_input.setPlaceholderText("Mic muted — type a task")
            self.pill_input.setReadOnly(False)
            self.pill_waveform.setVisible(False)

        self.pill_live_stop_btn.setVisible(True)
        self._refresh_subchip()

    def _refresh_subchip(self) -> None:
        if not hasattr(self, "pill_subchip"):
            return
        live_visible = self._live_active or self._live_preview
        if not live_visible:
            self.pill_subchip.setVisible(False)
            self.slow_conn_badge.setVisible(False)
            return
        text = self._live_subchip_text.strip()
        if not text:
            text = {
                "starting": "Starting voice...",
                "listening": "Listening",
                "hearing": "Hearing you...",
                "transcribing": "Transcribing...",
                "acting": self._live_task_title or "Working...",
                "speaking": "Speaking...",
                "muted": "Mic muted",
            }.get(self._live_phase, "Listening")
        if self._live_phase == "listening":
            secs = self._live_idle_remaining_seconds()
            if secs is not None:
                text = f"{text} · {secs}s"
        dot_color = icons.HOLD if (self._live_phase == "muted" or self._slow_connection_active) else icons.SKYDIVE_BLUE_HI
        self.subchip_dot.setStyleSheet(f"background-color: {dot_color}; border-radius: 4px;")
        self.subchip_label.setText(text)
        self.slow_conn_badge.setVisible(self._slow_connection_active)
        self.pill_subchip.setVisible(True)

    def _mark_live_progress(self, status_text: str | None = None, *, restart_timer: bool = False) -> None:
        self._voice.mark_live_progress(status_text, restart_timer=restart_timer)

    def _clear_slow_connection(self) -> None:
        self._voice.clear_slow_connection()

    def _on_slow_connection_timeout(self) -> None:
        self._voice.on_slow_connection_timeout()

    def _has_open_live_banner(self) -> bool:
        return self._voice.has_open_live_banner()

    def _restore_live_idle_phase(self) -> None:
        self._voice.restore_live_idle_phase()

    def _can_run_live_idle_timer(self) -> bool:
        return self._voice.can_run_live_idle_timer()

    def _stop_live_idle_timer(self) -> None:
        self._voice.stop_live_idle_timer()

    def _live_idle_remaining_seconds(self) -> int | None:
        return self._voice.live_idle_remaining_seconds()

    def _sync_live_idle_timer(self, *, reset: bool = False) -> None:
        self._voice.sync_live_idle_timer(reset=reset)

    def _on_live_idle_timeout(self) -> None:
        self._voice.on_live_idle_timeout()

    def _submit_pill_input(self) -> None:
        text = self.pill_input.text().strip()
        if not text:
            return
        self.pill_input.clear()
        if self._live_active and self._live_backend_ready:
            self._dispatch_live_task(text, source="typed")
            return
        self.prompt_input.setText(text)
        self.submit_prompt()

    def set_expanded(self, expanded: bool, *, adjust_pos: bool = True, user_initiated: bool = False) -> None:
        old_right = self.x() + self.width()
        self._expanded = bool(expanded)
        if user_initiated and self._live_active:
            self._user_expanded_during_live = self._expanded
        if not self._expanded:
            self._hide_app_picker()
        self.popover.setVisible(self._expanded)
        self.expand_btn.set_appearance("collapse" if self._expanded else "expand", color=icons.INK2)
        self._refresh_status_display()
        self._update_timeline_height()
        self.adjustSize()
        if adjust_pos:
            self.move(old_right - self.width(), self.y())
            self._clamp_to_screen()

    def _bring_to_front(self) -> None:
        self.show()
        self.raise_()
        self.activateWindow()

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
        x, y = clamp_window_to_screen(self.x(), self.y(), self.width(), self.height(), geo, margin=4)
        if x != self.x() or y != self.y():
            self.move(x, y)

    def _on_anim_tick(self) -> None:
        self._anim_phase = (self._anim_phase + 0.05) % 1.0
        self.drop_badge.set_phase(self._anim_phase)
        if hasattr(self, "skydive_orb"):
            self.skydive_orb.set_phase(self._anim_phase)
        if hasattr(self, "pill_waveform"):
            self.pill_waveform.set_phase(self._anim_phase)
        if self._live_idle_deadline is not None and self._can_run_live_idle_timer():
            secs = self._live_idle_remaining_seconds()
            if secs != self._live_idle_last_secs:
                self._live_idle_last_secs = secs
                self._refresh_subchip()

    def _on_confirm_tick(self) -> None:
        if self.confirm_banner.isHidden():
            self._confirm_timer.stop()
            return
        remaining = self._confirm_deadline - time.monotonic()
        if remaining <= 0:
            self._confirm_timer.stop()
            cid = self._pending_confirm_id
            self._pending_confirm_id = None
            payload: dict[str, Any] = {"op": "confirm", "approved": False}
            if cid:
                payload["confirm_id"] = cid
            self._write_stdin_json(payload)
            self._log.write("confirm", f"Timed out -> sent approved=false (confirm_id={cid or '-'})")
            self.confirm_banner.setVisible(False)
            self._append_timeline("x", icons.HOLD, "confirm", "Timed out — denied")
            self._sync_live_idle_timer(reset=True)
            self._refresh_subchip()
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
        if not self.confirm_banner.isHidden():
            self._reply_confirm(False)
            return
        if self._overlay.state.has_content():
            self._overlay.clear()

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
        width = max(260, self.private_row.width())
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
        if hasattr(self, "pill_task_label") and obj is self.pill_task_label:
            if event.type() == QEvent.Type.MouseButtonPress and hasattr(self, "pill_input"):
                self.pill_task_label.setVisible(False)
                self.pill_input.setVisible(True)
                self.pill_input.setFocus()
                return True
        if hasattr(self, "private_input") and obj is self.private_input:
            etype = event.type()
            if etype in (QEvent.Type.MouseButtonPress, QEvent.Type.FocusIn):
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

    # ---- Voice & Always-On Live Delegations ----
    def _set_mic_idle_appearance(self) -> None:
        self._voice.set_mic_idle_appearance()

    def _set_mic_recording_appearance(self) -> None:
        self._voice.set_mic_recording_appearance()

    def toggle_voice_input(self) -> None:
        self._voice.toggle_voice_input()

    def start_voice_input(self) -> None:
        self._voice.start_voice_input()

    def _on_voice_tick(self) -> None:
        self._voice.on_voice_tick()

    def stop_voice_input(self, *, cancel: bool = False) -> None:
        self._voice.stop_voice_input(cancel=cancel)

    def _on_transcript_ready(
        self,
        gen: int,
        text: str,
        err: str,
        peak_rms: float = 0.0,
        duration_ms: int = 0,
    ) -> None:
        self._voice.on_transcript_ready(gen, text, err, peak_rms=peak_rms, duration_ms=duration_ms)

    def _live_mode_badge_text(self) -> str:
        return self._voice.live_mode_badge_text()

    def _live_phase_label(self) -> str:
        return self._voice.live_phase_label()

    def _style_live_toggle_btn(self, btn: QPushButton, active: bool, active_rgba: str, color: str) -> None:
        self._voice.style_live_toggle_btn(btn, active, active_rgba, color)

    def _refresh_live_bar(self) -> None:
        self._voice.refresh_live_bar()

    def _refresh_tts_toggle_btn(self) -> None:
        self._voice.refresh_tts_toggle_btn()

    def _set_tts_enabled(self, enabled: bool, *, persist: bool = False) -> None:
        self._voice.set_tts_enabled(enabled, persist=persist)

    def _toggle_header_tts(self) -> None:
        self._voice.toggle_header_tts()

    def _toggle_live_mute(self) -> None:
        self._voice.toggle_live_mute()

    def _toggle_live_tts(self) -> None:
        self._voice.toggle_live_tts()

    def toggle_live_mode(self) -> None:
        self._voice.toggle_live_mode()

    def start_live_mode(self) -> None:
        self._voice.start_live_mode()

    def stop_live_mode(self, *, close_process: bool = True) -> None:
        self._voice.stop_live_mode(close_process=close_process)

    def _stop_live_stt_stream(self) -> None:
        self._voice.stop_live_stt_stream()

    def _coalesce_delay_ms(self, text: str) -> int:
        return self._voice.coalesce_delay_ms(text)

    def _clear_coalesced_voice(self) -> None:
        self._voice.clear_coalesced_voice()

    def _flush_coalesced_voice(self) -> None:
        self._voice.flush_coalesced_voice()

    def _on_live_raw_frame(self, pcm: bytes, _gated: bool) -> None:
        self._voice.on_live_raw_frame(pcm, _gated)

    def _on_live_audio_chunk(self, pcm_b64: str) -> None:
        self._voice.on_live_audio_chunk_b64(pcm_b64)

    def _on_live_speech_audio(self, pcm: bytes) -> None:
        self._voice.on_live_speech_audio(pcm)

    def _on_live_speech_discarded(self) -> None:
        self._voice.on_live_speech_discarded()

    def _on_live_stream_fallback(
        self,
        gen: int,
        utt_seq: int,
        wav_bytes: bytes,
        peak_rms: float,
        speech_ms: int,
    ) -> None:
        self._voice.on_live_stream_fallback(gen, utt_seq, wav_bytes, peak_rms, speech_ms)

    def _on_live_level(self, level: float, _speaking: bool) -> None:
        self._voice.on_live_level(level, _speaking)

    def _on_live_speech_start(self) -> None:
        self._voice.on_live_speech_start()

    def _on_live_mic_error(self, msg: str) -> None:
        self._voice.on_live_mic_error(msg)

    def _on_live_interim(self, wav_bytes: bytes, peak_rms: float, speech_ms: int) -> None:
        self._voice.on_live_interim(wav_bytes, peak_rms, speech_ms)

    def _on_live_interim_result(
        self,
        gen: int,
        utt_seq: int,
        text: str,
        peak_rms: float,
        speech_ms: int,
    ) -> None:
        self._voice.on_live_interim_result(gen, utt_seq, text, peak_rms, speech_ms)

    def _on_live_utterance(self, wav_bytes: bytes, peak_rms: float, speech_ms: int) -> None:
        self._voice.on_live_utterance(wav_bytes, peak_rms, speech_ms)

    def _on_live_stt_result(
        self,
        gen: int,
        text: str,
        peak_rms: float,
        speech_ms: int,
        utt_seq: int | None = None,
    ) -> None:
        self._voice.on_live_stt_result(gen, text, peak_rms, speech_ms, utt_seq=utt_seq)

    def _on_live_stt_error(self, gen: int, err: str, utt_seq: int | None = None) -> None:
        self._voice.on_live_stt_error(gen, err, utt_seq=utt_seq)

    def _dispatch_live_task(
        self,
        text: str,
        *,
        source: str = "typed",
        queue: bool = False,
        _allow_steer: bool = True,
    ) -> None:
        self._voice.dispatch_live_task(text, source=source, queue=queue, _allow_steer=_allow_steer)

    def _sync_mic_echo_suppression(self) -> None:
        self._voice.sync_mic_echo_suppression()

    def _play_sound_cue(self, cue_name: str) -> None:
        self._voice.play_sound_cue(cue_name)

    def _on_cue_state(self, playing: bool) -> None:
        self._voice.on_cue_state(playing)

    def _on_global_voice_hotkey(self) -> None:
        self._voice.on_global_voice_hotkey()

    def _on_live_tts_state(self, speaking: bool) -> None:
        self._voice.on_live_tts_state(speaking)

    # ---- Dragging ----
    def mousePressEvent(self, event) -> None:  # noqa: N802
        if event.button() == Qt.MouseButton.LeftButton:
            if self.pill.geometry().contains(event.position().toPoint()):
                self._drag_offset = event.globalPosition().toPoint() - self.frameGeometry().topLeft()
                event.accept()
                return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event) -> None:  # noqa: N802
        if self._drag_offset is not None and (event.buttons() & Qt.MouseButton.LeftButton):
            self._hide_app_picker()
            self.move(event.globalPosition().toPoint() - self._drag_offset)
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

    # ---- Answer, Mode Card & Timeline ----
    def _dismiss_answer(self) -> None:
        self.answer_card.setVisible(False)
        self.retry_brain_btn.setVisible(False)
        self._update_mode_card()
        self._refit()

    def _show_answer(
        self,
        text: str,
        *,
        title: str = "Answer",
        is_error: bool = False,
        show_reset_brain: bool = False,
    ) -> None:
        self._last_answer = text
        self._answer_is_error = is_error
        self.answer_title.setText(title)
        self.answer_title.setStyleSheet(
            f"font-size: 10.5px; font-weight: 700; color: {icons.CUTAWAY if is_error else icons.INK2};"
        )
        self.answer_card.setStyleSheet(
            "QFrame#answerCard {"
            "  background-color: #141720;"
            f"  border: 1px solid {'rgba(255, 85, 119, 140)' if is_error else 'rgba(255, 255, 255, 26)'};"
            "  border-radius: 11px;"
            "}"
        )
        self.answer_text.setText(text)
        self.retry_brain_btn.setVisible(bool(show_reset_brain))
        self.retry_brain_btn.setEnabled(not self._resetting_brain)
        self.answer_card.setVisible(True)
        self._mode_card_dismissed = True
        self._update_mode_card()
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
        self._sync_popover_spacer()

    def _append_timeline(
        self,
        icon_name: str,
        color: str,
        tag: str,
        text: str,
        *,
        max_rows: int | None = TIMELINE_MAX_ROWS,
        text_color: str = "#B4BAC8",
    ) -> None:
        row = QWidget()
        layout = QHBoxLayout(row)
        layout.setContentsMargins(4, 2, 4, 2)
        layout.setSpacing(7)
        glyph = QLabel()
        glyph.setPixmap(icons.ui_pixmap(icon_name, color, 12))
        glyph.setFixedSize(14, 14)
        layout.addWidget(glyph, 0, Qt.AlignmentFlag.AlignTop)

        if tag:
            html = (
                f"<span style='color:#F3F4F7; font-weight:600;'>{self._escape_html(tag)}</span> "
                f"<span style='color:{text_color};'>{self._escape_html(text)}</span>"
            )
        else:
            html = f"<span style='color:{text_color};'>{self._escape_html(text)}</span>"
        body = QLabel(html)
        body.setTextFormat(Qt.TextFormat.RichText)
        body.setWordWrap(True)
        body.setStyleSheet("font-size: 11px;")
        layout.addWidget(body, 1)

        insert_pos = max(0, self.timeline_layout.count() - 1)
        self.timeline_layout.insertWidget(insert_pos, row)
        self._timeline_rows.append(row)
        if max_rows is not None and len(self._timeline_rows) > max_rows:
            old = self._timeline_rows.pop(0)
            self.timeline_layout.removeWidget(old)
            old.deleteLater()
        self.timeline_scroll.setVisible(True)
        self._mode_card_dismissed = True
        self._update_mode_card()
        QTimer.singleShot(15, self._scroll_timeline_bottom)
        self._refit()

    def _scroll_timeline_bottom(self) -> None:
        try:
            sb = self.timeline_scroll.verticalScrollBar()
            sb.setValue(sb.maximum())
        except RuntimeError:
            pass

    @staticmethod
    def _escape_html(text: str) -> str:
        return (
            text.replace("&", "&amp;")
            .replace("<", "&lt;")
            .replace(">", "&gt;")
        )

    # ---- Structured Doctor Renderer ----
    def _dismiss_doctor(self, *, refit: bool = True) -> None:
        self._doctor_report = None
        self._doctor_raw_lines = []
        self.doctor_summary_banner.setVisible(False)
        self._clear_timeline()
        self._mode_card_dismissed = False
        self._update_mode_card()
        if refit:
            self._refit()

    def _toggle_doctor_optional(self) -> None:
        if self._doctor_report is None:
            return
        self._doctor_show_optional = not self._doctor_show_optional
        self._render_doctor_report(self._doctor_report)

    def _render_doctor_report(self, report: doctor_parser.DoctorReport) -> None:
        self._doctor_report = report
        self._clear_timeline()

        border = "rgba(56, 201, 139, 140)" if report.passed else "rgba(255, 85, 119, 155)"
        if report.passed and report.warn_count > 0:
            border = "rgba(255, 187, 46, 150)"
        self.doctor_summary_banner.setStyleSheet(
            "QFrame#doctorSummaryBanner {"
            "  background-color: #141720;"
            f"  border: 1px solid {border};"
            "  border-radius: 10px;"
            "}"
        )
        if report.passed and report.warn_count == 0:
            self.doctor_summary_icon.setPixmap(icons.ui_pixmap("check", icons.LANDED, 15))
        elif report.passed:
            self.doctor_summary_icon.setPixmap(icons.ui_pixmap("alert", icons.HOLD, 15))
        else:
            self.doctor_summary_icon.setPixmap(icons.ui_pixmap("x", icons.CUTAWAY, 15))
        self.doctor_summary_label.setText(report.summary)

        if report.optional_count > 0:
            action = "Hide optional" if self._doctor_show_optional else "Show optional"
            self.doctor_optional_btn.setText(f"{action} ({report.optional_count})")
            self.doctor_optional_btn.setVisible(True)
        else:
            self.doctor_optional_btn.setVisible(False)

        if report.fix_items:
            fix_lines = "\n".join(f"• {item}" for item in report.fix_items)
            self.doctor_fix_label.setText(f"Recommended fixes:\n{fix_lines}")
            self.doctor_fix_label.setVisible(True)
        else:
            self.doctor_fix_label.setVisible(False)
        self.doctor_summary_banner.setVisible(True)

        # Group items by section, skipping banner/all_good duplicates already summarized.
        grouped: dict[str, list[doctor_parser.DoctorItem]] = {}
        for item in report.items:
            if item.section == "Overview" and item.status == doctor_parser.STATUS_INFO and not item.detail:
                continue
            if item.section == "Summary" and item.label == "Status":
                continue
            if item.status == doctor_parser.STATUS_OPTIONAL and not self._doctor_show_optional:
                continue
            grouped.setdefault(item.section, []).append(item)

        ordered_sections = sorted(
            grouped.keys(),
            key=lambda s: (_DOCTOR_SECTION_ORDER.get(s, 50), s),
        )
        status_map = {
            doctor_parser.STATUS_OK: ("check", icons.LANDED, "#E9EDF5"),
            doctor_parser.STATUS_FAIL: ("x", icons.CUTAWAY, "#FFB4C2"),
            doctor_parser.STATUS_WARN: ("alert", icons.HOLD, "#FFE099"),
            doctor_parser.STATUS_OPTIONAL: ("optional", "#7A86A0", "#7A86A0"),
            doctor_parser.STATUS_INFO: ("dot", icons.SKY, "#B4BAC8"),
        }

        for section in ordered_sections:
            rows = grouped[section]
            if not rows:
                continue
            title = _DOCTOR_SECTION_DISPLAY.get(section, section).upper()
            hdr = QLabel(title)
            hdr.setStyleSheet(
                "font-size: 9.8px; font-weight: 700; color: #7F889E; "
                "letter-spacing: 0.7px; padding: 6px 4px 1px 4px;"
            )
            insert_pos = max(0, self.timeline_layout.count() - 1)
            self.timeline_layout.insertWidget(insert_pos, hdr)
            self._timeline_rows.append(hdr)

            for item in rows:
                icon_name, color, text_color = status_map.get(
                    item.status, ("dot", icons.SKY, "#B4BAC8")
                )
                self._append_timeline(
                    icon_name,
                    color,
                    item.label if item.detail else "",
                    item.detail if item.detail else item.label,
                    max_rows=None,
                    text_color=text_color,
                )

        self.timeline_scroll.setVisible(bool(self._timeline_rows))
        self._mode_card_dismissed = True
        self._update_mode_card()
        QTimer.singleShot(15, lambda: self.timeline_scroll.verticalScrollBar().setValue(0))
        self._refit()

    # ---- Settings ----
    def open_settings(self, *, focus_key: bool = False, focus_key_env: str | None = None) -> None:
        prev_confirm = (self._active_confirmations(), self._active_confirm_close())
        dialog_cls = _facade_attr("SettingsDialog", SettingsDialog)
        qdialog_cls = _facade_attr("QDialog", SettingsDialog.__mro__[1])
        dlg = dialog_cls(
            self._cfg,
            focus_key=focus_key,
            focus_key_env=focus_key_env,
            parent=self,
        )
        if dlg.exec() == qdialog_cls.DialogCode.Accepted:
            saved = dlg.saved_config()
            if saved is not None:
                self._cfg.update(saved)
                new_confirm = (self._active_confirmations(), self._active_confirm_close())
                tts_spec = str(self._cfg.get("tts", config_store.DEFAULT_TTS)).strip() or config_store.DEFAULT_TTS
                tts_enabled = bool(self._cfg.get("tts_enabled", config_store.DEFAULT_TTS_ENABLED))
                tts_rate = config_store.clamp_tts_rate(self._cfg.get("tts_rate", config_store.DEFAULT_TTS_RATE))
                self._speaker.configure(
                    spec=tts_spec,
                    enabled=tts_enabled,
                    rate=tts_rate,
                    env=config_store.build_child_env(
                        provider=self._active_provider(),
                        decider=self._active_decider(),
                        stt=self._active_stt(),
                        stt_language=self._active_stt_language(),
                        live_provider=self._active_live_provider(),
                    ),
                )
                self._set_tts_enabled(tts_enabled, persist=False)
                if self._warmup_tts and tts_enabled and self._speaker.spec != "off":
                    self._speaker.warmup()
                self._log.refresh_secrets()
                self._log.write(
                    "settings",
                    f"Updated config (provider={saved.get('provider')}, stt={saved.get('stt')}, "
                    f"confirmations={new_confirm[0]}, confirm_close={new_confirm[1]}, "
                    f"tts={tts_spec}, tts_enabled={tts_enabled}, tts_rate={tts_rate})",
                )
                self._refresh_key_banner()
                self._refresh_live_bar()
                self._refresh_status_display()
                self._refit()
                if new_confirm != prev_confirm:
                    if self._running or self._live_active:
                        self._show_answer(
                            "Confirmation mode updated in settings. The active session keeps the "
                            "previous confirmation mode until it is stopped and restarted.",
                            title="Confirmation mode updated",
                            is_error=False,
                        )
                    elif self._resetting_brain:
                        self._show_answer(
                            "Confirmation mode updated in settings. A brain reset is already in "
                            "progress; wait briefly before starting a new run.",
                            title="Brain reset in progress",
                            is_error=False,
                        )
                    elif _facade_attr("_is_tcp_port_open", _is_tcp_port_open)("127.0.0.1", 8765):
                        backend = _facade_attr("_find_freefall_backend", _find_freefall_backend)()
                        self._start_brain_reset(backend, purpose="settings")

    # ---- Process Execution & Stale-Brain Recovery Delegations ----
    def _on_stop_clicked(self) -> None:
        if self._live_active:
            self.stop_live_mode()
        else:
            self.stop_run()

    def _on_send_or_stop_clicked(self) -> None:
        if self._running and not self._live_active:
            self.stop_run()
        else:
            self.submit_prompt()

    def submit_prompt(self) -> None:
        self._process_bridge.submit_prompt()

    def run_doctor(self) -> None:
        self._process_bridge.run_doctor()

    def _start_process(self, program: str, args: list[str], env_map: dict[str, str]) -> None:
        self._process_bridge.start_process(program, args, env_map)

    def _write_stdin_json(self, payload: dict[str, Any]) -> None:
        self._process_bridge.write_stdin_json(payload)

    def _focus_banner_soon(self, banner: QWidget) -> None:
        # why: keep approval/consent cards detached below the collapsed pill without forcing the drawer open.
        self._sync_floating_cards_visibility()
        self._bring_to_front()
        QTimer.singleShot(40, lambda b=banner: self._ensure_banner_visible(b))

    def _ensure_banner_visible(self, banner: QWidget) -> None:
        try:
            self._refit()
            if not banner.isHidden():
                banner.raise_()
        except RuntimeError:
            pass

    def _reply_consent(self, approved: bool) -> None:
        self.consent_banner.setVisible(False)
        self._write_stdin_json({"op": "consent", "approved": bool(approved)})
        self._log.write("consent", f"User replied approved={bool(approved)}")
        self._append_timeline(
            "check" if approved else "x",
            icons.LANDED if approved else icons.CUTAWAY,
            "consent",
            "Approved" if approved else "Denied",
        )
        if not approved:
            self._set_state("paused", "Cancelled")
        self._sync_live_idle_timer(reset=True)
        self._refresh_subchip()
        self._refit()

    def _reply_confirm(self, approved: bool) -> None:
        self._confirm_timer.stop()
        self.confirm_banner.setVisible(False)
        payload: dict[str, Any] = {"op": "confirm", "approved": bool(approved)}
        if self._pending_confirm_id:
            payload["confirm_id"] = self._pending_confirm_id
        cid = self._pending_confirm_id or "-"
        self._pending_confirm_id = None
        self._log.write("confirm", f"User replied approved={bool(approved)} (confirm_id={cid})")
        self._append_timeline(
            "check" if approved else "x",
            icons.LANDED if approved else icons.HOLD,
            "confirm",
            "Allowed now" if approved else "Cancelled",
        )
        if approved and self._active_run_mode == "drive":
            # why: collapse and drop focus before delivering keystrokes to the target app.
            proc = self._process
            self.set_expanded(False)
            self.clearFocus()
            if self.isVisible():
                self.lower()

            def _send_deferred() -> None:
                if (
                    not self._running
                    or self._stop_requested
                    or proc is None
                    or proc is not self._process
                ):
                    return
                self._write_stdin_json(payload)

            QTimer.singleShot(200, _send_deferred)
            self._sync_live_idle_timer(reset=True)
            self._refresh_subchip()
            return
        self._write_stdin_json(payload)
        self._sync_live_idle_timer(reset=True)
        self._refresh_subchip()
        self._refit()

    def _terminate_if_current(self, proc: QProcess) -> None:
        self._process_bridge.terminate_if_current(proc)

    def stop_run(self) -> None:
        self._process_bridge.stop_run()

    def _start_brain_reset(
        self,
        backend: tuple[str, list[str], bool] | None,
        *,
        purpose: str = "retry",
    ) -> bool:
        return self._process_bridge.start_brain_reset(backend, purpose=purpose)

    def _on_reset_brain_and_retry(self) -> None:
        self._process_bridge.on_reset_brain_and_retry()

    def _on_stale_brain_reset_done(self, ok: bool, msg: str) -> None:
        self._process_bridge.on_stale_brain_reset_done(ok, msg)

    def _on_stdout_ready(self) -> None:
        self._process_bridge.on_stdout_ready()

    def _on_stderr_ready(self) -> None:
        self._process_bridge.on_stderr_ready()

    def _handle_stdout_line(self, line: str) -> None:
        self._process_bridge.handle_stdout_line(line)

    def _dispatch_event(self, ev: dict[str, Any]) -> None:
        self._process_bridge.dispatch_event(ev)

    def _on_process_error(self, error: QProcess.ProcessError) -> None:
        self._process_bridge.on_process_error(error)

    def _on_process_finished(self, exit_code: int, exit_status: QProcess.ExitStatus) -> None:
        self._process_bridge.on_process_finished(exit_code, exit_status)

    def hideEvent(self, event) -> None:  # noqa: N802
        self._hide_app_picker()
        super().hideEvent(event)

    def shutdown_process(self) -> None:
        self._hide_app_picker()
        if hasattr(self, "_overlay"):
            self._overlay.close()
        self._process_bridge.shutdown_process()

    def quit_app(self) -> None:
        self._log.write("shutdown", "Quitting Freefall GUI")
        self.shutdown_process()
        QApplication.quit()

    def closeEvent(self, event) -> None:  # noqa: N802
        self.shutdown_process()
        super().closeEvent(event)
