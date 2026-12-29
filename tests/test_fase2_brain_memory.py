"""Tests for Phase 2 brain memory, conditional BEFORE crop, os_state, and OS primitives."""

from __future__ import annotations

import asyncio
from io import BytesIO
from types import SimpleNamespace

from PIL import Image, ImageDraw

from freefall import commands as c
from freefall.act.executor import ExecResult
from freefall.brain import loop as loop_mod
from freefall.brain.history import (
    BEFORE_CROP_LABEL,
    BEFORE_IMAGE_LABEL,
    NOW_IMAGE_LABEL,
    TurnHistory,
    TurnRecord,
    changed_area_ratio,
    format_turn_outcome,
    make_before_crop,
    should_attach_before_crop,
)
from freefall.brain.loop import Brain, BrainConfig
from freefall.brain.prompt import build_context, system_prompt
from freefall.capture.ring import FrameRing
from freefall.clock import SessionClock
from freefall.config import CWD_CONFIG, Config, fields, load_config
from freefall.decide.local import LocalDecider
from freefall.providers.base import Message
from freefall.safety.gate import SafetyGate
from freefall.server.dispatch import WireSink
from freefall.server.session import Session
from freefall.tasks import TaskStore
from freefall.types import Frame


def _make_jpeg(
    width: int = 1920, height: int = 1080, *, quality: int = 75, marker_xy: tuple[int, int] | None = None
) -> bytes:
    img = Image.new("RGB", (width, height), (36, 48, 64))
    draw = ImageDraw.Draw(img)
    for x in range(0, width, 160):
        draw.line([(x, 0), (x, height)], fill=(60, 76, 98), width=2)
    for y in range(0, height, 120):
        draw.line([(0, y), (width, y)], fill=(54, 68, 88), width=2)
    if marker_xy is not None:
        mx, my = marker_xy
        draw.rectangle([mx - 12, my - 12, mx + 12, my + 12], fill=(220, 40, 40))
    buf = BytesIO()
    img.save(buf, format="JPEG", quality=quality)
    return buf.getvalue()


class _ScriptedProvider:
    def __init__(self, replies: list[str]) -> None:
        self._replies = list(replies)
        self.calls: list[tuple[list[Message], list[Frame]]] = []
        self.name = "fake:fase2"
        self.coordinate_space = "pixels"
        self.timing = None

    async def stream(self, messages: list[Message], *, images: list[Frame], max_tokens: int = 600):
        self.calls.append((list(messages), list(images)))
        text = self._replies.pop(0) if self._replies else 'done "ok"\n'
        for line in text.splitlines(keepends=True):
            yield line


class _StubExecutor:
    def __init__(self, results: dict[str, ExecResult] | None = None) -> None:
        self.held = SimpleNamespace(describe=lambda: "none", keys=frozenset())
        self.killswitch = SimpleNamespace(stopped=False, reason=None, trigger=lambda r: None)
        self.results = results or {}
        self.calls: list[c.Command] = []

    async def execute(self, cmd: c.Command, frame: Frame) -> ExecResult:
        self.calls.append(cmd)
        if cmd.verb in self.results:
            return self.results[cmd.verb]
        return ExecResult(cmd)

    def release_all(self) -> list:
        return []


def _make_brain(
    replies: list[str],
    *,
    frames: list[Frame] | None = None,
    executor: _StubExecutor | None = None,
    can_media: bool = False,
    can_window: bool = False,
    can_clipboard: bool = False,
    max_turns: int = 6,
) -> tuple[Brain, _ScriptedProvider, FrameRing, _StubExecutor]:
    ring = FrameRing(size=8)
    for f in frames or [Frame(_make_jpeg(), 1920, 1080, 1.0, seq=1, meta={"windows": 1})]:
        ring.push(f, seq=f.seq or None)
    provider = _ScriptedProvider(replies)
    ex = executor or _StubExecutor()
    gate = SafetyGate(LocalDecider(), mode="off", confirmations=True)
    brain = Brain(
        provider=provider,
        decider=LocalDecider(),
        ring=ring,
        executor=ex,
        clock=SessionClock(),
        tasks=TaskStore(),
        gate=gate,
        printer=lambda _: None,
        config=BrainConfig(
            dry_run=False,
            max_turns=max_turns,
            max_seconds=30.0,
            verify_done=False,
            can_media=can_media,
            can_window=can_window,
            can_clipboard=can_clipboard,
            draw=False,
        ),
    )
    return brain, provider, ring, ex


def test_turn_history_bounds_to_k4_and_emits_text_only_pairs():
    history = TurnHistory(maxlen=4)
    for t in range(1, 7):
        history.append(
            TurnRecord(
                turn=t,
                actions=[f"click {t * 10} {t * 20}"],
                outcome=f"changed_rect=[{t},0,16,16] (0.0%)",
                last_spatial_xy=(t * 10, t * 20),
                changed_area_ratio=0.0001,
            )
        )
    assert len(history) == 4
    msgs = history.to_messages()
    assert len(msgs) == 8
    assert [m.role for m in msgs] == ["assistant", "user"] * 4
    assert "click 30 60" in msgs[0].content
    assert "[Turn 3 outcome]" in msgs[1].content
    assert "click 60 120" in msgs[6].content
    assert "[Turn 6 outcome]" in msgs[7].content
    assert all(isinstance(m.content, str) for m in msgs)


def test_should_attach_before_crop_rules():
    assert not should_attach_before_crop(None)
    # Spatial action with empty / <3% change -> True
    assert should_attach_before_crop(
        TurnRecord(
            turn=1, actions=["click 400 300"], outcome="no_change", last_spatial_xy=(400, 300), changed_area_ratio=0.0
        )
    )
    assert should_attach_before_crop(
        TurnRecord(
            turn=1, actions=["double 400 300"], outcome="small", last_spatial_xy=(400, 300), changed_area_ratio=0.029
        )
    )
    assert should_attach_before_crop(
        TurnRecord(
            turn=1, actions=["drag 10 10 50 50"], outcome="small", last_spatial_xy=(10, 10), changed_area_ratio=0.01
        )
    )
    assert should_attach_before_crop(
        TurnRecord(turn=1, actions=["move 10 10"], outcome="small", last_spatial_xy=(10, 10), changed_area_ratio=0.01)
    )
    assert should_attach_before_crop(
        TurnRecord(
            turn=1, actions=["scroll 10 10 0 100"], outcome="small", last_spatial_xy=(10, 10), changed_area_ratio=0.02
        )
    )
    # >= 3% change -> False
    assert not should_attach_before_crop(
        TurnRecord(
            turn=1, actions=["click 400 300"], outcome="big", last_spatial_xy=(400, 300), changed_area_ratio=0.03
        )
    )
    # Unknown ratio -> False
    assert not should_attach_before_crop(
        TurnRecord(
            turn=1, actions=["click 400 300"], outcome="unknown", last_spatial_xy=(400, 300), changed_area_ratio=None
        )
    )
    # Missing coordinates -> False
    assert not should_attach_before_crop(
        TurnRecord(turn=1, actions=["click 400 300"], outcome="no_change", last_spatial_xy=None, changed_area_ratio=0.0)
    )
    # Non-spatial actions -> False
    for line in ["media.pause", 'open "Firefox"', 'type "hello"', "window.list"]:
        assert not should_attach_before_crop(
            TurnRecord(turn=1, actions=[line], outcome="no_change", last_spatial_xy=(100, 100), changed_area_ratio=0.0)
        )


def test_make_before_crop_clamps_dimensions_quality_and_label():
    raw_full = _make_jpeg(1920, 1080, quality=75, marker_xy=(1910, 1070))
    prev = Frame(raw_full, 1920, 1080, 1.0, seq=4)
    crop = make_before_crop(prev, (1910, 1070), size=384, quality=65)
    assert crop is not None
    assert crop.label == BEFORE_CROP_LABEL
    assert crop.width == 384 and crop.height == 384
    assert crop.meta["crop_box"] == [1536, 696, 1920, 1080]
    with Image.open(BytesIO(crop.jpeg)) as im:
        assert im.format == "JPEG"
        assert im.width <= 384 and im.height <= 384
    # Token-overhead sanity: 384x384 q=65 crop is a small fraction of a full-HD frame's pixel area.
    assert (crop.width * crop.height) / (1920 * 1080) < 0.08
    # Small image stays clamped to image bounds.
    small_prev = Frame(_make_jpeg(200, 150), 200, 150, 2.0, seq=5)
    small_crop = make_before_crop(small_prev, (5, 5), size=384, quality=65)
    assert small_crop is not None
    assert (small_crop.width, small_crop.height) == (200, 150)


def test_os_state_prompt_formatting_never_injects_clipboard():
    frame = Frame(_make_jpeg(1280, 720), 1280, 720, 1.0, seq=1)
    ctx = build_context(
        task="pause music",
        frame=frame,
        turn=1,
        max_turns=6,
        held="none",
        confirmed=[],
        feedback=[],
        os_state={
            "active_window": {"title": "YouTube - Firefox", "wm_class": "firefox", "pid": 4321},
            "media": [{"player": "firefox", "status": "Playing", "title": "Track One"}],
            "audio_active": True,
            "clipboard": "TOP_SECRET_PASSWORD_12345",
            "clipboard_text": "ANOTHER_SECRET_TOKEN",
        },
        before_crop=True,
    )
    assert 'active_window="YouTube - Firefox" (firefox, pid=4321)' in ctx
    assert "media=[firefox: Playing — Track One]" in ctx
    assert "audio_active=yes" in ctx
    assert "TOP_SECRET_PASSWORD_12345" not in ctx
    assert "ANOTHER_SECRET_TOKEN" not in ctx
    assert NOW_IMAGE_LABEL in ctx
    assert BEFORE_IMAGE_LABEL in ctx


def test_system_prompt_documents_only_enabled_os_primitives():
    base = system_prompt(platform="linux", draw=False)
    assert "media.pause" not in base
    assert "window.focus" not in base
    assert "clipboard.read" not in base

    full = system_prompt(platform="linux", draw=False, can_media=True, can_window=True, can_clipboard=True)
    for token in ("media.play", "media.pause", "media.next", "media.previous", "media.seek", "idempotent"):
        assert token in full
    assert "window.list" in full and "window.focus" in full
    assert "clipboard.read" in full and "clipboard.write" in full


def test_parse_all_nine_os_primitives_and_validation_matches_rust():
    for raw, verb, canonical in [
        ("media.play", "media.play", "media.play"),
        ('media.play "spotify"', "media.play", 'media.play "spotify"'),
        ("media.pause", "media.pause", "media.pause"),
        ("media.next", "media.next", "media.next"),
        ("media.previous", "media.previous", "media.previous"),
        ("media.seek 30", "media.seek", "media.seek 30"),
        ('media.seek -12.5 "vlc"', "media.seek", 'media.seek -12.5 "vlc"'),
        ("window.list", "window.list", "window.list"),
        ('window.focus "Firefox"', "window.focus", 'window.focus "Firefox"'),
        ("clipboard.read", "clipboard.read", "clipboard.read"),
        ('clipboard.write "hello world"', "clipboard.write", 'clipboard.write "hello world"'),
    ]:
        parsed = c.parse_line(raw, width=1920, height=1080)
        assert isinstance(parsed, c.Command), raw
        assert parsed.verb == verb
        assert parsed.raw == canonical
        assert c.format_command(parsed) == canonical

    for bad in [
        "media.play a b",
        'media.play ""',
        f'media.play "{"x" * 201}"',
        'media.play "bad\\nname"',
        "media.seek",
        "media.seek nan",
        "media.seek inf",
        "media.seek -inf",
        'media.seek 10 "a" "b"',
        "window.list extra",
        'window.focus ""',
        f'window.focus "{"w" * 201}"',
        'window.focus "bad\\nwin"',
        "clipboard.read extra",
        'clipboard.write ""',
        f'clipboard.write "{"c" * 2001}"',
    ]:
        parsed = c.parse_line(bad, width=1920, height=1080)
        assert isinstance(parsed, c.Rejected), bad


def test_safety_gate_policy_for_all_nine_os_primitives():
    async def run():
        for profile in ("main", "floor"):
            gate = SafetyGate(LocalDecider(), mode="mutating", confirmations=False, profile=profile)
            for line in [
                "media.play",
                'media.pause "firefox"',
                "media.next",
                "media.previous",
                "media.seek 15",
                "window.list",
                'window.focus "Terminal"',
            ]:
                cmd = c.parse_line(line)
                verdict = await gate.check(cmd)
                assert verdict.action == "allow", (profile, line, verdict)
            for line in ["clipboard.read", 'clipboard.write "secret token"']:
                cmd = c.parse_line(line)
                verdict = await gate.check(cmd)
                assert verdict.action == "confirm", (profile, line, verdict)
                assert verdict.force is True

    asyncio.run(run())


def test_config_cwd_refuses_os_capability_flags(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr("freefall.config.CONFIG_PATHS", [tmp_path / "none.toml", CWD_CONFIG])
    monkeypatch.chdir(tmp_path)
    for f in fields(Config):
        monkeypatch.delenv(f"FREEFALL_{f.name.upper()}", raising=False)
    (tmp_path / "freefall.toml").write_text(
        "can_media = true\ncan_window = true\ncan_clipboard = true\n", encoding="utf-8"
    )
    cfg = load_config()
    assert cfg.can_media is False
    assert cfg.can_window is False
    assert cfg.can_clipboard is False
    err = capsys.readouterr().err
    assert "can_media" in err and "can_window" in err and "can_clipboard" in err


def test_session_frame_meta_whitelists_monitor_rect_and_os_state():
    meta: dict = {}
    os_state = {
        "active_window": {"title": "Docs", "wm_class": "kate", "pid": 77},
        "media": [{"player": "mpv", "status": "Paused"}],
        "audio_active": False,
    }
    Session._apply_frame_meta(
        meta,
        {
            "seq": 2,
            "display": 1,
            "changed_rect": [10, 20, 16, 16],
            "monitor_rect": [1920, 0, 1920, 1080],
            "os_state": os_state,
        },
        client_ts=10.0,
    )
    assert meta["monitor_rect"] == [1920, 0, 1920, 1080]
    assert meta["os_state"] == os_state
    assert meta["changed_rect"] == [10, 20, 16, 16]


def test_dispatch_sends_os_primitive_without_coords_or_copy_notice():
    async def run():
        emitted: list[tuple[str, dict]] = []
        sent_cmds: list[dict] = []

        async def emit(kind, **kw):
            emitted.append((kind, kw))

        async def request(cmd_id, event, timeout, **kw):
            sent_cmds.extend(kw.get("cmds", []))
            return {"ok": True, "at": 1.0, "observed": {"status": "Paused", "player": "firefox"}}

        ring = FrameRing(size=4)
        frame = Frame(_make_jpeg(640, 480), 640, 480, 1.0, seq=1, meta={"display": 1})
        ring.push(frame, seq=1)
        session = SimpleNamespace(
            mode="drive",
            local=False,
            cmd_id="c1",
            sent_cmd_id=None,
            ring=ring,
            clock=SessionClock(),
            acted=[],
            action_times=[],
            telemetry=None,
            capabilities={"media", "window", "clipboard"},
            private_capture=False,
            target_app=None,
            emit=emit,
            publish_tasks=lambda: asyncio.sleep(0),
            validate_mode=lambda m: None,
            frame_hold=lambda f: None,
            label=lambda s: asyncio.sleep(0),
            request=request,
        )
        ex = WireSink(session)
        for line in ["media.pause", 'clipboard.write "hello"']:
            cmd = c.parse_line(line)
            res = await ex.execute(cmd, frame)
            assert res.error is None
            assert res.observed == {"status": "Paused", "player": "firefox"}
        assert len(sent_cmds) == 2
        assert "target" not in sent_cmds[0]
        assert "target" not in sent_cmds[1]
        assert sent_cmds[0]["line"] == "media.pause"
        assert sent_cmds[1]["line"] == 'clipboard.write "hello"'
        assert not any(kind == "say" for kind, _ in emitted)

    asyncio.run(run())


def test_loop_recognizes_16x16_checkbox_change_as_meaningful_move():
    brain, _, ring, _ = _make_brain(['done "ok"\n'])
    base = Frame(_make_jpeg(1920, 1080), 1920, 1080, 1.0, seq=1, meta={"windows": 1, "meta_received": True})
    ring.push(base, seq=1)
    brain._turn_base_frame = base
    brain._turn_start_seq = base.seq
    brain._turn_action_verbs = ["click"]
    changes0 = ring.changes
    # 16x16 checkbox change on 1920x1080 (0.012% area) must count as meaningful.
    after = Frame(
        _make_jpeg(1920, 1080, marker_xy=(300, 200)),
        1920,
        1080,
        1.2,
        seq=2,
        meta={"windows": 1, "meta_received": True, "changed_rect": [292, 192, 16, 16]},
    )
    ring.push(after, seq=2)
    assert not hasattr(loop_mod, "CLICK_SAME_WINDOW_MIN_AREA")
    assert brain._turn_meaningful_move(changes0) is True
    assert changed_area_ratio([292, 192, 16, 16], 1920, 1080) < 0.001
    # Empty changed_rect still filters out as no change.
    brain._turn_start_seq = ring.seq
    ring.push(
        Frame(
            _make_jpeg(1920, 1080, marker_xy=(50, 50)),
            1920,
            1080,
            1.4,
            seq=3,
            meta={"windows": 1, "meta_received": True, "changed_rect": []},
        ),
        seq=3,
    )
    assert brain._turn_meaningful_move(changes0) is False


def test_loop_passes_history_and_conditional_before_crop():
    async def run():
        os_state = {"active_window": {"title": "App", "wm_class": "app", "pid": 12}, "audio_active": False}
        f1 = Frame(_make_jpeg(1280, 720, marker_xy=(640, 360)), 1280, 720, 1.0, seq=1, meta={"os_state": os_state})
        brain, provider, ring, _ = _make_brain(
            [
                "click 640 360\n",
                "click 650 360\n",
                "media.pause\n",
                'done "done"\n',
            ],
            frames=[f1],
            can_media=True,
        )
        # Override _settle to push controlled changed_rect frames after each turn.
        settle_seq = 0

        async def fake_settle():
            nonlocal settle_seq
            settle_seq += 1
            if settle_seq == 1:
                # Turn 1 click -> tiny 16x16 change (< 3%) -> Turn 2 gets BEFORE crop.
                ring.push(
                    Frame(
                        _make_jpeg(1280, 720, marker_xy=(645, 360)),
                        1280,
                        720,
                        2.0,
                        seq=2,
                        meta={"changed_rect": [632, 352, 16, 16], "os_state": os_state},
                    ),
                    seq=2,
                )
            elif settle_seq == 2:
                # Turn 2 click -> large 400x300 change (>= 3%) -> Turn 3 must NOT get BEFORE crop.
                ring.push(
                    Frame(
                        _make_jpeg(1280, 720, marker_xy=(100, 100)),
                        1280,
                        720,
                        3.0,
                        seq=3,
                        meta={"changed_rect": [0, 0, 400, 300], "os_state": os_state},
                    ),
                    seq=3,
                )
            elif settle_seq == 3:
                # Turn 3 media.pause (non-spatial) -> Turn 4 must NOT get BEFORE crop.
                ring.push(
                    Frame(
                        _make_jpeg(1280, 720),
                        1280,
                        720,
                        4.0,
                        seq=4,
                        meta={"changed_rect": [], "os_state": os_state},
                    ),
                    seq=4,
                )
            return False

        brain._settle = fake_settle
        result = await brain.run("test phase 2")
        assert result.status == "done"
        assert len(provider.calls) == 4

        # Turn 1: [system, user], 1 image, no BEFORE crop.
        m1, imgs1 = provider.calls[0]
        assert [m.role for m in m1] == ["system", "user"]
        assert len(imgs1) == 1
        assert 'active_window="App" (app, pid=12)' in m1[-1].content

        # Turn 2: [system, assistant, user, user], 2 images (NOW + BEFORE crop).
        m2, imgs2 = provider.calls[1]
        assert [m.role for m in m2] == ["system", "assistant", "user", "user"]
        assert len(imgs2) == 2
        assert imgs2[0].label == NOW_IMAGE_LABEL
        assert imgs2[1].label == BEFORE_IMAGE_LABEL
        assert imgs2[1].width <= 384 and imgs2[1].height <= 384
        assert NOW_IMAGE_LABEL in m2[-1].content
        assert BEFORE_IMAGE_LABEL in m2[-1].content

        # Turn 3: >= 3% change -> NO BEFORE crop.
        m3, imgs3 = provider.calls[2]
        assert [m.role for m in m3] == ["system", "assistant", "user", "assistant", "user", "user"]
        assert len(imgs3) == 1
        assert BEFORE_IMAGE_LABEL not in m3[-1].content

        # Turn 4: non-spatial action (media.pause) -> NO BEFORE crop.
        m4, imgs4 = provider.calls[3]
        assert len(imgs4) == 1
        assert BEFORE_IMAGE_LABEL not in m4[-1].content
        assert "media.pause" in m4[-3].content

    asyncio.run(run())


def test_clipboard_read_feedback_only_and_write_redacted_in_history():
    async def run():
        secret = "SUPER_SECRET_CLIP_VALUE_999"
        read_cmd = c.parse_line("clipboard.read")
        write_cmd = c.parse_line(f'clipboard.write "{secret}"')
        ex = _StubExecutor(
            results={
                "clipboard.read": ExecResult(read_cmd, observed={"text": secret}),
                "clipboard.write": ExecResult(write_cmd, observed={"ok": True}),
            }
        )
        brain, provider, _, _ = _make_brain(
            [
                "clipboard.read\n",
                f'clipboard.write "{secret}"\n',
                'done "ok"\n',
            ],
            can_clipboard=True,
            executor=ex,
        )
        res = await brain.run("handle clipboard")
        assert res.status == "done"
        # Turn 2 sees explicit clipboard.read feedback, NOT in history message.
        m2, _ = provider.calls[1]
        assert secret in m2[-1].content
        assert secret not in m2[1].content
        assert secret not in m2[2].content
        # Turn 3 history does NOT retain the written clipboard secret.
        m3, _ = provider.calls[2]
        assert secret not in m3[-2].content
        assert secret not in m3[-3].content
        assert format_turn_outcome(os_outcomes=["clipboard.read=ok (27 chars)"]) == "clipboard.read=ok (27 chars)"

    asyncio.run(run())
