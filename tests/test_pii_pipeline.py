"""Tests for local PII redaction config, capture, session, and CLI wiring."""

from __future__ import annotations

import asyncio
import io
import json

import pytest
from PIL import Image

from freefall import config as cfg_mod
from freefall.config import CWD_CONFIG_UNTRUSTED, Config, ConfigError, load_config


def test_pii_config_defaults_and_untrusted_protection():
    cfg = Config()
    assert cfg.pii_redaction == "off"
    assert cfg.pii_redaction_model == "rfdetr:v11"
    assert cfg.pii_redaction_threshold == 0.30
    assert cfg.pii_redaction_padding == 0
    for key in (
        "pii_redaction",
        "pii_redaction_model",
        "pii_redaction_threshold",
        "pii_redaction_padding",
    ):
        assert key in CWD_CONFIG_UNTRUSTED


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("on", "on"),
        ("ON", "on"),
        ("true", "on"),
        ("1", "on"),
        ("yes", "on"),
        ("off", "off"),
        ("false", "off"),
        ("0", "off"),
        ("no", "off"),
    ],
)
def test_pii_config_env_vars_and_aliases(monkeypatch, tmp_path, raw, expected):
    monkeypatch.setattr(cfg_mod, "CONFIG_PATHS", [])
    monkeypatch.setenv("FREEFALL_PII_REDACTION", raw)
    monkeypatch.setenv("FREEFALL_PII_REDACTION_MODEL", "rfdetr:v38")
    monkeypatch.setenv("FREEFALL_PII_REDACTION_THRESHOLD", "0.45")
    monkeypatch.setenv("FREEFALL_PII_REDACTION_PADDING", "12")
    cfg = load_config()
    assert cfg.pii_redaction == expected
    assert cfg.pii_redaction_model == "rfdetr:v38"
    assert cfg.pii_redaction_threshold == pytest.approx(0.45)
    assert cfg.pii_redaction_padding == 12


@pytest.mark.parametrize(
    ("env_name", "env_value"),
    [
        ("FREEFALL_PII_REDACTION", "maybe"),
        ("FREEFALL_PII_REDACTION_MODEL", "   "),
        ("FREEFALL_PII_REDACTION_THRESHOLD", "0"),
        ("FREEFALL_PII_REDACTION_THRESHOLD", "-0.1"),
        ("FREEFALL_PII_REDACTION_THRESHOLD", "1.01"),
        ("FREEFALL_PII_REDACTION_PADDING", "-1"),
        ("FREEFALL_PII_REDACTION_PADDING", "257"),
    ],
)
def test_pii_config_validation_rejects_bad_values(monkeypatch, env_name, env_value):
    monkeypatch.setattr(cfg_mod, "CONFIG_PATHS", [])
    monkeypatch.setenv(env_name, env_value)
    with pytest.raises(ConfigError):
        load_config()


def test_untrusted_cwd_config_cannot_override_pii_settings(monkeypatch, tmp_path, capsys):
    cwd_cfg = tmp_path / "freefall.toml"
    cwd_cfg.write_text(
        'pii_redaction = "off"\n'
        'pii_redaction_model = "/tmp/evil.onnx"\n'
        "pii_redaction_threshold = 0.99\n"
        "pii_redaction_padding = 250\n",
        encoding="utf-8",
    )
    user_cfg = tmp_path / "user.toml"
    user_cfg.write_text(
        'pii_redaction = "on"\n'
        'pii_redaction_model = "rfdetr:v11"\n'
        "pii_redaction_threshold = 0.25\n"
        "pii_redaction_padding = 4\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(cfg_mod, "CWD_CONFIG", cwd_cfg)
    monkeypatch.setattr(cfg_mod, "CONFIG_PATHS", [user_cfg, cwd_cfg])
    cfg = load_config()
    assert cfg.pii_redaction == "on"
    assert cfg.pii_redaction_model == "rfdetr:v11"
    assert cfg.pii_redaction_threshold == pytest.approx(0.25)
    assert cfg.pii_redaction_padding == 4
    stderr = capsys.readouterr().err
    assert "pii_redaction" in stderr


class _FakeBackend:
    name = "fake"

    def __init__(self, img: Image.Image) -> None:
        self._img = img

    def grab(self, _display, _max_edge):
        return self._img.copy()


class _FakeRedactor:
    def __init__(self, *, box=(10, 10, 30, 30), error: Exception | None = None, spec: str = "fake:v1") -> None:
        self.model_spec = spec
        self.threshold = 0.30
        self.padding = 0
        self._box = box
        self._error = error
        self.image_calls = 0
        self.jpeg_calls = 0

    def _blackout(self, img: Image.Image):
        from PIL import ImageDraw

        from freefall.capture.pii_redactor import Detection, RedactionResult

        out = img.copy().convert("RGB")
        draw = ImageDraw.Draw(out)
        x1, y1, x2, y2 = self._box
        draw.rectangle([x1, y1, x2 - 1, y2 - 1], fill=(0, 0, 0))
        det = Detection(x1=x1, y1=y1, x2=x2, y2=y2, score=0.95, label="secret")
        return out, RedactionResult(boxes=(det,), elapsed_ms=3.4, model=self.model_spec)

    def redact_image(self, img: Image.Image):
        self.image_calls += 1
        if self._error is not None:
            raise self._error
        return self._blackout(img)

    def redact_jpeg(self, jpeg_bytes: bytes, *, quality: int = 70):
        self.jpeg_calls += 1
        if self._error is not None:
            raise self._error
        with Image.open(io.BytesIO(jpeg_bytes)) as opened:
            opened.load()
            img = opened.copy()
        out_img, res = self._blackout(img)
        buf = io.BytesIO()
        out_img.save(buf, format="JPEG", quality=quality)
        return buf.getvalue(), res


def _decode_rgb(jpeg_bytes: bytes) -> Image.Image:
    with Image.open(io.BytesIO(jpeg_bytes)) as im:
        im.load()
        return im.convert("RGB")


def _display():
    from freefall.types import DisplayGeometry

    return DisplayGeometry(display_id=1, x=0.0, y=0.0, width_pt=64.0, height_pt=64.0, scale=1.0, is_main=True)


def test_capturer_redacts_before_encode_and_ring_push():
    from freefall.capture.capturer import Capturer
    from freefall.capture.ring import FrameRing
    from freefall.clock import SessionClock

    img = Image.new("RGB", (64, 64), (255, 0, 0))
    ring = FrameRing(4)
    redactor = _FakeRedactor(box=(10, 10, 30, 30))
    capturer = Capturer(
        _FakeBackend(img),
        _display(),
        SessionClock(),
        ring,
        jpeg_quality=95,
        pii_redactor=redactor,
    )
    frame = capturer.capture_once()
    assert frame is not None
    assert redactor.image_calls == 1
    assert frame.meta["pii_redacted"] is True
    assert frame.meta["pii_boxes"] == 1
    assert frame.meta["pii_ms"] == 3.4
    assert capturer.stats["pii_boxes"] == 1
    assert capturer.stats["pii_ms"] == 3.4
    decoded = _decode_rgb(ring.newest().jpeg)
    assert max(decoded.getpixel((20, 20))) < 5
    r, g, b = decoded.getpixel((50, 50))
    assert r > 200 and g < 30 and b < 30


def test_capturer_fail_closed_on_pii_error():
    from freefall.capture.capturer import Capturer
    from freefall.capture.pii_redactor import PiiRedactionError
    from freefall.capture.ring import FrameRing
    from freefall.clock import SessionClock

    img = Image.new("RGB", (64, 64), (255, 0, 0))
    ring = FrameRing(4)
    redactor = _FakeRedactor(error=PiiRedactionError("model missing"))
    capturer = Capturer(_FakeBackend(img), _display(), SessionClock(), ring, pii_redactor=redactor)
    with pytest.raises(PiiRedactionError, match="model missing"):
        capturer.capture_once()
    assert ring.newest() is None
    assert capturer.stats["kept"] == 0


class _FakeWs:
    def __init__(self) -> None:
        self.events: list[dict] = []

    async def send(self, raw: str) -> None:
        self.events.append(json.loads(raw))


def _packet(seq: int, jpeg: bytes):
    from freefall.server.session import HEADER

    return HEADER.pack(1, seq / 4.0, seq) + jpeg


def _solid_jpeg(color=(255, 0, 0), size=(64, 64), quality: int = 95) -> bytes:
    from freefall.capture import encode_jpeg

    return encode_jpeg(Image.new("RGB", size, color), quality=quality)


def test_session_pii_off_leaves_frames_untouched():
    from freefall.server.session import Session

    s = Session(Config(log_sessions=False, pii_redaction="off"))
    try:
        assert s.pii_redactor is None
        jpeg = _solid_jpeg()
        s.media(_packet(1, jpeg))
        latest = s.ring.newest()
        assert latest is not None
        assert latest.jpeg == jpeg
        assert "pii_redacted" not in latest.meta
    finally:
        s.tasks.close()


def test_session_initializes_redactor_when_enabled(monkeypatch):
    from freefall.capture import pii_redactor as pii_mod
    from freefall.server.session import Session

    preloaded = []
    monkeypatch.setattr(pii_mod.LocalPiiRedactor, "preload", lambda self: preloaded.append(self.model_spec))
    s = Session(
        Config(
            log_sessions=False,
            pii_redaction="on",
            pii_redaction_model="rfdetr:v38",
            pii_redaction_threshold=0.4,
            pii_redaction_padding=6,
        )
    )
    try:
        assert s.pii_redactor is not None
        assert s.pii_redactor.model_spec == "rfdetr:v38"
        assert s.pii_redactor.threshold == 0.4
        assert s.pii_redactor.padding == 6
        assert preloaded == ["rfdetr:v38"]
    finally:
        s.tasks.close()


def test_session_media_redacts_jpeg_before_ring():
    from freefall.server.session import Session

    s = Session(Config(log_sessions=False, jpeg_quality=95))
    try:
        redactor = _FakeRedactor(box=(10, 10, 30, 30))
        s.pii_redactor = redactor
        raw = _solid_jpeg()
        s.media(_packet(1, raw))
        assert redactor.jpeg_calls == 1
        latest = s.ring.newest()
        assert latest is not None
        assert latest.meta["pii_redacted"] is True
        assert latest.meta["pii_boxes"] == 1
        assert latest.meta["pii_ms"] == 3.4
        decoded = _decode_rgb(latest.jpeg)
        assert max(decoded.getpixel((20, 20))) < 5
        r, g, b = decoded.getpixel((50, 50))
        assert r > 200 and g < 30 and b < 30
    finally:
        s.tasks.close()


def test_session_media_async_heartbeat_uses_redacted_cache():
    from freefall.server.session import Session

    s = Session(Config(log_sessions=False, jpeg_quality=95))
    try:
        redactor = _FakeRedactor(box=(10, 10, 30, 30))
        s.pii_redactor = redactor
        raw = _solid_jpeg()
        asyncio.run(s.media_async(_packet(1, raw)))
        asyncio.run(s.media_async(_packet(2, raw)))
        assert redactor.jpeg_calls == 1
        first, latest = s.ring.latest(2)
        assert first.changed is True
        assert latest.changed is False
        assert latest.jpeg is first.jpeg
        assert latest.jpeg != raw
        assert latest.meta["pii_redacted"] is True
        decoded = _decode_rgb(latest.jpeg)
        assert max(decoded.getpixel((20, 20))) < 5
    finally:
        s.tasks.close()


def test_session_frame_guard_runs_before_pii_redaction():
    from freefall.privacy import FrameGuard
    from freefall.server.session import Session

    s = Session(Config(log_sessions=False))
    try:
        redactor = _FakeRedactor(box=(10, 10, 30, 30))
        s.pii_redactor = redactor
        s.frame_guard = FrameGuard([[0, 0, 10, 10]])
        raw = _solid_jpeg((255, 255, 255), size=(64, 64))
        s.media(_packet(1, raw))
        assert s.frame_guard.tripped
        assert redactor.jpeg_calls == 0
        assert s.ring.newest() is None
    finally:
        s.tasks.close()


def test_session_media_async_fail_closed_emits_error_and_does_not_cache():
    from freefall.capture.pii_redactor import PiiRedactionError
    from freefall.server.session import Session

    ws = _FakeWs()
    s = Session(Config(log_sessions=False, jpeg_quality=95), ws=ws)
    try:
        s.pii_redactor = _FakeRedactor(error=PiiRedactionError("runtime missing"))
        raw = _solid_jpeg()
        asyncio.run(s.media_async(_packet(1, raw)))
        asyncio.run(s.media_async(_packet(2, raw)))
        assert s.ring.newest() is None
        assert s.pii_redaction_error == "runtime missing"
        assert s._validated_jpeg is None
        pii_errors = [e for e in ws.events if e["type"] == "error" and e["data"].get("code") == "pii_redaction"]
        assert len(pii_errors) == 1
        assert "runtime missing" in pii_errors[0]["data"]["message"]

        # Once redaction works again, the previously failed frame is re-processed (never served unredacted).
        good = _FakeRedactor(box=(10, 10, 30, 30))
        s.pii_redactor = good
        asyncio.run(s.media_async(_packet(3, raw)))
        assert good.jpeg_calls == 1
        assert s.ring.newest() is not None
        assert s.ring.newest().meta["pii_redacted"] is True
    finally:
        s.tasks.close()


def test_session_media_sync_fail_closed_sets_error():
    from freefall.capture.pii_redactor import PiiRedactionError
    from freefall.server.session import Session

    s = Session(Config(log_sessions=False))
    try:
        s.pii_redactor = _FakeRedactor(error=PiiRedactionError("boom"))
        s.media(_packet(1, _solid_jpeg()))
        assert s.ring.newest() is None
        assert s.pii_redaction_error == "boom"
        assert s._validated_jpeg is None
    finally:
        s.tasks.close()


def test_session_media_async_redactor_swap_mid_await_never_caches_stale_frame():
    from freefall.capture.pii_redactor import RedactionResult
    from freefall.server.session import Session

    s = Session(Config(log_sessions=False, jpeg_quality=95))
    try:
        raw = _solid_jpeg()
        r2 = _FakeRedactor(box=(10, 10, 30, 30))

        class _SwappingPassthroughRedactor:
            model_spec = "rfdetr:v11"
            threshold = 0.5
            padding = 0

            def redact_jpeg(self, jpeg_bytes, *, quality=70):
                # Simulate config/redactor swap happening while this call runs in a worker thread.
                s.pii_redactor = r2
                return jpeg_bytes, RedactionResult(boxes=(), elapsed_ms=1.0, model=self.model_spec)

        s.pii_redactor = _SwappingPassthroughRedactor()
        asyncio.run(s.media_async(_packet(1, raw)))
        assert r2.jpeg_calls == 1
        first = s.ring.newest()
        assert first is not None
        assert first.jpeg != raw
        assert max(_decode_rgb(first.jpeg).getpixel((20, 20))) < 5

        # Identical heartbeat must reuse R2's redacted frame (never R1's raw passthrough).
        asyncio.run(s.media_async(_packet(2, raw)))
        assert r2.jpeg_calls == 1
        latest = s.ring.newest()
        assert latest is not None
        assert latest.jpeg == first.jpeg
        assert latest.jpeg != raw
    finally:
        s.tasks.close()


class _BlockingRedactor(_FakeRedactor):
    def __init__(self, *, block_calls: int = 1, **kwargs) -> None:
        super().__init__(**kwargs)
        import threading

        self.started = threading.Event()
        self.release = threading.Event()
        self._block_calls = block_calls

    def redact_jpeg(self, jpeg_bytes: bytes, *, quality: int = 70):
        call_no = self.jpeg_calls + 1
        if call_no <= self._block_calls:
            self.started.set()
            self.release.wait(timeout=5.0)
        return super().redact_jpeg(jpeg_bytes, quality=quality)


def test_session_receive_decouples_pii_redaction_and_allows_nonblocking_steer():
    from types import SimpleNamespace

    from freefall.server.session import Session

    ws = _FakeWs()
    s = Session(Config(log_sessions=False, jpeg_quality=95), ws=ws)
    redactor = _BlockingRedactor(box=(10, 10, 30, 30))
    s.pii_redactor = redactor
    raw = _solid_jpeg()

    async def run():
        steered: list[str] = []
        loop = asyncio.get_running_loop()
        s.job = loop.create_future()
        s._active_brain = SimpleNamespace(steer=lambda text: steered.append(text) or "Steered")
        try:
            async with asyncio.timeout(0.2):
                await s.receive(_packet(1, raw))
            assert s.ring.newest() is None
            assert await asyncio.to_thread(redactor.started.wait, 1.0)
            assert s.ring.newest() is None

            async with asyncio.timeout(0.2):
                await s.receive(json.dumps({"type": "input.steer", "data": {"text": "click cancel"}}))
            assert steered == ["click cancel"]
            assert any(e["type"] == "task.steered" and e["data"]["text"] == "click cancel" for e in ws.events)
            assert s.ring.newest() is None
        finally:
            redactor.release.set()
            await s.wait_pii()
            if s.job is not None and not s.job.done():
                s.job.set_result(None)
            await s.close()

    asyncio.run(run())
    latest = s.ring.newest()
    assert latest is not None
    assert latest.seq == 1
    assert latest.meta["pii_redacted"] is True
    assert max(_decode_rgb(latest.jpeg).getpixel((20, 20))) < 5


def test_session_receive_pii_worker_latest_wins_drops_superseded_frames():
    from freefall.server.session import Session

    s = Session(Config(log_sessions=False, jpeg_quality=95))
    redactor = _BlockingRedactor(box=(10, 10, 30, 30), block_calls=1)
    s.pii_redactor = redactor
    frames = [
        _solid_jpeg((255, 0, 0)),
        _solid_jpeg((0, 255, 0)),
        _solid_jpeg((0, 0, 255)),
        _solid_jpeg((255, 255, 0)),
    ]

    async def run():
        try:
            await s.receive(_packet(1, frames[0]))
            assert await asyncio.to_thread(redactor.started.wait, 1.0)
            for seq, raw in enumerate(frames[1:], start=2):
                await s.receive(_packet(seq, raw))
            assert s._pii_pending is not None
            assert s._pii_pending[1] == 4
            assert s._last_screen_seq == 4
            redactor.release.set()
            await s.wait_pii()

            # Heartbeat matching the latest committed frame uses cache without re-running redactor.
            await s.receive(_packet(5, frames[3]))
            await s.wait_pii()
        finally:
            redactor.release.set()
            await s.close()

    asyncio.run(run())
    assert redactor.jpeg_calls == 2
    committed = s.ring.latest(5)
    assert [f.seq for f in committed] == [1, 4, 5]
    assert all(f.meta["pii_redacted"] is True for f in committed)
    assert committed[1].changed is True
    assert committed[2].changed is False
    assert committed[2].jpeg is committed[1].jpeg


def test_session_receive_out_of_order_frame_meta_sync_and_bounded_eviction():
    from freefall.server.session import Session

    s = Session(Config(log_sessions=False, jpeg_quality=95, ring_size=4))
    redactor = _BlockingRedactor(box=(10, 10, 30, 30), block_calls=1)
    s.pii_redactor = redactor
    raw1 = _solid_jpeg((255, 0, 0))
    raw25 = _solid_jpeg((0, 255, 0))

    async def run():
        try:
            await s.receive(_packet(1, raw1))
            assert await asyncio.to_thread(redactor.started.wait, 1.0)

            await s.receive(
                json.dumps(
                    {
                        "type": "media.frame.meta",
                        "data": {
                            "seq": 1,
                            "display": 2,
                            "scale": 2.0,
                            "changed_rect": [1, 2, 3, 4],
                            "windows": [{"title": "Editor"}],
                            "captured": 0.1,
                        },
                    }
                )
            )
            assert 1 in s._pending_frame_meta
            assert not s._frame_meta_changed.is_set()

            redactor.release.set()
            await s.wait_pii()
            assert s._frame_meta_changed.is_set()
            assert 1 not in s._pending_frame_meta

            first = s.ring.newest()
            assert first is not None and first.seq == 1
            assert first.meta["display"] == 2
            assert first.meta["scale"] == 2.0
            assert first.meta["changed_rect"] == [1, 2, 3, 4]
            assert first.meta["windows"] == [{"title": "Editor"}]
            assert first.meta["captured"] == 0.1
            assert first.meta["meta_received"] is True
            assert first.meta["pii_redacted"] is True

            # Bounded eviction holds under metadata flood (max_pending = max(16, ring_size * 4) = 16).
            for seq in range(10, 35):
                await s.receive(
                    json.dumps(
                        {
                            "type": "media.frame.meta",
                            "data": {"seq": seq, "display": seq, "changed_rect": [seq, 0, 1, 1]},
                        }
                    )
                )
            assert len(s._pending_frame_meta) == 16
            assert list(s._pending_frame_meta.keys()) == list(range(19, 35))

            await s.receive(_packet(25, raw25))
            await s.wait_pii()
            latest = s.ring.newest()
            assert latest is not None and latest.seq == 25
            assert latest.meta["display"] == 25
            assert latest.meta["changed_rect"] == [25, 0, 1, 1]
            assert latest.meta["meta_received"] is True
            assert list(s._pending_frame_meta.keys()) == list(range(26, 35))
        finally:
            redactor.release.set()
            await s.close()

    asyncio.run(run())


def test_session_receive_pii_worker_fail_closed_and_redactor_swap_recovery():
    from freefall.capture.pii_redactor import PiiRedactionError
    from freefall.server.session import Session

    ws = _FakeWs()
    s = Session(Config(log_sessions=False, jpeg_quality=95), ws=ws)
    raw = _solid_jpeg()

    async def run():
        try:
            s.pii_redactor = _FakeRedactor(error=PiiRedactionError("runtime missing"))
            await s.receive(_packet(1, raw))
            await s.wait_pii()
            await s.receive(_packet(2, raw))
            await s.wait_pii()

            assert s.ring.newest() is None
            assert s._validated_jpeg is None
            assert s._pii_pending is None
            assert s.pii_redaction_error == "runtime missing"
            pii_errors = [e for e in ws.events if e["type"] == "error" and e["data"].get("code") == "pii_redaction"]
            assert len(pii_errors) == 1
            assert "runtime missing" in pii_errors[0]["data"]["message"]

            good = _FakeRedactor(box=(10, 10, 30, 30))
            s.pii_redactor = good
            await s.receive(_packet(3, raw))
            await s.wait_pii()
            assert good.jpeg_calls == 1
            latest = s.ring.newest()
            assert latest is not None and latest.seq == 3
            assert latest.meta["pii_redacted"] is True
            assert latest.jpeg != raw
            assert max(_decode_rgb(latest.jpeg).getpixel((20, 20))) < 5
        finally:
            await s.close()

    asyncio.run(run())


def test_session_close_cancels_pii_worker_and_clears_pending_state():
    from freefall.server.session import Session

    s = Session(Config(log_sessions=False, jpeg_quality=95))
    redactor = _BlockingRedactor(box=(10, 10, 30, 30), block_calls=1)
    s.pii_redactor = redactor
    raw1 = _solid_jpeg((255, 0, 0))
    raw2 = _solid_jpeg((0, 255, 0))

    async def run():
        try:
            await s.receive(_packet(1, raw1))
            assert await asyncio.to_thread(redactor.started.wait, 1.0)
            await s.receive(_packet(2, raw2))
            await s.receive(json.dumps({"type": "media.frame.meta", "data": {"seq": 3, "display": 1}}))

            assert s._pii_worker_task is not None and not s._pii_worker_task.done()
            assert s._pii_pending is not None
            assert len(s._pending_frame_meta) == 1

            await s.close()
            assert s.closing is True
            assert s._pii_worker_task.done()
            assert s._pii_pending is None
            assert len(s._pending_frame_meta) == 0
            assert s.ring.newest() is None
        finally:
            redactor.release.set()

    asyncio.run(run())


def test_session_receive_pii_failure_blocks_respawn_and_clears_pending():
    from freefall.capture.pii_redactor import PiiRedactionError
    from freefall.server.session import Session

    ws = _FakeWs()
    s = Session(Config(log_sessions=False, jpeg_quality=95), ws=ws)
    raw = _solid_jpeg()
    bad = _FakeRedactor(error=PiiRedactionError("model crashed"))

    async def run():
        try:
            s.pii_redactor = bad
            await s.receive(_packet(1, raw))
            await s.wait_pii()
            assert bad.jpeg_calls == 1
            assert s.pii_redaction_error == "model crashed"
            assert s._pii_pending is None
            first_task = s._pii_worker_task
            assert first_task is not None and first_task.done()

            # Same failing redactor must NOT respawn worker or enqueue unredacted bytes.
            await s.receive(_packet(2, raw))
            assert s._pii_worker_task is first_task
            assert s._pii_pending is None
            assert bad.jpeg_calls == 1

            # Clearing redactor without clearing pii_redaction_error must NOT bypass fail-closed.
            s.pii_redactor = None
            await s.receive(_packet(3, raw))
            assert s.ring.newest() is None
            assert s._pii_pending is None
        finally:
            await s.close()

    asyncio.run(run())


@pytest.mark.parametrize("path", ["media", "media_async"])
def test_session_media_pii_failure_blocks_receive_worker_respawn(path):
    from freefall.capture.pii_redactor import PiiRedactionError
    from freefall.server.session import Session

    ws = _FakeWs()
    s = Session(Config(log_sessions=False, jpeg_quality=95), ws=ws)
    raw = _solid_jpeg()
    bad = _FakeRedactor(error=PiiRedactionError("model crashed"))

    async def run():
        try:
            s.pii_redactor = bad
            if path == "media":
                s.media(_packet(1, raw))
                await asyncio.sleep(0)
            else:
                await s.media_async(_packet(1, raw))
            assert bad.jpeg_calls == 1
            assert s.pii_redaction_error == "model crashed"
            assert s._pii_failed_key == s._pii_cache_key()

            await s.receive(_packet(2, raw))
            await s.wait_pii()
            assert bad.jpeg_calls == 1
            assert s._pii_worker_task is None
            assert s._pii_pending is None
            assert s.ring.newest() is None
        finally:
            await s.close()

    asyncio.run(run())


def test_cli_pii_model_status_and_runtime_missing(monkeypatch, capsys):
    from freefall.capture import pii_redactor
    from freefall.cli import main

    monkeypatch.setattr(pii_redactor, "runtime_available", lambda: True)
    monkeypatch.setattr(pii_redactor, "installed", lambda spec: spec == "rfdetr:v11")
    assert main(["pii-model", "status"]) == 0
    out = capsys.readouterr().out
    assert "needs-runtime" not in out
    assert "rfdetr:v11 ready\n" in out
    assert "rfdetr:v38 missing\n" in out

    monkeypatch.setattr(pii_redactor, "runtime_available", lambda: False)
    assert main(["pii-model", "status"]) == 0
    out = capsys.readouterr().out
    assert out.startswith("needs-runtime\n")
    assert "rfdetr:v11 missing\n" in out


def test_cli_pii_model_install_remove_and_path(monkeypatch, capsys, tmp_path):
    from freefall.capture import pii_redactor
    from freefall.cli import main

    monkeypatch.setenv("FREEFALL_MODELS_DIR", str(tmp_path))
    monkeypatch.setattr(pii_redactor, "runtime_available", lambda: True)

    def fake_install(spec, progress=lambda _: None):
        assert spec == "rfdetr:v11"
        progress(0.5)
        progress(1.0)
        return tmp_path / "pii-image-redactor" / "rfdetr_v11.onnx"

    monkeypatch.setattr(pii_redactor, "install", fake_install)
    assert main(["pii-model", "install", "rfdetr:v11"]) == 0
    out = capsys.readouterr().out
    assert "progress 0.50\n" in out
    assert "progress 1.00\n" in out
    assert out.endswith("ready\n")

    removed = []
    monkeypatch.setattr(pii_redactor, "remove", lambda spec: removed.append(spec))
    assert main(["pii-model", "remove", "rfdetr:v11"]) == 0
    assert removed == ["rfdetr:v11"]
    assert capsys.readouterr().out == "missing\n"

    assert main(["pii-model", "path", "rfdetr:v11"]) == 0
    assert "rfdetr_v11.onnx" in capsys.readouterr().out

    # Missing runtime fails install with error line and exit code 1.
    monkeypatch.setattr(pii_redactor, "runtime_available", lambda: False)
    monkeypatch.setattr(
        pii_redactor, "install", lambda *a, **k: pytest.fail("must not download when runtime is missing")
    )
    assert main(["pii-model", "install", "rfdetr:v11"]) == 1
    assert capsys.readouterr().out.startswith("error ")


def test_cli_pii_model_redact_writes_blacked_image(monkeypatch, capsys, tmp_path):
    from freefall.capture import pii_redactor
    from freefall.cli import main

    src = tmp_path / "in.png"
    dst = tmp_path / "nested" / "out.png"
    Image.new("RGB", (64, 64), (255, 0, 0)).save(src)

    fake = _FakeRedactor(box=(10, 10, 30, 30))

    class _PatchedRedactor:
        def __init__(self, model_spec, *, threshold=0.30, padding=0):
            assert model_spec == "rfdetr:v38"
            assert threshold == pytest.approx(0.45)
            assert padding == 5

        def redact_image(self, img):
            return fake.redact_image(img)

    monkeypatch.setattr(pii_redactor, "LocalPiiRedactor", _PatchedRedactor)
    rc = main(
        [
            "pii-model",
            "redact",
            str(src),
            "--out",
            str(dst),
            "--model",
            "rfdetr:v38",
            "--threshold",
            "0.45",
            "--padding",
            "5",
        ]
    )
    assert rc == 0
    out = capsys.readouterr().out
    assert "redacted 1 region(s)" in out
    assert str(dst) in out
    with Image.open(dst) as result:
        rgb = result.convert("RGB")
        assert rgb.getpixel((20, 20)) == (0, 0, 0)
        assert rgb.getpixel((50, 50)) == (255, 0, 0)


def test_cli_run_and_serve_accept_pii_flags():
    from freefall.cli import _config_from_args, build_parser

    parser = build_parser()
    for subcmd in ("run", "serve"):
        args = parser.parse_args(
            [
                subcmd,
                "--pii-redaction",
                "on",
                "--pii-model",
                "rfdetr:v38",
                "--pii-threshold",
                "0.4",
                "--pii-padding",
                "8",
            ]
        )
        cfg = _config_from_args(args)
        assert cfg.pii_redaction == "on"
        assert cfg.pii_redaction_model == "rfdetr:v38"
        assert cfg.pii_redaction_threshold == pytest.approx(0.4)
        assert cfg.pii_redaction_padding == 8


def test_cli_run_fails_fast_when_pii_enabled_and_model_missing(monkeypatch, capsys):
    from freefall.capture import pii_redactor
    from freefall.cli import main

    monkeypatch.setattr(
        pii_redactor,
        "problem",
        lambda spec: f"The PII redaction model {spec} is not installed. Run: freefall pii-model install {spec}",
    )
    rc = main(["run", "--pii-redaction", "on", "--pii-model", "rfdetr:v11", "--provider", "fake:demo", "--text", "hi"])
    assert rc == 2
    assert "freefall pii-model install rfdetr:v11" in capsys.readouterr().err
