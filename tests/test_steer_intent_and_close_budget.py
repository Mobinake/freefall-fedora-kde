"""RED-first TDD acceptance tests for R1: steer intent, in-place task replacement,
verifier alignment, close budget, post-close batch cut, unverified termination,
and the 6-action MUTATING cap per turn.
"""

from __future__ import annotations

import asyncio
import json
from contextlib import contextmanager
from unittest.mock import AsyncMock, patch

import httpx
import pytest

import brain_host
from freefall.act.executor import Executor
from freefall.act.quartz import DryRunBackend
from freefall.brain import Brain, BrainConfig, table_proof
from freefall.capture.ring import FrameRing
from freefall.clock import ActionTiming, SessionClock
from freefall.commands import parse_line
from freefall.config import Config
from freefall.decide import base as dq
from freefall.decide.fake import FakeDecider
from freefall.decide.jev import JevDecider, systemone_answers, systemone_questions
from freefall.decide.local import LocalDecider
from freefall.elements import ElementStore, parse_table
from freefall.providers.fake import FakeProvider
from freefall.safety.gate import SafetyGate
from freefall.safety.killswitch import KillSwitch
from freefall.server.session import Session
from freefall.tasks import TaskStore
from freefall.types import DisplayGeometry, Frame
from test_brain import _screen_moves_after_each_action

DISPLAY = DisplayGeometry(1, 0, 0, 1512, 982, 2.0)


def _make_brain(script, decider=None, *, platform="linux", **cfg):
    clock = SessionClock()
    ring = FrameRing()
    ring.push(Frame(b"\xff\xd8jpeg", 1280, 831, clock.now(), display=DISPLAY))
    backend = DryRunBackend()
    ks = KillSwitch()
    provider = FakeProvider(script=script, chunk=5, delay_s=0.0)
    decider = decider or FakeDecider({"risk": 0, "step_done": 0.9})
    brain = Brain(
        provider=provider,
        decider=decider,
        ring=ring,
        executor=Executor(backend, clock, ks),
        gate=SafetyGate(decider, platform=platform),
        clock=clock,
        killswitch=ks,
        config=BrainConfig(**{"max_turns": 4, "dry_run": False, "app_response_timeout_s": 0.01, **cfg}),
        printer=lambda _msg: None,
    )
    return brain, provider, backend, decider


@contextmanager
def _mock_jev_http(handler):
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    with patch("freefall.providers._http.client", return_value=client):
        yield client


# ------------------------------------------------------------------ 1. Decision predicates


def test_steer_replaces_and_close_more_question_contracts():
    assert "steer_replaces" in dq.__all__
    assert "close_more" in dq.__all__

    sr = dq.steer_replaces()
    assert sr.name == "steer_replaces"
    assert sr.kind == "predicate"
    assert sr.instructions.strip()

    cm = dq.close_more()
    assert cm.name == "close_more"
    assert cm.kind == "predicate"
    assert cm.instructions.strip()


def test_local_decider_returns_safe_boundary_half_for_new_predicates():
    questions = [dq.steer_replaces(), dq.close_more()]
    answers = asyncio.run(LocalDecider().decide(questions, text="Cancel everything and close all apps"))
    assert [a.name for a in answers] == ["steer_replaces", "close_more"]
    assert all(a.kind == "predicate" and a.probability == 0.5 for a in answers)


def test_jev_decider_maps_predicates_and_omits_images_for_steer_replaces():
    questions = [dq.steer_replaces(), dq.close_more()]
    mapped = systemone_questions(questions)
    assert mapped["steer_replaces"]["type"] == "noul"
    assert mapped["close_more"]["type"] == "noul"
    assert mapped["steer_replaces"]["instructions"] == questions[0].instructions
    assert mapped["close_more"]["instructions"] == questions[1].instructions

    parsed = systemone_answers(
        questions,
        {
            "answers": {
                "steer_replaces": {"type": "noul", "noul": 0.9},
                "close_more": {"type": "noul", "noul": 0.2},
            }
        },
        "typesafe:jev-latest",
        0.0,
    )
    assert [(a.name, a.probability) for a in parsed] == [("steer_replaces", 0.9), ("close_more", 0.2)]

    seen_requests: list[tuple[dict, dict]] = []

    def handle(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        seen_requests.append((dict(request.headers), body))
        if "steer_replaces" in body["questions"]:
            return httpx.Response(200, json={"answers": {"steer_replaces": {"type": "noul", "noul": 0.85}}})
        return httpx.Response(200, json={"answers": {"close_more": {"type": "noul", "noul": 0.8}}})

    async def run():
        with _mock_jev_http(handle):
            decider = JevDecider(api_key="test-key")
            sr_ans = await decider.decide([dq.steer_replaces()], text="Current task: a\nNew user message: b", images=())
            cm_ans = await decider.decide(
                [dq.close_more()],
                text="Task: close another tab",
                images=[Frame(b"img", 100, 100, 0.0)],
            )
            return sr_ans, cm_ans

    sr_ans, cm_ans = asyncio.run(run())
    assert sr_ans[0].probability == 0.85
    assert cm_ans[0].probability == 0.8

    sr_headers, sr_body = seen_requests[0]
    assert "typesafe-danger-zone-images" not in sr_headers
    assert "assets" not in sr_body
    assert "frames" not in sr_body["state"]

    cm_headers, cm_body = seen_requests[1]
    assert cm_headers.get("typesafe-danger-zone-images") == "true"
    assert "assets" in cm_body and len(cm_body["state"]["frames"]) == 1


# ------------------------------------------------------------------ 2. TaskStore.rename


@pytest.mark.parametrize("target_status", ["active", "queued", "done"])
def test_task_store_rename_preserves_status_and_records_history(target_status):
    store = TaskStore(":memory:", session="sess-rename")
    t = store.add("Original task", activate=(target_status == "active"))
    if target_status == "queued":
        # First task added to an empty store is auto-activated; add another active task.
        store.add("Other active", activate=True)
        assert store.get(t.id).status == "queued"
    elif target_status == "done":
        store.done(t.id)
        assert store.get(t.id).status == "done"

    renamed = store.rename(t.id, "Updated goal Authorization: Bearer supersecret12345")
    assert renamed is not None
    assert renamed.id == t.id
    assert renamed.status == target_status
    assert "supersecret12345" not in renamed.title
    assert store.get(t.id) == renamed

    rows = store.db.execute(
        "SELECT kind, text, task_id FROM history WHERE task_id=? ORDER BY id DESC LIMIT 1",
        (t.id,),
    ).fetchall()
    assert rows == [("task_rename", renamed.title, t.id)]

    assert store.rename(999999, "Does not exist") is None
    missing_rows = store.db.execute("SELECT 1 FROM history WHERE task_id=999999").fetchall()
    assert missing_rows == []


# ------------------------------------------------------------------ 3. Mid-flight steer replacement


def test_replace_task_resets_state_in_place_and_logs_telemetry(monkeypatch):
    brain_host.as_brain_host(monkeypatch, "linux")
    brain, _, _, _ = _make_brain(['done "ok"\n'])
    task = brain.tasks.add("Initial task", activate=True)
    brain.note_task_id = task.id
    brain.task = "Initial task"
    brain.transcript = ["Initial task", "old steer"]
    brain._steer_updates = ["Replacement task"]
    brain.feedback = ["old feedback"]
    brain.confirmed = ["click 10 10 (ok)"]
    brain._confirmed_named = ["click 10 10 (ok)"]
    brain._closes_done = 2
    brain._last_mutation_closed = True
    brain._closed_turn = True
    brain._open_counts["example.com"] = 2
    brain._prev_actions.append("click 10 10")
    brain._repeat_streak = 3
    brain._moved_repeat_streak = 2
    brain._still_streak = 4
    brain._refused_streak = 2
    brain._same_count = 3
    brain._replan_streak = 2
    brain._done_summary = "stale"

    events: list[tuple[str, dict]] = []
    brain.telemetry = type("TelemetrySpy", (), {"event": lambda _self, k, **kw: events.append((k, kw))})()

    brain._replace_task("Replacement task")

    assert brain.task == "Replacement task"
    assert brain.tasks.get(task.id).title == "Replacement task"
    assert brain.tasks.get(task.id).status == "active"
    assert brain.transcript == ["Replacement task"]
    assert brain._steer_updates == []
    assert brain.feedback == []
    assert brain.confirmed == []
    assert brain._confirmed_named == []
    assert brain._closes_done == 0
    assert brain._last_mutation_closed is False
    assert brain._closed_turn is False
    assert brain._open_counts == {}
    assert brain._prev_actions == []
    assert brain._repeat_streak == 0
    assert brain._moved_repeat_streak == 0
    assert brain._still_streak == 0
    assert brain._refused_streak == 0
    assert brain._same_count == 0
    assert brain._replan_streak == 0
    assert brain._done_summary is None
    assert table_proof.record_for(brain).same_task("Replacement task") is True
    assert any(k == "task_replaced" for k, _ in events)


def test_midflight_steer_replaces_task_in_place_without_session_restart(monkeypatch):
    brain_host.as_brain_host(monkeypatch, "linux")

    async def run():
        s = Session(Config(provider="fake", decider="fake"))
        s.local = False
        s.mode, s.consent, s.modes = "drive", True, {"dry-run", "background", "drive"}
        s.platform = "linux"
        ring_before = s.ring
        s.ring.push(Frame(b"\xff\xd8f0", 1280, 831, 0.1, display=DISPLAY))
        s.emit = AsyncMock()
        s.request = AsyncMock(return_value={"ok": True})
        stop_spy = AsyncMock(wraps=s.stop)
        start_spy = AsyncMock(wraps=s.start)
        monkeypatch.setattr(s, "stop", stop_spy)
        monkeypatch.setattr(s, "start", start_spy)

        decider = FakeDecider({"risk": 0, "steer_replaces": 0.9, "step_done": 0.9})
        monkeypatch.setattr("freefall.server.session.get_decider", lambda *_a, **_kw: decider)
        brain = s.brain(model=FakeProvider(script=["press ctrl+w\n", 'done "opened calc"\n']))
        brain.gate.confirm = AsyncMock(return_value=True)
        brain.cfg.early_done_threshold = None
        brain.cfg.app_response_timeout_s = 0.01
        task = s.tasks.add("Close window", activate=True)
        brain.note_task_id = task.id
        s._active_brain = brain

        orig_settle = brain._settle

        async def steer_midflight():
            if brain._turn_no == 1:
                # Simulate frame stream staying active during steer.
                s.ring.push(Frame(b"\xff\xd8f1", 1280, 831, 0.2, display=DISPLAY))
                await s.steer("Open Calculator instead")
            return await orig_settle()

        brain._settle = steer_midflight
        s.job = asyncio.create_task(brain.run("Close window"))
        try:
            result = await s.job
            assert result.status == "done"
            assert stop_spy.await_count == 0
            assert start_spy.await_count == 0
            assert s.tasks.get(task.id).title == "Open Calculator instead"
            assert s.tasks.get(task.id).status == "active"
        finally:
            await s.close()

        assert s.ring is ring_before
        assert brain.task == "Open Calculator instead"
        assert brain.transcript == ["Open Calculator instead"]
        assert brain._closes_done == 0
        assert brain._last_mutation_closed is False

        sr_calls = [c for c in decider.calls if "steer_replaces" in c["questions"]]
        assert len(sr_calls) == 1
        assert sr_calls[0]["images"] == 0

        turn2_ctx = brain.provider.calls[1]["messages"][-1].content
        assert "Task: Open Calculator instead" in turn2_ctx
        assert "LIVE USER UPDATE" not in turn2_ctx
        assert "ctrl+w" not in turn2_ctx

    asyncio.run(run())


# ------------------------------------------------------------------ 4. Mid-flight steer kept (<= 0.5) & _judged_task


@pytest.mark.parametrize("steer_p", [0.5, 0.2])
def test_midflight_steer_below_or_equal_half_stays_steer_and_aligns_verifier(monkeypatch, steer_p):
    brain_host.as_brain_host(monkeypatch, "linux")
    decider = FakeDecider({"risk": 0, "steer_replaces": steer_p, "step_done": 0.9})
    brain, provider, _, _ = _make_brain(
        ["press ctrl+w\n", 'done "closed and saved"\n'],
        decider=decider,
        platform="linux",
        early_done_threshold=None,
    )
    _screen_moves_after_each_action(brain)
    orig_settle = brain._settle

    async def steer_after_turn1():
        if brain._turn_no == 1:
            brain.steer("also click Save")
        return await orig_settle()

    brain._settle = steer_after_turn1
    result = asyncio.run(brain.run("Close window"))

    assert result.status == "done"
    assert brain.task == "Close window"
    assert brain._steer_updates == ["also click Save"]
    assert brain._closes_done == 1
    assert brain._judged_task() == "Close window\nLive user updates: also click Save"
    assert brain.gate.request == "Close window"

    turn2_ctx = provider.calls[1]["messages"][-1].content
    assert "Task: Close window" in turn2_ctx
    assert "LIVE USER UPDATE" in turn2_ctx
    assert "also click Save" in turn2_ctx

    step_done_calls = [c for c in decider.calls if "step_done" in c["questions"]]
    assert step_done_calls
    assert "Live user updates: also click Save" in step_done_calls[-1]["text"]


def test_early_done_uses_judged_task_without_altering_table_proof_or_safety_gate(monkeypatch):
    brain_host.as_brain_host(monkeypatch, "linux")
    decider = FakeDecider({"risk": 0, "step_done": 0.9}, delay_s=0.05)
    brain, _, _, _ = _make_brain(['done "ok"\n'], decider=decider, platform="linux")
    frame = brain.ring.newest()
    elements = ElementStore()
    elements.latest = parse_table(
        {
            "table": "t1",
            "frame_seq": frame.seq,
            "frame": [frame.width, frame.height],
            "elements": [{"n": 1, "role": "AXButton", "title": "Save", "x": 10, "y": 10, "w": 40, "h": 20}],
        }
    )
    brain.elements = elements
    brain.task = "Close window"
    brain._steer_updates = ["also click Save"]
    brain.gate.request = "Close window"

    seen_prove_tasks: list[str] = []
    orig_prove = table_proof.prove

    def spy_prove(task, *args, **kwargs):
        seen_prove_tasks.append(task)
        return orig_prove(task, *args, **kwargs)

    monkeypatch.setattr(table_proof, "prove", spy_prove)

    p = asyncio.run(brain._early_done())
    assert p == 0.9
    step_done_call = [c for c in decider.calls if "step_done" in c["questions"]][-1]
    assert "Live user updates: also click Save" in step_done_call["text"]
    assert seen_prove_tasks == ["Close window"]
    assert brain.gate.request == "Close window"


# ------------------------------------------------------------------ 5. Close budget


@pytest.mark.parametrize(
    "decider_factory, expect_second_close",
    [
        (lambda: FakeDecider({"risk": 0, "close_more": 0.5, "step_done": 0.9}), False),
        (lambda: FakeDecider({"risk": 0, "close_more": 0.3, "step_done": 0.9}), False),
        (lambda: LocalDecider(), False),
        (lambda: FakeDecider({"risk": 0, "close_more": 0.8, "step_done": 0.9}), True),
    ],
)
def test_close_budget_gates_second_close_and_preserves_non_mutating_commands(
    monkeypatch, decider_factory, expect_second_close
):
    brain_host.as_brain_host(monkeypatch, "linux")
    decider = decider_factory()
    brain, provider, backend, _ = _make_brain(
        [
            "press ctrl+w\n",
            'press ctrl+q\nsay "done checking"\nwait 10\ninspect 10 10 20 20\n',
            'done "ok"\n',
        ],
        decider=decider,
        platform="linux",
        early_done_threshold=None,
    )
    _screen_moves_after_each_action(brain)
    result = asyncio.run(brain.run("Close the active tab"))

    assert result.status == "done"
    key_downs = [e for e in backend.posted if e.kind == "key_down" and e.key in ("w", "q")]
    if expect_second_close:
        assert [e.key for e in key_downs] == ["w", "q"]
        assert brain._closes_done == 2
        assert not any(t.extra.get("close_skipped") for t in result.timings)
    else:
        assert [e.key for e in key_downs] == ["w"]
        assert brain._closes_done == 1
        skipped = [t for t in result.timings if t.command == "press ctrl+q"]
        assert len(skipped) == 1
        assert skipped[0].extra["verdict"] == "deny"
        assert skipped[0].extra.get("close_skipped") is True
        # Trailing non-mutating lines in turn 2 must NOT be blocked by Brain.refuses.
        assert brain.said == ["done checking"]
        for cmd_text in ('done "ok"', 'say "hi"', "wait 10", "inspect 10 10 20 20"):
            brain._skip_mutating_turn = True
            assert not brain.refuses(parse_line(cmd_text))
        turn2_trailing = [
            t for t in result.timings if t.command in ('say "done checking"', "wait 10", "inspect 10 10 20 20")
        ]
        assert len(turn2_trailing) == 3
        assert all(t.extra.get("verdict") != "deny" for t in turn2_trailing)
        turn3_ctx = provider.calls[2]["messages"][-1].content
        assert "close" in turn3_ctx.lower()

    if isinstance(decider, FakeDecider):
        cm_calls = [c for c in decider.calls if "close_more" in c["questions"]]
        assert len(cm_calls) == 1
        assert cm_calls[0]["images"] == 1


# ------------------------------------------------------------------ 6. Batch cut after close & SessionBrain


def test_batch_cut_after_close_skips_trailing_mutating_and_allows_non_mutating(monkeypatch):
    brain_host.as_brain_host(monkeypatch, "linux")
    brain, _, backend, _ = _make_brain(
        ['press ctrl+w\nclick 10 10\nsay "closed"\nwait 10\ninspect 10 10 20 20\ndone "ok"\n'],
        platform="linux",
        early_done_threshold=None,
    )
    _screen_moves_after_each_action(brain)
    result = asyncio.run(brain.run("Close the tab"))

    assert result.status == "done"
    assert [e.key for e in backend.posted if e.kind == "key_down" and e.key == "w"] == ["w"]
    assert not any(e.kind == "mouse_down" for e in backend.posted)

    click_timing = [t for t in result.timings if t.command == "click 10 10"][0]
    assert click_timing.extra["verdict"] == "deny"
    assert click_timing.extra.get("after_close_skipped") is True

    assert brain.said == ["closed"]
    for verb_cmd in ('say "closed"', "wait 10", "inspect 10 10 20 20", 'done "ok"'):
        t = [item for item in result.timings if item.command == verb_cmd][0]
        assert t.extra.get("verdict") == "allow"


@pytest.mark.parametrize("skip_flag", ["close_skipped", "after_close_skipped", "action_capped"])
def test_session_brain_dispatch_handles_close_and_cap_skips_without_killswitch(monkeypatch, skip_flag):
    brain_host.as_brain_host(monkeypatch, "linux")

    async def run():
        s = Session(Config(provider="fake", decider="fake"))
        s.local = False
        s.mode, s.consent, s.modes = "drive", True, {"dry-run", "background", "drive"}
        s.platform = "linux"
        frame = Frame(b"\xff\xd8f0", 1280, 831, 0.1, display=DISPLAY)
        s.ring.push(frame)
        s.emit = AsyncMock()
        s.request = AsyncMock(return_value={"ok": True})
        brain = s.brain(model=FakeProvider(script='done "ok"\n'))
        brain._done_summary = "stale"

        async def fake_super_dispatch(_self, cmd, timing, _frame, assessment=None, plan=None):
            if assessment is not None:
                assessment.cancel()
            timing.dispatched_t = brain.clock.now()
            timing.extra.update(verdict="deny", **{skip_flag: True})
            brain._skip_mutating_turn = True
            brain._done_summary = None
            brain.timings.append(timing)

        monkeypatch.setattr(Brain, "_dispatch", fake_super_dispatch)
        cmd = parse_line("click 10 10")
        timing = ActionTiming(turn=1, index=0, command=cmd.as_written, frame_t=brain.clock.now())
        try:
            await brain._dispatch(cmd, timing, frame)
            assert brain._done_summary is None
            assert not brain.killswitch.stopped
            assert not brain._refused_turn
            assert not brain.refuses(parse_line('done "ok"'))
            assert not brain.refuses(parse_line('say "hi"'))
        finally:
            await s.close()

    asyncio.run(run())


# ------------------------------------------------------------------ 7. Unverified after close


@pytest.mark.parametrize("move_screen", [True, False])
def test_rejected_done_after_close_ends_immediately_as_unverified(monkeypatch, move_screen):
    brain_host.as_brain_host(monkeypatch, "linux")
    brain, provider, backend, _ = _make_brain(
        ['press ctrl+w\ndone "closed window"\n', "click 50 50\n"],
        decider=FakeDecider({"risk": 0, "step_done": 0.2}),
        platform="linux",
        max_turns=5,
        early_done_threshold=None,
    )
    if move_screen:
        _screen_moves_after_each_action(brain)

    result = asyncio.run(brain.run("Close the window"))

    assert result.status == "unverified"
    assert result.turns == 1
    assert len(provider.calls) == 1
    assert brain._last_mutation_closed is True
    assert not any(e.kind == "mouse_down" for e in backend.posted)


# ------------------------------------------------------------------ 8. 6-action MUTATING cap & draw exclusion


def test_six_mutating_actions_cap_per_turn(monkeypatch):
    brain_host.as_brain_host(monkeypatch, "linux")
    seven_clicks = "\n".join(f"click {10 * i} {10 * i}" for i in range(1, 8))
    brain, provider, backend, _ = _make_brain(
        [f'{seven_clicks}\nsay "after cap"\n', 'done "ok"\n'],
        platform="linux",
        early_done_threshold=None,
    )
    _screen_moves_after_each_action(brain)
    result = asyncio.run(brain.run("Click seven targets"))

    assert result.status == "done"
    assert [e for e in backend.posted if e.kind == "mouse_down"] and len(
        [e for e in backend.posted if e.kind == "mouse_down"]
    ) == 6
    capped = [t for t in result.timings if t.command == "click 70 70"][0]
    assert capped.extra["verdict"] == "deny"
    assert capped.extra.get("action_capped") is True
    assert brain.said == ["after cap"]
    assert (
        "observe" in provider.calls[1]["messages"][-1].content.lower()
        or "screen" in provider.calls[1]["messages"][-1].content.lower()
    )


def test_draw_strokes_are_excluded_from_six_action_mutating_cap(monkeypatch):
    brain_host.as_brain_host(monkeypatch, "linux")
    six_clicks = "\n".join(f"click {10 * i} {10 * i}" for i in range(1, 7))
    script = f'circle 40 40 10\nbox 10 10 30 30\nstroke 10 10 20 20 30 30\n{six_clicks}\ndone "ok"\n'
    brain, _, backend, _ = _make_brain(
        [script],
        platform="linux",
        draw=True,
        early_done_threshold=None,
    )
    _screen_moves_after_each_action(brain)
    result = asyncio.run(brain.run("Annotate and click six items"))

    assert result.status == "done"
    assert result.turns == 1
    assert brain._turn_mutating_count == 6
    assert len([e for e in backend.posted if e.kind == "mouse_down"]) == 6
    assert not any(t.extra.get("action_capped") for t in result.timings)


def test_steer_arriving_during_steer_replaces_decide_is_not_lost(monkeypatch):
    brain_host.as_brain_host(monkeypatch, "linux")

    async def run():
        decide_started = asyncio.Event()
        gate_ev = asyncio.Event()

        class _RacingDecider:
            name = "racing"

            async def decide(self, questions, *, text="", images=(), state=None):
                out = []
                for q in questions:
                    if q.name == "steer_replaces":
                        decide_started.set()
                        await gate_ev.wait()
                        # First steer replaces; any follow-up refinement stays as a live steer.
                        p = 0.9 if "Open Calculator" in text else 0.1
                        out.append(dq.Answer(q.name, q.kind, probability=p))
                    elif q.name == "step_done":
                        out.append(dq.Answer(q.name, q.kind, probability=0.9))
                    else:
                        out.append(dq.Answer(q.name, q.kind, score=0.0))
                return out

        brain, provider, _, _ = _make_brain(
            ["click 10 10\n", 'done "ok"\n'],
            decider=_RacingDecider(),
            platform="linux",
            early_done_threshold=None,
        )
        _screen_moves_after_each_action(brain)
        orig_settle = brain._settle

        async def steer_then_race():
            if brain._turn_no == 1:
                brain.steer("Open Calculator")

                async def inject_second_steer():
                    await decide_started.wait()
                    brain.steer("also set dark mode")
                    gate_ev.set()

                asyncio.create_task(inject_second_steer())
            return await orig_settle()

        brain._settle = steer_then_race
        result = await brain.run("Initial task")
        assert result.status == "done"
        turn2_ctx = provider.calls[1]["messages"][-1].content
        assert "also set dark mode" in turn2_ctx or "also set dark mode" in brain.transcript

    asyncio.run(run())
