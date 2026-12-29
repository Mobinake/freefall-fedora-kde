"""Ultra-fast local warm Piper TTS and optional cheap cloud/HTTP TTS engine.

Pure Python standard library module (no numpy, no PySide6 in the GUI process).
The warm local Piper worker runs inside the host Piper venv Python (with
sanitized environment variables so AppImage paths never break host imports)
and communicates over a minimal length-prefixed PCM16 binary protocol:

  Request (stdin, JSON line):  {"text": "...", "length_scale": 0.91}
  Response (stdout, repeated): [4-byte uint32 BE length][raw s16le PCM bytes]
  End-of-utterance sentinel:   [4-byte uint32 BE zero]
"""

from __future__ import annotations

import http.client
import json
import math
import os
import re
import shutil
import ssl
import struct
import subprocess
import threading
import urllib.parse
from collections.abc import Callable, Iterator, Mapping
from pathlib import Path
from typing import Any

DEFAULT_TTS = "piper"
DEFAULT_TTS_RATE = 1.1
TTS_RATE_MIN = 0.6
TTS_RATE_MAX = 2.0
TTS_PRESETS: tuple[str, ...] = (
    "piper",
    "openai:gpt-4o-mini-tts",
    "openai:tts-1",
    "openai-compatible:kokoro",
    "espeak",
    "off",
)

_DEFAULT_PIPER_SAMPLE_RATE = 22050
_CLOUD_PCM_SAMPLE_RATE = 24000
_ESPEAK_DEFAULT_SAMPLE_RATE = 22050
_OPENAI_DEFAULT_TTS_BASE = "https://api.openai.com/v1"
_OPENAI_COMPAT_DEFAULT_TTS_BASE = "http://localhost:8000/v1"
_DEFAULT_CLOUD_VOICE = "alloy"

_STRIP_ENV_VARS = ("PYTHONHOME", "PYTHONPATH", "LD_LIBRARY_PATH", "PYTHONNOUSERSITE")
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?])\s+|\n+")

_PIPER_WORKER_SCRIPT = r"""
import json, struct, sys
from piper import PiperVoice
try:
    from piper.config import SynthesisConfig
except ImportError:
    SynthesisConfig = None

model_path = sys.argv[1]
voice = PiperVoice.load(model_path)
out = sys.stdout.buffer

for raw in sys.stdin.buffer:
    raw = raw.strip()
    if not raw:
        continue
    try:
        req = json.loads(raw.decode("utf-8"))
    except Exception:
        out.write(struct.pack(">I", 0))
        out.flush()
        continue
    if req.get("op") == "quit":
        break
    text = str(req.get("text") or "").strip()
    if not text:
        out.write(struct.pack(">I", 0))
        out.flush()
        continue
    length_scale = float(req.get("length_scale") or 1.0)
    try:
        if SynthesisConfig is not None:
            syn_cfg = SynthesisConfig(length_scale=length_scale)
            for chunk in voice.synthesize(text, syn_cfg):
                pcm = getattr(chunk, "audio_int16_bytes", b"")
                if pcm:
                    out.write(struct.pack(">I", len(pcm)))
                    out.write(pcm)
                    out.flush()
        else:
            for chunk in voice.synthesize(text):
                pcm = getattr(chunk, "audio_int16_bytes", b"")
                if pcm:
                    out.write(struct.pack(">I", len(pcm)))
                    out.write(pcm)
                    out.flush()
    except Exception:
        pass
    out.write(struct.pack(">I", 0))
    out.flush()
"""


def clamp_tts_rate(value: Any) -> float:
    """Clamp speech rate multiplier to [0.6, 2.0], defaulting to 1.1."""
    if isinstance(value, bool):
        return DEFAULT_TTS_RATE
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return DEFAULT_TTS_RATE
    if math.isnan(parsed):
        return DEFAULT_TTS_RATE
    return round(max(TTS_RATE_MIN, min(TTS_RATE_MAX, parsed)), 2)


def parse_tts_spec(spec: str) -> tuple[str, str]:
    """Parse a TTS spec string into `(vendor, model)`."""
    raw = (spec or "").strip()
    if not raw or raw.lower() in ("auto", "piper"):
        return "piper", ""
    low = raw.lower()
    if low == "off":
        return "off", ""
    if low in ("espeak", "espeak-ng"):
        return "espeak", ""
    vendor, sep, model = raw.partition(":")
    v = vendor.strip().lower()
    m = model.strip()
    if v == "piper":
        return "piper", m
    if v in ("openai", "openai-compatible"):
        if not sep or not m:
            raise ValueError(f"TTS spec '{raw}' requires a model name (e.g. {v}:model).")
        return v, m
    raise ValueError(f"Unsupported TTS provider '{vendor}'.")


def _clean_host_env(base_env: Mapping[str, str] | None = None) -> dict[str, str]:
    """Return a copy of env without AppImage/bundled Python vars that break host venvs."""
    env = dict(os.environ if base_env is None else base_env)
    for key in _STRIP_ENV_VARS:
        env.pop(key, None)
    return env


def _default_piper_python() -> str | None:
    venv_py = Path.home() / ".local" / "share" / "piper" / "venv" / "bin" / "python"
    if venv_py.is_file() and os.access(venv_py, os.X_OK):
        return str(venv_py)
    return None


def _default_piper_binary() -> str | None:
    venv_bin = Path.home() / ".local" / "share" / "piper" / "venv" / "bin" / "piper"
    if venv_bin.is_file() and os.access(venv_bin, os.X_OK):
        return str(venv_bin)
    return shutil.which("piper")


def _default_espeak_binary() -> str | None:
    return shutil.which("espeak-ng") or shutil.which("espeak")


def read_piper_sample_rate(voice_path: Path, default: int = _DEFAULT_PIPER_SAMPLE_RATE) -> int:
    """Read `audio.sample_rate` from `<voice>.onnx.json`, falling back to `default`."""
    meta_path = voice_path.with_name(f"{voice_path.name}.json")
    try:
        data = json.loads(meta_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, ValueError):
        return default
    if isinstance(data, dict):
        audio = data.get("audio")
        if isinstance(audio, dict):
            rate = audio.get("sample_rate")
            if isinstance(rate, (int, float)) and int(rate) > 0:
                return int(rate)
    return default


def discover_piper_voice(voices_dir: Path | None = None) -> tuple[Path, int] | None:
    """Find a local Piper `.onnx` model (preferring `es_`), returning `(path, sample_rate)`."""
    root = voices_dir if voices_dir is not None else (Path.home() / ".local" / "share" / "piper" / "voices")
    if not root.is_dir():
        return None
    models = sorted(p for p in root.glob("*.onnx") if p.is_file())
    if not models:
        return None
    selected = next((p for p in models if p.name.lower().startswith("es_")), None)
    if selected is None:
        selected = next((p for p in models if "es_" in p.name.lower()), models[0])
    return selected, read_piper_sample_rate(selected)


def find_audio_player_cmd(sample_rate: int = _DEFAULT_PIPER_SAMPLE_RATE) -> list[str] | None:
    """Return preferred raw PCM16 mono playback command for the given sample rate."""
    if shutil.which("pw-play"):
        return ["pw-play", "--raw", "--format=s16", f"--rate={sample_rate}", "--channels=1", "-"]
    if shutil.which("aplay"):
        return ["aplay", "-q", "-t", "raw", "-f", "S16_LE", "-r", str(sample_rate), "-c", "1", "-"]
    return None


def split_sentences(text: str, *, min_chars: int = 12) -> list[str]:
    """Split text on sentence boundaries while keeping very short fragments attached."""
    cleaned = (text or "").strip()
    if not cleaned:
        return []
    raw_parts = [part.strip() for part in _SENTENCE_SPLIT_RE.split(cleaned) if part.strip()]
    if len(raw_parts) <= 1:
        return raw_parts

    merged: list[str] = []
    carry = ""
    for part in raw_parts:
        candidate = f"{carry} {part}".strip() if carry else part
        if len(candidate) < min_chars:
            carry = candidate
        else:
            merged.append(candidate)
            carry = ""
    if carry:
        if merged:
            merged[-1] = f"{merged[-1]} {carry}"
        else:
            merged.append(carry)
    return merged


def _terminate_process(proc: subprocess.Popen[bytes] | None, timeout: float = 1.0) -> None:
    if proc is None:
        return
    if proc.poll() is None:
        try:
            proc.terminate()
            proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            try:
                proc.kill()
                proc.wait(timeout=0.5)
            except OSError:
                pass  # why: the process is already gone or was killed — the timeout path ends with a kill
        except OSError:
            pass  # why: the process already exited — terminating a captured process is best effort
    else:
        try:
            proc.wait(timeout=0.1)
        except (subprocess.TimeoutExpired, OSError):
            pass  # why: the process did not exit within the grace period — the caller only waits a short time


def _read_exact(stream: Any, count: int) -> bytes:
    buf = bytearray()
    while len(buf) < count:
        chunk = stream.read(count - len(buf))
        if not chunk:
            return bytes(buf)
        buf.extend(chunk)
    return bytes(buf)


def _strip_wav_header(wav_bytes: bytes) -> tuple[bytes, int]:
    """Extract raw PCM payload and sample rate from a simple RIFF/WAVE buffer."""
    if len(wav_bytes) < 44 or wav_bytes[:4] != b"RIFF" or wav_bytes[8:12] != b"WAVE":
        return wav_bytes, _ESPEAK_DEFAULT_SAMPLE_RATE
    sample_rate = _ESPEAK_DEFAULT_SAMPLE_RATE
    pos = 12
    total = len(wav_bytes)
    while pos + 8 <= total:
        chunk_id = wav_bytes[pos : pos + 4]
        chunk_size = struct.unpack_from("<I", wav_bytes, pos + 4)[0]
        data_start = pos + 8
        if chunk_id == b"fmt " and chunk_size >= 16 and data_start + 8 <= total:
            sample_rate = int(struct.unpack_from("<I", wav_bytes, data_start + 4)[0]) or sample_rate
        elif chunk_id == b"data":
            return wav_bytes[data_start : data_start + chunk_size], sample_rate
        pos = data_start + chunk_size + (chunk_size & 1)
    return wav_bytes[44:], sample_rate


def _speech_endpoint_url(base_url: str) -> str:
    cleaned = base_url.strip().rstrip("/")
    if cleaned.endswith("/audio/speech"):
        return cleaned
    return f"{cleaned}/audio/speech"


def _validate_tts_url(url: str, env: Mapping[str, str], *, require_tls: bool) -> str:
    cleaned = (url or "").strip().rstrip("/")
    parsed = urllib.parse.urlsplit(cleaned)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise RuntimeError(f"TTS base URL must be http(s), got {cleaned!r}.")
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        raise RuntimeError("TTS base URL must not contain userinfo.")
    if parsed.query or parsed.fragment:
        raise RuntimeError("TTS base URL must not contain query or fragment components.")
    if parsed.scheme == "http" and require_tls and env.get("FREEFALL_ALLOW_CLEARTEXT_BASE_URL") != "1":
        host = parsed.hostname
        if host not in ("127.0.0.1", "::1", "localhost"):
            raise RuntimeError(
                "Refusing cleartext http:// TTS URL with credentials "
                "(use https://, literal loopback, or set FREEFALL_ALLOW_CLEARTEXT_BASE_URL=1)."
            )
    return cleaned


class _WarmPiperWorker:
    """Long-lived Piper Python daemon that keeps the ONNX model loaded in RAM."""

    def __init__(
        self,
        python_bin: str,
        voice_path: Path,
        *,
        script_override: str | None = None,
    ) -> None:
        self.python_bin = python_bin
        self.voice_path = Path(voice_path)
        self._script = script_override if script_override is not None else _PIPER_WORKER_SCRIPT
        self._lock = threading.Lock()
        self._proc: subprocess.Popen[bytes] | None = None

    def _is_alive_locked(self) -> bool:
        return self._proc is not None and self._proc.poll() is None

    def _start_locked(self) -> subprocess.Popen[bytes]:
        if self._is_alive_locked():
            assert self._proc is not None
            return self._proc
        self._shutdown_locked()
        proc = subprocess.Popen(
            [self.python_bin, "-u", "-c", self._script, str(self.voice_path)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env=_clean_host_env(),
            shell=False,
        )
        self._proc = proc
        return proc

    def _shutdown_locked(self) -> None:
        proc = self._proc
        self._proc = None
        if proc is None:
            return
        if proc.stdin is not None:
            try:
                proc.stdin.write(b'{"op":"quit"}\n')
                proc.stdin.flush()
            except OSError:
                pass  # why: the worker may have exited before reading the quit line — it is terminated below
            finally:
                try:
                    proc.stdin.close()
                except OSError:
                    pass  # why: the worker may have closed its end of the pipe first — the pipe is discarded next
        _terminate_process(proc, timeout=0.6)
        if proc.stdout is not None:
            try:
                proc.stdout.close()
            except OSError:
                pass  # why: the worker may have closed its stdout first — the pipe is discarded next

    def ensure_started(self) -> bool:
        with self._lock:
            try:
                self._start_locked()
                return True
            except OSError:
                return False

    def iter_chunks(
        self,
        text: str,
        length_scale: float,
        *,
        is_cancelled: Callable[[], bool] | None = None,
    ) -> Iterator[bytes]:
        """Yield raw PCM16 chunks for `text`, auto-restarting once if the worker died."""
        payload = (json.dumps({"text": text, "length_scale": length_scale}) + "\n").encode("utf-8")
        with self._lock:
            for attempt in range(2):
                emitted_any = False
                try:
                    proc = self._start_locked()
                    if proc.stdin is None or proc.stdout is None:
                        raise OSError("Piper worker pipes unavailable")
                    proc.stdin.write(payload)
                    proc.stdin.flush()

                    while True:
                        header = _read_exact(proc.stdout, 4)
                        if len(header) < 4:
                            raise EOFError("Piper worker closed stdout unexpectedly")
                        (length,) = struct.unpack(">I", header)
                        if length == 0:
                            return
                        data = _read_exact(proc.stdout, length)
                        if len(data) < length:
                            raise EOFError("Piper worker truncated PCM chunk")
                        # why: drain remaining frames up to 0-sentinel when cancelled so
                        # the warm ONNX model stays loaded and synchronized for the next turn.
                        if is_cancelled is not None and is_cancelled():
                            continue
                        emitted_any = True
                        yield data
                except (OSError, EOFError, ValueError, struct.error):
                    self._shutdown_locked()
                    if emitted_any or attempt == 1:
                        return

    def shutdown(self) -> None:
        with self._lock:
            self._shutdown_locked()


class TtsSpeaker:
    """Non-blocking TTS engine: warm local Piper daemon, CLI fallback, espeak, or cloud PCM."""

    def __init__(
        self,
        *,
        spec: str = DEFAULT_TTS,
        enabled: bool = True,
        rate: float = DEFAULT_TTS_RATE,
        env: Mapping[str, str] | None = None,
        piper_python: str | None = None,
        piper_bin: str | None = None,
        voice_path: Path | None = None,
        sample_rate: int | None = None,
        player_cmd_fn: Callable[[int], list[str] | None] | None = None,
        voices_dir: Path | None = None,
        espeak_bin: str | None = None,
    ) -> None:
        self._spec = (spec or DEFAULT_TTS).strip() or DEFAULT_TTS
        self._enabled = bool(enabled)
        self._rate = clamp_tts_rate(rate)
        self._env = dict(env) if env is not None else None
        self._explicit_piper_python = piper_python
        self._explicit_piper = piper_bin
        self._explicit_voice = voice_path
        self._explicit_rate = sample_rate
        self._explicit_espeak = espeak_bin
        self._player_cmd_fn = player_cmd_fn or find_audio_player_cmd
        self._voices_dir = voices_dir
        self._worker_script_override: str | None = None

        self._lock = threading.Lock()
        self._muted = False
        self._gen = 0
        self._piper_worker: _WarmPiperWorker | None = None
        self._piper_worker_voice: Path | None = None
        self._piper_proc: subprocess.Popen[bytes] | None = None
        self._player_proc: subprocess.Popen[bytes] | None = None
        self._thread: threading.Thread | None = None

    @property
    def spec(self) -> str:
        with self._lock:
            return self._spec

    @property
    def enabled(self) -> bool:
        with self._lock:
            return self._enabled

    @property
    def rate(self) -> float:
        with self._lock:
            return self._rate

    @property
    def muted(self) -> bool:
        with self._lock:
            return self._muted

    def configure(
        self,
        *,
        spec: str | None = None,
        enabled: bool | None = None,
        rate: float | None = None,
        env: Mapping[str, str] | None = None,
    ) -> None:
        """Hot-reconfigure TTS backend, enable flag, rate, or env."""
        worker_to_stop: _WarmPiperWorker | None = None
        with self._lock:
            if spec is not None:
                new_spec = spec.strip() or DEFAULT_TTS
                old_vendor = self._safe_vendor(self._spec)
                new_vendor = self._safe_vendor(new_spec)
                self._spec = new_spec
                if old_vendor == "piper" and new_vendor != "piper":
                    worker_to_stop = self._piper_worker
                    self._piper_worker = None
                    self._piper_worker_voice = None
            if enabled is not None:
                self._enabled = bool(enabled)
            if rate is not None:
                self._rate = clamp_tts_rate(rate)
            if env is not None:
                self._env = dict(env)
        self.stop()
        if worker_to_stop is not None:
            worker_to_stop.shutdown()

    @staticmethod
    def _safe_vendor(spec: str) -> str:
        try:
            vendor, _ = parse_tts_spec(spec)
            return vendor
        except ValueError:
            return "off"

    def _effective_env(self) -> Mapping[str, str]:
        return os.environ if self._env is None else self._env

    def _resolve_piper_voice(self) -> tuple[Path, int] | None:
        if self._explicit_voice is not None:
            voice = Path(self._explicit_voice)
            if not voice.is_file():
                return None
            rate = int(self._explicit_rate) if self._explicit_rate is not None else read_piper_sample_rate(voice)
            return voice, rate
        found = discover_piper_voice(self._voices_dir)
        if found is None:
            return None
        voice, discovered_rate = found
        rate = int(self._explicit_rate) if self._explicit_rate is not None else discovered_rate
        return voice, rate

    def _piper_python_bin(self) -> str | None:
        if self._explicit_piper_python is not None:
            return self._explicit_piper_python or None
        return _default_piper_python()

    def _piper_cli_bin(self) -> str | None:
        if self._explicit_piper is not None:
            return self._explicit_piper or None
        return _default_piper_binary()

    def _espeak_bin(self) -> str | None:
        if self._explicit_espeak is not None:
            return self._explicit_espeak or None
        return _default_espeak_binary()

    def is_available(self) -> bool:
        try:
            vendor, _ = parse_tts_spec(self.spec)
        except ValueError:
            return False
        if vendor == "off":
            return False
        if vendor == "piper":
            voice = self._resolve_piper_voice()
            if voice is not None and (self._piper_python_bin() or self._piper_cli_bin()):
                return self._player_cmd_fn(voice[1]) is not None
            if self._espeak_bin():
                return self._player_cmd_fn(_ESPEAK_DEFAULT_SAMPLE_RATE) is not None
            return False
        if vendor == "espeak":
            return self._espeak_bin() is not None and self._player_cmd_fn(_ESPEAK_DEFAULT_SAMPLE_RATE) is not None
        if vendor == "openai":
            env = self._effective_env()
            return (
                bool(env.get("OPENAI_API_KEY", "").strip()) and self._player_cmd_fn(_CLOUD_PCM_SAMPLE_RATE) is not None
            )
        if vendor == "openai-compatible":
            env = self._effective_env()
            base = (
                env.get("FREEFALL_TTS_URL")
                or env.get("OPENAI_BASE_URL")
                or env.get("FREEFALL_OPENAI_COMPATIBLE_BASE_URL")
                or _OPENAI_COMPAT_DEFAULT_TTS_BASE
            ).strip()
            return bool(base) and self._player_cmd_fn(_CLOUD_PCM_SAMPLE_RATE) is not None
        return False

    def _get_or_create_worker(self, voice_path: Path) -> _WarmPiperWorker | None:
        py_bin = self._piper_python_bin()
        if not py_bin:
            return None
        old_worker: _WarmPiperWorker | None = None
        with self._lock:
            if self._piper_worker is not None and self._piper_worker_voice == voice_path:
                return self._piper_worker
            old_worker = self._piper_worker
            worker = _WarmPiperWorker(
                py_bin,
                voice_path,
                script_override=self._worker_script_override,
            )
            self._piper_worker = worker
            self._piper_worker_voice = voice_path
        if old_worker is not None:
            old_worker.shutdown()
        return worker

    def warmup(self) -> None:
        """Asynchronously pre-warm the local Piper daemon so the first turn is instant."""
        if self._safe_vendor(self.spec) != "piper":
            return
        voice = self._resolve_piper_voice()
        if voice is None:
            return
        worker = self._get_or_create_worker(voice[0])
        if worker is None:
            return
        threading.Thread(
            target=worker.ensure_started,
            name="freefall-piper-warmup",
            daemon=True,
        ).start()

    def set_muted(self, muted: bool) -> None:
        with self._lock:
            self._muted = bool(muted)
        if muted:
            self.stop()

    def stop(self) -> None:
        """Immediately halt active playback (0 ms barge-in) while keeping warm Piper alive."""
        with self._lock:
            self._gen += 1
            piper_proc = self._piper_proc
            player_proc = self._player_proc
            self._piper_proc = None
            self._player_proc = None
        _terminate_process(player_proc, timeout=0.3)
        _terminate_process(piper_proc, timeout=0.3)

    def interrupt(self) -> None:
        """Compatibility alias for `stop()`."""
        self.stop()

    def shutdown(self) -> None:
        """Stop active playback and cleanly terminate the warm Piper daemon."""
        self.stop()
        with self._lock:
            worker = self._piper_worker
            self._piper_worker = None
            self._piper_worker_voice = None
        if worker is not None:
            worker.shutdown()

    def speak(
        self,
        text: str,
        on_start: Callable[[], None] | None = None,
        on_done: Callable[[], None] | None = None,
    ) -> bool:
        cleaned = (text or "").strip()
        if not cleaned:
            return False
        with self._lock:
            if not self._enabled or self._muted:
                return False
            spec = self._spec
            rate = self._rate
        try:
            vendor, model = parse_tts_spec(spec)
        except ValueError:
            return False
        if vendor == "off" or not self.is_available():
            return False

        self.stop()
        with self._lock:
            if not self._enabled or self._muted:
                return False
            self._gen += 1
            gen = self._gen
            thread = threading.Thread(
                target=self._run_tts,
                args=(gen, cleaned, vendor, model, rate, on_start, on_done),
                name="freefall-tts",
                daemon=True,
            )
            self._thread = thread
            thread.start()
        return True

    def _is_stale(self, gen: int) -> bool:
        with self._lock:
            return self._gen != gen or self._muted or not self._enabled

    def _open_player(self, gen: int, sample_rate: int) -> subprocess.Popen[bytes] | None:
        player_cmd = self._player_cmd_fn(sample_rate)
        if not player_cmd or self._is_stale(gen):
            return None
        proc = subprocess.Popen(
            player_cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            shell=False,
        )
        with self._lock:
            if self._gen != gen or self._muted or not self._enabled:
                _terminate_process(proc, timeout=0.3)
                return None
            self._player_proc = proc
        return proc

    def _run_tts(
        self,
        gen: int,
        text: str,
        vendor: str,
        model: str,
        rate: float,
        on_start: Callable[[], None] | None,
        on_done: Callable[[], None] | None,
    ) -> None:
        started = False

        def mark_started() -> None:
            nonlocal started
            if not started:
                started = True
                if on_start is not None:
                    try:
                        on_start()
                    except Exception:
                        pass  # why: the start callback failed — it must not abort the speech

        try:
            if self._is_stale(gen):
                return
            if vendor == "piper":
                self._speak_piper(gen, text, rate, mark_started)
            elif vendor == "espeak":
                self._speak_espeak(gen, text, rate, mark_started)
            elif vendor in ("openai", "openai-compatible"):
                self._speak_cloud_pcm(gen, text, vendor, model, rate, mark_started)
        except OSError:
            pass  # why: speaking failed — the cleanup below still terminates the processes
        finally:
            with self._lock:
                player_proc = self._player_proc
                piper_proc = self._piper_proc
                self._player_proc = None
                self._piper_proc = None
                is_current = self._gen == gen
            _terminate_process(player_proc, timeout=0.3)
            _terminate_process(piper_proc, timeout=0.3)
            if started and is_current and on_done is not None:
                try:
                    on_done()
                except Exception:
                    pass  # why: the done callback failed — the cleanup must still finish

    def _speak_piper(
        self,
        gen: int,
        text: str,
        rate: float,
        mark_started: Callable[[], None],
    ) -> None:
        voice = self._resolve_piper_voice()
        if voice is None:
            self._speak_espeak(gen, text, rate, mark_started)
            return
        voice_path, sr = voice
        length_scale = 1.0 / max(TTS_RATE_MIN, min(TTS_RATE_MAX, rate))
        sentences = split_sentences(text) or [text]

        # 1) Preferred fast path: persistent warm Piper Python daemon.
        worker = self._get_or_create_worker(voice_path)
        if worker is not None:
            player_proc: subprocess.Popen[bytes] | None = None
            wrote_any = False
            for sentence in sentences:
                if self._is_stale(gen):
                    break
                for chunk in worker.iter_chunks(
                    sentence,
                    length_scale,
                    is_cancelled=lambda: self._is_stale(gen),
                ):
                    if self._is_stale(gen):
                        break
                    if player_proc is None:
                        player_proc = self._open_player(gen, sr)
                        if player_proc is None or player_proc.stdin is None:
                            return
                        mark_started()
                    try:
                        assert player_proc.stdin is not None
                        player_proc.stdin.write(chunk)
                        player_proc.stdin.flush()
                        wrote_any = True
                    except OSError:
                        return
            if wrote_any and player_proc is not None:
                if player_proc.stdin is not None:
                    try:
                        player_proc.stdin.close()
                    except OSError:
                        pass  # why: the player may have exited after its input was closed
                player_proc.wait()
                return
            if self._is_stale(gen):
                return

        # 2) Fallback: cold CLI `piper --model ... --output-raw`.
        cli_bin = self._piper_cli_bin()
        if cli_bin:
            self._speak_piper_cli(gen, text, cli_bin, voice_path, sr, length_scale, mark_started)
            return

        # 3) Final fallback: local espeak-ng.
        self._speak_espeak(gen, text, rate, mark_started)

    def _speak_piper_cli(
        self,
        gen: int,
        text: str,
        piper_bin: str,
        voice_path: Path,
        sample_rate: int,
        length_scale: float,
        mark_started: Callable[[], None],
    ) -> None:
        player_cmd = self._player_cmd_fn(sample_rate)
        if not player_cmd or self._is_stale(gen):
            return
        piper_proc = subprocess.Popen(
            [
                piper_bin,
                "--model",
                str(voice_path),
                "--output-raw",
                "--length-scale",
                f"{length_scale:.3f}",
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env=_clean_host_env(),
            shell=False,
        )
        player_proc = subprocess.Popen(
            player_cmd,
            stdin=piper_proc.stdout,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            shell=False,
        )
        if piper_proc.stdout is not None:
            piper_proc.stdout.close()
        with self._lock:
            if self._gen != gen or self._muted or not self._enabled:
                _terminate_process(player_proc, timeout=0.3)
                _terminate_process(piper_proc, timeout=0.3)
                return
            self._piper_proc = piper_proc
            self._player_proc = player_proc

        mark_started()
        if piper_proc.stdin is not None:
            try:
                piper_proc.stdin.write(text.encode("utf-8"))
                piper_proc.stdin.close()
            except OSError:
                pass  # why: the worker exited before taking the text — the wait below collects it
        piper_proc.wait()
        player_proc.wait()

    def _speak_espeak(
        self,
        gen: int,
        text: str,
        rate: float,
        mark_started: Callable[[], None],
    ) -> None:
        espeak = self._espeak_bin()
        if not espeak or self._is_stale(gen):
            return
        wpm = int(max(100, min(350, round(165 * rate))))
        proc = subprocess.Popen(
            [espeak, "-v", "es", "-s", str(wpm), "--stdout", text],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            shell=False,
        )
        with self._lock:
            if self._gen != gen or self._muted or not self._enabled:
                _terminate_process(proc, timeout=0.3)
                return
            self._piper_proc = proc
        try:
            wav_data = proc.stdout.read() if proc.stdout is not None else b""
            proc.wait()
        except OSError:
            return
        if not wav_data or self._is_stale(gen):
            return
        pcm, sr = _strip_wav_header(wav_data)
        player_proc = self._open_player(gen, sr)
        if player_proc is None or player_proc.stdin is None:
            return
        mark_started()
        try:
            player_proc.stdin.write(pcm)
            player_proc.stdin.close()
        except OSError:
            return
        player_proc.wait()

    def _speak_cloud_pcm(
        self,
        gen: int,
        text: str,
        vendor: str,
        model: str,
        rate: float,
        mark_started: Callable[[], None],
    ) -> None:
        env = self._effective_env()
        if vendor == "openai":
            api_key = env.get("OPENAI_API_KEY", "").strip()
            if not api_key:
                return
            base = env.get("OPENAI_BASE_URL") or env.get("FREEFALL_OPENAI_BASE_URL") or _OPENAI_DEFAULT_TTS_BASE
            require_tls = True
        else:
            api_key = env.get("OPENAI_COMPATIBLE_API_KEY", "").strip()
            base = (
                env.get("FREEFALL_TTS_URL")
                or env.get("OPENAI_BASE_URL")
                or env.get("FREEFALL_OPENAI_COMPATIBLE_BASE_URL")
                or _OPENAI_COMPAT_DEFAULT_TTS_BASE
            )
            require_tls = bool(api_key)

        try:
            validated_base = _validate_tts_url(base, env, require_tls=require_tls)
        except RuntimeError:
            return
        url = _speech_endpoint_url(validated_base)
        parsed = urllib.parse.urlsplit(url)
        host = parsed.hostname
        if not host:
            return
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        path = parsed.path or "/v1/audio/speech"
        voice_name = (env.get("FREEFALL_TTS_VOICE") or _DEFAULT_CLOUD_VOICE).strip() or _DEFAULT_CLOUD_VOICE

        payload = json.dumps(
            {
                "model": model,
                "input": text,
                "voice": voice_name,
                "response_format": "pcm",
                "speed": round(max(0.25, min(4.0, rate)), 2),
            }
        ).encode("utf-8")
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/octet-stream",
            "Connection": "close",
        }
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"

        conn: http.client.HTTPConnection | None = None
        player_proc: subprocess.Popen[bytes] | None = None
        try:
            if parsed.scheme == "https":
                conn = http.client.HTTPSConnection(host, port, timeout=20.0, context=ssl.create_default_context())
            else:
                conn = http.client.HTTPConnection(host, port, timeout=20.0)
            conn.request("POST", path, body=payload, headers=headers)
            resp = conn.getresponse()
            if resp.status < 200 or resp.status >= 300:
                try:
                    resp.read(4096)
                except Exception:
                    pass  # why: the error response body is not needed — the connection is discarded
                return
            while not self._is_stale(gen):
                chunk = resp.read(4096)
                if not chunk:
                    break
                if player_proc is None:
                    player_proc = self._open_player(gen, _CLOUD_PCM_SAMPLE_RATE)
                    if player_proc is None or player_proc.stdin is None:
                        return
                    mark_started()
                try:
                    player_proc.stdin.write(chunk)
                    player_proc.stdin.flush()
                except OSError:
                    return
            if player_proc is not None:
                if player_proc.stdin is not None:
                    try:
                        player_proc.stdin.close()
                    except OSError:
                        pass  # why: the player may have exited after its input was closed
                player_proc.wait()
        except (OSError, http.client.HTTPException):
            return
        finally:
            if conn is not None:
                try:
                    conn.close()
                except OSError:
                    pass  # why: the response already finished — closing the connection is best effort
