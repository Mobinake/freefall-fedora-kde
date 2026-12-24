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

            def do_POST(self) -> None:  # noqa: N802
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


if __name__ == "__main__":
    unittest.main()
