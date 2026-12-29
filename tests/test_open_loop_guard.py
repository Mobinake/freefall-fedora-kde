"""Tests for duplicate-open loop prevention and Rust observed payload alignment (T1/S1)."""

from __future__ import annotations

import asyncio
from unittest.mock import patch

import pytest

import brain_host
from freefall.brain.loop import Brain, BrainConfig
from freefall.brain.prompt import system_prompt
from freefall.capture.ring import FrameRing
from freefall.clock import SessionClock
from freefall.act.executor import ExecResult
from freefall.commands import parse_line
from freefall.config import Config
from freefall.decide.fake import FakeDecider
from freefall.providers.fake import FakeProvider
from freefall.safety.gate import SafetyGate
from freefall.safety.killswitch import KillSwitch
from freefall.server.session import Session
from freefall.types import DisplayGeometry, Frame
from test_brain import _clicks, _live, _screen_moves_after_each_action

DISPLAY = DisplayGeometry(1, 0, 0, 1280, 720, 1.0)


class _OpenExecutor:
    """Executor stub that records executed `open` and mutating commands."""

    def __init__(
        self, clock: SessionClock, killswitch: KillSwitch, ring: FrameRing | None = None, *, move: bool = False
    ):
        self.clock = clock
        self.killswitch = killswitch
        self.ring = ring
        self.move = move
        self.calls: list[tuple[str, str]] = []
        self.held = _NoHeld()
        self.live = True

    async def execute(self, cmd, frame=None) -> ExecResult:
        self.calls.append((cmd.verb, cmd.as_written))
        if self.move and self.ring is not None:
            seq = len(self.calls)
            self.ring.push(Frame(f"screen-{seq}".encode(), 1280, 720, self.clock.now(), display=DISPLAY, changed=True))
        if cmd.verb == "open":
            target = cmd.args["text"]
            is_url = target.lower().startswith(("http://", "https://", "mailto:"))
            return ExecResult(
                cmd,
                posted_t=self.clock.now(),
                opened_kind="url" if is_url else "app",
                opened_app=None if is_url else target,
            )
        return ExecResult(cmd, posted_t=self.clock.now())

    def release_all(self):
        return []


class _NoHeld:
    def describe(self) -> str:
        return "none"


def _drive_open_brain(
    script,
    monkeypatch,
    *,
    move: bool = True,
    max_turns: int = 10,
    decider=None,
    frontmost=None,
    background: bool = False,
    dry_run: bool = False,
):
    brain_host.as_brain_host(monkeypatch, "linux")
    clock = SessionClock()
    ring = FrameRing()
    ring.push(Frame(b"screen-0", 1280, 720, clock.now(), display=DISPLAY))
    ks = KillSwitch()
    executor = _OpenExecutor(clock, ks, ring, move=move)
    provider = FakeProvider(script=script, chunk=64, delay_s=0.0)
    decider = decider or FakeDecider({"risk": 0, "step_done": 0.9})
    brain = Brain(
        provider=provider,
        decider=decider,
        ring=ring,
        executor=executor,
        gate=SafetyGate(decider, platform="linux"),
        clock=clock,
        killswitch=ks,
        config=BrainConfig(
            max_turns=max_turns,
            dry_run=dry_run,
            background=background,
            platform="linux",
            can_open=True,
            app_response_timeout_s=0.01,
            early_done_threshold=None,
        ),
        printer=lambda _msg: None,
    )
    if frontmost is not None:
        brain.frontmost_app = frontmost
    return brain, provider, executor


def _opens(executor: _OpenExecutor) -> list[str]:
    return [line for verb, line in executor.calls if verb == "open"]


def test_drive_open_gives_feedback_and_finishes_done_with_one_launch(monkeypatch):
    brain, provider, executor = _drive_open_brain(
        ['open "Brave"\n', 'done "Opened Brave"\n'],
        monkeypatch,
        move=True,
    )
    result = asyncio.run(brain.run("open Brave"))
    assert result.status == "done"
    assert _opens(executor) == ['open "Brave"']
    told = "\n".join(str(m.content) for m in provider.calls[1]["messages"])
    assert "do not call open again" in told.lower()
    assert "done" in told.lower()


def test_repeated_open_with_moving_screen_skips_duplicates_and_stops_stuck(monkeypatch):
    brain, provider, executor = _drive_open_brain(
        'open "Brave"\n',
        monkeypatch,
        move=True,
        max_turns=10,
        decider=FakeDecider({"risk": 0, "step_done": 0.1}),
    )
    result = asyncio.run(brain.run("open Brave"))
    assert result.status == "stuck"
    assert result.turns <= 3
    assert _opens(executor) == ['open "Brave"']
    # Turn 2 received duplicate-open skip feedback telling the model to stop calling open.
    told = "\n".join(str(m.content) for m in provider.calls[2]["messages"])
    assert "skipped" in told.lower()
    assert "open" in told.lower()


def test_repeated_open_recovers_if_model_writes_done_after_skip(monkeypatch):
    brain, _, executor = _drive_open_brain(
        ['open "Brave"\n', 'open "Brave"\n', 'done "Brave is already launching"\n'],
        monkeypatch,
        move=True,
        max_turns=10,
    )
    result = asyncio.run(brain.run("open Brave"))
    assert result.status == "done"
    assert _opens(executor) == ['open "Brave"']


def test_duplicate_open_in_same_turn_runs_only_once(monkeypatch):
    brain, _, executor = _drive_open_brain(
        ['open "Brave"\nopen "brave"\n', 'done "Opened Brave"\n'],
        monkeypatch,
        move=True,
        max_turns=5,
    )
    result = asyncio.run(brain.run("open Brave"))
    assert result.status == "done"
    assert _opens(executor) == ['open "Brave"']


def test_open_url_preserves_case_sensitive_path_and_lowercases_scheme_host(monkeypatch):
    # Distinct path case must both execute; scheme/host case difference must skip duplicate.
    brain1, _, exec1 = _drive_open_brain(
        ['open "https://example.com/Docs"\n', 'open "https://example.com/docs"\n', 'done "Opened both"\n'],
        monkeypatch,
        move=True,
        max_turns=5,
    )
    r1 = asyncio.run(brain1.run("open both docs pages"))
    assert r1.status == "done"
    assert _opens(exec1) == ['open "https://example.com/Docs"', 'open "https://example.com/docs"']

    brain2, _, exec2 = _drive_open_brain(
        ['open "HTTPS://EXAMPLE.COM/Docs"\n', 'open "https://example.com/Docs"\n', 'done "Already opened"\n'],
        monkeypatch,
        move=True,
        max_turns=5,
    )
    r2 = asyncio.run(brain2.run("open docs page"))
    assert r2.status == "done"
    assert _opens(exec2) == ['open "HTTPS://EXAMPLE.COM/Docs"']


def test_same_turn_app_switch_allows_reopening_first_app(monkeypatch):
    brain, _, executor = _drive_open_brain(
        ['open "Brave"\nopen "Firefox"\nopen "Brave"\n', 'done "Switched back"\n'],
        monkeypatch,
        move=True,
        max_turns=5,
    )
    result = asyncio.run(brain.run("open Brave, Firefox, then Brave"))
    assert result.status == "done"
    assert _opens(executor) == ['open "Brave"', 'open "Firefox"', 'open "Brave"']


def test_live_steer_during_inflight_open_does_not_leave_stale_guard(monkeypatch):
    brain, _, executor = _drive_open_brain(
        ['open "Brave"\n', 'open "Brave"\n', 'done "Opened Brave after steer"\n'],
        monkeypatch,
        move=True,
        max_turns=5,
    )
    orig_execute = executor.execute
    steered = False

    async def execute_with_midflight_steer(cmd, frame=None):
        nonlocal steered
        if cmd.verb == "open" and not steered:
            steered = True
            entered = asyncio.Event()
            release = asyncio.Event()

            async def delayed():
                entered.set()
                await release.wait()
                return await orig_execute(cmd, frame)

            task = asyncio.create_task(delayed())
            await entered.wait()
            brain.steer("open Brave again")
            release.set()
            return await task
        return await orig_execute(cmd, frame)

    executor.execute = execute_with_midflight_steer
    result = asyncio.run(brain.run("open Brave"))
    assert result.status == "done"
    assert steered
    assert _opens(executor) == ['open "Brave"', 'open "Brave"']


def test_live_steer_clears_duplicate_open_guard(monkeypatch):
    brain, _, executor = _drive_open_brain(
        ['open "Brave"\n', 'open "Brave"\n', 'done "Opened Brave again"\n'],
        monkeypatch,
        move=True,
        max_turns=5,
    )

    async def go():
        orig_turn = brain._turn

        async def steered_turn(turn):
            if turn == 2:
                brain.steer("open Brave again")
            return await orig_turn(turn)

        with patch.object(brain, "_turn", side_effect=steered_turn):
            return await brain.run("open Brave")

    result = asyncio.run(go())
    assert result.status == "done"
    assert _opens(executor) == ['open "Brave"', 'open "Brave"']


def test_switching_apps_or_mutating_action_allows_reopening_target(monkeypatch):
    # open Brave -> open Firefox -> open Brave
    brain1, _, exec1 = _drive_open_brain(
        ['open "Brave"\n', 'open "Firefox"\n', 'open "Brave"\n', 'done "Done"\n'],
        monkeypatch,
        move=True,
        max_turns=6,
    )
    r1 = asyncio.run(brain1.run("switch between browsers"))
    assert r1.status == "done"
    assert _opens(exec1) == ['open "Brave"', 'open "Firefox"', 'open "Brave"']

    # open Brave -> click -> open Brave
    brain2, _, exec2 = _drive_open_brain(
        ['open "Brave"\n', "click 100 100\n", 'open "Brave"\n', 'done "Done"\n'],
        monkeypatch,
        move=True,
        max_turns=6,
    )
    r2 = asyncio.run(brain2.run("open Brave, click, reopen Brave"))
    assert r2.status == "done"
    assert _opens(exec2) == ['open "Brave"', 'open "Brave"']


def test_app_check_mismatch_allows_reopen_but_still_stops_stuck_on_third_turn(monkeypatch):
    brain, _, executor = _drive_open_brain(
        'open "Brave"\n',
        monkeypatch,
        move=True,
        max_turns=10,
        decider=FakeDecider({"risk": 0, "step_done": 0.1}),
        frontmost=lambda: "Konsole",
    )
    result = asyncio.run(brain.run("open Brave"))
    assert result.status == "stuck"
    assert result.turns == 3
    # Allowed on turn 2 because frontmost app != Brave, then stopped as repeat on turn 3.
    assert _opens(executor) == ['open "Brave"', 'open "Brave"']


def test_repeated_click_and_scroll_with_moving_screen_are_not_blocked():
    brain_click, _, backend_click, _ = _live("click 900 700\n", max_turns=5)
    _screen_moves_after_each_action(brain_click)
    res_click = asyncio.run(brain_click.run("finish the setup wizard"))
    assert res_click.status == "max_turns" and res_click.turns == 5 and _clicks(backend_click) == 5

    brain_scroll, _, backend_scroll, _ = _live("scroll 500 400 0 300\n", max_turns=5)
    _screen_moves_after_each_action(brain_scroll)
    res_scroll = asyncio.run(brain_scroll.run("scroll down the page"))
    assert res_scroll.status == "max_turns" and res_scroll.turns == 5
    assert sum(e.kind == "scroll" for e in backend_scroll.posted) == 5


def test_linux_prompt_warns_not_to_reopen_just_launched_app():
    prompt = system_prompt(platform="linux", can_open=True, app_client=True)
    assert "do not call open again" in prompt.lower() or "never call open again" in prompt.lower()


@pytest.mark.parametrize(
    "line, observed, expected_kind, expected_app",
    [
        (
            'open "Brave"',
            {"via": "open", "open": "app", "opened_app": "Brave Web Browser", "opened": "Brave Web Browser"},
            "app",
            "Brave Web Browser",
        ),
        (
            'open "https://example.com"',
            {"via": "open", "open": "url", "opened": "https://example.com"},
            "url",
            None,
        ),
    ],
)
def test_dispatch_parses_rust_open_observed_payload(line, observed, expected_kind, expected_app):
    async def go():
        s = Session(Config(provider="fake", decider="fake"))
        s.local = False
        s.mode, s.consent, s.modes = "drive", True, {"dry-run", "background", "drive"}
        s.ring.push(Frame(b"test", 80, 60, 0))

        async def emit(kind, **data):
            pass

        async def request(key, kind, timeout, *, cmds):
            return {"ok": True, "at": 1.5, "observed": observed}

        s.emit, s.request = emit, request
        try:
            s.cmd_id = "c_000000000001"
            brain = s.brain(model=FakeProvider(script='done "x"\n'))
            frame = s.ring.newest()
            cmd = parse_line(line, width=80, height=60)
            return await brain.executor.execute(cmd, frame)
        finally:
            await s.close()

    res = asyncio.run(go())
    assert res.opened_kind == expected_kind
    assert res.opened_app == expected_app


def test_open_same_target_capped_per_task_even_after_mutating_clicks(monkeypatch):
    brain, provider, executor = _drive_open_brain(
        [
            'open "Dolphin"\n',
            "click 100 100\n",
            'open "Dolphin"\n',
            "click 100 100\n",
            'open "Dolphin"\n',
            'done "Opened Dolphin"\n',
        ],
        monkeypatch,
        move=True,
        max_turns=8,
    )
    result = asyncio.run(brain.run("open Dolphin and enter Documentos"))
    assert result.status == "done"
    assert _opens(executor) == ['open "Dolphin"', 'open "Dolphin"']
    assert any("press alt+tab" in c["messages"][-1].content.lower() for c in provider.calls[5:])
    assert not any("in turn none" in c["messages"][-1].content.lower() for c in provider.calls[5:])
