"""Tests for mid-flight steering (S2) and Linux native open wiring (S3)."""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator

import brain_host
from freefall.brain.loop import Brain, BrainConfig
from freefall.brain.prompt import build_context, system_prompt
from freefall.config import Config
from freefall.decide.fake import FakeDecider
from freefall.providers.fake import FakeProvider
from freefall.server.session import Session
from freefall.types import Frame
from test_brain import _live, make

SPEC_PATH = Path(__file__).resolve().parents[1] / "protocol" / "freefall-protocol.v1.json"
SPEC = json.loads(SPEC_PATH.read_text(encoding="utf-8"))
VALIDATOR = Draft202012Validator(SPEC)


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
            await s.receive(json.dumps({"type": "input.steer", "data": {"text": "mete cuatro unidades", "spoken": True}}))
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
                    json.dumps(
                        {"type": "input.text.append", "data": {"text": "x", "steer": True, "replay": True}}
                    )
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
