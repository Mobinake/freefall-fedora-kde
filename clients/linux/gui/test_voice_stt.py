"""Real-loopback HTTP tests for voice_stt keep-alive pooling and urllib integration."""

from __future__ import annotations

import http.server
import io
import json
import sys
import threading
import unittest
import urllib.request
import wave
from pathlib import Path

GUI_DIR = Path(__file__).resolve().parent
if str(GUI_DIR) not in sys.path:
    sys.path.insert(0, str(GUI_DIR))

import voice_stt  # noqa: E402


def _make_wav_bytes(samples: int = 1600) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(16000)
        wav.writeframes(b"\x00\x00" * samples)
    return buf.getvalue()


class _ScriptedSttServer:
    """Thread-safe loopback HTTP/1.1 server that scripts responses and tracks connections."""

    def __init__(self) -> None:
        self.responses: list[tuple[int, str, dict[str, object], dict[str, str]]] = []
        self.requests: list[tuple[str, str, dict[str, str], bytes]] = []
        self.connection_ids: list[int] = []
        self.drop_next_before_reply = False
        self._lock = threading.Lock()
        self._next_conn_id = 0
        self._server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), self._make_handler())
        self.port = self._server.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}/v1"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    def _make_handler(self) -> type[http.server.BaseHTTPRequestHandler]:
        owner = self

        class _Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def setup(self) -> None:
                super().setup()
                with owner._lock:
                    owner._next_conn_id += 1
                    self._conn_id = owner._next_conn_id

            def log_message(self, format: str, *args) -> None:  # noqa: A002
                return

            def _reply(self) -> None:
                length = int(self.headers.get("Content-Length") or "0")
                body = self.rfile.read(length) if length > 0 else b""
                headers = {k.lower(): v for k, v in self.headers.items()}
                with owner._lock:
                    owner.requests.append((self.command, self.path, headers, body))
                    owner.connection_ids.append(self._conn_id)
                    if owner.drop_next_before_reply:
                        owner.drop_next_before_reply = False
                        self.close_connection = True
                        return
                    if owner.responses:
                        status, reason, payload, extra_headers = owner.responses.pop(0)
                    else:
                        status, reason, payload, extra_headers = (
                            200,
                            "OK",
                            {"text": "default"},
                            {},
                        )
                raw = json.dumps(payload).encode("utf-8")
                self.send_response(status, reason)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                conn_hdr = extra_headers.get("Connection")
                if conn_hdr:
                    self.send_header("Connection", conn_hdr)
                    if conn_hdr.lower() == "close":
                        self.close_connection = True
                for key, val in extra_headers.items():
                    if key.lower() != "connection":
                        self.send_header(key, val)
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self) -> None:  # noqa: N802
                self._reply()

            def do_POST(self) -> None:  # noqa: N802
                self._reply()

        return _Handler

    def queue(
        self,
        status: int,
        reason: str,
        payload: dict[str, object],
        headers: dict[str, str] | None = None,
    ) -> None:
        with self._lock:
            self.responses.append((status, reason, payload, dict(headers or {})))

    def start(self) -> None:
        self._thread.start()

    def close(self) -> None:
        voice_stt._HTTP_POOL.close_all()
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=2.0)


class VoiceSttLoopbackHttpTests(unittest.TestCase):
    def setUp(self) -> None:
        voice_stt._HTTP_POOL.close_all()
        self.server = _ScriptedSttServer()
        self.server.start()
        self.wav = _make_wav_bytes()

    def tearDown(self) -> None:
        self.server.close()

    def test_http_200_ok_through_real_urllib_http_error_processor(self) -> None:
        self.server.queue(200, "OK", {"text": "hola"})
        text = voice_stt.transcribe_wav_bytes(
            self.wav,
            "whisper-local",
            language="es",
            env={"FREEFALL_WHISPER_LOCAL_BASE_URL": self.server.base_url},
        )
        self.assertEqual(text, "hola")
        self.assertEqual(len(self.server.requests), 1)
        self.assertEqual(self.server.requests[0][1], "/v1/audio/transcriptions")

    def test_http_errors_400_404_500_raise_stt_error_with_redacted_secret(self) -> None:
        secret = "sk-or-super-secret-token-98765"
        cases = [
            (400, "Bad Request", f"Invalid request for Bearer {secret}"),
            (404, "Not Found", f"Model missing for key {secret}"),
            (500, "Internal Server Error", f"Backend crash with {secret}"),
        ]
        for status, reason, err_msg in cases:
            with self.subTest(status=status):
                self.server.queue(status, reason, {"error": {"message": err_msg}})
                with self.assertRaises(voice_stt.SttError) as ctx:
                    voice_stt.transcribe_wav_bytes(
                        self.wav,
                        "openrouter:openai/whisper-large-v3-turbo",
                        env={
                            "OPENROUTER_API_KEY": secret,
                            "FREEFALL_OPENROUTER_BASE_URL": self.server.base_url,
                            "FREEFALL_ALLOW_CLEARTEXT_BASE_URL": "1",
                        },
                    )
                msg = str(ctx.exception)
                self.assertIn(f"HTTP {status}", msg)
                self.assertNotIn(secret, msg)
                self.assertIn("[REDACTED]", msg)

    def test_keep_alive_reuses_socket_and_retries_stale_socket(self) -> None:
        self.server.queue(200, "OK", {"text": "uno"})
        self.server.queue(200, "OK", {"text": "dos"})
        self.server.queue(200, "OK", {"text": "tres"})

        env = {"FREEFALL_WHISPER_LOCAL_BASE_URL": self.server.base_url}
        first = voice_stt.transcribe_wav_bytes(self.wav, "whisper-local", env=env)
        second = voice_stt.transcribe_wav_bytes(self.wav, "whisper-local", env=env)
        self.assertEqual((first, second), ("uno", "dos"))
        self.assertEqual(len(self.server.connection_ids), 2)
        self.assertEqual(self.server.connection_ids[0], self.server.connection_ids[1])

        # Drop the pooled keep-alive socket before replying; pool must retry once cleanly.
        self.server.drop_next_before_reply = True
        third = voice_stt.transcribe_wav_bytes(self.wav, "whisper-local", env=env)
        self.assertEqual(third, "tres")
        self.assertEqual(len(self.server.connection_ids), 4)
        self.assertNotEqual(self.server.connection_ids[2], self.server.connection_ids[3])

    def test_pool_open_sets_msg_and_reason_attributes(self) -> None:
        self.server.queue(200, "Custom OK", {"text": "listo"})
        req = urllib.request.Request(
            f"{self.server.base_url}/audio/transcriptions",
            data=b"ping",
            method="POST",
            headers={"Content-Type": "application/octet-stream"},
        )
        handler = voice_stt._KeepAliveHTTPHandler()
        resp = handler.http_open(req)
        try:
            self.assertEqual(resp.code, 200)
            self.assertEqual(resp.msg, "Custom OK")
            self.assertEqual(resp.reason, "Custom OK")
        finally:
            resp.close()

    def test_open_json_handles_empty_reason_with_http_status_phrase(self) -> None:
        self.server.queue(400, "", {"error": {"message": ""}})
        req = urllib.request.Request(
            f"{self.server.base_url}/audio/transcriptions",
            data=b"ping",
            method="POST",
        )
        with self.assertRaises(voice_stt.SttError) as ctx:
            voice_stt._open_json(
                req,
                timeout=5.0,
                no_proxy=True,
                no_redirect=True,
                secrets=("secret-123",),
            )
        self.assertIn("HTTP 400", str(ctx.exception))


class GeminiSttAndKeyVerifyTests(unittest.TestCase):
    def setUp(self) -> None:
        voice_stt._HTTP_POOL.close_all()
        self.server = _ScriptedSttServer()
        self.server.start()
        self.wav = _make_wav_bytes()

    def tearDown(self) -> None:
        self.server.close()

    def test_parse_stt_spec_and_key_requirement(self) -> None:
        self.assertEqual(voice_stt.parse_stt_spec("gemini"), ("gemini", "gemini-transcribe-live-1"))
        self.assertEqual(
            voice_stt.parse_stt_spec("gemini:gemini-3.5-flash-lite"),
            ("gemini", "gemini-3.5-flash-lite"),
        )
        self.assertEqual(
            voice_stt.parse_stt_spec("gemini:models/gemini-3.8-flash"),
            ("gemini", "gemini-3.8-flash"),
        )
        self.assertEqual(voice_stt.stt_needs_key("gemini:gemini-transcribe-live-1"), "GEMINI_API_KEY")
        self.assertEqual(voice_stt.stt_needs_key("gemini:gemini-3.5-flash-lite"), "GEMINI_API_KEY")
        for bad in (
            "gemini:../foo",
            "gemini:a/b",
            "gemini:foo?bar=1",
            "gemini:.",
            "gemini:..",
            "gemini:models/..",
            "gemini:-leading",
        ):
            with self.subTest(spec=bad):
                with self.assertRaises(ValueError):
                    voice_stt.parse_stt_spec(bad)

    def test_gemini_generation_config_by_version(self) -> None:
        self.assertEqual(
            voice_stt._gemini_generation_config("gemini-2.5-flash"),
            {
                "temperature": 0.0,
                "maxOutputTokens": 256,
                "thinkingConfig": {"thinkingBudget": 0},
            },
        )
        self.assertEqual(
            voice_stt._gemini_generation_config("gemini-3.5-flash-lite"),
            {
                "temperature": 0.0,
                "maxOutputTokens": 256,
                "thinkingConfig": {"thinkingLevel": "minimal"},
            },
        )
        self.assertEqual(
            voice_stt._gemini_generation_config("gemini-transcribe-1"),
            {"temperature": 0.0, "maxOutputTokens": 512},
        )
        self.assertEqual(
            voice_stt._gemini_generation_config("gemini-3.8-flash"),
            {
                "temperature": 0.0,
                "maxOutputTokens": 2048,
                "thinkingConfig": {"thinkingLevel": "low"},
            },
        )

    def test_gemini_transcribe_uses_header_filters_thoughts_and_uses_language(self) -> None:
        key = "AIzaSyTestGeminiKey1234567890abcdef"
        self.server.queue(
            200,
            "OK",
            {
                "candidates": [
                    {
                        "finishReason": "STOP",
                        "content": {
                            "parts": [
                                {"text": "internal thought", "thought": True},
                                {"text": "hola mundo"},
                            ]
                        },
                    }
                ]
            },
        )
        text = voice_stt.transcribe_wav_bytes(
            self.wav,
            "gemini:gemini-3.5-flash-lite",
            language="es-AR",
            env={
                "GEMINI_API_KEY": key,
                "FREEFALL_GEMINI_BASE_URL": self.server.base_url,
                "FREEFALL_ALLOW_CLEARTEXT_BASE_URL": "1",
            },
        )
        self.assertEqual(text, "hola mundo")
        method, path, headers, body = self.server.requests[0]
        self.assertEqual(method, "POST")
        self.assertEqual(path, "/v1/models/gemini-3.5-flash-lite:generateContent")
        self.assertNotIn("key=", path)
        self.assertEqual(headers.get("x-goog-api-key"), key)
        payload = json.loads(body.decode("utf-8"))
        parts = payload["contents"][0]["parts"]
        self.assertEqual(parts[0]["inline_data"]["mime_type"], "audio/wav")
        self.assertIn("Spanish", parts[1]["text"])
        self.assertEqual(payload["generationConfig"]["thinkingConfig"], {"thinkingLevel": "minimal"})

    def test_gemini_transcribe_falls_back_to_google_api_key_and_rejects_missing(self) -> None:
        key = "AIzaSyFallbackGoogleKey1234567890xyz"
        self.server.queue(
            200,
            "OK",
            {"candidates": [{"finishReason": "STOP", "content": {"parts": [{"text": "ok"}]}}]},
        )
        text = voice_stt.transcribe_wav_bytes(
            self.wav,
            "gemini:gemini-3.5-flash-lite",
            env={
                "GEMINI_API_KEY": "   ",
                "GOOGLE_API_KEY": key,
                "FREEFALL_GEMINI_BASE_URL": self.server.base_url,
                "FREEFALL_ALLOW_CLEARTEXT_BASE_URL": "1",
            },
        )
        self.assertEqual(text, "ok")
        self.assertEqual(self.server.requests[0][2].get("x-goog-api-key"), key)

        with self.assertRaises(voice_stt.SttError):
            voice_stt.transcribe_wav_bytes(self.wav, "gemini:gemini-3.5-flash-lite", env={})

    def test_gemini_transcribe_raises_on_max_tokens_and_redacts_errors(self) -> None:
        key = "AIzaSySensitiveKeyValue998877665544"
        env = {
            "GEMINI_API_KEY": key,
            "FREEFALL_GEMINI_BASE_URL": self.server.base_url,
            "FREEFALL_ALLOW_CLEARTEXT_BASE_URL": "1",
        }
        self.server.queue(
            200,
            "OK",
            {
                "candidates": [
                    {"finishReason": "MAX_TOKENS", "content": {"parts": [{"text": "delete the"}]}}
                ]
            },
        )
        with self.assertRaises(voice_stt.SttError):
            voice_stt.transcribe_wav_bytes(self.wav, "gemini:gemini-3.5-flash-lite", env=env)

        self.server.queue(
            200,
            "OK",
            {
                "candidates": [
                    {"finishReason": "MAX_TOKENS", "content": {"parts": [{"text": "plan", "thought": True}]}}
                ]
            },
        )
        with self.assertRaises(voice_stt.SttError):
            voice_stt.transcribe_wav_bytes(self.wav, "gemini:gemini-3.5-flash-lite", env=env)

        self.server.queue(
            403,
            "Forbidden",
            {"error": {"message": f"API key not valid: {key} ?key={key}"}},
        )
        with self.assertRaises(voice_stt.SttError) as ctx:
            voice_stt.transcribe_wav_bytes(self.wav, "gemini:gemini-3.5-flash-lite", env=env)
        self.assertNotIn(key, str(ctx.exception))
        self.assertIn("[REDACTED]", str(ctx.exception))

    def test_gemini_transcribe_refuses_cleartext_non_loopback_url(self) -> None:
        with self.assertRaises(voice_stt.SttError):
            voice_stt.transcribe_wav_bytes(
                self.wav,
                "gemini:gemini-3.5-flash-lite",
                env={
                    "GEMINI_API_KEY": "AIzaSyRefusedCleartext1234567890abcd",
                    "FREEFALL_GEMINI_BASE_URL": "http://example.com/v1beta",
                },
            )

    def test_verify_gemini_api_key_flow(self) -> None:
        ok, msg = voice_stt.verify_gemini_api_key("")
        self.assertFalse(ok)
        self.assertIn("Enter", msg)

        key = "AIzaSyVerifyMeKey1234567890abcdefgh"
        env = {
            "FREEFALL_GEMINI_BASE_URL": self.server.base_url,
            "FREEFALL_ALLOW_CLEARTEXT_BASE_URL": "1",
        }

        # Valid + target model in first page
        self.server.queue(
            200,
            "OK",
            {"models": [{"name": "models/gemini-3.5-flash-lite"}, {"name": "models/gemini-3.8-flash"}]},
        )
        ok, msg = voice_stt.verify_gemini_api_key(key, model="gemini:gemini-3.5-flash-lite", env=env)
        self.assertTrue(ok)
        self.assertIn("gemini-3.5-flash-lite ready", msg)
        method, path, headers, _body = self.server.requests[-1]
        self.assertEqual(method, "GET")
        self.assertEqual(path, "/v1/models?pageSize=100")
        self.assertNotIn("key=", path)
        self.assertEqual(headers.get("x-goog-api-key"), key)

        # Target model missing in page 1, found via single GET on nextPageToken
        self.server.queue(
            200,
            "OK",
            {"models": [{"name": "models/other"}], "nextPageToken": "tok-2"},
        )
        self.server.queue(200, "OK", {"name": "models/gemini-3.8-flash"})
        ok, msg = voice_stt.verify_gemini_api_key(key, model="gemini:gemini-3.8-flash", env=env)
        self.assertTrue(ok)
        self.assertIn("gemini-3.8-flash ready", msg)
        self.assertEqual(self.server.requests[-1][1], "/v1/models/gemini-3.8-flash")

        # Invalid key (400) redacts key
        self.server.queue(400, "Bad Request", {"error": {"message": f"Invalid key {key}"}})
        ok, msg = voice_stt.verify_gemini_api_key(key, env=env)
        self.assertFalse(ok)
        self.assertIn("Google API key check failed", msg)
        self.assertNotIn(key, msg)
        self.assertIn("[REDACTED]", msg)

        # Cleartext non-loopback URL is refused
        ok, msg = voice_stt.verify_gemini_api_key(
            key,
            env={"FREEFALL_GEMINI_BASE_URL": "http://example.com/v1beta"},
        )
        self.assertFalse(ok)
        self.assertIn("cleartext", msg.lower())


if __name__ == "__main__":
    unittest.main()
