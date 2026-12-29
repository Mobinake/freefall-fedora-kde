"""Push-to-talk, always-on Live voice lifecycle, adaptive coalescing, and TTS/cue coordination."""

from __future__ import annotations

import array
import base64
import math
import os
import queue
import shutil
import subprocess
import sys
import threading
import time
import wave
from pathlib import Path
from typing import Any

from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QPushButton

import config_store
import gemini_live_stt
import icons
import live_voice
import sound_cues
import tts_engine
import voice_stt
from process_bridge import (
    _SECRET_ENV_NAMES,
    TASK_TIMEOUT_SECONDS,
    TASK_TITLE_MAX_LEN,
    _facade_attr,
    _find_freefall_backend,
    _redact_log_text,
    summarize_task_title,
)

PTT_MIN_PEAK_RMS = 0.008
PTT_MIN_DURATION_MS = 220
SLOW_CONNECTION_MS = 4000
LIVE_IDLE_TIMEOUT_MS = 60_000
LIVE_COALESCE_FAST_MS = 220
LIVE_COALESCE_CONTINUE_MS = 900

_MODE_LABELS: dict[str, str] = {
    "drive": "Drive",
    "dry-run": "Dry-run",
    "background": "Background",
    "guide": "Guide",
}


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


def resample_pcm16_mono(pcm: bytes, src_rate: int, dst_rate: int = 24000) -> bytes:
    """Resample little-endian signed 16-bit mono PCM (e.g. 16/48 kHz -> 24 kHz)."""
    if not pcm or src_rate <= 0 or dst_rate <= 0:
        return b""
    usable = len(pcm) - (len(pcm) % 2)
    if usable <= 0:
        return b""
    if src_rate == dst_rate:
        return pcm[:usable]
    src = array.array("h")
    src.frombytes(pcm[:usable])
    if sys.byteorder != "little":
        src.byteswap()
    n_in = len(src)
    if n_in == 0:
        return b""
    n_out = max(1, (n_in * dst_rate) // src_rate)
    out = array.array("h")
    step = src_rate / float(dst_rate)
    last_idx = n_in - 1
    for i in range(n_out):
        pos = i * step
        idx = int(pos)
        if idx >= last_idx:
            sample = src[last_idx]
        else:
            frac = pos - idx
            s0 = src[idx]
            s1 = src[idx + 1]
            sample = int(round(s0 + frac * (s1 - s0)))
        if sample > 32767:
            sample = 32767
        elif sample < -32768:
            sample = -32768
        out.append(sample)
    if sys.byteorder != "little":
        out.byteswap()
    return out.tobytes()


def find_voice_out_cmd(sample_rate: int = 24000) -> list[str] | None:
    """Return PipeWire (or ALSA fallback) raw PCM16 mono playback command."""
    rate = max(8000, int(sample_rate))
    if shutil.which("pw-play"):
        return ["pw-play", "--raw", "--format=s16", f"--rate={rate}", "--channels=1", "-"]
    if shutil.which("aplay"):
        return ["aplay", "-q", "-t", "raw", "-f", "S16_LE", "-r", str(rate), "-c", "1", "-"]
    return None


class LiveVoiceOutPlayer:
    """Non-blocking streaming player for Live Multimodal `VoiceOut` 24 kHz PCM16 chunks."""

    def __init__(self, popen_fn=subprocess.Popen) -> None:
        self._popen = popen_fn
        self._lock = threading.Lock()
        self._queue: queue.Queue[tuple[bytes, int] | None] = queue.Queue(maxsize=256)
        self._proc: subprocess.Popen[bytes] | None = None
        self._rate: int = 24000
        self._closed = False
        self._thread: threading.Thread | None = None

    def _ensure_worker(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._thread = threading.Thread(target=self._run, name="freefall-voice-out", daemon=True)
        self._thread.start()

    def play(self, pcm: bytes, sample_rate: int = 24000) -> None:
        if not pcm or self._closed:
            return
        if os.environ.get("QT_QPA_PLATFORM", "").strip().lower() == "offscreen" and self._popen is subprocess.Popen:
            return
        self._ensure_worker()
        try:
            self._queue.put_nowait((pcm, int(sample_rate)))
        except queue.Full:
            try:
                self._queue.get_nowait()
            except queue.Empty:
                pass  # why: the queue emptied concurrently — the put below retries
            try:
                self._queue.put_nowait((pcm, int(sample_rate)))
            except queue.Full:
                pass  # why: the queue is still full — the newest frame is dropped and capture continues

    def _stop_proc_locked(self) -> None:
        proc = self._proc
        self._proc = None
        if proc is None:
            return
        try:
            if proc.stdin is not None:
                proc.stdin.close()
        except OSError:
            pass  # why: stdin was already closed — the process is terminated next
        try:
            proc.terminate()
        except OSError:
            pass  # why: the process already exited — nothing to terminate

    def interrupt(self) -> None:
        while True:
            try:
                self._queue.get_nowait()
            except queue.Empty:
                break
        with self._lock:
            self._stop_proc_locked()

    def close(self) -> None:
        self._closed = True
        self.interrupt()
        try:
            self._queue.put_nowait(None)
        except queue.Full:
            pass  # why: the queue is full while closing — the worker checks the closed flag

    def _run(self) -> None:
        while not self._closed:
            item = self._queue.get()
            if item is None:
                break
            pcm, rate = item
            if not pcm:
                continue
            with self._lock:
                if self._proc is None or self._proc.poll() is not None or self._rate != rate:
                    self._stop_proc_locked()
                    cmd = find_voice_out_cmd(rate)
                    if cmd is None:
                        continue
                    try:
                        self._proc = self._popen(
                            cmd,
                            stdin=subprocess.PIPE,
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL,
                        )
                        self._rate = rate
                    except OSError:
                        self._proc = None
                        continue
                proc = self._proc
            if proc is None or proc.stdin is None:
                continue
            try:
                proc.stdin.write(pcm)
                proc.stdin.flush()
            except (OSError, BrokenPipeError, ValueError):
                with self._lock:
                    self._stop_proc_locked()


class VoiceController:
    """Manages push-to-talk, always-on Live streaming, coalescing, sound cues, and TTS."""

    def __init__(self, window: Any) -> None:
        self._win = window

    def init_window_state(self, *, smoke_live_preview: bool) -> None:
        win = self._win
        lv_mod = _facade_attr("live_voice", live_voice)
        win._live_active = False
        win._live_preview = bool(smoke_live_preview)
        win._live_backend_ready = False
        win._live_pending_tasks = []
        win._live_queued_count = 0
        win._live_interim_busy = False
        win._live_utterance_seq = 0
        win._live_cancelled_seqs = set()
        win._action_extractor = lv_mod.StreamingActionExtractor()
        win._retired_extractors = {}
        win._live_phase = "idle"
        win._live_gen = 0
        win._live_muted = False
        win._live_tts_speaking = False
        win._live_speech_active = False
        win._live_stt_inflight = 0
        win._cue_playing = False
        win._live_last_transcript = ""
        win._sound_cues_enabled = bool(win._cfg.get("sound_cues_enabled", config_store.DEFAULT_SOUND_CUES_ENABLED))
        is_offscreen = os.environ.get("QT_QPA_PLATFORM", "").strip().lower() == "offscreen"
        win._sound_cues = sound_cues.SoundCuePlayer(enabled=win._sound_cues_enabled and not is_offscreen)
        win._live_turn_active = False
        win._live_task_title = ""
        win._live_subchip_text = ""
        win._user_expanded_during_live = False
        win._slow_connection_active = False
        win._slow_conn_timer = QTimer(win)
        win._slow_conn_timer.setSingleShot(True)
        win._slow_conn_timer.setInterval(SLOW_CONNECTION_MS)
        win._slow_conn_timer.timeout.connect(win._on_slow_connection_timeout)
        win._live_idle_deadline = None
        win._live_idle_last_secs = None
        win._live_idle_timer = QTimer(win)
        win._live_idle_timer.setSingleShot(True)
        win._live_idle_timer.setInterval(_facade_attr("LIVE_IDLE_TIMEOUT_MS", LIVE_IDLE_TIMEOUT_MS))
        win._live_idle_timer.timeout.connect(win._on_live_idle_timeout)
        win._live_coalesced_parts = []
        win._live_coalesced_peak = 0.0
        win._live_coalesced_ms = 0
        win._live_coalesce_timer = QTimer(win)
        win._live_coalesce_timer.setSingleShot(True)
        win._live_coalesce_timer.setInterval(_facade_attr("LIVE_COALESCE_FAST_MS", LIVE_COALESCE_FAST_MS))
        win._live_coalesce_timer.timeout.connect(win._flush_coalesced_voice)
        win._live_mic = lv_mod.LiveMicStream(
            on_level=lambda level, speaking: win._live_level_sig.emit(level, speaking),
            on_speech_start=lambda: win._live_speech_start_sig.emit(),
            on_speech_audio=lambda pcm: win._live_speech_audio_sig.emit(pcm),
            on_speech_discarded=lambda: win._live_speech_discarded_sig.emit(),
            on_raw_frame=lambda pcm, gated: win._on_live_raw_frame(pcm, gated),
            on_interim=lambda wav, rms, ms: win._live_interim_sig.emit(wav, rms, ms),
            on_utterance=lambda wav, rms, ms: win._live_utterance_sig.emit(wav, rms, ms),
            on_error=lambda msg: win._live_mic_error_sig.emit(msg),
        )
        win._live_mic_rate = int(getattr(lv_mod, "SAMPLE_RATE", 16000))
        win._voice_out_player = LiveVoiceOutPlayer()
        win._live_stt_stream = None
        tts_spec = str(win._cfg.get("tts", config_store.DEFAULT_TTS)).strip() or config_store.DEFAULT_TTS
        tts_enabled = bool(win._cfg.get("tts_enabled", config_store.DEFAULT_TTS_ENABLED))
        tts_rate = config_store.clamp_tts_rate(win._cfg.get("tts_rate", config_store.DEFAULT_TTS_RATE))
        win._speaker = tts_engine.TtsSpeaker(
            spec=tts_spec,
            enabled=tts_enabled,
            rate=tts_rate,
            env=config_store.build_child_env(
                provider=win._active_provider(),
                decider=win._active_decider(),
                stt=win._active_stt(),
                stt_language=win._active_stt_language(),
            ),
        )
        win._tts_enabled = tts_enabled
        win._live_tts_enabled = tts_enabled
        if win._warmup_tts and win._tts_enabled and win._speaker.spec != "off":
            win._speaker.warmup()

        win._recorder = voice_stt.VoiceRecorder()
        win._voice_recording = False
        win._voice_transcribing = False
        win._voice_gen = 0
        win._voice_timer = QTimer(win)
        win._voice_timer.setInterval(250)
        win._voice_timer.timeout.connect(win._on_voice_tick)

    # ---- Push-to-Talk Voice Input (STT) ----
    def set_mic_idle_appearance(self) -> None:
        win = self._win
        enabled = not win._voice_transcribing
        for btn, bg, border in (
            (win.mic_btn, "transparent", "none"),
            (win.pill_mic_btn, "rgba(255, 255, 255, 10)", "1px solid rgba(255, 255, 255, 20)"),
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

    def set_mic_recording_appearance(self) -> None:
        win = self._win
        for btn in (win.mic_btn, win.pill_mic_btn):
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
        if self._win._voice_recording:
            self.stop_voice_input(cancel=False)
        else:
            self.start_voice_input()

    def start_voice_input(self) -> None:
        win = self._win
        if (win._running and not win._live_active) or win._voice_transcribing or win._voice_recording:
            return
        stt_spec = win._active_stt()
        try:
            vendor, _ = voice_stt.parse_stt_spec(stt_spec)
        except ValueError as exc:
            win._show_answer(str(exc), title="Voice input", is_error=True)
            return
        if vendor == "off":
            win._show_answer(
                "Voice input is disabled in Settings (STT = off).",
                title="Voice input",
                is_error=True,
            )
            return
        key_name = voice_stt.stt_needs_key(stt_spec)
        if key_name and not config_store.secret_status(key_name).is_set:
            win._refresh_key_banner()
            win.set_expanded(True)
            win.open_settings(focus_key=True, focus_key_env=key_name)
            return
        try:
            win._speaker.stop()
            win._recorder.start()
        except voice_stt.SttError as exc:
            win._set_state("error", "Mic unavailable")
            win._show_answer(str(exc), title="Voice input", is_error=True)
            win._log.write("voice", f"Push-to-talk start error: {exc}")
            return
        win._voice_gen += 1
        win._voice_recording = True
        if not win._expanded:
            win.set_expanded(True)
        self.set_mic_recording_appearance()
        win._set_state("listening", "Listening… 0:00 · Esc cancels")
        win._voice_timer.start()

    def on_voice_tick(self) -> None:
        win = self._win
        if not win._voice_recording:
            win._voice_timer.stop()
            return
        elapsed = win._recorder.elapsed_seconds()
        mins, rem = divmod(int(elapsed), 60)
        win._set_state("listening", f"Listening… {mins}:{rem:02d} · Esc cancels")
        if elapsed >= voice_stt.MAX_RECORD_SECONDS:
            self.stop_voice_input(cancel=False)

    def stop_voice_input(self, *, cancel: bool = False) -> None:
        win = self._win
        win._voice_timer.stop()
        if cancel:
            win._voice_gen += 1
            if win._voice_recording:
                win._voice_recording = False
                win._recorder.cancel()
            win._voice_transcribing = False
            self.set_mic_idle_appearance()
            win._set_state("live" if win._live_active else "idle", "")
            return
        if not win._voice_recording:
            return
        win._voice_recording = False
        wav_path = win._recorder.stop()
        if wav_path is None:
            self.set_mic_idle_appearance()
            win._set_state("live" if win._live_active else "idle", "No speech captured")
            return
        peak_rms, duration_ms = _wav_peak_rms_and_ms(wav_path)
        if _should_skip_ptt_audio(peak_rms, duration_ms):
            try:
                wav_path.unlink(missing_ok=True)
            except OSError:
                pass  # why: the temp WAV may already be gone — the recording is discarded either way
            win._log.write(
                "voice",
                f"Skipped silent/short push-to-talk clip ({duration_ms}ms, rms={peak_rms:.4f})",
            )
            self.set_mic_idle_appearance()
            win._set_state("live" if win._live_active else "idle", "No speech detected")
            win._show_answer("No speech detected.", title="Voice input", is_error=False)
            return
        gen = win._voice_gen
        win._voice_transcribing = True
        for btn in (win.mic_btn, win.pill_mic_btn):
            btn.setEnabled(False)
            btn.set_appearance("mic", color=icons.INK3, bg="rgba(255, 255, 255, 14)")
        win._set_state("thinking", "Transcribing…")
        stt_spec = win._active_stt()
        lang = win._active_stt_language()
        env = config_store.build_child_env(
            provider=win._active_provider(),
            decider=win._active_decider(),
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
                win._log.write("voice", f"Push-to-talk STT exception: {type(exc).__name__}: {err}")
            finally:
                try:
                    wav_path.unlink(missing_ok=True)
                except OSError:
                    pass  # why: the temp WAV may already be gone — the transcription result is kept
            win.transcript_ready.emit(gen, text, err, float(peak_rms), int(duration_ms))

        threading.Thread(target=_worker, name="freefall-stt", daemon=True).start()

    def on_transcript_ready(
        self,
        gen: int,
        text: str,
        err: str,
        peak_rms: float = 0.0,
        duration_ms: int = 0,
    ) -> None:
        win = self._win
        if gen != win._voice_gen:
            return
        win._voice_transcribing = False
        self.set_mic_idle_appearance()
        if err:
            win._log.write("voice", f"Push-to-talk STT error: {err}")
            win._set_state("error", "Voice error")
            win._show_answer(err, title="Voice input", is_error=True)
            return
        cleaned = text.strip()
        lv_mod = _facade_attr("live_voice", live_voice)
        if not cleaned or lv_mod.is_likely_hallucination(cleaned, peak_rms, duration_ms):
            if cleaned:
                win._log.write(
                    "voice",
                    f"Ignored push-to-talk silence hallucination ({duration_ms}ms, rms={peak_rms:.4f}): {cleaned!r}",
                )
            win._set_state("live" if win._live_active else "idle", "No speech detected")
            win._show_answer("No speech detected.", title="Voice input", is_error=False)
            return
        win.prompt_input.setText(cleaned)
        if win._mode == "background" and not win.private_input.text().strip():
            win._set_state("idle", "Select target app")
        win.submit_prompt()

    # ---- Always-On Live Hands-Free Mode ----
    def live_mode_badge_text(self) -> str:
        win = self._win
        mode_name = _MODE_LABELS.get(win._mode, win._mode)
        return f"Live · {mode_name}"

    def live_phase_label(self) -> str:
        win = self._win
        if win._live_phase == "acting" and win._live_queued_count > 0:
            return f"Acting live ({win._live_queued_count} queued)..."
        mapping = {
            "starting": "Starting Live...",
            "listening": "Listening (Live)...",
            "hearing": "Hearing you...",
            "transcribing": "Transcribing...",
            "acting": "Acting live...",
            "speaking": "Speaking...",
            "muted": "Mic muted (Live)",
        }
        return mapping.get(win._live_phase, "Live")

    def style_live_toggle_btn(self, btn: QPushButton, active: bool, active_rgba: str, color: str) -> None:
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

    def refresh_live_bar(self) -> None:
        win = self._win
        visible = win._live_active or win._live_preview
        win.live_bar.setVisible(visible)
        win._refresh_skydive_pill(visible)
        if not visible:
            return
        win.live_mode_badge.setText(self.live_mode_badge_text())
        win.live_status_label.setText(self.live_phase_label())
        if win._live_last_transcript:
            win.live_transcript_label.setText(win._live_last_transcript)
        else:
            win.live_transcript_label.setText('Speak naturally — say "stop" or "para" anytime to cancel.')

        win.live_mute_btn.setChecked(win._live_muted)
        win.live_mute_btn.setText("Unmute Mic" if win._live_muted else "Mute Mic")
        win.live_mute_btn.setIcon(icons.ui_icon("mic", icons.HOLD if win._live_muted else icons.INK, 12))
        self.style_live_toggle_btn(
            win.live_mute_btn,
            win._live_muted,
            "rgba(255, 187, 46, 48)",
            icons.HOLD,
        )

        tts_avail = win._speaker.is_available()
        tts_on = win._tts_enabled and tts_avail
        win.live_tts_btn.setEnabled(tts_avail)
        win.live_tts_btn.setChecked(tts_on)
        win.live_tts_btn.setText("Replies: On" if tts_on else ("Replies: Off" if tts_avail else "No TTS"))
        win.live_tts_btn.setIcon(
            icons.ui_icon("speaker" if tts_on else "speaker_off", icons.LIVE if tts_on else icons.INK2, 12)
        )
        self.style_live_toggle_btn(
            win.live_tts_btn,
            tts_on,
            "rgba(34, 200, 155, 42)",
            icons.LIVE,
        )
        self.refresh_tts_toggle_btn()

    def refresh_tts_toggle_btn(self) -> None:
        win = self._win
        if not hasattr(win, "tts_toggle_btn"):
            return
        tts_avail = win._speaker.is_available()
        tts_on = win._tts_enabled and tts_avail
        win.tts_toggle_btn.setEnabled(tts_avail)
        if tts_on:
            win.tts_toggle_btn.set_appearance(
                "speaker",
                color=icons.LIVE,
                bg="rgba(34, 200, 155, 22)",
                hover_bg="rgba(34, 200, 155, 44)",
            )
            win.tts_toggle_btn.setToolTip("Spoken replies: ON (click to mute)")
        elif tts_avail:
            win.tts_toggle_btn.set_appearance(
                "speaker_off",
                color=icons.INK3,
                bg="transparent",
                hover_bg="rgba(255, 255, 255, 22)",
            )
            win.tts_toggle_btn.setToolTip("Spoken replies: OFF (click to enable)")
        else:
            win.tts_toggle_btn.set_appearance("speaker_off", color=icons.INK3, bg="transparent")
            win.tts_toggle_btn.setToolTip("TTS unavailable — configure in Settings")

    def set_tts_enabled(self, enabled: bool, *, persist: bool = False) -> None:
        win = self._win
        flag = bool(enabled)
        win._tts_enabled = flag
        win._live_tts_enabled = flag
        win._speaker.set_muted(not flag)
        if not flag:
            win._live_mic.set_echo_suppressed(False)
            win._live_tts_speaking = False
        if persist:
            cfg = win._load_config_safe()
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
                win._cfg["tts_enabled"] = flag
            except (OSError, ValueError) as exc:
                win._log.write("tts", f"Could not persist tts_enabled: {exc}")
        win._log.write("tts", f"TTS enabled={flag}")
        self.refresh_tts_toggle_btn()
        self.refresh_live_bar()

    def toggle_header_tts(self) -> None:
        self.set_tts_enabled(not self._win._tts_enabled, persist=True)

    def toggle_live_mute(self) -> None:
        win = self._win
        win._live_muted = bool(win.live_mute_btn.isChecked())
        win._live_mic.set_muted(win._live_muted)
        if win._live_muted:
            win._live_speech_active = False
            win.live_level_bar.setValue(0)
            win._live_phase = "muted"
            self.stop_live_idle_timer()
        else:
            self.restore_live_idle_phase()
            self.sync_live_idle_timer(reset=True)
        win._log.write("live", f"Mic muted={win._live_muted}")
        self.refresh_live_bar()

    def toggle_live_tts(self) -> None:
        self.set_tts_enabled(bool(self._win.live_tts_btn.isChecked()), persist=True)

    def toggle_live_mode(self) -> None:
        if self._win._live_active:
            self.stop_live_mode()
        else:
            self.start_live_mode()

    def start_live_mode(self) -> None:
        win = self._win
        if win._live_active:
            return
        if win._resetting_brain:
            win._show_answer(
                "Resetting the background brain for updated settings. Please wait a moment before starting Live mode.",
                title="Resetting brain",
                is_error=False,
            )
            return
        if win._running:
            win._show_answer(
                "Stop the current run before starting Live mode.",
                title="Busy",
                is_error=False,
            )
            return

        # Auto-select Drive mode from Dry-run or Guide so Live controls the desktop in real time.
        if win._mode in ("dry-run", "guide"):
            win._set_mode("drive")

        if win._mode == "background" and not win.private_input.text().strip():
            win.set_expanded(True)
            win._show_answer(
                "Background Live mode needs a target app name.",
                title="Target app required",
                is_error=True,
            )
            win.private_input.setFocus()
            return

        voice_engine = win._active_voice_engine()
        live_provider = win._active_live_provider()
        if voice_engine == "live_multimodal":
            ok, key_name = config_store.has_key_for_provider(live_provider)
            if not ok and key_name:
                win._refresh_key_banner()
                win.set_expanded(True)
                win.open_settings(focus_key=True, focus_key_env=key_name)
                return
            stt_spec = win._active_stt()
        else:
            ok, key_name = config_store.has_key_for_provider(win._active_provider())
            if not ok and key_name:
                win._refresh_key_banner()
                win.set_expanded(True)
                win.open_settings(focus_key=True, focus_key_env=key_name)
                return

            stt_spec = win._active_stt()
            if stt_spec != "off":
                stt_key = voice_stt.stt_needs_key(stt_spec)
                if stt_key and not config_store.secret_status(stt_key).is_set:
                    win._refresh_key_banner()
                    win.set_expanded(True)
                    win.open_settings(focus_key=True, focus_key_env=stt_key)
                    return

        lv_mod = _facade_attr("live_voice", live_voice)
        aec_active = lv_mod.detect_aec_source()
        capture_cmd = lv_mod.find_live_capture_cmd(aec_active=aec_active)
        if capture_cmd is None:
            win._set_state("error", "No mic recorder")
            win._show_answer(
                "No live audio recorder found. Install pipewire-utils (`pw-record`) or alsa-utils (`arecord`).",
                title="Live mode unavailable",
                is_error=True,
            )
            return

        vad_cfg, vad_name, vad_backend_obj = lv_mod.build_live_vad_config(
            vad_backend=win._active_vad_backend(),
            aec_active=aec_active,
        )
        if hasattr(win._live_mic, "reconfigure"):
            win._live_mic.reconfigure(
                vad_config=vad_cfg,
                vad_backend=vad_backend_obj,
                capture_cmd=capture_cmd,
            )

        backend = _facade_attr("_find_freefall_backend", _find_freefall_backend)()
        if backend is None:
            win._set_state("error", "Freefall binary not found")
            win._show_answer(
                "Could not find Freefall-x86_64.AppImage or freefall-linux on PATH.",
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
            "--stdin-tasks",
            "--mode",
            effective_mode,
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
            stt=stt_spec,
            stt_language=win._active_stt_language(),
            live_provider=live_provider,
        )

        win._live_gen += 1
        win._live_active = True
        win._live_preview = False
        win._live_backend_ready = False
        win._live_pending_tasks = []
        win._live_queued_count = 0
        win._live_interim_busy = False
        win._live_utterance_seq = 0
        win._live_cancelled_seqs.clear()
        win._retired_extractors.clear()
        win._action_extractor.reset()
        win._live_muted = False
        win._live_tts_speaking = False
        win._live_speech_active = False
        win._live_stt_inflight = 0
        win._live_turn_active = False
        win._live_task_title = ""
        win._live_subchip_text = "Starting voice..."
        win._user_expanded_during_live = False
        self.clear_slow_connection()
        self.stop_live_idle_timer()
        win._live_phase = "starting"
        win._live_last_transcript = ""
        win._live_mic.set_muted(False)
        self.sync_mic_echo_suppression()
        win._speaker.set_muted(not win._live_tts_enabled)
        win.live_level_bar.setValue(0)
        win._last_run_request = ("live", "")
        win._active_run_mode = effective_mode
        win._turn_actions = 0
        win._turn_said = False

        # Start streaming Gemini Live STT only in BYOK planner mode; in live_multimodal
        # mode the raw PipeWire AEC audio streams directly to the brain via audio.chunk.
        self.stop_live_stt_stream()
        if voice_engine != "live_multimodal":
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
                        language=win._active_stt_language(),
                        base_url=child_env.get("FREEFALL_GEMINI_BASE_URL", ""),
                        on_interim=lambda g, s, txt, p, m: win._live_interim_result_sig.emit(
                            g, s, txt, float(p), int(m)
                        ),
                        on_final=lambda g, s, txt, p, m: win._live_stt_result_sig.emit(g, txt, float(p), int(m), s),
                        on_error=lambda g, s, err: win._live_stt_error_sig.emit(g, err, s),
                        on_fallback=lambda g, s, wav, p, m: win._on_live_stream_fallback(g, s, wav, float(p), int(m)),
                        on_log=lambda msg: win._log.write("live", msg),
                    )
                    if stream.start():
                        win._live_stt_stream = stream

        # Start microphone immediately so early speech buffers while backend initializes.
        if capture_cmd is not None:
            mic_ok = win._live_mic.start()
            win._log.write("live", "mic started" if mic_ok else "mic failed to start")
            if mic_ok:
                self.play_sound_cue("listen_start")

        win._clear_timeline()
        win._doctor_report = None
        win.doctor_summary_banner.setVisible(False)
        win.answer_card.setVisible(False)
        win.retry_brain_btn.setVisible(False)
        win.consent_banner.setVisible(False)
        win.confirm_banner.setVisible(False)
        win._is_doctor = False
        # why: keep the floating pill compact during Live Drive so the 404x690 drawer never
        # covers centered desktop apps (e.g. Telegram's chat list) where Drive needs to click.
        if effective_mode == "drive" and not win._user_expanded_during_live:
            win.set_expanded(False)
        win._update_mode_card()
        self.refresh_live_bar()
        win._set_state("live", "Listening (starting Drive)..." if capture_cmd is not None else "Starting Live...")
        win._log.write(
            "live",
            f"Starting Live session (mode={win._mode}, effective_mode={effective_mode}, "
            f"aec={aec_active}, vad={vad_name})",
        )
        win._start_process(program, args, child_env)

    def stop_live_mode(self, *, close_process: bool = True) -> None:
        win = self._win
        if not win._live_active and not win._live_preview:
            return
        win._live_gen += 1
        win._live_preview = False
        was_active = win._live_active
        was_ready = win._live_backend_ready
        win._live_active = False
        win._live_backend_ready = False
        win._live_pending_tasks.clear()
        win._live_queued_count = 0
        win._live_interim_busy = False
        win._live_cancelled_seqs.clear()
        win._retired_extractors.clear()
        win._action_extractor.reset()
        win._live_phase = "idle"
        win._live_tts_speaking = False
        win._live_speech_active = False
        win._live_stt_inflight = 0
        win._live_turn_active = False
        win._live_task_title = ""
        win._live_subchip_text = ""
        win._user_expanded_during_live = False
        self.clear_slow_connection()
        self.stop_live_idle_timer()
        self.clear_coalesced_voice()
        win._live_mic.stop()
        self.stop_live_stt_stream()
        win._speaker.interrupt()
        if hasattr(win, "_voice_out_player"):
            win._voice_out_player.interrupt()
        if was_active:
            self.play_sound_cue("listen_stop")
        win.live_level_bar.setValue(0)
        self.refresh_live_bar()
        if was_active:
            win._log.write("live", "Stopping Live session")
        if close_process and win._process is not None and win._running:
            win._stop_requested = True
            if was_ready and win._active_voice_engine() == "live_multimodal":
                win._write_stdin_json({"op": "live.stop"})
            win._write_stdin_json({"op": "quit"})
            proc = win._process
            try:
                proc.waitForBytesWritten(200)
                proc.closeWriteChannel()
            except RuntimeError:
                pass  # why: the process was already deleted — the stop timer is still scheduled
            QTimer.singleShot(1800, lambda p=proc: win._process_bridge.terminate_if_current(p))
        if not win._running:
            win._set_state("idle", "")
            win._update_mode_card()
        win._refit()

    def stop_live_stt_stream(self) -> None:
        win = self._win
        stream = win._live_stt_stream
        win._live_stt_stream = None
        if stream is not None:
            stream.stop()

    def coalesce_delay_ms(self, text: str) -> int:
        lv_mod = _facade_attr("live_voice", live_voice)
        if self._win._live_speech_active or lv_mod.looks_like_incomplete_clause(text):
            return _facade_attr("LIVE_COALESCE_CONTINUE_MS", LIVE_COALESCE_CONTINUE_MS)
        return _facade_attr("LIVE_COALESCE_FAST_MS", LIVE_COALESCE_FAST_MS)

    def clear_coalesced_voice(self) -> None:
        win = self._win
        win._live_coalesce_timer.stop()
        win._live_coalesced_parts.clear()
        win._live_coalesced_peak = 0.0
        win._live_coalesced_ms = 0

    def flush_coalesced_voice(self) -> None:
        win = self._win
        parts = [p.strip() for p in win._live_coalesced_parts if p and p.strip()]
        peak_rms = win._live_coalesced_peak
        speech_ms = win._live_coalesced_ms
        self.clear_coalesced_voice()
        if not win._live_active or not parts:
            return
        combined = " ".join(parts).strip()
        lv_mod = _facade_attr("live_voice", live_voice)
        if lv_mod.is_non_command_noise(
            combined,
            peak_rms,
            speech_ms,
            noise_floor=win._live_mic.noise_floor,
        ):
            win._log.write(
                "live", f"Ignored ambient noise/filler ({speech_ms}ms, rms={peak_rms:.3f}, text={combined!r})"
            )
            if (
                not win._live_turn_active
                and not win._live_tts_speaking
                and not win._live_speech_active
                and win._live_stt_inflight == 0
            ):
                self.restore_live_idle_phase()
                self.sync_live_idle_timer(reset=True)
                self.refresh_live_bar()
            return
        win._log.write("live", f"final voice dispatch: {combined}")
        self.dispatch_live_task(combined, source="voice", queue=True)

    def on_live_raw_frame(self, pcm: bytes, _gated: bool) -> None:
        # Runs on mic capture thread; only pushes into thread-safe queue.Queue or Qt Signal.
        win = self._win
        if not win._live_active:
            return
        if win._active_voice_engine() == "live_multimodal":
            if win._live_backend_ready and not win._live_muted and not _gated and pcm:
                src_rate = int(getattr(win, "_live_mic_rate", 16000) or 16000)
                pcm_24k = resample_pcm16_mono(pcm, src_rate, 24000)
                if pcm_24k:
                    b64 = base64.b64encode(pcm_24k).decode("ascii")
                    try:
                        win._live_audio_chunk_sig.emit(b64)
                    except RuntimeError:
                        pass  # why: the window was already deleted — the audio chunk is dropped
            return
        stream = win._live_stt_stream
        if stream is not None and stream.is_running and stream.continuous:
            stream.push_continuous_pcm(win._live_gen, pcm)

    def on_live_audio_chunk_b64(self, pcm_b64: str) -> None:
        win = self._win
        if not win._live_active or not win._live_backend_ready or win._live_muted or not pcm_b64:
            return
        win._write_stdin_json({"op": "audio.chunk", "pcm_b64": pcm_b64})

    def play_voice_out(self, pcm: bytes, sample_rate: int = 24000) -> None:
        win = self._win
        if not pcm or not win._live_tts_enabled:
            return
        if hasattr(win, "_voice_out_player"):
            win._voice_out_player.play(pcm, sample_rate=sample_rate)

    def interrupt_voice_out(self) -> None:
        win = self._win
        if hasattr(win, "_voice_out_player"):
            win._voice_out_player.interrupt()

    def on_live_speech_audio(self, pcm: bytes) -> None:
        win = self._win
        if not win._live_active or win._live_muted:
            return
        stream = win._live_stt_stream
        if stream is not None and stream.is_running and not stream.continuous:
            stream.push_pcm(win._live_gen, win._live_utterance_seq, pcm)

    def on_live_speech_discarded(self) -> None:
        win = self._win
        if not win._live_active or win._live_muted:
            return
        win._live_speech_active = False
        win._action_extractor.reset()
        win._log.write("live", f"speech discarded (seq={win._live_utterance_seq})")
        stream = win._live_stt_stream
        if stream is not None and not stream.continuous and win._live_utterance_seq > 0:
            stream.cancel_turn(win._live_utterance_seq)
        if not win._live_turn_active and not win._live_tts_speaking and win._live_stt_inflight == 0:
            self.restore_live_idle_phase()
            self.sync_live_idle_timer(reset=True)
            self.refresh_live_bar()

    def on_live_stream_fallback(
        self,
        gen: int,
        utt_seq: int,
        wav_bytes: bytes,
        peak_rms: float,
        speech_ms: int,
    ) -> None:
        win = self._win
        if gen != win._live_gen or not win._live_active:
            return
        lang = win._active_stt_language()
        env = config_store.build_child_env(
            provider=win._active_provider(),
            decider=win._active_decider(),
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
            win._live_stt_result_sig.emit(gen, text, float(peak_rms), int(speech_ms), utt_seq)
        except Exception as exc:
            safe = _redact_log_text(voice_stt.redact_secret(str(exc), secret_vals), secret_vals)
            win._live_stt_error_sig.emit(gen, safe, utt_seq)

    def on_live_level(self, level: float, _speaking: bool) -> None:
        win = self._win
        if not win._live_active or win._live_muted:
            return
        pct = max(0, min(100, int(round(level * 480.0))))
        if win.live_level_bar.value() != pct:
            win.live_level_bar.setValue(pct)
        norm_level = min(1.0, max(0.0, level * 4.8))
        if hasattr(win, "pill_waveform") and (
            _speaking or norm_level >= 0.01 or win.pill_waveform.current_level() != 0.0
        ):
            win.pill_waveform.set_level(norm_level)

    def on_live_speech_start(self) -> None:
        win = self._win
        if not win._live_active or win._live_muted:
            return
        lv_mod = _facade_attr("live_voice", live_voice)
        if win._live_utterance_seq > 0:
            # why: preserve dispatched prefix for back-to-back utterances whose final STT arrives late.
            win._retired_extractors[win._live_utterance_seq] = win._action_extractor
            if len(win._retired_extractors) > 8:
                oldest = min(win._retired_extractors)
                win._retired_extractors.pop(oldest, None)
        win._live_utterance_seq += 1
        win._live_speech_active = True
        win._action_extractor = lv_mod.StreamingActionExtractor()
        win._speaker.stop()
        self.stop_live_idle_timer()
        if win._live_coalesce_timer.isActive():
            # why: resuming speech after a pause must extend coalescing before Gemini sends the first interim.
            win._live_coalesce_timer.start(_facade_attr("LIVE_COALESCE_CONTINUE_MS", LIVE_COALESCE_CONTINUE_MS))
        win._log.write("live", f"speech start (seq={win._live_utterance_seq})")
        stream = win._live_stt_stream
        if stream is not None and stream.is_running:
            stream.begin_turn(win._live_gen, win._live_utterance_seq)
        if win._live_phase in ("listening", "speaking", "starting", "transcribing"):
            win._live_phase = "hearing"
            self.refresh_live_bar()

    def on_live_mic_error(self, msg: str) -> None:
        win = self._win
        win._log.write("live", f"Mic stream error: {msg}")
        if not win._live_active:
            return
        win._live_last_transcript = f"Mic warning: {msg}"
        self.refresh_live_bar()

    def on_live_interim(self, wav_bytes: bytes, peak_rms: float, speech_ms: int) -> None:
        win = self._win
        if not win._live_active or win._live_muted or win._live_interim_busy:
            return
        if win._active_voice_engine() == "live_multimodal":
            return
        if win._live_stt_stream is not None and win._live_stt_stream.is_running:
            return
        stt_spec = win._active_stt()
        if stt_spec == "off":
            return

        gen = win._live_gen
        utt_seq = win._live_utterance_seq
        lang = win._active_stt_language()
        env = config_store.build_child_env(
            provider=win._active_provider(),
            decider=win._active_decider(),
            stt=stt_spec,
            stt_language=lang,
        )
        win._live_interim_busy = True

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
                win._log.write("live", f"Interim STT error: {type(exc).__name__}: {safe}")
            finally:
                win._live_interim_result_sig.emit(gen, utt_seq, text, float(peak_rms), int(speech_ms))

        threading.Thread(target=_worker, name="freefall-live-interim-stt", daemon=True).start()

    def on_live_interim_result(
        self,
        gen: int,
        utt_seq: int,
        text: str,
        peak_rms: float,
        speech_ms: int,
    ) -> None:
        win = self._win
        if gen != win._live_gen or not win._live_active:
            return
        win._live_interim_busy = False
        is_continuous = (
            win._live_stt_stream is not None and win._live_stt_stream.is_running and win._live_stt_stream.continuous
        )
        if (not is_continuous and utt_seq != win._live_utterance_seq) or utt_seq in win._live_cancelled_seqs:
            return
        cleaned = (text or "").strip()
        lv_mod = _facade_attr("live_voice", live_voice)
        if lv_mod.is_likely_hallucination(cleaned, peak_rms, speech_ms):
            return
        if lv_mod.is_voice_stop_command(cleaned):
            win._live_cancelled_seqs.add(utt_seq)
            self.clear_coalesced_voice()
            if win._live_stt_stream is not None:
                win._live_stt_stream.cancel_turn(utt_seq)
            win._live_speech_active = False
            win._live_pending_tasks.clear()
            win._live_queued_count = 0
            win._live_turn_active = False
            win._live_task_title = ""
            self.clear_slow_connection()
            win._action_extractor.reset()
            win._speaker.stop()
            win._write_stdin_json({"op": "cancel"})
            win._live_last_transcript = "Cancelled current action — listening"
            win._live_phase = "muted" if win._live_muted else "listening"
            win._live_subchip_text = "Mic muted" if win._live_muted else "Listening"
            # why: if TTS is still finishing asynchronously, _on_live_tts_state(False) starts the timer.
            self.sync_live_idle_timer(reset=True)
            win._append_timeline("alert", icons.HOLD, "live", f'Voice cancel: "{cleaned}"')
            win._log.write("live", f"interim voice stop: {cleaned}")
            self.refresh_live_bar()
            win._set_state("live", "Listening (Live)")
            return

        # Show interim words for immediate feedback only; dispatch the complete utterance at end of speech
        # so multi-clause requests (e.g. "open Telegram and enter the first chat") are never split into steer.
        if win._live_coalesce_timer.isActive():
            win._live_coalesce_timer.start(max(win._live_coalesce_timer.interval(), win._coalesce_delay_ms(cleaned)))
        win._live_last_transcript = f"Hearing: {cleaned}"
        self.refresh_live_bar()

    def on_live_utterance(self, wav_bytes: bytes, peak_rms: float, speech_ms: int) -> None:
        win = self._win
        if not win._live_active or win._live_muted:
            return
        if win._active_voice_engine() == "live_multimodal":
            win._live_speech_active = False
            self.restore_live_idle_phase()
            self.sync_live_idle_timer(reset=True)
            self.refresh_live_bar()
            return
        win._live_speech_active = False
        self.stop_live_idle_timer()
        stt_spec = win._active_stt()
        if stt_spec == "off":
            win._live_last_transcript = "Voice input is off — type a prompt above or configure STT in Settings."
            if not win._live_turn_active and not win._live_tts_speaking and win._live_stt_inflight == 0:
                self.restore_live_idle_phase()
                self.sync_live_idle_timer(reset=True)
            self.refresh_live_bar()
            return

        stream = win._live_stt_stream
        if stream is not None and stream.is_running:
            if stream.continuous:
                # why: continuous server VAD emits finals asynchronously (0, 1, or N per local
                # utterance), so flush_turn is a non-blocking hint and must not bump _live_stt_inflight.
                stream.flush_turn(win._live_gen, win._live_utterance_seq, peak_rms, speech_ms)
                if (
                    not win._live_turn_active
                    and not win._live_tts_speaking
                    and win._live_stt_inflight == 0
                    and not win._live_coalesce_timer.isActive()
                ):
                    self.restore_live_idle_phase()
                    self.sync_live_idle_timer(reset=True)
                    self.refresh_live_bar()
                return
            win._live_stt_inflight += 1
            if win._live_phase != "acting":
                win._live_phase = "transcribing"
                self.refresh_live_bar()
            stream.end_turn(win._live_gen, win._live_utterance_seq, peak_rms, speech_ms)
            return

        gen = win._live_gen
        utt_seq = win._live_utterance_seq
        lang = win._active_stt_language()
        env = config_store.build_child_env(
            provider=win._active_provider(),
            decider=win._active_decider(),
            stt=stt_spec,
            stt_language=lang,
        )
        win._live_stt_inflight += 1
        if win._live_phase != "acting":
            win._live_phase = "transcribing"
            self.refresh_live_bar()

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
                win._live_stt_result_sig.emit(gen, text, float(peak_rms), int(speech_ms), utt_seq)
            except Exception as exc:
                safe = _redact_log_text(voice_stt.redact_secret(str(exc), secret_vals), secret_vals)
                win._live_stt_error_sig.emit(gen, safe, utt_seq)

        threading.Thread(target=_worker, name="freefall-live-stt", daemon=True).start()

    def on_live_stt_result(
        self,
        gen: int,
        text: str,
        peak_rms: float,
        speech_ms: int,
        utt_seq: int | None = None,
    ) -> None:
        win = self._win
        if gen != win._live_gen or not win._live_active:
            return
        win._live_stt_inflight = max(0, win._live_stt_inflight - 1)
        lv_mod = _facade_attr("live_voice", live_voice)
        is_continuous = (
            win._live_stt_stream is not None and win._live_stt_stream.is_running and win._live_stt_stream.continuous
        )
        is_current = is_continuous or utt_seq is None or utt_seq == win._live_utterance_seq
        if is_current:
            win._live_speech_active = False
            extractor = win._action_extractor
        else:
            extractor = win._retired_extractors.pop(utt_seq, None) or lv_mod.StreamingActionExtractor()

        can_restore = (
            is_current
            and not win._live_turn_active
            and not win._live_tts_speaking
            and not win._live_speech_active
            and win._live_stt_inflight == 0
        )

        if utt_seq is not None and utt_seq in win._live_cancelled_seqs:
            win._live_cancelled_seqs.discard(utt_seq)
            if is_current:
                win._action_extractor.reset()
                if can_restore and win._live_phase == "transcribing":
                    self.restore_live_idle_phase()
                    self.sync_live_idle_timer(reset=True)
                    self.refresh_live_bar()
            return

        cleaned = (text or "").strip()
        if lv_mod.is_non_command_noise(
            cleaned,
            peak_rms,
            speech_ms,
            noise_floor=win._live_mic.noise_floor,
        ):
            win._log.write(
                "live", f"Ignored ambient noise/filler ({speech_ms}ms, rms={peak_rms:.3f}, text={cleaned!r})"
            )
            if is_current:
                win._action_extractor.reset()
            if can_restore:
                self.restore_live_idle_phase()
                self.sync_live_idle_timer(reset=True)
                self.refresh_live_bar()
            return

        if lv_mod.is_voice_stop_command(cleaned):
            win._speaker.stop()
            self.clear_coalesced_voice()
            win._live_pending_tasks.clear()
            win._live_queued_count = 0
            win._live_turn_active = False
            win._live_task_title = ""
            self.clear_slow_connection()
            if is_current:
                win._action_extractor.reset()
            win._write_stdin_json({"op": "cancel"})
            win._live_last_transcript = "Cancelled current action — listening"
            win._live_phase = "muted" if win._live_muted else "listening"
            win._live_subchip_text = "Mic muted" if win._live_muted else "Listening"
            # why: if TTS is still finishing asynchronously, _on_live_tts_state(False) starts the timer.
            self.sync_live_idle_timer(reset=True)
            win._append_timeline("alert", icons.HOLD, "live", f'Voice cancel: "{cleaned}"')
            win._log.write("live", f"Voice stop command: {cleaned}")
            self.refresh_live_bar()
            win._set_state("live", "Listening (Live)")
            return

        stream = win._live_stt_stream
        if stream is not None and stream.is_running and stream.continuous:
            # why: do not run extract_final here, since its leading-connector trim would drop "y "/"luego "
            # from the start of continuation fragments after a pause.
            if is_current:
                win._action_extractor.reset()
            self.stop_live_idle_timer()
            win._live_coalesced_parts.append(cleaned)
            win._live_coalesced_peak = max(win._live_coalesced_peak, peak_rms)
            win._live_coalesced_ms += max(0, speech_ms)
            combined = " ".join(win._live_coalesced_parts)
            win._live_coalesce_timer.start(win._coalesce_delay_ms(combined))
            win._live_last_transcript = f"Hearing: {combined}"
            self.refresh_live_bar()
            return

        tail = extractor.extract_final(cleaned)
        if is_current:
            win._action_extractor.reset()
        if not tail:
            win._log.write("live", "utterance already dispatched mid-speech")
            if can_restore:
                self.restore_live_idle_phase()
                self.sync_live_idle_timer(reset=True)
                self.refresh_live_bar()
            return

        win._log.write("live", f"final voice dispatch: {tail}")
        self.dispatch_live_task(tail, source="voice", queue=True)

    def on_live_stt_error(self, gen: int, err: str, utt_seq: int | None = None) -> None:
        win = self._win
        if gen != win._live_gen or not win._live_active:
            return
        win._live_stt_inflight = max(0, win._live_stt_inflight - 1)
        is_continuous = (
            win._live_stt_stream is not None and win._live_stt_stream.is_running and win._live_stt_stream.continuous
        )
        is_current = is_continuous or utt_seq is None or utt_seq == win._live_utterance_seq
        win._log.write("live", f"STT error: {err}" if is_current else f"Ignored stale STT error (seq={utt_seq}): {err}")
        if not is_current:
            return
        win._live_speech_active = False
        win._live_last_transcript = f"Voice error: {err}"
        if (
            not win._live_turn_active
            and not win._live_tts_speaking
            and not win._live_speech_active
            and win._live_stt_inflight == 0
        ):
            self.restore_live_idle_phase()
            self.sync_live_idle_timer(reset=True)
        self.refresh_live_bar()

    def dispatch_live_task(
        self,
        text: str,
        *,
        source: str = "typed",
        queue: bool = False,
        _allow_steer: bool = True,
    ) -> None:
        win = self._win
        cleaned = (text or "").strip()
        if not cleaned or not win._live_active:
            return
        self.stop_live_idle_timer()
        if source in ("voice", "live-stream") or not queue:
            win._speaker.stop()
        if not win._live_backend_ready:
            win._live_pending_tasks.append((cleaned, source, bool(queue)))
            win._live_last_transcript = f"Queued (starting Drive): {cleaned}"
            win._log.write("live", f"buffered early task ({source}, queue={queue}): {cleaned}")
            self.refresh_live_bar()
            win._set_state("live", "Queued (starting Drive)...")
            return
        title = summarize_task_title(cleaned)
        if win._live_turn_active and _allow_steer:
            win._live_task_title = title
            win._live_subchip_text = f"Steered: {title}"
            win._live_last_transcript = f'Steered: "{cleaned}"'
            win._live_phase = "acting"
            self.mark_live_progress(win._live_subchip_text, restart_timer=True)
            win._append_timeline("live", icons.SKYDIVE_BLUE_HI, "steer", cleaned)
            win._log.write("live", f"Steer ({source}): {cleaned}")
            win._write_stdin_json({"op": "steer", "text": cleaned})
        else:
            win._turn_actions = 0
            win._turn_said = False
            win._live_turn_active = True
            win._live_task_title = title
            win._live_subchip_text = title
            win._live_last_transcript = f'You: "{cleaned}"'
            win._live_phase = "acting"
            self.mark_live_progress(win._live_task_title, restart_timer=True)
            win._append_timeline("live", icons.LIVE, "you", cleaned)
            win._log.write("live", f"Task ({source}, queue={queue}): {cleaned}")
            win._write_stdin_json({"op": "task", "text": cleaned, "queue": bool(queue)})
        self.refresh_live_bar()
        win._set_state("live", win._live_task_title or "Acting live...")

    def sync_mic_echo_suppression(self) -> None:
        win = self._win
        win._live_mic.set_echo_suppressed(bool(win._live_tts_speaking or win._cue_playing))

    def play_sound_cue(self, cue_name: str) -> None:
        win = self._win
        if not hasattr(win, "_sound_cues"):
            return
        win._sound_cues.play(
            cue_name,
            on_playing=lambda playing: win._live_cue_state_sig.emit(bool(playing)),
        )

    def on_cue_state(self, playing: bool) -> None:
        self._win._cue_playing = bool(playing)
        self.sync_mic_echo_suppression()

    def on_global_voice_hotkey(self) -> None:
        self._win._bring_to_front()
        self._win.toggle_live_mode()

    def on_live_tts_state(self, speaking: bool) -> None:
        win = self._win
        win._live_tts_speaking = bool(speaking)
        self.sync_mic_echo_suppression()
        if not win._live_active:
            return
        if speaking:
            win._live_phase = "speaking"
            self.stop_live_idle_timer()
        else:
            if win._live_phase == "speaking":
                self.restore_live_idle_phase()
            # why: restart timer even if voice-stop/barge-in already moved phase off "speaking".
            self.sync_live_idle_timer(reset=True)
        self.refresh_live_bar()

    # ---- Live Subchip, Slow Connection & Idle Auto-Stop Timers ----
    def mark_live_progress(self, status_text: str | None = None, *, restart_timer: bool = False) -> None:
        win = self._win
        win._slow_connection_active = False
        win._slow_conn_timer.stop()
        if status_text is not None:
            win._live_subchip_text = status_text
        if restart_timer and win._live_active:
            win._slow_conn_timer.start()
        win._refresh_subchip()

    def clear_slow_connection(self) -> None:
        win = self._win
        win._slow_connection_active = False
        win._slow_conn_timer.stop()
        if hasattr(win, "slow_conn_badge"):
            win.slow_conn_badge.setVisible(False)

    def on_slow_connection_timeout(self) -> None:
        win = self._win
        if not win._live_active:
            return
        if win._live_phase in ("acting", "transcribing", "starting"):
            win._slow_connection_active = True
            win._refresh_subchip()

    def has_open_live_banner(self) -> bool:
        win = self._win
        confirm_open = hasattr(win, "confirm_banner") and not win.confirm_banner.isHidden()
        consent_open = hasattr(win, "consent_banner") and not win.consent_banner.isHidden()
        return confirm_open or consent_open

    def restore_live_idle_phase(self) -> None:
        win = self._win
        if win._live_muted:
            win._live_phase = "muted"
            win._live_subchip_text = "Mic muted"
        elif win._live_tts_speaking:
            win._live_phase = "speaking"
        elif win._live_turn_active:
            win._live_phase = "acting"
        elif win._live_stt_inflight > 0:
            win._live_phase = "transcribing"
        elif win._live_speech_active:
            win._live_phase = "hearing"
        else:
            win._live_phase = "listening"
            win._live_subchip_text = "Listening"

    def can_run_live_idle_timer(self) -> bool:
        win = self._win
        return (
            win._live_active
            and not win._live_preview
            and win._live_backend_ready
            and not win._live_muted
            and not win._live_turn_active
            and not win._live_tts_speaking
            and not win._live_speech_active
            and win._live_stt_inflight == 0
            and win._live_queued_count == 0
            and not win._live_pending_tasks
            and win._live_phase == "listening"
            and not self.has_open_live_banner()
        )

    def stop_live_idle_timer(self) -> None:
        win = self._win
        win._live_idle_deadline = None
        win._live_idle_last_secs = None
        if hasattr(win, "_live_idle_timer"):
            win._live_idle_timer.stop()

    def live_idle_remaining_seconds(self) -> int | None:
        win = self._win
        if win._live_idle_deadline is None or not self.can_run_live_idle_timer():
            return None
        return max(1, math.ceil(win._live_idle_deadline - time.monotonic()))

    def sync_live_idle_timer(self, *, reset: bool = False) -> None:
        win = self._win
        if not self.can_run_live_idle_timer():
            self.stop_live_idle_timer()
            return
        timeout_ms = _facade_attr("LIVE_IDLE_TIMEOUT_MS", LIVE_IDLE_TIMEOUT_MS)
        if reset or not win._live_idle_timer.isActive() or win._live_idle_deadline is None:
            win._live_idle_deadline = time.monotonic() + (timeout_ms / 1000.0)
            win._live_idle_last_secs = math.ceil(timeout_ms / 1000.0)
            win._live_idle_timer.start(timeout_ms)

    def on_live_idle_timeout(self) -> None:
        win = self._win
        if not self.can_run_live_idle_timer():
            self.stop_live_idle_timer()
            return
        timeout_ms = _facade_attr("LIVE_IDLE_TIMEOUT_MS", LIVE_IDLE_TIMEOUT_MS)
        secs = timeout_ms // 1000
        self.stop_live_idle_timer()
        win._log.write("live", f"Auto-stopping Live session after {secs}s inactivity")
        win._append_timeline("dot", icons.INK3, "live", f"Auto-stopped after {secs}s idle")
        win.stop_live_mode()
        win._set_state("idle", f"Live stopped ({secs}s idle)")

    def shutdown_voice(self) -> None:
        win = self._win
        win._voice_gen += 1
        win._voice_timer.stop()
        win._voice_transcribing = False
        if win._voice_recording:
            win._voice_recording = False
            win._recorder.cancel()
        else:
            win._recorder.cleanup()

        win._live_gen += 1
        win._live_active = False
        win._live_queued_count = 0
        win._live_speech_active = False
        win._live_stt_inflight = 0
        win._live_turn_active = False
        self.clear_slow_connection()
        self.stop_live_idle_timer()
        win._live_mic.stop()
        if hasattr(win, "_global_hotkey"):
            win._global_hotkey.stop()
        if hasattr(win, "_sound_cues"):
            win._sound_cues.close()
        if hasattr(win, "_voice_out_player"):
            win._voice_out_player.close()
        win._speaker.shutdown()


__all__ = [
    "LIVE_COALESCE_CONTINUE_MS",
    "LIVE_COALESCE_FAST_MS",
    "LIVE_IDLE_TIMEOUT_MS",
    "LiveVoiceOutPlayer",
    "PTT_MIN_DURATION_MS",
    "PTT_MIN_PEAK_RMS",
    "SLOW_CONNECTION_MS",
    "TASK_TITLE_MAX_LEN",
    "VoiceController",
    "_should_skip_ptt_audio",
    "_wav_peak_rms_and_ms",
    "find_voice_out_cmd",
    "resample_pcm16_mono",
    "summarize_task_title",
]
