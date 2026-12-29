"""The repeat guard and a retype that changes the screen (public #1313, item 4 of #1260).

A field that appends shows new text after every identical `type`, so a
changed screen is no sign of progress for a turn that types: the same typing
turn three times running stops as stuck, a done written for a retype is not
believed, and the user is told why the run stopped. Scrolls and Next clicks
that keep changing the screen stay exempt.

Ported from Theskr142's public #1313 onto #251's repeat guard.
"""

import asyncio

import pytest

from freefall.brain.loop import CLICK_JITTER_PX, CLICK_MOVED_REPEAT_WARN, MOVED_REPEAT_WARN, RunResult
from freefall.decide.fake import FakeDecider
from freefall.server.session import failure_message
from freefall.types import Frame
from test_brain import DISPLAY, _clicks, _live, _screen_moves_after_each_action

# The local decider's step_done has no opinion: a fixed 0.5.
NO_OPINION = FakeDecider({"risk": 0})
RETYPE_REASON = "the same text was typed in 2 turns in a row"


def _typed(backend):
    return [e.text for e in backend.posted if e.kind == "unicode"]


@pytest.mark.parametrize("line", ['type "hello"', 'write "hello"', 'type"hello"'])
def test_retyping_into_a_field_that_appends_stops_as_stuck(line):
    brain, provider, backend, _ = _live(line + "\n", decider=NO_OPINION, max_turns=6)
    _screen_moves_after_each_action(brain)
    result = asyncio.run(brain.run("write hello in the note"))
    assert result.status == "stuck" and result.turns == 3 and len(provider.calls) == 3
    assert _typed(backend) == ["hello", "hello"]  # the third copy never ran
    assert "exactly the same actions" in provider.calls[2]["messages"][-1].content


def test_a_typing_turn_with_other_lines_is_still_a_typing_turn():
    brain, provider, backend, _ = _live('click 400 300\ntype "hello"\n', decider=NO_OPINION, max_turns=6)
    _screen_moves_after_each_action(brain)
    result = asyncio.run(brain.run("write hello in the note"))
    assert result.status == "stuck" and result.turns == 3
    assert _typed(backend) == ["hello", "hello"]


@pytest.mark.parametrize(
    "turn",
    ['type "N/A"\npress tab\n', 'type "N/A"\npress shift+tab\n', 'type "N/A\\t"\n'],
)
def test_the_same_value_then_tab_on_a_changing_screen_keeps_running(turn):
    """Found in review: a form that takes N/A in field after field.
    Tab moves to the next field, so the same text goes into a new field each
    turn, as a Return-submitted installer answer does. Main finished; the
    retype rule stopped it as stuck at turn 3."""
    brain, provider, backend, _ = _live(turn, decider=NO_OPINION, max_turns=5)
    _screen_moves_after_each_action(brain)
    result = asyncio.run(brain.run("fill N/A into every empty field"))
    assert result.status == "max_turns" and result.turns == 5, result
    assert [t.rstrip("\t") for t in _typed(backend)] == ["N/A"] * 5 and result.stuck_reason == ""


def test_the_same_value_then_tab_with_no_screen_change_is_stuck_as_before():
    brain, provider, backend, _ = _live('type "N/A"\npress tab\n', decider=NO_OPINION, max_turns=5)
    result = asyncio.run(brain.run("fill N/A into every empty field"))
    assert result.status == "stuck" and result.turns == 3


def test_retyping_with_no_screen_change_is_stuck_as_before():
    brain, provider, backend, _ = _live('type "hello"\n', decider=NO_OPINION, max_turns=6)
    result = asyncio.run(brain.run("write hello in the note"))
    assert result.status == "stuck" and result.turns == 3
    assert _typed(backend) == ["hello", "hello"]


@pytest.mark.parametrize("line", ["scroll 640 400 0 500", "click 900 700"])
def test_scrolls_and_next_clicks_that_change_the_screen_keep_running(line):
    brain, provider, backend, _ = _live(line + "\n", decider=NO_OPINION, max_turns=5)
    _screen_moves_after_each_action(brain)
    result = asyncio.run(brain.run("finish the setup wizard"))
    assert result.status == "max_turns" and result.turns == 5 and len(provider.calls) == 5
    assert _typed(backend) == [] and result.stuck_reason == ""
    if line.startswith("click"):
        assert _clicks(backend) == 5


class ReadsTheScreen(FakeDecider):
    """step_done says done once a frame shows the typed text."""

    async def decide(self, questions, *, text="", images=(), state=None):
        shown = any(f.jpeg.startswith(b"\xff\xd8moved") for f in images)
        self.answers = {"risk": 0, "step_done": 0.95 if shown else 0.1}
        return await super().decide(questions, text=text, images=images, state=state)


def test_a_decider_that_reads_the_screen_ends_the_run_after_one_type():
    brain, provider, backend, _ = _live('type "hello"\n', decider=ReadsTheScreen(), max_turns=6)
    _screen_moves_after_each_action(brain)
    result = asyncio.run(brain.run("write hello in the note"))
    assert result.status == "done" and result.turns == 1
    assert _typed(backend) == ["hello"]
    assert "verified complete by step_done" in result.summary


# Condition 1: typing the same text again earns no done credit.


def test_done_after_typing_the_same_text_again_is_not_believed():
    """The verifier would pass (the field shows the text), but the second turn
    typed exactly what the first did: its done is refused, and the third copy
    is skipped as stuck."""
    brain, provider, backend, _ = _live(
        ['type "hello"\n', 'type "hello"\ndone "typed hello"\n', 'type "hello"\ndone "typed hello"\n'],
        decider=FakeDecider({"risk": 0, "step_done": 0.95}),
        early_done_threshold=None,
        max_turns=6,
    )
    _screen_moves_after_each_action(brain)
    result = asyncio.run(brain.run("write hello in the note"))
    assert result.status == "stuck" and result.turns == 3
    assert _typed(backend) == ["hello", "hello"]
    feedback = provider.calls[2]["messages"][-1].content
    assert "done after typing exactly the same text" in feedback
    assert RETYPE_REASON in result.stuck_reason


def test_a_first_type_with_done_is_still_believed():
    brain, _, backend, _ = _live(
        'type "hello"\ndone "typed hello"\n',
        decider=FakeDecider({"risk": 0, "step_done": 0.95}),
        early_done_threshold=None,
    )
    _screen_moves_after_each_action(brain)
    result = asyncio.run(brain.run("write hello in the note"))
    assert result.status == "done" and result.turns == 1 and _typed(backend) == ["hello"]


def test_no_early_done_after_a_retype():
    """step_done says done only after the second copy (the field shows it
    twice): no early done credit for a retype; the run stops as stuck."""

    class DoneAfterTwo(FakeDecider):
        async def decide(self, questions, *, text="", images=(), state=None):
            self.answers = {"risk": 0, "step_done": 0.95 if len(_typed(backend)) >= 2 else 0.1}
            return await super().decide(questions, text=text, images=images, state=state)

    brain, provider, backend, _ = _live('type "hello"\n', decider=DoneAfterTwo(), max_turns=6)
    _screen_moves_after_each_action(brain)
    result = asyncio.run(brain.run("write hello in the note"))
    assert result.status == "stuck" and _typed(backend) == ["hello", "hello"]


def test_done_alone_after_a_retype_is_checked_as_usual():
    """The model was told to check the field: a done with no new typing is
    verified the normal way."""
    brain, _, backend, _ = _live(
        ['type "hello"\n', 'type "hello"\ndone "typed"\n', 'done "the note says hello"\n'],
        decider=FakeDecider({"risk": 0, "step_done": 0.95}),
        early_done_threshold=None,
    )
    _screen_moves_after_each_action(brain)
    result = asyncio.run(brain.run("write hello in the note"))
    assert result.status == "done" and result.turns == 3 and _typed(backend) == ["hello", "hello"]


def test_retype_done_on_the_last_turn_is_unverified_not_done():
    brain, _, backend, _ = _live(
        ['type "hello"\n', 'type "hello"\ndone "typed"\n'],
        decider=FakeDecider({"risk": 0, "step_done": 0.95}),
        early_done_threshold=None,
        max_turns=2,
    )
    _screen_moves_after_each_action(brain)
    result = asyncio.run(brain.run("write hello in the note"))
    assert result.status == "unverified" and "typing the same text again" in result.error


# Condition 2: the user is told why the guard stopped.


def test_the_user_sees_why_a_retype_stopped():
    brain, _, _, _ = _live('type "secret words"\n', decider=NO_OPINION, max_turns=6)
    _screen_moves_after_each_action(brain)
    result = asyncio.run(brain.run("write in the note"))
    assert result.status == "stuck"
    message = failure_message(result)
    assert message.startswith("Stopped: " + RETYPE_REASON) and "not typed a third time" in message
    assert "secret words" not in message  # the typed text is never echoed


def test_a_click_repeat_keeps_the_plain_stuck_message():
    brain, _, _, _ = _live("click 746 519\n")
    result = asyncio.run(brain.run("open the video"))
    assert result.status == "stuck" and result.stuck_reason == ""
    assert failure_message(result) == "Stopped: the same actions kept repeating without progress"


def test_failure_message_without_a_reason_is_unchanged():
    assert failure_message(RunResult("stuck", error="x")) == "Stopped: the same actions kept repeating without progress"


def test_an_installer_answered_with_y_and_return_three_times_is_progress():
    """Lead review of b6cba4271: an installer asks three times; `type "y"` and
    Return each time is the same turn, but Return submits the text, so nothing
    is appended and the moving screen is progress, not a retype."""
    turn = 'type "y"\npress return\n'
    brain, provider, backend, _ = _live(
        [turn, turn, turn, 'done "installed"\n'],
        decider=FakeDecider({"risk": 0, "step_done": 0.95}),
        early_done_threshold=None,
    )
    brain.frontmost_app = lambda: "Terminal"
    _screen_moves_after_each_action(brain)
    result = asyncio.run(brain.run("run the installer and accept every prompt"))
    assert result.status == "done" and result.turns == 4
    assert _typed(backend) == ["y", "y", "y"]
    assert sum(e.kind == "key_down" and e.key == "return" for e in backend.posted) == 3


def test_a_typed_line_break_also_submits():
    turn = 'type "y\\n"\n'
    brain, _, backend, _ = _live(
        [turn, turn, turn, 'done "installed"\n'],
        decider=FakeDecider({"risk": 0, "step_done": 0.95}),
        early_done_threshold=None,
    )
    brain.frontmost_app = lambda: "Terminal"
    _screen_moves_after_each_action(brain)
    result = asyncio.run(brain.run("run the installer and accept every prompt"))
    assert result.status == "done" and result.turns == 4


def test_y_and_return_with_no_screen_change_is_still_stuck():
    turn = 'type "y"\npress return\n'
    brain, _, backend, _ = _live(turn, decider=NO_OPINION)
    brain.frontmost_app = lambda: "Terminal"
    result = asyncio.run(brain.run("run the installer and accept every prompt"))
    assert result.status == "stuck" and result.turns == 3


@pytest.mark.parametrize("combo", ["ctrl+v", "ctrl+shift+v", "cmd+v"])
def test_repeated_paste_combo_triggers_repeat_guard_even_when_screen_moves(combo):
    brain, provider, backend, _ = _live(f"press {combo}\n", decider=NO_OPINION, max_turns=6)
    _screen_moves_after_each_action(brain)
    result = asyncio.run(brain.run("paste the URL into Kate"))
    assert result.status == "stuck" and result.turns == 3 and len(provider.calls) == 3
    assert sum(e.kind == "key_down" and e.key == "v" for e in backend.posted) == 2
    assert "exactly the same actions" in provider.calls[2]["messages"][-1].content


def test_identical_actions_with_moving_background_eventually_warn_and_stop():
    brain, provider, backend, _ = _live("scroll 500 250 0 -600\n", decider=NO_OPINION, max_turns=16)
    _screen_moves_after_each_action(brain)
    result = asyncio.run(brain.run("scroll to the top of the page"))
    assert result.status == "stuck" and result.turns == 12
    assert sum(e.kind == "scroll" for e in backend.posted) == 11
    assert "exactly the same actions" in provider.calls[11]["messages"][-1].content
    assert not any("exactly the same actions" in c["messages"][-1].content for c in provider.calls[:11])


@pytest.mark.parametrize(
    "turns",
    [
        ["click 300 155\n", "click 304 159\n", "click 300 155 left x1\n"],
        ["double 300 155\n", "double 305 160\n", "double 301 153\n"],
    ],
)
def test_click_and_double_jitter_within_threshold_warn_and_stop(turns):
    brain, provider, backend, _ = _live(turns, decider=NO_OPINION, max_turns=6)
    result = asyncio.run(brain.run("click the button"))
    assert result.status == "stuck" and result.turns == 3 and len(provider.calls) == 3
    expected_mouse_downs = 4 if turns[0].startswith("double") else 2
    assert _clicks(backend) == expected_mouse_downs
    assert "You wrote exactly the same actions as last turn" in provider.calls[2]["messages"][-1].content


def test_click_beyond_jitter_threshold_is_not_treated_as_same_action():
    outside_x = 300 + CLICK_JITTER_PX + 1
    brain, provider, backend, _ = _live(
        ["click 300 155\n", f"click {outside_x} 155\n", 'done "ok"\n'],
        decider=FakeDecider({"risk": 0, "step_done": 0.9}),
        early_done_threshold=None,
    )
    _screen_moves_after_each_action(brain)
    result = asyncio.run(brain.run("click the target"))
    assert result.status == "done" and _clicks(backend) == 2
    assert not any("exactly the same actions" in c["messages"][-1].content for c in provider.calls)


def test_turn_meaningful_move_filters_small_pill_and_same_window_click_churn():
    brain, _, _, _ = _live('done "ok"\n')
    base = Frame(b"\xff\xd8b", 1280, 831, brain.clock.now(), display=DISPLAY, meta={"windows": 1})
    brain.ring.push(base)
    brain._turn_base_frame = base
    brain._turn_start_seq = base.seq
    brain._changing_areas = [[20, 20, 400, 300]]
    changes0 = brain.ring.changes

    def push_frame(rect, *, windows=None, width=1280, height=831):
        meta = {}
        if windows is not None:
            meta["windows"] = windows
        if rect is not None:
            meta["changed_rect"] = rect
        brain.ring.push(Frame(b"\xff\xd8f", width, height, brain.clock.now(), display=DISPLAY, meta=meta))

    # Phase 2 removed CLICK_SAME_WINDOW_MIN_AREA and <2% filtering so small
    # controls (e.g. 16x16 checkboxes) count as meaningful moves.
    brain._turn_action_verbs = ["click"]
    push_frame([0, 0, 100, 100], windows=1)
    assert brain._turn_meaningful_move(changes0) is True

    brain._turn_start_seq = brain.ring.seq
    push_frame([], windows=1)
    assert brain._turn_meaningful_move(changes0) is False

    # Already-changing area is filtered out read-only (record=False leaves _changing_areas untouched).
    brain._turn_start_seq = brain.ring.seq
    push_frame([30, 30, 300, 250], windows=1)
    assert brain._turn_meaningful_move(changes0) is False
    assert brain._changing_areas == [[20, 20, 400, 300]]

    # Same-window 200x200 (3.76%) change counts as meaningful for both click and scroll.
    brain._turn_base_frame = Frame(b"\xff\xd8b", 1280, 831, brain.clock.now(), display=DISPLAY, meta={"windows": 1})
    brain._turn_start_seq = brain.ring.seq
    push_frame([600, 400, 200, 200], windows=1)
    brain._turn_action_verbs = ["click"]
    assert brain._turn_meaningful_move(changes0) is True
    brain._turn_action_verbs = ["scroll"]
    assert brain._turn_meaningful_move(changes0) is True
    assert brain._changing_areas == [[20, 20, 400, 300]]

    # Meaningful changes: changed_rect is None, window count change, frame resize, or >=5% same-window click.
    brain._turn_action_verbs = ["click"]
    for rect, windows, width, height in [
        (None, 1, 1280, 831),
        ([0, 0, 40, 40], 2, 1280, 831),
        ([0, 0, 40, 40], 1, 1024, 768),
        ([500, 300, 400, 300], 1, 1280, 831),
    ]:
        brain._turn_start_seq = brain.ring.seq
        push_frame(rect, windows=windows, width=width, height=height)
        assert brain._turn_meaningful_move(changes0) is True


def test_click_moved_repeat_warn_stops_earlier_than_scroll_and_emits_warning():
    clicks = [f"click {300 + (i % 4)} {155 + (i % 4)}\n" for i in range(12)]
    brain, provider, backend, _ = _live(clicks, decider=NO_OPINION, max_turns=16)
    run = brain.executor.execute

    async def large_moving_change(cmd, frame):
        res = await run(cmd, frame)
        brain.ring.push(
            Frame(
                b"\xff\xd8moved" + bytes([brain.ring.seq]),
                1280,
                831,
                brain.ring.newest().t,
                display=DISPLAY,
                meta={"windows": 1, "changed_rect": [0, 0, 400, 300]},
            )
        )
        return res

    brain.executor.execute = large_moving_change
    result = asyncio.run(brain.run("click the chat row"))
    assert CLICK_MOVED_REPEAT_WARN < MOVED_REPEAT_WARN
    assert result.status == "stuck"
    assert result.turns == CLICK_MOVED_REPEAT_WARN + 2
    assert _clicks(backend) == CLICK_MOVED_REPEAT_WARN + 1
    assert "You wrote exactly the same actions" in provider.calls[CLICK_MOVED_REPEAT_WARN + 1]["messages"][-1].content
    assert not any(
        "You wrote exactly the same actions" in c["messages"][-1].content
        for c in provider.calls[: CLICK_MOVED_REPEAT_WARN + 1]
    )


def test_click_with_small_same_window_churn_stops_even_faster():
    brain, provider, backend, _ = _live("click 300 155\n", decider=NO_OPINION, max_turns=10)
    run = brain.executor.execute

    async def small_churn(cmd, frame):
        res = await run(cmd, frame)
        brain.ring.push(
            Frame(
                b"\xff\xd8churn" + bytes([brain.ring.seq]),
                1280,
                831,
                brain.ring.newest().t,
                display=DISPLAY,
                meta={"windows": 1, "changed_rect": [0, 0, 200, 200]},
            )
        )
        return res

    brain.executor.execute = small_churn
    result = asyncio.run(brain.run("open the chat"))
    # Phase 2 treats small same-window changed_rect as meaningful, so repeated
    # clicks hit the moved-click repeat cap instead of the stationary cap.
    assert result.status == "stuck"
    assert result.turns == CLICK_MOVED_REPEAT_WARN + 2
    assert _clicks(backend) == CLICK_MOVED_REPEAT_WARN + 1
    assert "You wrote exactly the same actions" in provider.calls[CLICK_MOVED_REPEAT_WARN + 1]["messages"][-1].content


def test_turn_meaningful_move_mixed_verbs_ring_eviction_and_unpopulated_meta():
    brain, _, _, _ = _live('done "ok"\n')
    base = Frame(
        b"\xff\xd8b",
        1280,
        831,
        brain.clock.now(),
        display=DISPLAY,
        meta={"windows": 1, "meta_received": True},
    )
    brain.ring.push(base)
    brain._turn_base_frame = base
    brain._turn_start_seq = base.seq
    changes0 = brain.ring.changes

    # 1. Same-window 200x200 move counts as meaningful for both mixed click+scroll and click alone.
    brain.ring.push(
        Frame(
            b"\xff\xd8m",
            1280,
            831,
            brain.clock.now(),
            display=DISPLAY,
            meta={"windows": 1, "meta_received": True, "changed_rect": [600, 400, 200, 200]},
        )
    )
    brain._turn_action_verbs = ["click", "scroll"]
    assert brain._turn_meaningful_move(changes0) is True
    brain._turn_action_verbs = ["click"]
    assert brain._turn_meaningful_move(changes0) is True

    # 2. Unpopulated metadata (meta_received=False or absent) still keeps non-empty
    # small rects meaningful (Phase 2 checkbox detection).
    brain._turn_start_seq = brain.ring.seq
    changes0 = brain.ring.changes
    brain.ring.push(
        Frame(
            b"\xff\xd8u1",
            1280,
            831,
            brain.clock.now(),
            display=DISPLAY,
            meta={"meta_received": False, "changed_rect": [0, 0, 100, 100]},
        )
    )
    assert brain._turn_meaningful_move(changes0) is True

    brain._turn_start_seq = brain.ring.seq
    changes0 = brain.ring.changes
    brain.ring.push(
        Frame(
            b"\xff\xd8u2",
            1280,
            831,
            brain.clock.now(),
            display=DISPLAY,
            meta={"changed_rect": [0, 0, 100, 100]},
        )
    )
    assert brain._turn_meaningful_move(changes0) is True

    # 3. Ring eviction returns True conservatively when post-start frames were dropped.
    small_ring = type(brain.ring)(size=2)
    f1 = Frame(b"\xff\xd81", 1280, 831, brain.clock.now(), display=DISPLAY, meta={"windows": 1})
    small_ring.push(f1)
    brain.ring = small_ring
    brain._turn_base_frame = f1
    brain._turn_start_seq = f1.seq
    changes0 = small_ring.changes
    for i in range(3):
        small_ring.push(
            Frame(
                b"\xff\xd8e" + bytes([i]),
                1280,
                831,
                brain.clock.now(),
                display=DISPLAY,
                meta={"windows": 1, "changed_rect": [0, 0, 20, 20]},
            )
        )
    assert brain._turn_meaningful_move(changes0) is True
