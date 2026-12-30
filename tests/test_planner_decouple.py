"""Unit tests for Fase 4 planner-decouple (light planner frame, local_pointer mode,
grounder telemetry, line normalization/rescaling, and Session.pointer fail-closed rules)."""

from __future__ import annotations

import ast
import asyncio
import json
from dataclasses import dataclass, field
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace

from PIL import Image

import brain_host
from freefall.act.executor import Executor
from freefall.act.quartz import DryRunBackend
from freefall.brain.loop import (
    Brain,
    BrainConfig,
    make_planner_frame,
    normalize_click_target_line,
    rescale_planner_coord_line,
)
from freefall.brain.prompt import LOCAL_POINTER_PROMPT, POINT_PROMPT, system_prompt
from freefall.capture.ring import FrameRing
from freefall.clock import SessionClock
from freefall.config import Config
from freefall.decide.fake import FakeDecider
from freefall.providers.fake import FakeProvider
from freefall.safety.gate import SafetyGate
from freefall.safety.killswitch import KillSwitch
from freefall.server.session import Session
from freefall.telemetry import VisualRingBuffer, _action_label
from freefall.types import DisplayGeometry, Frame

REPO_ROOT = Path(__file__).resolve().parents[1]


def _make_jpeg(width: int, height: int, color: tuple[int, int, int] = (40, 90, 160), quality: int = 92) -> bytes:
    # Draw subtle stripes so JPEG compression differs measurably between 1920 and 960 widths.
    img = Image.new("RGB", (width, height), color)
    for x in range(0, width, 32):
        for y in range(0, height, 32):
            if ((x // 32) + (y // 32)) % 2 == 0:
                img.putpixel((x, y), (240, 220, 80))
    buf = BytesIO()
    img.save(buf, format="JPEG", quality=quality)
    return buf.getvalue()


@dataclass
class _StubPointResult:
    status: str = "done"
    detail: str = ""
    steps: int = 1
    step_ms: list[float] = field(default_factory=lambda: [12.0])
    inference_ms: list[float] = field(default_factory=lambda: [10.0])
    lines: list[str] = field(default_factory=list)
    setup_ms: float = 0.0
    first_press_ms: float | None = 12.0
    resolved_xy: tuple[int, int] | None = None
    grounder_ms: float | None = None
    fallback_reason: str | None = None
    zoom_refined: bool = False

    def summary(self) -> str:
        s = f"pointer {self.status}"
        if self.detail:
            s += f" ({self.detail})"
        return s


class _StubLocalPointer:
    name = "local_vlm"

    def __init__(self, result: _StubPointResult, lines: list[str] | None = None) -> None:
        self._result = result
        self._lines = list(lines or [])
        self.calls: list[tuple[str, bool]] = []

    async def point(self, instruction, *, frames, dispatch, should_stop, stop_after_press=False):
        self.calls.append((instruction, stop_after_press))
        for line in self._lines:
            await dispatch(line)
        return self._result


# ------------------------------------------------------------------ 1. prompt


def test_system_prompt_selects_local_pointer_prompt():
    direct = system_prompt(pointer=True, grounding_mode="planner_direct", platform="linux")
    local = system_prompt(pointer=True, grounding_mode="local_pointer", platform="linux")
    no_ptr = system_prompt(pointer=False, grounding_mode="local_pointer", platform="linux")

    assert POINT_PROMPT.strip() in direct
    assert LOCAL_POINTER_PROMPT.strip() not in direct

    assert LOCAL_POINTER_PROMPT.strip() in local
    assert POINT_PROMPT.strip() not in local
    assert "click X Y" in local
    assert "inspect X Y W H" in local

    assert LOCAL_POINTER_PROMPT.strip() not in no_ptr
    assert POINT_PROMPT.strip() not in no_ptr


# ------------------------------------------------------------------ 2. make_planner_frame


def test_make_planner_frame_downscales_and_preserves_metadata():
    disp = DisplayGeometry(display_id=1, x=0, y=0, width_pt=1920, height_pt=1080, scale=1.0)
    full_jpeg = _make_jpeg(1920, 1080, quality=92)
    full = Frame(
        jpeg=full_jpeg,
        width=1920,
        height=1080,
        t=12.5,
        seq=7,
        display=disp,
        changed=True,
        diff=4.2,
        label="primary",
        meta={"changed_rect": [10, 20, 100, 200]},
    )

    light = make_planner_frame(full, max_width=960, quality=70)
    assert (light.width, light.height) == (960, 540)
    assert len(light.jpeg) < len(full.jpeg)
    assert light.t == 12.5
    assert light.seq == 7
    assert light.display is disp
    assert light.changed is True
    assert light.diff == 4.2
    assert light.label == "primary"
    assert light.meta == {"changed_rect": [10, 20, 100, 200]}

    # Already <= max_width returns same Frame object unchanged.
    assert make_planner_frame(light, max_width=960, quality=70) is light

    # Corrupt bytes return same Frame object unchanged.
    bad = Frame(jpeg=b"not-a-jpeg", width=1920, height=1080, t=1.0)
    assert make_planner_frame(bad, max_width=960, quality=70) is bad


# ------------------------------------------------------------------ 3. line normalization & rescaling


def test_normalize_click_target_line():
    assert normalize_click_target_line('click_target("blue Save button")') == 'point "blue Save button"'
    assert normalize_click_target_line("click_target('top-right X icon')") == 'point "top-right X icon"'
    assert normalize_click_target_line('click_target "Search field"') == 'point "Search field"'
    assert normalize_click_target_line("click_target 'Menu'") == 'point "Menu"'
    assert normalize_click_target_line('click_target("Click \\"Apply\\" button")') == 'point "Click \\"Apply\\" button"'
    assert normalize_click_target_line("click 100 200") == "click 100 200"
    assert normalize_click_target_line('type "hello"') == 'type "hello"'


def test_rescale_planner_coord_line():
    src, dst = (960, 540), (1920, 1080)
    assert rescale_planner_coord_line("click 480 270", src, dst) == "click 960 540"
    assert rescale_planner_coord_line("click 959 539 right", src, dst) == "click 1918 1078 right"
    assert rescale_planner_coord_line("double 100 50", src, dst) == "double 200 100"
    assert rescale_planner_coord_line("move 250 125", src, dst) == "move 500 250"
    assert rescale_planner_coord_line("drag 10 20 100 200", src, dst) == "drag 20 40 200 400"
    assert rescale_planner_coord_line("scroll 400 300 0 120", src, dst) == "scroll 800 600 0 120"
    assert rescale_planner_coord_line("inspect 100 50 80 40", src, dst) == "inspect 200 100 160 80"
    # Unchanged cases
    assert rescale_planner_coord_line("click 100 200", dst, dst) == "click 100 200"
    assert rescale_planner_coord_line('point "Save button"', src, dst) == 'point "Save button"'
    assert rescale_planner_coord_line("press #5", src, dst) == "press #5"
    assert rescale_planner_coord_line('type "hello"', src, dst) == 'type "hello"'


# ------------------------------------------------------------------ 4. telemetry VisualRingBuffer


def test_visual_ring_records_grounder_fields_and_target_label(tmp_path):
    assert _action_label({"verb": "point", "x": 640, "y": 360, "target": "Save button"}) == (
        '"Save button" -> point (640, 360)'
    )
    assert _action_label({"verb": "click", "x": 100, "y": 200}) == "click (100, 200)"

    ring = VisualRingBuffer(tmp_path / "last_runs", session_id="s-phase4", model="fake", task="click save")
    jpeg = _make_jpeg(640, 360)
    meta = ring.record_turn(
        turn=1,
        jpeg_bytes=jpeg,
        width=640,
        height=360,
        seq=3,
        actions=[{"verb": "point", "raw": 'point "Save button"', "x": 320, "y": 180, "target": "Save button"}],
        latency_ms=420.4,
        planner_ms=300.16,
        grounder_ms=120.24,
        grounding_mode="local_pointer",
        grounder_target="Save button",
        grounder_fallback="low_confidence",
    )

    assert meta["planner_ms"] == 300.2
    assert meta["grounder_ms"] == 120.2
    assert meta["grounding_mode"] == "local_pointer"
    assert meta["grounder_target"] == "Save button"
    assert meta["grounder_fallback"] == "low_confidence"
    assert meta["actions"][0]["target"] == "Save button"

    persisted = json.loads((ring.session_dir / "turn_01_meta.json").read_text(encoding="utf-8"))
    assert persisted["planner_ms"] == 300.2
    assert persisted["grounder_ms"] == 120.2
    assert persisted["grounding_mode"] == "local_pointer"
    assert (ring.session_dir / "turn_01_annotated.jpg").stat().st_size > 0

    for rel in ("src/freefall/telemetry.py", "src/freefall/brain/loop.py"):
        tree = ast.parse((REPO_ROOT / rel).read_text(encoding="utf-8"), filename=rel)
        for node in ast.walk(tree):
            if isinstance(node, ast.Name):
                assert node.id != "ImageMath", f"Forbidden ImageMath reference in {rel}"
            elif isinstance(node, ast.Attribute):
                assert node.attr != "ImageMath", f"Forbidden ImageMath attribute in {rel}"
            elif isinstance(node, ast.ImportFrom):
                assert all(alias.name != "ImageMath" for alias in node.names), f"Forbidden ImageMath import in {rel}"


# ------------------------------------------------------------------ 5. Brain turn integration


class _CapturingProvider(FakeProvider):
    def __init__(self, script):
        super().__init__(script=script)
        self.captured_images: list[list[Frame]] = []

    async def stream(self, messages, images=(), max_tokens=600):
        self.captured_images.append(list(images))
        async for chunk in super().stream(messages, images=images, max_tokens=max_tokens):
            yield chunk


def _build_brain(tmp_path, pointer, script, *, grounding_mode="local_pointer", max_turns=2):
    clock = SessionClock()
    ring = FrameRing()
    full_frame = Frame(_make_jpeg(1920, 1080, quality=92), 1920, 1080, clock.now(), seq=1)
    ring.push(full_frame)
    ks = KillSwitch()
    backend = DryRunBackend()
    decider = FakeDecider({"risk": 0, "step_done": 0.9})
    provider = _CapturingProvider(script=script)
    visual_ring = VisualRingBuffer(tmp_path / "last_runs", session_id="brain-p4", model="fake", task="save")
    events: list[tuple[str, dict]] = []

    class _FakeTel:
        def event(self, kind, **fields):
            events.append((kind, fields))

    brain = Brain(
        provider=provider,
        decider=decider,
        ring=ring,
        executor=Executor(backend, clock, ks),
        gate=SafetyGate(decider, platform="linux"),
        clock=clock,
        killswitch=ks,
        pointer=pointer,
        telemetry=_FakeTel(),
        visual_ring=visual_ring,
        printer=lambda _: None,
        config=BrainConfig(
            max_turns=max_turns,
            dry_run=True,
            grounding_mode=grounding_mode,
            planner_light_max_width=960,
            planner_light_jpeg_quality=70,
            platform="linux",
        ),
    )
    return brain, backend, provider, ring, visual_ring, events


def test_brain_local_pointer_success_uses_light_frame_and_records_metrics(tmp_path, monkeypatch):
    brain_host.as_brain_host(monkeypatch, "linux")
    pointer = _StubLocalPointer(
        _StubPointResult(
            status="done",
            resolved_xy=(1520, 910),
            grounder_ms=85.5,
            zoom_refined=True,
        ),
        lines=["click 1520 910"],
    )
    brain, backend, provider, ring, visual_ring, _events = _build_brain(
        tmp_path,
        pointer,
        ['click_target("blue Save button")\n', 'done "saved"\n'],
    )
    res = asyncio.run(brain.run("click save"))
    assert res.status == "done"
    assert pointer.calls[0][0] == "blue Save button"

    # Planner received downscaled frame while ring kept full resolution.
    sent_img = provider.captured_images[0][0]
    assert (sent_img.width, sent_img.height) == (960, 540)
    assert (ring.newest().width, ring.newest().height) == (1920, 1080)
    assert LOCAL_POINTER_PROMPT.strip() in provider.calls[0]["messages"][0].content

    # Dispatched click landed on full-resolution coordinates.
    move_events = [e for e in backend.posted if e.kind == "mouse_move"]
    assert move_events and (round(move_events[0].x), round(move_events[0].y)) == (1520, 910)

    meta = json.loads((visual_ring.session_dir / "turn_01_meta.json").read_text(encoding="utf-8"))
    assert meta["frame"]["width"] == 1920 and meta["frame"]["height"] == 1080
    assert meta["grounding_mode"] == "local_pointer"
    assert meta["grounder_ms"] == 85.5
    assert meta["grounder_target"] == "blue Save button"
    assert "grounder_fallback" not in meta
    assert any(
        a.get("x") == 1520 and a.get("y") == 910 and a.get("target") == "blue Save button" for a in meta["actions"]
    )

    # zoom_refined=True prevents duplicate _maybe_zoom_refine call.
    brain._turn_pointer_zoom_refined = True
    brain._turn_zoom_candidate = SimpleNamespace(verb="click", args={"x": 1520, "y": 910, "element": None})
    assert asyncio.run(brain._maybe_zoom_refine(1, ring.newest())) is False


def test_brain_local_pointer_fallback_logs_feedback_and_rescales_direct_click(tmp_path, monkeypatch):
    brain_host.as_brain_host(monkeypatch, "linux")
    pointer = _StubLocalPointer(
        _StubPointResult(
            status="timeout",
            detail="grounder exceeded 2.5s",
            grounder_ms=2500.0,
            fallback_reason="timeout",
        )
    )
    brain, backend, provider, _ring, visual_ring, events = _build_brain(
        tmp_path,
        pointer,
        ['point "tiny gear icon"\n', 'click 480 270\ndone "clicked"\n'],
    )
    res = asyncio.run(brain.run("open settings"))
    assert res.status == "done"

    # Feedback tells planner to fall back to click X Y or inspect X Y W H.
    turn2_ctx = provider.calls[1]["messages"][-1].content
    assert "Fall back to click X Y or inspect X Y W H." in turn2_ctx

    # Fallback log event was emitted.
    fb_events = [fields for kind, fields in events if kind == "local_grounder_fallback"]
    assert len(fb_events) == 1
    assert fb_events[0]["reason"] == "timeout"
    assert fb_events[0]["target"] == "tiny gear icon"
    assert fb_events[0]["grounder_ms"] == 2500.0

    # Turn 1 visual meta captured fallback reason.
    meta1 = json.loads((visual_ring.session_dir / "turn_01_meta.json").read_text(encoding="utf-8"))
    assert meta1["grounder_fallback"] == "timeout"

    # Turn 2 direct click 480 270 (against 960x540 light frame) rescaled to 960 540 (full 1920x1080).
    move_events = [e for e in backend.posted if e.kind == "mouse_move"]
    assert move_events and (round(move_events[0].x), round(move_events[0].y)) == (960, 540)


# ------------------------------------------------------------------ 6. Session.pointer fail-closed


def test_session_pointer_loopback_gate(monkeypatch):
    import freefall.point as point_mod

    sentinel = object()
    urls = {
        "local_vlm": "http://127.0.0.1:8089/v1/chat/completions",
        "local_vlm:https://remote.example.com/v1/chat/completions": "https://remote.example.com/v1/chat/completions",
        "dexter:ws://127.0.0.1:8770/ws": "ws://127.0.0.1:8770/ws",
    }

    def fake_pointer_url(spec, cfg):
        return urls[spec]

    def fake_get_pointer(spec, cfg):
        return sentinel

    monkeypatch.setattr(point_mod, "pointer_url", fake_pointer_url)
    monkeypatch.setattr(point_mod, "get_pointer", fake_get_pointer)

    # local_pointer + loopback URL -> allowed on screen capture (even when not private_capture)
    cfg_local = Config()
    cfg_local.grounding_mode = "local_pointer"
    s_screen = Session(cfg_local, ws=object())
    s_screen.capture_mode = "screen"
    assert s_screen.pointer() is sentinel

    # local_pointer + non-loopback URL -> refused on screen capture (fail-closed)
    cfg_remote = Config(pointer="local_vlm:https://remote.example.com/v1/chat/completions")
    cfg_remote.grounding_mode = "local_pointer"
    s_remote_screen = Session(cfg_remote, ws=object())
    s_remote_screen.capture_mode = "screen"
    assert s_remote_screen.pointer() is None

    # local_pointer + non-loopback URL -> allowed when private_capture is True
    s_remote_priv = Session(cfg_remote, ws=object())
    s_remote_priv.target_app = "FixtureApp"
    s_remote_priv.capture_mode = "app"
    assert s_remote_priv.pointer() is sentinel

    # planner_direct keeps strict private_capture-only restriction
    cfg_direct = Config(pointer="dexter:ws://127.0.0.1:8770/ws")
    cfg_direct.grounding_mode = "planner_direct"
    s_direct_screen = Session(cfg_direct, ws=object())
    s_direct_screen.capture_mode = "screen"
    assert s_direct_screen.pointer() is None

    s_direct_priv = Session(cfg_direct, ws=object())
    s_direct_priv.target_app = "FixtureApp"
    s_direct_priv.capture_mode = "app"
    assert s_direct_priv.pointer() is sentinel
