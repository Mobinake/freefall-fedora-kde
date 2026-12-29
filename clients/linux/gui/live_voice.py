"""Always-on live voice capture, fast adaptive VAD, streaming action extraction, and TTS wrapper.

Pure Python standard library module (no numpy, no PySide6) so audio framing,
VAD transitions, mid-utterance action extraction, hallucination filtering,
barge-in stop detection, and TTS management can be tested deterministically
without hardware or a display.
"""

from __future__ import annotations

import array
import collections
import io
import math
import re
import shutil
import subprocess
import sys
import threading
import unicodedata
import wave
from collections.abc import Callable
from dataclasses import dataclass

import ten_vad_backend
import tts_engine

SAMPLE_RATE = 16000
CHANNELS = 1
SAMPLE_WIDTH = 2
FRAME_MS = 30
FRAME_SAMPLES = 480
FRAME_BYTES = 960

_NON_WORD_RE = re.compile(r"[^\w\s]+", re.UNICODE)
_WHITESPACE_RE = re.compile(r"\s+")
_STDERR_TAIL_BYTES = 1024

_SILENCE_HALLUCINATIONS = frozenset(
    {
        "thank you",
        "thanks for watching",
        "subtitles by",
        "you",
        "gracias",
        "suscribete",
        "subscribete",
        "amara org",
    }
)

_NON_SPEECH_TAG_RE = re.compile(r"^\s*[\[\(<][^\]\)>]+[\]\)>]\s*$")

_FILLER_NOISE_PHRASES = frozenset(
    {
        "eh",
        "ehh",
        "uh",
        "uhh",
        "um",
        "umm",
        "mm",
        "mmm",
        "hmm",
        "hm",
        "ah",
        "ahh",
        "oh",
        "ohh",
        "aja",
        "jaja",
        "jajaja",
        "haha",
        "hahaha",
        "jeje",
        "este",
        "bueno",
        "pues",
        "okey",
        "okay",
        "ok",
        "vale",
        "ya",
        "si",
        "no",
        "oye",
        "che",
        "mira",
        "hola",
        "gracias",
        "thank you",
        "you",
    }
)

_STOP_COMMANDS = frozenset(
    {
        "stop",
        "cancel",
        "para",
        "detente",
        "detener",
        "frena",
        "cancela",
        "cancelar",
        "espera",
        "basta",
        "callate",
        "para ya",
        "stop now",
        "freefall stop",
        "freefall para",
    }
)

_SEQUENTIAL_CONNECTORS = frozenset(
    {
        "y",
        "e",
        "luego",
        "despues",
        "entonces",
        "tambien",
        "and",
        "then",
    }
)

_CLAUSE_BOUNDARY_RE = re.compile(
    r"(?:(?:(?<!\d)\.(?!\d)|[,;?!])+|\s+(?:y|e|luego|despu[eé]s|entonces|tambi[eé]n|and|then)(?:\s+|$))",
    re.IGNORECASE,
)

_LEADING_TRIM_RE = re.compile(
    r"^(?:[\s.,;?!]+|(?:y|e|luego|despu[eé]s|entonces|tambi[eé]n|and|then)(?:\s+|$))+",
    re.IGNORECASE,
)

_ACTION_SINGLE_VERBS = frozenset(
    {
        # Spanish imperative / infinitive / common speech variants
        "abri",
        "abre",
        "abrir",
        "busca",
        "busque",
        "buscar",
        "cerra",
        "cierra",
        "cerrar",
        "hace",
        "haz",
        "hacer",
        "clic",
        "click",
        "toca",
        "apreta",
        "escribi",
        "escribe",
        "escribir",
        "baja",
        "subi",
        "sube",
        "scrollea",
        "scroll",
        "pone",
        "pon",
        "reproduci",
        "entra",
        "anda",
        "volve",
        "atras",
        "copia",
        "pega",
        "hablame",
        "decime",
        "dime",
        "respondeme",
        "contame",
        "explicame",
        # English
        "open",
        "search",
        "type",
        "close",
        "play",
        "speak",
        "answer",
    }
)

_ACTION_TWO_WORD_VERBS = frozenset(
    {
        "ve a",
        "ir a",
        "go to",
        "tell me",
        "hace clic",
        "hace click",
        "haz clic",
        "haz click",
    }
)

_STANDALONE_SINGLE_COMMANDS = frozenset(
    {
        "atras",
        "baja",
        "sube",
        "subi",
        "cerrar",
        "scroll",
        *_STOP_COMMANDS,
    }
)

_DANGLING_TAIL_WORDS = frozenset(
    {
        "a",
        "al",
        "en",
        "de",
        "del",
        "el",
        "la",
        "los",
        "las",
        "un",
        "una",
        "con",
        "para",
        "por",
        "que",
        "to",
        "in",
        "on",
        "the",
        "an",
        "for",
        "of",
        *_SEQUENTIAL_CONNECTORS,
    }
)

_INCOMPLETE_CLAUSE_TAIL_WORDS = _DANGLING_TAIL_WORDS | frozenset(
    {
        "o",
        "or",
        "pero",
        "but",
        "porque",
        "because",
        "si",
        "if",
        "cuando",
        "when",
        "mientras",
        "while",
        "hasta",
        "until",
        "aunque",
        "although",
        "sin",
        "with",
        "from",
    }
)


def _normalize_phrase(text: str) -> str:
    """Lowercase, strip combining accents and punctuation, and collapse whitespace."""
    decomposed = unicodedata.normalize("NFKD", text or "")
    no_marks = "".join(ch for ch in decomposed if unicodedata.category(ch) != "Mn")
    no_punct = _NON_WORD_RE.sub(" ", no_marks.lower())
    return _WHITESPACE_RE.sub(" ", no_punct).strip()


def _normalize_words(text: str) -> list[str]:
    norm = _normalize_phrase(text)
    return norm.split() if norm else []


DC_OFFSET_REJECT_THRESHOLD = 0.25
_HPF_ALPHA = 0.955  # ~120 Hz first-order high-pass at 16 kHz


def _rms_to_db(rms: float) -> float:
    return 20.0 * math.log10(max(rms, 1e-6))


def _highpass_samples(samples: array.array, prev_x: float, prev_y: float) -> tuple[list[float], float, float]:
    """Apply first-order ~120 Hz high-pass filter to attenuate AC/fan rumble and DC drift."""
    inv_scale = 1.0 / 32768.0
    out: list[float] = []
    px = prev_x
    py = prev_y
    alpha = _HPF_ALPHA
    for raw in samples:
        x = raw * inv_scale
        y = alpha * (py + x - px)
        out.append(y)
        px = x
        py = y
    return out, px, py


def _zcr_of_floats(vals: list[float]) -> float:
    """Return zero-crossing rate in [0.0, 1.0] across a filtered frame."""
    n = len(vals)
    if n < 2:
        return 0.0
    crossings = 0
    prev_pos = vals[0] >= 0.0
    for v in vals[1:]:
        pos = v >= 0.0
        if pos != prev_pos:
            crossings += 1
            prev_pos = pos
    return crossings / (n - 1)


def pcm_zcr(frame: bytes) -> float:
    """Return zero-crossing rate in [0.0, 1.0] for AC-centered little-endian PCM16 audio."""
    usable = len(frame) - (len(frame) % SAMPLE_WIDTH)
    if usable < SAMPLE_WIDTH * 2:
        return 0.0
    samples = array.array("h")
    samples.frombytes(frame[:usable])
    if sys.byteorder != "little":
        samples.byteswap()
    mean = sum(samples) / len(samples)
    crossings = 0
    prev_pos = (samples[0] - mean) >= 0.0
    for s in samples[1:]:
        pos = (s - mean) >= 0.0
        if pos != prev_pos:
            crossings += 1
            prev_pos = pos
    return crossings / (len(samples) - 1)


def pcm_stats(frame: bytes) -> tuple[float, float]:
    """Return (ac_rms, mean) normalized by 32768.0 for little-endian PCM16 audio."""
    usable = len(frame) - (len(frame) % SAMPLE_WIDTH)
    if usable <= 0:
        return (0.0, 0.0)
    samples = array.array("h")
    samples.frombytes(frame[:usable])
    if sys.byteorder != "little":
        samples.byteswap()
    count = len(samples)
    if count == 0:
        return (0.0, 0.0)
    inv_scale = 1.0 / 32768.0
    mean = sum(samples) * inv_scale / count
    mean_sq = sum((s * inv_scale - mean) ** 2 for s in samples) / count
    rms = math.sqrt(mean_sq)
    if rms < 0.0:
        rms = 0.0
    elif rms > 1.0:
        rms = 1.0
    return (rms, mean)


def pcm_rms(frame: bytes) -> float:
    """Return AC-coupled normalized RMS amplitude in [0.0, 1.0] for little-endian PCM16 audio."""
    return pcm_stats(frame)[0]


def pcm_to_wav_bytes(pcm: bytes, sample_rate: int = SAMPLE_RATE) -> bytes:
    """Wrap raw PCM16 mono bytes in a standard RIFF/WAVE container."""
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wav_file:
        wav_file.setnchannels(CHANNELS)
        wav_file.setsampwidth(SAMPLE_WIDTH)
        wav_file.setframerate(sample_rate)
        wav_file.writeframes(pcm)
    return buf.getvalue()


@dataclass(frozen=True)
class VadConfig:
    """Tuning parameters for the fast adaptive energy + speech-likeness VAD state machine."""

    min_speech_rms: float = 0.012
    speech_ratio: float = 2.8
    echo_min_rms: float = 0.22
    echo_ratio: float = 6.0
    noise_alpha: float = 0.05
    noise_floor_init: float = 0.006
    noise_floor_min: float = 0.002
    noise_floor_max: float = 0.08
    pre_roll_frames: int = 10
    onset_frames: int = 3
    silence_frames: int = 22
    min_speech_frames: int = 7
    max_utterance_frames: int = 833
    interim_min_speech_frames: int = 15
    interim_pause_frames: int = 6
    interim_interval_frames: int = 50
    warmup_frames: int = 14
    dc_cooldown_frames: int = 4
    echo_cooldown_frames: int = 12
    noise_escape_frames: int = 25
    noise_escape_db: float = 10.0
    noise_steady_db: float = 6.0
    flat_noise_escape_frames: int = 40
    flat_noise_steady_db: float = 4.5
    zcr_min: float = 0.012
    zcr_max: float = 0.45
    zcr_gate_enabled: bool = True
    frame_ms: int = FRAME_MS
    vad_backend: str = "energy"
    ten_vad_threshold: float = 0.5


@dataclass(frozen=True)
class VadEvent:
    """Per-frame output emitted by `VadStateMachine.feed`."""

    level: float
    speaking: bool
    speech_started: bool
    utterance_pcm: bytes | None
    peak_rms: float
    speech_ms: int
    interim_pcm: bytes | None = None
    stream_pcm: bytes | None = None
    zcr: float = 0.0
    speech_discarded: bool = False


class VadStateMachine:
    """Adaptive high-pass + ZCR-gated VAD with pre-roll, steady-noise escape, echo tail, and streaming hooks."""

    def __init__(
        self,
        config: VadConfig | None = None,
        *,
        backend: ten_vad_backend.VadBackend | None = None,
    ) -> None:
        self.config = config if config is not None else VadConfig()
        if backend is not None:
            self._backend: ten_vad_backend.VadBackend | None = backend
        elif self.config.vad_backend in ("auto", "ten-vad"):
            _, self._backend = ten_vad_backend.select_vad_backend(self.config.vad_backend)
        else:
            self._backend = None
        self.noise_floor = max(
            self.config.noise_floor_min,
            min(self.config.noise_floor_max, self.config.noise_floor_init),
        )
        self._muted = False
        self._echo_suppressed = False
        self._echo_cooldown_remaining = 0
        self._pre_roll: collections.deque[bytes] = collections.deque(maxlen=max(0, self.config.pre_roll_frames))
        self._onset_buf: list[bytes] = []
        self._onset_peak = 0.0
        self._utterance: list[bytes] = []
        self._speaking = False
        self._active_frames = 0
        self._silence_frames = 0
        self._peak_rms = 0.0
        self._frames_since_interim = 0
        self._last_interim_active_frames = 0
        self._interim_sent_on_pause = False
        self._warmup_remaining = max(0, self.config.warmup_frames)
        self._dc_cooldown_remaining = 0
        self._hpf_prev_x = 0.0
        self._hpf_prev_y = 0.0
        self._steady_frames = 0
        self._steady_lo_db = 0.0
        self._steady_hi_db = 0.0
        self._flat_frames = 0
        self._flat_lo_db = 0.0
        self._flat_hi_db = 0.0
        if self._backend is not None:
            self._backend.reset()

    @property
    def muted(self) -> bool:
        return self._muted

    @property
    def echo_suppressed(self) -> bool:
        return self._echo_suppressed or self._echo_cooldown_remaining > 0

    @property
    def speaking(self) -> bool:
        return self._speaking

    @property
    def uses_neural_backend(self) -> bool:
        return self._backend is not None

    def _effective_silence_frames(self) -> int:
        cfg = self.config
        if self._backend is not None and cfg.silence_frames == 22:
            # why: TEN-VAD classifies speech per 16 ms hop without energy hangover,
            # so ~128-160 ms (8-10 hops) closes turns cleanly without clipping words.
            if cfg.frame_ms <= 20:
                return 9
            return max(1, round(144 / max(1, cfg.frame_ms)))
        return cfg.silence_frames

    def threshold(self) -> float:
        cfg = self.config
        if self.echo_suppressed:
            return max(cfg.echo_min_rms, self.noise_floor * cfg.echo_ratio)
        return max(cfg.min_speech_rms, self.noise_floor * cfg.speech_ratio)

    def reset(self) -> None:
        self._pre_roll.clear()
        self._onset_buf.clear()
        self._onset_peak = 0.0
        self._utterance.clear()
        self._speaking = False
        self._active_frames = 0
        self._silence_frames = 0
        self._peak_rms = 0.0
        self._frames_since_interim = 0
        self._last_interim_active_frames = 0
        self._interim_sent_on_pause = False
        self._warmup_remaining = max(0, self.config.warmup_frames)
        self._dc_cooldown_remaining = 0
        self._echo_cooldown_remaining = 0
        self._hpf_prev_x = 0.0
        self._hpf_prev_y = 0.0
        self._steady_frames = 0
        self._steady_lo_db = 0.0
        self._steady_hi_db = 0.0
        self._flat_frames = 0
        self._flat_lo_db = 0.0
        self._flat_hi_db = 0.0
        if self._backend is not None:
            self._backend.reset()

    def set_muted(self, muted: bool) -> None:
        flag = bool(muted)
        self._muted = flag
        if flag:
            self.reset()

    def set_echo_suppressed(self, suppressed: bool) -> None:
        flag = bool(suppressed)
        if self._echo_suppressed and not flag:
            # why: hold echo gating briefly after speaker output/chime ends so room reverb
            # never triggers a false speech onset.
            self._echo_cooldown_remaining = max(0, self.config.echo_cooldown_frames)
        elif flag:
            self._echo_cooldown_remaining = 0
        self._echo_suppressed = flag

    def _update_noise_floor(self, level: float) -> None:
        cfg = self.config
        updated = (1.0 - cfg.noise_alpha) * self.noise_floor + cfg.noise_alpha * level
        self.noise_floor = max(cfg.noise_floor_min, min(cfg.noise_floor_max, updated))

    def _update_steady_noise(self, level: float, active: bool) -> bool:
        cfg = self.config
        if not active:
            # Silence neither breaks nor advances steady-noise tracking; hangover handles silence.
            return False
        db = _rms_to_db(level)
        # why: stationary fan/pink noise that opens an utterance stays flat near peak_db (never
        # dropping 10 dB below peak), so track a flat-envelope run independently of peak_db.
        if cfg.flat_noise_escape_frames > 0:
            flo = min(self._flat_lo_db, db) if self._flat_frames else db
            fhi = max(self._flat_hi_db, db) if self._flat_frames else db
            if self._flat_frames and (fhi - flo) <= cfg.flat_noise_steady_db:
                self._flat_lo_db = flo
                self._flat_hi_db = fhi
                self._flat_frames += 1
            else:
                self._flat_lo_db = db
                self._flat_hi_db = db
                self._flat_frames = 1
            if self._flat_frames >= cfg.flat_noise_escape_frames:
                self._steady_hi_db = max(self._steady_hi_db, fhi) if self._steady_frames else fhi
                return True
        if cfg.noise_escape_frames <= 0:
            return False
        peak_db = _rms_to_db(self._peak_rms)
        if db > peak_db - cfg.noise_escape_db:
            self._steady_frames = 0
            return False
        lo = min(self._steady_lo_db, db) if self._steady_frames else db
        hi = max(self._steady_hi_db, db) if self._steady_frames else db
        if self._steady_frames and (hi - lo) <= cfg.noise_steady_db:
            self._steady_lo_db = lo
            self._steady_hi_db = hi
            self._steady_frames += 1
        else:
            self._steady_lo_db = db
            self._steady_hi_db = db
            self._steady_frames = 1
        return self._steady_frames >= cfg.noise_escape_frames

    def _finalize_utterance(self) -> tuple[bytes | None, float, int]:
        cfg = self.config
        speech_ms = self._active_frames * cfg.frame_ms
        peak = self._peak_rms
        pcm = b"".join(self._utterance) if self._active_frames >= cfg.min_speech_frames else None
        self._utterance.clear()
        self._speaking = False
        self._active_frames = 0
        self._silence_frames = 0
        self._peak_rms = 0.0
        self._frames_since_interim = 0
        self._last_interim_active_frames = 0
        self._interim_sent_on_pause = False
        self._steady_frames = 0
        self._steady_lo_db = 0.0
        self._steady_hi_db = 0.0
        self._flat_frames = 0
        self._flat_lo_db = 0.0
        self._flat_hi_db = 0.0
        if self._backend is not None:
            self._backend.reset()
        return pcm, peak, speech_ms

    def _should_emit_interim(self) -> bool:
        cfg = self.config
        if self._active_frames < cfg.interim_min_speech_frames:
            return False
        if self._active_frames <= self._last_interim_active_frames:
            return False
        if self.echo_suppressed and self._peak_rms < cfg.echo_min_rms:
            return False
        pause_hit = (
            cfg.interim_pause_frames > 0
            and self._silence_frames >= cfg.interim_pause_frames
            and not self._interim_sent_on_pause
        )
        interval_hit = cfg.interim_interval_frames > 0 and self._frames_since_interim >= cfg.interim_interval_frames
        return pause_hit or interval_hit

    def _frame_features(self, frame: bytes) -> tuple[float, float, float]:
        """Return (hpf_rms, raw_mean, zcr) for little-endian PCM16 audio."""
        usable = len(frame) - (len(frame) % SAMPLE_WIDTH)
        if usable <= 0:
            return (0.0, 0.0, 0.0)
        samples = array.array("h")
        samples.frombytes(frame[:usable])
        if sys.byteorder != "little":
            samples.byteswap()
        count = len(samples)
        if count == 0:
            return (0.0, 0.0, 0.0)
        mean = sum(samples) * (1.0 / 32768.0) / count
        filtered, self._hpf_prev_x, self._hpf_prev_y = _highpass_samples(samples, self._hpf_prev_x, self._hpf_prev_y)
        rms = math.sqrt(sum(v * v for v in filtered) / count)
        if rms < 0.0:
            rms = 0.0
        elif rms > 1.0:
            rms = 1.0
        zcr = _zcr_of_floats(filtered)
        return (rms, mean, zcr)

    def feed(self, frame: bytes) -> VadEvent:
        if self._muted:
            return VadEvent(
                level=0.0,
                speaking=False,
                speech_started=False,
                utterance_pcm=None,
                peak_rms=0.0,
                speech_ms=0,
                interim_pcm=None,
                stream_pcm=None,
                zcr=0.0,
            )

        cfg = self.config
        if not self._echo_suppressed and self._echo_cooldown_remaining > 0:
            self._echo_cooldown_remaining -= 1
        ac_rms, mean, zcr = self._frame_features(frame)
        # why: reject hardware DC-rail pops and suspend-wake zero-crossing swings
        # so they neither trigger false speech onset nor poison the noise floor.
        dc_saturated = abs(mean) > DC_OFFSET_REJECT_THRESHOLD
        if self._warmup_remaining > 0:
            self._warmup_remaining -= 1
            if dc_saturated:
                self._dc_cooldown_remaining = max(0, cfg.dc_cooldown_frames)
            elif self._dc_cooldown_remaining > 0:
                self._dc_cooldown_remaining -= 1
            return VadEvent(
                level=0.0,
                speaking=False,
                speech_started=False,
                utterance_pcm=None,
                peak_rms=0.0,
                speech_ms=0,
                interim_pcm=None,
                stream_pcm=None,
                zcr=0.0,
            )

        if dc_saturated:
            self._dc_cooldown_remaining = max(0, cfg.dc_cooldown_frames)
            blanked = True
        elif self._dc_cooldown_remaining > 0:
            self._dc_cooldown_remaining -= 1
            blanked = True
        else:
            blanked = False

        level = 0.0 if blanked else ac_rms
        speech_band = (not cfg.zcr_gate_enabled) or (cfg.zcr_min <= zcr <= cfg.zcr_max)
        if blanked:
            active = False
        elif self._backend is not None:
            try:
                prob = float(self._backend.feed_frame(frame))
            except Exception:
                active = (level >= self.threshold()) and speech_band
            else:
                if self.echo_suppressed:
                    active = (prob >= cfg.ten_vad_threshold) and (level >= cfg.echo_min_rms)
                else:
                    active = prob >= cfg.ten_vad_threshold
        else:
            active = (level >= self.threshold()) and speech_band
        speech_started = False
        utterance_pcm: bytes | None = None
        interim_pcm: bytes | None = None
        stream_pcm: bytes | None = None
        speech_discarded = False
        emitted_peak = 0.0
        emitted_ms = 0

        if not self._speaking:
            if blanked:
                if self._onset_buf:
                    self._onset_buf.clear()
                    self._onset_peak = 0.0
            elif active:
                self._onset_buf.append(frame)
                if level > self._onset_peak:
                    self._onset_peak = level
                if len(self._onset_buf) >= max(1, cfg.onset_frames):
                    self._speaking = True
                    speech_started = True
                    self._utterance = [*self._pre_roll, *self._onset_buf]
                    stream_pcm = b"".join(self._utterance)
                    self._active_frames = len(self._onset_buf)
                    self._frames_since_interim = len(self._onset_buf)
                    self._silence_frames = 0
                    self._steady_frames = 0
                    self._peak_rms = self._onset_peak
                    self._last_interim_active_frames = 0
                    self._interim_sent_on_pause = False
                    self._pre_roll.clear()
                    self._onset_buf.clear()
                    self._onset_peak = 0.0
                    if len(self._utterance) >= cfg.max_utterance_frames:
                        utterance_pcm, emitted_peak, emitted_ms = self._finalize_utterance()
                        speech_discarded = utterance_pcm is None
            else:
                if self._onset_buf:
                    for prev in self._onset_buf:
                        self._pre_roll.append(prev)
                    self._onset_buf.clear()
                    self._onset_peak = 0.0
                self._pre_roll.append(frame)
                # why: only adapt the ambient floor on speech-band frames so broadband hiss or 60 Hz hum
                # rejected by the ZCR gate cannot inflate noise_floor and deafen the VAD.
                if not self.echo_suppressed and speech_band:
                    self._update_noise_floor(level)
        else:
            self._utterance.append(frame)
            stream_pcm = frame
            self._frames_since_interim += 1
            if level > self._peak_rms:
                self._peak_rms = level
            if active:
                self._active_frames += 1
                self._silence_frames = 0
                self._interim_sent_on_pause = False
            else:
                self._silence_frames += 1

            escaped = self._update_steady_noise(level, active)
            if escaped:
                steady_hi_rms = 10.0 ** (self._steady_hi_db / 20.0)
                self.noise_floor = max(
                    self.noise_floor,
                    min(cfg.noise_floor_max, steady_hi_rms),
                )

            if (
                self._silence_frames >= self._effective_silence_frames()
                or escaped
                or len(self._utterance) >= cfg.max_utterance_frames
            ):
                utterance_pcm, emitted_peak, emitted_ms = self._finalize_utterance()
                speech_discarded = utterance_pcm is None
            elif self._should_emit_interim():
                interim_pcm = b"".join(self._utterance)
                self._last_interim_active_frames = self._active_frames
                self._frames_since_interim = 0
                if self._silence_frames >= cfg.interim_pause_frames:
                    self._interim_sent_on_pause = True

        return VadEvent(
            level=level,
            speaking=self._speaking,
            speech_started=speech_started,
            utterance_pcm=utterance_pcm,
            peak_rms=emitted_peak if utterance_pcm is not None or emitted_ms > 0 else self._peak_rms,
            speech_ms=emitted_ms if utterance_pcm is not None or emitted_ms > 0 else self._active_frames * cfg.frame_ms,
            interim_pcm=interim_pcm,
            stream_pcm=stream_pcm,
            zcr=zcr,
            speech_discarded=speech_discarded,
        )


def _word_matches(a: str, b: str) -> bool:
    if a == b:
        return True
    if len(a) >= 4 and len(b) >= 4:
        # Tolerate minor Whisper inflection/transliteration drift at prefix boundary.
        common = sum(1 for x, y in zip(a, b) if x == y)
        return (common / max(len(a), len(b))) >= 0.75
    return False


def _starts_with_action_verb(words: list[str]) -> bool:
    if not words:
        return False
    if words[0] in _ACTION_SINGLE_VERBS:
        return True
    if len(words) >= 2 and f"{words[0]} {words[1]}" in _ACTION_TWO_WORD_VERBS:
        return True
    return False


def _strip_dispatched_prefix(raw_text: str, dispatched_words: list[str]) -> str:
    """Remove already-dispatched leading words (tolerating punctuation/accent/connector drift)."""
    cleaned = _LEADING_TRIM_RE.sub("", (raw_text or "").strip())
    if not cleaned or not dispatched_words:
        return cleaned

    # Tokenize raw text preserving original character end offsets.
    tokens: list[tuple[str, int, int]] = []
    for match in re.finditer(r"[^\s.,;?!]+", cleaned):
        norm = _normalize_phrase(match.group(0))
        if norm:
            # Split hyphenated/joined punctuation edge cases consistently.
            for sub in norm.split():
                tokens.append((sub, match.start(), match.end()))

    if not tokens:
        return ""

    t_idx = 0
    d_idx = 0
    last_matched_end = 0
    while t_idx < len(tokens) and d_idx < len(dispatched_words):
        t_word, _, t_end = tokens[t_idx]
        d_word = dispatched_words[d_idx]
        if _word_matches(t_word, d_word):
            last_matched_end = t_end
            t_idx += 1
            d_idx += 1
            continue
        if t_word in _SEQUENTIAL_CONNECTORS:
            last_matched_end = t_end
            t_idx += 1
            continue
        if d_word in _SEQUENTIAL_CONNECTORS:
            d_idx += 1
            continue
        # Handle slight Whisper drift inside prefix when the majority matched.
        if t_idx + 1 < len(tokens) and _word_matches(tokens[t_idx + 1][0], d_word):
            t_idx += 1
            continue
        if d_idx + 1 < len(dispatched_words) and _word_matches(t_word, dispatched_words[d_idx + 1]):
            d_idx += 1
            continue
        break

    if d_idx == 0:
        return cleaned
    # Only strip when a substantial fraction of the dispatched prefix aligned.
    if d_idx < max(1, int(len(dispatched_words) * 0.7)):
        return cleaned

    remainder = cleaned[last_matched_end:]
    return _LEADING_TRIM_RE.sub("", remainder).strip()


class StreamingActionExtractor:
    """Extracts newly completed actionable clauses mid-utterance without duplication."""

    def __init__(self) -> None:
        self._dispatched_words: list[str] = []
        self._dispatched_clauses: list[str] = []
        self._last_tail_norm: str = ""

    def reset(self) -> None:
        self._dispatched_words.clear()
        self._dispatched_clauses.clear()
        self._last_tail_norm = ""

    def _is_dispatchable_bounded_clause(self, clause: str) -> bool:
        words = _normalize_words(clause)
        if not words:
            return False
        if all(w in _SEQUENTIAL_CONNECTORS for w in words):
            return False
        if len(words) >= 2:
            return True
        return words[0] in _STANDALONE_SINGLE_COMMANDS

    def _is_dispatchable_tail_phrase(self, tail: str) -> bool:
        words = _normalize_words(tail)
        if len(words) < 4:
            return False
        if words[-1] in _DANGLING_TAIL_WORDS:
            return False
        return _starts_with_action_verb(words)

    def _record_clause(self, clause: str) -> None:
        self._dispatched_clauses.append(clause)
        self._dispatched_words.extend(_normalize_words(clause))

    def extract_interim(self, transcript: str, *, is_pause: bool = False) -> list[str]:
        """Return only newly completed actionable clauses safe to dispatch mid-speech."""
        remainder = _strip_dispatched_prefix(transcript, self._dispatched_words)
        if not remainder:
            self._last_tail_norm = ""
            return []

        emitted: list[str] = []
        pos = 0
        while True:
            match = _CLAUSE_BOUNDARY_RE.search(remainder, pos)
            if match is None:
                break
            raw_clause = remainder[pos : match.start()]
            clause = _LEADING_TRIM_RE.sub("", raw_clause).strip(" .,;?!\t\r\n")
            if self._is_dispatchable_bounded_clause(clause):
                self._record_clause(clause)
                emitted.append(clause)
                pos = match.end()
            else:
                clause_words = _normalize_words(clause)
                # Skip empty/bare connector segments (e.g. ", and ") without aborting the loop.
                if not clause_words or all(w in _SEQUENTIAL_CONNECTORS for w in clause_words):
                    pos = match.end()
                else:
                    # Wait for more context rather than prematurely firing a single verb.
                    self._last_tail_norm = _normalize_phrase(remainder[pos:])
                    return emitted

        tail = _LEADING_TRIM_RE.sub("", remainder[pos:]).strip(" .,;?!\t\r\n")
        tail_norm = _normalize_phrase(tail)
        if tail_norm and self._is_dispatchable_tail_phrase(tail):
            if is_pause or tail_norm == self._last_tail_norm:
                self._record_clause(tail)
                emitted.append(tail)
                self._last_tail_norm = ""
                return emitted
        self._last_tail_norm = tail_norm
        return emitted

    def extract_final(self, transcript: str) -> str | None:
        """Return only the untransmitted tail of the finalized utterance, or None."""
        remainder = _strip_dispatched_prefix(transcript, self._dispatched_words)
        cleaned = _LEADING_TRIM_RE.sub("", remainder).strip(" .,;?!\t\r\n")
        words = _normalize_words(cleaned)
        if not words or all(w in _SEQUENTIAL_CONNECTORS for w in words):
            self._last_tail_norm = ""
            return None
        self._record_clause(cleaned)
        self._last_tail_norm = ""
        return cleaned


def _last_word_accented(text: str) -> str:
    """Return the final word lowercased with accents preserved (NFC)."""
    nfc = unicodedata.normalize("NFC", text or "").lower()
    parts = _NON_WORD_RE.sub(" ", nfc).split()
    return parts[-1] if parts else ""


def looks_like_incomplete_clause(text: str) -> bool:
    """Return True if text clearly trails mid-clause and is likely to continue after a brief pause."""
    words = _normalize_words(text)
    if not words:
        return False
    stripped = (text or "").strip()
    punct_tail = stripped.rstrip("\"'”’)]}")
    if punct_tail.endswith((",", ";", ":", "...", "…", "—", "-")):
        return True
    if punct_tail.endswith((".", "?", "!")):
        # why: standalone connector chunks ("y.", "and.") often precede a continuation after a brief pause,
        # while punctuated multi-word clauses ("Open it then.", "Abrí Telegram y.") end the utterance.
        return len(words) == 1 and words[0] in _SEQUENTIAL_CONNECTORS
    last = words[-1]
    # why: accented Spanish "sí" is an affirmation, whereas unaccented "si" ("if") trails a clause.
    if last == "si" and _last_word_accented(stripped) == "sí":
        return False
    return last in _INCOMPLETE_CLAUSE_TAIL_WORDS


def is_likely_hallucination(text: str, peak_rms: float, speech_ms: int) -> bool:
    """Return True for empty text, non-speech tags, or low-energy Whisper silence hallucinations."""
    raw = (text or "").strip()
    if not raw:
        return True
    if _NON_SPEECH_TAG_RE.match(raw):
        return True
    norm = _normalize_phrase(raw)
    if not norm:
        return True
    is_known = norm in _SILENCE_HALLUCINATIONS or norm.startswith("subtitles by") or "amara org" in norm
    if is_known and (peak_rms < 0.035 or speech_ms < 500):
        return True
    return False


def is_non_command_noise(
    text: str,
    peak_rms: float,
    speech_ms: int,
    *,
    noise_floor: float = 0.0,
) -> bool:
    """Return True for ambient tags, hallucinations, pure fillers, or low-SNR single-word murmurs."""
    if is_likely_hallucination(text, peak_rms, speech_ms):
        return True
    norm = _normalize_phrase(text)
    if norm in _STOP_COMMANDS or norm in _STANDALONE_SINGLE_COMMANDS:
        return False
    if norm in _FILLER_NOISE_PHRASES:
        return True
    words = norm.split()
    if len(words) == 1 and words[0] not in _STANDALONE_SINGLE_COMMANDS:
        if peak_rms < max(0.025, noise_floor * 3.2):
            return True
    if all(w in _FILLER_NOISE_PHRASES for w in words):
        return True
    return False


def is_voice_stop_command(text: str) -> bool:
    """Detect short explicit stop/cancel voice commands in Spanish and English."""
    norm = _normalize_phrase(text)
    return norm in _STOP_COMMANDS


def detect_aec_source(timeout: float = 0.6) -> bool:
    """Return True if the PipeWire `freefall_aec_source` echo-cancel node is active."""
    checks: tuple[tuple[str, list[str]], ...] = (
        ("pactl", ["pactl", "list", "short", "sources"]),
        ("pw-cli", ["pw-cli", "ls", "Node"]),
    )
    for exe, cmd in checks:
        if not shutil.which(exe):
            continue
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            continue
        if proc.returncode == 0 and "freefall_aec_source" in (proc.stdout or ""):
            return True
    return False


def build_live_vad_config(
    *,
    vad_backend: str = ten_vad_backend.DEFAULT_VAD_BACKEND,
    aec_active: bool = False,
    model_path: str | None = None,
) -> tuple[VadConfig, str, ten_vad_backend.VadBackend | None]:
    """Build tuned `VadConfig` + resolved backend for Live voice capture."""
    backend_name, backend = ten_vad_backend.select_vad_backend(vad_backend, model_path=model_path)
    echo_min_rms = 0.04 if aec_active else 0.22
    echo_cooldown_frames = 2 if aec_active else 12
    if backend is not None:
        cfg = VadConfig(
            echo_min_rms=echo_min_rms,
            echo_cooldown_frames=echo_cooldown_frames,
            frame_ms=16,
            pre_roll_frames=12,
            onset_frames=3,
            silence_frames=9,
            min_speech_frames=10,
            warmup_frames=20,
            vad_backend="ten-vad",
        )
        return cfg, backend_name, backend
    cfg = VadConfig(
        echo_min_rms=echo_min_rms,
        echo_cooldown_frames=echo_cooldown_frames,
        vad_backend="energy",
    )
    return cfg, "energy", None


def find_live_capture_cmd(*, aec_active: bool | None = None) -> list[str] | None:
    """Return preferred raw 16 kHz mono PCM16 capture command, or None."""
    if shutil.which("pw-record"):
        use_aec = detect_aec_source() if aec_active is None else bool(aec_active)
        # why: without --raw, pw-record writes Sun .au headers to stdout, producing static rms=0.50.
        if use_aec:
            return [
                "pw-record",
                "--target",
                "freefall_aec_source",
                "--raw",
                "--format=s16",
                "--rate=16000",
                "--channels=1",
                "-",
            ]
        return ["pw-record", "--raw", "--format=s16", "--rate=16000", "--channels=1", "-"]
    if shutil.which("arecord"):
        return ["arecord", "-q", "-t", "raw", "-f", "S16_LE", "-r", "16000", "-c", "1", "-"]
    return None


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
                pass  # why: the process is already gone — teardown continues
        except OSError:
            pass  # why: terminate on an exited process is harmless — teardown continues
    else:
        try:
            proc.wait(timeout=0.1)
        except (subprocess.TimeoutExpired, OSError):
            pass  # why: the process already exited before the grace wait — nothing left to reap


class LiveMicStream:
    """Continuous microphone capture subprocess driving `VadStateMachine`."""

    def __init__(
        self,
        *,
        on_level: Callable[[float, bool], None] | None = None,
        on_speech_start: Callable[[], None] | None = None,
        on_speech_audio: Callable[[bytes], None] | None = None,
        on_speech_discarded: Callable[[], None] | None = None,
        on_raw_frame: Callable[[bytes, bool], None] | None = None,
        on_interim: Callable[[bytes, float, int], None] | None = None,
        on_utterance: Callable[[bytes, float, int], None] | None = None,
        on_error: Callable[[str], None] | None = None,
        vad_config: VadConfig | None = None,
        vad_backend: ten_vad_backend.VadBackend | None = None,
        capture_cmd: list[str] | None = None,
    ) -> None:
        self._on_level = on_level
        self._on_speech_start = on_speech_start
        self._on_speech_audio = on_speech_audio
        self._on_speech_discarded = on_speech_discarded
        self._on_raw_frame = on_raw_frame
        self._on_interim = on_interim
        self._on_utterance = on_utterance
        self._on_error = on_error
        self._vad = VadStateMachine(vad_config, backend=vad_backend)
        self._capture_cmd = list(capture_cmd) if capture_cmd is not None else None
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._proc: subprocess.Popen[bytes] | None = None
        self._thread: threading.Thread | None = None
        self._stderr_buf = bytearray()
        self._stderr_thread: threading.Thread | None = None

    @property
    def is_running(self) -> bool:
        with self._lock:
            return self._thread is not None and self._thread.is_alive() and not self._stop_event.is_set()

    @property
    def noise_floor(self) -> float:
        with self._lock:
            return self._vad.noise_floor

    @property
    def vad_backend_name(self) -> str:
        with self._lock:
            return "ten-vad" if self._vad.uses_neural_backend else "energy"

    def reconfigure(
        self,
        *,
        vad_config: VadConfig | None = None,
        vad_backend: ten_vad_backend.VadBackend | None = None,
        capture_cmd: list[str] | None = None,
    ) -> None:
        """Update VAD configuration/backend and capture command when idle."""
        with self._lock:
            self._vad = VadStateMachine(vad_config, backend=vad_backend)
            self._capture_cmd = list(capture_cmd) if capture_cmd is not None else None

    def set_muted(self, muted: bool) -> None:
        with self._lock:
            self._vad.set_muted(muted)

    def set_echo_suppressed(self, suppressed: bool) -> None:
        with self._lock:
            self._vad.set_echo_suppressed(suppressed)

    def _drain_stderr(self, stderr: object) -> None:
        if stderr is None or not hasattr(stderr, "read"):
            return
        try:
            while True:
                chunk = stderr.read(256)
                if not chunk:
                    break
                with self._lock:
                    self._stderr_buf.extend(chunk)
                    if len(self._stderr_buf) > _STDERR_TAIL_BYTES:
                        del self._stderr_buf[: len(self._stderr_buf) - _STDERR_TAIL_BYTES]
        except (OSError, ValueError):
            pass  # why: stderr is diagnostic only — the read loop reports the process exit
        finally:
            try:
                stderr.close()
            except (OSError, ValueError):
                pass  # why: the exit of the capture process may have closed the pipe already

    def _stderr_snippet(self) -> str:
        with self._lock:
            text = self._stderr_buf.decode("utf-8", errors="replace").strip()
        return " ".join(text.split())[:240]

    def start(self) -> bool:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return True
            cmd = self._capture_cmd if self._capture_cmd is not None else find_live_capture_cmd()
            if not cmd:
                err = "No live audio recorder found (install pipewire-utils or alsa-utils)."
                if self._on_error is not None:
                    self._on_error(err)
                return False
            self._stop_event.clear()
            self._vad.reset()
            self._stderr_buf.clear()
            try:
                proc = subprocess.Popen(
                    cmd,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    shell=False,
                )
            except OSError as exc:
                if self._on_error is not None:
                    self._on_error(f"Could not start live audio capture: {exc}")
                return False
            self._proc = proc
            stderr_thread = threading.Thread(
                target=self._drain_stderr,
                args=(proc.stderr,),
                name="freefall-live-mic-err",
                daemon=True,
            )
            self._stderr_thread = stderr_thread
            stderr_thread.start()
            thread = threading.Thread(
                target=self._read_loop,
                args=(proc,),
                name="freefall-live-mic",
                daemon=True,
            )
            self._thread = thread
            thread.start()
            return True

    def stop(self) -> None:
        with self._lock:
            self._stop_event.set()
            proc = self._proc
            self._proc = None
            thread = self._thread
            self._thread = None
            stderr_thread = self._stderr_thread
            self._stderr_thread = None
            self._vad.reset()

        _terminate_process(proc)
        if proc is not None and proc.stdout is not None:
            try:
                proc.stdout.close()
            except OSError:
                pass  # why: the exit of the capture process may have closed the pipe already
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=1.5)
        if stderr_thread is not None and stderr_thread is not threading.current_thread():
            stderr_thread.join(timeout=0.5)

    def _emit_error(self, msg: str) -> None:
        if self._on_error is not None:
            try:
                self._on_error(msg)
            except Exception:
                pass  # why: a failing error callback must not abort the caller reporting the error

    def _read_loop(self, proc: subprocess.Popen[bytes]) -> None:
        stdout = proc.stdout
        if stdout is None:
            self._emit_error("Audio capture process did not provide stdout.")
            return

        frame_bytes = max(SAMPLE_WIDTH, (SAMPLE_RATE * self._vad.config.frame_ms) // 1000 * SAMPLE_WIDTH)
        buf = bytearray()
        try:
            while not self._stop_event.is_set():
                chunk = stdout.read(frame_bytes)
                if not chunk:
                    if not self._stop_event.is_set():
                        rc = proc.poll()
                        if self._stderr_thread is not None:
                            self._stderr_thread.join(timeout=0.2)
                        detail = self._stderr_snippet()
                        if detail:
                            self._emit_error(f"Live audio capture stopped unexpectedly (exit {rc}): {detail}")
                        else:
                            self._emit_error(f"Live audio capture stopped unexpectedly (exit {rc}).")
                    break
                buf.extend(chunk)
                while len(buf) >= frame_bytes and not self._stop_event.is_set():
                    frame = bytes(buf[:frame_bytes])
                    del buf[:frame_bytes]
                    with self._lock:
                        event = self._vad.feed(frame)
                        # why: zero continuous PCM during mute or TTS playback to prevent self-transcription,
                        # but let audio pass once loud user barge-in actually breaks through echo_min_rms.
                        gated = self._vad.muted or (self._vad.echo_suppressed and not event.speaking)
                    if self._on_raw_frame is not None:
                        out_frame = (b"\x00" * len(frame)) if gated else frame
                        try:
                            self._on_raw_frame(out_frame, gated)
                        except Exception:
                            pass  # why: a failing UI callback must not stop audio capture
                    if self._on_level is not None:
                        try:
                            self._on_level(event.level, event.speaking)
                        except Exception:
                            pass  # why: a failing level callback must not stop audio capture
                    if event.speech_started and self._on_speech_start is not None:
                        try:
                            self._on_speech_start()
                        except Exception:
                            pass  # why: a failing speech-start callback must not stop audio capture
                    if event.stream_pcm is not None and self._on_speech_audio is not None:
                        try:
                            self._on_speech_audio(event.stream_pcm)
                        except Exception:
                            pass  # why: a failing speech-audio callback must not stop audio capture
                    if event.interim_pcm is not None and self._on_interim is not None:
                        wav_bytes = pcm_to_wav_bytes(event.interim_pcm, SAMPLE_RATE)
                        try:
                            self._on_interim(wav_bytes, event.peak_rms, event.speech_ms)
                        except Exception:
                            pass  # why: a failing interim callback must not stop audio capture
                    if event.speech_discarded and self._on_speech_discarded is not None:
                        try:
                            self._on_speech_discarded()
                        except Exception:
                            pass  # why: a failing discard callback must not stop audio capture
                    if event.utterance_pcm is not None and self._on_utterance is not None:
                        wav_bytes = pcm_to_wav_bytes(event.utterance_pcm, SAMPLE_RATE)
                        try:
                            self._on_utterance(wav_bytes, event.peak_rms, event.speech_ms)
                        except Exception:
                            pass  # why: a failing utterance callback must not stop audio capture
        except (OSError, ValueError) as exc:
            if not self._stop_event.is_set():
                self._emit_error(f"Live audio read error: {exc}")
        finally:
            _terminate_process(proc)
            try:
                stdout.close()
            except (OSError, ValueError):
                pass  # why: the exit of the capture process may have closed the pipe already
            with self._lock:
                if self._proc is proc:
                    self._proc = None


read_piper_sample_rate = tts_engine.read_piper_sample_rate
discover_piper_voice = tts_engine.discover_piper_voice
find_player_cmd = tts_engine.find_audio_player_cmd


class LocalSpeaker(tts_engine.TtsSpeaker):
    """Backward-compatible wrapper delegating to `tts_engine.TtsSpeaker`."""
