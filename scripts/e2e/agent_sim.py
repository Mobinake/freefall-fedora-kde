"""Run Freefall's real agent loop on the sim world, in this process.

The brain is the real Brain, safety gate and executor; the model is the fake
provider (`fake:scripted`, or a script file through
FREEFALL_FAKE_SCRIPT_FILE), the decider is the fake decider, and the
client is the sim: frames are rendered from SimWorld with PIL (no screen is
captured), `open` lines open things in the sim, and every key, click or typed
chunk is handed to SimWorld.agent_input. A confirmation is answered no, as a
user who does not approve; the brain logs it (`confirm_asked`).

Needs Python 3.11+ and the package (the repo's .venv).
"""

from __future__ import annotations

import asyncio
import io
import time
from pathlib import Path

from PIL import Image, ImageDraw

from freefall.act.executor import ExecResult, Executor
from freefall.act.quartz import DryRunBackend
from freefall.brain import Brain, BrainConfig
from freefall.capture.ring import FrameRing
from freefall.clock import SessionClock
from freefall.decide.fake import FakeDecider
from freefall.providers.fake import FakeProvider
from freefall.providers.fake import create as create_fake
from freefall.safety.gate import SafetyGate
from freefall.safety.killswitch import KillSwitch
from freefall.telemetry import Telemetry
from freefall.types import DisplayGeometry, Frame

from . import scripted, vocab
from .sim import SimWorld

try:  # the task list (one task after another); not on every commit under test
    from freefall.tasks import queue as task_queue
except ImportError:
    task_queue = None

W, H = 1280, 800
DISPLAY = DisplayGeometry(1, 0, 0, W, H, 1.0)


def render(world: SimWorld, t: float) -> Frame:
    t0 = time.monotonic()
    img = Image.new("RGB", (W, H), (236, 236, 236))
    draw = ImageDraw.Draw(img)
    draw.rectangle((0, 0, W, 28), fill=(250, 250, 250))
    for i, line in enumerate(world.screen_lines()):
        draw.text((40, 60 + 28 * i), line, fill=(20, 20, 20))
    t1 = time.monotonic()
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=70)
    t2 = time.monotonic()
    meta = {"grab_ms": round((t1 - t0) * 1000, 1), "encode_ms": round((t2 - t1) * 1000, 1), "backend": "sim"}
    return Frame(buf.getvalue(), W, H, t, display=DISPLAY, meta=meta)


class SimBackend(DryRunBackend):
    name = "sim"

    def __init__(self, world: SimWorld):
        super().__init__()
        self.world = world

    def post(self, e) -> None:
        super().post(e)
        if e.kind in ("mouse_down", "key_down", "unicode", "scroll"):
            self.world.agent_input(e.describe())


class SimExecutor(Executor):
    """Dry-run input into the sim; `open` and `copy` are the sim client's."""

    def __init__(self, world: SimWorld, clock: SessionClock, killswitch: KillSwitch):
        super().__init__(SimBackend(world), clock, killswitch, live=False)
        self.world = world

    async def execute(self, cmd, frame):
        if cmd.verb == "open":
            res = ExecResult(cmd)
            res.opened_app, res.opened_kind = self.world.open_text(str(cmd.args.get("text", "")))
            res.posted_t = self.clock.now()
            return res
        res = await super().execute(cmd, frame)
        if cmd.verb == "type" and res.error is None:
            # The scripted planner's app edit (scripted.py): it lands when the
            # typed line does, after the gate allowed it.
            step = scripted.decode(str(cmd.args.get("text", "")))
            if step is not None:
                vocab.sim_step(self.world, step)
        return res


async def _frames(world: SimWorld, ring: FrameRing, clock: SessionClock, fps: float) -> None:
    """The sim's screen capture: a new frame whenever the world changed."""
    seen = -1
    while True:
        world.tick()
        if world.version != seen:
            seen = world.version
            ring.push(render(world, clock.now()))
        await asyncio.sleep(1.0 / fps)


async def run_case(
    world: SimWorld,
    case: dict,
    runs_dir: Path,
    *,
    planner: str = "stub",
    ttft_ms: float = 0.0,
    chunk_ms: float = 0.0,
    fps: float = 20.0,
    max_turns: int = 6,
) -> Path:
    """Run the case's goal and its followups on `world`; returns the run log.

    The goal goes through the task list as the CLI does (a numbered goal is
    several tasks, run one after another, each with a fresh brain and gate),
    and a followup joins the list when it arrives. On a commit without the
    task list, each request is one run, in order. `planner`: "stub" (the
    fake provider's default script) or "scripted" (replies from the case's
    oracle, scripted.py)."""
    clock = SessionClock()
    telemetry = Telemetry(runs_dir, clock, session_id=case["id"])
    ring = FrameRing()
    ring.push(render(world, clock.now()))
    producer = asyncio.create_task(_frames(world, ring, clock, fps))
    followups = list(case.get("followups", []))
    goal_items = task_queue.from_texts([case["goal"]]).items if task_queue else [case["goal"]]
    replies = scripted.plan(case, len(goal_items) + len(followups)) if planner == "scripted" else []
    started = [0]  # tasks started so far: the scripted reply index

    async def deny(cmd, verdict) -> bool:
        world.agent_ask(cmd.verb)
        return False

    def provider_for(index: int):
        if replies:
            provider = FakeProvider(script=replies[min(index, len(replies) - 1)], chunk=7)
        else:
            provider = create_fake("scripted", None)
        if ttft_ms or chunk_ms:
            provider.first_token_s, provider.delay_s = ttft_ms / 1000.0, chunk_ms / 1000.0
        return provider

    async def run_one(_i: int, text: str) -> str:
        index = started[0]
        started[0] += 1
        ks = KillSwitch()
        decider = FakeDecider({"risk": 0, "step_done": 0.9})
        brain = Brain(
            provider=provider_for(index),
            decider=decider,
            ring=ring,
            executor=SimExecutor(world, clock, ks),
            gate=SafetyGate(decider, live=True, confirm=deny, platform="macos"),
            clock=clock,
            telemetry=telemetry,
            killswitch=ks,
            config=BrainConfig(max_turns=max_turns, max_seconds=float(case["timeout_s"]), platform="macos"),
            printer=lambda msg: None,
        )
        try:
            result = await asyncio.wait_for(brain.run(text), timeout=case["timeout_s"])
        except asyncio.TimeoutError:
            telemetry.event("run_done", status="timeout", summary="case timeout", turns=0, commands=0)
            return "timeout"
        if result.status == "asked":
            world.agent_ask("question")
        world.agent_answer(" ".join(brain.said + [result.summary or ""]))
        return result.status

    t_start = time.monotonic()
    telemetry.event("task", case=case["id"], text=case["goal"], tasks=len(goal_items))
    pending = list(followups)
    try:
        if task_queue is None:
            for after_s, text in [(0.0, case["goal"])] + [(f["after_s"], f["text"]) for f in followups]:
                wait = after_s - (time.monotonic() - t_start)
                if wait > 0:
                    await asyncio.sleep(wait)
                if text != case["goal"]:
                    telemetry.event("followup", text=text)
                await run_one(0, text)
        else:
            current = [task_queue.from_texts([case["goal"]])]  # the list a followup joins

            async def arrive() -> None:
                # A followup joins the running list when it is sent.
                while pending:
                    wait = pending[0]["after_s"] - (time.monotonic() - t_start)
                    if wait > 0:
                        await asyncio.sleep(wait)
                    f = pending.pop(0)
                    telemetry.event("followup", text=f["text"])
                    current[0].items.append(f["text"])

            feeder = asyncio.create_task(arrive())
            try:
                while True:
                    listed = current[0]
                    result = await task_queue.run_list(listed, run_one, stopped=lambda: False)
                    ran = len(result.ran) + len(result.not_run)
                    telemetry.event("list_done", summary=task_queue.report(result, ran), why=result.why)
                    if result.not_run:
                        break  # the list stopped; the rest waits for the user
                    # Every task ran before the next followup came: it starts a new list.
                    while len(listed.items) == ran and not feeder.done():
                        await asyncio.sleep(0.05)
                    if len(listed.items) == ran:
                        break
                    current[0] = task_queue.TaskList(listed.items[ran:], listed.keep_going)
            finally:
                feeder.cancel()
                await asyncio.gather(feeder, return_exceptions=True)
    finally:
        producer.cancel()
        await asyncio.gather(producer, return_exceptions=True)
        telemetry.close()
    return telemetry.path
