"""Tests for settle.py with real client changed_rect values ([x, y, w, h] and [])."""

from __future__ import annotations

from freefall.brain import settle
from freefall.types import Frame


def _frame(seq: int, t: float, changed_rect, *, changed: bool = True, width: int = 1920, height: int = 1080) -> Frame:
    return Frame(
        jpeg=b"\xff\xd8\xff\xd9",
        width=width,
        height=height,
        t=t,
        seq=seq,
        changed=changed,
        meta={"changed_rect": changed_rect},
    )


def test_16x16_checkbox_is_not_filtered_as_caret():
    assert settle.CARET_PX < 16
    before = _frame(1, 0.0, [10, 10, 100, 40])
    checkbox = _frame(2, 1.1, [320, 240, 16, 16])
    caret = _frame(3, 1.2, [500, 200, 2, 18])

    view = settle.View(since=1.0, now=1.3, frames=[before, checkbox, caret])
    got = settle.real_changes(view)
    assert [f.seq for f in got] == [2]


def test_churn_areas_suppress_video_and_ticker_but_keep_action_reaction():
    # Two pre-action changes in the same region mark it as background churn.
    pre_video_1 = _frame(1, 0.2, [100, 100, 320, 180])
    pre_video_2 = _frame(2, 0.5, [104, 102, 312, 176])
    # Single pre-action change does not count as churn.
    pre_once = _frame(3, 0.6, [800, 100, 120, 60])
    # Post-action change inside the video region is suppressed.
    post_video = _frame(4, 1.1, [108, 104, 300, 170])
    # Post-action change on a checkbox outside the video region is kept.
    post_checkbox = _frame(5, 1.2, [600, 400, 16, 16])
    # Post-action change inside the single pre-action spot is kept.
    post_once = _frame(6, 1.25, [804, 104, 110, 52])

    frames = [pre_video_1, pre_video_2, pre_once, post_video, post_checkbox, post_once]
    churn = settle.churn_areas(frames, since=1.0)
    assert len(churn) == 1

    view = settle.View(since=1.0, now=1.3, frames=frames)
    got = settle.real_changes(view)
    assert [f.seq for f in got] == [5, 6]


def test_spinner_detected_for_repeated_small_square_changes_only():
    # Three small square changes in the same area within 1s after the action.
    spinner_frames = [
        _frame(1, 1.1, [900, 500, 24, 24]),
        _frame(2, 1.3, [902, 500, 22, 24]),
        _frame(3, 1.5, [900, 502, 24, 22]),
    ]
    assert settle._spinner(settle.View(since=1.0, now=1.6, frames=spinner_frames))

    # A single 16x16 checkbox toggle is not a spinner.
    checkbox_frames = [_frame(1, 1.1, [320, 240, 16, 16])]
    assert not settle._spinner(settle.View(since=1.0, now=1.2, frames=checkbox_frames))

    # Two changes are below SPINNER_REPEATS.
    assert not settle._spinner(settle.View(since=1.0, now=1.4, frames=spinner_frames[:2]))


def test_empty_changed_rect_handled_cleanly():
    unchanged_1 = _frame(1, 0.2, [], changed=False)
    unchanged_2 = _frame(2, 0.5, [], changed=False)
    assert settle.churn_areas([unchanged_1, unchanged_2], since=1.0) == []

    post_unchanged = _frame(3, 1.1, [], changed=False)
    view_still = settle.View(since=1.0, now=1.2, frames=[unchanged_1, post_unchanged])
    assert settle.real_changes(view_still) == []
    assert not settle._spinner(view_still)

    # Empty changed_rect with changed=True (heartbeat carrying a new frame) still counts as real.
    heartbeat_changed = _frame(4, 1.3, [], changed=True)
    view_hb = settle.View(since=1.0, now=1.4, frames=[unchanged_1, heartbeat_changed])
    assert [f.seq for f in settle.real_changes(view_hb)] == [4]
    assert not settle._spinner(view_hb)
