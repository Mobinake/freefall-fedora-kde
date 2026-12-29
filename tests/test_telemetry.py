"""Tests for Telemetry JSONL records and Phase 0 VisualRingBuffer."""

from __future__ import annotations

import asyncio
import json
import os
import stat
import sys
import time
from io import BytesIO
from pathlib import Path

from PIL import Image

from freefall import config as cfg_mod
from freefall import typed_text
from freefall.brain.loop import Brain, BrainConfig
from freefall.clock import SessionClock
from freefall.commands import Command
from freefall.providers.base import StreamTiming
from freefall.safety.gate import SafetyGate, Verdict
from freefall.telemetry import (
    VISUAL_RING_MAX_BYTES,
    VISUAL_RING_MAX_SESSIONS,
    Telemetry,
    VisualRingBuffer,
    default_visual_ring_dir,
    extract_visual_action,
    read_run,
)
from freefall.types import Frame


def _make_jpeg(width: int = 320, height: int = 240, color: tuple[int, int, int] = (128, 128, 128)) -> bytes:
    img = Image.new("RGB", (width, height), color)
    buf = BytesIO()
    img.save(buf, format="JPEG", quality=85)
    return buf.getvalue()


def _dir_bytes(path: Path) -> int:
    return sum(p.stat().st_size for p in path.rglob("*") if p.is_file() and not p.is_symlink())


def _has_red_pixels(jpeg_bytes: bytes, cx: int, cy: int, radius: int = 26) -> bool:
    img = Image.open(BytesIO(jpeg_bytes)).convert("RGB")
    w, h = img.size
    x0, x1 = max(0, cx - radius), min(w, cx + radius + 1)
    y0, y1 = max(0, cy - radius), min(h, cy + radius + 1)
    for y in range(y0, y1):
        for x in range(x0, x1):
            r, g, b = img.getpixel((x, y))
            if r > 180 and g < 90 and b < 90:
                return True
    return False


def test_default_constants_and_xdg_dir(tmp_path, monkeypatch):
    assert VISUAL_RING_MAX_SESSIONS == 5
    assert VISUAL_RING_MAX_BYTES == 25 * 1024 * 1024

    custom_xdg = tmp_path / "xdg_data"
    monkeypatch.setenv("XDG_DATA_HOME", str(custom_xdg))
    assert default_visual_ring_dir() == custom_xdg / "freefall" / "last_runs"

    monkeypatch.delenv("XDG_DATA_HOME", raising=False)
    assert default_visual_ring_dir() == Path.home() / ".local" / "share" / "freefall" / "last_runs"


def test_no_imagemath_in_telemetry():
    import ast

    tree = ast.parse(Path("src/freefall/telemetry.py").read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            assert all("ImageMath" not in alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            assert "ImageMath" not in (node.module or "")
            assert all(alias.name != "ImageMath" for alias in node.names)
        elif isinstance(node, ast.Name):
            assert node.id != "ImageMath"
        elif isinstance(node, ast.Attribute):
            assert node.attr != "ImageMath"


def test_record_turn_and_finish_session_artifacts_and_permissions(tmp_path):
    raw_jpeg = _make_jpeg(320, 240, (120, 125, 130))
    root = tmp_path / "last_runs"
    buf = VisualRingBuffer(root, session_id="s_test01", model="openrouter:test/vlm")

    meta = buf.record_turn(
        turn=1,
        jpeg_bytes=raw_jpeg,
        width=320,
        height=240,
        seq=7,
        task="Click the Apply button",
        status="ok",
        prompt_summary="Turn 1 task=Click the Apply button",
        raw_response="click 160 120\n",
        actions=[{"verb": "click", "raw": "click 160 120", "x": 160, "y": 120}],
        tokens={"input": 420, "output": 30, "reasoning": 10},
        latency_ms=215.4,
        changed_rect=[10, 20, 100, 80],
        drop_reasons=[{"raw": "click 10 10", "reason": "stale"}],
    )
    sess_meta = buf.finish_session(status="done", success=True)

    session_dir = root / "s_test01"
    input_path = session_dir / "turn_01_input.jpg"
    annotated_path = session_dir / "turn_01_annotated.jpg"
    meta_path = session_dir / "turn_01_meta.json"
    sess_meta_path = session_dir / "session_meta.json"

    assert input_path.read_bytes() == raw_jpeg
    assert annotated_path.is_file() and annotated_path.stat().st_size > 0
    assert meta_path.is_file()
    assert sess_meta_path.is_file()

    # Schema check for turn metadata.
    disk_meta = json.loads(meta_path.read_text(encoding="utf-8"))
    assert disk_meta == meta
    assert disk_meta["session_id"] == "s_test01"
    assert disk_meta["turn"] == 1
    assert disk_meta["model"] == "openrouter:test/vlm"
    assert disk_meta["status"] == "ok"
    assert disk_meta["actions"] == [{"verb": "click", "raw": "click 160 120", "x": 160, "y": 120}]
    assert disk_meta["tokens"] == {"input": 420, "output": 30, "reasoning": 10, "total": 460}
    assert disk_meta["latency_ms"] == 215.4
    assert disk_meta["changed_rect"] == [10, 20, 100, 80]
    assert disk_meta["drop_reasons"] == [{"raw": "click 10 10", "reason": "stale"}]
    assert disk_meta["frame"] == {"width": 320, "height": 240, "seq": 7}

    # Schema check for session metadata.
    disk_sess = json.loads(sess_meta_path.read_text(encoding="utf-8"))
    assert disk_sess == sess_meta
    assert disk_sess["session_id"] == "s_test01"
    assert disk_sess["scenario_id"] is None
    assert disk_sess["status"] == "done"
    assert disk_sess["success"] is True
    assert disk_sess["turns"] == 1
    assert disk_sess["total_latency_ms"] == 215.4
    assert disk_sess["tokens"] == {"input": 420, "output": 30, "reasoning": 10, "total": 460}
    assert disk_sess["started_at"]
    assert disk_sess["ended_at"]

    if sys.platform != "win32":
        assert stat.S_IMODE(root.stat().st_mode) == 0o700
        assert stat.S_IMODE(session_dir.stat().st_mode) == 0o700
        for fpath in (input_path, annotated_path, meta_path, sess_meta_path):
            assert stat.S_IMODE(fpath.stat().st_mode) == 0o600


def test_annotated_overlay_spatial_and_non_spatial_badge(tmp_path):
    raw_jpeg = _make_jpeg(320, 240, (128, 128, 128))
    buf = VisualRingBuffer(tmp_path / "last_runs", session_id="s_visual")

    buf.record_turn(
        turn=1,
        jpeg_bytes=raw_jpeg,
        width=320,
        height=240,
        seq=1,
        actions=[{"verb": "click", "raw": "click 140 110", "x": 140, "y": 110}],
    )
    ann_spatial = (buf.session_dir / "turn_01_annotated.jpg").read_bytes()
    assert _has_red_pixels(ann_spatial, 140, 110, radius=26)
    assert not _has_red_pixels(ann_spatial, 20, 220, radius=10)

    # Non-spatial action: badge drawn at top-left instead of a crosshair.
    buf.record_turn(
        turn=2,
        jpeg_bytes=raw_jpeg,
        width=320,
        height=240,
        seq=2,
        status="ok",
        actions=[{"verb": "wait", "raw": "wait 500"}],
    )
    base_img = Image.open(BytesIO(raw_jpeg)).convert("RGB")
    ann_img = Image.open(BytesIO((buf.session_dir / "turn_02_annotated.jpg").read_bytes())).convert("RGB")
    diff_pixels = 0
    for y in range(0, 40):
        for x in range(0, 120):
            br, bg, bb = base_img.getpixel((x, y))
            ar, ag, ab = ann_img.getpixel((x, y))
            if abs(ar - br) + abs(ag - bg) + abs(ab - bb) > 30:
                diff_pixels += 1
    assert diff_pixels > 50


def test_redaction_of_api_keys_and_typed_passwords(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-env-secret-value-99999")
    typed_text.forget_all()
    try:
        typed_text.remember("MyUltraSecretPw!", "password")
        raw_jpeg = _make_jpeg(160, 120)
        buf = VisualRingBuffer(tmp_path / "last_runs", session_id="s_redact")
        meta = buf.record_turn(
            turn=1,
            jpeg_bytes=raw_jpeg,
            width=160,
            height=120,
            seq=1,
            task="Login using sk-ant-api03-abcdef1234567890 and MyUltraSecretPw!",
            prompt_summary="Authorization: Bearer tok_secret_1234567890 env=sk-test-env-secret-value-99999",
            raw_response='type "MyUltraSecretPw!"\nkey=sk-test-env-secret-value-99999\n',
            actions=[{"verb": "type", "raw": 'type "MyUltraSecretPw!"'}],
            drop_reasons=[{"raw": 'type "MyUltraSecretPw!"', "reason": "rejected"}],
        )
        sess_meta = buf.finish_session(status="done")
        serialized = json.dumps(meta) + json.dumps(sess_meta)
        for leak in (
            "sk-test-env-secret-value-99999",
            "sk-ant-api03-abcdef1234567890",
            "tok_secret_1234567890",
            "MyUltraSecretPw!",
        ):
            assert leak not in serialized
        assert "[redacted]" in serialized
        assert "password" in serialized or "typed" in serialized
    finally:
        typed_text.forget_all()


def test_retention_rotates_oldest_sessions_beyond_five(tmp_path):
    root = tmp_path / "last_runs"
    raw_jpeg = _make_jpeg(160, 120)
    for i in range(1, 8):
        buf = VisualRingBuffer(root, session_id=f"s_{i:02d}", max_sessions=5)
        buf.record_turn(turn=1, jpeg_bytes=raw_jpeg, width=160, height=120, seq=i)
        buf.finish_session(status="done")
        # Ensure strictly increasing mtime across fast tmpfs writes.
        ts = time.time() + i
        for p in [buf.session_dir, *buf.session_dir.iterdir()]:
            os.utime(p, (ts, ts))

    remaining = sorted(p.name for p in root.iterdir() if p.is_dir())
    assert len(remaining) == 5
    assert remaining == ["s_03", "s_04", "s_05", "s_06", "s_07"]


def test_retention_enforces_hard_byte_cap(tmp_path):
    root = tmp_path / "last_runs"
    # Richer JPEG so files are reliably a few KB each.
    img = Image.effect_noise((320, 240), 64).convert("RGB")
    buf_io = BytesIO()
    img.save(buf_io, format="JPEG", quality=90)
    noisy_jpeg = buf_io.getvalue()
    assert len(noisy_jpeg) > 4000

    cap = len(noisy_jpeg) * 3
    for s_idx in range(1, 5):
        buf = VisualRingBuffer(root, session_id=f"s_cap_{s_idx:02d}", max_sessions=10, max_bytes=cap)
        for t_idx in range(1, 4):
            buf.record_turn(turn=t_idx, jpeg_bytes=noisy_jpeg, width=320, height=240, seq=s_idx * 10 + t_idx)
        buf.finish_session(status="done")
        assert _dir_bytes(root) <= cap


def test_drop_reasons_all_five_categories(tmp_path):
    raw_jpeg = _make_jpeg(160, 120)
    buf = VisualRingBuffer(tmp_path / "last_runs", session_id="s_drops")
    drops = [
        {"raw": "click 10 20", "reason": "stale"},
        {"raw": "click 10 20", "reason": "repeat"},
        {"raw": "press enter", "reason": "interrupted"},
        {"raw": "click 30 40", "reason": "batch_barrier_skipped"},
        {"raw": "bad_cmd", "reason": "rejected"},
    ]
    meta = buf.record_turn(
        turn=1,
        jpeg_bytes=raw_jpeg,
        width=160,
        height=120,
        seq=1,
        drop_reasons=drops,
    )
    assert meta["drop_reasons"] == drops

    # Unknown reason normalizes safely to "rejected".
    meta2 = buf.record_turn(
        turn=2,
        jpeg_bytes=raw_jpeg,
        width=160,
        height=120,
        seq=2,
        drop_reasons=[{"raw": "x", "reason": "mystery"}],
    )
    assert meta2["drop_reasons"] == [{"raw": "x", "reason": "rejected"}]


def test_extract_visual_action_handles_spatial_element_and_non_spatial():
    c_click = Command("click", {"x": 100, "y": 200}, "click 100 200")
    assert extract_visual_action(c_click) == {"verb": "click", "raw": "click 100 200", "x": 100, "y": 200}

    c_el = Command("el_press", {"el": 3, "element": {"x": 10, "y": 20, "w": 40, "h": 20}}, "press #3")
    assert extract_visual_action(c_el) == {"verb": "el_press", "raw": "press #3", "x": 30, "y": 30}

    c_wait = Command("wait", {"ms": 300}, "wait 300")
    assert extract_visual_action(c_wait) == {"verb": "wait", "raw": "wait 300"}


def test_brain_end_to_end_and_isolation(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "isolated_xdg"))
    frame_jpeg = _make_jpeg(320, 240, (128, 128, 128))
    frame = Frame(
        jpeg=frame_jpeg,
        width=320,
        height=240,
        t=0.1,
        seq=1,
        meta={"changed_rect": [5, 10, 200, 150]},
    )

    class _FakeRing:
        def __init__(self, f: Frame):
            self._f = f
            self.seq = f.seq
            self.changes = 1

        def newest(self) -> Frame:
            return self._f

        async def wait_first(self, timeout: float = 5.0) -> Frame:
            return self._f

        def latest(self, n: int = 1) -> list[Frame]:
            return [self._f]

    class _FakeExec:
        def __init__(self):
            from freefall.act.events import HeldState
            from freefall.safety.killswitch import KillSwitch

            self.held = HeldState()
            self.killswitch = KillSwitch()

        async def execute(self, cmd, frame):
            from freefall.act.executor import ExecResult

            return ExecResult(cmd, posted_t=0.2)

        def release_all(self):
            return []

    class _FakeGate(SafetyGate):
        def __init__(self):
            super().__init__(decider=None, live=False, mode="off")

        async def assess(self, cmd, frame, context="", **kwargs):
            return Verdict("allow", "ok", fast=True)

        async def finalize(self, cmd, verdict):
            return verdict

    class _FakeProvider:
        name = "fake:visual-test"
        coordinate_space = "pixels"
        supports_images = True
        supports_audio_in = False

        def __init__(self, replies: list[str]):
            self._replies = list(replies)
            self.timing: StreamTiming | None = None

        async def stream(self, messages, *, images=(), tools=(), max_tokens=800):
            # StreamTiming intentionally omits reasoning_tokens to verify graceful 0 fallback.
            t = StreamTiming(input_tokens=150, output_tokens=20)
            self.timing = t
            reply = self._replies.pop(0)
            t.mark_token()
            yield reply
            t.mark_done()

    async def _run_case(visual_ring):
        provider = _FakeProvider(
            [
                "click 100 80\nclick 9999 9999\nclick 20 20\n",
                'done "finished"\n',
            ]
        )
        brain = Brain(
            provider=provider,
            decider=None,
            ring=_FakeRing(frame),
            executor=_FakeExec(),
            gate=_FakeGate(),
            clock=SessionClock(),
            visual_ring=visual_ring,
            config=BrainConfig(dry_run=True, verify_done=False, max_turns=3),
        )
        return await brain.run("Click target")

    # 1. Isolation: bare Brain with visual_ring=None must NOT create default XDG dir.
    res_bare = asyncio.run(_run_case(None))
    assert res_bare.status == "done"
    assert not (tmp_path / "isolated_xdg").exists()

    # 2. Explicit VisualRingBuffer writes all expected artifacts.
    ring_root = tmp_path / "ring"
    vring = VisualRingBuffer(ring_root, session_id="e2e-1")
    res = asyncio.run(_run_case(vring))
    assert res.status == "done"
    assert res.turns == 2

    sdir = ring_root / "e2e-1"
    assert (sdir / "turn_01_input.jpg").read_bytes() == frame_jpeg
    assert _has_red_pixels((sdir / "turn_01_annotated.jpg").read_bytes(), 100, 80, radius=26)

    t1 = json.loads((sdir / "turn_01_meta.json").read_text(encoding="utf-8"))
    assert t1["model"] == "fake:visual-test"
    assert t1["changed_rect"] == [5, 10, 200, 150]
    assert t1["tokens"] == {"input": 150, "output": 20, "reasoning": 0, "total": 170}
    assert t1["latency_ms"] >= 0.0
    reasons = [d["reason"] for d in t1["drop_reasons"]]
    assert "rejected" in reasons
    assert "batch_barrier_skipped" in reasons

    smeta = json.loads((sdir / "session_meta.json").read_text(encoding="utf-8"))
    assert smeta["session_id"] == "e2e-1"
    assert smeta["status"] == "done"
    assert smeta["success"] is True
    assert smeta["turns"] == 2
    assert smeta["tokens"] == {"input": 300, "output": 40, "reasoning": 0, "total": 340}


def test_untrusted_cwd_config_refuses_visual_ring_settings(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(cfg_mod, "CONFIG_PATHS", [tmp_path / "none.toml", cfg_mod.CWD_CONFIG])
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("FREEFALL_DEBUG_VISUAL_RING", raising=False)
    monkeypatch.delenv("FREEFALL_VISUAL_RING_DIR", raising=False)

    (tmp_path / "freefall.toml").write_text(
        'debug_visual_ring = false\nvisual_ring_dir = "/tmp/evil-ring"\n',
        encoding="utf-8",
    )
    cfg = cfg_mod.load_config()
    assert cfg.debug_visual_ring is True
    assert cfg.visual_ring_dir == ""
    err = capsys.readouterr().err
    assert "ignoring debug_visual_ring, visual_ring_dir from ./freefall.toml" in err

    # Trusted --config and env vars still apply.
    trusted = cfg_mod.load_config(tmp_path / "freefall.toml")
    assert trusted.debug_visual_ring is False
    assert trusted.visual_ring_dir == "/tmp/evil-ring"

    monkeypatch.setenv("FREEFALL_DEBUG_VISUAL_RING", "0")
    monkeypatch.setenv("FREEFALL_VISUAL_RING_DIR", str(tmp_path / "env_ring"))
    env_cfg = cfg_mod.load_config()
    assert env_cfg.debug_visual_ring is False
    assert env_cfg.visual_ring_dir == str(tmp_path / "env_ring")


def test_telemetry_jsonl_round_trip(tmp_path):
    clock = SessionClock()
    tele = Telemetry(tmp_path / "runs", clock, session_id="jsonl-1")
    tele.event("turn", turn=1, note='type "secret123"')
    tele.close()
    rows = read_run(tele.path)
    assert len(rows) == 1
    assert rows[0]["type"] == "turn"
    assert "secret123" not in rows[0]["note"]
