"""Configuration, 0600 secrets storage, and event parsing for Freefall's Linux GUI.

Pure Python standard library module so helpers can be tested without a display.
Never prints, logs, or returns raw API key values in error messages or summaries.
"""

from __future__ import annotations

import json
import math
import os
import re
import stat
import tempfile
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping

DEFAULT_PROVIDER = "openrouter:deepseek/deepseek-v4.1-flash-1214"
DEFAULT_DECIDER = "jev:openrouter:typesafe/jev-1.16"
DEFAULT_CONFIRMATIONS = True
DEFAULT_CONFIRM_CLOSE = True
DEFAULT_STT = "openrouter:openai/whisper-large-v3-turbo"
DEFAULT_STT_LANGUAGE = ""
DEFAULT_VOICE_ENGINE = "byok_planner"
VOICE_ENGINE_CHOICES: tuple[str, ...] = ("byok_planner", "live_multimodal")
DEFAULT_LIVE_PROVIDER = "gemini-live:gemini-live-1"
LIVE_PROVIDER_PRESETS: tuple[str, ...] = (
    "gemini-live:gemini-live-1",
    "gemini-duplex:gemini-live-duplex-1",
    "openai-realtime:gpt-realtime",
    "gemini-live:gemini-4-live",
)
DEFAULT_VAD_BACKEND = "auto"
VAD_BACKEND_CHOICES: tuple[str, ...] = ("auto", "ten-vad", "energy")
DEFAULT_TTS = "piper"
DEFAULT_TTS_ENABLED = True
DEFAULT_TTS_RATE = 1.1
TTS_RATE_MIN = 0.6
TTS_RATE_MAX = 2.0
DEFAULT_SOUND_CUES_ENABLED = True
DEFAULT_GLOBAL_HOTKEY = "CTRL+space"
TTS_PRESETS: tuple[str, ...] = (
    "piper",
    "openai:gpt-4o-mini-tts",
    "openai:tts-1",
    "openai-compatible:kokoro",
    "espeak",
    "off",
)
DEFAULT_WINDOW_WIDTH = 0
DEFAULT_WINDOW_HEIGHT = 0
WINDOW_WIDTH_MIN = 360
WINDOW_WIDTH_MAX = 1600
WINDOW_HEIGHT_MIN = 280
WINDOW_HEIGHT_MAX = 1200
DEFAULT_MAX_WIDTH = 1920
DEFAULT_MOUSE_SPEED = "fast"
MOUSE_SPEED_CHOICES: tuple[str, ...] = ("fast", "balanced", "deliberate")
DEFAULT_REASONING_EFFORT = "low"
REASONING_EFFORT_CHOICES: tuple[str, ...] = ("off", "low", "medium")
DEFAULT_GROUNDING_MODE = "planner_direct"
GROUNDING_MODES: tuple[str, ...] = ("planner_direct", "local_pointer")
DEFAULT_LOCAL_GROUNDER_URL = "http://127.0.0.1:8089/v1/chat/completions"
DEFAULT_WAYLAND_PHYSICAL_TAKEOVER = False
DEFAULT_PII_REDACTION = "off"
DEFAULT_PII_MODEL = "rfdetr:v11"
DEFAULT_PII_THRESHOLD = 0.30
DEFAULT_PII_PADDING = 0
PII_PADDING_MAX = 256
PII_MODEL_FOLDER = "pii-image-redactor"
# Catalog entries match src/freefall/capture/pii_redactor.py (spec, label, filename, expected_size).
PII_MODEL_CHOICES: tuple[tuple[str, str, str, int], ...] = (
    ("rfdetr:v11", "Standard (~109 MB, fastest on CPU)", "rfdetr_v11.onnx", 113985527),
    ("rfdetr:v38", "Compact (~57 MB)", "rfdetr_v38.onnx", 59870201),
)
_PII_MODEL_BY_SPEC: dict[str, tuple[str, str, int]] = {
    spec: (label, filename, size) for spec, label, filename, size in PII_MODEL_CHOICES
}
MAX_WIDTH_MIN = 320
MAX_WIDTH_MAX = 7680
MAX_CONFIG_BYTES = 1024 * 1024
MAX_SECRETS_BYTES = 64 * 1024

SECRET_KEYS: tuple[str, ...] = (
    "OPENROUTER_API_KEY",
    "OPENAI_API_KEY",
    "ANTHROPIC_API_KEY",
    "GEMINI_API_KEY",
    "DEEPSEEK_API_KEY",
)

VENDOR_KEY_ENV: dict[str, str] = {
    "openrouter": "OPENROUTER_API_KEY",
    "openai": "OPENAI_API_KEY",
    "openai-realtime": "OPENAI_API_KEY",
    "realtime": "OPENAI_API_KEY",
    "anthropic": "ANTHROPIC_API_KEY",
    "gemini": "GEMINI_API_KEY",
    "gemini-live": "GEMINI_API_KEY",
    "gemini-duplex": "GEMINI_API_KEY",
    "deepseek": "DEEPSEEK_API_KEY",
}

SECRET_KEY_ENV_ALIASES: dict[str, tuple[str, ...]] = {
    "GEMINI_API_KEY": ("GOOGLE_API_KEY",),
}

LOCAL_OR_SCRIPTED_VENDORS = frozenset({"fake", "ollama", "lmstudio", "vllm"})

CANONICAL_STATES: tuple[str, ...] = (
    "idle",
    "connecting",
    "listening",
    "thinking",
    "working",
    "waiting",
    "paused",
    "done",
    "error",
)

STATE_DISPLAY_WORD: dict[str, str] = {
    "idle": "Ready",
    "connecting": "Connecting",
    "listening": "Listening",
    "thinking": "Thinking",
    "working": "Working",
    "waiting": "Waiting",
    "paused": "Paused",
    "done": "Done",
    "error": "Error",
}

_LABEL_TO_STATE: dict[str, str] = {
    "": "idle",
    "idle": "idle",
    "ready": "idle",
    "connecting": "connecting",
    "listening": "listening",
    "thinking": "thinking",
    "working": "working",
    "acting": "working",
    "paused": "paused",
    "waiting": "waiting",
    "waiting for you": "waiting",
    "confirming": "waiting",
    "done": "done",
    "completed": "done",
    "landed": "done",
    "error": "error",
    "failed": "error",
    "stopped": "paused",
    "unreachable": "error",
}

_SECTION_RE = re.compile(r"^\s*\[")
_TOP_KEY_RE = re.compile(r"^(\s*)([A-Za-z0-9_-]+)(\s*=\s*)(.*)$")
_ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


@dataclass(frozen=True)
class SecretStatus:
    """Safe, non-secret status summary for an API key environment variable."""

    key_name: str
    source: str  # "env" | "file" | "missing"
    is_set: bool
    masked: str


def default_config_dir() -> Path:
    xdg = os.environ.get("XDG_CONFIG_HOME")
    base = Path(xdg) if xdg else Path.home() / ".config"
    return base / "freefall"


def default_config_path() -> Path:
    return default_config_dir() / "config.toml"


def default_secrets_path() -> Path:
    return default_config_dir() / "secrets.env"


def _reject_symlink_path(path: Path, *, allow_missing: bool = True) -> os.stat_result | None:
    """Reject symlinks and non-regular files using lstat."""
    parent = path.parent
    try:
        pst = os.lstat(parent)
    except FileNotFoundError:
        pst = None
    if pst is not None:
        if stat.S_ISLNK(pst.st_mode):
            raise ValueError(f"Refusing symlink directory: {parent}")
        if not stat.S_ISDIR(pst.st_mode):
            raise ValueError(f"Config parent is not a directory: {parent}")
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        if allow_missing:
            return None
        raise
    if stat.S_ISLNK(st.st_mode):
        raise ValueError(f"Refusing symlink file: {path}")
    if not stat.S_ISREG(st.st_mode):
        raise ValueError(f"Refusing non-regular file: {path}")
    return st


def _ensure_private_dir(path: Path) -> None:
    """Ensure directory exists with 0700 permissions and is not a symlink."""
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        path.mkdir(parents=True, mode=0o700, exist_ok=True)
        os.chmod(path, 0o700)
        return
    if stat.S_ISLNK(st.st_mode):
        raise ValueError(f"Refusing symlink directory: {path}")
    if not stat.S_ISDIR(st.st_mode):
        raise ValueError(f"Config path is not a directory: {path}")
    os.chmod(path, 0o700)


def _atomic_write(path: Path, content: str, mode: int) -> None:
    """Write text atomically without following symlinks and enforce exact mode."""
    _ensure_private_dir(path.parent)
    _reject_symlink_path(path, allow_missing=True)
    data = content.encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        os.fchmod(fd, mode)
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
        os.chmod(path, mode)
    except BaseException:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass  # why: a failed temp cleanup must not hide the original write error
        raise


def _toml_string(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)


def _read_regular_text(path: Path, max_bytes: int) -> str | None:
    st = _reject_symlink_path(path, allow_missing=True)
    if st is None:
        return None
    if st.st_size > max_bytes:
        raise ValueError(f"Refusing file larger than {max_bytes} bytes: {path}")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags)
    try:
        with os.fdopen(fd, "rb") as handle:
            raw = handle.read(max_bytes + 1)
    except BaseException:
        raise
    if len(raw) > max_bytes:
        raise ValueError(f"Refusing file larger than {max_bytes} bytes: {path}")
    return raw.decode("utf-8-sig")


def clamp_max_width(value: Any) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return DEFAULT_MAX_WIDTH
    return max(MAX_WIDTH_MIN, min(MAX_WIDTH_MAX, parsed))


def clamp_tts_rate(value: Any) -> float:
    if isinstance(value, bool):
        return DEFAULT_TTS_RATE
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return DEFAULT_TTS_RATE
    if math.isnan(parsed):
        return DEFAULT_TTS_RATE
    return round(max(TTS_RATE_MIN, min(TTS_RATE_MAX, parsed)), 2)


def clamp_window_width(value: Any) -> int:
    if isinstance(value, bool):
        return DEFAULT_WINDOW_WIDTH
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return DEFAULT_WINDOW_WIDTH
    if parsed <= 0:
        return DEFAULT_WINDOW_WIDTH
    return max(WINDOW_WIDTH_MIN, min(WINDOW_WIDTH_MAX, parsed))


def clamp_window_height(value: Any) -> int:
    if isinstance(value, bool):
        return DEFAULT_WINDOW_HEIGHT
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return DEFAULT_WINDOW_HEIGHT
    if parsed <= 0:
        return DEFAULT_WINDOW_HEIGHT
    return max(WINDOW_HEIGHT_MIN, min(WINDOW_HEIGHT_MAX, parsed))


def _toml_float(value: float) -> str:
    text = f"{value:.2f}".rstrip("0")
    if text.endswith("."):
        text += "0"
    return text


def normalize_voice_engine(value: Any) -> str:
    if isinstance(value, str):
        cleaned = value.strip().lower()
        if cleaned in VOICE_ENGINE_CHOICES:
            return cleaned
    return DEFAULT_VOICE_ENGINE


def normalize_live_provider(value: Any) -> str:
    if isinstance(value, str) and value.strip():
        return value.strip()
    return DEFAULT_LIVE_PROVIDER


def normalize_vad_backend(value: Any) -> str:
    if isinstance(value, str):
        cleaned = value.strip().lower()
        if cleaned in VAD_BACKEND_CHOICES:
            return cleaned
    return DEFAULT_VAD_BACKEND


def normalize_mouse_speed(value: Any) -> str:
    if isinstance(value, str):
        cleaned = value.strip().lower()
        if cleaned in MOUSE_SPEED_CHOICES:
            return cleaned
    return DEFAULT_MOUSE_SPEED


def normalize_reasoning_effort(value: Any) -> str:
    if isinstance(value, str):
        cleaned = value.strip().lower()
        if cleaned in REASONING_EFFORT_CHOICES:
            return cleaned
    return DEFAULT_REASONING_EFFORT


def normalize_grounding_mode(value: Any) -> str:
    if isinstance(value, str):
        cleaned = value.strip().lower()
        if cleaned in GROUNDING_MODES:
            return cleaned
    return DEFAULT_GROUNDING_MODE


def normalize_wayland_physical_takeover(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    return DEFAULT_WAYLAND_PHYSICAL_TAKEOVER


def normalize_pii_redaction(value: Any) -> str:
    if isinstance(value, bool):
        return "on" if value else "off"
    if isinstance(value, str) and value.strip().lower() in {"on", "true", "yes", "1"}:
        return "on"
    return "off"


def clamp_pii_threshold(value: Any) -> float:
    if isinstance(value, bool):
        return DEFAULT_PII_THRESHOLD
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return DEFAULT_PII_THRESHOLD
    if not math.isfinite(parsed) or parsed <= 0.0:
        return DEFAULT_PII_THRESHOLD
    return min(1.0, parsed)


def clamp_pii_padding(value: Any) -> int:
    if isinstance(value, bool):
        return DEFAULT_PII_PADDING
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return DEFAULT_PII_PADDING
    return max(0, min(PII_PADDING_MAX, parsed))


def default_models_dir() -> Path:
    env_dir = os.environ.get("FREEFALL_MODELS_DIR", "").strip()
    if env_dir:
        return Path(env_dir).expanduser()
    return Path.home() / ".freefall" / "models"


def pii_model_installed(spec: str, models_dir: Path | None = None) -> bool:
    """Return True if the specified catalog or local ONNX PII model file is ready."""
    cleaned = (spec or "").strip()
    if not cleaned:
        return False
    entry = _PII_MODEL_BY_SPEC.get(cleaned)
    if entry is not None:
        _, filename, expected_size = entry
        root = models_dir if models_dir is not None else default_models_dir()
        target = root / PII_MODEL_FOLDER / filename
    else:
        target = Path(cleaned).expanduser()
    try:
        st = os.lstat(target)
    except OSError:
        return False
    if not stat.S_ISREG(st.st_mode):
        return False
    if entry is not None:
        return st.st_size == expected_size
    return st.st_size > 0


def parse_pii_model_status(stdout: str) -> tuple[bool, dict[str, str]]:
    """Parse `freefall pii-model status` output into (needs_runtime, {spec: state})."""
    needs_runtime = False
    models: dict[str, str] = {}
    for raw_line in (stdout or "").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line == "needs-runtime":
            needs_runtime = True
            continue
        parts = line.split()
        if len(parts) == 2 and parts[1] in ("ready", "missing"):
            models[parts[0]] = parts[1]
    return needs_runtime, models


def read_config(path: Path | None = None) -> dict[str, Any]:
    """Read simple top-level keys from config.toml with defaults."""
    target = path if path is not None else default_config_path()
    result: dict[str, Any] = {
        "provider": DEFAULT_PROVIDER,
        "decider": DEFAULT_DECIDER,
        "reasoning_effort": DEFAULT_REASONING_EFFORT,
        "grounding_mode": DEFAULT_GROUNDING_MODE,
        "confirmations": DEFAULT_CONFIRMATIONS,
        "confirm_close": DEFAULT_CONFIRM_CLOSE,
        "max_width": DEFAULT_MAX_WIDTH,
        "mouse_speed": DEFAULT_MOUSE_SPEED,
        "wayland_physical_takeover": DEFAULT_WAYLAND_PHYSICAL_TAKEOVER,
        "stt": DEFAULT_STT,
        "stt_language": DEFAULT_STT_LANGUAGE,
        "voice_engine": DEFAULT_VOICE_ENGINE,
        "live_provider": DEFAULT_LIVE_PROVIDER,
        "vad_backend": DEFAULT_VAD_BACKEND,
        "tts": DEFAULT_TTS,
        "tts_enabled": DEFAULT_TTS_ENABLED,
        "tts_rate": DEFAULT_TTS_RATE,
        "window_width": DEFAULT_WINDOW_WIDTH,
        "window_height": DEFAULT_WINDOW_HEIGHT,
        "sound_cues_enabled": DEFAULT_SOUND_CUES_ENABLED,
        "global_hotkey": DEFAULT_GLOBAL_HOTKEY,
        "pii_redaction": DEFAULT_PII_REDACTION,
        "pii_redaction_model": DEFAULT_PII_MODEL,
        "pii_redaction_threshold": DEFAULT_PII_THRESHOLD,
        "pii_redaction_padding": DEFAULT_PII_PADDING,
    }
    text = _read_regular_text(target, MAX_CONFIG_BYTES)
    if text is None:
        return result
    data = tomllib.loads(text)
    if isinstance(data.get("provider"), str) and data["provider"].strip():
        result["provider"] = data["provider"].strip()
    if isinstance(data.get("decider"), str) and data["decider"].strip():
        result["decider"] = data["decider"].strip()
    if "reasoning_effort" in data:
        result["reasoning_effort"] = normalize_reasoning_effort(data["reasoning_effort"])
    if "grounding_mode" in data:
        result["grounding_mode"] = normalize_grounding_mode(data["grounding_mode"])
    if isinstance(data.get("confirmations"), bool):
        result["confirmations"] = data["confirmations"]
    if isinstance(data.get("confirm_close"), bool):
        result["confirm_close"] = data["confirm_close"]
    if "max_width" in data:
        result["max_width"] = clamp_max_width(data["max_width"])
    if "mouse_speed" in data:
        result["mouse_speed"] = normalize_mouse_speed(data["mouse_speed"])
    if isinstance(data.get("wayland_physical_takeover"), bool):
        result["wayland_physical_takeover"] = data["wayland_physical_takeover"]
    if isinstance(data.get("stt"), str) and data["stt"].strip():
        result["stt"] = data["stt"].strip()
    if isinstance(data.get("stt_language"), str):
        result["stt_language"] = data["stt_language"].strip()
    if "voice_engine" in data:
        result["voice_engine"] = normalize_voice_engine(data["voice_engine"])
    if "live_provider" in data:
        result["live_provider"] = normalize_live_provider(data["live_provider"])
    if "vad_backend" in data:
        result["vad_backend"] = normalize_vad_backend(data["vad_backend"])
    if isinstance(data.get("tts"), str) and data["tts"].strip():
        result["tts"] = data["tts"].strip()
    if isinstance(data.get("tts_enabled"), bool):
        result["tts_enabled"] = data["tts_enabled"]
    if "tts_rate" in data:
        result["tts_rate"] = clamp_tts_rate(data["tts_rate"])
    if "window_width" in data:
        result["window_width"] = clamp_window_width(data["window_width"])
    if "window_height" in data:
        result["window_height"] = clamp_window_height(data["window_height"])
    if isinstance(data.get("sound_cues_enabled"), bool):
        result["sound_cues_enabled"] = data["sound_cues_enabled"]
    if isinstance(data.get("global_hotkey"), str) and data["global_hotkey"].strip():
        result["global_hotkey"] = data["global_hotkey"].strip()
    if "pii_redaction" in data:
        result["pii_redaction"] = normalize_pii_redaction(data["pii_redaction"])
    if isinstance(data.get("pii_redaction_model"), str) and data["pii_redaction_model"].strip():
        result["pii_redaction_model"] = data["pii_redaction_model"].strip()
    if "pii_redaction_threshold" in data:
        result["pii_redaction_threshold"] = clamp_pii_threshold(data["pii_redaction_threshold"])
    if "pii_redaction_padding" in data:
        result["pii_redaction_padding"] = clamp_pii_padding(data["pii_redaction_padding"])
    return result


def write_config(
    provider: str,
    decider: str,
    max_width: int,
    path: Path | None = None,
    *,
    confirmations: bool | None = None,
    confirm_close: bool | None = None,
    reasoning_effort: str | None = None,
    grounding_mode: str | None = None,
    stt: str | None = None,
    stt_language: str | None = None,
    voice_engine: str | None = None,
    live_provider: str | None = None,
    vad_backend: str | None = None,
    mouse_speed: str | None = None,
    wayland_physical_takeover: bool | None = None,
    tts: str | None = None,
    tts_enabled: bool | None = None,
    tts_rate: float | None = None,
    window_width: int | None = None,
    window_height: int | None = None,
    sound_cues_enabled: bool | None = None,
    global_hotkey: str | None = None,
    pii_redaction: str | None = None,
    pii_redaction_model: str | None = None,
    pii_redaction_threshold: float | None = None,
    pii_redaction_padding: int | None = None,
) -> Path:
    """Update top-level config keys, preserving comments, unknown keys, and sections."""
    target = path if path is not None else default_config_path()
    updates = {
        "provider": _toml_string(provider.strip() or DEFAULT_PROVIDER),
        "decider": _toml_string(decider.strip() or DEFAULT_DECIDER),
        "max_width": str(clamp_max_width(max_width)),
    }
    if confirmations is not None:
        updates["confirmations"] = "true" if bool(confirmations) else "false"
    if confirm_close is not None:
        updates["confirm_close"] = "true" if bool(confirm_close) else "false"
    if reasoning_effort is not None:
        updates["reasoning_effort"] = _toml_string(normalize_reasoning_effort(reasoning_effort))
    if grounding_mode is not None:
        updates["grounding_mode"] = _toml_string(normalize_grounding_mode(grounding_mode))
    if stt is not None:
        updates["stt"] = _toml_string(stt.strip() or "off")
    if stt_language is not None:
        updates["stt_language"] = _toml_string(stt_language.strip())
    if voice_engine is not None:
        updates["voice_engine"] = _toml_string(normalize_voice_engine(voice_engine))
    if live_provider is not None:
        updates["live_provider"] = _toml_string(normalize_live_provider(live_provider))
    if vad_backend is not None:
        updates["vad_backend"] = _toml_string(normalize_vad_backend(vad_backend))
    if mouse_speed is not None:
        updates["mouse_speed"] = _toml_string(normalize_mouse_speed(mouse_speed))
    if wayland_physical_takeover is not None:
        updates["wayland_physical_takeover"] = "true" if bool(wayland_physical_takeover) else "false"
    if tts is not None:
        updates["tts"] = _toml_string(tts.strip() or DEFAULT_TTS)
    if tts_enabled is not None:
        updates["tts_enabled"] = "true" if bool(tts_enabled) else "false"
    if tts_rate is not None:
        updates["tts_rate"] = _toml_float(clamp_tts_rate(tts_rate))
    if window_width is not None:
        updates["window_width"] = str(clamp_window_width(window_width))
    if window_height is not None:
        updates["window_height"] = str(clamp_window_height(window_height))
    if sound_cues_enabled is not None:
        updates["sound_cues_enabled"] = "true" if bool(sound_cues_enabled) else "false"
    if global_hotkey is not None:
        updates["global_hotkey"] = _toml_string(global_hotkey.strip() or DEFAULT_GLOBAL_HOTKEY)
    if pii_redaction is not None:
        updates["pii_redaction"] = _toml_string(normalize_pii_redaction(pii_redaction))
    if pii_redaction_model is not None:
        updates["pii_redaction_model"] = _toml_string(pii_redaction_model.strip() or DEFAULT_PII_MODEL)
    if pii_redaction_threshold is not None:
        updates["pii_redaction_threshold"] = f"{clamp_pii_threshold(pii_redaction_threshold):.2f}"
    if pii_redaction_padding is not None:
        updates["pii_redaction_padding"] = str(clamp_pii_padding(pii_redaction_padding))
    existing = _read_regular_text(target, MAX_CONFIG_BYTES)
    if existing is None:
        lines = [f"{key} = {value}" for key, value in updates.items()]
        _atomic_write(target, "\n".join(lines) + "\n", 0o600)
        return target

    raw_lines = existing.splitlines()
    out_lines: list[str] = []
    seen: set[str] = set()
    in_section = False
    first_section_idx: int | None = None

    for line in raw_lines:
        if not in_section and _SECTION_RE.match(line):
            in_section = True
            first_section_idx = len(out_lines)
        if not in_section:
            match = _TOP_KEY_RE.match(line)
            if match and match.group(2) in updates:
                indent, key, sep, rest = match.groups()
                # Preserve trailing inline comment if present outside quotes.
                comment = _split_inline_comment(rest)
                suffix = f" {comment}" if comment else ""
                out_lines.append(f"{indent}{key}{sep}{updates[key]}{suffix}")
                seen.add(key)
                continue
        out_lines.append(line)

    missing_lines = [f"{k} = {v}" for k, v in updates.items() if k not in seen]
    if missing_lines:
        if first_section_idx is not None:
            # Keep a blank separator before the first [section].
            insert_at = first_section_idx
            if insert_at > 0 and out_lines[insert_at - 1].strip() == "":
                insert_at -= 1
            block = missing_lines
            if insert_at == first_section_idx and out_lines[insert_at].strip().startswith("["):
                block = [*missing_lines, ""]
            out_lines[insert_at:insert_at] = block
        else:
            out_lines.extend(missing_lines)

    rendered = "\n".join(out_lines)
    if rendered and not rendered.endswith("\n"):
        rendered += "\n"
    # Validate output parses cleanly as TOML before touching disk.
    tomllib.loads(rendered)
    _atomic_write(target, rendered, 0o600)
    return target


def _split_inline_comment(raw_value: str) -> str:
    """Return trailing '# ...' comment if it sits outside quotes, else ''."""
    in_quote: str | None = None
    escaped = False
    for idx, ch in enumerate(raw_value):
        if in_quote:
            if escaped:
                escaped = False
            elif ch == "\\" and in_quote == '"':
                escaped = True
            elif ch == in_quote:
                in_quote = None
        else:
            if ch in ('"', "'"):
                in_quote = ch
            elif ch == "#":
                return raw_value[idx:].rstrip()
    return ""


def _parse_env_value(raw: str) -> str:
    value = raw.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in ('"', "'"):
        inner = value[1:-1]
        if value[0] == '"':
            inner = inner.replace('\\"', '"').replace("\\\\", "\\")
        return inner
    return value


def _format_env_value(value: str) -> str:
    if any(ch in value for ch in (" ", "\t", "#", '"', "'", "\\")):
        escaped = value.replace("\\", "\\\\").replace('"', '\\"')
        return f'"{escaped}"'
    return value


def read_secrets(path: Path | None = None) -> dict[str, str]:
    """Read KEY=VALUE entries from secrets.env, rejecting symlinks."""
    target = path if path is not None else default_secrets_path()
    text = _read_regular_text(target, MAX_SECRETS_BYTES)
    if text is None:
        return {}
    secrets: dict[str, str] = {}
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export ") :].strip()
        key, sep, value = line.partition("=")
        if not sep:
            continue
        key = key.strip()
        if not _ENV_KEY_RE.match(key):
            continue
        parsed = _parse_env_value(value)
        if parsed:
            secrets[key] = parsed
    return secrets


def write_secrets(updates: Mapping[str, str | None], path: Path | None = None) -> Path:
    """Update secrets.env atomically with mode 0600 inside a 0700 directory.

    Passing None or an empty string for a key removes it from the file.
    Rejects newlines inside values to keep the file strictly line-based.
    """
    target = path if path is not None else default_secrets_path()
    current = read_secrets(target)
    for key, value in updates.items():
        if not _ENV_KEY_RE.match(key):
            raise ValueError(f"Invalid environment variable name: {key}")
        if value is None or value == "":
            current.pop(key, None)
        else:
            if "\n" in value or "\r" in value:
                raise ValueError(f"Secret value for {key} cannot contain newlines")
            current[key] = value
    lines = [f"{key}={_format_env_value(val)}" for key, val in current.items()]
    content = ("\n".join(lines) + "\n") if lines else ""
    _atomic_write(target, content, 0o600)
    return target


def mask_secret(value: str) -> str:
    """Return a masked preview revealing at most the last 4 characters."""
    if not value:
        return ""
    if len(value) <= 4:
        return "••••"
    return f"…{value[-4:]}"


def secret_status(
    key_name: str,
    *,
    secrets_path: Path | None = None,
    environ: Mapping[str, str] | None = None,
) -> SecretStatus:
    """Describe whether a key is set (env or file) without exposing its value."""
    env = os.environ if environ is None else environ
    env_val = env.get(key_name, "").strip()
    if env_val:
        return SecretStatus(key_name=key_name, source="env", is_set=True, masked=mask_secret(env_val))
    try:
        file_val = read_secrets(secrets_path).get(key_name, "").strip()
    except (OSError, ValueError):
        file_val = ""
    if file_val:
        return SecretStatus(key_name=key_name, source="file", is_set=True, masked=mask_secret(file_val))
    for alias in SECRET_KEY_ENV_ALIASES.get(key_name, ()):
        alias_val = env.get(alias, "").strip()
        if alias_val:
            return SecretStatus(key_name=key_name, source="env", is_set=True, masked=mask_secret(alias_val))
    return SecretStatus(key_name=key_name, source="missing", is_set=False, masked="")


def provider_vendor(provider: str) -> str:
    vendor, _, _ = (provider or "").partition(":")
    return vendor.strip().lower()


def provider_needs_key(provider: str) -> str | None:
    """Return the required API key env var for a provider, or None if keyless."""
    vendor = provider_vendor(provider)
    if not vendor or vendor in LOCAL_OR_SCRIPTED_VENDORS:
        return None
    return VENDOR_KEY_ENV.get(vendor)


def has_key_for_provider(
    provider: str,
    *,
    secrets_path: Path | None = None,
    environ: Mapping[str, str] | None = None,
) -> tuple[bool, str | None]:
    """Return (available, required_env_name)."""
    key_name = provider_needs_key(provider)
    if key_name is None:
        return True, None
    status = secret_status(key_name, secrets_path=secrets_path, environ=environ)
    return status.is_set, key_name


def build_child_env(
    base_env: Mapping[str, str] | None = None,
    *,
    config_path: Path | None = None,
    secrets_path: Path | None = None,
    provider: str | None = None,
    decider: str | None = None,
    reasoning_effort: str | None = None,
    grounding_mode: str | None = None,
    confirmations: bool | None = None,
    confirm_close: bool | None = None,
    stt: str | None = None,
    stt_language: str | None = None,
    live_provider: str | None = None,
    pii_redaction: str | None = None,
    pii_redaction_model: str | None = None,
    pii_redaction_threshold: float | str | None = None,
    pii_redaction_padding: int | str | None = None,
) -> dict[str, str]:
    """Build environment for the Freefall child process.

    Merges secrets.env without overwriting explicit non-empty env vars, and
    propagates FREEFALL_PROVIDER, FREEFALL_DECIDER, FREEFALL_CONFIRMATIONS,
    FREEFALL_CONFIRM_CLOSE, FREEFALL_STT, FREEFALL_STT_LANGUAGE, and
    FREEFALL_PII_REDACTION* in memory (never on argv).
    """
    env = dict(os.environ if base_env is None else base_env)
    try:
        secrets = read_secrets(secrets_path)
    except (OSError, ValueError):
        secrets = {}
    for key, value in secrets.items():
        if not env.get(key, "").strip():
            env[key] = value
    try:
        cfg = read_config(config_path)
    except (OSError, ValueError):
        cfg = {
            "provider": DEFAULT_PROVIDER,
            "decider": DEFAULT_DECIDER,
            "reasoning_effort": DEFAULT_REASONING_EFFORT,
            "grounding_mode": DEFAULT_GROUNDING_MODE,
            "confirmations": DEFAULT_CONFIRMATIONS,
            "confirm_close": DEFAULT_CONFIRM_CLOSE,
            "max_width": DEFAULT_MAX_WIDTH,
            "mouse_speed": DEFAULT_MOUSE_SPEED,
            "wayland_physical_takeover": DEFAULT_WAYLAND_PHYSICAL_TAKEOVER,
            "stt": DEFAULT_STT,
            "stt_language": DEFAULT_STT_LANGUAGE,
            "voice_engine": DEFAULT_VOICE_ENGINE,
            "live_provider": DEFAULT_LIVE_PROVIDER,
            "pii_redaction": DEFAULT_PII_REDACTION,
            "pii_redaction_model": DEFAULT_PII_MODEL,
            "pii_redaction_threshold": DEFAULT_PII_THRESHOLD,
            "pii_redaction_padding": DEFAULT_PII_PADDING,
        }
    if provider is not None:
        env["FREEFALL_PROVIDER"] = provider
    elif not env.get("FREEFALL_PROVIDER", "").strip():
        env["FREEFALL_PROVIDER"] = str(cfg["provider"])
    if decider is not None:
        env["FREEFALL_DECIDER"] = decider
    elif not env.get("FREEFALL_DECIDER", "").strip():
        env["FREEFALL_DECIDER"] = str(cfg["decider"])
    if reasoning_effort is not None:
        env["FREEFALL_REASONING_EFFORT"] = normalize_reasoning_effort(reasoning_effort)
    elif not env.get("FREEFALL_REASONING_EFFORT", "").strip():
        env["FREEFALL_REASONING_EFFORT"] = normalize_reasoning_effort(cfg.get("reasoning_effort"))
    if grounding_mode is not None:
        env["FREEFALL_GROUNDING_MODE"] = normalize_grounding_mode(grounding_mode)
    elif not env.get("FREEFALL_GROUNDING_MODE", "").strip():
        env["FREEFALL_GROUNDING_MODE"] = normalize_grounding_mode(cfg.get("grounding_mode"))
    if confirmations is not None:
        env["FREEFALL_CONFIRMATIONS"] = "true" if bool(confirmations) else "false"
    elif not env.get("FREEFALL_CONFIRMATIONS", "").strip():
        conf_val = cfg.get("confirmations", DEFAULT_CONFIRMATIONS)
        env["FREEFALL_CONFIRMATIONS"] = (
            "true" if (conf_val if isinstance(conf_val, bool) else DEFAULT_CONFIRMATIONS) else "false"
        )
    if confirm_close is not None:
        env["FREEFALL_CONFIRM_CLOSE"] = "true" if bool(confirm_close) else "false"
    elif not env.get("FREEFALL_CONFIRM_CLOSE", "").strip():
        close_val = cfg.get("confirm_close", DEFAULT_CONFIRM_CLOSE)
        env["FREEFALL_CONFIRM_CLOSE"] = (
            "true" if (close_val if isinstance(close_val, bool) else DEFAULT_CONFIRM_CLOSE) else "false"
        )
    eff_stt = stt if stt is not None else env.get("FREEFALL_STT") or str(cfg.get("stt") or "")
    if eff_stt.strip():
        env["FREEFALL_STT"] = eff_stt.strip()
    if stt_language is not None:
        if stt_language.strip():
            env["FREEFALL_STT_LANGUAGE"] = stt_language.strip()
        else:
            env.pop("FREEFALL_STT_LANGUAGE", None)
    else:
        eff_lang = env.get("FREEFALL_STT_LANGUAGE") or str(cfg.get("stt_language") or "")
        if eff_lang.strip():
            env["FREEFALL_STT_LANGUAGE"] = eff_lang.strip()
    eff_live = (
        live_provider
        if live_provider is not None
        else env.get("FREEFALL_LIVE_PROVIDER") or str(cfg.get("live_provider") or DEFAULT_LIVE_PROVIDER)
    )
    if eff_live.strip():
        env["FREEFALL_LIVE_PROVIDER"] = eff_live.strip()
    if pii_redaction is not None:
        env["FREEFALL_PII_REDACTION"] = normalize_pii_redaction(pii_redaction)
    elif not env.get("FREEFALL_PII_REDACTION", "").strip():
        env["FREEFALL_PII_REDACTION"] = normalize_pii_redaction(cfg.get("pii_redaction"))
    if pii_redaction_model is not None:
        env["FREEFALL_PII_REDACTION_MODEL"] = pii_redaction_model.strip() or DEFAULT_PII_MODEL
    elif not env.get("FREEFALL_PII_REDACTION_MODEL", "").strip():
        env["FREEFALL_PII_REDACTION_MODEL"] = str(cfg.get("pii_redaction_model") or DEFAULT_PII_MODEL).strip()
    if pii_redaction_threshold is not None:
        env["FREEFALL_PII_REDACTION_THRESHOLD"] = f"{clamp_pii_threshold(pii_redaction_threshold):.2f}"
    elif not env.get("FREEFALL_PII_REDACTION_THRESHOLD", "").strip():
        env["FREEFALL_PII_REDACTION_THRESHOLD"] = f"{clamp_pii_threshold(cfg.get('pii_redaction_threshold')):.2f}"
    if pii_redaction_padding is not None:
        env["FREEFALL_PII_REDACTION_PADDING"] = str(clamp_pii_padding(pii_redaction_padding))
    elif not env.get("FREEFALL_PII_REDACTION_PADDING", "").strip():
        env["FREEFALL_PII_REDACTION_PADDING"] = str(clamp_pii_padding(cfg.get("pii_redaction_padding")))
    return env


def map_label_to_state(label: str) -> str:
    """Map a protocol/UI label string to a canonical Buddy state key."""
    if not isinstance(label, str):
        return "idle"
    key = " ".join(label.strip().lower().split())
    return _LABEL_TO_STATE.get(key, "idle")


def parse_event_line(line: str) -> dict[str, Any] | None:
    """Parse one JSONL event line from `freefall-linux --events-json`.

    Returns a dict guaranteed to have a non-empty string `"event"` key, or None
    for blank/malformed/non-event lines.
    """
    if not isinstance(line, str):
        return None
    stripped = line.strip()
    if not stripped or not stripped.startswith("{"):
        return None
    try:
        payload = json.loads(stripped)
    except json.JSONDecodeError:
        return None
    if not isinstance(payload, dict):
        return None
    event_name = payload.get("event")
    if not isinstance(event_name, str) or not event_name.strip():
        return None
    normalized = dict(payload)
    normalized["event"] = event_name.strip()
    return normalized


def short_model_name(provider: str) -> str:
    """Return a compact display name for a provider:model spec."""
    raw = (provider or "").strip()
    if not raw:
        return "default"
    vendor, sep, model = raw.partition(":")
    if not sep:
        return vendor
    if vendor.lower() == "fake":
        return "Demo (fake)"
    tail = model.rsplit("/", 1)[-1]
    # Strip trailing YYYYMMDD / 4-digit build tag for compact pill display.
    tail = re.sub(r"-\d{4,}$", "", tail)
    return tail or vendor
