"""Backend process management, JSONL event dispatch, logging, and brain recovery."""

from __future__ import annotations

import base64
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
import threading
import time
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from PySide6.QtCore import QProcess, QProcessEnvironment, QTimer

import config_store
import doctor_parser
import icons
import live_voice

_GUI_DIR = Path(__file__).resolve().parent

LOG_MAX_BYTES = 512 * 1024
TASK_TIMEOUT_SECONDS = 180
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
_PLAIN_CMD_RE = re.compile(r"^(\S+)\s+ok=(true|false)(?:\s+(.*))?$")


def _facade_attr(name: str, default: Any) -> Any:
    """Resolve patchable symbols through `freefall_gui` when imported as a module."""
    # why: tests patch `freefall_gui.<attr>`; resolving dynamically keeps patches effective across split modules.
    mod = sys.modules.get("freefall_gui")
    if mod is not None and hasattr(mod, name):
        return getattr(mod, name)
    return default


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
            pass  # why: the secrets file is missing or unreadable — environment variables are still collected below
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
                pass  # why: chmod on the log directory is best effort — the write below still proceeds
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
                    pass  # why: chmod on the log file is best effort — the write already completed
            except OSError:
                pass  # why: session logging must never break the GUI — the caller keeps running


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
    port_open_fn = _facade_attr("_is_tcp_port_open", _is_tcp_port_open)
    deadline = time.monotonic() + max(0.2, timeout_s)
    while time.monotonic() < deadline:
        if not port_open_fn(host, port, timeout_s=0.15):
            return True
        time.sleep(0.12)
    return not port_open_fn(host, port, timeout_s=0.15)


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
            pass  # why: the process already exited — there is nothing left to signal
    if signalled:
        notes.append(f"Sent SIGTERM to freefall-brain PID(s): {', '.join(map(str, signalled))}")

    if _wait_for_port_closed("127.0.0.1", 8765, timeout_s=2.8):
        return True, "; ".join(notes) or "Cleared stale brain."
    return False, (
        "Port 127.0.0.1:8765 is still busy. " + ("; ".join(notes) if notes else "No owned freefall-brain PID found.")
    )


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
        pass  # why: the stop file is a best-effort signal — the brain is stopped through the process bridge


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


class ProcessBridge:
    """Owns QProcess lifecycle, JSONL parsing/dispatch, and stale-brain recovery."""

    def __init__(self, window: Any) -> None:
        self._win = window

    def submit_prompt(self) -> None:
        win = self._win
        text = win.prompt_input.text().strip()
        if not text:
            win.prompt_input.setFocus()
            return

        if win._live_active:
            win.prompt_input.clear()
            win._dispatch_live_task(text, source="typed")
            return

        if win._resetting_brain:
            win._show_answer(
                "Resetting the background brain for updated settings. Please wait a moment and try again.",
                title="Resetting brain",
                is_error=False,
            )
            return

        if win._running or win._voice_transcribing:
            return
        if win._mode == "background" and not win.private_input.text().strip():
            win._show_answer(
                "Background mode needs a target app name in the Private app field.",
                title="Target app required",
                is_error=True,
            )
            win.private_input.setFocus()
            return
        ok, key_name = config_store.has_key_for_provider(win._active_provider())
        if not ok and key_name:
            win._refresh_key_banner()
            win.set_expanded(True)
            win.open_settings(focus_key=True, focus_key_env=key_name)
            return

        backend = _facade_attr("_find_freefall_backend", _find_freefall_backend)()
        if backend is None:
            win._set_state("error", "Freefall binary not found")
            win._show_answer(
                "Could not find Freefall-x86_64.AppImage or freefall-linux on PATH.\n"
                "Set FREEFALL_APPIMAGE or build the AppImage first.",
                title="Binary missing",
                is_error=True,
            )
            return

        program, prefix_args, _is_appimage = backend
        max_width = config_store.clamp_max_width(win._cfg.get("max_width", 1920))
        effective_mode = win._effective_run_mode()
        args = [
            *prefix_args,
            "--events-json",
            "--confirm-stdin",
            "--enable-draw",
            "--mode",
            effective_mode,
            "--text",
            text,
            "--seconds",
            str(TASK_TIMEOUT_SECONDS),
            "--max-width",
            str(max_width),
            "--mouse-speed",
            win._active_mouse_speed(),
        ]
        if win._active_wayland_physical_takeover():
            args.append("--evdev-takeover")
        if effective_mode == "drive":
            args.append("--drive-consent")
        if effective_mode == "background":
            args.extend(["--private", win.private_input.text().strip()])

        child_env = config_store.build_child_env(
            provider=win._active_provider(),
            decider=win._active_decider(),
            confirmations=win._active_confirmations(),
            confirm_close=win._active_confirm_close(),
            stt=win._active_stt(),
            stt_language=win._active_stt_language(),
            live_provider=win._active_live_provider(),
            pii_redaction=win._active_pii_redaction(),
            pii_redaction_model=win._active_pii_model(),
            pii_redaction_threshold=win._active_pii_threshold(),
            pii_redaction_padding=win._active_pii_padding(),
        )

        win._last_run_request = ("task", text)
        win._active_run_mode = effective_mode
        win._turn_actions = 0
        win._turn_said = False
        win._doctor_report = None
        win.doctor_summary_banner.setVisible(False)
        win._clear_timeline()
        win.answer_card.setVisible(False)
        win.retry_brain_btn.setVisible(False)
        win.consent_banner.setVisible(False)
        win.confirm_banner.setVisible(False)
        win._is_doctor = False
        if hasattr(win, "_overlay"):
            win._overlay.set_screen(win.screen())
            win._overlay.clear()
        win._set_state("connecting", "Starting...")
        if effective_mode == "drive":
            win.prompt_input.clearFocus()
            win.set_expanded(False)
            win.clearFocus()
        win._log.write(
            "run",
            f"Launch task (mode={win._mode}, effective_mode={effective_mode}, "
            f"provider={win._active_provider()}): {text}",
        )
        win._start_process(program, args, child_env)

    def run_doctor(self) -> None:
        win = self._win
        if win._live_active:
            win._show_answer(
                "End Live mode before running Check System.",
                title="Busy",
                is_error=False,
            )
            return
        if win._resetting_brain:
            win._show_answer(
                "Resetting the background brain. Please wait a moment before running Check System.",
                title="Resetting brain",
                is_error=False,
            )
            return
        if win._running:
            win._show_answer(
                "Wait for the current run to finish (or stop it) before running Check System.",
                title="Busy",
            )
            return
        backend = _facade_attr("_find_freefall_backend", _find_freefall_backend)()
        if backend is None:
            win._set_state("error", "Freefall binary not found")
            win._show_answer(
                "Could not find Freefall-x86_64.AppImage to run Check System.",
                title="Binary missing",
                is_error=True,
            )
            return
        program, _prefix_args, is_appimage = backend
        if not is_appimage:
            win._show_answer(
                "Check System runs via the bundled AppImage. Set FREEFALL_APPIMAGE to run it.",
                title="Doctor unavailable",
                is_error=True,
            )
            return
        child_env = config_store.build_child_env(
            provider=win._active_provider(),
            decider=win._active_decider(),
            confirmations=win._active_confirmations(),
            confirm_close=win._active_confirm_close(),
            stt=win._active_stt(),
            stt_language=win._active_stt_language(),
            live_provider=win._active_live_provider(),
            pii_redaction=win._active_pii_redaction(),
            pii_redaction_model=win._active_pii_model(),
            pii_redaction_threshold=win._active_pii_threshold(),
            pii_redaction_padding=win._active_pii_padding(),
        )
        win._doctor_raw_lines = []
        win._doctor_report = None
        win._doctor_show_optional = False
        win._clear_timeline()
        win.answer_card.setVisible(False)
        win.retry_brain_btn.setVisible(False)
        win.doctor_summary_icon.setPixmap(icons.ui_pixmap("doctor", icons.SKY, 15))
        win.doctor_summary_label.setText("Checking system...")
        win.doctor_optional_btn.setVisible(False)
        win.doctor_fix_label.setVisible(False)
        win.doctor_summary_banner.setVisible(True)
        win._is_doctor = True
        win._mode_card_dismissed = True
        win._update_mode_card()
        win.set_expanded(True)
        win._set_state("thinking", "Checking system...")
        win._log.write("doctor", "Started freefall doctor")
        win._start_process(program, ["doctor"], child_env)

    def start_process(self, program: str, args: list[str], env_map: dict[str, str]) -> None:
        win = self._win
        launch_args = list(args)
        if not win._is_doctor and "--events-json" in launch_args and "--enable-draw" not in launch_args:
            launch_args.append("--enable-draw")
        if hasattr(win, "_overlay"):
            win._overlay.set_screen(win.screen())
        win._stdout_buf = ""
        win._stderr_buf = ""
        win._stderr_lines = []
        proc = QProcess(win)
        proc.setProcessChannelMode(QProcess.ProcessChannelMode.SeparateChannels)
        qenv = QProcessEnvironment()
        for k, v in env_map.items():
            qenv.insert(k, v)
        proc.setProcessEnvironment(qenv)
        proc.readyReadStandardOutput.connect(win._on_stdout_ready)
        proc.readyReadStandardError.connect(win._on_stderr_ready)
        proc.finished.connect(win._on_process_finished)
        proc.errorOccurred.connect(win._on_process_error)
        win._process = proc
        win._running = True
        win._stop_requested = False
        win._refresh_status_display()
        proc.start(program, launch_args)

    def write_stdin_json(self, payload: dict[str, Any]) -> None:
        proc = self._win._process
        if proc is None:
            return
        try:
            if proc.state() != QProcess.ProcessState.Running:
                return
            data = (json.dumps(payload, separators=(",", ":")) + "\n").encode("utf-8")
            proc.write(data)
        except RuntimeError:
            pass  # why: the process was already deleted — the run is shutting down

    def terminate_if_current(self, proc: QProcess) -> None:
        try:
            if proc is self._win._process and proc.state() == QProcess.ProcessState.Running:
                proc.terminate()
        except RuntimeError:
            pass  # why: the process was already deleted — no termination is needed

    def stop_run(self) -> None:
        win = self._win
        if not win._running:
            return
        if win._live_active:
            win.stop_live_mode()
            return
        win._stop_requested = True
        win._write_stdin_json({"op": "stop"})
        if not win._is_doctor:
            _touch_stop_file()
        win._set_state("paused", "Stopping...")
        win._log.write("run", "Stop requested")
        proc = win._process
        if proc is not None:
            try:
                if proc.state() == QProcess.ProcessState.Running:
                    QTimer.singleShot(1800, lambda p=proc: self.terminate_if_current(p))
            except RuntimeError:
                pass  # why: the process was already deleted — no timer is scheduled

    def start_brain_reset(
        self,
        backend: tuple[str, list[str], bool] | None,
        *,
        purpose: str = "retry",
    ) -> bool:
        win = self._win
        if win._resetting_brain or win._running or win._live_active:
            return False
        win._resetting_brain = True
        win._brain_reset_purpose = purpose
        win.retry_brain_btn.setEnabled(False)
        if purpose == "retry":
            win.retry_brain_btn.setText("Resetting brain...")
            win._set_state("connecting", "Resetting stale brain...")
            win._log.write("recovery", "Starting safe stale-brain reset")
        else:
            win._set_state("connecting", "Resetting brain...")
            win._log.write("settings", "Starting background stale-brain reset for confirmation change")

        reset_fn = _facade_attr("_reset_stale_brain", _reset_stale_brain)

        def _worker() -> None:
            ok, msg = reset_fn(backend)
            try:
                win._stale_brain_done_sig.emit(ok, msg)
            except RuntimeError:
                pass  # why: the window was already deleted — the reset result cannot be delivered

        threading.Thread(target=_worker, name="freefall-reset-brain", daemon=True).start()
        return True

    def on_reset_brain_and_retry(self) -> None:
        backend = _facade_attr("_find_freefall_backend", _find_freefall_backend)()
        self.start_brain_reset(backend, purpose="retry")

    def on_stale_brain_reset_done(self, ok: bool, msg: str) -> None:
        win = self._win
        purpose = win._brain_reset_purpose
        win._resetting_brain = False
        win._brain_reset_purpose = "retry"
        win.retry_brain_btn.setText("Reset brain & Retry")
        win.retry_brain_btn.setEnabled(True)
        if purpose == "settings":
            win._log.write("settings", f"Confirmation change brain reset ok={ok}: {msg}")
            if not ok:
                win._set_state("idle", "External brain running")
                win._show_answer(
                    "Confirmation mode updated in settings, but an external brain is still "
                    "running on 127.0.0.1:8765. Restart the external brain so the new "
                    "confirmation setting takes effect.",
                    title="Restart brain to apply",
                    is_error=False,
                )
            else:
                win._set_state("idle", "Confirmation mode updated")
            return

        win._log.write("recovery", f"Reset finished ok={ok}: {msg}")
        if not ok:
            win._set_state("error", "Could not clear brain")
            win._show_answer(msg, title="Reset failed", is_error=True, show_reset_brain=True)
            return

        req = win._last_run_request
        win.retry_brain_btn.setVisible(False)
        win.answer_card.setVisible(False)
        if req is not None and req[0] == "live":
            win.start_live_mode()
        elif req is not None and req[0] == "task" and req[1]:
            win.prompt_input.setText(req[1])
            win.submit_prompt()
        else:
            win._set_state("idle", "Brain cleared")

    def on_stdout_ready(self) -> None:
        win = self._win
        proc = win._process
        if proc is None:
            return
        try:
            chunk = bytes(proc.readAllStandardOutput()).decode("utf-8", errors="replace")
        except RuntimeError:
            return
        win._stdout_buf += chunk
        while "\n" in win._stdout_buf:
            line, win._stdout_buf = win._stdout_buf.split("\n", 1)
            win._handle_stdout_line(line)

    def on_stderr_ready(self) -> None:
        win = self._win
        proc = win._process
        if proc is None:
            return
        try:
            chunk = bytes(proc.readAllStandardError()).decode("utf-8", errors="replace")
        except RuntimeError:
            return
        win._stderr_buf += chunk
        while "\n" in win._stderr_buf:
            line, win._stderr_buf = win._stderr_buf.split("\n", 1)
            cleaned = line.strip()
            if cleaned:
                win._log.write("stderr", cleaned)
                win._stderr_lines.append(cleaned)
                if len(win._stderr_lines) > 30:
                    win._stderr_lines.pop(0)

    def handle_stdout_line(self, line: str) -> None:
        win = self._win
        if win._is_doctor:
            win._doctor_raw_lines.append(line.rstrip("\r\n"))
            count = len(win._doctor_raw_lines)
            if count % 5 == 0 or count == 1:
                win.doctor_summary_label.setText(f"Checking system... ({count} lines)")
            return

        s = line.strip()
        if not s:
            return
        event = config_store.parse_event_line(s)
        if event is None:
            event = _parse_plain_line(s)
        if event is None:
            return
        win._dispatch_event(event)

    def dispatch_event(self, ev: dict[str, Any]) -> None:
        win = self._win
        kind = str(ev.get("event", ""))
        if kind in (
            "session.created",
            "live.ready",
            "live.state",
            "live.transcript",
            "live.activity",
            "task.queued",
            "task.steered",
            "hotkey.voice",
            "consent.required",
            "confirm.request",
            "command.result",
            "draw",
            "ink.draw",
            "say",
            "say.partial",
            "turn.done",
            "stopped",
            "error",
            "done",
        ):
            if kind == "command.result" and ev.get("line"):
                safe_ev = dict(ev)
                safe_ev["line"] = _redact_command_line(str(ev.get("line") or ""))
                win._log.write(f"event:{kind}", json.dumps(safe_ev, ensure_ascii=False))
            else:
                win._log.write(f"event:{kind}", json.dumps(ev, ensure_ascii=False))

        if kind in ("label", "label.updated", "computer.label.updated", "state"):
            raw = str(ev.get("label") or ev.get("state") or "")
            detail = str(ev.get("detail") or "")
            mapped = config_store.map_label_to_state(raw)
            if win._live_active and mapped in ("idle", "listening"):
                win._set_state("live", detail or win._live_phase_label())
            else:
                win._set_state(mapped, detail or None)
            return

        if kind in ("session", "session.created"):
            detail = str(ev.get("session") or ev.get("text") or "Connected")
            provider = str(ev.get("provider") or "").strip()
            timeline_text = f"{detail} ({config_store.short_model_name(provider)})" if provider else detail
            win._set_state(
                "live" if win._live_active else "thinking",
                config_store.short_model_name(provider) if provider else "Connected",
            )
            win._append_timeline("dot", icons.SKY, "session", timeline_text)
            return

        if kind == "live.ready":
            if win._live_active:
                win._live_backend_ready = True
                win._live_phase = "muted" if win._live_muted else "listening"
                win._live_subchip_text = "Mic muted" if win._live_muted else "Listening"
                win._clear_slow_connection()
                win._refresh_live_bar()
                win._set_state("live", "Listening (Live)")
                win._append_timeline("live", icons.LIVE, "live", "Ready — hands-free session active")
                if win._active_voice_engine() == "live_multimodal":
                    live_provider = win._active_live_provider()
                    win._write_stdin_json(
                        {
                            "op": "live.start",
                            "provider": live_provider,
                            "speak": bool(win._live_tts_enabled),
                        }
                    )
                    win._log.write(
                        "live", f"Sent live.start (provider={live_provider}, speak={bool(win._live_tts_enabled)})"
                    )
                if not win._live_mic.is_running:
                    lv_mod = _facade_attr("live_voice", live_voice)
                    capture_cmd = lv_mod.find_live_capture_cmd()
                    if capture_cmd is not None:
                        mic_ok = win._live_mic.start()
                        win._log.write("live", "mic started (fallback)" if mic_ok else "mic failed to start")
                pending = win._live_pending_tasks
                win._live_pending_tasks = []
                if len(pending) > 1:
                    win._live_queued_count = max(win._live_queued_count, len(pending) - 1)
                for p_text, p_source, p_queue in pending:
                    win._log.write("live", f"flushing buffered task ({p_source}): {p_text}")
                    win._dispatch_live_task(p_text, source=p_source, queue=p_queue, _allow_steer=False)
                win._sync_live_idle_timer(reset=True)
                win._refresh_live_bar()
            return

        if kind == "live.state":
            is_on = bool(ev.get("on"))
            provider = str(ev.get("provider") or "").strip()
            err = str(ev.get("error") or "").strip()
            if is_on:
                label = (
                    f"Live Multimodal ({config_store.short_model_name(provider)})" if provider else "Live Multimodal"
                )
                win._clear_slow_connection()
                if win._live_active:
                    win._live_subchip_text = label
                    win._refresh_live_bar()
                win._set_state("live", label)
                win._append_timeline("live", icons.LIVE, "live.state", f"Connected: {provider or 'live'}")
            else:
                if err:
                    win._set_state("error", err)
                    win._show_answer(err, title="Live session error", is_error=True)
                    win._append_timeline("x", icons.CUTAWAY, "live.state", err)
                if win._live_active:
                    win._restore_live_idle_phase()
                    win._sync_live_idle_timer(reset=True)
                    win._refresh_live_bar()
            return

        if kind == "live.transcript":
            role = str(ev.get("role") or "agent").strip().lower()
            text = str(ev.get("text") or "").strip()
            is_final = bool(ev.get("final", False))
            if text:
                prefix = "You" if role == "user" else "Freefall"
                win._live_last_transcript = f"{prefix}: {text}"
                win._refresh_live_bar()
                if is_final:
                    win._append_timeline(
                        "live" if role == "user" else "dot",
                        icons.LIVE if role == "user" else icons.SKY,
                        "you" if role == "user" else "say",
                        text,
                    )
                    if role == "agent":
                        win._show_answer(text, title="Answer", is_error=False)
                        if hasattr(win, "_overlay"):
                            win._overlay.apply_say_complete(text)
            return

        if kind == "live.activity":
            who = str(ev.get("who") or "").strip().lower()
            active = bool(ev.get("active", False))
            interrupted = bool(ev.get("interrupted", False))
            if who == "user" and active:
                win._voice.interrupt_voice_out()
            elif who == "agent":
                if interrupted:
                    win._voice.interrupt_voice_out()
                win._on_live_tts_state(active)
            return

        if kind == "voice.out":
            pcm_b64 = ev.get("pcm_b64")
            if isinstance(pcm_b64, str) and pcm_b64 and win._live_tts_enabled:
                try:
                    pcm_bytes = base64.b64decode(pcm_b64, validate=True)
                except (ValueError, TypeError):
                    pcm_bytes = b""
                if pcm_bytes:
                    sample_rate = int(ev.get("sample_rate") or 24000)
                    win._voice.play_voice_out(pcm_bytes, sample_rate=sample_rate)
            return

        if kind == "hotkey.voice":
            win._on_global_voice_hotkey()
            return

        if kind == "task.steered":
            raw_text = str(ev.get("text") or "").strip()
            raw_title = str(ev.get("title") or "").strip()
            title = raw_title or summarize_task_title(raw_text)
            win._live_turn_active = True
            win._live_task_title = title
            win._live_subchip_text = f"Steered: {title}" if title else "Steered"
            win._live_phase = "acting"
            win._mark_live_progress(win._live_subchip_text, restart_timer=win._live_active)
            if raw_text:
                win._append_timeline("live", icons.SKYDIVE_BLUE_HI, "steered", raw_text)
            win._refresh_live_bar()
            win._set_state("live", title or "Acting live...")
            return

        if kind == "task.queued":
            depth = max(1, int(ev.get("depth") or 1))
            preview = str(ev.get("text") or "").strip()
            win._live_queued_count = depth
            win._append_timeline("dot", icons.LIVE, "queued", f"Queued (#{depth}): {preview}")
            win._refresh_live_bar()
            return

        if kind == "consent.required":
            recipients = ev.get("recipients") or []
            if isinstance(recipients, list):
                rec_text = "\n".join(f"• {r}" for r in recipients) if recipients else str(ev.get("text") or "")
            else:
                rec_text = str(recipients)
            win.consent_recipients_label.setText(rec_text or "Check recipients before continuing.")
            win.consent_banner.setVisible(True)
            win._stop_live_idle_timer()
            win._refresh_subchip()
            win._play_sound_cue("confirm")
            win._set_state("waiting", "Consent required")
            win._focus_banner_soon(win.consent_banner)
            return

        if kind == "confirm.request":
            raw_cid = ev.get("confirm_id") or ev.get("id")
            win._pending_confirm_id = str(raw_cid) if raw_cid else None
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
            win._confirm_total = seconds
            win._confirm_deadline = time.monotonic() + seconds
            win.confirm_summary_label.setText(summary)
            win.confirm_reason_label.setText(reason)
            win.confirm_reason_label.setVisible(bool(reason))
            win.confirm_ring.set_progress(seconds, seconds)
            win.confirm_banner.setVisible(True)
            win._confirm_timer.start()
            win._stop_live_idle_timer()
            win._refresh_subchip()
            win._play_sound_cue("confirm")
            win._set_state("waiting", summary)
            win._focus_banner_soon(win.confirm_banner)
            return

        if kind == "draw":
            if hasattr(win, "_overlay"):
                win._overlay.apply_draw_event(ev)
            return

        if kind == "ink.draw":
            if hasattr(win, "_overlay"):
                win._overlay.apply_ink_event(ev)
            return

        if kind == "say.partial":
            if hasattr(win, "_overlay"):
                win._overlay.apply_say_partial(
                    str(ev.get("text") or ""),
                    withdrawn=bool(ev.get("withdrawn", False)),
                )
            return

        if kind == "say":
            text = str(ev.get("text") or ev.get("message") or "").strip()
            if hasattr(win, "_overlay"):
                win._overlay.apply_say_complete(text)
            if text:
                win._turn_said = True
                win._clear_slow_connection()
                win._show_answer(text, title="Answer", is_error=False)
                win._append_timeline("dot", icons.SKY, "say", text)
                if win._live_active:
                    win._live_last_transcript = f"Freefall: {text}"
                    win._refresh_live_bar()
                if win._tts_enabled and win._speaker.is_available():
                    win._speaker.speak(
                        text,
                        on_start=lambda: win._live_tts_state_sig.emit(True),
                        on_done=lambda: win._live_tts_state_sig.emit(False),
                    )
            return

        if kind == "command.result":
            win._turn_actions += 1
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
            win._mark_live_progress(f"{label}..." if ok else f"{label} failed", restart_timer=win._live_active)
            if verb or safe_line or observed:
                win._log.write(
                    "command",
                    f"{cmd_id} verb={verb or '-'} ok={ok} "
                    f"line={safe_line or '-'} observed={observed or '-'} error={err or '-'}",
                )
            win._append_timeline(
                "check" if ok else "x",
                icons.LANDED if ok else icons.CUTAWAY,
                label,
                " | ".join(summary_parts),
            )
            return

        if kind == "turn.done":
            had_queued = win._live_queued_count > 0
            win._live_queued_count = max(0, win._live_queued_count - 1)
            win._clear_slow_connection()
            ok = bool(ev.get("ok", True))
            err = str(ev.get("error") or "").strip()
            raw_actions = ev.get("actions")
            actions = int(raw_actions) if isinstance(raw_actions, int) else win._turn_actions
            noun = "action" if actions == 1 else "actions"
            if ok:
                summary = f"Turn complete ({actions} {noun})"
                win._append_timeline("check", icons.LANDED, "done", summary)
            else:
                summary = f"Turn ended: {err or 'cancelled'} ({actions} {noun})"
                win._append_timeline("alert", icons.HOLD, "turn", summary)
            if had_queued or win._live_queued_count > 0 or bool(win._live_pending_tasks):
                # why: backend immediately starts the next queued task after turn.done.
                win._live_turn_active = True
                if win._live_active:
                    if not win._live_tts_speaking:
                        win._live_phase = "acting"
                    win._stop_live_idle_timer()
                    win._refresh_live_bar()
                    win._set_state("live", win._live_phase_label())
                return
            win._live_turn_active = False
            win._live_task_title = ""
            if win._live_active:
                win._restore_live_idle_phase()
                win._sync_live_idle_timer(reset=True)
                win._refresh_live_bar()
                win._set_state(
                    "live",
                    "Listening (Live)" if win._live_phase == "listening" else win._live_phase_label(),
                )
            return

        if kind == "task.updated":
            state_raw = str(ev.get("state") or "")
            title = str(ev.get("title") or ev.get("detail") or "").strip()
            mapped = config_store.map_label_to_state(state_raw)
            if win._live_active and mapped in ("idle", "done"):
                win._set_state("live", title or "Listening (Live)")
            elif state_raw.lower() == "done":
                win._set_state("done", title or "Completed")
            elif state_raw.lower() == "stopped":
                win._set_state("paused", title or "Stopped")
            elif mapped != "idle":
                win._set_state(mapped, title or None)
            return

        if kind == "stopped":
            msg = str(ev.get("reason") or ev.get("text") or "Stopped")
            if hasattr(win, "_overlay"):
                win._overlay.clear()
            win._live_queued_count = 0
            win._live_turn_active = False
            win._live_task_title = ""
            win._clear_slow_connection()
            if win._live_active:
                win._restore_live_idle_phase()
                win._sync_live_idle_timer(reset=True)
                win._refresh_live_bar()
            win._set_state("live" if win._live_active else "paused", msg)
            win._append_timeline("alert", icons.HOLD, "stopped", msg)
            return

        if kind == "done":
            exit_code = ev.get("exit_code", 0)
            win._live_queued_count = 0
            win._live_turn_active = False
            win._live_task_title = ""
            win._clear_slow_connection()
            if win._live_active:
                win._restore_live_idle_phase()
                win._sync_live_idle_timer(reset=True)
                win._refresh_live_bar()
                win._set_state(
                    "live",
                    "Listening (Live)" if win._live_phase == "listening" else win._live_phase_label(),
                )
            elif exit_code == 0 and win._state not in ("paused", "error"):
                win._set_state("done", "Completed")
            return

        if kind == "error":
            msg = str(ev.get("message") or ev.get("error") or "Unknown error").strip()
            win._live_queued_count = 0
            win._live_turn_active = False
            win._live_task_title = ""
            win._clear_slow_connection()
            stale = "another freefall is running" in msg.lower()
            win._set_state("error", msg)
            win._show_answer(msg, title="What happened", is_error=True, show_reset_brain=stale)
            win._append_timeline("x", icons.CUTAWAY, "error", msg)
            if win._live_active:
                win._restore_live_idle_phase()
                win._sync_live_idle_timer(reset=True)
                win._refresh_live_bar()
            return

        if kind == "log":
            msg = str(ev.get("text") or "").strip()
            if msg:
                level = ev.get("level")
                win._append_timeline(
                    "check" if level == "ok" else "dot",
                    icons.LANDED if level == "ok" else icons.INK3,
                    "",
                    msg,
                )

    def on_process_error(self, error: QProcess.ProcessError) -> None:
        win = self._win
        if error == QProcess.ProcessError.FailedToStart:
            win._running = False
            win._process = None
            if win._live_active:
                win.stop_live_mode(close_process=False)
            win._log.write("process", "FailedToStart launching Freefall binary")
            win._set_state("error", "Failed to start")
            win._show_answer(
                "Could not launch the Freefall binary. Verify it is executable.",
                title="Launch failed",
                is_error=True,
            )

    def on_process_finished(self, exit_code: int, _exit_status: QProcess.ExitStatus) -> None:
        win = self._win
        win._pending_confirm_id = None
        if win._stdout_buf.strip():
            win._handle_stdout_line(win._stdout_buf)
            win._stdout_buf = ""
        if win._stderr_buf.strip():
            tail = win._stderr_buf.strip()
            win._log.write("stderr", tail)
            win._stderr_lines.append(tail)
            win._stderr_buf = ""

        win._confirm_timer.stop()
        win.confirm_banner.setVisible(False)
        win.consent_banner.setVisible(False)
        win._running = False
        win._process = None

        if win._live_active:
            win.stop_live_mode(close_process=False)

        if win._is_doctor:
            report = doctor_parser.parse_doctor_output(win._doctor_raw_lines, exit_code=exit_code)
            win._log.write(
                "doctor",
                f"Finished rc={exit_code} ok={report.ok_count} warn={report.warn_count} "
                f"fail={report.fail_count} optional={report.optional_count} passed={report.passed}",
            )
            win._render_doctor_report(report)
            if report.passed:
                win._set_state("done", report.summary)
            else:
                win._set_state("error", report.summary)
        elif exit_code == 0:
            if not win._turn_said and not win._answer_is_error and win._state not in ("paused", "error"):
                noun = "action" if win._turn_actions == 1 else "actions"
                if win._mode == "dry-run":
                    msg = (
                        f"Dry-run planned {win._turn_actions} {noun} — no clicks were posted."
                        if win._turn_actions > 0
                        else "Dry-run finished — no actions needed."
                    )
                    win._show_answer(msg, title="Dry-run summary", is_error=False)
                elif win._turn_actions > 0:
                    win._show_answer(
                        f"Completed {win._turn_actions} {noun}.",
                        title="Summary",
                        is_error=False,
                    )
            if win._state not in ("paused", "error"):
                win._set_state("done", "Done")
        else:
            err_tail = "\n".join(win._stderr_lines[-6:]).strip()
            if "unknown argument --events-json" in err_tail:
                err_tail = (
                    f"{err_tail}\n\n"
                    "This Freefall binary does not yet support --events-json / --confirm-stdin. "
                    "Rebuild the AppImage with the updated Linux client."
                )
            msg = err_tail or f"Exited with code {exit_code}."
            stale = exit_code == 3 or "another freefall is running" in msg.lower()
            win._log.write("process", f"Exited rc={exit_code} stale={stale}: {msg}")
            win._set_state("error", win._stderr_lines[-1] if win._stderr_lines else f"Exit {exit_code}")
            win._show_answer(msg, title="What happened", is_error=True, show_reset_brain=stale)

        win._update_mode_card()
        win._refresh_status_display()
        win._refit()

    def shutdown_process(self) -> None:
        win = self._win
        was_live = win._live_active
        win._voice.shutdown_voice()

        proc = win._process
        if proc is None:
            return
        try:
            if proc.state() == QProcess.ProcessState.Running:
                win._write_stdin_json({"op": "quit" if was_live else "stop"})
                proc.waitForBytesWritten(250)
                proc.closeWriteChannel()
                if not proc.waitForFinished(1500):
                    proc.terminate()
                    if not proc.waitForFinished(2500):
                        proc.kill()
                        proc.waitForFinished(500)
        except RuntimeError:
            pass  # why: the process was already deleted — the cleanup continues below
        try:
            proc.deleteLater()
        except RuntimeError:
            pass  # why: the process was already deleted — nothing is left to release
        win._process = None
        win._running = False
