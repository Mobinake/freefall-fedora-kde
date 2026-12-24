"""Unit tests for pure-stdlib PipeWire audio cue synthesis and playback."""

from __future__ import annotations

import array
import io
import sys
import threading
import unittest
from pathlib import Path
from unittest import mock

GUI_DIR = Path(__file__).resolve().parent
if str(GUI_DIR) not in sys.path:
    sys.path.insert(0, str(GUI_DIR))

import sound_cues  # noqa: E402


def _decode_s16le(pcm: bytes) -> array.array:
    samples = array.array("h")
    samples.frombytes(pcm)
    if sys.byteorder != "little":
        samples.byteswap()
    return samples


class SoundCueSynthesisTests(unittest.TestCase):
    def test_cached_cues_are_valid_soft_s16le_with_clean_edges(self) -> None:
        expected = ("listen_start", "listen_stop", "confirm")
        for name in expected:
            with self.subTest(cue=name):
                pcm = sound_cues.get_cue_pcm(name)
                self.assertIsNotNone(pcm)
                assert pcm is not None
                self.assertEqual(len(pcm) % 2, 0)
                samples = _decode_s16le(pcm)
                duration_ms = len(samples) * 1000.0 / sound_cues.SAMPLE_RATE
                self.assertGreaterEqual(duration_ms, 85.0)
                self.assertLessEqual(duration_ms, 150.0)
                peak = max(abs(s) for s in samples)
                self.assertGreater(peak, 1000)
                # Soft chime without clipping (< 40% full scale).
                self.assertLess(peak, 13000)
                # Fade-in / fade-out keeps start and end near zero to prevent clicks.
                self.assertLess(abs(samples[0]), 200)
                self.assertLess(abs(samples[-1]), 200)

        self.assertIsNone(sound_cues.get_cue_pcm("unknown_cue"))


class SoundCuePlayerTests(unittest.TestCase):
    def test_disabled_and_unknown_cue_return_false_without_spawning(self) -> None:
        calls: list[bool] = []
        player = sound_cues.SoundCuePlayer(enabled=False, player_cmd=["pw-play", "--raw", "-"])
        with mock.patch("subprocess.Popen") as popen:
            self.assertFalse(player.play("listen_start", on_playing=calls.append))
            popen.assert_not_called()
        self.assertEqual(calls, [])

        player.enabled = True
        with mock.patch("subprocess.Popen") as popen:
            self.assertFalse(player.play("does_not_exist", on_playing=calls.append))
            popen.assert_not_called()
        self.assertEqual(calls, [])
        player.close()

    def test_find_player_cmd_matches_pw_play_and_aplay_raw_contract(self) -> None:
        with mock.patch("shutil.which", side_effect=lambda name: "/usr/bin/pw-play" if name == "pw-play" else None):
            self.assertEqual(
                sound_cues.find_player_cmd(),
                ["pw-play", "--raw", "--format=s16", "--rate=16000", "--channels=1", "-"],
            )
        with mock.patch("shutil.which", side_effect=lambda name: "/usr/bin/aplay" if name == "aplay" else None):
            self.assertEqual(
                sound_cues.find_player_cmd(),
                ["aplay", "-q", "-t", "raw", "-f", "S16_LE", "-r", "16000", "-c", "1", "-"],
            )
        with mock.patch("shutil.which", return_value=None):
            self.assertIsNone(sound_cues.find_player_cmd())

    def test_play_invokes_player_non_blocking_with_on_playing_order(self) -> None:
        events: list[bool] = []
        done = threading.Event()
        written = io.BytesIO()
        started_cmd: list[str] = []

        class _FakeStdin:
            def write(self, data: bytes) -> int:
                return written.write(data)

            def flush(self) -> None:
                return None

            def close(self) -> None:
                return None

        class _FakeProc:
            def __init__(self, cmd, **kwargs) -> None:
                started_cmd.extend(cmd)
                self.stdin = _FakeStdin()

            def wait(self, timeout=None) -> int:
                return 0

            def poll(self) -> int | None:
                return 0

            def terminate(self) -> None:
                return None

            def kill(self) -> None:
                return None

        def on_playing(active: bool) -> None:
            events.append(active)
            if not active:
                done.set()

        player = sound_cues.SoundCuePlayer(
            player_cmd=["pw-play", "--raw", "--format=s16", "--rate=16000", "--channels=1", "-"]
        )
        with mock.patch("subprocess.Popen", side_effect=_FakeProc):
            ok = player.play("listen_start", on_playing=on_playing)
            self.assertTrue(ok)
            self.assertTrue(done.wait(timeout=2.0))
        player.close()

        self.assertEqual(events, [True, False])
        self.assertEqual(
            started_cmd,
            ["pw-play", "--raw", "--format=s16", "--rate=16000", "--channels=1", "-"],
        )
        self.assertEqual(written.getvalue(), sound_cues.get_cue_pcm("listen_start"))

    def test_missing_player_or_pipe_error_never_raises(self) -> None:
        player = sound_cues.SoundCuePlayer(player_cmd=None)
        with mock.patch("sound_cues.find_player_cmd", return_value=None):
            self.assertFalse(player.play("confirm"))

        events: list[bool] = []
        done = threading.Event()

        def on_playing(active: bool) -> None:
            events.append(active)
            if not active:
                done.set()

        player2 = sound_cues.SoundCuePlayer(player_cmd=["pw-play", "--raw", "-"])
        with mock.patch("subprocess.Popen", side_effect=OSError("no audio daemon")):
            self.assertTrue(player2.play("listen_stop", on_playing=on_playing))
            self.assertTrue(done.wait(timeout=2.0))
        self.assertEqual(events, [True, False])
        player2.close()

    def test_close_terminates_active_process_and_blocks_future_plays(self) -> None:
        started = threading.Event()
        release = threading.Event()
        terminated = threading.Event()
        events: list[bool] = []

        class _FakeProc:
            def __init__(self, cmd, **kwargs) -> None:
                self.stdin = io.BytesIO()
                self._done = False
                started.set()

            def wait(self, timeout=None) -> int:
                release.wait(timeout=2.0)
                self._done = True
                return 0

            def poll(self) -> int | None:
                return 0 if self._done else None

            def terminate(self) -> None:
                terminated.set()
                release.set()

            def kill(self) -> None:
                terminated.set()
                release.set()

        player = sound_cues.SoundCuePlayer(player_cmd=["pw-play", "--raw", "-"])
        with mock.patch("subprocess.Popen", side_effect=_FakeProc):
            self.assertTrue(player.play("confirm", on_playing=events.append))
            self.assertTrue(started.wait(timeout=2.0))
            player.close()

        self.assertTrue(terminated.is_set())
        self.assertEqual(events, [True, False])
        self.assertFalse(player.play("listen_start"))


if __name__ == "__main__":
    unittest.main()
