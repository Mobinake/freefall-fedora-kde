#!/usr/bin/env python3
"""Floating desktop GUI for Freefall on Linux (PySide6 / Qt 6).

Inspired by Freefall's macOS Drop buddy pill, expandable command popover,
confirm countdown pill, and dark translucent glass palette, extended with
always-on Live hands-free voice control, structured `doctor` diagnostics,
mode guides, and persistent redacted session logging.
"""

from __future__ import annotations

import argparse
import atexit
import datetime
import json
import math
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import wave
from collections.abc import Iterable
from pathlib import Path
from typing import Any

# Allow running directly as `python3 clients/linux/gui/freefall_gui.py`
_GUI_DIR = Path(__file__).resolve().parent
if str(_GUI_DIR) not in sys.path:
    sys.path.insert(0, str(_GUI_DIR))

import config_store  # noqa: E402
import doctor_parser  # noqa: E402
import live_voice  # noqa: E402
import tts_engine  # noqa: E402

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
LOG_MAX_BYTES = 512 * 1024
TASK_TIMEOUT_SECONDS = 180
PTT_MIN_PEAK_RMS = 0.008
PTT_MIN_DURATION_MS = 220
SLOW_CONNECTION_MS = 4000
LIVE_IDLE_TIMEOUT_MS = 60_000
LIVE_COALESCE_FAST_MS = 220
LIVE_COALESCE_CONTINUE_MS = 900
TASK_TITLE_MAX_LEN = 44

_SECRET_ENV_NAMES: tuple[str, ...] = (
    "OPENROUTER_API_KEY",
    "OPENAI_API_KEY",
    "ANTHROPIC_API_KEY",
    "GEMINI_API_KEY",
    "GOOGLE_API_KEY",
    "GROQ_API_KEY",
    "MISTRAL_API_KEY",
)

_BEARER_RE = re.compile(r"(Bearer\s+)[^\s,;\"']+", re.IGNORECASE)
_SK_TOKEN_RE = re.compile(r"\bsk-[A-Za-z0-9._-]{8,}\b")
_GOOGLE_KEY_RE = re.compile(r"\bAIza[0-9A-Za-z_-]{20,}\b")
_URL_SECRET_RE = re.compile(
    r"([?&](?:api_key|key|token|access_token|secret)=)([^&\s\"']+)",
    re.IGNORECASE,
)
_KV_SECRET_RE = re.compile(
    r"([\"']?(?:api[_-]?key|access[_-]?token|refresh[_-]?token|auth[_-]?token|secret|token|password|authorization)[\"']?\s*[:=]\s*['\"]?)"
    r"(?!\[REDACTED\]|Bearer\s+\[REDACTED\])([^\s,'\";\]\}]{6,})",
    re.IGNORECASE,
)


_TYPED_LINE_RE = re.compile(r"^(\s*(?:type|write)\b\s*)(.+)$", re.IGNORECASE)
_QUOTED_TEXT_RE = re.compile(r'"[^"]*"|\'[^\']*\'')


def _redact_log_text(text: str, secrets: Iterable[str] = ()) -> str:
    """Redact known secrets and credential-shaped tokens before writing logs."""
    out = str(text or "")
    for secret in secrets:
        if secret and len(secret) >= 6 and secret in out:
            out = out.replace(secret, "[REDACTED]")
    out = _BEARER_RE.sub(r"\1[REDACTED]", out)
    out = _SK_TOKEN_RE.sub("[REDACTED]", out)
    out = _GOOGLE_KEY_RE.sub("[REDACTED]", out)
    out = _URL_SECRET_RE.sub(r"\1[REDACTED]", out)
    out = _KV_SECRET_RE.sub(r"\1[REDACTED]", out)
    return out


def _redact_command_line(line: str) -> str:
    """Redact typed text from `type`/`write` command lines before logging."""
    cleaned = (line or "").strip()
    m = _TYPED_LINE_RE.match(cleaned)
    if not m:
        return cleaned
    prefix, body = m.group(1), m.group(2)
    if _QUOTED_TEXT_RE.search(body):
        redacted_body = _QUOTED_TEXT_RE.sub('"[REDACTED]"', body)
        return f"{prefix}{redacted_body}"
    return f"{prefix}[REDACTED]"


def _format_observed(raw: Any) -> str:
    """Format command.result `observed` payload cleanly without raw Python repr."""
    if raw is None or raw == "":
        return ""
    if isinstance(raw, dict):
        parts: list[str] = []
        for key in ("opened_app", "opened", "via"):
            val = raw.get(key)
            if val is not None and val != "":
                parts.append(f"{key}={val}")
        if parts:
            return " ".join(parts)
        return json.dumps(raw, ensure_ascii=False, sort_keys=True)
    return str(raw).strip()


def _default_log_path() -> Path:
    xdg = os.environ.get("XDG_DATA_HOME", "").strip()
    base = Path(xdg) if xdg else (Path.home() / ".local" / "share")
    return base / "freefall" / "gui.log"


class _GuiSessionLog:
    """Thread-safe rotating UTF-8 log at ~/.local/share/freefall/gui.log (0600)."""

    def __init__(self, path: Path | None = None, max_bytes: int = LOG_MAX_BYTES) -> None:
        self._path = path if path is not None else _default_log_path()
        self._max_bytes = max(16 * 1024, int(max_bytes))
        self._lock = threading.Lock()
        self._secrets_cache: tuple[str, ...] = ()
        self._secrets_loaded_at = 0.0

    @property
    def path(self) -> Path:
        return self._path

    def refresh_secrets(self) -> None:
        secrets: list[str] = []
        try:
            stored = config_store.read_secrets()
            for val in stored.values():
                s = str(val or "").strip()
                if len(s) >= 6:
                    secrets.append(s)
        except (OSError, ValueError):
            pass
        for name in _SECRET_ENV_NAMES:
            val = os.environ.get(name, "").strip()
            if len(val) >= 6:
                secrets.append(val)
        # Longest first so prefixes do not leave trailing fragments.
        unique = tuple(sorted(set(secrets), key=len, reverse=True))
        with self._lock:
            self._secrets_cache = unique
            self._secrets_loaded_at = time.monotonic()

    def _current_secrets(self) -> tuple[str, ...]:
        now = time.monotonic()
        with self._lock:
            stale = not self._secrets_loaded_at or (now - self._secrets_loaded_at) > 60.0
            cached = self._secrets_cache
        if stale:
            self.refresh_secrets()
            with self._lock:
                return self._secrets_cache
        return cached

    def _ensure_safe_target(self) -> bool:
        parent = self._path.parent
        try:
            if parent.is_symlink():
                return False
            parent.mkdir(parents=True, exist_ok=True)
            if parent.is_symlink():
                return False
            try:
                os.chmod(parent, 0o700)
            except OSError:
                pass
            if self._path.is_symlink():
                return False
            return True
        except OSError:
            return False

    def write(self, category: str, message: str) -> None:
        secrets = self._current_secrets()
        cleaned = _redact_log_text(message, secrets).replace("\r", " ").replace("\n", " | ").strip()
        if not cleaned:
            return
        stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
        line = f"{stamp} [{category}] {cleaned}\n"
        encoded = line.encode("utf-8", errors="replace")

        with self._lock:
            if not self._ensure_safe_target():
                return
            try:
                if self._path.exists() and self._path.stat().st_size >= self._max_bytes:
                    backup = self._path.with_name(f"{self._path.name}.1")
                    if not backup.is_symlink():
                        os.replace(self._path, backup)
                fd = os.open(
                    self._path,
                    os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0),
                    0o600,
                )
                try:
                    os.write(fd, encoded)
                finally:
                    os.close(fd)
                try:
                    os.chmod(self._path, 0o600)
                except OSError:
                    pass
            except OSError:
                pass


def _find_owned_brain_pids(uid: int | None = None) -> list[int]:
    """Return PIDs of `freefall-brain` processes owned strictly by `uid`."""
    owner = os.getuid() if uid is None else int(uid)
    proc_root = Path("/proc")
    if not proc_root.is_dir():
        return []
    matches: list[int] = []
    my_pid = os.getpid()
    for entry in proc_root.iterdir():
        if not entry.name.isdigit():
            continue
        pid = int(entry.name)
        if pid == my_pid:
            continue
        try:
            status_text = (entry / "status").read_text(encoding="utf-8", errors="ignore")
            real_uid: int | None = None
            for line in status_text.splitlines():
                if line.startswith("Uid:"):
                    parts = line.split()
                    if len(parts) >= 2:
                        real_uid = int(parts[1])
                    break
            if real_uid != owner:
                continue
            raw_cmd = (entry / "cmdline").read_bytes()
        except (OSError, ValueError):
            continue
        if not raw_cmd:
            continue
        argv = [p.decode("utf-8", errors="ignore") for p in raw_cmd.split(b"\x00") if p]
        if not argv:
            continue
        exe_base = os.path.basename(argv[0])
        if exe_base == "freefall-brain":
            matches.append(pid)
    return sorted(matches)


def _is_tcp_port_open(host: str, port: int, timeout_s: float = 0.2) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout_s):
            return True
    except OSError:
        return False


def _wait_for_port_closed(host: str, port: int, timeout_s: float = 2.5) -> bool:
    deadline = time.monotonic() + max(0.2, timeout_s)
    while time.monotonic() < deadline:
        if not _is_tcp_port_open(host, port, timeout_s=0.15):
            return True
        time.sleep(0.12)
    return not _is_tcp_port_open(host, port, timeout_s=0.15)


def _reset_stale_brain(backend: tuple[str, list[str], bool] | None) -> tuple[bool, str]:
    """Stop any stale owned freefall-brain and wait for 127.0.0.1:8765 to clear."""
    notes: list[str] = []
    if backend is not None and backend[2]:
        program = backend[0]
        try:
            res = subprocess.run(
                [program, "stop"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=4.0,
                check=False,
            )
            notes.append(f"AppImage stop rc={res.returncode}")
        except (OSError, subprocess.TimeoutExpired) as exc:
            notes.append(f"AppImage stop skipped: {exc}")

    pids = _find_owned_brain_pids()
    signalled: list[int] = []
    for pid in pids:
        try:
            os.kill(pid, signal.SIGTERM)
            signalled.append(pid)
        except OSError:
            pass
    if signalled:
        notes.append(f"Sent SIGTERM to freefall-brain PID(s): {', '.join(map(str, signalled))}")

    if _wait_for_port_closed("127.0.0.1", 8765, timeout_s=2.8):
        return True, "; ".join(notes) or "Cleared stale brain."
    return False, (
        "Port 127.0.0.1:8765 is still busy. "
        + ("; ".join(notes) if notes else "No owned freefall-brain PID found.")
    )


def _wav_peak_rms_and_ms(wav_path: Path) -> tuple[float, int]:
    """Return (peak_rms, duration_ms) for a PCM16 WAV file, or (0.0, 0) if invalid."""
    try:
        with wave.open(str(wav_path), "rb") as wf:
            if wf.getsampwidth() != 2:
                return (0.0, 0)
            channels = wf.getnchannels()
            sample_rate = wf.getframerate()
            n_frames = wf.getnframes()
            if channels <= 0 or sample_rate <= 0 or n_frames <= 0:
                return (0.0, 0)
            frame_chunk = max(1, (sample_rate * live_voice.FRAME_MS) // 1000)
            peak_rms = 0.0
            while True:
                chunk = wf.readframes(frame_chunk)
                if not chunk:
                    break
                rms = live_voice.pcm_rms(chunk)
                if rms > peak_rms:
                    peak_rms = rms
            duration_ms = int(round((n_frames / sample_rate) * 1000))
            return (peak_rms, duration_ms)
    except (OSError, wave.Error, EOFError, ValueError):
        return (0.0, 0)


def _should_skip_ptt_audio(peak_rms: float, duration_ms: int) -> bool:
    """Return True when push-to-talk audio is too quiet or too short to send to STT."""
    return peak_rms < PTT_MIN_PEAK_RMS or duration_ms < PTT_MIN_DURATION_MS


def summarize_task_title(text: str, max_len: int = TASK_TITLE_MAX_LEN) -> str:
    """Collapse whitespace/quotes and truncate cleanly to a compact pill task title."""
    cleaned = " ".join((text or "").strip().split()).strip("\"'“”‘’")
    cleaned = " ".join(cleaned.split())
    if not cleaned:
        return ""
    limit = max(8, int(max_len))
    if len(cleaned) <= limit:
        return cleaned
    cutoff = cleaned[: limit - 1].rstrip()
    if " " in cutoff:
        word_cut = cutoff.rsplit(" ", 1)[0].rstrip(" ,;:-")
        if len(word_cut) >= max(4, limit // 2):
            cutoff = word_cut
    return f"{cutoff}…"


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
    w_in = WINDOW_WIDTH if int(width or 0) <= 0 else int(width)
    clamped_w = max(RESIZE_WIDTH_MIN, min(max_w, w_in))

    h_in = int(height or 0)
    if h_in <= 0:
        return clamped_w, 0
    max_h = RESIZE_HEIGHT_MAX
    if avail_h is not None and avail_h > 0:
        max_h = max(RESIZE_HEIGHT_MIN, min(RESIZE_HEIGHT_MAX, int(avail_h) - 60))
    clamped_h = max(RESIZE_HEIGHT_MIN, min(max_h, h_in))
    return clamped_w, clamped_h


def _configure_qt_platform(argv: list[str]) -> None:
    """Prefer XWayland (xcb) on KDE Plasma Wayland for exact drag & stay-on-top."""
    if "QT_QPA_PLATFORM" in os.environ:
        return
    if ("--smoke-screenshot" in argv or "--smoke-settings-screenshot" in argv) and not (
        os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")
    ):
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        return
    if "--wayland" in argv:
        os.environ["QT_QPA_PLATFORM"] = "wayland"
        return
    if os.environ.get("DISPLAY"):
        os.environ["QT_QPA_PLATFORM"] = "xcb"


if __name__ == "__main__":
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
    QPixmap,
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
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QSystemTrayIcon,
    QVBoxLayout,
    QWidget,
)

import apps_catalog  # noqa: E402
import gemini_live_stt  # noqa: E402
import global_hotkey  # noqa: E402
import icons  # noqa: E402
import sound_cues  # noqa: E402
import voice_stt  # noqa: E402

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

APPS_CACHE_TTL_S = 30.0
_PLAIN_CMD_RE = re.compile(r"^(\S+)\s+ok=(true|false)(?:\s+(.*))?$")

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

_DOCTOR_SECTION_ORDER: dict[str, int] = {
    "To fix": 0,
    "Permissions": 1,
    "Configured": 2,
    "Voice": 3,
    "Data folder": 4,
    "Displays": 5,
    "Ping": 6,
    "Summary": 7,
    "Notes": 8,
    "Local servers": 9,
    "Provider keys": 10,
    "Agent CLIs": 11,
    "Overview": 12,
}

_DOCTOR_SECTION_DISPLAY: dict[str, str] = {
    "Configured": "Active Setup",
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


def _sample_doctor_report() -> doctor_parser.DoctorReport:
    """Representative Fedora 45 doctor output used by --smoke-doctor-sample."""
    lines = [
        "freefall 0.2.0 doctor (linux x86_64)",
        "Permissions of freefall-linux:",
        "  ScreenCast       ok      Wayland ScreenCast portal ready",
        "  RemoteDesktop    ok      Wayland RemoteDesktop portal ready",
        "  AT-SPI           ok      Accessibility bus reachable",
        "Displays:",
        "  id 1  2560x1440 primary scale 1.0",
        "  cursor at (1280, 720)",
        "  Live screen capture ok via PipeWire",
        "Selected model: openrouter:deepseek/deepseek-v4.1-flash-1214 key is saved in the keychain",
        "Pointer lane: ok (ydotool not needed under RemoteDesktop)",
        "Voice (speech-to-text): ready (openrouter:openai/whisper-large-v3-turbo)",
        "Data folder: private (0700), writable at ~/.local/share/freefall",
        "Brain on 127.0.0.1:8765: not running (starts on demand)",
        "Provider keys:",
        "  openrouter  found in $OPENROUTER_API_KEY",
        "  openai      missing (optional)",
        "  anthropic   missing (optional)",
        "  gemini      missing (optional)",
        "Local OpenAI-compatible servers:",
        "  ollama      not running (optional)",
        "  lmstudio    not running (optional)",
        "Agent CLIs signed in:",
        "  codex: not found",
        "  claude: not signed in",
        "All good.",
    ]
    return doctor_parser.parse_doctor_output(lines, exit_code=0)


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


_SETTINGS_ICON_PATHS: dict[str, str] | None = None


def _settings_icon_paths() -> dict[str, str]:
    """Return process-scoped SVG icon paths for SettingsDialog QSS subcontrols."""
    global _SETTINGS_ICON_PATHS
    if _SETTINGS_ICON_PATHS is not None:
        return _SETTINGS_ICON_PATHS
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
    _SETTINGS_ICON_PATHS = paths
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
        elided = self.summary_label.fontMetrics().elidedText(
            self._summary_full, Qt.TextElideMode.ElideRight, avail
        )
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
                image: url("{qss_icons['up_sm']}");
                width: 9px;
                height: 9px;
            }}
            QSpinBox::down-arrow, QDoubleSpinBox::down-arrow {{
                image: url("{qss_icons['down_sm']}");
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
                image: url("{qss_icons['down']}");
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
                image: url("{qss_icons['check']}");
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

        safety_divider = QFrame()
        safety_divider.setFixedHeight(1)
        safety_divider.setStyleSheet("background-color: rgba(255, 255, 255, 18); border: none;")
        models_body.addWidget(safety_divider)

        self.confirm_actions_cb = QCheckBox("Ask before executing commands or closing programs")
        raw_confirm = cfg.get("confirmations", config_store.DEFAULT_CONFIRMATIONS)
        raw_confirm_close = cfg.get("confirm_close", config_store.DEFAULT_CONFIRM_CLOSE)
        confirm_val = (
            raw_confirm if isinstance(raw_confirm, bool) else config_store.DEFAULT_CONFIRMATIONS
        )
        confirm_close_val = (
            raw_confirm_close
            if isinstance(raw_confirm_close, bool)
            else config_store.DEFAULT_CONFIRM_CLOSE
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
        cur_vad = config_store.normalize_vad_backend(
            cfg.get("vad_backend", config_store.DEFAULT_VAD_BACKEND)
        )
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
        self.tts_rate_spin.setValue(
            config_store.clamp_tts_rate(cfg.get("tts_rate", config_store.DEFAULT_TTS_RATE))
        )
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
        self.verify_gemini_btn.setToolTip(
            "Verify key via GET /v1beta/models using x-goog-api-key header"
        )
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

        key_hint = QLabel(
            "Stored in ~/.config/freefall/secrets.env (mode 0600, never passed on argv)."
        )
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
        cur_speed = config_store.normalize_mouse_speed(
            cfg.get("mouse_speed", config_store.DEFAULT_MOUSE_SPEED)
        )
        speed_idx = self.mouse_speed_box.findData(cur_speed)
        self.mouse_speed_box.setCurrentIndex(speed_idx if speed_idx >= 0 else 0)
        self.mouse_speed_box.setMinimumWidth(160)
        mouse_row.addLayout(mouse_col)
        mouse_row.addStretch()
        mouse_row.addWidget(self.mouse_speed_box)
        privacy_body.addLayout(mouse_row)

        self.wayland_takeover_cb = QCheckBox(
            "Physical takeover & double-Esc on Wayland (evdev, opt-in)"
        )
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

        self.pii_checkbox = QCheckBox(
            "Redact sensitive info (PII) locally before sending screenshots"
        )
        self.pii_checkbox.setStyleSheet("color: #F3F4F7; font-size: 11.5px; spacing: 6px;")
        self.pii_checkbox.setChecked(
            config_store.normalize_pii_redaction(cfg.get("pii_redaction")) == "on"
        )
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
            "Model: screenpipe/pii-image-redactor (CC BY-NC 4.0, non-commercial; "
            "downloaded on demand, runs locally)."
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
        confirm_state = "Ask On" if self.confirm_actions_cb.isChecked() else "Ask Off"
        self.models_section.set_summary(f"{prov} · {dec} · {confirm_state}")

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
        self.keys_section.set_summary(
            f"OpenRouter {'✓' if or_ready else '—'} · Google {'✓' if gm_ready else '—'}"
        )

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
            pass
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
        confirm_active = bool(self.confirm_actions_cb.isChecked())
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
                stt=stt,
                stt_language=stt_language,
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
            "confirmations": confirm_active,
            "confirm_close": confirm_active,
            "max_width": max_width,
            "mouse_speed": mouse_speed,
            "wayland_physical_takeover": wayland_physical_takeover,
            "stt": stt,
            "stt_language": stt_language,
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
        self._resize_start_size: tuple[int, int] = (WINDOW_WIDTH, 0)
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

        # Live voice & persistent session state
        self._live_active = False
        self._live_preview = bool(smoke_live_preview)
        self._live_backend_ready = False
        self._live_pending_tasks: list[tuple[str, str, bool]] = []
        self._live_queued_count = 0
        self._live_interim_busy = False
        self._live_utterance_seq = 0
        self._live_cancelled_seqs: set[int] = set()
        self._action_extractor = live_voice.StreamingActionExtractor()
        self._retired_extractors: dict[int, live_voice.StreamingActionExtractor] = {}
        self._live_phase = "idle"
        self._live_gen = 0
        self._live_muted = False
        self._live_tts_speaking = False
        self._live_speech_active = False
        self._live_stt_inflight = 0
        self._cue_playing = False
        self._live_last_transcript = ""
        self._sound_cues_enabled = bool(
            self._cfg.get("sound_cues_enabled", config_store.DEFAULT_SOUND_CUES_ENABLED)
        )
        is_offscreen = os.environ.get("QT_QPA_PLATFORM", "").strip().lower() == "offscreen"
        self._sound_cues = sound_cues.SoundCuePlayer(
            enabled=self._sound_cues_enabled and not is_offscreen
        )
        self._live_turn_active = False
        self._live_task_title = ""
        self._live_subchip_text = ""
        self._user_expanded_during_live = False
        self._slow_connection_active = False
        self._slow_conn_timer = QTimer(self)
        self._slow_conn_timer.setSingleShot(True)
        self._slow_conn_timer.setInterval(SLOW_CONNECTION_MS)
        self._slow_conn_timer.timeout.connect(self._on_slow_connection_timeout)
        self._live_idle_deadline: float | None = None
        self._live_idle_last_secs: int | None = None
        self._live_idle_timer = QTimer(self)
        self._live_idle_timer.setSingleShot(True)
        self._live_idle_timer.setInterval(LIVE_IDLE_TIMEOUT_MS)
        self._live_idle_timer.timeout.connect(self._on_live_idle_timeout)
        self._live_coalesced_parts: list[str] = []
        self._live_coalesced_peak = 0.0
        self._live_coalesced_ms = 0
        self._live_coalesce_timer = QTimer(self)
        self._live_coalesce_timer.setSingleShot(True)
        self._live_coalesce_timer.setInterval(LIVE_COALESCE_FAST_MS)
        self._live_coalesce_timer.timeout.connect(self._flush_coalesced_voice)
        self._live_mic = live_voice.LiveMicStream(
            on_level=lambda level, speaking: self._live_level_sig.emit(level, speaking),
            on_speech_start=lambda: self._live_speech_start_sig.emit(),
            on_speech_audio=lambda pcm: self._live_speech_audio_sig.emit(pcm),
            on_speech_discarded=lambda: self._live_speech_discarded_sig.emit(),
            on_raw_frame=lambda pcm, gated: self._on_live_raw_frame(pcm, gated),
            on_interim=lambda wav, rms, ms: self._live_interim_sig.emit(wav, rms, ms),
            on_utterance=lambda wav, rms, ms: self._live_utterance_sig.emit(wav, rms, ms),
            on_error=lambda msg: self._live_mic_error_sig.emit(msg),
        )
        self._live_stt_stream: gemini_live_stt.GeminiLiveSttStream | None = None
        tts_spec = str(self._cfg.get("tts", config_store.DEFAULT_TTS)).strip() or config_store.DEFAULT_TTS
        tts_enabled = bool(self._cfg.get("tts_enabled", config_store.DEFAULT_TTS_ENABLED))
        tts_rate = config_store.clamp_tts_rate(self._cfg.get("tts_rate", config_store.DEFAULT_TTS_RATE))
        self._speaker = tts_engine.TtsSpeaker(
            spec=tts_spec,
            enabled=tts_enabled,
            rate=tts_rate,
            env=config_store.build_child_env(
                provider=self._active_provider(),
                decider=self._active_decider(),
                stt=self._active_stt(),
                stt_language=self._active_stt_language(),
            ),
        )
        self._tts_enabled = tts_enabled
        self._live_tts_enabled = tts_enabled
        if self._warmup_tts and self._tts_enabled and self._speaker.spec != "off":
            self._speaker.warmup()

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
        self._stale_brain_done_sig.connect(self._on_stale_brain_reset_done)

        self._apps_cache: list[apps_catalog.AppEntry] = []
        self._apps_cache_ts = 0.0
        self._app_picker = AppPickerPopup(self)
        self._app_picker.app_selected.connect(self._on_app_picked)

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
        self._popover_width = WINDOW_WIDTH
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
        self._slow_connection_active = False
        self._slow_conn_timer.stop()
        if status_text is not None:
            self._live_subchip_text = status_text
        if restart_timer and self._live_active:
            self._slow_conn_timer.start()
        self._refresh_subchip()

    def _clear_slow_connection(self) -> None:
        self._slow_connection_active = False
        self._slow_conn_timer.stop()
        if hasattr(self, "slow_conn_badge"):
            self.slow_conn_badge.setVisible(False)

    def _on_slow_connection_timeout(self) -> None:
        if not self._live_active:
            return
        if self._live_phase in ("acting", "transcribing", "starting"):
            self._slow_connection_active = True
            self._refresh_subchip()

    def _has_open_live_banner(self) -> bool:
        confirm_open = hasattr(self, "confirm_banner") and not self.confirm_banner.isHidden()
        consent_open = hasattr(self, "consent_banner") and not self.consent_banner.isHidden()
        return confirm_open or consent_open

    def _restore_live_idle_phase(self) -> None:
        if self._live_muted:
            self._live_phase = "muted"
            self._live_subchip_text = "Mic muted"
        elif self._live_tts_speaking:
            self._live_phase = "speaking"
        elif self._live_turn_active:
            self._live_phase = "acting"
        elif self._live_stt_inflight > 0:
            self._live_phase = "transcribing"
        elif self._live_speech_active:
            self._live_phase = "hearing"
        else:
            self._live_phase = "listening"
            self._live_subchip_text = "Listening"

    def _can_run_live_idle_timer(self) -> bool:
        return (
            self._live_active
            and not self._live_preview
            and self._live_backend_ready
            and not self._live_muted
            and not self._live_turn_active
            and not self._live_tts_speaking
            and not self._live_speech_active
            and self._live_stt_inflight == 0
            and self._live_queued_count == 0
            and not self._live_pending_tasks
            and self._live_phase == "listening"
            and not self._has_open_live_banner()
        )

    def _stop_live_idle_timer(self) -> None:
        self._live_idle_deadline = None
        self._live_idle_last_secs = None
        if hasattr(self, "_live_idle_timer"):
            self._live_idle_timer.stop()

    def _live_idle_remaining_seconds(self) -> int | None:
        if self._live_idle_deadline is None or not self._can_run_live_idle_timer():
            return None
        return max(1, math.ceil(self._live_idle_deadline - time.monotonic()))

    def _sync_live_idle_timer(self, *, reset: bool = False) -> None:
        if not self._can_run_live_idle_timer():
            self._stop_live_idle_timer()
            return
        if reset or not self._live_idle_timer.isActive() or self._live_idle_deadline is None:
            self._live_idle_deadline = time.monotonic() + (LIVE_IDLE_TIMEOUT_MS / 1000.0)
            self._live_idle_last_secs = math.ceil(LIVE_IDLE_TIMEOUT_MS / 1000.0)
            self._live_idle_timer.start(LIVE_IDLE_TIMEOUT_MS)

    def _on_live_idle_timeout(self) -> None:
        if not self._can_run_live_idle_timer():
            self._stop_live_idle_timer()
            return
        secs = LIVE_IDLE_TIMEOUT_MS // 1000
        self._stop_live_idle_timer()
        self._log.write("live", f"Auto-stopping Live session after {secs}s inactivity")
        self._append_timeline("dot", icons.INK3, "live", f"Auto-stopped after {secs}s idle")
        self.stop_live_mode()
        self._set_state("idle", f"Live stopped ({secs}s idle)")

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

    # ---- Push-to-Talk Voice Input (STT) ----
    def _set_mic_idle_appearance(self) -> None:
        enabled = not self._voice_transcribing
        for btn, bg, border in (
            (self.mic_btn, "transparent", "none"),
            (self.pill_mic_btn, "rgba(255, 255, 255, 10)", "1px solid rgba(255, 255, 255, 20)"),
        ):
            btn.setEnabled(enabled)
            btn.set_appearance(
                "mic",
                color=icons.INK2,
                bg=bg,
                border=border,
                hover_bg="rgba(255, 255, 255, 24)",
                pressed_bg="rgba(255, 255, 255, 36)",
            )
            btn.setToolTip("Push-to-talk voice prompt (Ctrl+Space or F8)")

    def _set_mic_recording_appearance(self) -> None:
        for btn in (self.mic_btn, self.pill_mic_btn):
            btn.setEnabled(True)
            btn.set_appearance(
                "stop",
                color="#FFFFFF",
                bg=icons.CUTAWAY,
                hover_bg="#FF6B8A",
                pressed_bg="#D93256",
            )
            btn.setToolTip("Stop & transcribe (Esc to cancel)")

    def toggle_voice_input(self) -> None:
        if self._voice_recording:
            self.stop_voice_input(cancel=False)
        else:
            self.start_voice_input()

    def start_voice_input(self) -> None:
        if (self._running and not self._live_active) or self._voice_transcribing or self._voice_recording:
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
            self.open_settings(focus_key=True, focus_key_env=key_name)
            return
        try:
            self._speaker.stop()
            self._recorder.start()
        except voice_stt.SttError as exc:
            self._set_state("error", "Mic unavailable")
            self._show_answer(str(exc), title="Voice input", is_error=True)
            self._log.write("voice", f"Push-to-talk start error: {exc}")
            return
        self._voice_gen += 1
        self._voice_recording = True
        if not self._expanded:
            self.set_expanded(True)
        self._set_mic_recording_appearance()
        self._set_state("listening", "Listening… 0:00 · Esc cancels")
        self._voice_timer.start()

    def _on_voice_tick(self) -> None:
        if not self._voice_recording:
            self._voice_timer.stop()
            return
        elapsed = self._recorder.elapsed_seconds()
        mins, rem = divmod(int(elapsed), 60)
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
            self._set_state("live" if self._live_active else "idle", "")
            return
        if not self._voice_recording:
            return
        self._voice_recording = False
        wav_path = self._recorder.stop()
        if wav_path is None:
            self._set_mic_idle_appearance()
            self._set_state("live" if self._live_active else "idle", "No speech captured")
            return
        peak_rms, duration_ms = _wav_peak_rms_and_ms(wav_path)
        if _should_skip_ptt_audio(peak_rms, duration_ms):
            try:
                wav_path.unlink(missing_ok=True)
            except OSError:
                pass
            self._log.write(
                "voice",
                f"Skipped silent/short push-to-talk clip ({duration_ms}ms, rms={peak_rms:.4f})",
            )
            self._set_mic_idle_appearance()
            self._set_state("live" if self._live_active else "idle", "No speech detected")
            self._show_answer("No speech detected.", title="Voice input", is_error=False)
            return
        gen = self._voice_gen
        self._voice_transcribing = True
        for btn in (self.mic_btn, self.pill_mic_btn):
            btn.setEnabled(False)
            btn.set_appearance("mic", color=icons.INK3, bg="rgba(255, 255, 255, 14)")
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
            secret_vals = tuple(v for k, v in env.items() if k in _SECRET_ENV_NAMES and v)
            try:
                text = voice_stt.transcribe_file(wav_path, stt_spec, language=lang, env=env)
            except Exception as exc:
                err = _redact_log_text(voice_stt.redact_secret(str(exc), secret_vals), secret_vals)
                self._log.write("voice", f"Push-to-talk STT exception: {type(exc).__name__}: {err}")
            finally:
                try:
                    wav_path.unlink(missing_ok=True)
                except OSError:
                    pass
            self.transcript_ready.emit(gen, text, err, float(peak_rms), int(duration_ms))

        threading.Thread(target=_worker, name="freefall-stt", daemon=True).start()

    def _on_transcript_ready(
        self,
        gen: int,
        text: str,
        err: str,
        peak_rms: float = 0.0,
        duration_ms: int = 0,
    ) -> None:
        if gen != self._voice_gen:
            return
        self._voice_transcribing = False
        self._set_mic_idle_appearance()
        if err:
            self._log.write("voice", f"Push-to-talk STT error: {err}")
            self._set_state("error", "Voice error")
            self._show_answer(err, title="Voice input", is_error=True)
            return
        cleaned = text.strip()
        if not cleaned or live_voice.is_likely_hallucination(cleaned, peak_rms, duration_ms):
            if cleaned:
                self._log.write(
                    "voice",
                    f"Ignored push-to-talk silence hallucination ({duration_ms}ms, rms={peak_rms:.4f}): {cleaned!r}",
                )
            self._set_state("live" if self._live_active else "idle", "No speech detected")
            self._show_answer("No speech detected.", title="Voice input", is_error=False)
            return
        self.prompt_input.setText(cleaned)
        if self._mode == "background" and not self.private_input.text().strip():
            self._set_state("idle", "Select target app")
        self.submit_prompt()

    # ---- Always-On Live Hands-Free Mode ----
    def _live_mode_badge_text(self) -> str:
        mode_name = _MODE_LABELS.get(self._mode, self._mode)
        return f"Live · {mode_name}"

    def _live_phase_label(self) -> str:
        if self._live_phase == "acting" and self._live_queued_count > 0:
            return f"Acting live ({self._live_queued_count} queued)..."
        mapping = {
            "starting": "Starting Live...",
            "listening": "Listening (Live)...",
            "hearing": "Hearing you...",
            "transcribing": "Transcribing...",
            "acting": "Acting live...",
            "speaking": "Speaking...",
            "muted": "Mic muted (Live)",
        }
        return mapping.get(self._live_phase, "Live")

    def _style_live_toggle_btn(self, btn: QPushButton, active: bool, active_rgba: str, color: str) -> None:
        if active:
            btn.setStyleSheet(
                "QPushButton {"
                f"  background-color: {active_rgba};"
                f"  color: {color};"
                f"  border: 1px solid {color};"
                "  border-radius: 7px;"
                "  padding: 4px 9px;"
                "  font-size: 10.8px;"
                "  font-weight: 600;"
                "}"
            )
        else:
            btn.setStyleSheet(
                "QPushButton {"
                "  background-color: rgba(0, 0, 0, 72);"
                "  color: #D2D6E0;"
                "  border: 1px solid rgba(255, 255, 255, 34);"
                "  border-radius: 7px;"
                "  padding: 4px 9px;"
                "  font-size: 10.8px;"
                "  font-weight: 500;"
                "}"
                "QPushButton:hover { background-color: rgba(255, 255, 255, 22); color: #FFFFFF; }"
            )

    def _refresh_live_bar(self) -> None:
        visible = self._live_active or self._live_preview
        self.live_bar.setVisible(visible)
        self._refresh_skydive_pill(visible)
        if not visible:
            return
        self.live_mode_badge.setText(self._live_mode_badge_text())
        self.live_status_label.setText(self._live_phase_label())
        if self._live_last_transcript:
            self.live_transcript_label.setText(self._live_last_transcript)
        else:
            self.live_transcript_label.setText(
                'Speak naturally — say "stop" or "para" anytime to cancel.'
            )

        self.live_mute_btn.setChecked(self._live_muted)
        self.live_mute_btn.setText("Unmute Mic" if self._live_muted else "Mute Mic")
        self.live_mute_btn.setIcon(icons.ui_icon("mic", icons.HOLD if self._live_muted else icons.INK, 12))
        self._style_live_toggle_btn(
            self.live_mute_btn,
            self._live_muted,
            "rgba(255, 187, 46, 48)",
            icons.HOLD,
        )

        tts_avail = self._speaker.is_available()
        tts_on = self._tts_enabled and tts_avail
        self.live_tts_btn.setEnabled(tts_avail)
        self.live_tts_btn.setChecked(tts_on)
        self.live_tts_btn.setText("Replies: On" if tts_on else ("Replies: Off" if tts_avail else "No TTS"))
        self.live_tts_btn.setIcon(
            icons.ui_icon("speaker" if tts_on else "speaker_off", icons.LIVE if tts_on else icons.INK2, 12)
        )
        self._style_live_toggle_btn(
            self.live_tts_btn,
            tts_on,
            "rgba(34, 200, 155, 42)",
            icons.LIVE,
        )
        self._refresh_tts_toggle_btn()

    def _refresh_tts_toggle_btn(self) -> None:
        if not hasattr(self, "tts_toggle_btn"):
            return
        tts_avail = self._speaker.is_available()
        tts_on = self._tts_enabled and tts_avail
        self.tts_toggle_btn.setEnabled(tts_avail)
        if tts_on:
            self.tts_toggle_btn.set_appearance(
                "speaker",
                color=icons.LIVE,
                bg="rgba(34, 200, 155, 22)",
                hover_bg="rgba(34, 200, 155, 44)",
            )
            self.tts_toggle_btn.setToolTip("Spoken replies: ON (click to mute)")
        elif tts_avail:
            self.tts_toggle_btn.set_appearance(
                "speaker_off",
                color=icons.INK3,
                bg="transparent",
                hover_bg="rgba(255, 255, 255, 22)",
            )
            self.tts_toggle_btn.setToolTip("Spoken replies: OFF (click to enable)")
        else:
            self.tts_toggle_btn.set_appearance("speaker_off", color=icons.INK3, bg="transparent")
            self.tts_toggle_btn.setToolTip("TTS unavailable — configure in Settings")

    def _set_tts_enabled(self, enabled: bool, *, persist: bool = False) -> None:
        flag = bool(enabled)
        self._tts_enabled = flag
        self._live_tts_enabled = flag
        self._speaker.set_muted(not flag)
        if not flag:
            self._live_mic.set_echo_suppressed(False)
            self._live_tts_speaking = False
        if persist:
            cfg = self._load_config_safe()
            try:
                config_store.write_config(
                    str(cfg.get("provider", config_store.DEFAULT_PROVIDER)),
                    str(cfg.get("decider", config_store.DEFAULT_DECIDER)),
                    config_store.clamp_max_width(cfg.get("max_width", config_store.DEFAULT_MAX_WIDTH)),
                    stt=str(cfg.get("stt", config_store.DEFAULT_STT)),
                    stt_language=str(cfg.get("stt_language", config_store.DEFAULT_STT_LANGUAGE)),
                    tts=str(cfg.get("tts", config_store.DEFAULT_TTS)),
                    tts_enabled=flag,
                    tts_rate=config_store.clamp_tts_rate(cfg.get("tts_rate", config_store.DEFAULT_TTS_RATE)),
                    window_width=int(cfg.get("window_width", 0) or 0),
                    window_height=int(cfg.get("window_height", 0) or 0),
                )
                self._cfg["tts_enabled"] = flag
            except (OSError, ValueError) as exc:
                self._log.write("tts", f"Could not persist tts_enabled: {exc}")
        self._log.write("tts", f"TTS enabled={flag}")
        self._refresh_tts_toggle_btn()
        self._refresh_live_bar()

    def _toggle_header_tts(self) -> None:
        self._set_tts_enabled(not self._tts_enabled, persist=True)

    def _toggle_live_mute(self) -> None:
        self._live_muted = bool(self.live_mute_btn.isChecked())
        self._live_mic.set_muted(self._live_muted)
        if self._live_muted:
            self._live_speech_active = False
            self.live_level_bar.setValue(0)
            self._live_phase = "muted"
            self._stop_live_idle_timer()
        else:
            self._restore_live_idle_phase()
            self._sync_live_idle_timer(reset=True)
        self._log.write("live", f"Mic muted={self._live_muted}")
        self._refresh_live_bar()

    def _toggle_live_tts(self) -> None:
        self._set_tts_enabled(bool(self.live_tts_btn.isChecked()), persist=True)

    def toggle_live_mode(self) -> None:
        if self._live_active:
            self.stop_live_mode()
        else:
            self.start_live_mode()

    def start_live_mode(self) -> None:
        if self._live_active:
            return
        if self._resetting_brain:
            self._show_answer(
                "Resetting the background brain for updated settings. Please wait a moment before starting Live mode.",
                title="Resetting brain",
                is_error=False,
            )
            return
        if self._running:
            self._show_answer(
                "Stop the current run before starting Live mode.",
                title="Busy",
                is_error=False,
            )
            return

        # Auto-select Drive mode from Dry-run or Guide so Live controls the desktop in real time.
        if self._mode in ("dry-run", "guide"):
            self._set_mode("drive")

        if self._mode == "background" and not self.private_input.text().strip():
            self.set_expanded(True)
            self._show_answer(
                "Background Live mode needs a target app name.",
                title="Target app required",
                is_error=True,
            )
            self.private_input.setFocus()
            return

        ok, key_name = config_store.has_key_for_provider(self._active_provider())
        if not ok and key_name:
            self._refresh_key_banner()
            self.set_expanded(True)
            self.open_settings(focus_key=True, focus_key_env=key_name)
            return

        stt_spec = self._active_stt()
        if stt_spec != "off":
            stt_key = voice_stt.stt_needs_key(stt_spec)
            if stt_key and not config_store.secret_status(stt_key).is_set:
                self._refresh_key_banner()
                self.set_expanded(True)
                self.open_settings(focus_key=True, focus_key_env=stt_key)
                return

        aec_active = live_voice.detect_aec_source()
        capture_cmd = live_voice.find_live_capture_cmd(aec_active=aec_active)
        if capture_cmd is None:
            self._set_state("error", "No mic recorder")
            self._show_answer(
                "No live audio recorder found. Install pipewire-utils (`pw-record`) or alsa-utils (`arecord`).",
                title="Live mode unavailable",
                is_error=True,
            )
            return

        vad_cfg, vad_name, vad_backend_obj = live_voice.build_live_vad_config(
            vad_backend=self._active_vad_backend(),
            aec_active=aec_active,
        )
        if hasattr(self._live_mic, "reconfigure"):
            self._live_mic.reconfigure(
                vad_config=vad_cfg,
                vad_backend=vad_backend_obj,
                capture_cmd=capture_cmd,
            )

        backend = _find_freefall_backend()
        if backend is None:
            self._set_state("error", "Freefall binary not found")
            self._show_answer(
                "Could not find Freefall-x86_64.AppImage or freefall-linux on PATH.",
                title="Binary missing",
                is_error=True,
            )
            return

        program, prefix_args, _is_appimage = backend
        max_width = config_store.clamp_max_width(self._cfg.get("max_width", 1920))
        effective_mode = self._effective_run_mode()
        args = [
            *prefix_args,
            "--events-json",
            "--confirm-stdin",
            "--stdin-tasks",
            "--mode",
            effective_mode,
            "--seconds",
            str(TASK_TIMEOUT_SECONDS),
            "--max-width",
            str(max_width),
            "--mouse-speed",
            self._active_mouse_speed(),
        ]
        if self._active_wayland_physical_takeover():
            args.append("--evdev-takeover")
        if effective_mode == "drive":
            args.append("--drive-consent")
        if effective_mode == "background":
            args.extend(["--private", self.private_input.text().strip()])

        child_env = config_store.build_child_env(
            provider=self._active_provider(),
            decider=self._active_decider(),
            confirmations=self._active_confirmations(),
            confirm_close=self._active_confirm_close(),
            stt=stt_spec,
            stt_language=self._active_stt_language(),
        )

        self._live_gen += 1
        self._live_active = True
        self._live_preview = False
        self._live_backend_ready = False
        self._live_pending_tasks = []
        self._live_queued_count = 0
        self._live_interim_busy = False
        self._live_utterance_seq = 0
        self._live_cancelled_seqs.clear()
        self._retired_extractors.clear()
        self._action_extractor.reset()
        self._live_muted = False
        self._live_tts_speaking = False
        self._live_speech_active = False
        self._live_stt_inflight = 0
        self._live_turn_active = False
        self._live_task_title = ""
        self._live_subchip_text = "Starting voice..."
        self._user_expanded_during_live = False
        self._clear_slow_connection()
        self._stop_live_idle_timer()
        self._live_phase = "starting"
        self._live_last_transcript = ""
        self._live_mic.set_muted(False)
        self._sync_mic_echo_suppression()
        self._speaker.set_muted(not self._live_tts_enabled)
        self.live_level_bar.setValue(0)
        self._last_run_request = ("live", "")
        self._active_run_mode = effective_mode
        self._turn_actions = 0
        self._turn_said = False

        # Start streaming Gemini Live STT if configured so WS warms up in parallel with the brain.
        self._stop_live_stt_stream()
        try:
            stt_vendor, stt_model = voice_stt.parse_stt_spec(stt_spec)
        except ValueError:
            stt_vendor, stt_model = "off", ""
        if stt_vendor == "gemini" and gemini_live_stt.is_gemini_live_stt_model(stt_model):
            gemini_key = child_env.get("GEMINI_API_KEY", "").strip() or child_env.get("GOOGLE_API_KEY", "").strip()
            if gemini_key:
                stream = gemini_live_stt.GeminiLiveSttStream(
                    api_key=gemini_key,
                    model=stt_model,
                    language=self._active_stt_language(),
                    base_url=child_env.get("FREEFALL_GEMINI_BASE_URL", ""),
                    on_interim=lambda g, s, txt, p, m: self._live_interim_result_sig.emit(g, s, txt, float(p), int(m)),
                    on_final=lambda g, s, txt, p, m: self._live_stt_result_sig.emit(g, txt, float(p), int(m), s),
                    on_error=lambda g, s, err: self._live_stt_error_sig.emit(g, err, s),
                    on_fallback=lambda g, s, wav, p, m: self._on_live_stream_fallback(g, s, wav, float(p), int(m)),
                    on_log=lambda msg: self._log.write("live", msg),
                )
                if stream.start():
                    self._live_stt_stream = stream

        # Start microphone immediately so early speech buffers while backend initializes.
        if capture_cmd is not None:
            mic_ok = self._live_mic.start()
            self._log.write("live", "mic started" if mic_ok else "mic failed to start")
            if mic_ok:
                self._play_sound_cue("listen_start")

        self._clear_timeline()
        self._doctor_report = None
        self.doctor_summary_banner.setVisible(False)
        self.answer_card.setVisible(False)
        self.retry_brain_btn.setVisible(False)
        self.consent_banner.setVisible(False)
        self.confirm_banner.setVisible(False)
        self._is_doctor = False
        # why: keep the floating pill compact during Live Drive so the 404x690 drawer never
        # covers centered desktop apps (e.g. Telegram's chat list) where Drive needs to click.
        if effective_mode == "drive" and not self._user_expanded_during_live:
            self.set_expanded(False)
        self._update_mode_card()
        self._refresh_live_bar()
        self._set_state("live", "Listening (starting Drive)..." if capture_cmd is not None else "Starting Live...")
        self._log.write(
            "live",
            f"Starting Live session (mode={self._mode}, effective_mode={effective_mode}, "
            f"aec={aec_active}, vad={vad_name})",
        )
        self._start_process(program, args, child_env)

    def stop_live_mode(self, *, close_process: bool = True) -> None:
        if not self._live_active and not self._live_preview:
            return
        self._live_gen += 1
        self._live_preview = False
        was_active = self._live_active
        self._live_active = False
        self._live_backend_ready = False
        self._live_pending_tasks.clear()
        self._live_queued_count = 0
        self._live_interim_busy = False
        self._live_cancelled_seqs.clear()
        self._retired_extractors.clear()
        self._action_extractor.reset()
        self._live_phase = "idle"
        self._live_tts_speaking = False
        self._live_speech_active = False
        self._live_stt_inflight = 0
        self._live_turn_active = False
        self._live_task_title = ""
        self._live_subchip_text = ""
        self._user_expanded_during_live = False
        self._clear_slow_connection()
        self._stop_live_idle_timer()
        self._clear_coalesced_voice()
        self._live_mic.stop()
        self._stop_live_stt_stream()
        self._speaker.interrupt()
        if was_active:
            self._play_sound_cue("listen_stop")
        self.live_level_bar.setValue(0)
        self._refresh_live_bar()
        if was_active:
            self._log.write("live", "Stopping Live session")
        if close_process and self._process is not None and self._running:
            self._stop_requested = True
            self._write_stdin_json({"op": "quit"})
            proc = self._process
            try:
                proc.waitForBytesWritten(200)
                proc.closeWriteChannel()
            except RuntimeError:
                pass
            QTimer.singleShot(1800, lambda p=proc: self._terminate_if_current(p))
        if not self._running:
            self._set_state("idle", "")
            self._update_mode_card()
        self._refit()

    def _stop_live_stt_stream(self) -> None:
        stream = self._live_stt_stream
        self._live_stt_stream = None
        if stream is not None:
            stream.stop()

    def _coalesce_delay_ms(self, text: str) -> int:
        if self._live_speech_active or live_voice.looks_like_incomplete_clause(text):
            return LIVE_COALESCE_CONTINUE_MS
        return LIVE_COALESCE_FAST_MS

    def _clear_coalesced_voice(self) -> None:
        self._live_coalesce_timer.stop()
        self._live_coalesced_parts.clear()
        self._live_coalesced_peak = 0.0
        self._live_coalesced_ms = 0

    def _flush_coalesced_voice(self) -> None:
        parts = [p.strip() for p in self._live_coalesced_parts if p and p.strip()]
        peak_rms = self._live_coalesced_peak
        speech_ms = self._live_coalesced_ms
        self._clear_coalesced_voice()
        if not self._live_active or not parts:
            return
        combined = " ".join(parts).strip()
        if live_voice.is_non_command_noise(
            combined,
            peak_rms,
            speech_ms,
            noise_floor=self._live_mic.noise_floor,
        ):
            self._log.write("live", f"Ignored ambient noise/filler ({speech_ms}ms, rms={peak_rms:.3f}, text={combined!r})")
            if (
                not self._live_turn_active
                and not self._live_tts_speaking
                and not self._live_speech_active
                and self._live_stt_inflight == 0
            ):
                self._restore_live_idle_phase()
                self._sync_live_idle_timer(reset=True)
                self._refresh_live_bar()
            return
        self._log.write("live", f"final voice dispatch: {combined}")
        self._dispatch_live_task(combined, source="voice", queue=True)

    def _on_live_raw_frame(self, pcm: bytes, _gated: bool) -> None:
        # Runs on mic capture thread; only pushes into thread-safe queue.Queue.
        if not self._live_active:
            return
        stream = self._live_stt_stream
        if stream is not None and stream.is_running and stream.continuous:
            stream.push_continuous_pcm(self._live_gen, pcm)

    def _on_live_speech_audio(self, pcm: bytes) -> None:
        if not self._live_active or self._live_muted:
            return
        stream = self._live_stt_stream
        if stream is not None and stream.is_running and not stream.continuous:
            stream.push_pcm(self._live_gen, self._live_utterance_seq, pcm)

    def _on_live_speech_discarded(self) -> None:
        if not self._live_active or self._live_muted:
            return
        self._live_speech_active = False
        self._action_extractor.reset()
        self._log.write("live", f"speech discarded (seq={self._live_utterance_seq})")
        stream = self._live_stt_stream
        if stream is not None and not stream.continuous and self._live_utterance_seq > 0:
            stream.cancel_turn(self._live_utterance_seq)
        if (
            not self._live_turn_active
            and not self._live_tts_speaking
            and self._live_stt_inflight == 0
        ):
            self._restore_live_idle_phase()
            self._sync_live_idle_timer(reset=True)
            self._refresh_live_bar()

    def _on_live_stream_fallback(
        self,
        gen: int,
        utt_seq: int,
        wav_bytes: bytes,
        peak_rms: float,
        speech_ms: int,
    ) -> None:
        if gen != self._live_gen or not self._live_active:
            return
        lang = self._active_stt_language()
        env = config_store.build_child_env(
            provider=self._active_provider(),
            decider=self._active_decider(),
            stt=f"gemini:{voice_stt.GEMINI_REST_FALLBACK_STT_MODEL}",
            stt_language=lang,
        )
        secret_vals = tuple(v for k, v in env.items() if k in _SECRET_ENV_NAMES and v)
        try:
            text = voice_stt.transcribe_wav_bytes(
                wav_bytes,
                f"gemini:{voice_stt.GEMINI_REST_FALLBACK_STT_MODEL}",
                language=lang,
                env=env,
                timeout=20.0,
            )
            self._live_stt_result_sig.emit(gen, text, float(peak_rms), int(speech_ms), utt_seq)
        except Exception as exc:
            safe = _redact_log_text(voice_stt.redact_secret(str(exc), secret_vals), secret_vals)
            self._live_stt_error_sig.emit(gen, safe, utt_seq)

    def _on_live_level(self, level: float, _speaking: bool) -> None:
        if not self._live_active or self._live_muted:
            return
        pct = max(0, min(100, int(round(level * 480.0))))
        if self.live_level_bar.value() != pct:
            self.live_level_bar.setValue(pct)
        norm_level = min(1.0, max(0.0, level * 4.8))
        if hasattr(self, "pill_waveform") and (
            _speaking or norm_level >= 0.01 or self.pill_waveform.current_level() != 0.0
        ):
            self.pill_waveform.set_level(norm_level)

    def _on_live_speech_start(self) -> None:
        if not self._live_active or self._live_muted:
            return
        if self._live_utterance_seq > 0:
            # why: preserve dispatched prefix for back-to-back utterances whose final STT arrives late.
            self._retired_extractors[self._live_utterance_seq] = self._action_extractor
            if len(self._retired_extractors) > 8:
                oldest = min(self._retired_extractors)
                self._retired_extractors.pop(oldest, None)
        self._live_utterance_seq += 1
        self._live_speech_active = True
        self._action_extractor = live_voice.StreamingActionExtractor()
        self._speaker.stop()
        self._stop_live_idle_timer()
        if self._live_coalesce_timer.isActive():
            # why: resuming speech after a pause must extend coalescing before Gemini sends the first interim.
            self._live_coalesce_timer.start(LIVE_COALESCE_CONTINUE_MS)
        self._log.write("live", f"speech start (seq={self._live_utterance_seq})")
        stream = self._live_stt_stream
        if stream is not None and stream.is_running:
            stream.begin_turn(self._live_gen, self._live_utterance_seq)
        if self._live_phase in ("listening", "speaking", "starting", "transcribing"):
            self._live_phase = "hearing"
            self._refresh_live_bar()

    def _on_live_mic_error(self, msg: str) -> None:
        self._log.write("live", f"Mic stream error: {msg}")
        if not self._live_active:
            return
        self._live_last_transcript = f"Mic warning: {msg}"
        self._refresh_live_bar()

    def _on_live_interim(self, wav_bytes: bytes, peak_rms: float, speech_ms: int) -> None:
        if not self._live_active or self._live_muted or self._live_interim_busy:
            return
        if self._live_stt_stream is not None and self._live_stt_stream.is_running:
            return
        stt_spec = self._active_stt()
        if stt_spec == "off":
            return

        gen = self._live_gen
        utt_seq = self._live_utterance_seq
        lang = self._active_stt_language()
        env = config_store.build_child_env(
            provider=self._active_provider(),
            decider=self._active_decider(),
            stt=stt_spec,
            stt_language=lang,
        )
        self._live_interim_busy = True

        def _worker() -> None:
            text = ""
            secret_vals = tuple(v for k, v in env.items() if k in _SECRET_ENV_NAMES and v)
            try:
                text = voice_stt.transcribe_wav_bytes(
                    wav_bytes,
                    stt_spec,
                    language=lang,
                    env=env,
                    timeout=12.0,
                )
            except Exception as exc:
                safe = _redact_log_text(voice_stt.redact_secret(str(exc), secret_vals), secret_vals)
                self._log.write("live", f"Interim STT error: {type(exc).__name__}: {safe}")
            finally:
                self._live_interim_result_sig.emit(gen, utt_seq, text, float(peak_rms), int(speech_ms))

        threading.Thread(target=_worker, name="freefall-live-interim-stt", daemon=True).start()

    def _on_live_interim_result(
        self,
        gen: int,
        utt_seq: int,
        text: str,
        peak_rms: float,
        speech_ms: int,
    ) -> None:
        if gen != self._live_gen or not self._live_active:
            return
        self._live_interim_busy = False
        is_continuous = (
            self._live_stt_stream is not None
            and self._live_stt_stream.is_running
            and self._live_stt_stream.continuous
        )
        if (not is_continuous and utt_seq != self._live_utterance_seq) or utt_seq in self._live_cancelled_seqs:
            return
        cleaned = (text or "").strip()
        if live_voice.is_likely_hallucination(cleaned, peak_rms, speech_ms):
            return
        if live_voice.is_voice_stop_command(cleaned):
            self._live_cancelled_seqs.add(utt_seq)
            self._clear_coalesced_voice()
            if self._live_stt_stream is not None:
                self._live_stt_stream.cancel_turn(utt_seq)
            self._live_speech_active = False
            self._live_pending_tasks.clear()
            self._live_queued_count = 0
            self._live_turn_active = False
            self._live_task_title = ""
            self._clear_slow_connection()
            self._action_extractor.reset()
            self._speaker.stop()
            self._write_stdin_json({"op": "cancel"})
            self._live_last_transcript = "Cancelled current action — listening"
            self._live_phase = "muted" if self._live_muted else "listening"
            self._live_subchip_text = "Mic muted" if self._live_muted else "Listening"
            # why: if TTS is still finishing asynchronously, _on_live_tts_state(False) starts the timer.
            self._sync_live_idle_timer(reset=True)
            self._append_timeline("alert", icons.HOLD, "live", f'Voice cancel: "{cleaned}"')
            self._log.write("live", f"interim voice stop: {cleaned}")
            self._refresh_live_bar()
            self._set_state("live", "Listening (Live)")
            return

        # Show interim words for immediate feedback only; dispatch the complete utterance at end of speech
        # so multi-clause requests (e.g. "open Telegram and enter the first chat") are never split into steer.
        if self._live_coalesce_timer.isActive():
            self._live_coalesce_timer.start(
                max(self._live_coalesce_timer.interval(), self._coalesce_delay_ms(cleaned))
            )
        self._live_last_transcript = f"Hearing: {cleaned}"
        self._refresh_live_bar()

    def _on_live_utterance(self, wav_bytes: bytes, peak_rms: float, speech_ms: int) -> None:
        if not self._live_active or self._live_muted:
            return
        self._live_speech_active = False
        self._stop_live_idle_timer()
        stt_spec = self._active_stt()
        if stt_spec == "off":
            self._live_last_transcript = (
                "Voice input is off — type a prompt above or configure STT in Settings."
            )
            if not self._live_turn_active and not self._live_tts_speaking and self._live_stt_inflight == 0:
                self._restore_live_idle_phase()
                self._sync_live_idle_timer(reset=True)
            self._refresh_live_bar()
            return

        stream = self._live_stt_stream
        if stream is not None and stream.is_running:
            if stream.continuous:
                # why: continuous server VAD emits finals asynchronously (0, 1, or N per local
                # utterance), so flush_turn is a non-blocking hint and must not bump _live_stt_inflight.
                stream.flush_turn(self._live_gen, self._live_utterance_seq, peak_rms, speech_ms)
                if (
                    not self._live_turn_active
                    and not self._live_tts_speaking
                    and self._live_stt_inflight == 0
                    and not self._live_coalesce_timer.isActive()
                ):
                    self._restore_live_idle_phase()
                    self._sync_live_idle_timer(reset=True)
                    self._refresh_live_bar()
                return
            self._live_stt_inflight += 1
            if self._live_phase != "acting":
                self._live_phase = "transcribing"
                self._refresh_live_bar()
            stream.end_turn(self._live_gen, self._live_utterance_seq, peak_rms, speech_ms)
            return

        gen = self._live_gen
        utt_seq = self._live_utterance_seq
        lang = self._active_stt_language()
        env = config_store.build_child_env(
            provider=self._active_provider(),
            decider=self._active_decider(),
            stt=stt_spec,
            stt_language=lang,
        )
        self._live_stt_inflight += 1
        if self._live_phase != "acting":
            self._live_phase = "transcribing"
            self._refresh_live_bar()

        def _worker() -> None:
            secret_vals = tuple(v for k, v in env.items() if k in _SECRET_ENV_NAMES and v)
            try:
                text = voice_stt.transcribe_wav_bytes(
                    wav_bytes,
                    stt_spec,
                    language=lang,
                    env=env,
                    timeout=20.0,
                )
                self._live_stt_result_sig.emit(gen, text, float(peak_rms), int(speech_ms), utt_seq)
            except Exception as exc:
                safe = _redact_log_text(voice_stt.redact_secret(str(exc), secret_vals), secret_vals)
                self._live_stt_error_sig.emit(gen, safe, utt_seq)

        threading.Thread(target=_worker, name="freefall-live-stt", daemon=True).start()

    def _on_live_stt_result(
        self,
        gen: int,
        text: str,
        peak_rms: float,
        speech_ms: int,
        utt_seq: int | None = None,
    ) -> None:
        if gen != self._live_gen or not self._live_active:
            return
        self._live_stt_inflight = max(0, self._live_stt_inflight - 1)
        is_continuous = (
            self._live_stt_stream is not None
            and self._live_stt_stream.is_running
            and self._live_stt_stream.continuous
        )
        is_current = is_continuous or utt_seq is None or utt_seq == self._live_utterance_seq
        if is_current:
            self._live_speech_active = False
            extractor = self._action_extractor
        else:
            extractor = self._retired_extractors.pop(utt_seq, None) or live_voice.StreamingActionExtractor()

        can_restore = (
            is_current
            and not self._live_turn_active
            and not self._live_tts_speaking
            and not self._live_speech_active
            and self._live_stt_inflight == 0
        )

        if utt_seq is not None and utt_seq in self._live_cancelled_seqs:
            self._live_cancelled_seqs.discard(utt_seq)
            if is_current:
                self._action_extractor.reset()
                if can_restore and self._live_phase == "transcribing":
                    self._restore_live_idle_phase()
                    self._sync_live_idle_timer(reset=True)
                    self._refresh_live_bar()
            return

        cleaned = (text or "").strip()
        if live_voice.is_non_command_noise(
            cleaned,
            peak_rms,
            speech_ms,
            noise_floor=self._live_mic.noise_floor,
        ):
            self._log.write("live", f"Ignored ambient noise/filler ({speech_ms}ms, rms={peak_rms:.3f}, text={cleaned!r})")
            if is_current:
                self._action_extractor.reset()
            if can_restore:
                self._restore_live_idle_phase()
                self._sync_live_idle_timer(reset=True)
                self._refresh_live_bar()
            return

        if live_voice.is_voice_stop_command(cleaned):
            self._speaker.stop()
            self._clear_coalesced_voice()
            self._live_pending_tasks.clear()
            self._live_queued_count = 0
            self._live_turn_active = False
            self._live_task_title = ""
            self._clear_slow_connection()
            if is_current:
                self._action_extractor.reset()
            self._write_stdin_json({"op": "cancel"})
            self._live_last_transcript = "Cancelled current action — listening"
            self._live_phase = "muted" if self._live_muted else "listening"
            self._live_subchip_text = "Mic muted" if self._live_muted else "Listening"
            # why: if TTS is still finishing asynchronously, _on_live_tts_state(False) starts the timer.
            self._sync_live_idle_timer(reset=True)
            self._append_timeline("alert", icons.HOLD, "live", f'Voice cancel: "{cleaned}"')
            self._log.write("live", f"Voice stop command: {cleaned}")
            self._refresh_live_bar()
            self._set_state("live", "Listening (Live)")
            return

        stream = self._live_stt_stream
        if stream is not None and stream.is_running and stream.continuous:
            # why: do not run extract_final here, since its leading-connector trim would drop "y "/"luego "
            # from the start of continuation fragments after a pause.
            if is_current:
                self._action_extractor.reset()
            self._stop_live_idle_timer()
            self._live_coalesced_parts.append(cleaned)
            self._live_coalesced_peak = max(self._live_coalesced_peak, peak_rms)
            self._live_coalesced_ms += max(0, speech_ms)
            combined = " ".join(self._live_coalesced_parts)
            self._live_coalesce_timer.start(self._coalesce_delay_ms(combined))
            self._live_last_transcript = f"Hearing: {combined}"
            self._refresh_live_bar()
            return

        tail = extractor.extract_final(cleaned)
        if is_current:
            self._action_extractor.reset()
        if not tail:
            self._log.write("live", "utterance already dispatched mid-speech")
            if can_restore:
                self._restore_live_idle_phase()
                self._sync_live_idle_timer(reset=True)
                self._refresh_live_bar()
            return

        self._log.write("live", f"final voice dispatch: {tail}")
        self._dispatch_live_task(tail, source="voice", queue=True)

    def _on_live_stt_error(self, gen: int, err: str, utt_seq: int | None = None) -> None:
        if gen != self._live_gen or not self._live_active:
            return
        self._live_stt_inflight = max(0, self._live_stt_inflight - 1)
        is_continuous = (
            self._live_stt_stream is not None
            and self._live_stt_stream.is_running
            and self._live_stt_stream.continuous
        )
        is_current = is_continuous or utt_seq is None or utt_seq == self._live_utterance_seq
        self._log.write("live", f"STT error: {err}" if is_current else f"Ignored stale STT error (seq={utt_seq}): {err}")
        if not is_current:
            return
        self._live_speech_active = False
        self._live_last_transcript = f"Voice error: {err}"
        if (
            not self._live_turn_active
            and not self._live_tts_speaking
            and not self._live_speech_active
            and self._live_stt_inflight == 0
        ):
            self._restore_live_idle_phase()
            self._sync_live_idle_timer(reset=True)
        self._refresh_live_bar()

    def _dispatch_live_task(
        self,
        text: str,
        *,
        source: str = "typed",
        queue: bool = False,
        _allow_steer: bool = True,
    ) -> None:
        cleaned = (text or "").strip()
        if not cleaned or not self._live_active:
            return
        self._stop_live_idle_timer()
        if source in ("voice", "live-stream") or not queue:
            self._speaker.stop()
        if not self._live_backend_ready:
            self._live_pending_tasks.append((cleaned, source, bool(queue)))
            self._live_last_transcript = f"Queued (starting Drive): {cleaned}"
            self._log.write("live", f"buffered early task ({source}, queue={queue}): {cleaned}")
            self._refresh_live_bar()
            self._set_state("live", "Queued (starting Drive)...")
            return
        title = summarize_task_title(cleaned)
        if self._live_turn_active and _allow_steer:
            self._live_task_title = title
            self._live_subchip_text = f"Steered: {title}"
            self._live_last_transcript = f'Steered: "{cleaned}"'
            self._live_phase = "acting"
            self._mark_live_progress(self._live_subchip_text, restart_timer=True)
            self._append_timeline("live", icons.SKYDIVE_BLUE_HI, "steer", cleaned)
            self._log.write("live", f"Steer ({source}): {cleaned}")
            self._write_stdin_json({"op": "steer", "text": cleaned})
        else:
            self._turn_actions = 0
            self._turn_said = False
            self._live_turn_active = True
            self._live_task_title = title
            self._live_subchip_text = title
            self._live_last_transcript = f'You: "{cleaned}"'
            self._live_phase = "acting"
            self._mark_live_progress(self._live_task_title, restart_timer=True)
            self._append_timeline("live", icons.LIVE, "you", cleaned)
            self._log.write("live", f"Task ({source}, queue={queue}): {cleaned}")
            self._write_stdin_json({"op": "task", "text": cleaned, "queue": bool(queue)})
        self._refresh_live_bar()
        self._set_state("live", self._live_task_title or "Acting live...")

    def _sync_mic_echo_suppression(self) -> None:
        self._live_mic.set_echo_suppressed(bool(self._live_tts_speaking or self._cue_playing))

    def _play_sound_cue(self, cue_name: str) -> None:
        if not hasattr(self, "_sound_cues"):
            return
        self._sound_cues.play(
            cue_name,
            on_playing=lambda playing: self._live_cue_state_sig.emit(bool(playing)),
        )

    def _on_cue_state(self, playing: bool) -> None:
        self._cue_playing = bool(playing)
        self._sync_mic_echo_suppression()

    def _on_global_voice_hotkey(self) -> None:
        self._bring_to_front()
        self.toggle_live_mode()

    def _on_live_tts_state(self, speaking: bool) -> None:
        self._live_tts_speaking = bool(speaking)
        self._sync_mic_echo_suppression()
        if not self._live_active:
            return
        if speaking:
            self._live_phase = "speaking"
            self._stop_live_idle_timer()
        else:
            if self._live_phase == "speaking":
                self._restore_live_idle_phase()
            # why: restart timer even if voice-stop/barge-in already moved phase off "speaking".
            self._sync_live_idle_timer(reset=True)
        self._refresh_live_bar()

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
        dlg = SettingsDialog(
            self._cfg,
            focus_key=focus_key,
            focus_key_env=focus_key_env,
            parent=self,
        )
        if dlg.exec() == QDialog.DialogCode.Accepted:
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
                    elif _is_tcp_port_open("127.0.0.1", 8765):
                        self._start_brain_reset(_find_freefall_backend(), purpose="settings")

    # ---- Process Execution & Stale-Brain Recovery ----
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
        text = self.prompt_input.text().strip()
        if not text:
            self.prompt_input.setFocus()
            return

        if self._live_active:
            self.prompt_input.clear()
            self._dispatch_live_task(text, source="typed")
            return

        if self._resetting_brain:
            self._show_answer(
                "Resetting the background brain for updated settings. Please wait a moment and try again.",
                title="Resetting brain",
                is_error=False,
            )
            return

        if self._running or self._voice_transcribing:
            return
        if self._mode == "background" and not self.private_input.text().strip():
            self._show_answer(
                "Background mode needs a target app name in the Private app field.",
                title="Target app required",
                is_error=True,
            )
            self.private_input.setFocus()
            return
        ok, key_name = config_store.has_key_for_provider(self._active_provider())
        if not ok and key_name:
            self._refresh_key_banner()
            self.set_expanded(True)
            self.open_settings(focus_key=True, focus_key_env=key_name)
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
        effective_mode = self._effective_run_mode()
        args = [
            *prefix_args,
            "--events-json",
            "--confirm-stdin",
            "--mode",
            effective_mode,
            "--text",
            text,
            "--seconds",
            str(TASK_TIMEOUT_SECONDS),
            "--max-width",
            str(max_width),
            "--mouse-speed",
            self._active_mouse_speed(),
        ]
        if self._active_wayland_physical_takeover():
            args.append("--evdev-takeover")
        if effective_mode == "drive":
            args.append("--drive-consent")
        if effective_mode == "background":
            args.extend(["--private", self.private_input.text().strip()])

        child_env = config_store.build_child_env(
            provider=self._active_provider(),
            decider=self._active_decider(),
            confirmations=self._active_confirmations(),
            confirm_close=self._active_confirm_close(),
            stt=self._active_stt(),
            stt_language=self._active_stt_language(),
            pii_redaction=self._active_pii_redaction(),
            pii_redaction_model=self._active_pii_model(),
            pii_redaction_threshold=self._active_pii_threshold(),
            pii_redaction_padding=self._active_pii_padding(),
        )

        self._last_run_request = ("task", text)
        self._active_run_mode = effective_mode
        self._turn_actions = 0
        self._turn_said = False
        self._doctor_report = None
        self.doctor_summary_banner.setVisible(False)
        self._clear_timeline()
        self.answer_card.setVisible(False)
        self.retry_brain_btn.setVisible(False)
        self.consent_banner.setVisible(False)
        self.confirm_banner.setVisible(False)
        self._is_doctor = False
        self._set_state("connecting", "Starting...")
        if effective_mode == "drive":
            self.prompt_input.clearFocus()
            self.set_expanded(False)
            self.clearFocus()
        self._log.write(
            "run",
            f"Launch task (mode={self._mode}, effective_mode={effective_mode}, "
            f"provider={self._active_provider()}): {text}",
        )
        self._start_process(program, args, child_env)

    def run_doctor(self) -> None:
        if self._live_active:
            self._show_answer(
                "End Live mode before running Check System.",
                title="Busy",
                is_error=False,
            )
            return
        if self._resetting_brain:
            self._show_answer(
                "Resetting the background brain. Please wait a moment before running Check System.",
                title="Resetting brain",
                is_error=False,
            )
            return
        if self._running:
            self._show_answer(
                "Wait for the current run to finish (or stop it) before running Check System.",
                title="Busy",
            )
            return
        backend = _find_freefall_backend()
        if backend is None:
            self._set_state("error", "Freefall binary not found")
            self._show_answer(
                "Could not find Freefall-x86_64.AppImage to run Check System.",
                title="Binary missing",
                is_error=True,
            )
            return
        program, _prefix_args, is_appimage = backend
        if not is_appimage:
            self._show_answer(
                "Check System runs via the bundled AppImage. Set FREEFALL_APPIMAGE to run it.",
                title="Doctor unavailable",
                is_error=True,
            )
            return
        child_env = config_store.build_child_env(
            provider=self._active_provider(),
            decider=self._active_decider(),
            confirmations=self._active_confirmations(),
            confirm_close=self._active_confirm_close(),
            stt=self._active_stt(),
            stt_language=self._active_stt_language(),
            pii_redaction=self._active_pii_redaction(),
            pii_redaction_model=self._active_pii_model(),
            pii_redaction_threshold=self._active_pii_threshold(),
            pii_redaction_padding=self._active_pii_padding(),
        )
        self._doctor_raw_lines = []
        self._doctor_report = None
        self._doctor_show_optional = False
        self._clear_timeline()
        self.answer_card.setVisible(False)
        self.retry_brain_btn.setVisible(False)
        self.doctor_summary_icon.setPixmap(icons.ui_pixmap("doctor", icons.SKY, 15))
        self.doctor_summary_label.setText("Checking system...")
        self.doctor_optional_btn.setVisible(False)
        self.doctor_fix_label.setVisible(False)
        self.doctor_summary_banner.setVisible(True)
        self._is_doctor = True
        self._mode_card_dismissed = True
        self._update_mode_card()
        self.set_expanded(True)
        self._set_state("thinking", "Checking system...")
        self._log.write("doctor", "Started freefall doctor")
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
        self._stop_requested = False
        self._refresh_status_display()
        proc.start(program, args)

    def _write_stdin_json(self, payload: dict[str, Any]) -> None:
        proc = self._process
        if proc is None:
            return
        try:
            if proc.state() != QProcess.ProcessState.Running:
                return
            data = (json.dumps(payload, separators=(",", ":")) + "\n").encode("utf-8")
            proc.write(data)
        except RuntimeError:
            pass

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
        try:
            if proc is self._process and proc.state() == QProcess.ProcessState.Running:
                proc.terminate()
        except RuntimeError:
            pass

    def stop_run(self) -> None:
        if not self._running:
            return
        if self._live_active:
            self.stop_live_mode()
            return
        self._stop_requested = True
        self._write_stdin_json({"op": "stop"})
        if not self._is_doctor:
            _touch_stop_file()
        self._set_state("paused", "Stopping...")
        self._log.write("run", "Stop requested")
        proc = self._process
        if proc is not None:
            try:
                if proc.state() == QProcess.ProcessState.Running:
                    QTimer.singleShot(1800, lambda p=proc: self._terminate_if_current(p))
            except RuntimeError:
                pass

    def _start_brain_reset(
        self,
        backend: tuple[str, list[str], bool] | None,
        *,
        purpose: str = "retry",
    ) -> bool:
        if self._resetting_brain or self._running or self._live_active:
            return False
        self._resetting_brain = True
        self._brain_reset_purpose = purpose
        self.retry_brain_btn.setEnabled(False)
        if purpose == "retry":
            self.retry_brain_btn.setText("Resetting brain...")
            self._set_state("connecting", "Resetting stale brain...")
            self._log.write("recovery", "Starting safe stale-brain reset")
        else:
            self._set_state("connecting", "Resetting brain...")
            self._log.write("settings", "Starting background stale-brain reset for confirmation change")

        def _worker() -> None:
            ok, msg = _reset_stale_brain(backend)
            try:
                self._stale_brain_done_sig.emit(ok, msg)
            except RuntimeError:
                pass

        threading.Thread(target=_worker, name="freefall-reset-brain", daemon=True).start()
        return True

    def _on_reset_brain_and_retry(self) -> None:
        self._start_brain_reset(_find_freefall_backend(), purpose="retry")

    def _on_stale_brain_reset_done(self, ok: bool, msg: str) -> None:
        purpose = self._brain_reset_purpose
        self._resetting_brain = False
        self._brain_reset_purpose = "retry"
        self.retry_brain_btn.setText("Reset brain & Retry")
        self.retry_brain_btn.setEnabled(True)
        if purpose == "settings":
            self._log.write("settings", f"Confirmation change brain reset ok={ok}: {msg}")
            if not ok:
                self._set_state("idle", "External brain running")
                self._show_answer(
                    "Confirmation mode updated in settings, but an external brain is still "
                    "running on 127.0.0.1:8765. Restart the external brain so the new "
                    "confirmation setting takes effect.",
                    title="Restart brain to apply",
                    is_error=False,
                )
            else:
                self._set_state("idle", "Confirmation mode updated")
            return

        self._log.write("recovery", f"Reset finished ok={ok}: {msg}")
        if not ok:
            self._set_state("error", "Could not clear brain")
            self._show_answer(msg, title="Reset failed", is_error=True, show_reset_brain=True)
            return

        req = self._last_run_request
        self.retry_brain_btn.setVisible(False)
        self.answer_card.setVisible(False)
        if req is not None and req[0] == "live":
            self.start_live_mode()
        elif req is not None and req[0] == "task" and req[1]:
            self.prompt_input.setText(req[1])
            self.submit_prompt()
        else:
            self._set_state("idle", "Brain cleared")

    def _on_stdout_ready(self) -> None:
        proc = self._process
        if proc is None:
            return
        try:
            chunk = bytes(proc.readAllStandardOutput()).decode("utf-8", errors="replace")
        except RuntimeError:
            return
        self._stdout_buf += chunk
        while "\n" in self._stdout_buf:
            line, self._stdout_buf = self._stdout_buf.split("\n", 1)
            self._handle_stdout_line(line)

    def _on_stderr_ready(self) -> None:
        proc = self._process
        if proc is None:
            return
        try:
            chunk = bytes(proc.readAllStandardError()).decode("utf-8", errors="replace")
        except RuntimeError:
            return
        self._stderr_buf += chunk
        while "\n" in self._stderr_buf:
            line, self._stderr_buf = self._stderr_buf.split("\n", 1)
            cleaned = line.strip()
            if cleaned:
                self._log.write("stderr", cleaned)
                self._stderr_lines.append(cleaned)
                if len(self._stderr_lines) > 30:
                    self._stderr_lines.pop(0)

    def _handle_stdout_line(self, line: str) -> None:
        if self._is_doctor:
            self._doctor_raw_lines.append(line.rstrip("\r\n"))
            count = len(self._doctor_raw_lines)
            if count % 5 == 0 or count == 1:
                self.doctor_summary_label.setText(f"Checking system... ({count} lines)")
            return

        s = line.strip()
        if not s:
            return
        event = config_store.parse_event_line(s)
        if event is None:
            event = _parse_plain_line(s)
        if event is None:
            return
        self._dispatch_event(event)

    def _dispatch_event(self, ev: dict[str, Any]) -> None:
        kind = str(ev.get("event", ""))
        if kind in (
            "session.created",
            "live.ready",
            "task.queued",
            "task.steered",
            "hotkey.voice",
            "consent.required",
            "confirm.request",
            "command.result",
            "say",
            "turn.done",
            "stopped",
            "error",
            "done",
        ):
            if kind == "command.result" and ev.get("line"):
                safe_ev = dict(ev)
                safe_ev["line"] = _redact_command_line(str(ev.get("line") or ""))
                self._log.write(f"event:{kind}", json.dumps(safe_ev, ensure_ascii=False))
            else:
                self._log.write(f"event:{kind}", json.dumps(ev, ensure_ascii=False))

        if kind in ("label", "label.updated", "computer.label.updated", "state"):
            raw = str(ev.get("label") or ev.get("state") or "")
            detail = str(ev.get("detail") or "")
            mapped = config_store.map_label_to_state(raw)
            if self._live_active and mapped in ("idle", "listening"):
                self._set_state("live", detail or self._live_phase_label())
            else:
                self._set_state(mapped, detail or None)
            return

        if kind in ("session", "session.created"):
            detail = str(ev.get("session") or ev.get("text") or "Connected")
            provider = str(ev.get("provider") or "").strip()
            timeline_text = f"{detail} ({config_store.short_model_name(provider)})" if provider else detail
            self._set_state(
                "live" if self._live_active else "thinking",
                config_store.short_model_name(provider) if provider else "Connected",
            )
            self._append_timeline("dot", icons.SKY, "session", timeline_text)
            return

        if kind == "live.ready":
            if self._live_active:
                self._live_backend_ready = True
                self._live_phase = "muted" if self._live_muted else "listening"
                self._live_subchip_text = "Mic muted" if self._live_muted else "Listening"
                self._clear_slow_connection()
                self._refresh_live_bar()
                self._set_state("live", "Listening (Live)")
                self._append_timeline("live", icons.LIVE, "live", "Ready — hands-free session active")
                if not self._live_mic.is_running:
                    capture_cmd = live_voice.find_live_capture_cmd()
                    if capture_cmd is not None:
                        mic_ok = self._live_mic.start()
                        self._log.write("live", "mic started (fallback)" if mic_ok else "mic failed to start")
                pending = self._live_pending_tasks
                self._live_pending_tasks = []
                if len(pending) > 1:
                    self._live_queued_count = max(self._live_queued_count, len(pending) - 1)
                for p_text, p_source, p_queue in pending:
                    self._log.write("live", f"flushing buffered task ({p_source}): {p_text}")
                    self._dispatch_live_task(p_text, source=p_source, queue=p_queue, _allow_steer=False)
                self._sync_live_idle_timer(reset=True)
                self._refresh_live_bar()
            return

        if kind == "hotkey.voice":
            self._on_global_voice_hotkey()
            return

        if kind == "task.steered":
            raw_text = str(ev.get("text") or "").strip()
            raw_title = str(ev.get("title") or "").strip()
            title = raw_title or summarize_task_title(raw_text)
            self._live_turn_active = True
            self._live_task_title = title
            self._live_subchip_text = f"Steered: {title}" if title else "Steered"
            self._live_phase = "acting"
            self._mark_live_progress(self._live_subchip_text, restart_timer=self._live_active)
            if raw_text:
                self._append_timeline("live", icons.SKYDIVE_BLUE_HI, "steered", raw_text)
            self._refresh_live_bar()
            self._set_state("live", title or "Acting live...")
            return

        if kind == "task.queued":
            depth = max(1, int(ev.get("depth") or 1))
            preview = str(ev.get("text") or "").strip()
            self._live_queued_count = depth
            self._append_timeline("dot", icons.LIVE, "queued", f"Queued (#{depth}): {preview}")
            self._refresh_live_bar()
            return

        if kind == "consent.required":
            recipients = ev.get("recipients") or []
            if isinstance(recipients, list):
                rec_text = "\n".join(f"• {r}" for r in recipients) if recipients else str(ev.get("text") or "")
            else:
                rec_text = str(recipients)
            self.consent_recipients_label.setText(rec_text or "Check recipients before continuing.")
            self.consent_banner.setVisible(True)
            self._stop_live_idle_timer()
            self._refresh_subchip()
            self._play_sound_cue("confirm")
            self._set_state("waiting", "Consent required")
            self._focus_banner_soon(self.consent_banner)
            return

        if kind == "confirm.request":
            raw_cid = ev.get("confirm_id") or ev.get("id")
            self._pending_confirm_id = str(raw_cid) if raw_cid else None
            summary = str(ev.get("summary") or ev.get("action") or "Proceed with action?")
            reason = str(ev.get("reason") or ev.get("detail") or "").strip()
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
            self.confirm_reason_label.setText(reason)
            self.confirm_reason_label.setVisible(bool(reason))
            self.confirm_ring.set_progress(seconds, seconds)
            self.confirm_banner.setVisible(True)
            self._confirm_timer.start()
            self._stop_live_idle_timer()
            self._refresh_subchip()
            self._play_sound_cue("confirm")
            self._set_state("waiting", summary)
            self._focus_banner_soon(self.confirm_banner)
            return

        if kind == "say":
            text = str(ev.get("text") or ev.get("message") or "").strip()
            if text:
                self._turn_said = True
                self._clear_slow_connection()
                self._show_answer(text, title="Answer", is_error=False)
                self._append_timeline("dot", icons.SKY, "say", text)
                if self._live_active:
                    self._live_last_transcript = f"Freefall: {text}"
                    self._refresh_live_bar()
                if self._tts_enabled and self._speaker.is_available():
                    self._speaker.speak(
                        text,
                        on_start=lambda: self._live_tts_state_sig.emit(True),
                        on_done=lambda: self._live_tts_state_sig.emit(False),
                    )
            return

        if kind == "command.result":
            self._turn_actions += 1
            cmd_id = str(ev.get("cmd_id") or ev.get("id") or "cmd")
            verb = str(ev.get("verb") or "").strip()
            safe_line = _redact_command_line(str(ev.get("line") or ""))
            observed = _format_observed(ev.get("observed"))
            ok = bool(ev.get("ok", True))
            err = str(ev.get("error") or ev.get("detail") or "").strip()
            label = verb or cmd_id
            summary_parts = [p for p in (err, safe_line, f"observed={observed}" if observed else "") if p]
            if not summary_parts:
                summary_parts.append("ok" if ok else "failed")
            self._mark_live_progress(f"{label}..." if ok else f"{label} failed", restart_timer=self._live_active)
            if verb or safe_line or observed:
                self._log.write(
                    "command",
                    f"{cmd_id} verb={verb or '-'} ok={ok} "
                    f"line={safe_line or '-'} observed={observed or '-'} error={err or '-'}",
                )
            self._append_timeline(
                "check" if ok else "x",
                icons.LANDED if ok else icons.CUTAWAY,
                label,
                " | ".join(summary_parts),
            )
            return

        if kind == "turn.done":
            had_queued = self._live_queued_count > 0
            self._live_queued_count = max(0, self._live_queued_count - 1)
            self._clear_slow_connection()
            ok = bool(ev.get("ok", True))
            err = str(ev.get("error") or "").strip()
            raw_actions = ev.get("actions")
            actions = int(raw_actions) if isinstance(raw_actions, int) else self._turn_actions
            noun = "action" if actions == 1 else "actions"
            if ok:
                summary = f"Turn complete ({actions} {noun})"
                self._append_timeline("check", icons.LANDED, "done", summary)
            else:
                summary = f"Turn ended: {err or 'cancelled'} ({actions} {noun})"
                self._append_timeline("alert", icons.HOLD, "turn", summary)
            if had_queued or self._live_queued_count > 0 or bool(self._live_pending_tasks):
                # why: backend immediately starts the next queued task after turn.done.
                self._live_turn_active = True
                if self._live_active:
                    if not self._live_tts_speaking:
                        self._live_phase = "acting"
                    self._stop_live_idle_timer()
                    self._refresh_live_bar()
                    self._set_state("live", self._live_phase_label())
                return
            self._live_turn_active = False
            self._live_task_title = ""
            if self._live_active:
                self._restore_live_idle_phase()
                self._sync_live_idle_timer(reset=True)
                self._refresh_live_bar()
                self._set_state(
                    "live",
                    "Listening (Live)" if self._live_phase == "listening" else self._live_phase_label(),
                )
            return

        if kind == "task.updated":
            state_raw = str(ev.get("state") or "")
            title = str(ev.get("title") or ev.get("detail") or "").strip()
            mapped = config_store.map_label_to_state(state_raw)
            if self._live_active and mapped in ("idle", "done"):
                self._set_state("live", title or "Listening (Live)")
            elif state_raw.lower() == "done":
                self._set_state("done", title or "Completed")
            elif state_raw.lower() == "stopped":
                self._set_state("paused", title or "Stopped")
            elif mapped != "idle":
                self._set_state(mapped, title or None)
            return

        if kind == "stopped":
            msg = str(ev.get("reason") or ev.get("text") or "Stopped")
            self._live_queued_count = 0
            self._live_turn_active = False
            self._live_task_title = ""
            self._clear_slow_connection()
            if self._live_active:
                self._restore_live_idle_phase()
                self._sync_live_idle_timer(reset=True)
                self._refresh_live_bar()
            self._set_state("live" if self._live_active else "paused", msg)
            self._append_timeline("alert", icons.HOLD, "stopped", msg)
            return

        if kind == "done":
            exit_code = ev.get("exit_code", 0)
            self._live_queued_count = 0
            self._live_turn_active = False
            self._live_task_title = ""
            self._clear_slow_connection()
            if self._live_active:
                self._restore_live_idle_phase()
                self._sync_live_idle_timer(reset=True)
                self._refresh_live_bar()
                self._set_state(
                    "live",
                    "Listening (Live)" if self._live_phase == "listening" else self._live_phase_label(),
                )
            elif exit_code == 0 and self._state not in ("paused", "error"):
                self._set_state("done", "Completed")
            return

        if kind == "error":
            msg = str(ev.get("message") or ev.get("error") or "Unknown error").strip()
            self._live_queued_count = 0
            self._live_turn_active = False
            self._live_task_title = ""
            self._clear_slow_connection()
            stale = "another freefall is running" in msg.lower()
            self._set_state("error", msg)
            self._show_answer(msg, title="What happened", is_error=True, show_reset_brain=stale)
            self._append_timeline("x", icons.CUTAWAY, "error", msg)
            if self._live_active:
                self._restore_live_idle_phase()
                self._sync_live_idle_timer(reset=True)
                self._refresh_live_bar()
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
            if self._live_active:
                self.stop_live_mode(close_process=False)
            self._log.write("process", "FailedToStart launching Freefall binary")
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
            tail = self._stderr_buf.strip()
            self._log.write("stderr", tail)
            self._stderr_lines.append(tail)
            self._stderr_buf = ""

        self._confirm_timer.stop()
        self.confirm_banner.setVisible(False)
        self.consent_banner.setVisible(False)
        self._running = False
        self._process = None

        if self._live_active:
            self.stop_live_mode(close_process=False)

        if self._is_doctor:
            report = doctor_parser.parse_doctor_output(self._doctor_raw_lines, exit_code=exit_code)
            self._log.write(
                "doctor",
                f"Finished rc={exit_code} ok={report.ok_count} warn={report.warn_count} "
                f"fail={report.fail_count} optional={report.optional_count} passed={report.passed}",
            )
            self._render_doctor_report(report)
            if report.passed:
                self._set_state("done", report.summary)
            else:
                self._set_state("error", report.summary)
        elif exit_code == 0:
            if not self._turn_said and not self._answer_is_error and self._state not in ("paused", "error"):
                noun = "action" if self._turn_actions == 1 else "actions"
                if self._mode == "dry-run":
                    msg = (
                        f"Dry-run planned {self._turn_actions} {noun} — no clicks were posted."
                        if self._turn_actions > 0
                        else "Dry-run finished — no actions needed."
                    )
                    self._show_answer(msg, title="Dry-run summary", is_error=False)
                elif self._turn_actions > 0:
                    self._show_answer(
                        f"Completed {self._turn_actions} {noun}.",
                        title="Summary",
                        is_error=False,
                    )
            if self._state not in ("paused", "error"):
                self._set_state("done", "Done")
        else:
            err_tail = "\n".join(self._stderr_lines[-6:]).strip()
            if "unknown argument --events-json" in err_tail:
                err_tail = (
                    f"{err_tail}\n\n"
                    "This Freefall binary does not yet support --events-json / --confirm-stdin. "
                    "Rebuild the AppImage with the updated Linux client."
                )
            msg = err_tail or f"Exited with code {exit_code}."
            stale = exit_code == 3 or "another freefall is running" in msg.lower()
            self._log.write("process", f"Exited rc={exit_code} stale={stale}: {msg}")
            self._set_state("error", self._stderr_lines[-1] if self._stderr_lines else f"Exit {exit_code}")
            self._show_answer(msg, title="What happened", is_error=True, show_reset_brain=stale)

        self._update_mode_card()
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

        was_live = self._live_active
        self._live_gen += 1
        self._live_active = False
        self._live_queued_count = 0
        self._live_speech_active = False
        self._live_stt_inflight = 0
        self._live_turn_active = False
        self._clear_slow_connection()
        self._stop_live_idle_timer()
        self._live_mic.stop()
        if hasattr(self, "_global_hotkey"):
            self._global_hotkey.stop()
        if hasattr(self, "_sound_cues"):
            self._sound_cues.close()
        self._speaker.shutdown()
        self._hide_app_picker()

        proc = self._process
        if proc is None:
            return
        try:
            if proc.state() == QProcess.ProcessState.Running:
                self._write_stdin_json({"op": "quit" if was_live else "stop"})
                proc.waitForBytesWritten(250)
                proc.closeWriteChannel()
                if not proc.waitForFinished(1500):
                    proc.terminate()
                    if not proc.waitForFinished(2500):
                        proc.kill()
                        proc.waitForFinished(500)
        except RuntimeError:
            pass
        try:
            proc.deleteLater()
        except RuntimeError:
            pass
        self._process = None
        self._running = False

    def quit_app(self) -> None:
        self._log.write("shutdown", "Quitting Freefall GUI")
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


def _parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Freefall floating desktop GUI (Linux)")
    parser.add_argument("--wayland", action="store_true", help="Force native Wayland QPA instead of xcb")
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
            args.expanded
            or smoke_img_path
            or args.doctor
            or args.smoke_live_preview
            or args.smoke_doctor_sample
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
