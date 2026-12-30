"""Settings modal, collapsible section card, and model/STT/TTS preset tables."""

from __future__ import annotations

import atexit
import functools
import os
import shutil
import tempfile
import threading
from pathlib import Path
from typing import Any

from PySide6.QtCore import QProcess, Qt, Signal
from PySide6.QtGui import QPixmap
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QDoubleSpinBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

import config_store
import icons
import voice_stt
from process_bridge import _facade_attr, _find_freefall_backend

PROVIDER_PRESETS: tuple[str, ...] = (
    "openrouter:deepseek/deepseek-v4.1-flash-1214",
    "openrouter:anthropic/claude-haiku-5.5",
    "gemini:gemini-3.5-flash-lite",
    "gemini:gemini-3.8-flash",
)

DECIDER_PRESETS: tuple[str, ...] = (
    "jev:openrouter:typesafe/jev-1.16",
    "jev:openrouter:typesafe/jev-1.14",
    "local",
)

STT_PRESETS: tuple[str, ...] = (
    "gemini:gemini-transcribe-live-1",
    "gemini:gemini-transcribe-1",
    "gemini:gemini-3.5-flash-lite",
    "gemini:gemini-3.8-flash",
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


@functools.cache
def _settings_icon_paths() -> dict[str, str]:
    """Return process-scoped SVG icon paths for SettingsDialog QSS subcontrols."""
    icon_dir = Path(tempfile.mkdtemp(prefix="freefall-settings-icons-"))
    atexit.register(shutil.rmtree, icon_dir, True)
    svgs = {
        "down": (
            '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 12 12" fill="none">'
            '<path d="M2.5 4.25 L6 7.75 L9.5 4.25" stroke="#B4BBC8" stroke-width="1.6" '
            'stroke-linecap="round" stroke-linejoin="round"/></svg>'
        ),
        "right": (
            '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 12 12" fill="none">'
            '<path d="M4.25 2.5 L7.75 6 L4.25 9.5" stroke="#B4BBC8" stroke-width="1.6" '
            'stroke-linecap="round" stroke-linejoin="round"/></svg>'
        ),
        "up_sm": (
            '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 10 10" fill="none">'
            '<path d="M2 6.5 L5 3.5 L8 6.5" stroke="#B4BBC8" stroke-width="1.5" '
            'stroke-linecap="round" stroke-linejoin="round"/></svg>'
        ),
        "down_sm": (
            '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 10 10" fill="none">'
            '<path d="M2 3.5 L5 6.5 L8 3.5" stroke="#B4BBC8" stroke-width="1.5" '
            'stroke-linecap="round" stroke-linejoin="round"/></svg>'
        ),
        "check": (
            '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 12 12" fill="none">'
            '<path d="M2.5 6.2 L4.9 8.6 L9.5 3.6" stroke="#FFFFFF" stroke-width="1.9" '
            'stroke-linecap="round" stroke-linejoin="round"/></svg>'
        ),
    }
    paths: dict[str, str] = {}
    for name, body in svgs.items():
        path = icon_dir / f"{name}.svg"
        path.write_text(body, encoding="utf-8")
        paths[name] = path.as_posix()
    return paths


class CollapsibleSection(QFrame):
    """Compact dark card with clickable chevron header, live summary, and collapsible body."""

    toggled = Signal(bool)

    def __init__(
        self,
        title: str,
        *,
        expanded: bool = True,
        icons_map: dict[str, str] | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("collapsibleSection")
        self._expanded = bool(expanded)
        self._summary_full = ""
        self._icons = icons_map or _settings_icon_paths()

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        self.header_btn = QPushButton()
        self.header_btn.setObjectName("sectionHeader")
        self.header_btn.setCheckable(True)
        self.header_btn.setChecked(self._expanded)
        self.header_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.header_btn.setMinimumHeight(34)

        hdr = QHBoxLayout(self.header_btn)
        hdr.setContentsMargins(10, 6, 10, 6)
        hdr.setSpacing(7)

        self.chevron_label = QLabel()
        self.chevron_label.setFixedSize(12, 12)
        self.chevron_label.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)

        self.title_label = QLabel(title)
        self.title_label.setStyleSheet("font-size: 12px; font-weight: 600; color: #F3F4F7; background: transparent;")
        self.title_label.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)

        self.summary_label = QLabel("")
        self.summary_label.setObjectName("sectionSummary")
        self.summary_label.setStyleSheet("font-size: 10.5px; color: #9097A6; background: transparent;")
        self.summary_label.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        self.summary_label.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)

        hdr.addWidget(self.chevron_label, 0, Qt.AlignmentFlag.AlignVCenter)
        hdr.addWidget(self.title_label, 0, Qt.AlignmentFlag.AlignVCenter)
        hdr.addWidget(self.summary_label, 1, Qt.AlignmentFlag.AlignVCenter)
        outer.addWidget(self.header_btn)

        self.body = QWidget()
        self.body.setObjectName("sectionBody")
        self._body_layout = QVBoxLayout(self.body)
        self._body_layout.setContentsMargins(10, 4, 10, 10)
        self._body_layout.setSpacing(6)
        outer.addWidget(self.body)

        self.header_btn.clicked.connect(self.toggle)
        self._apply_expanded_state(emit_signal=False)

    def body_layout(self) -> QVBoxLayout:
        return self._body_layout

    def is_expanded(self) -> bool:
        return self._expanded

    def set_expanded(self, expanded: bool) -> None:
        target = bool(expanded)
        if target == self._expanded:
            return
        self._expanded = target
        self._apply_expanded_state(emit_signal=True)

    def toggle(self) -> None:
        self.set_expanded(not self._expanded)

    def set_summary(self, text: str) -> None:
        self._summary_full = text
        self._update_summary_elision()

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        self._update_summary_elision()

    def _update_summary_elision(self) -> None:
        avail = max(80, self.width() - self.title_label.sizeHint().width() - 56)
        elided = self.summary_label.fontMetrics().elidedText(self._summary_full, Qt.TextElideMode.ElideRight, avail)
        self.summary_label.setText(elided)
        self.summary_label.setToolTip(self._summary_full)

    def _apply_expanded_state(self, *, emit_signal: bool) -> None:
        self.header_btn.setChecked(self._expanded)
        self.body.setVisible(self._expanded)
        icon_path = self._icons["down"] if self._expanded else self._icons["right"]
        pix = QPixmap(icon_path)
        if not pix.isNull():
            self.chevron_label.setPixmap(
                pix.scaled(12, 12, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation)
            )
        if emit_signal:
            self.toggled.emit(self._expanded)


class SettingsDialog(QDialog):
    """Compact settings modal with collapsible sections, OpenRouter & Google API keys, and PII."""

    _gemini_verify_done_sig = Signal(int, bool, str)

    def __init__(
        self,
        cfg: dict[str, Any],
        *,
        focus_key: bool = False,
        focus_key_env: str | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("Freefall Settings")
        self.setWindowIcon(icons.app_icon(64))
        self.setModal(True)
        self.setMinimumWidth(480)
        self.setMinimumHeight(320)
        self._saved_config: dict[str, Any] | None = None
        qss_icons = _settings_icon_paths()
        self._pii_padding = config_store.clamp_pii_padding(
            cfg.get("pii_redaction_padding", config_store.DEFAULT_PII_PADDING)
        )
        self._pii_proc: QProcess | None = None
        self._pii_stdout_buf = ""
        self._pii_stderr_lines: list[str] = []
        self._pii_last_error = ""
        self._pii_action = ""
        self._pii_closing = False
        self._gemini_verify_gen = 0
        self._dialog_closing = False
        self._gemini_verify_done_sig.connect(self._on_gemini_verify_done)

        self.setStyleSheet(
            f"""
            QDialog {{
                background-color: #1B1E28;
                color: #F3F4F7;
            }}
            QScrollArea {{
                background: transparent;
                border: none;
            }}
            QWidget#settingsScrollContent {{
                background: transparent;
            }}
            QFrame#collapsibleSection {{
                background-color: #161922;
                border: 1px solid rgba(255, 255, 255, 20);
                border-radius: 9px;
            }}
            QPushButton#sectionHeader {{
                background-color: transparent;
                border: none;
                border-radius: 8px;
                text-align: left;
                padding: 0px;
            }}
            QPushButton#sectionHeader:hover {{
                background-color: rgba(255, 255, 255, 8);
            }}
            QWidget#sectionBody {{
                background: transparent;
            }}
            QLabel {{ color: #F3F4F7; font-size: 11.5px; }}
            QLabel#fieldLabel {{ color: #D9DDE6; font-size: 11.5px; font-weight: 600; }}
            QLabel#muted {{ color: #A4A9B5; font-size: 10.5px; }}
            QLabel#errorLabel {{ color: #FF5577; font-size: 11px; }}
            QLineEdit, QSpinBox, QDoubleSpinBox {{
                background-color: #11141B;
                color: #F3F4F7;
                border: 1px solid rgba(255, 255, 255, 32);
                border-radius: 7px;
                min-height: 30px;
                padding: 3px 9px;
                font-size: 12px;
            }}
            QSpinBox::up-button, QSpinBox::down-button,
            QDoubleSpinBox::up-button, QDoubleSpinBox::down-button {{
                width: 20px;
                background: rgba(255, 255, 255, 10);
                border: none;
            }}
            QSpinBox::up-button, QDoubleSpinBox::up-button {{
                border-top-right-radius: 6px;
            }}
            QSpinBox::down-button, QDoubleSpinBox::down-button {{
                border-bottom-right-radius: 6px;
            }}
            QSpinBox::up-button:hover, QSpinBox::down-button:hover,
            QDoubleSpinBox::up-button:hover, QDoubleSpinBox::down-button:hover {{
                background: rgba(255, 255, 255, 22);
            }}
            QSpinBox::up-arrow, QDoubleSpinBox::up-arrow {{
                image: url("{qss_icons["up_sm"]}");
                width: 9px;
                height: 9px;
            }}
            QSpinBox::down-arrow, QDoubleSpinBox::down-arrow {{
                image: url("{qss_icons["down_sm"]}");
                width: 9px;
                height: 9px;
            }}
            QComboBox {{
                background-color: #11141B;
                color: #F3F4F7;
                border: 1px solid rgba(255, 255, 255, 32);
                border-radius: 7px;
                min-height: 30px;
                padding: 2px 26px 2px 9px;
                font-size: 12px;
            }}
            QComboBox QLineEdit {{
                padding: 0px 2px;
                margin: 0px;
                border: none;
                background: transparent;
                min-height: 22px;
                font-size: 12px;
                color: #F3F4F7;
            }}
            QComboBox::drop-down {{
                subcontrol-origin: padding;
                subcontrol-position: top right;
                width: 24px;
                border: none;
                background: transparent;
            }}
            QComboBox::down-arrow {{
                image: url("{qss_icons["down"]}");
                width: 11px;
                height: 11px;
            }}
            QComboBox:focus, QLineEdit:focus, QSpinBox:focus, QDoubleSpinBox:focus {{
                border: 1px solid rgba(255, 114, 70, 190);
            }}
            QComboBox QAbstractItemView {{
                background-color: #13161E;
                color: #F3F4F7;
                selection-background-color: rgba(255, 114, 70, 90);
                border: 1px solid rgba(255, 255, 255, 34);
                padding: 4px;
                outline: none;
            }}
            QComboBox QAbstractItemView::item {{
                min-height: 26px;
                padding: 3px 8px;
            }}
            QCheckBox {{
                color: #B4BBC8;
                font-size: 11.5px;
                spacing: 7px;
                min-height: 20px;
                padding: 1px 0px;
            }}
            QCheckBox::indicator {{
                width: 15px;
                height: 15px;
                border-radius: 4px;
                border: 1px solid rgba(255, 255, 255, 65);
                background-color: #11141B;
            }}
            QCheckBox::indicator:checked {{
                background-color: #FF7246;
                border-color: #FF7246;
                image: url("{qss_icons["check"]}");
            }}
            QCheckBox::indicator:disabled {{
                border-color: rgba(255, 255, 255, 25);
                background-color: rgba(255, 255, 255, 8);
            }}
            QPushButton#primary {{
                background-color: #FF7246;
                color: #FFFFFF;
                border: none;
                border-radius: 7px;
                padding: 6px 15px;
                font-size: 12px;
                font-weight: 600;
            }}
            QPushButton#primary:hover {{ background-color: #FF885F; }}
            QPushButton#secondary {{
                background-color: rgba(255, 255, 255, 18);
                color: #F3F4F7;
                border: 1px solid rgba(255, 255, 255, 28);
                border-radius: 7px;
                padding: 5px 12px;
                font-size: 11.5px;
            }}
            QPushButton#secondary:hover {{ background-color: rgba(255, 255, 255, 30); }}
            QPushButton#secondary:disabled {{
                color: #7D8494;
                background-color: rgba(255, 255, 255, 9);
                border-color: rgba(255, 255, 255, 14);
            }}
            """
        )

        root = QVBoxLayout(self)
        root.setContentsMargins(16, 14, 16, 14)
        root.setSpacing(8)

        header = QHBoxLayout()
        logo = QLabel()
        logo.setPixmap(icons.app_pixmap(20))
        title = QLabel("Freefall Settings")
        title.setStyleSheet("font-size: 14.5px; font-weight: 600;")
        header.addWidget(logo)
        header.addSpacing(6)
        header.addWidget(title)
        header.addStretch()
        root.addLayout(header)

        self._scroll = QScrollArea()
        self._scroll.setWidgetResizable(True)
        self._scroll.setFrameShape(QFrame.Shape.NoFrame)
        self._scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        scroll_content = QWidget()
        scroll_content.setObjectName("settingsScrollContent")
        self._sections_layout = QVBoxLayout(scroll_content)
        self._sections_layout.setContentsMargins(0, 0, 2, 0)
        self._sections_layout.setSpacing(7)
        self._scroll.setWidget(scroll_content)
        root.addWidget(self._scroll, 1)

        try:
            saved_secrets = config_store.read_secrets()
        except (OSError, ValueError):
            saved_secrets = {}

        # Section 1: Models & Safety (collapsed by default)
        self.models_section = CollapsibleSection("Models & Safety", expanded=False, icons_map=qss_icons)
        models_body = self.models_section.body_layout()
        prov_lbl = QLabel("Model Provider")
        prov_lbl.setObjectName("fieldLabel")
        self.provider_box = QComboBox()
        self.provider_box.setEditable(True)
        for preset in PROVIDER_PRESETS:
            self.provider_box.addItem(preset)
        self.provider_box.setCurrentText(str(cfg.get("provider", config_store.DEFAULT_PROVIDER)))
        models_body.addWidget(prov_lbl)
        models_body.addWidget(self.provider_box)

        dec_lbl = QLabel("Safety Decider")
        dec_lbl.setObjectName("fieldLabel")
        self.decider_box = QComboBox()
        self.decider_box.setEditable(True)
        for preset in DECIDER_PRESETS:
            self.decider_box.addItem(preset)
        self.decider_box.setCurrentText(str(cfg.get("decider", config_store.DEFAULT_DECIDER)))
        models_body.addWidget(dec_lbl)
        models_body.addWidget(self.decider_box)

        reasoning_row = QHBoxLayout()
        reasoning_lbl = QLabel("Reasoning Effort")
        reasoning_lbl.setObjectName("fieldLabel")
        self.reasoning_effort_box = QComboBox()
        for code, label in (
            ("off", "Off"),
            ("low", "Low (recomendado)"),
            ("medium", "Medium"),
        ):
            self.reasoning_effort_box.addItem(label, code)
        cur_effort = config_store.normalize_reasoning_effort(
            cfg.get("reasoning_effort", config_store.DEFAULT_REASONING_EFFORT)
        )
        effort_idx = self.reasoning_effort_box.findData(cur_effort)
        self.reasoning_effort_box.setCurrentIndex(effort_idx if effort_idx >= 0 else 1)
        self.reasoning_effort_box.setMinimumWidth(160)
        reasoning_row.addWidget(reasoning_lbl)
        reasoning_row.addStretch()
        reasoning_row.addWidget(self.reasoning_effort_box)
        models_body.addLayout(reasoning_row)

        grounding_row = QHBoxLayout()
        grounding_lbl = QLabel("Grounding Mode")
        grounding_lbl.setObjectName("fieldLabel")
        self.grounding_mode_box = QComboBox()
        for code, label in (
            ("planner_direct", "Planner Direct"),
            ("local_pointer", "Local Pointer (Holo2-4B)"),
        ):
            self.grounding_mode_box.addItem(label, code)
        cur_grounding = config_store.normalize_grounding_mode(
            cfg.get("grounding_mode", config_store.DEFAULT_GROUNDING_MODE)
        )
        gmode_idx = self.grounding_mode_box.findData(cur_grounding)
        self.grounding_mode_box.setCurrentIndex(gmode_idx if gmode_idx >= 0 else 0)
        self.grounding_mode_box.setMinimumWidth(190)
        grounding_row.addWidget(grounding_lbl)
        grounding_row.addStretch()
        grounding_row.addWidget(self.grounding_mode_box)
        models_body.addLayout(grounding_row)

        safety_divider = QFrame()
        safety_divider.setFixedHeight(1)
        safety_divider.setStyleSheet("background-color: rgba(255, 255, 255, 18); border: none;")
        models_body.addWidget(safety_divider)

        self.confirm_actions_cb = QCheckBox("Ask before executing commands or closing programs")
        raw_confirm = cfg.get("confirmations", config_store.DEFAULT_CONFIRMATIONS)
        raw_confirm_close = cfg.get("confirm_close", config_store.DEFAULT_CONFIRM_CLOSE)
        confirm_val = raw_confirm if isinstance(raw_confirm, bool) else config_store.DEFAULT_CONFIRMATIONS
        confirm_close_val = (
            raw_confirm_close if isinstance(raw_confirm_close, bool) else config_store.DEFAULT_CONFIRM_CLOSE
        )
        self.confirm_actions_cb.setChecked(bool(confirm_val) or bool(confirm_close_val))
        confirm_hint = QLabel(
            "Active (default): prompts before risky commands and closing programs (e.g. Alt+F4). "
            "Inactive: executes them without prompting (passwords and payments still prompt)."
        )
        confirm_hint.setObjectName("muted")
        confirm_hint.setWordWrap(True)
        models_body.addWidget(self.confirm_actions_cb)
        models_body.addWidget(confirm_hint)

        self._sections_layout.addWidget(self.models_section)

        # Section 2: Voice (STT & TTS) (collapsed by default for compact layout)
        self.voice_section = CollapsibleSection("Voice (STT & TTS)", expanded=False, icons_map=qss_icons)
        voice_body = self.voice_section.body_layout()

        engine_row = QHBoxLayout()
        engine_lbl = QLabel("Voice Engine")
        engine_lbl.setObjectName("fieldLabel")
        self.voice_engine_box = QComboBox()
        for code, label in (
            ("byok_planner", "BYOK Planner (STT + Planner)"),
            ("live_multimodal", "Live Multimodal (Direct Audio+Video)"),
        ):
            self.voice_engine_box.addItem(label, code)
        cur_engine = config_store.normalize_voice_engine(cfg.get("voice_engine", config_store.DEFAULT_VOICE_ENGINE))
        eng_idx = self.voice_engine_box.findData(cur_engine)
        self.voice_engine_box.setCurrentIndex(eng_idx if eng_idx >= 0 else 0)
        self.voice_engine_box.setMinimumWidth(210)
        engine_row.addWidget(engine_lbl)
        engine_row.addStretch()
        engine_row.addWidget(self.voice_engine_box)
        voice_body.addLayout(engine_row)

        live_prov_lbl = QLabel("Live Multimodal Model")
        live_prov_lbl.setObjectName("fieldLabel")
        self.live_provider_box = QComboBox()
        self.live_provider_box.setEditable(True)
        for preset in config_store.LIVE_PROVIDER_PRESETS:
            self.live_provider_box.addItem(preset)
        self.live_provider_box.setCurrentText(
            config_store.normalize_live_provider(cfg.get("live_provider", config_store.DEFAULT_LIVE_PROVIDER))
        )
        voice_body.addWidget(live_prov_lbl)
        voice_body.addWidget(self.live_provider_box)

        stt_lbl = QLabel("Voice Input (STT Model)")
        stt_lbl.setObjectName("fieldLabel")
        self.stt_box = QComboBox()
        self.stt_box.setEditable(True)
        for preset in STT_PRESETS:
            self.stt_box.addItem(preset)
        self.stt_box.setCurrentText(str(cfg.get("stt", config_store.DEFAULT_STT)))
        voice_body.addWidget(stt_lbl)
        voice_body.addWidget(self.stt_box)

        lang_row = QHBoxLayout()
        lang_lbl = QLabel("Voice Language")
        lang_lbl.setObjectName("fieldLabel")
        self.stt_lang_box = QComboBox()
        for code, label in STT_LANGUAGES:
            self.stt_lang_box.addItem(label, code)
        cur_lang = str(cfg.get("stt_language", config_store.DEFAULT_STT_LANGUAGE)).strip()
        lang_idx = self.stt_lang_box.findData(cur_lang)
        self.stt_lang_box.setCurrentIndex(lang_idx if lang_idx >= 0 else 0)
        self.stt_lang_box.setMinimumWidth(175)
        lang_row.addWidget(lang_lbl)
        lang_row.addStretch()
        lang_row.addWidget(self.stt_lang_box)
        voice_body.addLayout(lang_row)

        vad_row = QHBoxLayout()
        vad_lbl = QLabel("Voice Activity (VAD)")
        vad_lbl.setObjectName("fieldLabel")
        self.vad_backend_box = QComboBox()
        for code, label in (
            ("auto", "Auto (TEN-VAD if available)"),
            ("ten-vad", "TEN-VAD (ONNX)"),
            ("energy", "Energy + ZCR"),
        ):
            self.vad_backend_box.addItem(label, code)
        cur_vad = config_store.normalize_vad_backend(cfg.get("vad_backend", config_store.DEFAULT_VAD_BACKEND))
        vad_idx = self.vad_backend_box.findData(cur_vad)
        self.vad_backend_box.setCurrentIndex(vad_idx if vad_idx >= 0 else 0)
        self.vad_backend_box.setMinimumWidth(175)
        vad_row.addWidget(vad_lbl)
        vad_row.addStretch()
        vad_row.addWidget(self.vad_backend_box)
        voice_body.addLayout(vad_row)

        tts_lbl = QLabel("Spoken Replies (TTS Engine)")
        tts_lbl.setObjectName("fieldLabel")
        self.tts_box = QComboBox()
        self.tts_box.setEditable(True)
        for preset in config_store.TTS_PRESETS:
            self.tts_box.addItem(preset)
        self.tts_box.setCurrentText(str(cfg.get("tts", config_store.DEFAULT_TTS)))
        voice_body.addWidget(tts_lbl)
        voice_body.addWidget(self.tts_box)

        tts_opts_row = QHBoxLayout()
        self.tts_enabled_cb = QCheckBox("Speak replies automatically (TTS)")
        self.tts_enabled_cb.setChecked(bool(cfg.get("tts_enabled", config_store.DEFAULT_TTS_ENABLED)))
        self.tts_rate_spin = QDoubleSpinBox()
        self.tts_rate_spin.setRange(config_store.TTS_RATE_MIN, config_store.TTS_RATE_MAX)
        self.tts_rate_spin.setSingleStep(0.05)
        self.tts_rate_spin.setDecimals(2)
        self.tts_rate_spin.setSuffix("x")
        self.tts_rate_spin.setValue(config_store.clamp_tts_rate(cfg.get("tts_rate", config_store.DEFAULT_TTS_RATE)))
        self.tts_rate_spin.setMinimumWidth(98)
        self.tts_rate_spin.setToolTip("Speech playback speed")
        tts_speed_lbl = QLabel("Speed")
        tts_speed_lbl.setObjectName("muted")
        tts_opts_row.addWidget(self.tts_enabled_cb)
        tts_opts_row.addStretch()
        tts_opts_row.addWidget(tts_speed_lbl)
        tts_opts_row.addWidget(self.tts_rate_spin)
        voice_body.addLayout(tts_opts_row)
        self._sections_layout.addWidget(self.voice_section)

        # Section 3: API Keys (expanded by default)
        self.keys_section = CollapsibleSection("API Keys", expanded=True, icons_map=qss_icons)
        keys_body = self.keys_section.body_layout()

        key_lbl = QLabel("OpenRouter API Key")
        key_lbl.setObjectName("fieldLabel")
        self.key_input = QLineEdit()
        self.key_input.setEchoMode(QLineEdit.EchoMode.Password)
        status = config_store.secret_status("OPENROUTER_API_KEY")
        if status.source == "file":
            self.key_input.setPlaceholderText(f"Saved ({status.masked}) — leave blank to keep")
        elif status.source == "env":
            self.key_input.setPlaceholderText(f"Using environment ({status.masked})")
        else:
            self.key_input.setPlaceholderText("sk-or-v1-...")
        self.remove_key_cb = QCheckBox("Remove saved OpenRouter API key")
        self.remove_key_cb.setEnabled(bool(saved_secrets.get("OPENROUTER_API_KEY")))
        self.remove_key_cb.toggled.connect(self._on_remove_toggled)
        keys_body.addWidget(key_lbl)
        keys_body.addWidget(self.key_input)
        keys_body.addWidget(self.remove_key_cb)

        keys_divider = QFrame()
        keys_divider.setFixedHeight(1)
        keys_divider.setStyleSheet("background-color: rgba(255, 255, 255, 18); border: none;")
        keys_body.addWidget(keys_divider)

        gemini_lbl = QLabel("Google AI Studio (Gemini) API Key")
        gemini_lbl.setObjectName("fieldLabel")
        gemini_row = QHBoxLayout()
        gemini_row.setSpacing(6)
        self.gemini_key_input = QLineEdit()
        self.gemini_key_input.setEchoMode(QLineEdit.EchoMode.Password)
        gemini_status = config_store.secret_status("GEMINI_API_KEY")
        if gemini_status.source == "file":
            self.gemini_key_input.setPlaceholderText(f"Saved ({gemini_status.masked}) — leave blank to keep")
        elif gemini_status.source == "env":
            self.gemini_key_input.setPlaceholderText(f"Using environment ({gemini_status.masked})")
        else:
            self.gemini_key_input.setPlaceholderText("AIza...")
        self.verify_gemini_btn = QPushButton("Verify")
        self.verify_gemini_btn.setObjectName("secondary")
        self.verify_gemini_btn.setFixedWidth(78)
        self.verify_gemini_btn.setToolTip("Verify key via GET /v1beta/models using x-goog-api-key header")
        self.verify_gemini_btn.clicked.connect(self._on_verify_gemini_key)
        gemini_row.addWidget(self.gemini_key_input, 1)
        gemini_row.addWidget(self.verify_gemini_btn)

        self.gemini_verify_label = QLabel("")
        self.gemini_verify_label.setObjectName("muted")
        self.gemini_verify_label.setWordWrap(True)
        self.gemini_verify_label.setVisible(False)

        self.remove_gemini_key_cb = QCheckBox("Remove saved Google API key")
        self.remove_gemini_key_cb.setEnabled(bool(saved_secrets.get("GEMINI_API_KEY")))
        self.remove_gemini_key_cb.toggled.connect(self._on_remove_gemini_toggled)

        key_hint = QLabel("Stored in ~/.config/freefall/secrets.env (mode 0600, never passed on argv).")
        key_hint.setObjectName("muted")
        key_hint.setWordWrap(True)

        keys_body.addWidget(gemini_lbl)
        keys_body.addLayout(gemini_row)
        keys_body.addWidget(self.gemini_verify_label)
        keys_body.addWidget(self.remove_gemini_key_cb)
        keys_body.addWidget(key_hint)
        self._sections_layout.addWidget(self.keys_section)

        # Section 4: Display & Privacy (collapsed by default)
        self.privacy_section = CollapsibleSection("Display & Privacy", expanded=False, icons_map=qss_icons)
        privacy_body = self.privacy_section.body_layout()

        width_row = QHBoxLayout()
        width_lbl = QLabel("Max Screenshot Width")
        width_lbl.setObjectName("fieldLabel")
        width_hint = QLabel("1280 faster, 1920 default")
        width_hint.setObjectName("muted")
        width_col = QVBoxLayout()
        width_col.setSpacing(1)
        width_col.addWidget(width_lbl)
        width_col.addWidget(width_hint)

        self.max_width_spin = QSpinBox()
        self.max_width_spin.setRange(config_store.MAX_WIDTH_MIN, config_store.MAX_WIDTH_MAX)
        self.max_width_spin.setSingleStep(64)
        self.max_width_spin.setSuffix(" px")
        self.max_width_spin.setValue(config_store.clamp_max_width(cfg.get("max_width", 1920)))
        self.max_width_spin.setMinimumWidth(116)
        width_row.addLayout(width_col)
        width_row.addStretch()
        width_row.addWidget(self.max_width_spin)
        privacy_body.addLayout(width_row)

        mouse_row = QHBoxLayout()
        mouse_lbl = QLabel("Mouse Speed")
        mouse_lbl.setObjectName("fieldLabel")
        mouse_hint = QLabel("Drive cursor motion speed")
        mouse_hint.setObjectName("muted")
        mouse_col = QVBoxLayout()
        mouse_col.setSpacing(1)
        mouse_col.addWidget(mouse_lbl)
        mouse_col.addWidget(mouse_hint)

        self.mouse_speed_box = QComboBox()
        for code, label in (
            ("fast", "Fast (instant)"),
            ("balanced", "Balanced (smooth)"),
            ("deliberate", "Deliberate (slow)"),
        ):
            self.mouse_speed_box.addItem(label, code)
        cur_speed = config_store.normalize_mouse_speed(cfg.get("mouse_speed", config_store.DEFAULT_MOUSE_SPEED))
        speed_idx = self.mouse_speed_box.findData(cur_speed)
        self.mouse_speed_box.setCurrentIndex(speed_idx if speed_idx >= 0 else 0)
        self.mouse_speed_box.setMinimumWidth(160)
        mouse_row.addLayout(mouse_col)
        mouse_row.addStretch()
        mouse_row.addWidget(self.mouse_speed_box)
        privacy_body.addLayout(mouse_row)

        self.wayland_takeover_cb = QCheckBox("Physical takeover & double-Esc on Wayland (evdev, opt-in)")
        self.wayland_takeover_cb.setStyleSheet("color: #F3F4F7; font-size: 11.5px; spacing: 6px;")
        self.wayland_takeover_cb.setChecked(
            config_store.normalize_wayland_physical_takeover(
                cfg.get("wayland_physical_takeover", config_store.DEFAULT_WAYLAND_PHYSICAL_TAKEOVER)
            )
        )
        takeover_hint = QLabel(
            "Watches physical /dev/input/event* motion, clicks, and Esc only (requires `input` group; never logs keys)."
        )
        takeover_hint.setObjectName("muted")
        takeover_hint.setWordWrap(True)
        privacy_body.addWidget(self.wayland_takeover_cb)
        privacy_body.addWidget(takeover_hint)

        pii_divider = QFrame()
        pii_divider.setFixedHeight(1)
        pii_divider.setStyleSheet("background-color: rgba(255, 255, 255, 18); border: none;")
        privacy_body.addWidget(pii_divider)

        pii_lbl = QLabel("Local PII Redaction")
        pii_lbl.setObjectName("fieldLabel")
        privacy_body.addWidget(pii_lbl)

        self.pii_checkbox = QCheckBox("Redact sensitive info (PII) locally before sending screenshots")
        self.pii_checkbox.setStyleSheet("color: #F3F4F7; font-size: 11.5px; spacing: 6px;")
        self.pii_checkbox.setChecked(config_store.normalize_pii_redaction(cfg.get("pii_redaction")) == "on")
        privacy_body.addWidget(self.pii_checkbox)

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
        privacy_body.addWidget(self.pii_model_box)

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
        self.pii_threshold_spin.setFixedWidth(82)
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
        privacy_body.addLayout(pii_ctrl_row)

        self.pii_license_label = QLabel(
            "Model: screenpipe/pii-image-redactor (CC BY-NC 4.0, non-commercial; downloaded on demand, runs locally)."
        )
        self.pii_license_label.setObjectName("muted")
        self.pii_license_label.setWordWrap(True)
        privacy_body.addWidget(self.pii_license_label)
        self._sections_layout.addWidget(self.privacy_section)
        self._sections_layout.addStretch(1)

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

        for section in (
            self.models_section,
            self.voice_section,
            self.keys_section,
            self.privacy_section,
        ):
            section.toggled.connect(lambda _exp: self._refit_dialog_height())

        self.provider_box.currentTextChanged.connect(lambda _t: self._refresh_section_summaries())
        self.decider_box.currentTextChanged.connect(lambda _t: self._refresh_section_summaries())
        self.reasoning_effort_box.currentIndexChanged.connect(lambda _i: self._refresh_section_summaries())
        self.grounding_mode_box.currentIndexChanged.connect(lambda _i: self._refresh_section_summaries())
        self.confirm_actions_cb.toggled.connect(lambda _c: self._refresh_section_summaries())
        self.stt_box.currentTextChanged.connect(lambda _t: self._refresh_section_summaries())
        self.stt_lang_box.currentIndexChanged.connect(lambda _i: self._refresh_section_summaries())
        self.vad_backend_box.currentIndexChanged.connect(lambda _i: self._refresh_section_summaries())
        self.tts_box.currentTextChanged.connect(lambda _t: self._refresh_section_summaries())
        self.key_input.textChanged.connect(lambda _t: self._refresh_section_summaries())
        self.remove_key_cb.toggled.connect(lambda _c: self._refresh_section_summaries())
        self.gemini_key_input.textChanged.connect(lambda _t: self._refresh_section_summaries())
        self.remove_gemini_key_cb.toggled.connect(lambda _c: self._refresh_section_summaries())
        self.max_width_spin.valueChanged.connect(lambda _v: self._refresh_section_summaries())
        self.mouse_speed_box.currentIndexChanged.connect(lambda _i: self._refresh_section_summaries())
        self.wayland_takeover_cb.toggled.connect(lambda _c: self._refresh_section_summaries())
        self.pii_checkbox.toggled.connect(lambda _c: self._refresh_section_summaries())

        if focus_key:
            self.keys_section.set_expanded(True)
            if focus_key_env == "GEMINI_API_KEY":
                self.gemini_key_input.setFocus()
            else:
                self.key_input.setFocus()

        self._refresh_section_summaries()
        self._refit_dialog_height()

    def _on_remove_toggled(self, checked: bool) -> None:
        self.key_input.setEnabled(not checked)
        if checked:
            self.key_input.clear()

    def _on_remove_gemini_toggled(self, checked: bool) -> None:
        self.gemini_key_input.setEnabled(not checked)
        if checked:
            self._gemini_verify_gen += 1
            self.verify_gemini_btn.setEnabled(True)
            self.verify_gemini_btn.setText("Verify")
            self.gemini_key_input.clear()
            self.gemini_verify_label.setVisible(False)

    def _refresh_section_summaries(self) -> None:
        prov = config_store.short_model_name(self.provider_box.currentText().strip() or config_store.DEFAULT_PROVIDER)
        dec = config_store.short_model_name(self.decider_box.currentText().strip() or config_store.DEFAULT_DECIDER)
        effort_val = config_store.normalize_reasoning_effort(self.reasoning_effort_box.currentData())
        gmode_val = config_store.normalize_grounding_mode(self.grounding_mode_box.currentData())
        gmode_short = "Local" if gmode_val == "local_pointer" else "Direct"
        confirm_state = "Ask On" if self.confirm_actions_cb.isChecked() else "Ask Off"
        self.models_section.set_summary(f"{prov} · {dec} · {effort_val} · {gmode_short} · {confirm_state}")

        engine = config_store.normalize_voice_engine(self.voice_engine_box.currentData())
        if engine == "live_multimodal":
            live_p = config_store.short_model_name(
                self.live_provider_box.currentText().strip() or config_store.DEFAULT_LIVE_PROVIDER
            )
            self.voice_section.set_summary(f"Live · {live_p}")
        else:
            stt = config_store.short_model_name(self.stt_box.currentText().strip() or "off")
            lang = str(self.stt_lang_box.currentData() or "").strip() or "auto"
            tts = config_store.short_model_name(self.tts_box.currentText().strip() or "off")
            self.voice_section.set_summary(f"{stt} ({lang}) · {tts}")

        or_ready = not self.remove_key_cb.isChecked() and (
            bool(self.key_input.text().strip()) or config_store.secret_status("OPENROUTER_API_KEY").is_set
        )
        gm_ready = not self.remove_gemini_key_cb.isChecked() and (
            bool(self.gemini_key_input.text().strip()) or config_store.secret_status("GEMINI_API_KEY").is_set
        )
        self.keys_section.set_summary(f"OpenRouter {'✓' if or_ready else '—'} · Google {'✓' if gm_ready else '—'}")

        pii_state = "On" if self.pii_checkbox.isChecked() else "Off"
        speed_val = config_store.normalize_mouse_speed(self.mouse_speed_box.currentData())
        takeover_suffix = " · evdev" if self.wayland_takeover_cb.isChecked() else ""
        self.privacy_section.set_summary(
            f"{self.max_width_spin.value()} px · {speed_val}{takeover_suffix} · PII {pii_state}"
        )

    def _refit_dialog_height(self) -> None:
        content = self._scroll.widget()
        if content is not None:
            content.adjustSize()
        self._sections_layout.activate()
        content_h = self._sections_layout.sizeHint().height()
        # Reserve fixed dialog chrome (header, margins, error label if visible, buttons).
        chrome_h = 110 + (self.error_label.sizeHint().height() + 8 if self.error_label.isVisible() else 0)
        desired_h = content_h + chrome_h
        max_h = 740
        screen = self.screen() or QApplication.primaryScreen()
        if screen is not None:
            avail_h = screen.availableGeometry().height()
            max_h = min(740, max(380, int(avail_h * 0.86)))
        target_h = max(320, min(desired_h, max_h))
        self.resize(max(self.width(), self.minimumWidth()), target_h)

    def _candidate_gemini_key(self) -> str:
        entered = self.gemini_key_input.text().strip()
        if entered:
            return entered
        if self.remove_gemini_key_cb.isChecked():
            return ""
        env_key = os.environ.get("GEMINI_API_KEY", "").strip()
        if env_key:
            return env_key
        try:
            file_val = config_store.read_secrets().get("GEMINI_API_KEY", "").strip()
            if file_val:
                return file_val
        except (OSError, ValueError):
            pass  # why: the secrets file is missing or unreadable — fall back to GOOGLE_API_KEY
        return os.environ.get("GOOGLE_API_KEY", "").strip()

    def _on_verify_gemini_key(self) -> None:
        key = self._candidate_gemini_key()
        if not key:
            self.gemini_verify_label.setStyleSheet("color: #FF5577; font-size: 10.5px;")
            self.gemini_verify_label.setText("Enter a Google AI Studio API key first.")
            self.gemini_verify_label.setVisible(True)
            self._refit_dialog_height()
            return
        self._gemini_verify_gen += 1
        gen = self._gemini_verify_gen
        model_spec = self.stt_box.currentText().strip()
        self.verify_gemini_btn.setEnabled(False)
        self.verify_gemini_btn.setText("Checking…")
        self.gemini_verify_label.setStyleSheet("color: #A4A9B5; font-size: 10.5px;")
        self.gemini_verify_label.setText("Checking key with Google AI Studio...")
        self.gemini_verify_label.setVisible(True)
        self._refit_dialog_height()

        def _worker() -> None:
            try:
                ok, msg = voice_stt.verify_gemini_api_key(key, model=model_spec, timeout=10.0)
            except Exception as exc:
                ok, msg = False, voice_stt.redact_secret(f"Google API key check failed: {exc}", (key,))
            if self._dialog_closing:
                return
            try:
                self._gemini_verify_done_sig.emit(gen, bool(ok), str(msg))
            except RuntimeError:
                return

        threading.Thread(target=_worker, name="freefall-gemini-verify", daemon=True).start()

    def _on_gemini_verify_done(self, gen: int, ok: bool, message: str) -> None:
        if self._dialog_closing or gen != self._gemini_verify_gen:
            return
        self.verify_gemini_btn.setEnabled(True)
        self.verify_gemini_btn.setText("Verify")
        color = "#4ADE80" if ok else "#FF5577"
        self.gemini_verify_label.setStyleSheet(f"color: {color}; font-size: 10.5px;")
        self.gemini_verify_label.setText(message)
        self.gemini_verify_label.setVisible(True)
        self._refit_dialog_height()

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
        backend = _facade_attr("_find_freefall_backend", _find_freefall_backend)()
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
            raw = s[len("progress ") :].strip()
            try:
                pct = max(0, min(100, int(round(float(raw) * 100))))
                self.pii_status_label.setText(f"Downloading {pct}%")
            except ValueError:
                pass  # why: the progress payload is not a number — the status label stays unchanged
        elif s == "ready":
            self.pii_status_label.setText("Installed")
            self.pii_model_btn.setText("Remove Model")
        elif s == "missing":
            self.pii_status_label.setText("Not downloaded")
            self.pii_model_btn.setText("Download Model")
        elif s.startswith("error "):
            self._pii_last_error = s[len("error ") :].strip()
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
        self._dialog_closing = True
        self._gemini_verify_gen += 1
        self._stop_pii_process()
        super().done(result)

    def closeEvent(self, event) -> None:  # noqa: N802
        self._dialog_closing = True
        self._gemini_verify_gen += 1
        self._stop_pii_process()
        super().closeEvent(event)

    def _on_save(self) -> None:
        provider = self.provider_box.currentText().strip() or config_store.DEFAULT_PROVIDER
        decider = self.decider_box.currentText().strip() or config_store.DEFAULT_DECIDER
        reasoning_effort = config_store.normalize_reasoning_effort(self.reasoning_effort_box.currentData())
        grounding_mode = config_store.normalize_grounding_mode(self.grounding_mode_box.currentData())
        confirm_active = bool(self.confirm_actions_cb.isChecked())
        voice_engine = config_store.normalize_voice_engine(self.voice_engine_box.currentData())
        live_provider = config_store.normalize_live_provider(self.live_provider_box.currentText())
        stt = self.stt_box.currentText().strip() or "off"
        stt_language = str(self.stt_lang_box.currentData() or "").strip()
        vad_backend = config_store.normalize_vad_backend(self.vad_backend_box.currentData())
        tts = self.tts_box.currentText().strip() or config_store.DEFAULT_TTS
        tts_enabled = bool(self.tts_enabled_cb.isChecked())
        tts_rate = config_store.clamp_tts_rate(self.tts_rate_spin.value())
        max_width = int(self.max_width_spin.value())
        mouse_speed = config_store.normalize_mouse_speed(self.mouse_speed_box.currentData())
        wayland_physical_takeover = bool(self.wayland_takeover_cb.isChecked())
        pii_redaction = "on" if self.pii_checkbox.isChecked() else "off"
        pii_model = self._selected_pii_model()
        pii_threshold = round(float(self.pii_threshold_spin.value()), 2)
        new_key = self.key_input.text().strip()
        new_gemini_key = self.gemini_key_input.text().strip()
        secret_updates: dict[str, str | None] = {}
        if self.remove_key_cb.isChecked():
            secret_updates["OPENROUTER_API_KEY"] = None
        elif new_key:
            secret_updates["OPENROUTER_API_KEY"] = new_key
        if self.remove_gemini_key_cb.isChecked():
            secret_updates["GEMINI_API_KEY"] = None
        elif new_gemini_key:
            secret_updates["GEMINI_API_KEY"] = new_gemini_key
        try:
            config_store.write_config(
                provider,
                decider,
                max_width,
                confirmations=confirm_active,
                confirm_close=confirm_active,
                reasoning_effort=reasoning_effort,
                grounding_mode=grounding_mode,
                stt=stt,
                stt_language=stt_language,
                voice_engine=voice_engine,
                live_provider=live_provider,
                vad_backend=vad_backend,
                mouse_speed=mouse_speed,
                wayland_physical_takeover=wayland_physical_takeover,
                tts=tts,
                tts_enabled=tts_enabled,
                tts_rate=tts_rate,
                pii_redaction=pii_redaction,
                pii_redaction_model=pii_model,
                pii_redaction_threshold=pii_threshold,
                pii_redaction_padding=self._pii_padding,
            )
            if secret_updates:
                config_store.write_secrets(secret_updates)
        except (OSError, ValueError) as exc:
            self.error_label.setText(f"Could not save settings: {exc}")
            self.error_label.setVisible(True)
            self._refit_dialog_height()
            return
        self._saved_config = {
            "provider": provider,
            "decider": decider,
            "reasoning_effort": reasoning_effort,
            "grounding_mode": grounding_mode,
            "confirmations": confirm_active,
            "confirm_close": confirm_active,
            "max_width": max_width,
            "mouse_speed": mouse_speed,
            "wayland_physical_takeover": wayland_physical_takeover,
            "stt": stt,
            "stt_language": stt_language,
            "voice_engine": voice_engine,
            "live_provider": live_provider,
            "vad_backend": vad_backend,
            "tts": tts,
            "tts_enabled": tts_enabled,
            "tts_rate": tts_rate,
            "pii_redaction": pii_redaction,
            "pii_redaction_model": pii_model,
            "pii_redaction_threshold": pii_threshold,
            "pii_redaction_padding": self._pii_padding,
        }
        self.accept()

    def saved_config(self) -> dict[str, Any] | None:
        return self._saved_config
