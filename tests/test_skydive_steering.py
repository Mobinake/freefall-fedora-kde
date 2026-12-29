"""Tests for mid-flight steering (S2) and Linux native open wiring (S3)."""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from jsonschema import Draft202012Validator

import brain_host
from freefall.brain.loop import STOPPED_BEFORE_SEND
from freefall.brain.prompt import build_context, system_prompt
from freefall.clock import ActionTiming
from freefall.commands import parse_line
from freefall.config import Config
from freefall.decide.fake import FakeDecider
from freefall.providers.fake import FakeProvider
from freefall.server.session import Session
from freefall.types import Frame
from test_brain import make

SPEC_PATH = Path(__file__).resolve().parents[1] / "protocol" / "freefall-protocol.v1.json"
SPEC = json.loads(SPEC_PATH.read_text(encoding="utf-8"))
VALIDATOR = Draft202012Validator(SPEC)


def _screen_moves(brain):
    """Every action changes the screen: a new changed frame arrives after it."""
    run = brain.executor.execute

    async def execute(cmd, frame):
        res = await run(cmd, frame)
        newest = brain.ring.newest()
        brain.ring.push(
            Frame(
                b"\xff\xd8moved" + bytes([brain.ring.seq]),
                newest.width,
                newest.height,
                newest.t,
                display=newest.display,
            )
        )
        return res

    brain.executor.execute = execute


def _schema_errors(env: dict) -> list[str]:
    return [f"{'/'.join(map(str, e.absolute_path))}: {e.message}" for e in VALIDATOR.iter_errors(env)]


# ------------------------------------------------------------------ Protocol


def test_protocol_declares_open_capability_and_steer_events():
    assert "open" in SPEC["x-capabilities"]
    assert not _schema_errors({"type": "input.steer", "data": {"text": "switch to Brave"}})
    assert not _schema_errors({"type": "input.steer", "data": {"text": "use dark mode", "spoken": True}})
    assert _schema_errors({"type": "input.steer", "data": {"text": ""}})
    assert _schema_errors({"type": "input.steer", "data": {}})
    assert not _schema_errors({"type": "input.text.append", "data": {"text": "pivot now", "steer": True}})
    assert not _schema_errors(
        {
            "type": "task.steered",
            "id": "evt_1",
            "session": "s_1",
            "ts": 1.0,
            "data": {"text": "Salgo de Madrid, perdona", "title": "Salgo de Madrid, perdona"},
        }
    )
    assert not _schema_errors(
        {
            "type": "task.steered",
            "id": "evt_2",
            "session": "s_1",
            "ts": 1.1,
            "data": {"text": "add four units"},
        }
    )


# ------------------------------------------------------------------ Brain.steer


def test_brain_steer_ignores_blank_and_truncates_title():
    brain, _, _, _ = make(['done "ok"\n'])
    assert brain.steer("   \n\t ") == ""
    assert brain._steer_updates == []
    assert not brain._steer_event.is_set()

    long_text = "Por favor cambia la salida a Madrid Atocha y compra cuatro billetes de ida y vuelta para mañana"
    title = brain.steer(f"  {long_text}  ")
    assert 0 < len(title) <= 64
    assert brain._steer_updates == [long_text]
    assert brain._steer_event.is_set()
    assert brain.transcript[-1] == long_text


def test_build_context_highlights_live_user_updates():
    frame = Frame(jpeg=b"img", width=800, height=600, t=1.0)
    ctx = build_context(
        task="Search trains to Seville",
        frame=frame,
        turn=2,
        max_turns=10,
        held="none",
        confirmed=["click 100 100 (ok)"],
        feedback=[],
        steer_updates=["Salgo de Madrid, perdona", "mete cuatro unidades"],
    )
    assert "Task: Search trains to Seville" in ctx
    assert "LIVE USER UPDATE" in ctx
    assert "Salgo de Madrid, perdona" in ctx
    assert "mete cuatro unidades" in ctx


def test_steer_wakes_settle_immediately_without_no_change_feedback():
    brain, _, _, _ = make(
        ["click 100 100\n", 'done "ok"\n'],
        decider=FakeDecider({"risk": 0, "step_done": 0.1}),
        dry_run=False,
        app_response_timeout_s=2.0,
    )
    brain._last_dispatch_t = brain.clock.now()

    async def go():
        async def fire_steer():
            await asyncio.sleep(0.05)
            brain.steer("actually go to Claude Code")

        t0 = time.monotonic()
        task = asyncio.create_task(fire_steer())
        no_change = await brain._settle()
        elapsed = time.monotonic() - t0
        await task
        return no_change, elapsed

    no_change, elapsed = asyncio.run(go())
    assert elapsed < 0.5, f"_settle did not wake promptly on steer: {elapsed:.2f}s"
    assert no_change is False
    assert not any("No visible screen change" in fb for fb in brain.feedback)


def test_steer_extends_turn_budget_when_near_cap_with_bound():
    brain, _, _, _ = make(['done "ok"\n'], max_turns=6)
    brain._turn_no = 3  # within 4 turns of 6
    brain.steer("first correction")
    assert brain._effective_max_turns == 12
    # Repeated steers cap at 40 turns.
    for i in range(12):
        brain._turn_no = brain._effective_max_turns - 1
        brain.steer(f"correction {i}")
    assert brain._effective_max_turns == 40


def test_brain_run_delivers_live_steer_on_next_turn_and_consumes_event():
    brain, provider, _, _ = make(
        ["click 50 50\n", 'say "Pivoting to Brave"\ndone "switched"\n'],
        decider=FakeDecider({"risk": 0, "step_done": 0.9}),
        dry_run=False,
        max_turns=4,
        app_response_timeout_s=1.0,
        early_done_threshold=None,
    )
    original_settle = brain._settle

    async def steer_during_first_settle():
        if brain._turn_no == 1:
            brain.steer("ya vale, vete a Brave")
        return await original_settle()

    brain._settle = steer_during_first_settle
    result = asyncio.run(brain.run("Open Telegram"))
    assert result.status == "done"
    assert len(provider.calls) == 2
    second_ctx = provider.calls[1]["messages"][1].content
    assert "LIVE USER UPDATE" in second_ctx
    assert "ya vale, vete a Brave" in second_ctx
    assert "Task: Open Telegram" in second_ctx
    assert not brain._steer_event.is_set()


# ------------------------------------------------------------------ Session steering


def _session(capabilities: list[str] | None = None, mode: str = "drive") -> Session:
    s = Session(Config(provider="fake", decider="fake"))
    s.local = False
    s.mode, s.consent, s.modes = mode, True, {"dry-run", "background", "drive", "guide"}
    s.platform = "linux"
    s.capabilities = set(capabilities or [])
    s.ring.push(Frame(b"test", 80, 60, 0))
    return s


def test_session_input_steer_updates_active_brain_without_cancelling(monkeypatch):
    brain_host.as_brain_host(monkeypatch, "linux")

    async def run():
        s = _session(["open"])
        emitted: list[tuple[str, dict]] = []

        async def emit(kind, **data):
            emitted.append((kind, data))

        s.emit = emit
        brain = s.brain(model=FakeProvider(script='done "ok"\n'))
        s._active_brain = brain
        gate = asyncio.Event()

        async def running():
            await gate.wait()

        s.job = asyncio.create_task(running())
        try:
            await s.receive(
                json.dumps({"type": "input.steer", "data": {"text": "mete cuatro unidades", "spoken": True}})
            )
            assert not s.job.done(), "steering must not cancel active job"
            assert brain._steer_updates == ["mete cuatro unidades"]
            assert s.transcript[-1] == "mete cuatro unidades"
            steered = [d for k, d in emitted if k == "task.steered"]
            assert len(steered) == 1
            assert steered[0]["text"] == "mete cuatro unidades"
            assert steered[0]["title"]
        finally:
            gate.set()
            await asyncio.gather(s.job, return_exceptions=True)
            await s.close()

    asyncio.run(run())


def test_session_input_steer_stop_word_cancels_active_job(monkeypatch):
    brain_host.as_brain_host(monkeypatch, "linux")

    async def run():
        s = _session(["open"])
        brain = s.brain(model=FakeProvider(script='done "ok"\n'))
        s._active_brain = brain
        stopped_calls = 0

        async def fake_stop(*args, **kwargs):
            nonlocal stopped_calls
            stopped_calls += 1

        s.stop = fake_stop
        gate = asyncio.Event()

        async def running():
            await gate.wait()

        s.job = asyncio.create_task(running())
        try:
            await s.receive(json.dumps({"type": "input.steer", "data": {"text": "para", "spoken": True}}))
            assert stopped_calls == 1
            assert brain._steer_updates == []
        finally:
            gate.set()
            await asyncio.gather(s.job, return_exceptions=True)
            await s.close()

    asyncio.run(run())


def test_session_input_steer_when_idle_starts_new_task():
    async def run():
        s = _session(["open"])
        started: list[tuple[str, bool]] = []

        async def fake_start(text, user=False, **kw):
            started.append((text, user))
            return {"task_id": 1}

        s.start = fake_start
        try:
            await s.receive(json.dumps({"type": "input.steer", "data": {"text": "abre Brave"}}))
            assert started == [("abre Brave", True)]
            await s.receive(json.dumps({"type": "input.text.append", "data": {"text": "abre Telegram", "steer": True}}))
            assert started[-1] == ("abre Telegram", True)
        finally:
            await s.close()

    asyncio.run(run())


def test_session_input_text_append_steer_rejects_replay():
    async def run():
        s = _session(["open"])
        try:
            with pytest.raises(ValueError, match="steer"):
                await s.receive(
                    json.dumps({"type": "input.text.append", "data": {"text": "x", "steer": True, "replay": True}})
                )
        finally:
            await s.close()

    asyncio.run(run())


# ------------------------------------------------------------------ Linux open prompt wiring (S3)


def test_linux_prompt_includes_open_when_capability_advertised():
    p = system_prompt(platform="linux", app_client=True, can_open=True)
    assert 'open "Telegram"' in p
    assert 'open "Brave"' in p
    assert 'open "https://renfe.es"' in p
    assert 'open "https://example.com"' in p
    for shortcut in ("ctrl+l", "ctrl+t", "ctrl+w", "ctrl+c", "ctrl+v", "ctrl+z", "alt+tab"):
        assert shortcut in p, shortcut
    for mac in ("cmd+l", "cmd+t", "cmd+space", "cmd+tab", "macOS"):
        assert mac not in p, mac


def test_linux_prompt_omits_open_without_capability():
    p = system_prompt(platform="linux", app_client=True, can_open=False)
    assert 'open "Telegram"' not in p


def test_macos_prompt_unchanged_with_app_client():
    mac = system_prompt(platform="macos", app_client=True, can_open=False)
    assert 'open "Safari"' in mac
    assert 'open "https://example.com"' in mac
    assert 'open "Telegram"' not in mac


def test_session_wires_open_capability_to_brain(monkeypatch):
    brain_host.as_brain_host(monkeypatch, "linux")

    async def run():
        with_open = _session(["open"])
        without_open = _session(["ax.elements"])
        explicit = Session(Config(provider="fake", decider="fake", max_turns=7))
        explicit.local = False
        explicit.mode, explicit.consent, explicit.modes = "drive", True, {"dry-run", "background", "drive"}
        explicit.platform = "linux"
        explicit.capabilities = {"open"}
        explicit.ring.push(Frame(b"test", 80, 60, 0))
        try:
            b_open = with_open.brain(model=FakeProvider(script='done "ok"\n'))
            b_without = without_open.brain(model=FakeProvider(script='done "ok"\n'))
            b_explicit = explicit.brain(model=FakeProvider(script='done "ok"\n'))
            assert b_open.cfg.can_open is True
            assert b_open.cfg.max_turns == 24
            assert b_open.cfg.max_seconds >= 300.0
            assert b_without.cfg.can_open is False
            assert b_without.cfg.max_turns == 10
            assert b_explicit.cfg.max_turns == 7
        finally:
            await with_open.close()
            await without_open.close()
            await explicit.close()

    asyncio.run(run())


def test_session_steer_immediately_after_start_no_busy_race(monkeypatch):
    brain_host.as_brain_host(monkeypatch, "linux")

    async def run():
        s = _session(["open"])
        s.mode = "dry-run"
        s.cfg.provider = "fake:demo"
        emitted: list[tuple[str, dict]] = []

        async def capture_emit(kind, **data):
            emitted.append((kind, data))

        s.emit = capture_emit
        gate = asyncio.Event()

        async def slow_plan(b, t, routine=None):
            try:
                await gate.wait()
            finally:
                if s._active_brain is b:
                    s._active_brain = None

        s.plan = slow_plan
        try:
            await s.start("search trains to Valencia", user=True)
            # Immediate steer before slow_plan even runs its first await
            res = await s.steer("Salgo de Madrid, perdona", spoken=True)
            assert res is not None and res["text"] == "Salgo de Madrid, perdona"
            assert any(k == "task.steered" and d.get("text") == "Salgo de Madrid, perdona" for k, d in emitted)
            assert s._active_brain is not None
            assert s._active_brain._steer_updates == ["Salgo de Madrid, perdona"]
        finally:
            gate.set()
            if s.job is not None:
                await asyncio.gather(s.job, return_exceptions=True)
            await s.close()

    asyncio.run(run())


def test_session_steer_during_instant_job_waits_without_busy_error():
    async def run():
        s = _session(["open"])
        started: list[str] = []

        async def fake_instant_job():
            await asyncio.sleep(0.02)

        async def fake_heard(text, **kw):
            started.append(text)
            return {"task_id": 2}

        s._active_brain = None
        s.job = asyncio.create_task(fake_instant_job())
        s.heard = fake_heard
        try:
            res = await s.steer("abre renfe.es", spoken=True)
            assert res == {"task_id": 2}
            assert started == ["abre renfe.es"]
        finally:
            if s.job is not None:
                await asyncio.gather(s.job, return_exceptions=True)
            await s.close()

    asyncio.run(run())


# ------------------------------------------------------------------ Mid-flight steer interruption & epoch tests


def test_mid_turn_brain_steer_interrupts_and_clears_stale_state():
    brain, _, _, _ = make(['done "ok"\n'])
    frame = brain.ring.newest()
    brain._in_turn = True
    brain.extra_images = [SimpleNamespace(label="crop")]
    brain._inspect_source = frame
    brain._retry_zoom = (frame, list(brain.extra_images))
    brain._last_mutating_cmd = parse_line("click 300 155")

    brain.steer("no, click the other button")

    assert brain.interrupted.is_set()
    assert "steer" in brain._interrupted_reasons()
    assert brain.extra_images == []
    assert brain._inspect_source is None
    assert brain._retry_zoom is None
    assert brain._steered_avoid_action == "click 300 155"


def test_steer_avoid_blocks_repeat_without_killswitch_preserves_on_zero_cmd_retry_and_clears_on_pivot(monkeypatch):
    from freefall.providers.base import ProviderError

    brain_host.as_brain_host(monkeypatch, "linux")

    async def run():
        s = _session(["open"])
        s.ring.push(Frame(b"test800", 800, 600, 1))
        s.cfg.provider = "fake:demo"
        s.cfg.early_done_threshold = None
        s.cfg.app_response_timeout_s = 0.01
        sent_lines: list[str] = []

        async def fake_request(key, kind, timeout, *, cmds):
            sent_lines.append(cmds[0]["line"])
            return {"ok": True}

        s.request = fake_request

        class ScriptedProvider(FakeProvider):
            def __init__(self):
                super().__init__(script='done "ok"\n')
                self.turn_calls = 0

            async def stream(self, messages, tools=None, **kw):
                self.turn_calls += 1
                self.calls.append({"messages": messages})
                if self.turn_calls == 1:
                    reply = "click 300 155\n"
                elif self.turn_calls == 2:
                    raise ProviderError("HTTP 503 from fake", status=503, retry_after=0.01)
                elif self.turn_calls == 3:
                    # Tries the steered-away click (with jitter) then pivots.
                    reply = "click 302 157\nclick 500 400\n"
                else:
                    reply = 'done "pivoted"\n'
                for ch in reply:
                    yield ch

        provider = ScriptedProvider()
        brain = s.brain(model=provider)
        brain.decider = FakeDecider({"risk": 0, "step_done": 0.9})
        _screen_moves(brain)
        brain.cfg.whole_screen = False
        avoid_during_retry: list[str | None] = []

        async def no_sleep(_wait_s):
            avoid_during_retry.append(brain._steered_avoid_action)

        brain._blip_sleep = no_sleep
        orig_settle = brain._settle

        async def settle_and_steer():
            if brain._turn_no == 1:
                brain.steer("not that chat, click 500 400")
            return await orig_settle()

        brain._settle = settle_and_steer
        try:
            result = await brain.run("open the chat")
            assert result.status == "done"
            assert not brain.killswitch.stopped
            assert avoid_during_retry == ["click 300 155"]
            assert brain._steered_avoid_action is None
            assert sent_lines == ["click 300 155", "click 500 400"]
            assert "steered you away" in provider.calls[3]["messages"][1].content
        finally:
            await s.close()

    asyncio.run(run())


def test_steer_epoch_mismatch_drops_queued_commands_in_brain_and_session_brain(monkeypatch):
    brain_host.as_brain_host(monkeypatch, "linux")

    async def run():
        # 1. Brain._dispatch()
        brain, _, backend, _ = make(['done "ok"\n'])
        frame = brain.ring.newest()
        brain._in_turn = True
        brain._turn_steer_epoch = 0
        brain._steer_epoch = 1
        t1 = ActionTiming(1, 0, "click 100 100")
        await brain._dispatch(parse_line("click 100 100"), t1, frame)
        assert t1.extra.get("skipped") == "interrupted"
        assert backend.posted == []

        # 2. SessionBrain._dispatch() drops before _start_cmd() allocates cmd_id or emits safety.started
        s = _session(["open"])
        emitted: list[tuple[str, dict]] = []

        async def capture_emit(kind, **data):
            emitted.append((kind, data))

        s.emit = capture_emit
        sb = s.brain(model=FakeProvider(script='done "ok"\n'))
        sb._in_turn = True
        sb._turn_steer_epoch = 0
        sb._steer_epoch = 1
        t2 = ActionTiming(1, 0, "click 100 100")
        try:
            await sb._dispatch(parse_line("click 100 100"), t2, frame)
            assert t2.extra.get("skipped") == "interrupted"
            assert s.serial == 0
            assert not any(k == "computer.safety.started" for k, _ in emitted)
        finally:
            await s.close()

    asyncio.run(run())


def test_brain_run_skips_early_done_when_steer_is_pending():
    brain, provider, _, _ = make(
        ["click 10 10\n", 'done "ok"\n'],
        decider=FakeDecider({"risk": 0, "step_done": 0.9}),
        dry_run=False,
        max_turns=4,
        app_response_timeout_s=0.01,
        early_done_threshold=0.85,
    )
    early_calls = 0

    async def spy_early_done():
        nonlocal early_calls
        early_calls += 1
        return 0.1

    brain._early_done = spy_early_done
    orig_settle = brain._settle

    async def steer_on_first_settle():
        if brain._turn_no == 1:
            brain.steer("pivot before next turn")
        return await orig_settle()

    brain._settle = steer_on_first_settle
    result = asyncio.run(brain.run("do task"))
    assert result.status == "done"
    assert early_calls == 0


def test_brain_run_races_early_done_against_steer_and_cancels_pre_steer_turn():
    brain, provider, backend, _ = make(
        ["click 10 10\n", "click 99 99\n", 'done "pivoted"\n'],
        decider=FakeDecider({"risk": 0, "step_done": 0.9}),
        dry_run=False,
        max_turns=4,
        app_response_timeout_s=0.01,
        early_done_threshold=0.85,
    )
    early_cancelled = False
    stale_zoom = SimpleNamespace(label="stale zoom")

    async def slow_early_done():
        nonlocal early_cancelled
        brain.extra_images = [stale_zoom]
        try:
            await asyncio.sleep(5.0)
            return 0.1
        except asyncio.CancelledError:
            early_cancelled = True
            raise

    _screen_moves(brain)
    brain._early_done = slow_early_done

    async def run():
        async def fire_steer():
            for _ in range(100):
                if brain._hold is not None:
                    break
                await asyncio.sleep(0.01)
            assert brain._hold is not None
            brain.steer("stop old turn and pivot")

        steer_task = asyncio.create_task(fire_steer())
        try:
            return await brain.run("do task")
        finally:
            await asyncio.gather(steer_task, return_exceptions=True)

    result = asyncio.run(run())
    assert result.status == "done"
    assert early_cancelled is True
    assert stale_zoom not in brain.extra_images
    ran_cmds = [t.command for t in result.timings]
    assert "click 99 99" not in ran_cmds
    assert ran_cmds == ["click 10 10", 'done "pivoted"']


@pytest.mark.parametrize("after_lines", [["click 10 10"], ["done"]])
def test_wait_line_aborts_immediately_on_steer_both_paths(after_lines):
    brain, _, _, _ = make(['done "ok"\n'], dry_run=False)
    frame = brain.ring.newest()
    cmd = parse_line("wait 5000")
    brain._lines_after = lambda: [SimpleNamespace(verb=v) for v in after_lines]

    async def run():
        async def fire_steer():
            await asyncio.sleep(0.03)
            brain.steer("abort wait now")

        task = asyncio.create_task(fire_steer())
        t0 = time.monotonic()
        res = await brain._wait_line(
            cmd,
            frame,
            SimpleNamespace(action="allow", reason="ok", risk=0.0, backend="local", fast=False, confirmed=False),
        )
        elapsed = time.monotonic() - t0
        await task
        return res, elapsed

    res, elapsed = asyncio.run(run())
    assert elapsed < 0.5
    assert res.error == STOPPED_BEFORE_SEND
    assert not brain.killswitch.stopped


@pytest.mark.parametrize("hook_name", ["_settle", "_verify_done"])
def test_done_turn_rechecks_steer_after_settle_and_verify_done(hook_name):
    brain, provider, _, _ = make(
        ['done "first"\n', 'done "after steer"\n'],
        decider=FakeDecider({"risk": 0, "step_done": 0.9}),
        dry_run=False,
        max_turns=4,
        app_response_timeout_s=0.01,
        early_done_threshold=None,
    )
    orig = getattr(brain, hook_name)
    steered_once = False

    async def hook(*args, **kwargs):
        nonlocal steered_once
        out = await orig(*args, **kwargs)
        if not steered_once:
            steered_once = True
            brain.steer("also check destination")
        return out

    setattr(brain, hook_name, hook)
    result = asyncio.run(brain.run("check trains"))
    assert result.status == "done"
    assert result.summary == "after steer"
    assert len(provider.calls) == 2
    assert "also check destination" in provider.calls[1]["messages"][1].content


def test_build_context_elevates_latest_steer_update_first():
    frame = Frame(jpeg=b"img", width=800, height=600, t=1.0)
    ctx = build_context(
        task="Search trains",
        frame=frame,
        turn=3,
        max_turns=10,
        held="none",
        confirmed=[],
        feedback=[],
        steer_updates=["old steer 1", "old steer 2", "newest priority steer"],
    )
    latest_marker = "LIVE USER UPDATE — LATEST PRIORITY STEER"
    earlier_marker = "Earlier live updates: old steer 1 | old steer 2"
    assert latest_marker in ctx
    assert "newest priority steer" in ctx
    assert earlier_marker in ctx
    assert ctx.index(latest_marker) < ctx.index("newest priority steer") < ctx.index(earlier_marker)


def test_steer_skipped_plus_done_in_same_reply_does_not_finish(monkeypatch):
    # 1. Base Brain: steer_skipped + done on turn 2 must NOT return status="done"
    brain, _, backend, _ = make(
        ["click 300 155\n", 'click 300 155\ndone "entered chat"\n', 'click 500 400\ndone "pivoted"\n'],
        dry_run=False,
        max_turns=4,
    )
    brain.cfg.early_done_threshold = None
    sent_lines: list[str] = []
    orig_exec = brain.executor.execute

    async def record_exec(cmd, frame):
        sent_lines.append(cmd.as_written)
        res = await orig_exec(cmd, frame)
        if cmd.as_written == "click 500 400":
            brain.ring.push(Frame(b"pivoted", 800, 600, brain.clock.now(), changed=True))
        return res

    brain.executor.execute = record_exec
    orig_settle = brain._settle

    async def settle_and_steer():
        if brain._turn_no == 1:
            brain.steer("not that chat, click 500 400")
        return await orig_settle()

    brain._settle = settle_and_steer
    result = asyncio.run(brain.run("open the chat"))
    assert result.status == "done"
    assert result.summary == "pivoted"
    assert result.turns == 3
    assert sent_lines == ["click 300 155", "click 500 400", 'done "pivoted"']

    # 2. SessionBrain._dispatch clears _done_summary when steer_skipped is set
    brain_host.as_brain_host(monkeypatch, "linux")

    async def run_session_brain():
        s = _session(["open"])
        s.ring.push(Frame(b"test800", 800, 600, 1))
        sb = s.brain(model=FakeProvider(script='done "ok"\n'))
        sb.task = "open the chat"
        sb._steered_avoid_action = "click 300 155"
        sb._done_summary = "stale done"
        frame = s.ring.newest()
        t_click = ActionTiming(2, 1, "click 300 155")
        t_done = ActionTiming(2, 2, 'done "entered chat"')
        try:
            await sb._dispatch(parse_line("click 300 155"), t_click, frame)
            assert t_click.extra.get("steer_skipped") is True
            assert sb._done_summary is None
            await sb._dispatch(parse_line('done "entered chat"'), t_done, frame)
            assert t_done.extra.get("steer_skipped") is True
            assert sb._done_summary is None
        finally:
            await s.close()

    asyncio.run(run_session_brain())


def test_steer_avoid_survives_skipped_only_and_wait_only_turns():
    # Turn 1 clicks 300 155; steer arrives; Turn 2 is wait-only; Turn 3 is skipped-only click 300 155;
    # Turn 4 retries click 302 157 (MUST still be skipped!) then pivots to click 500 400.
    brain, _, _, _ = make(
        [
            "click 300 155\n",
            "wait 10\n",
            "click 300 155\n",
            "click 302 157\nclick 500 400\n",
            'done "ok"\n',
        ],
        dry_run=False,
        max_turns=6,
    )
    brain.cfg.early_done_threshold = None
    sent_lines: list[str] = []
    orig_exec = brain.executor.execute

    async def record_exec(cmd, frame):
        sent_lines.append(cmd.as_written)
        return await orig_exec(cmd, frame)

    brain.executor.execute = record_exec
    _screen_moves(brain)
    seen_epochs: list[tuple[int, int]] = []
    orig_settle = brain._settle

    async def settle_and_steer():
        if brain._turn_no == 1:
            brain.steer("wrong chat, click 500 400")
        return await orig_settle()

    brain._settle = settle_and_steer
    orig_run_turn = brain._run_turn

    async def spy_run_turn(turn):
        seen_epochs.append((brain._steer_epoch, brain._turn_steer_epoch))
        return await orig_run_turn(turn)

    brain._run_turn = spy_run_turn
    result = asyncio.run(brain.run("open the chat"))
    assert result.status == "done"
    assert sent_lines == ["click 300 155", "wait 10", "click 500 400", 'done "ok"']
    assert all(a == b for a, b in seen_epochs)
    assert brain._steered_avoid_action is None


def test_steer_does_not_block_click_after_non_click_mutating_action():
    brain, _, _, _ = make(
        [
            "click 300 155\n",
            "scroll 500 500 0 200\n",
            "click 300 155\n",
            'done "ok"\n',
        ],
        dry_run=False,
        max_turns=5,
    )
    brain.cfg.early_done_threshold = None
    sent_lines: list[str] = []
    orig_exec = brain.executor.execute

    async def record_exec(cmd, frame):
        sent_lines.append(cmd.as_written)
        return await orig_exec(cmd, frame)

    brain.executor.execute = record_exec
    _screen_moves(brain)
    orig_settle = brain._settle

    async def settle_and_steer():
        if brain._turn_no == 2:
            brain.steer("now click the top item at 300 155")
        return await orig_settle()

    brain._settle = settle_and_steer
    result = asyncio.run(brain.run("scroll then click top item"))
    assert result.status == "done"
    assert sent_lines == [
        "click 300 155",
        "scroll 500 500 0 200",
        "click 300 155",
        'done "ok"',
    ]


def test_steer_avoid_el_press_handles_reused_element_ids():
    from freefall.elements import ElementTable
    from freefall.act.executor import ExecResult

    brain, _, _, _ = make(['done "ok"\n'], dry_run=False)
    brain.task = "pick a contact"
    sent_els: list[tuple[str | None, int]] = []

    async def fake_exec(cmd, frame):
        sent_els.append((cmd.args.get("table"), cmd.args.get("el")))
        return ExecResult(cmd)

    brain.executor.execute = fake_exec
    frame = brain.ring.newest()
    t1 = ElementTable(
        table="t1",
        frame_seq=1,
        width=800,
        height=600,
        elements={5: {"role": "button", "title": "Alice", "x": 280, "y": 140, "w": 40, "h": 30}},
    )
    t2_same = ElementTable(
        table="t2",
        frame_seq=2,
        width=800,
        height=600,
        elements={5: {"role": "button", "title": "Alice", "x": 282, "y": 141, "w": 40, "h": 30}},
    )
    t2_diff = ElementTable(
        table="t2",
        frame_seq=2,
        width=800,
        height=600,
        elements={5: {"role": "button", "title": "Bob", "x": 280, "y": 140, "w": 40, "h": 30}},
    )

    async def run():
        cmd_t1_alice = parse_line("press #5", elements=t1)
        cmd_t2_alice = parse_line("press #5", elements=t2_same)
        cmd_t2_bob = parse_line("press #5", elements=t2_diff)

        await brain._dispatch(cmd_t1_alice, ActionTiming(1, 1, "press #5"), frame)
        brain.steer("not Alice")
        assert brain._steered_avoid_action == "press #5"

        # Same table t1 #5 -> blocked
        tim1 = ActionTiming(2, 1, "press #5")
        await brain._dispatch(cmd_t1_alice, tim1, frame)
        assert tim1.extra.get("steer_skipped") is True

        # New table t2 #5 still Alice near same center -> blocked
        tim2 = ActionTiming(2, 2, "press #5")
        await brain._dispatch(cmd_t2_alice, tim2, frame)
        assert tim2.extra.get("steer_skipped") is True

        # New table t2 #5 now Bob -> allowed and clears avoid state
        tim3 = ActionTiming(2, 3, "press #5")
        await brain._dispatch(cmd_t2_bob, tim3, frame)
        assert tim3.extra.get("steer_skipped") is None
        assert brain._steered_avoid_action is None
        assert sent_els == [("t1", 5), ("t2", 5)]

        # Unnamed buttons reusing #5 across different tables must NOT collide
        t1_unnamed = ElementTable(
            table="t1",
            frame_seq=3,
            width=800,
            height=600,
            elements={5: {"role": "button", "x": 280, "y": 140, "w": 40, "h": 30}},
        )
        t2_unnamed = ElementTable(
            table="t2",
            frame_seq=4,
            width=800,
            height=600,
            elements={5: {"role": "button", "x": 280, "y": 140, "w": 40, "h": 30}},
        )
        await brain._dispatch(parse_line("press #5", elements=t1_unnamed), ActionTiming(3, 1, "press #5"), frame)
        brain.steer("not this unnamed row")
        tim4 = ActionTiming(4, 1, "press #5")
        await brain._dispatch(parse_line("press #5", elements=t2_unnamed), tim4, frame)
        assert tim4.extra.get("steer_skipped") is None
        assert brain._steered_avoid_action is None

        # Missing element dict: same table blocks, different table allows (no blind string match)
        c_no_el_t1 = parse_line("press #5", elements=t1_unnamed)
        c_no_el_t1.args["element"] = None
        c_no_el_t2 = parse_line("press #5", elements=t2_unnamed)
        c_no_el_t2.args["element"] = None
        await brain._dispatch(c_no_el_t1, ActionTiming(5, 1, "press #5"), frame)
        brain.steer("not this row")
        tim5 = ActionTiming(6, 1, "press #5")
        await brain._dispatch(c_no_el_t1, tim5, frame)
        assert tim5.extra.get("steer_skipped") is True
        tim6 = ActionTiming(6, 2, "press #5")
        await brain._dispatch(c_no_el_t2, tim6, frame)
        assert tim6.extra.get("steer_skipped") is None
        assert brain._steered_avoid_action is None

        # Float coords match across tables within jitter; bool coords do not match as ints
        t1_float = ElementTable(
            table="t1",
            frame_seq=5,
            width=800,
            height=600,
            elements={5: {"role": "button", "title": "Save", "x": 280.5, "y": 140.5, "w": 40.0, "h": 30.0}},
        )
        t2_float_near = ElementTable(
            table="t2",
            frame_seq=6,
            width=800,
            height=600,
            elements={5: {"role": "button", "title": "Save", "x": 282.0, "y": 141.0, "w": 40.0, "h": 30.0}},
        )
        await brain._dispatch(parse_line("press #5", elements=t1_float), ActionTiming(7, 1, "press #5"), frame)
        brain.steer("not Save")
        tim7 = ActionTiming(8, 1, "press #5")
        await brain._dispatch(parse_line("press #5", elements=t2_float_near), tim7, frame)
        assert tim7.extra.get("steer_skipped") is True

    asyncio.run(run())


def test_steer_skipped_plus_type_plus_done_does_not_finish():
    brain, _, _, _ = make(
        [
            "click 300 155\n",
            'click 300 155\ntype "hi"\ndone "entered chat"\n',
            'done "verified"\n',
        ],
        dry_run=False,
        max_turns=4,
    )
    brain.cfg.early_done_threshold = None
    orig_settle = brain._settle

    async def settle_and_steer():
        if brain._turn_no == 1:
            brain.steer("wrong chat, click 500 400")
        return await orig_settle()

    brain._settle = settle_and_steer
    result = asyncio.run(brain.run("open the chat"))
    assert result.status == "done"
    assert result.turns == 3
    assert result.summary == "verified"


def test_steer_after_scroll_no_ack_does_not_reuse_stale_click():
    from freefall.act.executor import ExecResult
    from freefall.brain.loop import NO_ACKNOWLEDGEMENT

    async def run():
        brain, _, _, _ = make(['done "ok"\n'], dry_run=False)
        brain.task = "scroll then click"
        frame = brain.ring.newest()

        async def fake_exec(cmd, fr):
            if cmd.verb == "scroll":
                return ExecResult(cmd, error=NO_ACKNOWLEDGEMENT)
            return ExecResult(cmd)

        brain.executor.execute = fake_exec
        await brain._dispatch(parse_line("click 300 155"), ActionTiming(1, 1, "click 300 155"), frame)
        await brain._dispatch(parse_line("scroll 500 500 0 200"), ActionTiming(2, 1, "scroll 500 500 0 200"), frame)
        brain.steer("now click top item at 300 155")
        assert brain._last_click_cmd is None
        assert brain._steered_avoid_action is None

    asyncio.run(run())
