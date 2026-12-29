"""`inspect` never aborts the turn (public #938).

Background, Calculator: turn 2 began with `inspect 250 120 88 60` then
`done "..."`. The screen had changed since the turn's frame (more than 1.5 s
earlier), so the stale-target check meant for clicks failed the inspect with
`stale_target`, the brain counted it as a rejected command, interrupted the
turn and dropped the `done`. The model then typed the calculation again and
the run ended at max_turns with a corrupted result.

`inspect` posts no input and crops its zoom from the turn's own frame, so a
changed screen cannot make it act on the wrong thing: it is not stale-checked,
and an `inspect` the client still fails is fed back to the model without
interrupting the turn (like a drawing the client could not show).
"""

import asyncio
from io import BytesIO

from PIL import Image

from freefall.commands import parse_line
from freefall.providers.fake import FakeProvider
from freefall.server.dispatch import stale
from freefall.types import Frame

from test_server import ack, client, send, until


def jpeg(color: str) -> bytes:
    buf = BytesIO()
    Image.new("RGB", (400, 300), color).save(buf, "JPEG")
    return buf.getvalue()


def test_a_changed_screen_does_not_make_inspect_stale():
    old = Frame(jpeg("white"), 400, 300, 3.312, seq=5)
    new = Frame(jpeg("black"), 400, 300, 5.531, seq=6)
    now = 6.015  # the #938 timings: dispatched 2.7 s after the turn's frame
    # The same frames make a click stale: the setup is the #938 case.
    assert stale(parse_line("click 250 120"), old, new, now)
    assert not stale(parse_line("inspect 250 120 88 60"), old, new, now)


def test_a_changed_screen_does_not_make_scroll_stale_unless_geometry_changes():
    old = Frame(jpeg("white"), 400, 300, 3.312, seq=5)
    new = Frame(jpeg("black"), 400, 300, 5.531, seq=6)
    resized = Frame(jpeg("black"), 800, 600, 5.531, seq=6)
    other_display = Frame(jpeg("black"), 400, 300, 5.531, seq=6, display=2, meta={"display": 2})
    now = 6.015
    assert stale(parse_line("click 250 120"), old, new, now)
    assert not stale(parse_line("scroll 250 120 0 400"), old, new, now)
    assert stale(parse_line("scroll 250 120 0 400"), old, resized, now)
    assert stale(parse_line("scroll 250 120 0 400"), old, other_display, now)


def test_scroll_uses_latest_matching_frame_seq_to_avoid_evicted_mapping():
    """When scrolling changes the screen past the client's KEEP_FRAMES window,
    scroll sends the latest frame_seq if display geometry matches so the client
    does not reject it with no_frame_mapping."""
    from types import SimpleNamespace

    from freefall.server.dispatch import WireSink

    old = Frame(jpeg("white"), 400, 300, 1.0, seq=18, display=1, meta={"display": 1})
    new = Frame(jpeg("black"), 400, 300, 9.0, seq=99, display=1, meta={"display": 1})
    sent = []

    class FakeSession:
        def __init__(self):
            self.mode = "drive"
            self.local = False
            self.cmd_id = "c_1"
            self.ring = SimpleNamespace(newest=lambda: new)
            self.clock = SimpleNamespace(now=lambda: 10.0)
            self.acted = []
            self.action_times = []
            self.last_scroll = None

        def validate_mode(self, _mode):
            pass

        def scripted_ok(self, _mode):
            return True

        def frame_hold(self, _frame):
            return None

        async def label(self, _text):
            pass

        async def emit(self, _typ, **_data):
            pass

        async def request(self, _cmd_id, _kind, _timeout, cmds):
            sent.extend(cmds)
            return {"ok": True, "at": 10.0}

    sink = WireSink(FakeSession())
    res = asyncio.run(sink.execute(parse_line("scroll 100 100 0 300"), old))
    assert res.error is None
    assert sent and sent[0]["frame_seq"] == 99 and sent[0]["seq"] == 99


def test_a_failed_inspect_is_feedback_and_the_turn_goes_on(monkeypatch):
    planner = FakeProvider(script=['inspect 2 3 40 30\ndone "it shows 5,332,114"\n', 'done "second turn"'])
    monkeypatch.setattr("freefall.server.session.get_provider", lambda *_: planner)

    async def run():
        async with client() as (ws, s):
            await send(ws, "input.text.append", text="check the result")
            c = (await until(ws, "computer.commands"))["cmds"][0]
            assert c["line"].startswith("inspect")
            await ack(ws, c, False)  # the client fails it with stale_target
            c = (await until(ws, "computer.commands"))["cmds"][0]
            # The same turn's `done` runs; no new turn, no interrupt.
            assert c["line"] == 'done "it shows 5,332,114"', c
            await ack(ws, c)
            done = await until(ws, "task.updated", state="done")
            assert len(planner.calls) == 1, "a second turn was planned"
            return done

    asyncio.run(run())
