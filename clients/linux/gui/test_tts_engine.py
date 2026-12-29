"""Unit tests for the ultra-fast warm Piper / cheap cloud TTS engine."""

from __future__ import annotations

import json
import struct
import sys
import tempfile
import threading
import unittest
import unittest.mock as mock
import warnings
from pathlib import Path

GUI_DIR = Path(__file__).resolve().parent
if str(GUI_DIR) not in sys.path:
    sys.path.insert(0, str(GUI_DIR))

import tts_engine  # noqa: E402


class TtsHelpersTests(unittest.TestCase):
    def test_find_audio_player_cmd_uses_raw_flags(self) -> None:
        with mock.patch(
            "tts_engine.shutil.which", side_effect=lambda n: f"/usr/bin/{n}" if n in ("pw-play", "aplay") else None
        ):
            self.assertEqual(
                tts_engine.find_audio_player_cmd(24000),
                ["pw-play", "--raw", "--format=s16", "--rate=24000", "--channels=1", "-"],
            )
        with mock.patch("tts_engine.shutil.which", side_effect=lambda n: "/usr/bin/aplay" if n == "aplay" else None):
            self.assertEqual(
                tts_engine.find_audio_player_cmd(22050),
                ["aplay", "-q", "-t", "raw", "-f", "S16_LE", "-r", "22050", "-c", "1", "-"],
            )
        with mock.patch("tts_engine.shutil.which", return_value=None):
            self.assertIsNone(tts_engine.find_audio_player_cmd(22050))

    def test_clean_host_env_strips_appimage_python_vars(self) -> None:
        dirty = {
            "PATH": "/usr/bin",
            "HOME": "/tmp/test-home",
            "PYTHONHOME": "/tmp/appimage",
            "PYTHONPATH": "/tmp/appimage/lib",
            "LD_LIBRARY_PATH": "/tmp/appimage/usr/lib",
            "PYTHONNOUSERSITE": "1",
        }
        cleaned = tts_engine._clean_host_env(dirty)
        self.assertEqual(cleaned["PATH"], "/usr/bin")
        self.assertEqual(cleaned["HOME"], "/tmp/test-home")
        for key in ("PYTHONHOME", "PYTHONPATH", "LD_LIBRARY_PATH", "PYTHONNOUSERSITE"):
            self.assertNotIn(key, cleaned)

    def test_parse_tts_spec_variants(self) -> None:
        self.assertEqual(tts_engine.parse_tts_spec(""), ("piper", ""))
        self.assertEqual(tts_engine.parse_tts_spec("auto"), ("piper", ""))
        self.assertEqual(tts_engine.parse_tts_spec("piper"), ("piper", ""))
        self.assertEqual(tts_engine.parse_tts_spec("espeak"), ("espeak", ""))
        self.assertEqual(tts_engine.parse_tts_spec("off"), ("off", ""))
        self.assertEqual(tts_engine.parse_tts_spec("openai:gpt-4o-mini-tts"), ("openai", "gpt-4o-mini-tts"))
        self.assertEqual(tts_engine.parse_tts_spec("openai:tts-1"), ("openai", "tts-1"))
        self.assertEqual(tts_engine.parse_tts_spec("openai-compatible:kokoro"), ("openai-compatible", "kokoro"))
        with self.assertRaises(ValueError):
            tts_engine.parse_tts_spec("openai:")
        with self.assertRaises(ValueError):
            tts_engine.parse_tts_spec("bogus:model")

    def test_split_sentences_keeps_short_fragments_natural(self) -> None:
        self.assertEqual(tts_engine.split_sentences(""), [])
        self.assertEqual(tts_engine.split_sentences("Hola."), ["Hola."])
        parts = tts_engine.split_sentences("Ok. Ya abrí el navegador Firefox. ¿Qué necesitás ahora?\nListo.")
        # Short trailing "Listo." (<12 chars) attaches naturally to previous sentence.
        self.assertEqual(len(parts), 2)
        self.assertEqual(parts[0], "Ok. Ya abrí el navegador Firefox.")
        self.assertEqual(parts[1], "¿Qué necesitás ahora? Listo.")
        three = tts_engine.split_sentences(
            "Ok. Ya abrí el navegador Firefox. ¿Qué necesitás ahora?\nYa quedó todo listo."
        )
        self.assertEqual(len(three), 3)
        self.assertEqual(three[2], "Ya quedó todo listo.")


class TtsSpeakerTests(unittest.TestCase):
    def test_warm_piper_worker_framed_protocol_and_sentence_streaming(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            voice = Path(tmp) / "es_ES-test.onnx"
            voice.write_bytes(b"fake")
            (Path(tmp) / "es_ES-test.onnx.json").write_text(
                json.dumps({"audio": {"sample_rate": 22050}}),
                encoding="utf-8",
            )
            pcm_out = Path(tmp) / "played.pcm"
            # Fake warm worker script implementing exact framed protocol.
            fake_worker = Path(tmp) / "fake_python.py"
            fake_worker.write_text(
                "import json, struct, sys\n"
                "for line in sys.stdin.buffer:\n"
                "    req = json.loads(line.decode('utf-8'))\n"
                "    if req.get('op') == 'quit': break\n"
                "    payload = (req['text'] + '|').encode('utf-8')\n"
                "    sys.stdout.buffer.write(struct.pack('>I', len(payload)) + payload)\n"
                "    sys.stdout.buffer.write(struct.pack('>I', 0))\n"
                "    sys.stdout.buffer.flush()\n",
                encoding="utf-8",
            )
            fake_player = [
                sys.executable,
                "-c",
                f"import sys; open({str(pcm_out)!r}, 'wb').write(sys.stdin.buffer.read())",
            ]
            done = threading.Event()
            started = threading.Event()

            # Wrap fake worker script so _WarmPiperWorker runs it directly.
            speaker = tts_engine.TtsSpeaker(
                spec="piper",
                rate=1.25,
                piper_python=sys.executable,
                piper_bin="",
                voice_path=voice,
                sample_rate=22050,
                player_cmd_fn=lambda _r: fake_player,
                espeak_bin="",
            )
            speaker._worker_script_override = fake_worker.read_text(encoding="utf-8")

            self.assertTrue(speaker.is_available())
            self.assertTrue(
                speaker.speak(
                    "Primera frase completa. Segunda frase completa.",
                    on_start=started.set,
                    on_done=done.set,
                )
            )
            self.assertTrue(started.wait(timeout=3.0))
            self.assertTrue(done.wait(timeout=3.0))
            recorded = pcm_out.read_bytes().decode("utf-8")
            self.assertEqual(recorded, "Primera frase completa.|Segunda frase completa.|")

            # Warm daemon remains alive after utterance completes!
            proc_first = speaker._piper_worker._proc if speaker._piper_worker else None
            self.assertIsNotNone(proc_first)
            assert proc_first is not None
            self.assertIsNone(proc_first.poll())

            # Second speak reuses the EXACT same warm worker PID.
            done2 = threading.Event()
            self.assertTrue(speaker.speak("Tercera frase.", on_done=done2.set))
            self.assertTrue(done2.wait(timeout=3.0))
            proc_second = speaker._piper_worker._proc if speaker._piper_worker else None
            self.assertIs(proc_first, proc_second)

            # stop() keeps warm worker alive; shutdown() terminates it cleanly.
            speaker.stop()
            self.assertIsNone(proc_first.poll())
            speaker.shutdown()
            self.assertIsNotNone(proc_first.poll())

    def test_piper_cli_fallback_when_warm_worker_unavailable(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            voice = Path(tmp) / "es_ES-test.onnx"
            voice.write_bytes(b"fake")
            pcm_out = Path(tmp) / "cli.pcm"
            fake_cli = Path(tmp) / "fake_piper.sh"
            fake_cli.write_text("#!/bin/sh\necho -n 'RAW_CLI_PCM'\n", encoding="utf-8")
            fake_cli.chmod(0o755)
            fake_player = [
                sys.executable,
                "-c",
                f"import sys; open({str(pcm_out)!r}, 'wb').write(sys.stdin.buffer.read())",
            ]
            done = threading.Event()
            speaker = tts_engine.TtsSpeaker(
                spec="piper",
                piper_python="",
                piper_bin=str(fake_cli),
                voice_path=voice,
                sample_rate=22050,
                player_cmd_fn=lambda _r: fake_player,
                espeak_bin="",
            )
            self.assertTrue(speaker.speak("Hola mundo.", on_done=done.set))
            self.assertTrue(done.wait(timeout=3.0))
            self.assertEqual(pcm_out.read_bytes(), b"RAW_CLI_PCM")

    def test_off_disabled_and_configure_hot_reload(self) -> None:
        speaker = tts_engine.TtsSpeaker(spec="off", enabled=True, player_cmd_fn=lambda _r: ["/usr/bin/pw-play"])
        self.assertFalse(speaker.is_available())
        self.assertFalse(speaker.speak("hello"))
        speaker.configure(spec="piper", enabled=False, rate=1.5)
        self.assertFalse(speaker.enabled)
        self.assertAlmostEqual(speaker.rate, 1.5, places=2)
        self.assertFalse(speaker.speak("hello"))

    def test_openai_cloud_tts_streams_pcm_with_tls_context(self) -> None:
        captured: dict[str, object] = {}
        done = threading.Event()

        class _FakeResp:
            status = 200
            reason = "OK"

            def __init__(self, payload: bytes) -> None:
                self._payload = payload
                self._sent = False

            def read(self, n: int = -1) -> bytes:
                if self._sent:
                    return b""
                self._sent = True
                return self._payload

            def close(self) -> None:
                pass

        class _FakeConn:
            def __init__(self, host: str, port: int, timeout: float = 30.0, context: object = None) -> None:
                captured["host"] = host
                captured["port"] = port
                captured["context"] = context

            def request(
                self, method: str, path: str, body: bytes | None = None, headers: dict[str, str] | None = None
            ) -> None:
                captured["method"] = method
                captured["path"] = path
                captured["body"] = body
                captured["headers"] = headers

            def getresponse(self) -> _FakeResp:
                return _FakeResp(b"\x01\x02\x03\x04")

            def close(self) -> None:
                pass

        with tempfile.TemporaryDirectory() as tmp:
            out_file = Path(tmp) / "cloud.pcm"
            fake_player = [
                sys.executable,
                "-c",
                f"import sys; open({str(out_file)!r}, 'wb').write(sys.stdin.buffer.read())",
            ]
            speaker = tts_engine.TtsSpeaker(
                spec="openai:gpt-4o-mini-tts",
                enabled=True,
                rate=1.2,
                env={"OPENAI_API_KEY": "sk-test-cloud-key"},
                player_cmd_fn=lambda r: (captured.setdefault("rate", r), fake_player)[1],
            )
            with mock.patch("http.client.HTTPSConnection", _FakeConn):
                self.assertTrue(speaker.speak("Hello world.", on_done=done.set))
                self.assertTrue(done.wait(timeout=3.0))
            self.assertEqual(captured["rate"], 24000)
            self.assertEqual(captured["path"], "/v1/audio/speech")
            self.assertIsNotNone(captured["context"])
            body = json.loads((captured["body"] or b"{}").decode("utf-8"))
            self.assertEqual(body["model"], "gpt-4o-mini-tts")
            self.assertEqual(body["response_format"], "pcm")
            self.assertEqual(body["input"], "Hello world.")
            self.assertEqual(out_file.read_bytes(), b"\x01\x02\x03\x04")

    def test_stale_tts_generation_does_not_fire_on_done(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            voice = Path(tmp) / "es_ES-test.onnx"
            voice.write_bytes(b"fake")
            gen1_started = threading.Event()
            gen1_release = threading.Event()
            gen2_started = threading.Event()
            gen2_release = threading.Event()
            events: list[str] = []
            lock = threading.Lock()
            calls = 0

            def make_proc(started_evt: threading.Event, release_evt: threading.Event) -> mock.MagicMock:
                proc = mock.MagicMock()
                proc.stdin = mock.MagicMock()
                proc.stdout = mock.MagicMock()
                proc.poll.return_value = None

                def wait_impl(*_a: object, **kw: object) -> int:
                    started_evt.wait(timeout=2.0)
                    t = kw.get("timeout")
                    if t is not None and not release_evt.is_set():
                        raise tts_engine.subprocess.TimeoutExpired("fake", float(t))
                    release_evt.wait(timeout=2.0)
                    proc.poll.return_value = 0
                    return 0

                proc.wait.side_effect = wait_impl
                proc.kill.side_effect = OSError("exiting")
                return proc

            def popen_side(*_a: object, **_kw: object) -> mock.MagicMock:
                nonlocal calls
                calls += 1
                if calls <= 2:
                    return make_proc(gen1_started, gen1_release)
                return make_proc(gen2_started, gen2_release)

            speaker = tts_engine.TtsSpeaker(
                spec="piper",
                piper_python="",
                piper_bin="/usr/bin/piper",
                voice_path=voice,
                sample_rate=22050,
                player_cmd_fn=lambda _r: ["/usr/bin/pw-play"],
                espeak_bin="",
            )
            with mock.patch("tts_engine.subprocess.Popen", side_effect=popen_side):

                def record(label: str, ev: threading.Event | None = None) -> None:
                    with lock:
                        events.append(label)
                    if ev is not None:
                        ev.set()

                self.assertTrue(
                    speaker.speak(
                        "first",
                        on_start=lambda: record("start1", gen1_started),
                        on_done=lambda: record("done1"),
                    )
                )
                self.assertTrue(gen1_started.wait(timeout=2.0))
                t1 = speaker._thread
                assert t1 is not None

                starter = threading.Thread(
                    target=lambda: speaker.speak(
                        "second",
                        on_start=lambda: record("start2", gen2_started),
                        on_done=lambda: record("done2"),
                    ),
                    daemon=True,
                )
                starter.start()
                self.assertTrue(gen2_started.wait(timeout=2.0))
                t2 = speaker._thread
                assert t2 is not None

                gen1_release.set()
                t1.join(timeout=2.0)
                starter.join(timeout=2.0)
                with lock:
                    self.assertNotIn("done1", events)
                    self.assertIn("start2", events)

                gen2_release.set()
                t2.join(timeout=2.0)
                with lock:
                    self.assertEqual(events, ["start1", "start2", "done2"])

    def test_stop_interrupts_active_playback_quickly(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fake_player = [
                sys.executable,
                "-c",
                "import time; time.sleep(10)",
            ]
            voice = Path(tmp) / "es_ES-test.onnx"
            voice.write_bytes(b"fake")
            fake_worker_script = (
                "import json, struct, sys\n"
                "for line in sys.stdin.buffer:\n"
                "    req = json.loads(line.decode('utf-8'))\n"
                "    if req.get('op') == 'quit': break\n"
                "    chunk = b'\\x00\\x00' * 1000\n"
                "    sys.stdout.buffer.write(struct.pack('>I', len(chunk)) + chunk)\n"
                "    sys.stdout.buffer.write(struct.pack('>I', 0))\n"
                "    sys.stdout.buffer.flush()\n"
            )
            started = threading.Event()
            done = threading.Event()
            speaker = tts_engine.TtsSpeaker(
                spec="piper",
                piper_python=sys.executable,
                piper_bin="",
                voice_path=voice,
                sample_rate=22050,
                player_cmd_fn=lambda _r: fake_player,
                espeak_bin="",
            )
            speaker._worker_script_override = fake_worker_script
            self.assertTrue(speaker.speak("Esto es una prueba larga.", on_start=started.set, on_done=done.set))
            self.assertTrue(started.wait(timeout=2.0))
            speaker.stop()
            t = speaker._thread
            if t is not None:
                t.join(timeout=2.0)
                self.assertFalse(t.is_alive())
            self.assertFalse(done.is_set())
            speaker.shutdown()

    def test_warm_worker_framing_helper_recovers_after_crash(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            voice = Path(tmp) / "es_ES-test.onnx"
            voice.write_bytes(b"fake")
            marker = Path(tmp) / "count.txt"
            script = (
                "import json, pathlib, struct, sys\n"
                f"p = pathlib.Path({str(marker)!r})\n"
                "n = int(p.read_text()) + 1 if p.exists() else 1\n"
                "p.write_text(str(n))\n"
                "for line in sys.stdin.buffer:\n"
                "    req = json.loads(line.decode('utf-8'))\n"
                "    if req.get('op') == 'quit': break\n"
                "    if n == 1: sys.exit(1)\n"
                "    data = b'RECOVERED'\n"
                "    sys.stdout.buffer.write(struct.pack('>I', len(data)) + data)\n"
                "    sys.stdout.buffer.write(struct.pack('>I', 0))\n"
                "    sys.stdout.buffer.flush()\n"
            )
            worker = tts_engine._WarmPiperWorker(sys.executable, voice, script_override=script)
            with warnings.catch_warnings(record=True) as caught:
                warnings.simplefilter("always", ResourceWarning)
                chunks = list(worker.iter_chunks("hola", length_scale=0.9))
                worker.shutdown()
            self.assertEqual(b"".join(chunks), b"RECOVERED")
            self.assertEqual(
                [str(w.message) for w in caught if issubclass(w.category, ResourceWarning)],
                [],
            )

    def test_strip_wav_header_excludes_trailing_riff_chunks(self) -> None:
        fmt_payload = struct.pack("<HHIIHH", 1, 1, 22050, 44100, 2, 16)
        pcm_payload = b"\x01\x02\x03\x04\x05\x06"
        list_payload = b"INFO" + b"abcd"
        riff_body = (
            b"WAVE"
            + b"fmt "
            + struct.pack("<I", len(fmt_payload))
            + fmt_payload
            + b"data"
            + struct.pack("<I", len(pcm_payload))
            + pcm_payload
            + b"LIST"
            + struct.pack("<I", len(list_payload))
            + list_payload
        )
        wav_bytes = b"RIFF" + struct.pack("<I", len(riff_body)) + riff_body
        pcm, sr = tts_engine._strip_wav_header(wav_bytes)
        self.assertEqual(sr, 22050)
        self.assertEqual(pcm, pcm_payload)

    def test_validate_tts_url_permits_localhost_loopback(self) -> None:
        self.assertEqual(
            tts_engine._validate_tts_url("http://localhost:8000/v1/", {}, require_tls=True),
            "http://localhost:8000/v1",
        )
        with self.assertRaises(RuntimeError):
            tts_engine._validate_tts_url("http://example.com:8000/v1", {}, require_tls=True)


if __name__ == "__main__":
    unittest.main()
