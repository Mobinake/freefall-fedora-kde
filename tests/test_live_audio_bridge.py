"""Integration tests for the Live Multimodal audio+video bridge and config_store settings."""

from __future__ import annotations

import array
import asyncio
import importlib.util
import json
import math
import sys
from io import BytesIO
from pathlib import Path

from PIL import Image

from freefall.config import Config
from freefall.live.fake import FakeLiveBackend
from freefall.server.session import HEADER, Session

GUI_DIR = Path(__file__).resolve().parents[1] / "clients" / "linux" / "gui"


def _load_config_store():
    spec = importlib.util.spec_from_file_location("freefall_linux_config_store", GUI_DIR / "config_store.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def _tone_24k(seconds: float, amp: float = 0.35, rate: int = 24000) -> bytes:
    samples = array.array(
        "h",
        (int(amp * 32767 * math.sin(2.0 * math.pi * 240.0 * i / rate)) for i in range(int(seconds * rate))),
    )
    return samples.tobytes()


def _silence_24k(seconds: float, rate: int = 24000) -> bytes:
    return b"\0" * (int(seconds * rate) * 2)


def _jpeg_bytes(w: int = 128, h: int = 96) -> bytes:
    buf = BytesIO()
    Image.new("RGB", (w, h), "black").save(buf, "JPEG")
    return buf.getvalue()


class _RecordingWS:
    def __init__(self) -> None:
        self.text: list[dict] = []
        self.binary: list[bytes] = []

    async def send(self, msg) -> None:
        if isinstance(msg, bytes):
            self.binary.append(msg)
        else:
            self.text.append(json.loads(msg))


def test_config_store_voice_engine_and_live_provider_bridge(tmp_path: Path) -> None:
    cs = _load_config_store()
    cfg_path = tmp_path / "config.toml"
    assert cs.read_config(cfg_path)["voice_engine"] == "byok_planner"
    assert cs.read_config(cfg_path)["live_provider"] == "gemini-live:gemini-live-1"

    cs.write_config(
        cs.DEFAULT_PROVIDER,
        cs.DEFAULT_DECIDER,
        1920,
        path=cfg_path,
        voice_engine="live_multimodal",
        live_provider="gemini-duplex:gemini-live-duplex-1",
    )
    loaded = cs.read_config(cfg_path)
    assert loaded["voice_engine"] == "live_multimodal"
    assert loaded["live_provider"] == "gemini-duplex:gemini-live-duplex-1"

    env = cs.build_child_env(base_env={}, config_path=cfg_path, secrets_path=tmp_path / "missing.env")
    assert env["FREEFALL_LIVE_PROVIDER"] == "gemini-duplex:gemini-live-duplex-1"


def test_session_live_audio_in_voice_out_and_fullscreen_active_window_table(monkeypatch) -> None:
    async def _run() -> None:
        ws = _RecordingWS()
        cfg = Config(
            provider="fake:demo", decider="local", grounder="", live_provider="fake:fixture", live_silence_ms=100
        )
        session = Session(cfg, ws=ws)
        session.owner = True
        await session.create(
            {
                "client": "freefall-linux/0.3",
                "mode": "drive",
                "modes": ["dry-run", "drive"],
                "drive_consent": True,
                "capabilities": ["ax.query", "ax.elements", "open"],
                "displays": [{"id": 1, "width_pt": 1280, "height_pt": 800, "scale": 1.0, "origin": [0, 0]}],
                "platform": "linux",
            }
        )
        assert session.takes_tables is True

        scripted_backend = FakeLiveBackend(
            "fixture",
            silence_ms=80,
            script=[[("say", {"text": "Ready"})]],
        )
        monkeypatch.setattr("freefall.live.make_backend", lambda *a, **kw: scripted_backend)

        try:
            # Send initial screen frame + metadata + full-screen active window table.
            await session.receive(HEADER.pack(1, 0.1, 1) + _jpeg_bytes())
            await session.receive(
                json.dumps(
                    {
                        "type": "media.frame.meta",
                        "data": {"seq": 1, "width": 128, "height": 96, "display": 1, "scale": 1.0},
                    }
                )
            )
            await session.receive(
                json.dumps(
                    {
                        "type": "ax.elements",
                        "data": {
                            "table": "t1",
                            "frame_seq": 1,
                            "frame": [128, 96],
                            "app": "Kate",
                            "elements": [
                                {"n": 1, "role": "button", "title": "Save", "x": 10, "y": 10, "w": 40, "h": 20},
                            ],
                        },
                    }
                )
            )
            table = session.elements.for_frame(128, 96)
            assert table is not None
            assert len(table) == 1
            assert table.app == "Kate"

            # Start Live Multimodal with spoken replies opted in.
            await session.receive(
                json.dumps({"type": "live.start", "data": {"provider": "fake:fixture", "speak": True}})
            )
            assert any(m["type"] == "live.state" and m["data"]["on"] is True for m in ws.text)

            # Feed 24 kHz PCM16 audio_in binary frames (speech + trailing silence).
            await session.receive(HEADER.pack(2, 0.2, 1) + _tone_24k(0.12))
            await session.receive(HEADER.pack(2, 0.3, 2) + _silence_24k(0.15))

            # Emit VoiceOut audio from the backend and verify binary MediaKind=3 reaches WS.
            from freefall.live.base import LiveEvent

            await scripted_backend.q.put(LiveEvent("audio_out", audio=_tone_24k(0.05)))
            await asyncio.sleep(0.15)

            assert any(m["type"] == "live.activity" for m in ws.text)
            assert any(m["type"] == "live.transcript" and m["data"]["role"] == "user" for m in ws.text)
            voice_frames = [b for b in ws.binary if HEADER.unpack_from(b)[0] == 3]
            assert len(voice_frames) >= 1

            await session.receive(json.dumps({"type": "live.stop", "data": {}}))
            assert any(m["type"] == "live.state" and m["data"]["on"] is False for m in ws.text)
        finally:
            await session.close()

    asyncio.run(_run())
