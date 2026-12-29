"""System tray controller mirroring Freefall window state."""

from __future__ import annotations

from typing import TYPE_CHECKING

from PySide6.QtGui import QAction
from PySide6.QtWidgets import QMenu, QSystemTrayIcon

import config_store
import icons

if TYPE_CHECKING:
    from window import FreefallWindow

_STATE_WORDS: dict[str, str] = {
    **config_store.STATE_DISPLAY_WORD,
    "live": "Live",
}


class TrayController:
    """System tray integration mirroring live buddy state."""

    def __init__(self, window: FreefallWindow) -> None:
        self.window = window
        self.tray = QSystemTrayIcon(icons.drop_icon("idle", 22), window)
        self.tray.setToolTip("Freefall — Ready")

        menu = QMenu()
        show_act = QAction("Show / Hide Freefall", menu)
        show_act.triggered.connect(self.toggle_visibility)
        self.live_act = QAction("Live Mode (Hands-Free)", menu)
        self.live_act.setCheckable(True)
        self.live_act.triggered.connect(self._toggle_live_mode)
        voice_act = QAction("Voice Prompt (Mic)", menu)
        voice_act.triggered.connect(self._start_voice_prompt)
        stop_act = QAction("Stop current run", menu)
        stop_act.triggered.connect(window.stop_run)
        settings_act = QAction("Settings...", menu)
        settings_act.triggered.connect(lambda: (window.show(), window.raise_(), window.open_settings()))
        doctor_act = QAction("Check System", menu)
        doctor_act.triggered.connect(lambda: (window.show(), window.raise_(), window.run_doctor()))
        quit_act = QAction("Quit", menu)
        quit_act.triggered.connect(window.quit_app)

        menu.addAction(show_act)
        menu.addAction(self.live_act)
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

    def _toggle_live_mode(self) -> None:
        self.window.show()
        self.window.raise_()
        self.window.activateWindow()
        self.window.set_expanded(True)
        self.window.toggle_live_mode()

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
        self.live_act.setChecked(state == "live")
        word = _STATE_WORDS.get(state, "Ready")
        suffix = " (Private)" if private else ""
        self.tray.setToolTip(f"Freefall — {word}{suffix}")
