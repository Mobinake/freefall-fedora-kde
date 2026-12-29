"""Real-time streaming speech-to-text via Gemini Live Transcribe (`BidiGenerateContent`).

Connects to `models/gemini-transcribe-live-1` (or `gemini-3.5-transcribe-live`)
over `v1beta` WebSocket using Hybrid VAD: Freefall's local noise-gated VAD emits
live 16 kHz mono PCM16 chunks as soon as speech starts, displays sub-second
interim transcripts immediately, and sends `audioStreamEnd: true` at speech end
for ~130 ms finalization.

Uses `mode="VERBATIM"` on a persistent session so consecutive turns stay isolated
without cross-turn text concatenation. Never logs or leaks API keys.
"""

from __future__ import annotations

import array
import asyncio
import base64
import collections
import io
import json
import math
import os
import queue
import re
import ssl
import threading
import time
import urllib.parse
import wave
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from typing import Any

import apps_catalog
import voice_stt

DEFAULT_LIVE_STT_MODEL = "gemini-transcribe-live-1"
DEFAULT_WS_BASE = "wss://generativelanguage.googleapis.com"
BIDI_WS_PATH = "/ws/google.ai.generativelanguage.v1beta.GenerativeService.BidiGenerateContent"
SAMPLE_RATE = 16000
CHUNK_BYTES = 3200  # 100 ms of 16 kHz 16-bit LE mono PCM
MAX_VOCAB_TERMS = 400
MAX_VOCAB_TERM_LEN = 48

_LIVE_STT_MODELS = frozenset(
    {
        "gemini-transcribe-live-1",
        "gemini-3.5-transcribe-live",
    }
)

_LANG_TO_BCP47: dict[str, str] = {
    "es": "es-419",
    "en": "en-US",
    "pt": "pt-BR",
    "fr": "fr-FR",
    "de": "de-DE",
    "it": "it-IT",
    "nl": "nl-NL",
    "pl": "pl-PL",
    "ru": "ru-RU",
    "tr": "tr-TR",
    "uk": "uk-UA",
    "ar": "ar-EG",
    "hi": "hi-IN",
    "ja": "ja-JP",
    "ko": "ko-KR",
    "zh": "cmn-Hans-CN",
}

_BASE_CUSTOM_VOCAB: tuple[str, ...] = (
    "Freefall",
    "Telegram",
    "Brave",
    "Brave Origin",
    "Firefox",
    "Dolphin",
    "Kate",
    "Spectacle",
    "Ark",
    "Gwenview",
    "Discover",
    "System Settings",
    "Preferencias del sistema",
    "Monitor del sistema",
    "Plasma System Monitor",
    "Stremio",
    "Obsidian",
    "WhatsApp",
    "YouTube",
    "GitHub",
    "Wikipedia",
    "DuckDuckGo",
    "Fedora",
    "KDE",
    "Documentos",
    "Descargas",
    "Escritorio",
)

_VOCAB_CLEAN_RE = re.compile(r"\s+")


def is_gemini_live_stt_model(model: str) -> bool:
    """Return True if `model` is a BidiGenerateContent-only live transcription model."""
    cleaned = (model or "").strip().removeprefix("models/").lower()
    return cleaned in _LIVE_STT_MODELS or "transcribe-live" in cleaned


def language_codes_for(language: str) -> list[str]:
    """Map short ISO language code (e.g. 'es') to Gemini Live Transcribe BCP-47 list."""
    raw = (language or "").strip().replace("_", "-")
    if not raw or raw.lower() in ("auto", "detect"):
        return []
    if "-" in raw:
        parts = raw.split("-", 1)
        return [f"{parts[0].lower()}-{parts[1].upper()}"]
    mapped = _LANG_TO_BCP47.get(raw.lower())
    return [mapped] if mapped else []


def build_ws_url(base_url: str = "") -> str:
    """Build BidiGenerateContent WebSocket URL from an optional REST/WS base override."""
    raw = (base_url or "").strip().rstrip("/")
    if not raw:
        return f"{DEFAULT_WS_BASE}{BIDI_WS_PATH}"
    parsed = urllib.parse.urlsplit(raw)
    if parsed.scheme in ("ws", "wss") and parsed.path.endswith("BidiGenerateContent"):
        return raw
    if parsed.scheme in ("http", "https") and parsed.hostname:
        ws_scheme = "wss" if parsed.scheme == "https" else "ws"
        port = f":{parsed.port}" if parsed.port else ""
        host = f"[{parsed.hostname}]" if ":" in parsed.hostname else parsed.hostname
        return f"{ws_scheme}://{host}{port}{BIDI_WS_PATH}"
    if parsed.scheme in ("ws", "wss") and parsed.hostname:
        port = f":{parsed.port}" if parsed.port else ""
        host = f"[{parsed.hostname}]" if ":" in parsed.hostname else parsed.hostname
        return f"{parsed.scheme}://{host}{port}{BIDI_WS_PATH}"
    return f"{DEFAULT_WS_BASE}{BIDI_WS_PATH}"


def build_custom_vocabulary(extra: Iterable[str] = (), *, include_apps: bool = True) -> list[str]:
    """Return deduplicated speech-biasing vocabulary for desktop commands and installed apps."""
    seen: set[str] = set()
    terms: list[str] = []

    def _add(raw: str) -> None:
        if len(terms) >= MAX_VOCAB_TERMS:
            return
        cleaned = _VOCAB_CLEAN_RE.sub(" ", (raw or "").strip())
        if not cleaned or len(cleaned) > MAX_VOCAB_TERM_LEN:
            return
        key = cleaned.lower()
        if key in seen:
            return
        seen.add(key)
        terms.append(cleaned)

    for term in _BASE_CUSTOM_VOCAB:
        _add(term)
    for term in extra:
        _add(term)
    if include_apps:
        try:
            for app in apps_catalog.discover_apps():
                _add(app.name)
        except Exception:
            pass  # why: a broken app catalog must not block the custom vocabulary — terms are optional hints
    return terms


def build_setup_message(
    model: str = DEFAULT_LIVE_STT_MODEL,
    *,
    language: str = "",
    custom_vocabulary: Iterable[str] = (),
) -> dict[str, Any]:
    """Build the BidiGenerateContent `setup` message for VERBATIM turn-isolated transcription."""
    cleaned_model = (model or DEFAULT_LIVE_STT_MODEL).strip().removeprefix("models/")
    tx_cfg: dict[str, Any] = {"mode": "VERBATIM"}
    codes = language_codes_for(language)
    if codes:
        tx_cfg["languageCodes"] = codes
    vocab = [t for t in custom_vocabulary if t][:MAX_VOCAB_TERMS]
    if vocab:
        tx_cfg["customVocabulary"] = vocab
    return {
        "setup": {
            "model": f"models/{cleaned_model}",
            "generationConfig": {"responseModalities": ["TEXT"]},
            "inputAudioTranscription": tx_cfg,
        }
    }


def _wav_bytes_to_pcm16(wav_bytes: bytes) -> tuple[bytes, int]:
    """Extract raw mono PCM16 frames and sample rate from WAV bytes."""
    with wave.open(io.BytesIO(wav_bytes), "rb") as reader:
        rate = reader.getframerate()
        if reader.getsampwidth() != 2 or reader.getnchannels() != 1:
            raise voice_stt.SttError("Live transcription requires mono 16-bit PCM WAV audio.")
        pcm = reader.readframes(reader.getnframes())
    if rate not in (8000, 16000):
        raise voice_stt.SttError(f"Unsupported sample rate {rate} Hz for live transcription (expected 8000 or 16000).")
    return pcm, rate


def _ssl_context_for(ws_url: str) -> ssl.SSLContext | None:
    return ssl.create_default_context() if ws_url.startswith("wss://") else None


def _resolve_api_key(env: Mapping[str, str] | None = None) -> str:
    environ = os.environ if env is None else env
    return environ.get("GEMINI_API_KEY", "").strip() or environ.get("GOOGLE_API_KEY", "").strip()


async def _transcribe_pcm_async(
    pcm: bytes,
    *,
    sample_rate: int,
    api_key: str,
    model: str,
    language: str,
    custom_vocabulary: Iterable[str],
    ws_url: str,
    timeout: float,
) -> str:
    try:
        from websockets.asyncio.client import connect  # noqa: PLC0415
    except ImportError as exc:
        raise voice_stt.SttError(f"WebSocket support missing for live transcription: {exc}") from None

    setup = build_setup_message(model, language=language, custom_vocabulary=custom_vocabulary)
    mime = f"audio/pcm;rate={sample_rate}"
    final_parts: list[str] = []
    interim_last = ""

    async with asyncio.timeout(timeout):
        async with connect(
            ws_url,
            ssl=_ssl_context_for(ws_url),
            additional_headers={"x-goog-api-key": api_key},
            max_size=4 << 20,
        ) as ws:
            await ws.send(json.dumps(setup, separators=(",", ":")))
            raw_setup = await ws.recv()
            setup_msg = json.loads(raw_setup)
            if isinstance(setup_msg, dict) and "error" in setup_msg:
                raise voice_stt.SttError(
                    f"Gemini Live STT setup error: {voice_stt.redact_secret(str(setup_msg['error']), (api_key,))}"
                )

            async def _recv() -> None:
                nonlocal interim_last
                while True:
                    raw = await ws.recv()
                    msg = json.loads(raw)
                    if not isinstance(msg, dict):
                        continue
                    sc = msg.get("serverContent") or {}
                    itx = sc.get("interimInputTranscription")
                    if isinstance(itx, dict) and itx.get("text"):
                        interim_last = str(itx["text"])
                    tx = sc.get("inputTranscription")
                    if isinstance(tx, dict) and tx.get("text"):
                        final_parts.append(str(tx["text"]))
                    if sc.get("generationComplete") or sc.get("turnComplete"):
                        return

            recv_task = asyncio.create_task(_recv())
            try:
                for i in range(0, len(pcm), CHUNK_BYTES):
                    chunk = pcm[i : i + CHUNK_BYTES]
                    await ws.send(
                        json.dumps(
                            {
                                "realtimeInput": {
                                    "audio": {
                                        "data": base64.b64encode(chunk).decode("ascii"),
                                        "mimeType": mime,
                                    }
                                }
                            },
                            separators=(",", ":"),
                        )
                    )
                await ws.send(json.dumps({"realtimeInput": {"audioStreamEnd": True}}, separators=(",", ":")))
                await recv_task
            finally:
                if not recv_task.done():
                    recv_task.cancel()
                    await asyncio.gather(recv_task, return_exceptions=True)

    text = "".join(final_parts).strip() or interim_last.strip()
    return text


def transcribe_wav_bytes_live(
    wav_bytes: bytes,
    *,
    model: str = DEFAULT_LIVE_STT_MODEL,
    language: str = "",
    env: Mapping[str, str] | None = None,
    timeout: float = 15.0,
    custom_vocabulary: Iterable[str] | None = None,
) -> str:
    """Transcribe an in-memory WAV buffer through `gemini-transcribe-live-1` over WebSocket."""
    environ = os.environ if env is None else env
    api_key = _resolve_api_key(environ)
    if not api_key:
        raise voice_stt.SttError("Missing GEMINI_API_KEY for live voice transcription.")
    pcm, rate = _wav_bytes_to_pcm16(wav_bytes)
    if not pcm:
        return ""
    base = environ.get("FREEFALL_GEMINI_BASE_URL", "")
    if base:
        voice_stt._validate_remote_base_url(base, environ, require_tls=True)
    ws_url = build_ws_url(base)
    vocab = list(custom_vocabulary) if custom_vocabulary is not None else build_custom_vocabulary()
    try:
        return asyncio.run(
            _transcribe_pcm_async(
                pcm,
                sample_rate=rate,
                api_key=api_key,
                model=model,
                language=language,
                custom_vocabulary=vocab,
                ws_url=ws_url,
                timeout=timeout,
            )
        )
    except voice_stt.SttError:
        raise
    except Exception as exc:
        safe = voice_stt.redact_secret(f"{type(exc).__name__}: {exc}", (api_key,))
        raise voice_stt.SttError(f"Gemini Live STT failed: {safe}") from None


PROACTIVE_REFRESH_S = 510.0  # reconnect before Gemini's 10-minute session cap
RECONNECT_BACKOFF_S = 0.5
FLUSH_TIMEOUT_S = 2.5
_CONT_ACTIVE_RMS_FLOOR = 0.008


def _pcm16_rms(pcm: bytes) -> float:
    """Return AC-coupled normalized RMS in [0.0, 1.0] for little-endian PCM16 bytes."""
    usable = len(pcm) - (len(pcm) % 2)
    if usable <= 0:
        return 0.0
    samples = array.array("h")
    samples.frombytes(pcm[:usable])
    count = len(samples)
    if count == 0:
        return 0.0
    inv = 1.0 / 32768.0
    mean = sum(samples) * inv / count
    mean_sq = sum((s * inv - mean) ** 2 for s in samples) / count
    return min(1.0, max(0.0, math.sqrt(mean_sq)))


@dataclass(frozen=True)
class _StreamCmd:
    kind: str  # "begin" | "pcm" | "raw" | "end" | "flush" | "cancel" | "stop"
    gen: int = 0
    utt_seq: int = 0
    data: bytes = b""
    peak_rms: float = 0.0
    speech_ms: int = 0


class GeminiLiveSttStream:
    """Persistent WebSocket streaming STT worker with Hybrid VAD and REST fallback hooks.

    In `continuous=True` mode (default for Live Drive), raw 16 kHz PCM16 frames are
    batched to 100 ms chunks and streamed continuously to `gemini-transcribe-live-1`
    so the server-side VAD captures soft leading words with zero clipping and rejects
    pure background noise natively. Local VAD optionally calls `flush_turn()` to send
    `audioStreamEnd: true` for faster end-of-turn finalization.
    """

    def __init__(
        self,
        *,
        api_key: str,
        model: str = DEFAULT_LIVE_STT_MODEL,
        language: str = "",
        base_url: str = "",
        continuous: bool = True,
        custom_vocabulary: Iterable[str] | None = None,
        on_interim: Callable[[int, int, str, float, int], None] | None = None,
        on_final: Callable[[int, int, str, float, int], None] | None = None,
        on_error: Callable[[int, int, str], None] | None = None,
        on_fallback: Callable[[int, int, bytes, float, int], None] | None = None,
        on_log: Callable[[str], None] | None = None,
    ) -> None:
        self._api_key = (api_key or "").strip()
        self._model = (model or DEFAULT_LIVE_STT_MODEL).strip().removeprefix("models/")
        self._language = (language or "").strip()
        self._ws_url = build_ws_url(base_url)
        self._continuous = bool(continuous)
        self._vocab = list(custom_vocabulary) if custom_vocabulary is not None else build_custom_vocabulary()
        self._on_interim = on_interim
        self._on_final = on_final
        self._on_error = on_error
        self._on_fallback = on_fallback
        self._on_log = on_log

        self._queue: queue.Queue[_StreamCmd] = queue.Queue()
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._cancelled: set[int] = set()
        self._active_gen = 0
        self._active_seq = 0
        self._peak_rms = 0.0
        self._speech_ms = 0

    @property
    def continuous(self) -> bool:
        return self._continuous

    @property
    def is_running(self) -> bool:
        with self._lock:
            return self._thread is not None and self._thread.is_alive() and not self._stop_event.is_set()

    def _log(self, msg: str) -> None:
        if self._on_log is not None:
            try:
                self._on_log(voice_stt.redact_secret(msg, (self._api_key,)))
            except Exception:
                pass  # why: a failing log sink must not interrupt the STT session

    def start(self) -> bool:
        with self._lock:
            if not self._api_key:
                return False
            if self._thread is not None and self._thread.is_alive():
                return True
            self._stop_event.clear()
            self._cancelled.clear()
            thread = threading.Thread(
                target=self._run_thread,
                name="freefall-gemini-live-stt",
                daemon=True,
            )
            self._thread = thread
            thread.start()
            return True

    def stop(self) -> None:
        self._stop_event.set()
        self._queue.put(_StreamCmd("stop"))
        with self._lock:
            thread = self._thread
            self._thread = None
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=2.0)

    def begin_turn(self, gen: int, utt_seq: int) -> None:
        if self._stop_event.is_set():
            return
        self._queue.put(_StreamCmd("begin", gen=gen, utt_seq=utt_seq))

    def push_pcm(self, gen: int, utt_seq: int, pcm: bytes) -> None:
        if not pcm or self._stop_event.is_set():
            return
        self._queue.put(_StreamCmd("pcm", gen=gen, utt_seq=utt_seq, data=pcm))

    def push_continuous_pcm(self, gen: int, pcm: bytes) -> None:
        """Queue raw 16 kHz PCM16 audio for continuous server-VAD streaming (non-blocking)."""
        if not pcm or self._stop_event.is_set():
            return
        self._queue.put(_StreamCmd("raw", gen=gen, data=pcm))

    def flush_turn(self, gen: int, utt_seq: int, peak_rms: float, speech_ms: int) -> None:
        """Hint immediate turn finalization (`audioStreamEnd: true`) during continuous streaming."""
        if self._stop_event.is_set():
            return
        self._queue.put(
            _StreamCmd("flush", gen=gen, utt_seq=utt_seq, peak_rms=float(peak_rms), speech_ms=int(speech_ms))
        )

    def end_turn(self, gen: int, utt_seq: int, peak_rms: float, speech_ms: int) -> None:
        if self._stop_event.is_set():
            return
        self._queue.put(_StreamCmd("end", gen=gen, utt_seq=utt_seq, peak_rms=float(peak_rms), speech_ms=int(speech_ms)))

    def cancel_turn(self, utt_seq: int) -> None:
        with self._lock:
            self._cancelled.add(utt_seq)
            if len(self._cancelled) > 32:
                self._cancelled.clear()
                self._cancelled.add(utt_seq)
        self._queue.put(_StreamCmd("cancel", utt_seq=utt_seq))

    def _is_cancelled(self, utt_seq: int) -> bool:
        with self._lock:
            return utt_seq in self._cancelled

    def _run_thread(self) -> None:
        try:
            asyncio.run(self._loop())
        except Exception as exc:
            self._log(f"Gemini Live STT worker exited: {type(exc).__name__}: {exc}")

    async def _connect_ws(self):
        from websockets.asyncio.client import connect  # noqa: PLC0415

        t0 = time.monotonic()
        ws = await connect(
            self._ws_url,
            ssl=_ssl_context_for(self._ws_url),
            additional_headers={"x-goog-api-key": self._api_key},
            max_size=4 << 20,
        )
        setup = build_setup_message(
            self._model,
            language=self._language,
            custom_vocabulary=self._vocab,
        )
        await ws.send(json.dumps(setup, separators=(",", ":")))
        async with asyncio.timeout(10.0):
            raw = await ws.recv()
        msg = json.loads(raw)
        if isinstance(msg, dict) and "error" in msg:
            await ws.close()
            raise voice_stt.SttError(f"Setup error: {msg['error']}")
        dt_ms = (time.monotonic() - t0) * 1000.0
        self._log(f"Gemini Live STT connected ({self._model}, {dt_ms:.0f}ms)")
        return ws

    async def _send_pcm_chunked(self, ws, pcm: bytes) -> None:
        for i in range(0, len(pcm), CHUNK_BYTES):
            chunk = pcm[i : i + CHUNK_BYTES]
            await ws.send(
                json.dumps(
                    {
                        "realtimeInput": {
                            "audio": {
                                "data": base64.b64encode(chunk).decode("ascii"),
                                "mimeType": f"audio/pcm;rate={SAMPLE_RATE}",
                            }
                        }
                    },
                    separators=(",", ":"),
                )
            )

    async def _loop(self) -> None:
        ws = None
        recv_task: asyncio.Task | None = None
        connected_at = 0.0
        last_reconnect_attempt = 0.0
        raw_buf = bytearray()
        turn_pcm = bytearray()
        turn_final_parts: list[str] = []
        turn_interim = ""
        turn_active = False
        turn_waiting_end = False
        turn_gen = 0
        turn_seq = 0
        synth_seq = 1_000_000
        turn_peak = 0.0
        turn_ms = 0
        last_gen = 0
        server_turn_open = False
        flush_sent_at = 0.0
        cont_chunks: collections.deque[tuple[float, int]] = collections.deque(maxlen=60)
        pending_turns: collections.deque[tuple[int, int, float, int]] = collections.deque()

        def _continuous_metrics(final_text: str) -> tuple[float, int]:
            peak = max((r for r, _ in cont_chunks), default=0.0)
            active_ms = sum(ms for r, ms in cont_chunks if r >= _CONT_ACTIVE_RMS_FLOOR)
            if active_ms == 0 and final_text:
                active_ms = max(250, len(final_text.split()) * 250)
            return peak, active_ms

        async def _close_ws() -> None:
            nonlocal ws, recv_task, connected_at, server_turn_open, turn_waiting_end, flush_sent_at
            old_ws, ws = ws, None
            old_task, recv_task = recv_task, None
            connected_at = 0.0
            server_turn_open = False
            turn_waiting_end = False
            flush_sent_at = 0.0
            if old_task is not None:
                old_task.cancel()
                await asyncio.gather(old_task, return_exceptions=True)
            if old_ws is not None:
                try:
                    await old_ws.close()
                except Exception:
                    pass  # why: the previous socket is being replaced — close errors are irrelevant

        def _emit_final(g: int, s: int, text: str, peak: float, ms: int) -> None:
            if self._is_cancelled(s) or self._on_final is None:
                return
            try:
                self._on_final(g, s, text, peak, ms)
            except Exception:
                pass  # why: a raising UI callback must not kill the receive loop

        def _emit_fallback(g: int, s: int, pcm: bytes, peak: float, ms: int) -> None:
            if self._is_cancelled(s) or not pcm or self._on_fallback is None:
                return
            try:
                buf = io.BytesIO()
                with wave.open(buf, "wb") as wf:
                    wf.setnchannels(1)
                    wf.setsampwidth(2)
                    wf.setframerate(SAMPLE_RATE)
                    wf.writeframes(pcm)
                self._on_fallback(g, s, buf.getvalue(), peak, ms)
            except Exception:
                pass  # why: a raising fallback callback must not kill the receive loop

        async def _ensure_ws(*, respect_backoff: bool = False) -> Any:
            nonlocal ws, recv_task, connected_at, last_reconnect_attempt
            if ws is not None:
                return ws
            now = time.monotonic()
            if respect_backoff and (now - last_reconnect_attempt) < RECONNECT_BACKOFF_S:
                return None
            last_reconnect_attempt = now
            ws = await self._connect_ws()
            connected_at = time.monotonic()
            recv_task = asyncio.create_task(_reader(ws))
            return ws

        async def _reader(active_ws) -> None:
            nonlocal ws, turn_interim, turn_waiting_end, turn_active, synth_seq, connected_at
            nonlocal server_turn_open, flush_sent_at, turn_peak, turn_ms
            try:
                while not self._stop_event.is_set():
                    raw = await active_ws.recv()
                    msg = json.loads(raw)
                    if not isinstance(msg, dict):
                        continue
                    if "goAway" in msg:
                        self._log("Gemini Live STT received goAway; will reconnect")
                        break
                    if "error" in msg:
                        err_txt = voice_stt.redact_secret(str(msg["error"]), (self._api_key,))
                        self._log(f"Gemini Live STT server error: {err_txt}")
                        if pending_turns:
                            g, s, _p, _m = pending_turns.popleft()
                            if self._on_error is not None and not self._is_cancelled(s):
                                self._on_error(g, s, err_txt)
                        continue
                    sc = msg.get("serverContent") or {}
                    itx = sc.get("interimInputTranscription")
                    if isinstance(itx, dict) and itx.get("text"):
                        text = str(itx["text"]).strip()
                        if text:
                            server_turn_open = True
                        emit_g = turn_gen if turn_active else last_gen
                        emit_s = turn_seq if turn_active else synth_seq
                        if text and not self._is_cancelled(emit_s):
                            turn_interim = text
                            if self._on_interim is not None:
                                try:
                                    self._on_interim(emit_g, emit_s, text, turn_peak, turn_ms)
                                except Exception:
                                    pass  # why: a raising interim callback must not kill the receive loop
                    tx = sc.get("inputTranscription")
                    if isinstance(tx, dict) and tx.get("text"):
                        server_turn_open = True
                        turn_final_parts.append(str(tx["text"]))
                    if sc.get("generationComplete") or sc.get("turnComplete"):
                        final_text = "".join(turn_final_parts).strip() or turn_interim.strip()
                        turn_final_parts.clear()
                        turn_interim = ""
                        server_turn_open = False
                        turn_waiting_end = False
                        flush_sent_at = 0.0
                        turn_active = False
                        if pending_turns:
                            g, s, p, m = pending_turns.popleft()
                            if self._continuous and (p <= 0.0 or m <= 0):
                                cp, cm = _continuous_metrics(final_text)
                                p = max(p, cp)
                                m = max(m, cm)
                            if final_text or not self._continuous:
                                _emit_final(g, s, final_text, p, m)
                        elif final_text:
                            if self._continuous and not turn_seq:
                                emit_s = synth_seq
                                synth_seq += 1
                            else:
                                emit_s = turn_seq or synth_seq
                                synth_seq += 1
                            emit_p, emit_m = turn_peak, turn_ms
                            if self._continuous and (emit_p <= 0.0 or emit_m <= 0):
                                cp, cm = _continuous_metrics(final_text)
                                emit_p = max(emit_p, cp)
                                emit_m = max(emit_m, cm)
                            _emit_final(turn_gen or last_gen, emit_s, final_text, emit_p, emit_m)
                        if self._continuous and final_text:
                            turn_peak = 0.0
                            turn_ms = 0
                            cont_chunks.clear()
            except asyncio.CancelledError:
                return
            except Exception as exc:
                self._log(f"Gemini Live STT connection closed: {type(exc).__name__}: {exc}")
            finally:
                if ws is active_ws:
                    ws = None
                    connected_at = 0.0
                    server_turn_open = False
                    turn_waiting_end = False
                    flush_sent_at = 0.0
                # why: close the socket explicitly on goAway/exit so stale connections do not leak.
                try:
                    await active_ws.close()
                except Exception:
                    pass  # why: the socket may already be closed by the peer — close is best-effort

        # Pre-warm once at session start so first spoken syllable incurs zero handshake lag.
        try:
            await _ensure_ws()
        except Exception as exc:
            self._log(f"Gemini Live STT pre-warm failed (will retry on speech): {type(exc).__name__}: {exc}")

        try:
            while not self._stop_event.is_set():
                # Guard against a hung flush if the server drops or ignores audioStreamEnd on silence.
                if (
                    self._continuous
                    and turn_waiting_end
                    and flush_sent_at > 0.0
                    and (time.monotonic() - flush_sent_at) >= FLUSH_TIMEOUT_S
                ):
                    self._log("Gemini Live STT flush timed out; clearing stale pending turn")
                    turn_waiting_end = False
                    flush_sent_at = 0.0
                    server_turn_open = False
                    if pending_turns:
                        pending_turns.popleft()

                # Proactively refresh idle connection before Gemini's 10-minute session cap.
                if (
                    self._continuous
                    and ws is not None
                    and connected_at > 0.0
                    and (time.monotonic() - connected_at) >= PROACTIVE_REFRESH_S
                    and not turn_active
                    and not pending_turns
                ):
                    self._log("Gemini Live STT proactive session refresh")
                    await _close_ws()
                    try:
                        await _ensure_ws()
                    except Exception as exc:
                        self._log(f"Gemini Live STT refresh failed: {type(exc).__name__}: {exc}")

                try:
                    cmd = await asyncio.to_thread(self._queue.get, True, 0.05 if turn_waiting_end else 0.25)
                except queue.Empty:
                    continue

                if cmd.kind == "stop":
                    break

                if cmd.kind == "cancel":
                    # Drop cancelled turn from pending queue and close WS so server-buffered audio cannot bleed
                    # into the next utterance.
                    kept = [item for item in pending_turns if item[1] != cmd.utt_seq]
                    pending_turns.clear()
                    pending_turns.extend(kept)
                    raw_buf.clear()
                    cont_chunks.clear()
                    if cmd.utt_seq == turn_seq or self._continuous:
                        turn_interim = ""
                        turn_final_parts.clear()
                        turn_pcm.clear()
                        turn_active = False
                        turn_waiting_end = False
                        server_turn_open = False
                        flush_sent_at = 0.0
                        await _close_ws()
                    continue

                if cmd.kind == "raw":
                    if cmd.gen:
                        last_gen = cmd.gen
                    raw_buf.extend(cmd.data)
                    if len(raw_buf) < CHUNK_BYTES:
                        continue
                    payload_pcm = bytes(raw_buf)
                    raw_buf.clear()
                    chunk_rms = _pcm16_rms(payload_pcm)
                    chunk_ms = int(round((len(payload_pcm) / 2) * 1000.0 / SAMPLE_RATE))
                    cont_chunks.append((chunk_rms, chunk_ms))
                    try:
                        active_ws = await _ensure_ws(respect_backoff=True)
                        if active_ws is not None:
                            await self._send_pcm_chunked(active_ws, payload_pcm)
                    except Exception as exc:
                        self._log(f"Gemini Live STT stream send error: {type(exc).__name__}: {exc}")
                        await _close_ws()
                    continue

                if cmd.kind == "flush":
                    if cmd.gen:
                        last_gen = cmd.gen
                    turn_peak = max(turn_peak, cmd.peak_rms)
                    turn_ms = max(turn_ms, cmd.speech_ms)
                    if raw_buf and ws is not None:
                        leftover = bytes(raw_buf)
                        raw_buf.clear()
                        chunk_rms = _pcm16_rms(leftover)
                        chunk_ms = int(round((len(leftover) / 2) * 1000.0 / SAMPLE_RATE))
                        cont_chunks.append((chunk_rms, chunk_ms))
                        try:
                            await self._send_pcm_chunked(ws, leftover)
                        except Exception:
                            await _close_ws()
                    # why: only send audioStreamEnd when the server actually opened a turn;
                    # flushing after server VAD already finalized causes deadlocks/stale pending turns.
                    if ws is not None and not turn_waiting_end and server_turn_open:
                        turn_waiting_end = True
                        flush_sent_at = time.monotonic()
                        pending_turns.append((cmd.gen, cmd.utt_seq, cmd.peak_rms, cmd.speech_ms))
                        try:
                            await ws.send(
                                json.dumps({"realtimeInput": {"audioStreamEnd": True}}, separators=(",", ":"))
                            )
                        except Exception as exc:
                            self._log(f"Gemini Live STT flush failed: {type(exc).__name__}: {exc}")
                            if pending_turns:
                                pending_turns.pop()
                            await _close_ws()
                            turn_waiting_end = False
                            flush_sent_at = 0.0
                    elif not server_turn_open:
                        turn_active = False
                    continue

                if cmd.kind == "begin":
                    if self._continuous:
                        # why: continuous server VAD may already have transcribed leading words before
                        # local VAD fires speech_start; never wipe partial/final buffers here.
                        turn_gen = cmd.gen
                        last_gen = cmd.gen
                        turn_seq = cmd.utt_seq
                        turn_active = True
                        try:
                            # why: explicit speech onset must reconnect immediately even right after cancel_turn;
                            # backoff applies only to the continuous background `raw` frame stream.
                            await _ensure_ws()
                        except Exception as exc:
                            self._log(f"Gemini Live STT reconnect failed: {type(exc).__name__}: {exc}")
                        continue
                    if turn_waiting_end and pending_turns:
                        await asyncio.sleep(0.05)
                    turn_gen = cmd.gen
                    last_gen = cmd.gen
                    turn_seq = cmd.utt_seq
                    turn_peak = 0.0
                    turn_ms = 0
                    turn_active = True
                    turn_waiting_end = False
                    flush_sent_at = 0.0
                    turn_pcm.clear()
                    turn_final_parts.clear()
                    turn_interim = ""
                    try:
                        await _ensure_ws()
                    except Exception as exc:
                        self._log(f"Gemini Live STT reconnect failed: {type(exc).__name__}: {exc}")
                    continue

                if cmd.kind == "pcm":
                    if self._continuous:
                        continue
                    if cmd.utt_seq != turn_seq or self._is_cancelled(cmd.utt_seq):
                        continue
                    turn_pcm.extend(cmd.data)
                    try:
                        active_ws = await _ensure_ws()
                        await self._send_pcm_chunked(active_ws, cmd.data)
                    except Exception as exc:
                        self._log(f"Gemini Live STT send error: {type(exc).__name__}: {exc}")
                        await _close_ws()
                    continue

                if cmd.kind == "end":
                    if cmd.utt_seq != turn_seq or self._is_cancelled(cmd.utt_seq):
                        continue
                    turn_peak = cmd.peak_rms
                    turn_ms = cmd.speech_ms
                    saved_pcm = bytes(turn_pcm)
                    turn_pcm.clear()
                    if ws is None and saved_pcm:
                        _emit_fallback(cmd.gen, cmd.utt_seq, saved_pcm, cmd.peak_rms, cmd.speech_ms)
                        turn_active = False
                        continue
                    if ws is None:
                        _emit_final(cmd.gen, cmd.utt_seq, "", cmd.peak_rms, cmd.speech_ms)
                        turn_active = False
                        continue
                    pending_turns.append((cmd.gen, cmd.utt_seq, cmd.peak_rms, cmd.speech_ms))
                    turn_waiting_end = True
                    try:
                        await ws.send(json.dumps({"realtimeInput": {"audioStreamEnd": True}}, separators=(",", ":")))
                    except Exception as exc:
                        self._log(f"Gemini Live STT audioStreamEnd failed: {type(exc).__name__}: {exc}")
                        if pending_turns:
                            pending_turns.pop()
                        await _close_ws()
                        _emit_fallback(cmd.gen, cmd.utt_seq, saved_pcm, cmd.peak_rms, cmd.speech_ms)
                        turn_active = False
                        turn_waiting_end = False
                    continue
        finally:
            await _close_ws()
