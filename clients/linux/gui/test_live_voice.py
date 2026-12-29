"""Unit tests for the pure-stdlib always-on live voice, VAD, extractor, STT pool, config, and icons."""

from __future__ import annotations

import array
import http.client
import io
import json
import math
import os
import sys
import tempfile
import threading
import tomllib
import wave
from pathlib import Path
from unittest import TestCase, main, mock

GUI_DIR = Path(__file__).resolve().parent
if str(GUI_DIR) not in sys.path:
    sys.path.insert(0, str(GUI_DIR))

import config_store  # noqa: E402
import live_voice  # noqa: E402
import ten_vad_backend  # noqa: E402
import voice_stt  # noqa: E402


def _make_frame(amplitude: int, samples: int = live_voice.FRAME_SAMPLES) -> bytes:
    """Build an AC alternating signed PCM16 frame (exact AC RMS = |amp|/32768, mean = 0, ZCR = 1.0)."""
    data = array.array("h", [amplitude if i % 2 == 0 else -amplitude for i in range(samples)])
    if sys.byteorder != "little":
        data.byteswap()
    return data.tobytes()


def _make_tone_frame(amplitude: int, freq_hz: float = 300.0, samples: int = live_voice.FRAME_SAMPLES) -> bytes:
    """Build a speech-like sine wave PCM16 frame at 16 kHz (default 300 Hz -> ZCR ~0.0375)."""
    omega = 2.0 * math.pi * freq_hz / live_voice.SAMPLE_RATE
    vals = [max(-32768, min(32767, int(round(amplitude * math.sin(omega * i))))) for i in range(samples)]
    data = array.array("h", vals)
    if sys.byteorder != "little":
        data.byteswap()
    return data.tobytes()


def _make_dc_frame(amplitude: int, samples: int = live_voice.FRAME_SAMPLES) -> bytes:
    """Build a constant DC-offset signed PCM16 frame."""
    data = array.array("h", [amplitude] * samples)
    if sys.byteorder != "little":
        data.byteswap()
    return data.tobytes()


def _make_dc_ramp_frame(start: int, end: int, samples: int = live_voice.FRAME_SAMPLES) -> bytes:
    """Build a linear DC-biased ramp signed PCM16 frame (simulating hardware wake transient)."""
    if samples <= 1:
        vals = [start]
    else:
        vals = [int(start + (end - start) * i / (samples - 1)) for i in range(samples)]
    data = array.array("h", vals)
    if sys.byteorder != "little":
        data.byteswap()
    return data.tobytes()


class AudioUtilsTests(TestCase):
    def test_pcm_rms_values(self) -> None:
        self.assertEqual(live_voice.pcm_rms(b""), 0.0)
        self.assertEqual(live_voice.pcm_rms(_make_frame(0)), 0.0)
        loud = live_voice.pcm_rms(_make_frame(16384))
        self.assertAlmostEqual(loud, 0.5, places=3)
        full = live_voice.pcm_rms(_make_frame(32767))
        self.assertGreater(full, 0.99)
        self.assertLessEqual(full, 1.0)
        # Constant DC frames have 0.0 AC-coupled RMS and non-zero normalized mean.
        self.assertAlmostEqual(live_voice.pcm_rms(_make_dc_frame(32767)), 0.0, places=6)
        self.assertAlmostEqual(live_voice.pcm_rms(_make_dc_frame(-32768)), 0.0, places=6)
        rms, mean = live_voice.pcm_stats(_make_dc_frame(16384))
        self.assertAlmostEqual(rms, 0.0, places=6)
        self.assertAlmostEqual(mean, 0.5, places=3)

    def test_pcm_to_wav_bytes_valid_header(self) -> None:
        pcm = _make_frame(1200, live_voice.FRAME_SAMPLES * 2)
        wav_bytes = live_voice.pcm_to_wav_bytes(pcm, sample_rate=16000)
        self.assertTrue(wav_bytes.startswith(b"RIFF"))
        self.assertEqual(len(wav_bytes), 44 + len(pcm))
        with wave.open(io.BytesIO(wav_bytes), "rb") as reader:
            self.assertEqual(reader.getnchannels(), 1)
            self.assertEqual(reader.getsampwidth(), 2)
            self.assertEqual(reader.getframerate(), 16000)
            self.assertEqual(reader.readframes(reader.getnframes()), pcm)


class VadStateMachineTests(TestCase):
    def test_default_vad_config_is_fast_for_realtime_drive(self) -> None:
        cfg = live_voice.VadConfig()
        self.assertAlmostEqual(cfg.min_speech_rms, 0.012, places=4)
        self.assertEqual(cfg.onset_frames, 3)
        self.assertEqual(cfg.min_speech_frames, 7)
        self.assertEqual(cfg.silence_frames, 22)
        self.assertEqual(cfg.warmup_frames, 14)
        self.assertEqual(cfg.dc_cooldown_frames, 4)
        self.assertEqual(cfg.echo_cooldown_frames, 12)
        self.assertEqual(cfg.noise_escape_frames, 25)
        self.assertEqual(cfg.flat_noise_escape_frames, 40)
        self.assertAlmostEqual(cfg.echo_min_rms, 0.22, places=4)
        self.assertTrue(cfg.zcr_gate_enabled)

    def test_speech_with_preroll_and_fast_silence_finalization(self) -> None:
        vad = live_voice.VadStateMachine(live_voice.VadConfig(warmup_frames=0, dc_cooldown_frames=0))
        silence = _make_tone_frame(140)  # ~0.003 RMS
        speech = _make_tone_frame(2800)  # ~0.056 RMS after HPF

        for _ in range(15):
            ev = vad.feed(silence)
            self.assertFalse(ev.speaking)
            self.assertFalse(ev.speech_started)
            self.assertIsNone(ev.utterance_pcm)
            self.assertIsNone(ev.interim_pcm)
            self.assertIsNone(ev.stream_pcm)

        for _ in range(2):
            ev = vad.feed(speech)
            self.assertFalse(ev.speaking)
            self.assertFalse(ev.speech_started)

        ev = vad.feed(speech)
        self.assertTrue(ev.speaking)
        self.assertTrue(ev.speech_started)
        self.assertIsNone(ev.utterance_pcm)
        self.assertEqual(len(ev.stream_pcm or b""), 13 * live_voice.FRAME_BYTES)

        for _ in range(9):
            ev = vad.feed(speech)
            self.assertTrue(ev.speaking)
            self.assertIsNone(ev.utterance_pcm)
            self.assertIsNone(ev.interim_pcm)
            self.assertEqual(len(ev.stream_pcm or b""), live_voice.FRAME_BYTES)

        for _ in range(21):
            ev = vad.feed(silence)
            self.assertTrue(ev.speaking)
            self.assertIsNone(ev.utterance_pcm)

        ev = vad.feed(silence)
        self.assertFalse(ev.speaking)
        self.assertIsNotNone(ev.utterance_pcm)
        assert ev.utterance_pcm is not None
        self.assertEqual(len(ev.utterance_pcm), 44 * live_voice.FRAME_BYTES)
        self.assertEqual(ev.speech_ms, 12 * live_voice.FRAME_MS)
        self.assertGreater(ev.peak_rms, 0.045)
        self.assertEqual(ev.utterance_pcm[: live_voice.FRAME_BYTES], silence)
        self.assertEqual(
            ev.utterance_pcm[10 * live_voice.FRAME_BYTES : 11 * live_voice.FRAME_BYTES],
            speech,
        )

    def test_interim_snapshot_on_micro_pause_without_affecting_final_pcm(self) -> None:
        vad = live_voice.VadStateMachine(live_voice.VadConfig(warmup_frames=0, dc_cooldown_frames=0))
        silence = _make_tone_frame(110)
        speech = _make_tone_frame(2800)

        for _ in range(5):
            vad.feed(silence)

        # 16 speech frames (480ms >= 450ms interim min).
        for _ in range(16):
            ev = vad.feed(speech)
            self.assertIsNone(ev.interim_pcm)

        # 5 quiet frames (150ms < 180ms micro-pause).
        for _ in range(5):
            ev = vad.feed(silence)
            self.assertIsNone(ev.interim_pcm)

        # 6th quiet frame (180ms) emits an interim snapshot!
        ev = vad.feed(silence)
        self.assertTrue(ev.speaking)
        self.assertIsNotNone(ev.interim_pcm)
        self.assertIsNone(ev.utterance_pcm)
        assert ev.interim_pcm is not None
        self.assertEqual(len(ev.interim_pcm), (5 + 16 + 6) * live_voice.FRAME_BYTES)

        # Next quiet frames in same micro-pause must NOT re-emit interim.
        for _ in range(3):
            ev = vad.feed(silence)
            self.assertIsNone(ev.interim_pcm)

        # Resuming speech and hitting a second micro-pause emits an updated snapshot.
        for _ in range(4):
            ev = vad.feed(speech)
            self.assertIsNone(ev.interim_pcm)
        for _ in range(5):
            ev = vad.feed(silence)
            self.assertIsNone(ev.interim_pcm)
        ev = vad.feed(silence)
        self.assertIsNotNone(ev.interim_pcm)
        assert ev.interim_pcm is not None
        self.assertEqual(len(ev.interim_pcm), (5 + 16 + 9 + 4 + 6) * live_voice.FRAME_BYTES)

        final_ev = None
        for _ in range(26):
            ev = vad.feed(silence)
            if ev.utterance_pcm is not None:
                final_ev = ev
                break
        self.assertIsNotNone(final_ev)
        assert final_ev is not None and final_ev.utterance_pcm is not None
        self.assertIsNone(final_ev.interim_pcm)
        self.assertEqual(len(final_ev.utterance_pcm), (5 + 16 + 9 + 4 + 22) * live_voice.FRAME_BYTES)

    def test_mid_phrase_540ms_pause_stays_in_single_utterance_and_660ms_finalizes(self) -> None:
        vad = live_voice.VadStateMachine(live_voice.VadConfig(warmup_frames=0, dc_cooldown_frames=0))
        silence = _make_tone_frame(110)
        speech = _make_tone_frame(2800)

        for _ in range(5):
            vad.feed(silence)
        for _ in range(10):
            ev = vad.feed(speech)
            self.assertIsNone(ev.utterance_pcm)
        self.assertTrue(vad.speaking)

        # 540ms pause (18 * 30ms < 660ms) must NOT split the utterance.
        for _ in range(18):
            ev = vad.feed(silence)
            self.assertTrue(ev.speaking)
            self.assertIsNone(ev.utterance_pcm)

        for _ in range(10):
            ev = vad.feed(speech)
            self.assertTrue(ev.speaking)
            self.assertIsNone(ev.utterance_pcm)

        for _ in range(21):
            ev = vad.feed(silence)
            self.assertTrue(ev.speaking)
            self.assertIsNone(ev.utterance_pcm)
        final_ev = vad.feed(silence)
        self.assertFalse(final_ev.speaking)
        self.assertIsNotNone(final_ev.utterance_pcm)
        assert final_ev.utterance_pcm is not None
        self.assertEqual(final_ev.speech_ms, 20 * live_voice.FRAME_MS)
        self.assertEqual(
            len(final_ev.utterance_pcm),
            (5 + 10 + 18 + 10 + 22) * live_voice.FRAME_BYTES,
        )

    def test_interim_snapshot_on_continuous_speech_interval(self) -> None:
        vad = live_voice.VadStateMachine(live_voice.VadConfig(warmup_frames=0, dc_cooldown_frames=0))
        # Modulate amplitude across syllables (>4.5 dB swing) so real speech does not trigger flat-noise escape.
        loud = _make_tone_frame(3600)
        soft = _make_tone_frame(1600)

        interim_counts: list[int] = []
        # Feed 110 continuous speech frames (~3.3s): expect interim at frame 50 and frame 100.
        for i in range(1, 111):
            ev = vad.feed(loud if (i % 6) < 4 else soft)
            if ev.interim_pcm is not None:
                interim_counts.append(i)

        self.assertEqual(len(interim_counts), 2)
        self.assertGreaterEqual(interim_counts[0], 50)
        self.assertLessEqual(interim_counts[0], 52)
        self.assertGreaterEqual(interim_counts[1] - interim_counts[0], 50)

    def test_click_rejection_and_short_utterance_discard(self) -> None:
        vad = live_voice.VadStateMachine(live_voice.VadConfig(warmup_frames=0, dc_cooldown_frames=0))
        silence = _make_tone_frame(70)
        click = _make_tone_frame(6000)

        # Two loud frames (60ms < 120ms onset) never trigger speaking.
        for _ in range(2):
            ev = vad.feed(click)
            self.assertFalse(ev.speaking)
        vad.feed(silence)

        # 5 speech frames (150ms < 210ms min) start speaking but discard on silence.
        for _ in range(5):
            vad.feed(click)
        self.assertTrue(vad.speaking)
        emitted = None
        discarded = False
        for _ in range(42):
            ev = vad.feed(silence)
            if ev.utterance_pcm is not None:
                emitted = ev.utterance_pcm
            if ev.speech_discarded:
                discarded = True
        self.assertIsNone(emitted)
        self.assertTrue(discarded)
        self.assertFalse(vad.speaking)

    def test_max_utterance_cap_forces_finalization(self) -> None:
        cfg = live_voice.VadConfig(
            pre_roll_frames=2,
            onset_frames=2,
            silence_frames=10,
            min_speech_frames=3,
            max_utterance_frames=12,
            warmup_frames=0,
            dc_cooldown_frames=0,
        )
        vad = live_voice.VadStateMachine(cfg)
        speech = _make_tone_frame(2800)

        emitted = None
        for _ in range(15):
            ev = vad.feed(speech)
            if ev.utterance_pcm is not None:
                emitted = ev.utterance_pcm
                break
        self.assertIsNotNone(emitted)
        assert emitted is not None
        self.assertEqual(len(emitted), 12 * live_voice.FRAME_BYTES)

    def test_echo_suppression_raises_threshold_with_cooldown_tail(self) -> None:
        vad = live_voice.VadStateMachine(live_voice.VadConfig(warmup_frames=0, dc_cooldown_frames=0))
        tts_echo = _make_tone_frame(6500)  # ~0.14 RMS (typical speaker TTS, below echo_min_rms=0.22)
        barge_in = _make_tone_frame(12000)  # ~0.26 RMS (loud shout breaks through)

        vad.set_echo_suppressed(True)
        floor_before = vad.noise_floor
        for _ in range(60):
            ev = vad.feed(tts_echo)
            self.assertFalse(ev.speaking)
            self.assertIsNone(ev.interim_pcm)
        self.assertEqual(vad.noise_floor, floor_before)

        vad.set_echo_suppressed(False)
        self.assertTrue(vad.echo_suppressed)
        for _ in range(11):
            ev = vad.feed(tts_echo)
            self.assertFalse(ev.speaking)
        self.assertTrue(vad.echo_suppressed)
        ev = vad.feed(tts_echo)
        self.assertFalse(vad.echo_suppressed)
        self.assertFalse(ev.speaking)

        vad.set_echo_suppressed(True)
        barge_started = False
        for _ in range(4):
            ev = vad.feed(barge_in)
            if ev.speech_started:
                barge_started = True
        self.assertTrue(vad.speaking)
        self.assertTrue(barge_started)

    def test_zcr_rejects_high_freq_hiss_and_steady_noise_escape_closes_fan(self) -> None:
        vad = live_voice.VadStateMachine(live_voice.VadConfig(warmup_frames=0, dc_cooldown_frames=0))
        floor_before_hiss = vad.noise_floor
        hiss = _make_frame(4000)
        for _ in range(20):
            ev = vad.feed(hiss)
            self.assertFalse(ev.speaking)
        self.assertEqual(vad.noise_floor, floor_before_hiss)

        hum = _make_tone_frame(2000, freq_hz=60.0)
        for _ in range(20):
            ev = vad.feed(hum)
            self.assertFalse(ev.speaking)
        self.assertEqual(vad.noise_floor, floor_before_hiss)

        # Flat steady fan/AC noise that ITSELF opens an utterance must escape after 40 frames (1.2s)
        # and raise noise_floor so it doesn't stay stuck for 25s (H1).
        fan_vad = live_voice.VadStateMachine(live_voice.VadConfig(warmup_frames=0, dc_cooldown_frames=0))
        fan = _make_tone_frame(1600, freq_hz=250.0)
        floor_before_fan = fan_vad.noise_floor
        escaped_ev = None
        for _ in range(60):
            ev = fan_vad.feed(fan)
            if ev.utterance_pcm is not None:
                escaped_ev = ev
                break
        self.assertIsNotNone(escaped_ev)
        self.assertFalse(fan_vad.speaking)
        self.assertGreater(fan_vad.noise_floor, floor_before_fan)

    def test_is_non_command_noise_filters_fillers_tags_and_low_snr_murmurs(self) -> None:
        self.assertTrue(live_voice.is_non_command_noise("[ruido]", 0.08, 900))
        self.assertTrue(live_voice.is_non_command_noise("(música)", 0.08, 900))
        self.assertTrue(live_voice.is_non_command_noise("eh", 0.08, 600))
        self.assertTrue(live_voice.is_non_command_noise("mmm", 0.08, 600))
        self.assertTrue(live_voice.is_non_command_noise("hola", 0.08, 600))
        self.assertTrue(live_voice.is_non_command_noise("sí", 0.05, 500))
        self.assertTrue(live_voice.is_non_command_noise("algo", 0.015, 500, noise_floor=0.006))
        # Explicit commands and multi-word requests always pass.
        self.assertFalse(live_voice.is_non_command_noise("para", 0.015, 400, noise_floor=0.006))
        self.assertFalse(live_voice.is_non_command_noise("atrás", 0.015, 400, noise_floor=0.006))
        self.assertFalse(live_voice.is_non_command_noise("Abre Telegram y entra en el primer chat", 0.02, 1800))

    def test_muted_drops_frames_and_resets_interim_state(self) -> None:
        vad = live_voice.VadStateMachine()
        speech = _make_tone_frame(3200)
        for _ in range(20):
            vad.feed(speech)
        self.assertTrue(vad.speaking)

        vad.set_muted(True)
        self.assertFalse(vad.speaking)
        ev = vad.feed(speech)
        self.assertEqual(ev.level, 0.0)
        self.assertFalse(ev.speaking)
        self.assertIsNone(ev.utterance_pcm)
        self.assertIsNone(ev.interim_pcm)

    def test_dc_offset_saturated_frames_rejected_without_onset_or_noise_floor_bump(self) -> None:
        vad = live_voice.VadStateMachine(live_voice.VadConfig(warmup_frames=0, dc_cooldown_frames=0))
        floor_before = vad.noise_floor
        dc_frames = [
            _make_dc_frame(32767),
            _make_dc_frame(-32768),
            _make_dc_ramp_frame(15000, 25000),
            _make_dc_ramp_frame(20000, 32000),
        ]
        for frame in dc_frames * 10:
            ev = vad.feed(frame)
            self.assertEqual(ev.level, 0.0)
            self.assertFalse(ev.speaking)
            self.assertFalse(ev.speech_started)
            self.assertIsNone(ev.utterance_pcm)
            self.assertIsNone(ev.interim_pcm)
        self.assertEqual(vad.noise_floor, floor_before)

        # Real AC speech immediately triggers onset normally after DC transients clear.
        ac_speech = _make_tone_frame(2800)
        for _ in range(2):
            ev = vad.feed(ac_speech)
            self.assertFalse(ev.speaking)
        ev = vad.feed(ac_speech)
        self.assertTrue(ev.speaking)
        self.assertTrue(ev.speech_started)

    def test_amd_suspend_wake_transient_never_triggers_false_onset(self) -> None:
        def _stats_frame(mean: float, ac_rms: float) -> bytes:
            n = live_voice.FRAME_SAMPLES
            vals = []
            for i in range(n):
                delta = ac_rms if i % 2 == 0 else -ac_rms
                sample = max(-32768, min(32767, int(round((mean + delta) * 32768.0))))
                vals.append(sample)
            data = array.array("h", vals)
            if sys.byteorder != "little":
                data.byteswap()
            return data.tobytes()

        # Real-world AMD Ryzen PipeWire pw-record --raw wake trace.
        wake_frames = [
            *[_make_dc_frame(32767) for _ in range(6)],
            _stats_frame(0.755, 0.226),
            _stats_frame(-0.0639, 0.2094),  # zero-crossing swing bypasses abs(mean) > 0.25
            _stats_frame(-0.659, 0.18),
            _stats_frame(-0.9787, 0.05),
            _stats_frame(-0.10, 0.03),
            _stats_frame(-0.01, 0.008),
        ]
        quiet_room = _stats_frame(0.001, 0.002)

        vad = live_voice.VadStateMachine()
        floor_before = vad.noise_floor
        started_count = 0
        for idx, frame in enumerate([*wake_frames, *([quiet_room] * 30)]):
            ev = vad.feed(frame)
            if idx < len(wake_frames):
                # Warmup and DC cooldown must blank the wake transient completely.
                self.assertEqual(ev.level, 0.0)
            if ev.speech_started:
                started_count += 1
            self.assertFalse(ev.speaking)
        self.assertEqual(started_count, 0)
        self.assertLessEqual(vad.noise_floor, floor_before)

        # Real speech after warmup must still detect immediately and finalize cleanly.
        speech = _make_tone_frame(2800)
        for _ in range(2):
            ev1 = vad.feed(speech)
            self.assertFalse(ev1.speech_started)
        ev2 = vad.feed(speech)
        self.assertTrue(ev2.speech_started)
        self.assertTrue(ev2.speaking)

    def test_mid_session_dc_zero_crossing_swing_blocked_by_cooldown(self) -> None:
        def _stats_frame(mean: float, ac_rms: float) -> bytes:
            n = live_voice.FRAME_SAMPLES
            vals = [
                max(-32768, min(32767, int(round((mean + (ac_rms if i % 2 == 0 else -ac_rms)) * 32768.0))))
                for i in range(n)
            ]
            data = array.array("h", vals)
            if sys.byteorder != "little":
                data.byteswap()
            return data.tobytes()

        vad = live_voice.VadStateMachine(live_voice.VadConfig(warmup_frames=0))
        quiet = _stats_frame(0.0, 0.002)
        for _ in range(5):
            vad.feed(quiet)

        # Rail swing AFTER warmup: DC high -> zero-crossing AC burst -> DC low -> quiet.
        glitch = [
            _make_dc_frame(32767),
            _stats_frame(0.755, 0.226),
            _stats_frame(-0.0639, 0.2094),
            _stats_frame(-0.04, 0.19),
            _stats_frame(-0.659, 0.18),
            _stats_frame(-0.9787, 0.05),
        ]
        floor_before = vad.noise_floor
        for frame in [*glitch, *([quiet] * 10)]:
            ev = vad.feed(frame)
            self.assertFalse(ev.speech_started)
            self.assertFalse(ev.speaking)
        self.assertLessEqual(vad.noise_floor, floor_before)

    def test_reset_rearms_warmup_frames(self) -> None:
        vad = live_voice.VadStateMachine()
        speech = _make_tone_frame(3200)
        for _ in range(vad.config.warmup_frames + 4):
            vad.feed(speech)
        self.assertTrue(vad.speaking)

        vad.reset()
        self.assertFalse(vad.speaking)
        for _ in range(vad.config.warmup_frames):
            ev = vad.feed(speech)
            self.assertEqual(ev.level, 0.0)
            self.assertFalse(ev.speaking)
            self.assertFalse(ev.speech_started)
        for _ in range(2):
            ev = vad.feed(speech)
            self.assertFalse(ev.speech_started)
        ev = vad.feed(speech)
        self.assertTrue(ev.speech_started)


class StreamingActionExtractorTests(TestCase):
    def test_spanish_sequential_clauses_dispatch_mid_speech_without_duplicates(self) -> None:
        ext = live_voice.StreamingActionExtractor()

        # Partial fragment alone must NOT dispatch.
        self.assertEqual(ext.extract_interim("Abrí"), [])
        self.assertEqual(ext.extract_interim("Abrí youtube y"), ["Abrí youtube"])

        # Same prefix re-appearing must NOT re-dispatch.
        self.assertEqual(ext.extract_interim("Abrí YouTube y buscá"), [])

        # Second clause completed by connector dispatches only the new clause.
        self.assertEqual(
            ext.extract_interim("Abrí YouTube y buscá gatitos, luego"),
            ["buscá gatitos"],
        )

        # Final strips already-dispatched prefix (tolerating minor punctuation/accent drift).
        self.assertEqual(
            ext.extract_final("Abri YouTube y busca gatitos luego bajá un poco."),
            "bajá un poco",
        )

    def test_english_clauses_and_punctuation_boundaries(self) -> None:
        ext = live_voice.StreamingActionExtractor()
        self.assertEqual(
            ext.extract_interim("Open Firefox, and search for weather. Close"),
            ["Open Firefox", "search for weather"],
        )
        self.assertEqual(
            ext.extract_final("Open Firefox and search for weather. Close the tab!"),
            "Close the tab",
        )

    def test_decimal_number_does_not_split_clause(self) -> None:
        ext = live_voice.StreamingActionExtractor()
        self.assertEqual(ext.extract_interim("Set volume to 50.5 percent"), [])
        self.assertEqual(
            ext.extract_final("Set volume to 50.5 percent"),
            "Set volume to 50.5 percent",
        )

    def test_skips_bare_connectors_and_incomplete_trailing_verb(self) -> None:
        ext = live_voice.StreamingActionExtractor()
        self.assertEqual(ext.extract_interim("y después"), [])
        self.assertEqual(ext.extract_interim("abrí,"), [])
        self.assertEqual(ext.extract_interim("then"), [])
        self.assertEqual(ext.extract_final("abrí"), "abrí")

    def test_stable_4_word_action_phrase_dispatches_on_pause(self) -> None:
        ext = live_voice.StreamingActionExtractor()
        # First call without pause holds back unpunctuated clause.
        self.assertEqual(ext.extract_interim("abrí el navegador firefox"), [])
        # Micro-pause confirms it and dispatches.
        self.assertEqual(
            ext.extract_interim("abrí el navegador firefox", is_pause=True),
            ["abrí el navegador firefox"],
        )
        # Final with identical text yields None (already dispatched).
        self.assertIsNone(ext.extract_final("Abrí el navegador Firefox."))

    def test_reset_allows_same_phrase_in_next_utterance(self) -> None:
        ext = live_voice.StreamingActionExtractor()
        self.assertEqual(ext.extract_interim("Abrí YouTube y"), ["Abrí YouTube"])
        ext.reset()
        self.assertEqual(ext.extract_interim("Abrí YouTube y"), ["Abrí YouTube"])
        self.assertIsNone(ext.extract_final("Abrí YouTube y"))

    def test_final_handles_slight_whisper_wording_drift_in_prefix(self) -> None:
        ext = live_voice.StreamingActionExtractor()
        self.assertEqual(
            ext.extract_interim("Hacé clic en el botón guardar y"),
            ["Hacé clic en el botón guardar"],
        )
        # Whisper slightly changes "Hacé" -> "Hace" and drops accent on "botón".
        self.assertEqual(
            ext.extract_final("Hace clic en el boton guardar y cerrá la ventana"),
            "cerrá la ventana",
        )

    def test_conversational_spanish_request_dispatches_on_pause(self) -> None:
        ext = live_voice.StreamingActionExtractor()
        self.assertEqual(
            ext.extract_interim("hablame sobre el clima hoy", is_pause=True),
            ["hablame sobre el clima hoy"],
        )
        self.assertIsNone(ext.extract_final("Hablame sobre el clima hoy."))


class TextFilterTests(TestCase):
    def test_is_likely_hallucination(self) -> None:
        self.assertTrue(live_voice.is_likely_hallucination("", 0.05, 1000))
        self.assertTrue(live_voice.is_likely_hallucination("...", 0.05, 1000))
        self.assertTrue(live_voice.is_likely_hallucination("Thank you.", 0.02, 800))
        self.assertTrue(live_voice.is_likely_hallucination("Thanks for watching!", 0.05, 300))
        self.assertTrue(live_voice.is_likely_hallucination("subtitles by amara.org", 0.02, 900))
        self.assertTrue(live_voice.is_likely_hallucination("Gracias.", 0.02, 800))
        self.assertTrue(live_voice.is_likely_hallucination("Suscríbete", 0.02, 800))

        self.assertFalse(live_voice.is_likely_hallucination("Thank you.", 0.08, 900))
        self.assertFalse(live_voice.is_likely_hallucination("open youtube", 0.02, 300))
        self.assertFalse(live_voice.is_likely_hallucination("para", 0.02, 300))

    def test_is_voice_stop_command_positive_and_negative(self) -> None:
        for phrase in (
            "stop",
            "STOP!",
            "cancel",
            "para",
            "pará",
            "detente",
            "detener",
            "frena",
            "frená",
            "cancela",
            "cancelá",
            "cancelar",
            "espera",
            "esperá",
            "basta",
            "callate",
            "cállate",
            "para ya",
            "stop now",
            "freefall stop",
            "Freefall, pará.",
        ):
            self.assertTrue(live_voice.is_voice_stop_command(phrase), f"expected stop for {phrase!r}")

        for phrase in (
            "",
            "open a video about how to stop procrastinating",
            "para abrir youtube hace click",
            "don't stop the music",
            "open firefox",
        ):
            self.assertFalse(live_voice.is_voice_stop_command(phrase), f"expected non-stop for {phrase!r}")

    def test_looks_like_incomplete_clause(self) -> None:
        incomplete_cases = (
            "Abrí Telegram y",
            "Open Brave and",
            "Entrá al chat luego",
            "Search for then",
            "Quiero ir a",
            "Click on the",
            "Abrí el chat porque",
            "Wait until",
            "Abrí Telegram,",
            "Abrí Telegram;",
            "Busca:",
            "Espera...",
            "Open Brave…",
            "Abrir —",
            "Abrir-",
            "y.",
            "and.",
            "Dime si",
            "SI",
            "Abrir sin",
            "Open with",
            "Copy from",
            'Espera..."',
        )
        for phrase in incomplete_cases:
            self.assertTrue(live_voice.looks_like_incomplete_clause(phrase), f"expected incomplete for {phrase!r}")

        complete_or_empty_cases = (
            "",
            "   \t\n ",
            "...",
            "…",
            ",",
            "—",
            "Abrí Telegram.",
            "Open Brave.",
            "¿Abriste Telegram?",
            "Open the first chat!",
            "Wait until.",
            "Abrí el chat porque.",
            "Abrí Telegram y.",
            "Open Brave then.",
            "Open it then.",
            "Open it y.",
            'Open it then."',
            "Abrí Telegram.)",
            "Sí",
            "Sí.",
            "SÍ",
            "Si\u0301",
            "Claro que sí",
        )
        for phrase in complete_or_empty_cases:
            self.assertFalse(live_voice.looks_like_incomplete_clause(phrase), f"expected complete/false for {phrase!r}")


class DiscoveryAndLiveMicTests(TestCase):
    def test_find_live_capture_cmd_includes_raw_flag(self) -> None:
        def fake_which(name: str) -> str | None:
            return f"/usr/bin/{name}" if name in ("pw-record", "arecord") else None

        with mock.patch("live_voice.shutil.which", side_effect=fake_which):
            self.assertEqual(
                live_voice.find_live_capture_cmd(),
                ["pw-record", "--raw", "--format=s16", "--rate=16000", "--channels=1", "-"],
            )

        with mock.patch(
            "live_voice.shutil.which", side_effect=lambda n: "/usr/bin/arecord" if n == "arecord" else None
        ):
            self.assertEqual(
                live_voice.find_live_capture_cmd(),
                ["arecord", "-q", "-t", "raw", "-f", "S16_LE", "-r", "16000", "-c", "1", "-"],
            )

        with mock.patch("live_voice.shutil.which", return_value=None):
            self.assertIsNone(live_voice.find_live_capture_cmd())

    def test_live_mic_reports_stderr_on_unexpected_exit(self) -> None:
        errors: list[str] = []
        done = threading.Event()

        def on_err(msg: str) -> None:
            errors.append(msg)
            done.set()

        stream = live_voice.LiveMicStream(
            on_error=on_err,
            capture_cmd=[
                sys.executable,
                "-c",
                "import sys; sys.stderr.write('pipewire boom\\n'); sys.exit(2)",
            ],
        )
        self.assertTrue(stream.start())
        self.assertTrue(done.wait(timeout=2.0))
        stream.stop()
        self.assertEqual(len(errors), 1)
        self.assertIn("pipewire boom", errors[0])

    def test_live_mic_emits_on_interim_and_stream_audio_callbacks(self) -> None:
        interims: list[tuple[bytes, float, int]] = []
        stream_chunks: list[bytes] = []
        finals: list[tuple[bytes, float, int]] = []
        finished = threading.Event()

        script = (
            "import array, math, sys; "
            f"n={live_voice.FRAME_SAMPLES}; "
            "w=2*math.pi*300/16000; "
            "mk=lambda a: array.array('h', [int(a*math.sin(w*i)) for i in range(n)]).tobytes(); "
            "sys.stdout.buffer.write(mk(70)*4 + mk(3000)*18 + mk(70)*42); "
            "sys.stdout.buffer.flush()"
        )

        stream = live_voice.LiveMicStream(
            on_speech_audio=lambda pcm: stream_chunks.append(pcm),
            on_interim=lambda wav, rms, ms: interims.append((wav, rms, ms)),
            on_utterance=lambda wav, rms, ms: (finals.append((wav, rms, ms)), finished.set()),
            vad_config=live_voice.VadConfig(warmup_frames=0, dc_cooldown_frames=0),
            capture_cmd=[sys.executable, "-c", script],
        )
        self.assertTrue(stream.start())
        self.assertTrue(finished.wait(timeout=3.0))
        stream.stop()
        self.assertGreaterEqual(len(stream_chunks), 1)
        self.assertGreaterEqual(len(interims), 1)
        self.assertTrue(interims[0][0].startswith(b"RIFF"))
        self.assertEqual(len(finals), 1)

    def test_discover_piper_voice_prefers_spanish_and_parses_rate(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vdir = Path(tmp)
            en_model = vdir / "en_US-lessac-medium.onnx"
            es_model = vdir / "es_ES-davefx-medium.onnx"
            en_model.write_bytes(b"fake")
            es_model.write_bytes(b"fake")
            (vdir / "es_ES-davefx-medium.onnx.json").write_text(
                json.dumps({"audio": {"sample_rate": 16000}}),
                encoding="utf-8",
            )
            found = live_voice.discover_piper_voice(vdir)
            self.assertEqual(found, (es_model, 16000))

            (vdir / "es_ES-davefx-medium.onnx.json").unlink()
            self.assertEqual(live_voice.read_piper_sample_rate(es_model), 22050)

            es_model.unlink()
            self.assertEqual(live_voice.discover_piper_voice(vdir), (en_model, 22050))

    def test_local_speaker_safe_noop_when_unavailable(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            speaker = live_voice.LocalSpeaker(
                piper_bin="",
                voices_dir=Path(tmp),
                player_cmd_fn=lambda _rate: None,
                espeak_bin="",
            )
            self.assertFalse(speaker.is_available())
            self.assertFalse(speaker.speak("hola"))
            speaker.interrupt()
            speaker.set_muted(True)
            speaker.set_muted(False)
            speaker.shutdown()

    def test_find_player_cmd_prefers_pw_play(self) -> None:
        with mock.patch(
            "tts_engine.shutil.which", side_effect=lambda n: f"/usr/bin/{n}" if n in ("pw-play", "aplay") else None
        ):
            self.assertEqual(
                live_voice.find_player_cmd(22050),
                ["pw-play", "--raw", "--format=s16", "--rate=22050", "--channels=1", "-"],
            )
        with mock.patch("tts_engine.shutil.which", side_effect=lambda n: "/usr/bin/aplay" if n == "aplay" else None):
            self.assertEqual(
                live_voice.find_player_cmd(16000),
                ["aplay", "-q", "-t", "raw", "-f", "S16_LE", "-r", "16000", "-c", "1", "-"],
            )

    def test_live_mic_read_loop_handles_closed_stdout_value_error(self) -> None:
        errors: list[str] = []
        stream = live_voice.LiveMicStream(on_error=errors.append)
        fake_proc = mock.MagicMock()
        fake_proc.poll.return_value = 0
        fake_stdout = mock.MagicMock()
        fake_stdout.read.side_effect = ValueError("read of closed file")
        fake_stdout.close.side_effect = ValueError("I/O operation on closed file")
        fake_proc.stdout = fake_stdout

        stream._stop_event.set()
        stream._read_loop(fake_proc)
        self.assertEqual(errors, [])


class VoiceSttKeepAliveAndBytesTests(TestCase):
    def test_transcribe_wav_bytes_posts_without_temp_file(self) -> None:
        wav_bytes = live_voice.pcm_to_wav_bytes(_make_frame(500, 16000))
        captured: dict[str, object] = {}

        class _FakeResp:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self) -> bytes:
                return json.dumps({"text": "  abrí firefox "}).encode("utf-8")

        class _FakeOpener:
            def open(self, req, timeout=30.0):
                captured["url"] = req.full_url
                captured["body"] = req.data
                return _FakeResp()

        with mock.patch("urllib.request.build_opener", return_value=_FakeOpener()):
            text = voice_stt.transcribe_wav_bytes(
                wav_bytes,
                "openrouter:openai/whisper-large-v3-turbo",
                language="es",
                env={"OPENROUTER_API_KEY": "sk-or-test-key"},
            )
        self.assertEqual(text, "abrí firefox")
        self.assertEqual(captured["url"], "https://openrouter.ai/api/v1/audio/transcriptions")
        assert isinstance(captured["body"], bytes)
        self.assertIn(wav_bytes, captured["body"])

        with self.assertRaises(voice_stt.SttError):
            voice_stt.transcribe_wav_bytes(
                b"RIFF123",
                "openrouter:openai/whisper-large-v3-turbo",
                env={"OPENROUTER_API_KEY": "sk-or-test-key"},
            )

    def test_keep_alive_pool_reuses_connection_and_retries_stale_socket(self) -> None:
        pool = voice_stt.KeepAliveHttpPool()
        created: list[mock.MagicMock] = []

        def make_conn(stale_first: bool = False) -> mock.MagicMock:
            conn = mock.MagicMock()
            conn.sock = mock.MagicMock()
            resp = mock.MagicMock()
            resp.status = 200
            resp.reason = "OK"
            resp.will_close = False
            resp.headers = http.client.HTTPMessage()
            resp.read.return_value = b'{"text":"ok"}'
            if stale_first:
                conn.getresponse.side_effect = http.client.RemoteDisconnected("stale")
            else:
                conn.getresponse.return_value = resp
            created.append(conn)
            return conn

        with mock.patch("http.client.HTTPSConnection", side_effect=[make_conn(False), make_conn(False)]):
            st1, _, b1 = pool.request("POST", "https://openrouter.ai/api/v1/audio/transcriptions", b"a", {}, 5.0)
            st2, _, b2 = pool.request("POST", "https://openrouter.ai/api/v1/audio/transcriptions", b"b", {}, 5.0)
            self.assertEqual((st1, b1), (200, b'{"text":"ok"}'))
            self.assertEqual((st2, b2), (200, b'{"text":"ok"}'))
            # Both requests reused the very first connection!
            self.assertEqual(created[0].request.call_count, 2)
            self.assertEqual(created[1].request.call_count, 0)

            # Force stale socket on pooled connection -> pool closes it and retries once on fresh conn.
            created[0].getresponse.side_effect = http.client.RemoteDisconnected("closed by peer")
            st3, _, b3 = pool.request("POST", "https://openrouter.ai/api/v1/audio/transcriptions", b"c", {}, 5.0)
            self.assertEqual((st3, b3), (200, b'{"text":"ok"}'))
            created[0].close.assert_called()
            self.assertEqual(created[1].request.call_count, 1)
        pool.close_all()


class ConfigStoreTtsAndGeometryTests(TestCase):
    def test_read_config_defaults_include_tts_and_window_geometry(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = config_store.read_config(Path(tmp) / "missing.toml")
            self.assertEqual(cfg["tts"], "piper")
            self.assertIs(cfg["tts_enabled"], True)
            self.assertAlmostEqual(cfg["tts_rate"], 1.1, places=2)
            self.assertEqual(cfg["window_width"], 0)
            self.assertEqual(cfg["window_height"], 0)

    def test_write_config_roundtrip_preserves_comments_and_unknown_keys(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.toml"
            cfg_path.write_text(
                '# user comment\nprovider = "openrouter:old"\ncustom_flag = "keep-me"\n\n[extra]\nanswer = 42\n',
                encoding="utf-8",
            )
            config_store.write_config(
                "openrouter:new",
                "local",
                1920,
                cfg_path,
                tts="openai:gpt-4o-mini-tts",
                tts_enabled=False,
                tts_rate=1.35,
                window_width=640,
                window_height=520,
            )
            rendered = cfg_path.read_text(encoding="utf-8")
            self.assertIn("# user comment", rendered)
            self.assertIn('custom_flag = "keep-me"', rendered)
            self.assertIn("[extra]", rendered)
            self.assertIn("answer = 42", rendered)

            parsed = tomllib.loads(rendered)
            self.assertIs(parsed["tts_enabled"], False)
            cfg = config_store.read_config(cfg_path)
            self.assertEqual(cfg["tts"], "openai:gpt-4o-mini-tts")
            self.assertIs(cfg["tts_enabled"], False)
            self.assertAlmostEqual(cfg["tts_rate"], 1.35, places=2)
            self.assertEqual(cfg["window_width"], 640)
            self.assertEqual(cfg["window_height"], 520)

    def test_clamping_tts_rate_and_window_geometry(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.toml"
            config_store.write_config(
                "fake:demo",
                "local",
                1920,
                cfg_path,
                tts_rate=5.0,
                window_width=120,
                window_height=9999,
            )
            cfg = config_store.read_config(cfg_path)
            self.assertAlmostEqual(cfg["tts_rate"], 2.0, places=2)
            self.assertEqual(cfg["window_width"], 360)
            self.assertEqual(cfg["window_height"], 1200)

            config_store.write_config(
                "fake:demo",
                "local",
                1920,
                cfg_path,
                tts_rate=0.1,
                window_width=0,
                window_height=0,
            )
            cfg2 = config_store.read_config(cfg_path)
            self.assertAlmostEqual(cfg2["tts_rate"], 0.6, places=2)
            self.assertEqual(cfg2["window_width"], 0)
            self.assertEqual(cfg2["window_height"], 0)


class ResizeGripIconTests(TestCase):
    def test_resize_grip_svg_is_distinct(self) -> None:
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        QGuiApplication = None
        icons = None
        try:
            from PySide6.QtGui import QGuiApplication  # noqa: PLC0415
            import icons  # noqa: PLC0415
        except ImportError:
            self.skipTest("PySide6 not installed")
        assert QGuiApplication is not None and icons is not None
        self._app = QGuiApplication.instance() or QGuiApplication([])
        grip = icons._ui_svg("resize_grip", "#FFFFFF")
        fallback = icons._ui_svg("__nonexistent__", "#FFFFFF")
        self.assertIn("<svg", grip)
        self.assertNotEqual(grip, fallback)
        self.assertTrue(not icons.ui_icon("resize_grip", "#FFFFFF", 16).isNull() or not icons._HAS_QT_SVG)


class RawFrameBargeInGatingTests(TestCase):
    def test_raw_frame_gated_during_tts_but_passes_on_barge_in(self) -> None:
        captured: list[tuple[bytes, bool]] = []
        tts_echo = _make_tone_frame(6500)  # ~0.14 RMS (below echo_min_rms=0.22)
        barge_in = _make_tone_frame(12000)  # ~0.26 RMS (breaks through echo_min_rms)
        payload = tts_echo * 20 + barge_in * 6

        class _FakeStdout:
            def __init__(self, data: bytes) -> None:
                self._data = data
                self._pos = 0

            def read(self, n: int) -> bytes:
                if self._pos >= len(self._data):
                    return b""
                chunk = self._data[self._pos : self._pos + n]
                self._pos += len(chunk)
                return chunk

            def close(self) -> None:
                pass

        class _FakeProc:
            def __init__(self, data: bytes) -> None:
                self.stdout = _FakeStdout(data)
                self.stderr = None

            def poll(self) -> int:
                return 0

            def wait(self, timeout: float | None = None) -> int:
                return 0

        stream = live_voice.LiveMicStream(
            vad_config=live_voice.VadConfig(warmup_frames=0, dc_cooldown_frames=0),
            on_raw_frame=lambda pcm, gated: captured.append((pcm, gated)),
            capture_cmd=["fake-rec"],
        )
        stream.set_echo_suppressed(True)
        with mock.patch("subprocess.Popen", return_value=_FakeProc(payload)):
            stream._proc = None
            stream._stop_event.clear()
            stream._read_loop(_FakeProc(payload))  # type: ignore[arg-type]

        echo_frames = captured[:20]
        self.assertEqual(len(echo_frames), 20)
        self.assertTrue(all(gated and pcm == b"\x00" * live_voice.FRAME_BYTES for pcm, gated in echo_frames))
        barge_frames = captured[20:]
        self.assertTrue(any(not gated and pcm == barge_in for pcm, gated in barge_frames))


class TenVadAndPipeWireAecTests(TestCase):
    def test_missing_onnxruntime_falls_back_to_energy(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            model_path = Path(tmp) / "ten-vad.onnx"
            model_path.write_bytes(b"fake-onnx")
            real_import = __import__

            def fake_import(name, globals=None, locals=None, fromlist=(), level=0):
                if name == "onnxruntime":
                    raise ImportError("No module named 'onnxruntime'")
                return real_import(name, globals, locals, fromlist, level)

            with (
                mock.patch("builtins.__import__", side_effect=fake_import),
                mock.patch.dict(sys.modules, {"onnxruntime": None}),
            ):
                with self.assertRaises(ten_vad_backend.TenVadUnavailable):
                    ten_vad_backend.TenVadBackend(model_path=model_path)
                self.assertEqual(
                    ten_vad_backend.select_vad_backend("auto", model_path=model_path),
                    ("energy", None),
                )
                self.assertEqual(
                    ten_vad_backend.select_vad_backend("ten-vad", model_path=model_path),
                    ("energy", None),
                )

    def test_missing_model_falls_back_to_energy(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with (
                mock.patch.dict(
                    os.environ,
                    {"FREEFALL_TEN_VAD_MODEL": "", "XDG_DATA_HOME": tmp},
                    clear=False,
                ),
                mock.patch("ten_vad_backend.find_ten_vad_model", return_value=None),
            ):
                with self.assertRaises(ten_vad_backend.TenVadUnavailable):
                    ten_vad_backend.TenVadBackend()
                self.assertEqual(ten_vad_backend.select_vad_backend("auto"), ("energy", None))
                self.assertEqual(ten_vad_backend.select_vad_backend("energy"), ("energy", None))

    def test_mocked_onnx_session_processes_hops_carries_state_and_resets(self) -> None:
        class _Node:
            def __init__(self, name: str, shape: tuple[int, ...], node_type: str) -> None:
                self.name = name
                self.shape = shape
                self.type = node_type

        class _FakeSession:
            def __init__(self) -> None:
                self.calls: list[dict[str, object]] = []
                self.next_prob = 0.82

            def get_inputs(self):
                return [
                    _Node("input", (1, 256), "tensor(float)"),
                    _Node("sr", (), "tensor(int64)"),
                    _Node("h", (2, 1, 64), "tensor(float)"),
                ]

            def get_outputs(self):
                return [_Node("prob", (1, 1), "tensor(float)"), _Node("hn", (2, 1, 64), "tensor(float)")]

            def run(self, _output_names, feed):
                self.calls.append(dict(feed))
                step = len(self.calls)
                return [self.next_prob, f"state_{step}"]

        class _FakeSessionOptions:
            def __init__(self) -> None:
                self.intra_op_num_threads = 0
                self.inter_op_num_threads = 0

        fake_sess = _FakeSession()
        fake_ort = mock.MagicMock()
        fake_ort.SessionOptions = _FakeSessionOptions
        fake_ort.InferenceSession.return_value = fake_sess

        class _FakeArray:
            def __init__(self, data) -> None:
                self._data = data

            def __truediv__(self, denom: float) -> _FakeArray:
                return _FakeArray([v / denom for v in self._data])

            def reshape(self, *shape: int):
                if shape == (-1,):
                    if isinstance(self._data, list):
                        return self._data
                    return [self._data]
                return [list(self._data)]

        fake_np = mock.MagicMock()
        fake_np.float32 = "float32"
        fake_np.int64 = "int64"
        fake_np.int16 = "int16"
        fake_np.asarray.side_effect = lambda data, dtype=None: _FakeArray(data)
        fake_np.zeros.side_effect = lambda shape, dtype=None: [[0.0] * shape[-1]]

        with tempfile.TemporaryDirectory() as tmp:
            model_path = Path(tmp) / "ten-vad.onnx"
            model_path.write_bytes(b"fake-onnx")
            real_import = __import__

            def fake_import(name, globals=None, locals=None, fromlist=(), level=0):
                if name == "onnxruntime":
                    return fake_ort
                if name == "numpy":
                    return fake_np
                return real_import(name, globals, locals, fromlist, level)

            with (
                mock.patch("builtins.__import__", side_effect=fake_import),
                mock.patch.dict(sys.modules, {"onnxruntime": fake_ort, "numpy": fake_np}),
            ):
                backend = ten_vad_backend.TenVadBackend(model_path=model_path)
                # Ensure select_vad_backend picks up the mocked ONNX runtime.
                name, selected = ten_vad_backend.select_vad_backend("auto", model_path=model_path)
                self.assertEqual(name, "ten-vad")
                self.assertIsNotNone(selected)

        # Feed a 16 ms hop (256 samples = 512 bytes) and a 30 ms frame (480 samples).
        hop_16ms = _make_tone_frame(2000, samples=256)
        p1 = backend.feed_frame(hop_16ms)
        self.assertAlmostEqual(p1, 0.82, places=3)
        self.assertEqual(len(fake_sess.calls), 1)
        self.assertIsInstance(fake_sess.calls[0]["sr"], _FakeArray)

        # 30 ms frame (480 samples): 1 full hop now, 224 samples buffered; next 30 ms runs 2 more hops.
        fake_sess.next_prob = 1.4  # clamped to 1.0
        p2 = backend.feed_frame(_make_tone_frame(2000, samples=480))
        self.assertAlmostEqual(p2, 1.0, places=3)
        self.assertEqual(len(fake_sess.calls), 2)
        self.assertEqual(fake_sess.calls[1]["h"], "state_1")

        p3 = backend.feed_frame(_make_tone_frame(2000, samples=480))
        self.assertAlmostEqual(p3, 1.0, places=3)
        self.assertEqual(len(fake_sess.calls), 4)
        self.assertEqual(fake_sess.calls[2]["h"], "state_2")
        self.assertEqual(fake_sess.calls[3]["h"], "state_3")

        # reset() clears buffered samples and restores zeroed initial state.
        backend.reset()
        p4 = backend.feed_frame(hop_16ms)
        self.assertAlmostEqual(p4, 1.0, places=3)
        self.assertEqual(len(fake_sess.calls), 5)
        self.assertIsInstance(fake_sess.calls[4]["h"], list)

        # Also verify direct session injection without numpy available.
        fake_sess.calls.clear()
        fake_sess.next_prob = 0.65
        with mock.patch("builtins.__import__", side_effect=ImportError("no numpy")):
            direct = ten_vad_backend.TenVadBackend(session=fake_sess)
            self.assertAlmostEqual(direct.feed_frame(hop_16ms), 0.65, places=3)
            self.assertEqual(fake_sess.calls[0]["sr"], 16000)

    def test_vad_state_machine_with_ten_vad_backend_and_relaxed_aec_barge_in(self) -> None:
        class _StubBackend:
            def __init__(self) -> None:
                self.resets = 0
                self.prob = 0.05

            def feed_frame(self, _pcm: bytes) -> float:
                return self.prob

            def reset(self) -> None:
                self.resets += 1

        stub = _StubBackend()
        cfg = live_voice.VadConfig(
            echo_min_rms=0.04,
            echo_cooldown_frames=2,
            frame_ms=16,
            pre_roll_frames=4,
            onset_frames=3,
            min_speech_frames=4,
            warmup_frames=0,
            dc_cooldown_frames=0,
            vad_backend="ten-vad",
        )
        vad = live_voice.VadStateMachine(cfg, backend=stub)
        self.assertTrue(vad.uses_neural_backend)

        quiet = _make_tone_frame(120, samples=256)
        speech = _make_tone_frame(3000, samples=256)  # ~0.06 RMS (> 0.04 AEC echo_min_rms)

        for _ in range(4):
            vad.feed(quiet)

        stub.prob = 0.9
        for _ in range(2):
            ev = vad.feed(speech)
            self.assertFalse(ev.speaking)
        ev = vad.feed(speech)
        self.assertTrue(ev.speaking)
        self.assertTrue(ev.speech_started)

        for _ in range(2):
            vad.feed(speech)

        # Closes after 9 hops of 16 ms (~144 ms) instead of 22 * 30 ms (660 ms).
        stub.prob = 0.05
        for _ in range(8):
            ev = vad.feed(quiet)
            self.assertTrue(ev.speaking)
            self.assertIsNone(ev.utterance_pcm)
        ev = vad.feed(quiet)
        self.assertFalse(ev.speaking)
        self.assertIsNotNone(ev.utterance_pcm)

        # With echo suppression & relaxed AEC gate (0.04), quiet echo is blocked but 0.06 barge-in passes.
        vad.set_echo_suppressed(True)
        stub.prob = 0.95
        low_echo = _make_tone_frame(700, samples=256)  # ~0.015 RMS (< 0.04)
        for _ in range(4):
            self.assertFalse(vad.feed(low_echo).speaking)
        for _ in range(3):
            ev = vad.feed(speech)
        self.assertTrue(ev.speaking)
        vad.reset()
        self.assertGreaterEqual(stub.resets, 1)

    def test_detect_aec_source_and_capture_cmd_targeting(self) -> None:
        with (
            mock.patch(
                "live_voice.shutil.which",
                side_effect=lambda n: f"/usr/bin/{n}" if n in ("pactl", "pw-record") else None,
            ),
            mock.patch(
                "live_voice.subprocess.run",
                return_value=mock.MagicMock(returncode=0, stdout="42\tfreefall_aec_source\tPipeWire\n"),
            ),
        ):
            self.assertTrue(live_voice.detect_aec_source())
            cmd = live_voice.find_live_capture_cmd()
            self.assertEqual(
                cmd,
                [
                    "pw-record",
                    "--target",
                    "freefall_aec_source",
                    "--raw",
                    "--format=s16",
                    "--rate=16000",
                    "--channels=1",
                    "-",
                ],
            )

        with (
            mock.patch(
                "live_voice.shutil.which",
                side_effect=lambda n: f"/usr/bin/{n}" if n in ("pw-cli", "pw-record") else None,
            ),
            mock.patch(
                "live_voice.subprocess.run",
                return_value=mock.MagicMock(
                    returncode=0, stdout='id 55, type PipeWire:Interface:Node\n\tnode.name = "freefall_aec_source"\n'
                ),
            ),
        ):
            self.assertTrue(live_voice.detect_aec_source())

        with (
            mock.patch(
                "live_voice.shutil.which",
                side_effect=lambda n: f"/usr/bin/{n}" if n in ("pactl", "pw-record") else None,
            ),
            mock.patch("live_voice.subprocess.run", side_effect=OSError("no pulse")),
        ):
            self.assertFalse(live_voice.detect_aec_source())
            cmd = live_voice.find_live_capture_cmd()
            self.assertEqual(
                cmd,
                ["pw-record", "--raw", "--format=s16", "--rate=16000", "--channels=1", "-"],
            )

    def test_build_live_vad_config_and_config_store_roundtrip(self) -> None:
        with mock.patch("ten_vad_backend.select_vad_backend", return_value=("energy", None)):
            cfg, name, backend = live_voice.build_live_vad_config(vad_backend="auto", aec_active=True)
            self.assertEqual(name, "energy")
            self.assertIsNone(backend)
            self.assertAlmostEqual(cfg.echo_min_rms, 0.04, places=3)
            self.assertEqual(cfg.echo_cooldown_frames, 2)

        fake_backend = mock.MagicMock()
        with mock.patch("ten_vad_backend.select_vad_backend", return_value=("ten-vad", fake_backend)):
            cfg, name, backend = live_voice.build_live_vad_config(vad_backend="ten-vad", aec_active=True)
            self.assertEqual(name, "ten-vad")
            self.assertIs(backend, fake_backend)
            self.assertEqual(cfg.frame_ms, 16)
            self.assertEqual(cfg.silence_frames, 9)
            self.assertAlmostEqual(cfg.echo_min_rms, 0.04, places=3)

        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.toml"
            self.assertEqual(config_store.read_config(cfg_path)["vad_backend"], "auto")
            config_store.write_config("fake:demo", "local", 1280, cfg_path, vad_backend="ten-vad")
            self.assertEqual(config_store.read_config(cfg_path)["vad_backend"], "ten-vad")
            config_store.write_config("fake:demo", "local", 1280, cfg_path, vad_backend="bogus")
            self.assertEqual(config_store.read_config(cfg_path)["vad_backend"], "auto")


class LiveMultimodalBridgeGuiTests(TestCase):
    def test_resample_pcm16_mono_16k_and_48k_to_24k(self) -> None:
        import voice_controller

        # 30 ms at 16 kHz = 480 samples -> 720 samples at 24 kHz
        src_16k = _make_tone_frame(8000, freq_hz=440.0, samples=480)
        out_24k = voice_controller.resample_pcm16_mono(src_16k, 16000, 24000)
        self.assertEqual(len(out_24k), 720 * 2)

        # 20 ms at 48 kHz = 960 samples -> 480 samples at 24 kHz
        src_48k = _make_tone_frame(8000, freq_hz=440.0, samples=960)
        out_from_48k = voice_controller.resample_pcm16_mono(src_48k, 48000, 24000)
        self.assertEqual(len(out_from_48k), 480 * 2)

        # 24 kHz passthrough trims trailing odd byte safely
        self.assertEqual(voice_controller.resample_pcm16_mono(b"\x01\x02\x03", 24000, 24000), b"\x01\x02")
        self.assertEqual(voice_controller.resample_pcm16_mono(b"", 16000, 24000), b"")

    def test_find_voice_out_cmd_prefers_pw_play_24k_and_player_writes_and_interrupts(self) -> None:
        import voice_controller

        with mock.patch(
            "voice_controller.shutil.which", side_effect=lambda n: "/usr/bin/pw-play" if n == "pw-play" else None
        ):
            self.assertEqual(
                voice_controller.find_voice_out_cmd(24000),
                ["pw-play", "--raw", "--format=s16", "--rate=24000", "--channels=1", "-"],
            )

        written = bytearray()
        terminated = []

        class _FakeStdin:
            def write(self, data: bytes) -> int:
                written.extend(data)
                return len(data)

            def flush(self) -> None:
                pass

            def close(self) -> None:
                pass

        class _FakeProc:
            def __init__(self) -> None:
                self.stdin = _FakeStdin()

            def poll(self) -> None:
                return None

            def terminate(self) -> None:
                terminated.append(True)

        launched: list[list[str]] = []

        def _fake_popen(cmd, **_kwargs):
            launched.append(list(cmd))
            return _FakeProc()

        player = voice_controller.LiveVoiceOutPlayer(popen_fn=_fake_popen)
        with mock.patch(
            "voice_controller.shutil.which", side_effect=lambda n: "/usr/bin/pw-play" if n == "pw-play" else None
        ):
            player.play(b"\x10\x20\x30\x40", sample_rate=24000)
            deadline = __import__("time").monotonic() + 1.0
            while bytes(written) != b"\x10\x20\x30\x40" and __import__("time").monotonic() < deadline:
                __import__("time").sleep(0.01)
            self.assertEqual(bytes(written), b"\x10\x20\x30\x40")
            self.assertEqual(
                launched[0],
                ["pw-play", "--raw", "--format=s16", "--rate=24000", "--channels=1", "-"],
            )
            player.close()
            self.assertTrue(terminated)

    def test_live_multimodal_streams_audio_chunks_and_plays_voice_out_without_stt(self) -> None:
        import base64
        from PySide6.QtWidgets import QApplication
        import freefall_gui

        app = QApplication.instance() or QApplication([])
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.toml"
            secrets_path = Path(tmp) / "secrets.env"
            config_store.write_config(
                config_store.DEFAULT_PROVIDER,
                config_store.DEFAULT_DECIDER,
                1920,
                path=cfg_path,
                voice_engine="live_multimodal",
                live_provider="gemini-live:gemini-live-1",
            )
            config_store.write_secrets({"GEMINI_API_KEY": "AIzaTestKey123456789012"}, path=secrets_path)
            orig_cfg = config_store.default_config_path
            orig_sec = config_store.default_secrets_path
            try:
                config_store.default_config_path = lambda: cfg_path
                config_store.default_secrets_path = lambda: secrets_path
                win = freefall_gui.FreefallWindow(warmup_tts=False)
            finally:
                config_store.default_config_path = orig_cfg
                config_store.default_secrets_path = orig_sec

            sent_stdin: list[dict] = []
            played_voice: list[tuple[bytes, int]] = []
            win._write_stdin_json = lambda payload: sent_stdin.append(dict(payload))
            win._voice.play_voice_out = lambda pcm, sample_rate=24000: played_voice.append((pcm, sample_rate))

            win._live_active = True
            win._live_backend_ready = True
            win._live_muted = False
            win._live_tts_enabled = True

            # live.ready triggers live.start with live_provider
            win._dispatch_event({"event": "live.ready", "mode": "drive"})
            self.assertEqual(
                sent_stdin[0],
                {"op": "live.start", "provider": "gemini-live:gemini-live-1", "speak": True},
            )

            # Raw 16 kHz AEC frame resamples to 24 kHz and emits audio.chunk
            raw_16k = _make_tone_frame(6000, samples=480)
            win._on_live_raw_frame(raw_16k, False)
            app.processEvents()
            audio_msgs = [m for m in sent_stdin if m.get("op") == "audio.chunk"]
            self.assertEqual(len(audio_msgs), 1)
            decoded = base64.b64decode(audio_msgs[0]["pcm_b64"])
            self.assertEqual(len(decoded), 720 * 2)

            # Local STT utterance callback is bypassed in live_multimodal mode
            with mock.patch("voice_stt.transcribe_wav_bytes") as stt_mock:
                win._on_live_utterance(b"RIFF...", 0.1, 300)
                stt_mock.assert_not_called()

            # Incoming voice.out plays PCM16 24 kHz audio
            out_b64 = base64.b64encode(b"\x01\x02\x03\x04").decode("ascii")
            win._dispatch_event({"event": "voice.out", "pcm_b64": out_b64, "sample_rate": 24000})
            self.assertEqual(played_voice, [(b"\x01\x02\x03\x04", 24000)])

            # live.transcript & live.state update UI cleanly
            win._dispatch_event(
                {"event": "live.state", "on": True, "provider": "gemini-live:gemini-live-1", "audio_rate": 24000}
            )
            win._dispatch_event({"event": "live.transcript", "role": "agent", "text": "Done!", "final": True})
            self.assertEqual(win._live_last_transcript, "Freefall: Done!")

            win._running = True
            win._process = mock.MagicMock()
            win.stop_live_mode(close_process=True)
            self.assertTrue(any(m.get("op") == "live.stop" for m in sent_stdin))
            win.close()


if __name__ == "__main__":
    main()
