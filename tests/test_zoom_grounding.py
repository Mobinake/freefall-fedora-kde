"""Unit and integration tests for coarse-to-fine 2x zoom grounding and Fase 3 loop debloat."""

from __future__ import annotations

import asyncio
from io import BytesIO
from pathlib import Path

import pytest
from PIL import Image

import brain_host
from freefall.act.executor import ExecResult
from freefall.brain import loop
from freefall.brain import zoom_grounding as zg
from freefall.brain.loop import Brain, BrainConfig
from freefall.capture.ring import FrameRing
from freefall.clock import SessionClock
from freefall.decide.fake import FakeDecider
from freefall.providers.fake import FakeProvider
from freefall.safety.gate import SafetyGate, Verdict
from freefall.safety.killswitch import KillSwitch
from freefall.types import DisplayGeometry, Frame

REPO_ROOT = Path(__file__).resolve().parent.parent
DISPLAY = DisplayGeometry(1, 0, 0, 1280, 720, 1.0)


def _make_jpeg(width: int = 1280, height: int = 720, color: tuple[int, int, int] = (24, 32, 48)) -> bytes:
    img = Image.new("RGB", (width, height), color=color)
    buf = BytesIO()
    img.save(buf, format="JPEG", quality=85)
    return buf.getvalue()


class _NoHeld:
    def describe(self) -> str:
        return "none"


class _ZoomExecutor:
    def __init__(
        self,
        clock: SessionClock,
        ring: FrameRing,
        frame_bytes: bytes,
        rect_seq: list[list[int] | None],
        observed_seq: list[dict[str, object]] | None = None,
    ) -> None:
        self.clock = clock
        self.ring = ring
        self.frame_bytes = frame_bytes
        self.rect_seq = list(rect_seq)
        self.observed_seq = list(observed_seq or [])
        self.calls: list[tuple[str, int | None, int | None, str]] = []
        self.held = _NoHeld()
        self.live = True

    async def execute(self, cmd, frame=None) -> ExecResult:
        x = cmd.args.get("x")
        y = cmd.args.get("y")
        self.calls.append((cmd.verb, x, y, cmd.as_written))
        if self.rect_seq:
            rect = self.rect_seq.pop(0)
            meta = {} if rect is None else {"changed_rect": rect}
            changed = True if rect is None else bool(rect)
            self.ring.push(
                Frame(
                    self.frame_bytes,
                    1280,
                    720,
                    self.clock.now(),
                    display=DISPLAY,
                    changed=changed,
                    meta=meta,
                )
            )
        obs = self.observed_seq.pop(0) if self.observed_seq else {}
        return ExecResult(cmd, posted_t=self.clock.now(), observed=obs)

    def release_all(self):
        return []


def _make_zoom_brain(
    monkeypatch,
    scripts: list[str],
    rect_seq: list[list[int] | None],
    *,
    frame_bytes: bytes | None = None,
    observed_seq: list[dict[str, object]] | None = None,
    gate: SafetyGate | None = None,
    max_turns: int = 5,
    decider: FakeDecider | None = None,
):
    brain_host.as_brain_host(monkeypatch, "linux")
    jpeg = frame_bytes if frame_bytes is not None else _make_jpeg(1280, 720)
    clock = SessionClock()
    ring = FrameRing()
    ring.push(Frame(jpeg, 1280, 720, clock.now(), display=DISPLAY, changed=True, meta={"changed_rect": []}))
    ks = KillSwitch()
    executor = _ZoomExecutor(clock, ring, jpeg, rect_seq, observed_seq=observed_seq)
    provider = FakeProvider(script=scripts, chunk=64, delay_s=0.0)
    decider = decider or FakeDecider({"risk": 0, "step_done": 0.1})
    gate = gate or SafetyGate(decider, platform="linux")
    brain = Brain(
        provider=provider,
        decider=decider,
        ring=ring,
        executor=executor,
        gate=gate,
        clock=clock,
        killswitch=ks,
        config=BrainConfig(
            max_turns=max_turns,
            dry_run=False,
            platform="linux",
            can_open=False,
            app_response_timeout_s=0.01,
            early_done_threshold=None,
            verify_done=False,
            replan_check=False,
        ),
        printer=lambda _msg: None,
    )
    events: list[tuple[str, dict]] = []
    orig_log = brain._log
    brain._log = lambda kind, **fields: (events.append((kind, fields)), orig_log(kind, **fields))
    return brain, provider, executor, gate, events


# -- crop & coordinate math ---------------------------------------------------


@pytest.mark.parametrize(
    "target_xy, expected_origin",
    [
        ((0, 0), (0, 0)),
        ((10, 10), (0, 0)),
        ((1279, 0), (640, 0)),
        ((0, 719), (0, 360)),
        ((1279, 719), (640, 360)),
        ((640, 360), (320, 180)),
        ((1270, 360), (640, 180)),
        ((5, 360), (0, 180)),
    ],
)
def test_corner_and_edge_clamping_preserves_crop_dimensions(target_xy, expected_origin):
    jpeg = _make_jpeg(1280, 720)
    crop = zg.make_zoom_crop(jpeg, target_xy, (1280, 720))
    assert crop is not None
    x0, y0, cw, ch = crop.crop_rect
    assert (x0, y0) == expected_origin
    assert (cw, ch) == (640, 360)
    assert crop.zoom_size == (1280, 720)
    assert crop.scale == 2.0
    assert 0 <= x0 and x0 + cw <= 1280
    assert 0 <= y0 and y0 + ch <= 720
    with Image.open(BytesIO(crop.jpeg)) as img:
        assert img.size == (1280, 720)


@pytest.mark.parametrize(
    "point",
    [
        (0, 0),
        (12, 34),
        (319, 179),
        (640, 360),
        (959, 539),
        (1279, 0),
        (0, 719),
        (1279, 719),
        (1234, 678),
    ],
)
def test_exact_2x_round_trip_coordinate_remapping(point):
    jpeg = _make_jpeg(1280, 720)
    crop = zg.make_zoom_crop(jpeg, point, (1280, 720))
    assert crop is not None
    zx, zy = zg.frame_to_zoom_point(point[0], point[1], crop)
    rx, ry = zg.remap_zoom_point(zx, zy, crop, (1280, 720))
    assert (rx, ry) == point


def test_small_frame_clamps_without_distortion():
    jpeg = _make_jpeg(300, 200)
    crop = zg.make_zoom_crop(jpeg, (150, 100), (300, 200))
    assert crop is not None
    assert crop.crop_rect == (0, 0, 300, 200)
    assert crop.zoom_size == (600, 400)
    assert zg.remap_zoom_point(200, 100, crop, (300, 200)) == (100, 50)


def test_remap_clamps_out_of_bounds_and_rejects_non_finite():
    crop = zg.ZoomCrop(jpeg=b"x", crop_rect=(640, 360, 640, 360), zoom_size=(1280, 720), scale=2.0)
    assert zg.remap_zoom_point(-50, -50, crop, (1280, 720)) == (640, 360)
    assert zg.remap_zoom_point(5000, 5000, crop, (1280, 720)) == (1279, 719)
    with pytest.raises(ValueError):
        zg.remap_zoom_point(float("nan"), 10, crop, (1280, 720))


def test_make_zoom_crop_returns_none_for_invalid_inputs():
    assert zg.make_zoom_crop(b"", (10, 10), (1280, 720)) is None
    assert zg.make_zoom_crop(b"not-a-jpeg", (10, 10), (1280, 720)) is None
    assert zg.make_zoom_crop(_make_jpeg(64, 64), (10, 10), (0, 64)) is None


def test_parse_zoom_action_parses_valid_and_rejects_invalid():
    crop = zg.ZoomCrop(jpeg=b"x", crop_rect=(0, 0, 640, 360), zoom_size=(1280, 720), scale=2.0)
    assert zg.parse_zoom_action("click 640 360", crop) == ("click", 640, 360)
    assert zg.parse_zoom_action("`double 100 200`\n", crop) == ("double", 100, 200)
    assert zg.parse_zoom_action("click 1280 720", crop) == ("click", 1279, 719)
    assert zg.parse_zoom_action("none", crop) is None
    assert zg.parse_zoom_action("click -1 10", crop) is None
    assert zg.parse_zoom_action("click 1281 10", crop) is None
    assert zg.parse_zoom_action("type hello", crop) is None


# -- trigger predicate --------------------------------------------------------


def test_should_zoom_refine_predicate():
    assert zg.should_zoom_refine(verb="click", changed_rect=[], attempts=0) is True
    assert zg.should_zoom_refine(verb="double", changed_rect=[], attempts=0) is True
    assert zg.should_zoom_refine(verb="click", changed_rect=None, attempts=0) is False
    assert zg.should_zoom_refine(verb="click", changed_rect=[10, 10, 50, 50], attempts=0) is False
    assert zg.should_zoom_refine(verb="click", changed_rect=[10, 10, 50, 50], low_confidence=True, attempts=0) is True
    assert zg.should_zoom_refine(verb="click", changed_rect=[], attempts=1) is False
    assert zg.should_zoom_refine(verb="click", changed_rect=[], attempts=0, stopped=True) is False
    assert zg.should_zoom_refine(verb="click", changed_rect=[], attempts=0, has_frame=False) is False
    assert zg.should_zoom_refine(verb="click", changed_rect=[], attempts=0, is_pixel_action=False) is False
    assert zg.should_zoom_refine(verb="click", changed_rect=[], attempts=0, error="boom") is False
    assert zg.should_zoom_refine(verb="type", changed_rect=[], attempts=0) is False


# -- Brain loop integration ---------------------------------------------------


def test_empty_changed_rect_triggers_one_zoom_refinement_and_second_miss_does_not(monkeypatch):
    # Turn 1 clicks (640, 360) -> empty changed_rect -> zoom query returns click 680 400
    # Crop origin for (640, 360) is (320, 180), so remapped point is (320 + 340, 180 + 200) = (660, 380).
    # Refined click also gets empty changed_rect -> must NOT zoom again.
    # Turn 2 clicks (200, 200) -> 2nd consecutive miss -> must NOT zoom again (1-shot cap).
    brain, provider, executor, _gate, events = _make_zoom_brain(
        monkeypatch,
        scripts=[
            "click 640 360\n",
            "click 680 400\n",
            "click 200 200\n",
            'done "finished"\n',
        ],
        rect_seq=[[], [], []],
        max_turns=4,
    )
    result = asyncio.run(brain.run("click the small icon on an unknown window"))
    assert result.status in {"done", "no_effect"}
    assert brain.elements is None
    assert [c for c in executor.calls if c[0] in {"click", "double"}] == [
        ("click", 640, 360, "click 640 360"),
        ("click", 660, 380, "click 660 380"),
        ("click", 200, 200, "click 200 200"),
    ]
    zoom_events = [fields for kind, fields in events if kind == "zoom_grounding"]
    assert len(zoom_events) == 1
    assert zoom_events[0]["status"] == "refined"
    assert zoom_events[0]["reason"] == "empty_changed_rect"
    assert zoom_events[0]["original_xy"] == [640, 360]
    assert zoom_events[0]["refined_xy"] == [660, 380]
    assert zoom_events[0]["crop_rect"] == [320, 180, 640, 360]
    assert zoom_events[0]["zoom_size"] == [1280, 720]
    assert zoom_events[0]["scale"] == 2.0
    # Zoom provider call is stateless (system + single user message, no turn history) with 1 zoomed image.
    zoom_call = provider.calls[1]
    assert len(zoom_call["messages"]) == 2
    assert zoom_call["messages"][0].content == zg.ZOOM_SYSTEM_PROMPT
    assert zoom_call["images"] == 1


def test_changed_rect_none_does_not_trigger_zoom_refinement(monkeypatch):
    brain, provider, executor, _gate, events = _make_zoom_brain(
        monkeypatch,
        scripts=[
            "click 640 360\n",
            'done "finished"\n',
        ],
        rect_seq=[None],
        max_turns=3,
    )
    result = asyncio.run(brain.run("click the target"))
    assert result.status == "done"
    assert len([c for c in executor.calls if c[0] in {"click", "double"}]) == 1
    assert len(provider.calls) == 2
    assert not [k for k, _ in events if k == "zoom_grounding"]


def test_non_empty_changed_rect_resets_consecutive_cap(monkeypatch):
    # Miss -> zoom refine (1-shot cap used) -> hit (non-empty rect resets cap) -> miss -> zoom refine allowed again.
    brain, _provider, executor, _gate, events = _make_zoom_brain(
        monkeypatch,
        scripts=[
            "click 640 360\n",
            "click 660 380\n",  # remapped (650, 370)
            "click 300 300\n",  # non-empty rect -> resets cap
            "click 640 360\n",
            "click 600 320\n",  # remapped (620, 340)
            'done "finished"\n',
        ],
        rect_seq=[[], [], [250, 250, 120, 80], [], []],
        max_turns=5,
    )
    result = asyncio.run(brain.run("click two small icons"))
    assert result.status in {"done", "no_effect"}
    assert [fields["refined_xy"] for kind, fields in events if kind == "zoom_grounding"] == [
        [650, 370],
        [620, 340],
    ]
    assert len([c for c in executor.calls if c[0] in {"click", "double"}]) == 5


def test_low_confidence_signal_triggers_zoom_refinement(monkeypatch):
    brain, _provider, executor, _gate, events = _make_zoom_brain(
        monkeypatch,
        scripts=[
            "click 640 360\n",
            "double 640 360\n",  # crop (320, 180) + (320, 180) = (640, 360)
            'done "opened"\n',
        ],
        rect_seq=[[10, 10, 20, 20], [10, 10, 200, 200]],
        observed_seq=[{"low_confidence": True}],
        max_turns=3,
    )
    result = asyncio.run(brain.run("open tiny item"))
    assert result.status == "done"
    assert [c for c in executor.calls if c[0] in {"click", "double"}] == [
        ("click", 640, 360, "click 640 360"),
        ("double", 640, 360, "double 640 360"),
    ]
    zoom_events = [fields for kind, fields in events if kind == "zoom_grounding"]
    assert len(zoom_events) == 1
    assert zoom_events[0]["reason"] == "low_confidence"


def test_refined_click_goes_through_safety_gate_and_honors_deny(monkeypatch):
    brain_host.as_brain_host(monkeypatch, "linux")

    class _SpyGate(SafetyGate):
        def __init__(self, decider):
            super().__init__(decider, platform="linux")
            self.seen: list[str] = []

        async def assess(self, cmd, frame, context, **kwargs):
            self.seen.append(cmd.as_written)
            if cmd.as_written == "click 660 380":
                return Verdict("deny", "blocked by safety gate")
            return await super().assess(cmd, frame, context, **kwargs)

    decider = FakeDecider({"risk": 0, "step_done": 0.1})
    gate = _SpyGate(decider)
    brain, _provider, executor, _, events = _make_zoom_brain(
        monkeypatch,
        scripts=[
            "click 640 360\n",
            "click 680 400\n",  # remaps to 660 380 -> denied by gate
            'done "done"\n',
        ],
        rect_seq=[[]],
        gate=gate,
        decider=decider,
        max_turns=3,
    )
    result = asyncio.run(brain.run("click near protected control"))
    assert "click 640 360" in gate.seen
    assert "click 660 380" in gate.seen
    # Denied refined click must NOT reach executor.
    assert executor.calls == [("click", 640, 360, "click 640 360")]
    assert any(k == "zoom_grounding" and f["refined_xy"] == [660, 380] for k, f in events)
    assert result.status in {"stopped", "done"}


def test_killswitch_prevents_zoom_refinement(monkeypatch):
    brain, provider, executor, _gate, events = _make_zoom_brain(
        monkeypatch,
        scripts=["click 640 360\n", "click 680 400\n"],
        rect_seq=[[]],
        max_turns=2,
    )
    orig_exec = executor.execute

    async def stop_after_click(cmd, frame=None):
        res = await orig_exec(cmd, frame)
        brain.killswitch.trigger("user stopped")
        return res

    executor.execute = stop_after_click
    result = asyncio.run(brain.run("click target"))
    assert result.status == "stopped"
    assert len(provider.calls) == 1
    assert not [k for k, _ in events if k == "zoom_grounding"]


# -- Fase 3 debloat static invariants ----------------------------------------


def test_debloated_modules_and_hooks_are_gone():
    assert not (REPO_ROOT / "src/freefall/brain/tips").exists()
    assert not (REPO_ROOT / "src/freefall/brain/done_plan.py").exists()
    assert not (REPO_ROOT / "tests/test_tip_play_pause.py").exists()
    assert not (REPO_ROOT / "tests/test_done_plan.py").exists()
    assert not hasattr(loop, "OPEN_GUARD_TURNS")

    loop_src = (REPO_ROOT / "src/freefall/brain/loop.py").read_text(encoding="utf-8")
    for forbidden in (
        "OPEN_GUARD_TURNS",
        "app_tips",
        "done_plan",
        "done_proof.ad_playing",
        "done_proof.play_state",
        "done_proof.PLAY_STATE_REASONS",
        "done_proof.AD_PLAYING",
        "table_proof.pause_proved",
        "table_proof.pause_is_whole_task",
        "table_proof.player_state",
    ):
        assert forbidden not in loop_src, f"found removed symbol in loop.py: {forbidden}"

    zoom_src = (REPO_ROOT / "src/freefall/brain/zoom_grounding.py").read_text(encoding="utf-8")
    assert "ImageMath" not in zoom_src
    assert "wait_for" not in zoom_src
