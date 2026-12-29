"""Voice capture and speech-to-text helpers for Freefall's Linux GUI.

Pure Python standard library module so recording/transcription logic can be
tested without a display or third-party dependencies. Never prints or leaks
API key values in error messages.
"""

from __future__ import annotations

import base64
import http
import http.client
import io
import ipaddress
import json
import os
import re
import shutil
import signal
import ssl
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import urllib.response
import uuid
from collections.abc import Iterable, Mapping
from pathlib import Path

DEFAULT_STT = "openrouter:openai/whisper-large-v3-turbo"
LOCAL_DEFAULT_MODEL = "whisper-1"
MAX_RECORD_SECONDS = 60
MIN_WAV_BYTES = 1000

OPENROUTER_DEFAULT_BASE = "https://openrouter.ai/api/v1"
OPENAI_DEFAULT_BASE = "https://api.openai.com/v1"
OPENAI_COMPAT_DEFAULT_BASE = "http://localhost:8000/v1"
WHISPER_LOCAL_DEFAULT_BASE = "http://127.0.0.1:8178/v1"
GEMINI_DEFAULT_BASE = "https://generativelanguage.googleapis.com/v1beta"
GEMINI_DEFAULT_STT_MODEL = "gemini-transcribe-live-1"
GEMINI_REST_FALLBACK_STT_MODEL = "gemini-transcribe-1"
GEMINI_STT_PROMPT = (
    "Transcribe this audio verbatim. Return only the spoken words, or an empty string if there is no speech."
)

_BEARER_RE = re.compile(r"(?i)bearer\s+[A-Za-z0-9._\-+/=]+")
_GOOGLE_KEY_RE = re.compile(r"AIza[0-9A-Za-z_\-]{20,}")
_URL_KEY_RE = re.compile(r"(?i)([?&]key=)[^&\s\"']+")
_GEMINI_MODEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
_STT_LANG_CODE_RE = re.compile(r"^[a-z]{2,3}$")
_STT_LANGUAGE_NAMES: dict[str, str] = {
    "en": "English",
    "es": "Spanish",
    "fr": "French",
    "de": "German",
    "pt": "Portuguese",
    "ar": "Arabic",
    "hi": "Hindi",
    "zh": "Chinese",
    "ja": "Japanese",
    "ko": "Korean",
    "ru": "Russian",
    "it": "Italian",
    "nl": "Dutch",
    "pl": "Polish",
    "tr": "Turkish",
    "uk": "Ukrainian",
}
_STALE_SOCKET_ERRORS = (
    http.client.RemoteDisconnected,
    http.client.BadStatusLine,
    BrokenPipeError,
    ConnectionResetError,
    ConnectionAbortedError,
)


class SttError(RuntimeError):
    """Error raised when voice recording or transcription fails."""


class KeepAliveHttpPool:
    """Thread-safe persistent HTTP/HTTPS connection pool with single stale-socket retry."""

    def __init__(self, max_idle_per_host: int = 4) -> None:
        self._max_idle = max(1, max_idle_per_host)
        self._lock = threading.Lock()
        self._conns: dict[tuple[str, str, int], list[http.client.HTTPConnection]] = {}
        self._ssl_ctx = ssl.create_default_context()

    def _checkout(
        self,
        key: tuple[str, str, int],
        timeout: float,
    ) -> http.client.HTTPConnection:
        scheme, host, port = key
        with self._lock:
            bucket = self._conns.get(key)
            if bucket:
                conn = bucket.pop()
                conn.timeout = timeout
                if conn.sock is not None:
                    try:
                        conn.sock.settimeout(timeout)
                    except OSError:
                        pass  # why: the socket may already be closed — the connection timeout still applies
                return conn
        if scheme == "https":
            return http.client.HTTPSConnection(host, port, timeout=timeout, context=self._ssl_ctx)
        return http.client.HTTPConnection(host, port, timeout=timeout)

    def _checkin(self, key: tuple[str, str, int], conn: http.client.HTTPConnection) -> None:
        with self._lock:
            bucket = self._conns.setdefault(key, [])
            if len(bucket) < self._max_idle:
                bucket.append(conn)
                return
        try:
            conn.close()
        except OSError:
            pass  # why: the connection is discarded — a failed close changes nothing

    def request(
        self,
        method: str,
        url: str,
        body: bytes | None,
        headers: Mapping[str, str],
        timeout: float,
    ) -> tuple[int, http.client.HTTPMessage, bytes]:
        status, _reason, resp_headers, data = self.request_with_reason(method, url, body, headers, timeout)
        return status, resp_headers, data

    def request_with_reason(
        self,
        method: str,
        url: str,
        body: bytes | None,
        headers: Mapping[str, str],
        timeout: float,
    ) -> tuple[int, str, http.client.HTTPMessage, bytes]:
        parsed = urllib.parse.urlsplit(url)
        scheme = parsed.scheme.lower()
        host = parsed.hostname
        if scheme not in ("http", "https") or not host:
            raise SttError(f"Invalid STT request URL: {url!r}")
        port = parsed.port or (443 if scheme == "https" else 80)
        path = parsed.path or "/"
        if parsed.query:
            path = f"{path}?{parsed.query}"
        key = (scheme, host, port)

        req_headers = dict(headers)
        if not any(k.lower() == "connection" for k in req_headers):
            req_headers["Connection"] = "keep-alive"

        for attempt in range(2):
            conn = self._checkout(key, timeout)
            try:
                conn.request(method, path, body=body, headers=req_headers)
                resp = conn.getresponse()
                data = resp.read()
                conn_hdr = (resp.headers.get("Connection") or "").lower()
                reusable = not resp.will_close and "close" not in conn_hdr and resp.status < 500
                if reusable:
                    self._checkin(key, conn)
                else:
                    try:
                        conn.close()
                    except OSError:
                        pass  # why: the response is already read — a failed close does not change the result
                return resp.status, (resp.reason or ""), resp.headers, data
            except _STALE_SOCKET_ERRORS:
                try:
                    conn.close()
                except OSError:
                    pass  # why: the socket is stale — the connection is discarded before the retry
                if attempt == 1:
                    raise
            except Exception:
                try:
                    conn.close()
                except OSError:
                    pass  # why: the request failed — the connection is discarded before re-raising
                raise
        raise SttError("Unreachable keep-alive pool state.")

    def close_all(self) -> None:
        with self._lock:
            buckets = list(self._conns.values())
            self._conns.clear()
        for bucket in buckets:
            for conn in bucket:
                try:
                    conn.close()
                except OSError:
                    pass  # why: the pool is closing — remaining connections still get closed


_HTTP_POOL = KeepAliveHttpPool()


def _proxy_applies(url: str) -> bool:
    proxies = urllib.request.getproxies()
    if not proxies:
        return False
    parsed = urllib.parse.urlsplit(url)
    host = parsed.hostname or ""
    if urllib.request.proxy_bypass(host):
        return False
    return bool(proxies.get(parsed.scheme.lower()))


class _KeepAliveMixin:
    def _pool_open(self, req: urllib.request.Request) -> urllib.response.addinfourl:
        headers = {k: v for k, v in req.header_items()}
        body = req.data if isinstance(req.data, (bytes, bytearray)) else None
        if body is not None:
            body = bytes(body)
        timeout = getattr(req, "timeout", 30.0)
        if not isinstance(timeout, (int, float)):
            timeout = 30.0
        status, reason, resp_headers, raw = _HTTP_POOL.request_with_reason(
            req.get_method(),
            req.full_url,
            body,
            headers,
            float(timeout),
        )
        msg = reason
        if not msg:
            try:
                msg = http.HTTPStatus(status).phrase
            except ValueError:
                msg = ""
        resp = urllib.response.addinfourl(io.BytesIO(raw), resp_headers, req.full_url, code=status)
        # why: urllib.request.HTTPErrorProcessor.http_response reads response.msg on all statuses including 200.
        resp.msg = msg
        resp.reason = msg
        return resp


class _KeepAliveHTTPHandler(_KeepAliveMixin, urllib.request.HTTPHandler):
    def http_open(self, req: urllib.request.Request) -> urllib.response.addinfourl:  # type: ignore[override]
        return self._pool_open(req)


class _KeepAliveHTTPSHandler(_KeepAliveMixin, urllib.request.HTTPSHandler):
    def https_open(self, req: urllib.request.Request) -> urllib.response.addinfourl:  # type: ignore[override]
        return self._pool_open(req)


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        raise SttError("Redirects are refused for speech-to-text requests.")


def find_recorder() -> tuple[str, list[str]] | None:
    """Locate a PipeWire or ALSA command-line WAV recorder (no shell)."""
    pw = shutil.which("pw-record")
    if pw:
        return pw, ["--rate", "16000", "--channels", "1", "--format", "s16", "--container", "wav"]
    arecord = shutil.which("arecord")
    if arecord:
        return arecord, ["-f", "S16_LE", "-r", "16000", "-c", "1", "-t", "wav", "-q"]
    return None


class VoiceRecorder:
    """Captures 16 kHz mono 16-bit PCM WAV into a 0600 temporary file."""

    def __init__(self) -> None:
        self._proc: subprocess.Popen[bytes] | None = None
        self._path: Path | None = None
        self._started_at: float = 0.0

    @property
    def is_recording(self) -> bool:
        return self._proc is not None and self._proc.poll() is None

    @property
    def path(self) -> Path | None:
        return self._path

    def elapsed_seconds(self) -> float:
        if not self._started_at:
            return 0.0
        return max(0.0, time.monotonic() - self._started_at)

    def start(self) -> Path:
        if self.is_recording:
            raise SttError("Already recording.")
        recorder = find_recorder()
        if recorder is None:
            raise SttError("No audio recorder found (install pipewire-utils or alsa-utils).")
        program, args = recorder
        fd, raw_path = tempfile.mkstemp(prefix="freefall-voice-", suffix=".wav")
        try:
            os.fchmod(fd, 0o600)
        finally:
            os.close(fd)
        wav_path = Path(raw_path)
        try:
            proc = subprocess.Popen(
                [program, *args, str(wav_path)],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                shell=False,
            )
        except OSError as exc:
            self.cleanup(wav_path)
            raise SttError(f"Could not start audio recorder: {exc}") from exc
        self._proc = proc
        self._path = wav_path
        self._started_at = time.monotonic()
        return wav_path

    def stop(self) -> Path | None:
        proc = self._proc
        wav_path = self._path
        self._proc = None
        self._path = None
        self._started_at = 0.0
        if proc is None:
            return wav_path
        if proc.poll() is None:
            try:
                proc.send_signal(signal.SIGINT)
                proc.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                proc.terminate()
                try:
                    proc.wait(timeout=1.0)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=0.5)
            except OSError:
                pass  # why: the recorder process is already gone — its output path is returned
        return wav_path

    def cancel(self) -> None:
        wav_path = self.stop()
        self.cleanup(wav_path)
        self._path = None

    def cleanup(self, path: Path | None = None) -> None:
        target = path if path is not None else self._path
        if target is None:
            return
        try:
            target.unlink(missing_ok=True)
        except OSError:
            pass  # why: the wav file may already be removed — unlink is idempotent
        if target == self._path:
            self._path = None


def parse_stt_spec(spec: str) -> tuple[str, str]:
    """Parse an STT spec string into (vendor, model)."""
    raw = (spec or "").strip()
    if not raw or raw.lower() == "off":
        return "off", ""
    vendor, sep, model = raw.partition(":")
    v = vendor.strip().lower()
    m = model.strip()
    if v == "whisper-local":
        return "whisper-local", (m or LOCAL_DEFAULT_MODEL)
    if v == "gemini":
        cleaned = (m or GEMINI_DEFAULT_STT_MODEL).removeprefix("models/").strip()
        if not cleaned or not _GEMINI_MODEL_RE.match(cleaned):
            raise ValueError(f"Invalid Gemini STT model name '{m}'.")
        return "gemini", cleaned
    if v in ("openrouter", "openai", "openai-compatible"):
        if not sep or not m:
            raise ValueError(f"STT spec '{raw}' requires a model name (e.g. {v}:model).")
        return v, m
    raise ValueError(f"Unsupported STT provider '{vendor}'.")


def stt_needs_key(spec: str) -> str | None:
    """Return required API key env var for an STT spec, or None if keyless."""
    try:
        vendor, _ = parse_stt_spec(spec)
    except ValueError:
        return None
    if vendor == "openrouter":
        return "OPENROUTER_API_KEY"
    if vendor == "openai":
        return "OPENAI_API_KEY"
    if vendor == "gemini":
        return "GEMINI_API_KEY"
    return None


def is_loopback_url(url: str) -> bool:
    """Return True iff url uses http(s), no userinfo/query/fragment, and literal 127.0.0.0/8 or ::1 host."""
    try:
        parsed = urllib.parse.urlsplit(url)
    except ValueError:
        return False
    if parsed.scheme not in ("http", "https"):
        return False
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        return False
    if parsed.query or parsed.fragment:
        return False
    host = parsed.hostname
    if not host:
        return False
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    return ip.is_loopback and getattr(ip, "ipv4_mapped", None) is None


def _validate_remote_base_url(
    url: str,
    env: Mapping[str, str],
    *,
    require_tls: bool = True,
) -> str:
    """Validate STT base URL (http(s), no userinfo/query/fragment, TLS unless loopback or opted in)."""
    cleaned = (url or "").strip().rstrip("/")
    try:
        parsed = urllib.parse.urlsplit(cleaned)
    except ValueError as exc:
        raise SttError(f"Invalid STT base URL: {exc}") from None
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise SttError(f"STT base URL must be http(s), got {cleaned!r}.")
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        raise SttError("STT base URL must not contain userinfo.")
    if parsed.query or parsed.fragment:
        raise SttError("STT base URL must not contain query or fragment components.")
    if (
        parsed.scheme == "http"
        and require_tls
        and not is_loopback_url(cleaned)
        and env.get("FREEFALL_ALLOW_CLEARTEXT_BASE_URL") != "1"
    ):
        raise SttError(
            "Refusing cleartext http:// STT base URL with credentials "
            "(use https://, literal loopback, or set FREEFALL_ALLOW_CLEARTEXT_BASE_URL=1)."
        )
    return cleaned


def redact_secret(msg: str, secrets: Iterable[str] = ()) -> str:
    """Scrub secret values, Bearer tokens, Google API keys, and query keys from error messages."""
    cleaned = msg or ""
    for secret in secrets:
        if secret and len(secret) >= 4:
            cleaned = cleaned.replace(secret, "[REDACTED]")
    cleaned = _BEARER_RE.sub("Bearer [REDACTED]", cleaned)
    cleaned = _GOOGLE_KEY_RE.sub("[REDACTED]", cleaned)
    cleaned = _URL_KEY_RE.sub(r"\1[REDACTED]", cleaned)
    return cleaned


def _gemini_stt_prompt(language: str) -> str:
    raw = (language or "").strip().lower().replace("_", "-")
    if raw in ("", "auto", "detect"):
        return GEMINI_STT_PROMPT
    base = raw.split("-", 1)[0]
    if not _STT_LANG_CODE_RE.match(base):
        return GEMINI_STT_PROMPT
    lang_name = _STT_LANGUAGE_NAMES.get(base, base)
    return f"The speaker uses {lang_name}. {GEMINI_STT_PROMPT}"


def _gemini_generation_config(model: str) -> dict[str, object]:
    if "transcribe" in model:
        return {"temperature": 0.0, "maxOutputTokens": 512}
    m = re.search(r"gemini-(\d+)(?:\.(\d+))?", model)
    major = int(m.group(1)) if m else 2
    minor = int(m.group(2)) if m and m.group(2) is not None else 0
    if major >= 4:
        if any(tag in model for tag in ("live", "image", "tts", "embedding", "decision")):
            return {"temperature": 0.0, "maxOutputTokens": 512}
        return {
            "temperature": 0.0,
            "maxOutputTokens": 2048,
            "thinkingConfig": {"thinkingLevel": "low"},
        }
    if "flash" in model:
        if major < 3:
            return {
                "temperature": 0.0,
                "maxOutputTokens": 256,
                "thinkingConfig": {"thinkingBudget": 0},
            }
        if major == 3 and minor >= 8:
            return {
                "temperature": 0.0,
                "maxOutputTokens": 2048,
                "thinkingConfig": {"thinkingLevel": "low"},
            }
        return {
            "temperature": 0.0,
            "maxOutputTokens": 256,
            "thinkingConfig": {"thinkingLevel": "minimal"},
        }
    return {"temperature": 0.0, "maxOutputTokens": 512}


def verify_gemini_api_key(
    api_key: str,
    *,
    model: str = "",
    env: Mapping[str, str] | None = None,
    timeout: float = 10.0,
) -> tuple[bool, str]:
    """Verify a Google AI Studio API key using GET /v1beta/models with x-goog-api-key header."""
    key = (api_key or "").strip()
    if not key:
        return False, "Enter a Google AI Studio API key first."
    environ = os.environ if env is None else env
    try:
        base = _validate_remote_base_url(
            environ.get("FREEFALL_GEMINI_BASE_URL") or GEMINI_DEFAULT_BASE,
            environ,
            require_tls=True,
        )
    except SttError as exc:
        return False, redact_secret(str(exc), (key,))

    req = urllib.request.Request(
        f"{base}/models?pageSize=100",
        method="GET",
        headers={"x-goog-api-key": key},
    )
    try:
        data = _open_json(req, timeout=timeout, no_proxy=False, no_redirect=True, secrets=(key,))
    except SttError as exc:
        msg = str(exc)
        msg = msg.replace("Transcription failed", "Google API key check failed", 1)
        msg = msg.replace("Transcription network error", "Could not reach Gemini API", 1)
        return False, redact_secret(msg, (key,))

    models = data.get("models")
    if not isinstance(models, list):
        return False, "Unexpected response from Gemini API."

    names = {str(item.get("name") or "") for item in models if isinstance(item, dict)}
    target_model = ""
    if model.strip():
        try:
            vendor, parsed_model = parse_stt_spec(model)
            if vendor == "gemini":
                target_model = parsed_model
        except ValueError:
            target_model = ""

    if target_model:
        found = f"models/{target_model}" in names
        if not found and data.get("nextPageToken"):
            check_req = urllib.request.Request(
                f"{base}/models/{target_model}",
                method="GET",
                headers={"x-goog-api-key": key},
            )
            try:
                _open_json(check_req, timeout=timeout, no_proxy=False, no_redirect=True, secrets=(key,))
                found = True
            except SttError:
                found = False
        if found:
            return True, f"Valid Google API key ({len(models)} models; {target_model} ready)"
        return True, f"Valid Google API key ({len(models)} models), but '{target_model}' was not found"

    return True, f"Valid Google API key ({len(models)} models available)"


def _encode_multipart(
    fields: Mapping[str, str],
    file_field: str,
    filename: str,
    data: bytes,
    content_type: str = "audio/wav",
) -> tuple[bytes, str]:
    boundary = f"----freefall-{uuid.uuid4().hex}"
    chunks: list[bytes] = []
    for name, value in fields.items():
        chunks.append(f"--{boundary}\r\n".encode("utf-8"))
        chunks.append(f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode("utf-8"))
        chunks.append(str(value).encode("utf-8"))
        chunks.append(b"\r\n")
    chunks.append(f"--{boundary}\r\n".encode("utf-8"))
    chunks.append(
        f'Content-Disposition: form-data; name="{file_field}"; filename="{filename}"\r\n'
        f"Content-Type: {content_type}\r\n\r\n".encode("utf-8")
    )
    chunks.append(data)
    chunks.append(f"\r\n--{boundary}--\r\n".encode("utf-8"))
    return b"".join(chunks), f"multipart/form-data; boundary={boundary}"


def _open_json(
    req: urllib.request.Request,
    *,
    timeout: float,
    no_proxy: bool,
    no_redirect: bool,
    secrets: Iterable[str],
) -> dict[str, object]:
    handlers: list[urllib.request.BaseHandler] = []
    if no_proxy:
        handlers.append(urllib.request.ProxyHandler({}))
    if no_redirect:
        handlers.append(_NoRedirectHandler())
    if no_proxy or not _proxy_applies(req.full_url):
        handlers.append(_KeepAliveHTTPHandler())
        handlers.append(_KeepAliveHTTPSHandler())
    opener = urllib.request.build_opener(*handlers)
    try:
        with opener.open(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
    except SttError:
        raise
    except urllib.error.HTTPError as exc:
        body = ""
        try:
            raw_err = exc.read(65536)
            body = raw_err.decode("utf-8", errors="replace").strip()
        except Exception:
            pass  # why: the body is only diagnostics — the HTTP error is reported regardless
        finally:
            try:
                exc.close()
            except Exception:
                pass  # why: the response is already consumed — a failed close must not hide the STT error
        redacted_body = redact_secret(body or str(exc.reason), secrets)
        detail = redacted_body
        if body:
            try:
                err_json = json.loads(redacted_body)
                if isinstance(err_json, dict):
                    err_obj = err_json.get("error")
                    if isinstance(err_obj, dict) and err_obj.get("message"):
                        detail = str(err_obj["message"]).strip()
                    elif err_json.get("message"):
                        detail = str(err_json["message"]).strip()
            except json.JSONDecodeError:
                pass  # why: the error body is not JSON — it falls back to the raw text
        detail = redact_secret(detail, secrets)[:300]
        raise SttError(f"Transcription failed (HTTP {exc.code}): {detail}") from None
    except urllib.error.URLError as exc:
        reason = redact_secret(str(exc.reason), secrets)
        raise SttError(f"Transcription network error: {reason}") from None
    except OSError as exc:
        reason = redact_secret(str(exc), secrets)
        raise SttError(f"Transcription failed: {reason}") from None

    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise SttError(f"Invalid JSON response from transcription server: {exc}") from None
    if not isinstance(parsed, dict):
        raise SttError("Unexpected response format from transcription server.")
    return parsed


def transcribe_wav_bytes(
    wav_bytes: bytes,
    stt_spec: str,
    language: str = "",
    env: Mapping[str, str] | None = None,
    timeout: float = 30.0,
) -> str:
    """Transcribe in-memory WAV bytes using the configured STT backend (no temp file)."""
    vendor, model = parse_stt_spec(stt_spec)
    if vendor == "off":
        raise ValueError("Voice input is disabled in Settings (STT = off).")
    if len(wav_bytes) < MIN_WAV_BYTES:
        raise SttError("No speech captured.")

    environ = os.environ if env is None else env
    lang = (language or "").strip()

    if vendor == "openrouter":
        api_key = environ.get("OPENROUTER_API_KEY", "").strip()
        if not api_key:
            raise SttError("Missing OPENROUTER_API_KEY for voice transcription.")
        base = _validate_remote_base_url(
            environ.get("FREEFALL_OPENROUTER_BASE_URL") or OPENROUTER_DEFAULT_BASE,
            environ,
            require_tls=True,
        )
        fields = {"model": model, "response_format": "json"}
        if lang:
            fields["language"] = lang
        body, ctype = _encode_multipart(fields, "file", "audio.wav", wav_bytes)
        req = urllib.request.Request(
            f"{base}/audio/transcriptions",
            data=body,
            method="POST",
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": ctype,
                "HTTP-Referer": "https://freefall.run",
                "X-Title": "Freefall",
            },
        )
        data = _open_json(req, timeout=timeout, no_proxy=False, no_redirect=True, secrets=(api_key,))
        return str(data.get("text") or "").strip()

    if vendor == "openai":
        api_key = environ.get("OPENAI_API_KEY", "").strip()
        if not api_key:
            raise SttError("Missing OPENAI_API_KEY for voice transcription.")
        base = _validate_remote_base_url(
            environ.get("FREEFALL_OPENAI_BASE_URL") or OPENAI_DEFAULT_BASE,
            environ,
            require_tls=True,
        )
        fields = {"model": model, "response_format": "json"}
        if lang:
            fields["language"] = lang
        body, ctype = _encode_multipart(fields, "file", "audio.wav", wav_bytes)
        req = urllib.request.Request(
            f"{base}/audio/transcriptions",
            data=body,
            method="POST",
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": ctype,
            },
        )
        data = _open_json(req, timeout=timeout, no_proxy=False, no_redirect=True, secrets=(api_key,))
        return str(data.get("text") or "").strip()

    if vendor == "openai-compatible":
        api_key = environ.get("OPENAI_COMPATIBLE_API_KEY", "").strip()
        base = _validate_remote_base_url(
            environ.get("FREEFALL_OPENAI_COMPATIBLE_BASE_URL") or OPENAI_COMPAT_DEFAULT_BASE,
            environ,
            require_tls=bool(api_key),
        )
        fields = {"model": model, "response_format": "json"}
        if lang:
            fields["language"] = lang
        body, ctype = _encode_multipart(fields, "file", "audio.wav", wav_bytes)
        headers = {"Content-Type": ctype}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        req = urllib.request.Request(
            f"{base}/audio/transcriptions",
            data=body,
            method="POST",
            headers=headers,
        )
        secrets = (api_key,) if api_key else ()
        data = _open_json(req, timeout=timeout, no_proxy=False, no_redirect=True, secrets=secrets)
        return str(data.get("text") or "").strip()

    if vendor == "whisper-local":
        base = (environ.get("FREEFALL_WHISPER_LOCAL_BASE_URL") or WHISPER_LOCAL_DEFAULT_BASE).rstrip("/")
        if not is_loopback_url(base):
            raise SttError(f"whisper-local URL must use literal loopback 127.0.0.1 or ::1, got {base!r}.")
        fields = {"model": model or LOCAL_DEFAULT_MODEL, "response_format": "json"}
        if lang:
            fields["language"] = lang
        body, ctype = _encode_multipart(fields, "file", "audio.wav", wav_bytes)
        req = urllib.request.Request(
            f"{base}/audio/transcriptions",
            data=body,
            method="POST",
            headers={"Content-Type": ctype},
        )
        data = _open_json(req, timeout=timeout, no_proxy=True, no_redirect=True, secrets=())
        return str(data.get("text") or "").strip()

    if vendor == "gemini":
        api_key = environ.get("GEMINI_API_KEY", "").strip() or environ.get("GOOGLE_API_KEY", "").strip()
        if not api_key:
            raise SttError("Missing GEMINI_API_KEY for voice transcription.")
        base = _validate_remote_base_url(
            environ.get("FREEFALL_GEMINI_BASE_URL") or GEMINI_DEFAULT_BASE,
            environ,
            require_tls=True,
        )
        rest_model = model
        if "transcribe-live" in model.lower():
            try:
                import gemini_live_stt  # noqa: PLC0415

                return gemini_live_stt.transcribe_wav_bytes_live(
                    wav_bytes,
                    model=model,
                    language=lang,
                    env=environ,
                    timeout=min(timeout, 20.0),
                )
            except SttError:
                rest_model = GEMINI_REST_FALLBACK_STT_MODEL
        payload = {
            "contents": [
                {
                    "role": "user",
                    "parts": [
                        {
                            "inline_data": {
                                "mime_type": "audio/wav",
                                "data": base64.b64encode(wav_bytes).decode("ascii"),
                            }
                        },
                        {"text": _gemini_stt_prompt(lang)},
                    ],
                }
            ],
            "generationConfig": _gemini_generation_config(rest_model),
        }
        req = urllib.request.Request(
            f"{base}/models/{rest_model}:generateContent",
            data=json.dumps(payload).encode("utf-8"),
            method="POST",
            headers={
                "x-goog-api-key": api_key,
                "Content-Type": "application/json",
            },
        )
        data = _open_json(req, timeout=timeout, no_proxy=False, no_redirect=True, secrets=(api_key,))
        cut = False
        candidates = data.get("candidates")
        if isinstance(candidates, list):
            for cand in candidates:
                if not isinstance(cand, dict):
                    continue
                is_max = cand.get("finishReason") == "MAX_TOKENS"
                cut = cut or is_max
                content = cand.get("content")
                parts = content.get("parts") if isinstance(content, dict) else None
                if isinstance(parts, list):
                    text = "".join(
                        str(part["text"])
                        for part in parts
                        if isinstance(part, dict) and part.get("text") and not part.get("thought")
                    ).strip()
                    if text:
                        if is_max:
                            raise SttError("Gemini cut off the transcription at the output limit.")
                        return text
        if cut:
            raise SttError("Gemini cut off the transcription at the output limit.")
        return ""

    raise ValueError(f"Unsupported STT vendor '{vendor}'.")


def transcribe_file(
    wav_path: str | Path,
    stt_spec: str,
    language: str = "",
    env: Mapping[str, str] | None = None,
    timeout: float = 30.0,
) -> str:
    """Transcribe a recorded WAV file using the configured STT backend."""
    vendor, _ = parse_stt_spec(stt_spec)
    if vendor == "off":
        raise ValueError("Voice input is disabled in Settings (STT = off).")

    target = Path(wav_path)
    try:
        size = target.stat().st_size
    except OSError as exc:
        raise SttError("No speech captured.") from exc
    if size < MIN_WAV_BYTES:
        raise SttError("No speech captured.")

    return transcribe_wav_bytes(
        target.read_bytes(),
        stt_spec,
        language=language,
        env=env,
        timeout=timeout,
    )
