#!/usr/bin/env python3
"""Floating desktop GUI for Freefall on Linux (PySide6 / Qt 6).

Inspired by Freefall's macOS Drop buddy pill, expandable command popover,
confirm countdown pill, and dark translucent glass palette, extended with
always-on Live hands-free voice control, structured `doctor` diagnostics,
mode guides, and persistent redacted session logging.
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

# Allow running directly as `python3 clients/linux/gui/freefall_gui.py`
_GUI_DIR = Path(__file__).resolve().parent
if str(_GUI_DIR) not in sys.path:
    sys.path.insert(0, str(_GUI_DIR))

import config_store  # noqa: E402
import doctor_parser  # noqa: E402
import live_voice  # noqa: E402
import overlay  # noqa: E402
import tts_engine  # noqa: E402


def _configure_qt_platform(argv: list[str]) -> None:
    """Prefer native Wayland when layer-shell-qt is available, with --xcb fallback."""
    if "QT_QPA_PLATFORM" in os.environ:
        return
    if (
        "--smoke-screenshot" in argv or "--smoke-resized-screenshot" in argv or "--smoke-settings-screenshot" in argv
    ) and not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        return
    if "--xcb" in argv:
        os.environ["QT_QPA_PLATFORM"] = "xcb"
        return
    if "--wayland" in argv:
        os.environ["QT_QPA_PLATFORM"] = "wayland"
        return
    if os.environ.get("WAYLAND_DISPLAY") and overlay.is_layer_shell_available():
        # why: keep FreefallWindow as normal xdg-toplevel; only SkydiveOverlayWindow uses layer-shell.
        os.environ["QT_QPA_PLATFORM"] = "wayland"
        return
    if os.environ.get("DISPLAY"):
        os.environ["QT_QPA_PLATFORM"] = "xcb"


if __name__ == "__main__":
    _configure_qt_platform(sys.argv[1:])

from PySide6.QtCore import QTimer  # noqa: E402
from PySide6.QtWidgets import QApplication, QDialog, QSystemTrayIcon  # noqa: E402

import apps_catalog  # noqa: E402
import gemini_live_stt  # noqa: E402
import global_hotkey  # noqa: E402
import icons  # noqa: E402
import sound_cues  # noqa: E402
import voice_stt  # noqa: E402
from process_bridge import (  # noqa: E402
    _PLAIN_CMD_RE,
    _SECRET_ENV_NAMES,
    LOG_MAX_BYTES,
    TASK_TIMEOUT_SECONDS,
    TASK_TITLE_MAX_LEN,
    ProcessBridge,
    _default_log_path,
    _find_freefall_backend,
    _find_owned_brain_pids,
    _format_observed,
    _GuiSessionLog,
    _is_tcp_port_open,
    _parse_plain_line,
    _redact_command_line,
    _redact_log_text,
    _reset_stale_brain,
    _sample_doctor_report,
    _touch_stop_file,
    _wait_for_port_closed,
    summarize_task_title,
)
from settings_dialog import (  # noqa: E402
    DECIDER_PRESETS,
    PROVIDER_PRESETS,
    STT_LANGUAGES,
    STT_PRESETS,
    CollapsibleSection,
    SettingsDialog,
    _settings_icon_paths,
)
from tray import TrayController  # noqa: E402
from voice_controller import (  # noqa: E402
    LIVE_COALESCE_CONTINUE_MS,
    LIVE_COALESCE_FAST_MS,
    LIVE_IDLE_TIMEOUT_MS,
    PTT_MIN_DURATION_MS,
    PTT_MIN_PEAK_RMS,
    SLOW_CONNECTION_MS,
    VoiceController,
    _should_skip_ptt_audio,
    _wav_peak_rms_and_ms,
)
from widgets import (  # noqa: E402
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
from window import (  # noqa: E402
    _DOCTOR_SECTION_DISPLAY,
    _DOCTOR_SECTION_ORDER,
    _GUI_STATES,
    _MODE_LABELS,
    _STATE_WORDS,
    APPS_CACHE_TTL_S,
    COLLAPSED_PILL_MIN_WIDTH,
    PILL_HEIGHT,
    RESIZE_HEIGHT_MAX,
    RESIZE_HEIGHT_MIN,
    RESIZE_WIDTH_MAX,
    RESIZE_WIDTH_MIN,
    SHADOW_MARGIN,
    TIMELINE_MAX_HEIGHT,
    TIMELINE_MAX_ROWS,
    WINDOW_WIDTH,
    FreefallWindow,
    _clamp_popover_size,
    clamp_window_to_screen,
)

__all__ = [
    "APPS_CACHE_TTL_S",
    "AppPickerPopup",
    "COLLAPSED_PILL_MIN_WIDTH",
    "CollapsibleSection",
    "ConfirmRing",
    "DECIDER_PRESETS",
    "DropBadge",
    "FreefallWindow",
    "IconButton",
    "LIVE_COALESCE_CONTINUE_MS",
    "LIVE_COALESCE_FAST_MS",
    "LIVE_IDLE_TIMEOUT_MS",
    "LOG_MAX_BYTES",
    "PILL_HEIGHT",
    "PROVIDER_PRESETS",
    "PTT_MIN_DURATION_MS",
    "PTT_MIN_PEAK_RMS",
    "PillResizeHandle",
    "ProcessBridge",
    "QApplication",
    "QDialog",
    "QSystemTrayIcon",
    "RESIZE_HEIGHT_MAX",
    "RESIZE_HEIGHT_MIN",
    "RESIZE_WIDTH_MAX",
    "RESIZE_WIDTH_MIN",
    "ResizeGripHandle",
    "SHADOW_MARGIN",
    "SLOW_CONNECTION_MS",
    "STT_LANGUAGES",
    "STT_PRESETS",
    "SettingsDialog",
    "SkydiveOrbBadge",
    "TASK_TIMEOUT_SECONDS",
    "TASK_TITLE_MAX_LEN",
    "TIMELINE_MAX_HEIGHT",
    "TIMELINE_MAX_ROWS",
    "TrayController",
    "VoiceController",
    "VoiceWaveformWidget",
    "WINDOW_WIDTH",
    "_APP_STYLESHEET",
    "_DOCTOR_SECTION_DISPLAY",
    "_DOCTOR_SECTION_ORDER",
    "_GUI_STATES",
    "_GuiSessionLog",
    "_MODE_LABELS",
    "_PLAIN_CMD_RE",
    "_SECRET_ENV_NAMES",
    "_STATE_WORDS",
    "_apply_shadow",
    "_clamp_popover_size",
    "_configure_qt_platform",
    "_default_log_path",
    "_find_freefall_backend",
    "_find_owned_brain_pids",
    "_format_observed",
    "_glass_card_style",
    "_is_tcp_port_open",
    "_parse_args",
    "_parse_plain_line",
    "_redact_command_line",
    "_redact_log_text",
    "_reset_stale_brain",
    "_sample_doctor_report",
    "_settings_icon_paths",
    "_should_skip_ptt_audio",
    "_touch_stop_file",
    "_wait_for_port_closed",
    "_wav_peak_rms_and_ms",
    "apps_catalog",
    "clamp_window_to_screen",
    "config_store",
    "doctor_parser",
    "gemini_live_stt",
    "global_hotkey",
    "icons",
    "live_voice",
    "main",
    "overlay",
    "sound_cues",
    "summarize_task_title",
    "tts_engine",
    "voice_stt",
]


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


def __getattr__(name: str):
    """Resolve the overlay window lazily so `overlay` keeps a single import form."""
    if name == "SkydiveOverlayWindow":
        return overlay.SkydiveOverlayWindow
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def _parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Freefall floating desktop GUI (Linux)")
    parser.add_argument("--wayland", action="store_true", help="Force native Wayland QPA instead of xcb")
    parser.add_argument("--xcb", action="store_true", help="Force XWayland (xcb) QPA instead of native Wayland")
    parser.add_argument("--doctor", action="store_true", help="Run system doctor immediately on launch")
    parser.add_argument("--expanded", action="store_true", help="Start with the command popover expanded")
    parser.add_argument(
        "--mode",
        choices=("drive", "dry-run", "background", "guide"),
        default="dry-run",
        help="Initial execution mode",
    )
    parser.add_argument(
        "--smoke-live-preview",
        action="store_true",
        help="Show Live control bar preview for offscreen screenshot smoke testing",
    )
    parser.add_argument(
        "--smoke-doctor-sample",
        action="store_true",
        help="Populate representative doctor report for offscreen screenshot smoke testing",
    )
    parser.add_argument("--smoke-screenshot", metavar="PATH", help="Render GUI to PNG and exit")
    parser.add_argument(
        "--smoke-resized-screenshot",
        metavar="PATH",
        help="Render expanded resized GUI (680x620) to PNG and exit",
    )
    parser.add_argument(
        "--smoke-settings-screenshot",
        metavar="PATH",
        help="Render SettingsDialog to PNG and exit",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(sys.argv[1:] if argv is None else argv)
    app = QApplication(sys.argv[:1])
    app.setApplicationName("Freefall")
    app.setDesktopFileName("ai.freefall.app")
    app.setWindowIcon(icons.app_icon(64))
    app.setQuitOnLastWindowClosed(False)
    app.setStyleSheet(_APP_STYLESHEET)

    if args.smoke_settings_screenshot:
        out_path = Path(args.smoke_settings_screenshot)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            cfg = config_store.read_config()
        except (OSError, ValueError):
            cfg = {
                "provider": config_store.DEFAULT_PROVIDER,
                "decider": config_store.DEFAULT_DECIDER,
                "max_width": config_store.DEFAULT_MAX_WIDTH,
                "mouse_speed": config_store.DEFAULT_MOUSE_SPEED,
                "wayland_physical_takeover": config_store.DEFAULT_WAYLAND_PHYSICAL_TAKEOVER,
                "stt": config_store.DEFAULT_STT,
                "stt_language": config_store.DEFAULT_STT_LANGUAGE,
                "vad_backend": config_store.DEFAULT_VAD_BACKEND,
                "tts": config_store.DEFAULT_TTS,
                "tts_enabled": config_store.DEFAULT_TTS_ENABLED,
                "tts_rate": config_store.DEFAULT_TTS_RATE,
            }
        dlg = SettingsDialog(cfg)
        dlg.show()

        def _capture_settings() -> None:
            app.processEvents()
            pixmap = dlg.grab()
            ok = pixmap.save(str(out_path), "PNG")
            dlg.close()
            app.exit(0 if ok and out_path.is_file() and out_path.stat().st_size > 0 else 1)

        QTimer.singleShot(140, _capture_settings)
        return app.exec()

    smoke_img_path = args.smoke_screenshot or args.smoke_resized_screenshot
    window = FreefallWindow(
        start_expanded=bool(
            args.expanded or smoke_img_path or args.doctor or args.smoke_live_preview or args.smoke_doctor_sample
        ),
        initial_mode=args.mode,
        smoke_live_preview=args.smoke_live_preview,
        smoke_doctor_sample=args.smoke_doctor_sample,
        warmup_tts=not bool(smoke_img_path),
    )
    app.aboutToQuit.connect(window.shutdown_process)

    if args.smoke_resized_screenshot:
        window._popover_width = 680
        window._popover_height = 620
        window._apply_window_dimensions()
        window._append_timeline("live", icons.LIVE, "you", "Open Brave and check my inbox")
        window._append_timeline("dot", icons.LIVE, "queued", "Queued (#1): Summarize unread messages")
        window._append_timeline("check", icons.LANDED, "open_app", "ok")
        window._append_timeline("dot", icons.SKY, "say", "Opened Brave. Checking your inbox now.")
        window._show_answer(
            "Opened Brave and navigated to your inbox. Ready for your next voice instruction.",
            title="Answer",
            is_error=False,
        )
        window._refit()

    tray: TrayController | None = None
    if not smoke_img_path and QSystemTrayIcon.isSystemTrayAvailable():
        tray = TrayController(window)
    _ = tray  # keep reference alive for the app lifetime

    window.show()
    if smoke_img_path:
        out_path = Path(smoke_img_path)
        out_path.parent.mkdir(parents=True, exist_ok=True)

        def _capture() -> None:
            app.processEvents()
            pixmap = window.grab()
            ok = pixmap.save(str(out_path), "PNG")
            window.close()
            app.exit(0 if ok and out_path.is_file() and out_path.stat().st_size > 0 else 1)

        QTimer.singleShot(140, _capture)
        return app.exec()

    if args.doctor:
        QTimer.singleShot(150, window.run_doctor)

    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
