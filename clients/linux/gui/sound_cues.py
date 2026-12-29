"""Subtle, non-blocking PipeWire audio cues for Freefall's Linux GUI.

Pure Python standard library module that synthesizes short 16 kHz mono s16le
PCM chimes in memory and plays them via `pw-play --raw` (or `aplay` fallback).
"""

from __future__ import annotations

import math
import shutil
import struct
import subprocess
import threading
from collections.abc import Callable

SAMPLE_RATE = 16000
_MAX_SAMPLE = 32767


def _render_tone_sequence(
    notes: list[tuple[float, float, float]],
    *,
    sample_rate: int = SAMPLE_RATE,
    overlap_ms: float = 5.0,
) -> bytes:
    """Render a list of (freq_hz, duration_ms, amplitude) notes into s16le PCM bytes."""
    overlap_samples = max(0, int(round(sample_rate * overlap_ms / 1000.0)))
    segments: list[tuple[int, list[float]]] = []
    cursor = 0
    total_samples = 0

    for idx, (freq_hz, duration_ms, amplitude) in enumerate(notes):
        count = max(1, int(round(sample_rate * duration_ms / 1000.0)))
        attack = max(1, min(count // 3, int(round(sample_rate * 0.008))))
        release = max(1, min(count, int(round(sample_rate * 0.032))))
        buf: list[float] = []
        for i in range(count):
            t = i / sample_rate
            if i < attack:
                env = 0.5 * (1.0 - math.cos(math.pi * i / attack))
            elif i >= count - release:
                pos = (count - 1 - i) / max(1, release - 1)
                env = 0.5 * (1.0 - math.cos(math.pi * pos))
            else:
                decay_t = (i - attack) / max(1, count - attack)
                env = math.exp(-1.8 * decay_t)
            # Gentle 2nd harmonic adds subtle chime warmth without harshness.
            wave = math.sin(2.0 * math.pi * freq_hz * t) + 0.12 * math.sin(4.0 * math.pi * freq_hz * t)
            buf.append((wave / 1.12) * env * amplitude)
        start = cursor if idx == 0 else max(0, cursor - overlap_samples)
        segments.append((start, buf))
        cursor = start + count
        if cursor > total_samples:
            total_samples = cursor

    mixed = [0.0] * total_samples
    for start, buf in segments:
        for i, val in enumerate(buf):
            mixed[start + i] += val

    fade_edge = max(1, min(total_samples // 4, int(round(sample_rate * 0.004))))
    for i in range(fade_edge):
        gain = i / fade_edge
        mixed[i] *= gain
        mixed[total_samples - 1 - i] *= gain

    pcm_vals = [max(-32768, min(_MAX_SAMPLE, int(round(v * _MAX_SAMPLE)))) for v in mixed]
    return struct.pack(f"<{len(pcm_vals)}h", *pcm_vals)


_CUE_CACHE: dict[str, bytes] = {
    "listen_start": _render_tone_sequence(
        [(587.33, 56.0, 0.22), (880.00, 60.0, 0.24)],
        overlap_ms=6.0,
    ),
    "listen_stop": _render_tone_sequence(
        [(659.25, 45.0, 0.19), (440.00, 55.0, 0.20)],
        overlap_ms=5.0,
    ),
    "confirm": _render_tone_sequence(
        [(523.25, 55.0, 0.20), (659.25, 70.0, 0.22)],
        overlap_ms=5.0,
    ),
}


def get_cue_pcm(cue_name: str) -> bytes | None:
    """Return cached 16 kHz mono s16le PCM bytes for a known cue name."""
    return _CUE_CACHE.get(cue_name)


def find_player_cmd(sample_rate: int = SAMPLE_RATE) -> list[str] | None:
    """Return preferred raw PCM16 mono playback command matching tts_engine.py."""
    if shutil.which("pw-play"):
        return ["pw-play", "--raw", "--format=s16", f"--rate={sample_rate}", "--channels=1", "-"]
    if shutil.which("aplay"):
        return ["aplay", "-q", "-t", "raw", "-f", "S16_LE", "-r", str(sample_rate), "-c", "1", "-"]
    return None


def _safe_notify(callback: Callable[[bool], None] | None, active: bool) -> None:
    if callback is None:
        return
    try:
        callback(active)
    except Exception:
        pass  # why: a raising notification callback must not break cue playback — cues are best-effort


class SoundCuePlayer:
    """Non-blocking background player for subtle raw PCM16 audio cues."""

    def __init__(
        self,
        *,
        enabled: bool = True,
        player_cmd: list[str] | None = None,
    ) -> None:
        self.enabled = bool(enabled)
        self._explicit_cmd = list(player_cmd) if player_cmd is not None else None
        self._lock = threading.Lock()
        self._closed = False
        self._active_procs: set[subprocess.Popen[bytes]] = set()
        self._active_threads: set[threading.Thread] = set()

    def _resolve_player_cmd(self) -> list[str] | None:
        if self._explicit_cmd is not None:
            return list(self._explicit_cmd)
        return find_player_cmd(SAMPLE_RATE)

    def play(
        self,
        cue_name: str,
        *,
        on_playing: Callable[[bool], None] | None = None,
    ) -> bool:
        """Play a cached cue asynchronously; returns True if playback was dispatched."""
        if not self.enabled:
            return False
        pcm = get_cue_pcm(cue_name)
        if pcm is None:
            return False
        cmd = self._resolve_player_cmd()
        if not cmd:
            return False

        with self._lock:
            if self._closed:
                return False
            thread = threading.Thread(
                target=self._run_playback,
                args=(cmd, pcm, on_playing),
                name=f"freefall-cue-{cue_name}",
                daemon=True,
            )
            self._active_threads.add(thread)
        thread.start()
        return True

    def _run_playback(
        self,
        cmd: list[str],
        pcm: bytes,
        on_playing: Callable[[bool], None] | None,
    ) -> None:
        proc: subprocess.Popen[bytes] | None = None
        current = threading.current_thread()
        _safe_notify(on_playing, True)
        try:
            with self._lock:
                if self._closed:
                    return
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            with self._lock:
                if self._closed:
                    try:
                        proc.terminate()
                    except OSError:
                        pass  # why: the player may have exited already — terminate is best-effort
                    try:
                        proc.wait(timeout=0.5)
                    except (subprocess.TimeoutExpired, OSError):
                        try:
                            proc.kill()
                        except OSError:
                            pass  # why: the player exited before kill arrived — cleanup is best-effort
                    return
                self._active_procs.add(proc)

            stdin = proc.stdin
            if stdin is not None:
                try:
                    stdin.write(pcm)
                    stdin.flush()
                except (BrokenPipeError, OSError, ValueError):
                    pass  # why: a player that closed its pipe early cannot take the cue — drop it
                finally:
                    try:
                        stdin.close()
                    except (OSError, ValueError):
                        pass  # why: closing the pipe of an already-exited player may raise — child is done
            try:
                proc.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                try:
                    proc.terminate()
                except OSError:
                    pass  # why: the player may have exited after the wait timeout — terminate is best-effort
                try:
                    proc.wait(timeout=0.5)
                except (subprocess.TimeoutExpired, OSError):
                    try:
                        proc.kill()
                    except OSError:
                        pass  # why: the player exited before kill arrived — cleanup is best-effort
        except OSError:
            pass  # why: a missing or unspawnable player must not escape the background thread
        finally:
            with self._lock:
                if proc is not None:
                    self._active_procs.discard(proc)
                self._active_threads.discard(current)
            _safe_notify(on_playing, False)

    def close(self) -> None:
        """Cancel any active cue playback and wait briefly for background threads."""
        with self._lock:
            self._closed = True
            procs = list(self._active_procs)
            threads = list(self._active_threads)
        for proc in procs:
            if proc.poll() is None:
                try:
                    proc.terminate()
                except OSError:
                    pass  # why: the player may have exited before close reached it — terminate is best-effort
        for thread in threads:
            if thread is not threading.current_thread():
                thread.join(timeout=1.0)
