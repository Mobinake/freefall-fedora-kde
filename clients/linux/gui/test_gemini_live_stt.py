"""Unit tests for gemini_live_stt helpers and streaming turn lifecycle."""

from __future__ import annotations

import asyncio
import json
import sys
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

GUI_DIR = Path(__file__).resolve().parent
if str(GUI_DIR) not in sys.path:
    sys.path.insert(0, str(GUI_DIR))

import gemini_live_stt  # noqa: E402
import voice_stt  # noqa: E402


class _FakeWs:
    def __init__(self, script: list[dict | Exception]) -> None:
        self.sent: list[dict] = []
        self._queue: asyncio.Queue[dict | Exception] = asyncio.Queue()
        for item in script:
            self._queue.put_nowait(item)
        self.closed = False

    async def send(self, raw: str) -> None:
        self.sent.append(json.loads(raw))

    async def recv(self) -> str:
        item = await self._queue.get()
        if isinstance(item, Exception):
            raise item
        return json.dumps(item)

    async def close(self) -> None:
        self.closed = True


class GeminiLiveSttHelpersTests(unittest.TestCase):
    def test_is_live_model_and_language_mapping(self) -> None:
        self.assertTrue(gemini_live_stt.is_gemini_live_stt_model("gemini-transcribe-live-1"))
        self.assertTrue(gemini_live_stt.is_gemini_live_stt_model("models/gemini-3.5-transcribe-live"))
        self.assertFalse(gemini_live_stt.is_gemini_live_stt_model("gemini-transcribe-1"))
        self.assertFalse(gemini_live_stt.is_gemini_live_stt_model("gemini-3.5-flash-lite"))

        self.assertEqual(gemini_live_stt.language_codes_for("es"), ["es-419"])
        self.assertEqual(gemini_live_stt.language_codes_for("en"), ["en-US"])
        self.assertEqual(gemini_live_stt.language_codes_for("pt_br"), ["pt-BR"])
        self.assertEqual(gemini_live_stt.language_codes_for("auto"), [])
        self.assertEqual(gemini_live_stt.language_codes_for(""), [])

    def test_build_ws_url_and_setup_message(self) -> None:
        self.assertTrue(gemini_live_stt.build_ws_url().startswith("wss://generativelanguage.googleapis.com/ws/"))
        self.assertEqual(
            gemini_live_stt.build_ws_url("http://127.0.0.1:9999/v1beta"),
            f"ws://127.0.0.1:9999{gemini_live_stt.BIDI_WS_PATH}",
        )
        setup = gemini_live_stt.build_setup_message(
            "models/gemini-transcribe-live-1",
            language="es",
            custom_vocabulary=["Telegram", "Brave", "Telegram"],
        )
        self.assertEqual(setup["setup"]["model"], "models/gemini-transcribe-live-1")
        self.assertEqual(setup["setup"]["generationConfig"], {"responseModalities": ["TEXT"]})
        tx = setup["setup"]["inputAudioTranscription"]
        self.assertEqual(tx["mode"], "VERBATIM")
        self.assertEqual(tx["languageCodes"], ["es-419"])
        self.assertEqual(tx["customVocabulary"], ["Telegram", "Brave", "Telegram"])

    def test_build_custom_vocabulary_dedupes_and_caps(self) -> None:
        extra = ["CustomApp", "telegram", "x" * 100, ""]
        vocab = gemini_live_stt.build_custom_vocabulary(extra=extra, include_apps=False)
        self.assertIn("CustomApp", vocab)
        self.assertEqual(sum(1 for t in vocab if t.lower() == "telegram"), 1)
        self.assertFalse(any(len(t) > gemini_live_stt.MAX_VOCAB_TERM_LEN for t in vocab))


class GeminiLiveSttStreamTests(unittest.TestCase):
    def test_cancel_closes_ws_and_prevents_stale_final_emission(self) -> None:
        sockets: list[_FakeWs] = []
        done = threading.Event()
        finals: list[tuple[int, int, str]] = []

        async def fake_connect(_url, **_kwargs):
            idx = len(sockets)
            if idx == 0:
                ws = _FakeWs([{"setupComplete": {}}])
            else:
                ws = _FakeWs(
                    [
                        {"setupComplete": {}},
                        {
                            "serverContent": {
                                "inputTranscription": {"text": "Abre Brave"},
                                "generationComplete": True,
                            }
                        },
                    ]
                )
            sockets.append(ws)
            return ws

        stream = gemini_live_stt.GeminiLiveSttStream(
            api_key="AIzaSyFakeKeyForUnitTest0123456789",
            model="gemini-transcribe-live-1",
            language="es",
            custom_vocabulary=["Brave"],
            on_final=lambda g, s, t, _p, _m: (finals.append((g, s, t)), done.set()),
        )
        with mock.patch("websockets.asyncio.client.connect", side_effect=fake_connect):
            self.assertTrue(stream.start())
            deadline = time.monotonic() + 2.0
            while not sockets and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertGreaterEqual(len(sockets), 1)

            stream.begin_turn(1, 1)
            stream.push_pcm(1, 1, b"\x00\x01" * 1600)
            stream.cancel_turn(1)
            deadline = time.monotonic() + 2.0
            while not sockets[0].closed and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertTrue(sockets[0].closed)

            stream.begin_turn(1, 2)
            stream.push_pcm(1, 2, b"\x00\x02" * 1600)
            stream.end_turn(1, 2, 0.05, 500)
            self.assertTrue(done.wait(timeout=3.0))
            stream.stop()

        self.assertEqual(finals, [(1, 2, "Abre Brave")])

    def test_ws_drop_emits_rest_fallback_and_redacts_key(self) -> None:
        secret = "AIzaSySecretUnitKey99887766554433"
        fallback_evt = threading.Event()
        captured: list[tuple[int, int, bytes]] = []
        logs: list[str] = []

        async def fail_connect(_url, **_kwargs):
            raise RuntimeError(f"boom {secret}")

        stream = gemini_live_stt.GeminiLiveSttStream(
            api_key=secret,
            model="gemini-transcribe-live-1",
            language="es",
            continuous=False,
            custom_vocabulary=["Telegram"],
            on_fallback=lambda g, s, wav, _p, _m: (captured.append((g, s, wav)), fallback_evt.set()),
            on_log=logs.append,
        )
        with mock.patch("websockets.asyncio.client.connect", side_effect=fail_connect):
            stream.start()
            stream.begin_turn(2, 5)
            stream.push_pcm(2, 5, b"\x10\x00" * 1600)
            stream.end_turn(2, 5, 0.06, 600)
            self.assertTrue(fallback_evt.wait(timeout=3.0))
            stream.stop()

        self.assertEqual(len(captured), 1)
        self.assertEqual(captured[0][:2], (2, 5))
        self.assertTrue(captured[0][2].startswith(b"RIFF"))
        self.assertTrue(any("[REDACTED]" in line for line in logs))
        self.assertFalse(any(secret in line for line in logs))

    def test_voice_stt_live_model_falls_back_to_rest_transcribe_1(self) -> None:
        wav = b"RIFF" + b"\x00" * 1200
        seen_urls: list[str] = []

        def fake_open_json(req, **_kwargs):
            seen_urls.append(req.full_url)
            return {
                "candidates": [
                    {"finishReason": "STOP", "content": {"parts": [{"text": "abre telegram"}]}}
                ]
            }

        with (
            mock.patch.object(
                gemini_live_stt,
                "transcribe_wav_bytes_live",
                side_effect=voice_stt.SttError("ws down"),
            ),
            mock.patch.object(voice_stt, "_open_json", side_effect=fake_open_json),
        ):
            text = voice_stt.transcribe_wav_bytes(
                wav,
                "gemini:gemini-transcribe-live-1",
                language="es",
                env={"GEMINI_API_KEY": "AIzaSyFallbackTestKey01234567890ab"},
            )
        self.assertEqual(text, "abre telegram")
        self.assertTrue(seen_urls[0].endswith("/models/gemini-transcribe-1:generateContent"))

    def test_continuous_streaming_batches_frames_and_emits_server_turn(self) -> None:
        sockets: list[_FakeWs] = []
        done = threading.Event()
        finals: list[tuple[int, int, str]] = []

        async def fake_connect(_url, **_kwargs):
            ws = _FakeWs([{"setupComplete": {}}])
            orig_send = ws.send

            replied = False

            async def send_and_reply(raw: str) -> None:
                nonlocal replied
                await orig_send(raw)
                msg = json.loads(raw)
                if not replied and "realtimeInput" in msg and "audio" in msg["realtimeInput"]:
                    replied = True
                    ws._queue.put_nowait(
                        {
                            "serverContent": {
                                "inputTranscription": {"text": "Quiero que abras Telegram."},
                                "generationComplete": True,
                            }
                        }
                    )

            ws.send = send_and_reply  # type: ignore[method-assign]
            sockets.append(ws)
            return ws

        stream = gemini_live_stt.GeminiLiveSttStream(
            api_key="AIzaSyFakeKeyForUnitTest0123456789",
            model="gemini-transcribe-live-1",
            language="es",
            continuous=True,
            custom_vocabulary=["Telegram"],
            on_final=lambda g, s, t, _p, _m: (finals.append((g, s, t)), done.set()),
        )
        with mock.patch("websockets.asyncio.client.connect", side_effect=fake_connect):
            self.assertTrue(stream.start())
            # 4 x 960B (30ms) frames = 3840B >= 3200B chunk threshold -> sends 1 batched audio message.
            for _ in range(4):
                stream.push_continuous_pcm(1, b"\x01\x00" * 480)
            self.assertTrue(done.wait(timeout=3.0))
            stream.stop()

        self.assertEqual(len(finals), 1)
        self.assertEqual(finals[0][2], "Quiero que abras Telegram.")
        audio_msgs = [m for m in sockets[0].sent if "realtimeInput" in m and "audio" in m["realtimeInput"]]
        self.assertGreaterEqual(len(audio_msgs), 1)


if __name__ == "__main__":
    unittest.main()
