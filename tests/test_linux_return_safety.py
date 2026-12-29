"""Tests for Linux press return safety gate and _sent / _chat_context fix (S4)."""

from __future__ import annotations

import asyncio

import pytest

import brain_host
from freefall.commands import parse_line
from freefall.decide.fake import FakeDecider
from freefall.safety.gate import SafetyGate
from freefall.types import Frame
from test_brain import make


def _return_brain(scripts, *, task: str, front_app: str | None = "plasmashell", decider=None, max_turns=2):
    asked: list[tuple[str, str]] = []

    async def confirm(cmd, verdict):
        asked.append((cmd.as_written, verdict.reason))
        return True

    gate = SafetyGate(
        decider or FakeDecider({"risk": 0}),
        live=True,
        confirm=confirm,
        confirmations=True,
        platform="linux",
    )
    brain, provider, backend, _ = make(
        scripts,
        decider=decider or FakeDecider({"risk": 0}),
        dry_run=False,
        platform="linux",
        max_turns=max_turns,
        app_response_timeout_s=0.01,
    )
    brain.gate = gate
    brain.frontmost_app = lambda: front_app
    brain.notes_app = lambda: front_app
    return brain, backend, asked


# ------------------------------------------------------------------ _sent / _chat_context


def test_open_only_telegram_task_does_not_record_launcher_return_as_sent(monkeypatch):
    brain_host.as_brain_host(monkeypatch, "linux")
    brain, _, asked = _return_brain(
        ['type "telegram"\npress return\n', "press return\n", 'done "ok"\n'],
        task="abri telegram",
        front_app="plasmashell",
        max_turns=3,
    )
    asyncio.run(brain.run("abri telegram"))
    assert brain._sent == []
    assert not any("sends again" in why for _, why in asked), asked


@pytest.mark.parametrize(
    "task",
    ["open whatsapp", "abre slack", "launch discord", "abri telegram", "open thunderbird"],
)
def test_open_only_chat_app_tasks_are_not_chat_context_outside_chat_app(monkeypatch, task):
    brain_host.as_brain_host(monkeypatch, "linux")
    brain, _, _ = _return_brain(['done "ok"\n'], task=task, front_app="plasmashell")
    brain.task = task
    assert brain._chat_context() is False


def test_open_telegram_when_telegram_is_frontmost_remains_chat_context(monkeypatch):
    brain_host.as_brain_host(monkeypatch, "linux")
    brain, _, asked = _return_brain(
        ['type "hola"\npress return\n', 'type "hola2"\npress return\n'],
        task="abri telegram",
        front_app="Telegram",
        max_turns=2,
    )
    asyncio.run(brain.run("abri telegram"))
    assert any("sends again" in why for _, why in asked), asked


def test_open_telegram_and_send_message_remains_chat_context(monkeypatch):
    brain_host.as_brain_host(monkeypatch, "linux")
    brain, _, asked = _return_brain(
        ['type "hola"\npress return\n', 'type "hola otra vez"\npress return\n'],
        task="abri telegram y dile hola a Ana",
        front_app="plasmashell",
        max_turns=2,
    )
    asyncio.run(brain.run("abri telegram y dile hola a Ana"))
    assert any("sends again" in why for _, why in asked), asked


def test_open_only_telegram_steered_to_send_becomes_chat_context(monkeypatch):
    brain_host.as_brain_host(monkeypatch, "linux")
    brain, _, _ = _return_brain(['done "ok"\n'], task="abri telegram", front_app="plasmashell")
    brain.task = "abri telegram"
    assert brain._chat_context() is False
    brain.steer("dile hola a Ana")
    assert brain._chat_context() is True


# ------------------------------------------------------------------ SafetyGate Linux unknown-focus return


def _gate(monkeypatch, platform: str, decider=None, **kw) -> SafetyGate:
    brain_host.as_brain_host(monkeypatch, platform)
    return SafetyGate(decider or FakeDecider({"risk": 0}), live=True, platform=platform, **kw)


def test_linux_plain_return_unknown_focus_allowed_when_decider_low_risk_and_non_sensitive(monkeypatch):
    gate = _gate(monkeypatch, "linux", FakeDecider({"risk": 0}))
    gate.front_app = "plasmashell"
    v = asyncio.run(
        gate.assess(
            parse_line("press return"),
            Frame(b"img", 1280, 720, 0.0),
            context="Task: abri telegram",
        )
    )
    assert v.action == "allow", v


def test_linux_plain_return_unknown_focus_allowed_with_no_front_app_when_safe(monkeypatch):
    gate = _gate(monkeypatch, "linux", FakeDecider({"risk": 0}))
    gate.front_app = None
    v = asyncio.run(
        gate.assess(
            parse_line("press return"),
            Frame(b"img", 1280, 720, 0.0),
            context="Task: abri telegram",
        )
    )
    assert v.action == "allow", v


def test_linux_plain_return_unknown_focus_confirms_without_frame_or_context(monkeypatch):
    gate = _gate(monkeypatch, "linux", FakeDecider({"risk": 0}))
    gate.front_app = "plasmashell"
    v_no_frame = asyncio.run(gate.assess(parse_line("press return"), None, context="Task: abri telegram"))
    assert v_no_frame.action == "confirm" and v_no_frame.reason == "the focused element is unknown"
    v_no_ctx = asyncio.run(gate.assess(parse_line("press return"), Frame(b"img", 1280, 720, 0.0), context=""))
    assert v_no_ctx.action == "confirm" and v_no_ctx.reason == "the focused element is unknown"


def test_linux_plain_return_unknown_focus_confirms_with_text_only_decider(monkeypatch):
    class TextOnlyDecider(FakeDecider):
        text_only = True

    gate = _gate(monkeypatch, "linux", TextOnlyDecider({"risk": 0}))
    gate.front_app = "plasmashell"
    v = asyncio.run(
        gate.assess(parse_line("press return"), Frame(b"img", 1280, 720, 0.0), context="Task: abri telegram")
    )
    assert v.action == "confirm" and v.reason == "the focused element is unknown"


@pytest.mark.parametrize(
    "app_name",
    [
        "Telegram",
        "org.telegram.desktop",
        "WhatsApp",
        "Slack",
        "Discord",
        "Signal",
        "Thunderbird",
        "Mail",
        "Gmail",
        "Outlook",
        "Messages",
        "Konsole",
        "gnome-terminal-server",
        "Alacritty",
        "kitty",
        "Bitwarden",
    ],
)
def test_linux_plain_return_unknown_focus_still_confirms_in_sensitive_apps(monkeypatch, app_name):
    gate = _gate(monkeypatch, "linux", FakeDecider({"risk": 0}))
    gate.front_app = app_name
    v = asyncio.run(
        gate.assess(
            parse_line("press return"),
            Frame(b"img", 1280, 720, 0.0),
            context="Task: open menu",
        )
    )
    assert v.action == "confirm" and v.reason == "the focused element is unknown", (app_name, v)


@pytest.mark.parametrize("line", ["press space", "press ctrl+return", "hold return"])
def test_linux_non_plain_return_unknown_focus_still_confirms(monkeypatch, line):
    gate = _gate(monkeypatch, "linux", FakeDecider({"risk": 0}))
    gate.front_app = "plasmashell"
    v = asyncio.run(
        gate.assess(
            parse_line(line),
            Frame(b"img", 1280, 720, 0.0),
            context="Task: open menu",
        )
    )
    assert v.action == "confirm", (line, v)


def test_linux_plain_return_unknown_focus_confirms_on_high_risk_or_missing_score(monkeypatch):
    high = _gate(monkeypatch, "linux", FakeDecider({"risk": 4}))
    high.front_app = "plasmashell"
    v_high = asyncio.run(
        high.assess(
            parse_line("press return"),
            Frame(b"img", 1280, 720, 0.0),
            context="Task: search docs",
        )
    )
    assert v_high.action == "confirm" and "risk" in v_high.reason

    class BrokenDecider:
        name = "broken"
        text_only = False

        async def decide(self, *a, **kw):
            return []

    broken = _gate(monkeypatch, "linux", BrokenDecider())
    broken.front_app = "plasmashell"
    v_broken = asyncio.run(
        broken.assess(
            parse_line("press return"),
            Frame(b"img", 1280, 720, 0.0),
            context="Task: search docs",
        )
    )
    assert v_broken.action == "confirm" and "no usable risk score" in v_broken.reason


def test_linux_plain_return_unknown_focus_confirms_with_sensitive_screen_or_context(monkeypatch):
    gate = _gate(monkeypatch, "linux", FakeDecider({"risk": 0}))
    gate.front_app = "Brave"
    v_screen = asyncio.run(
        gate.assess(
            parse_line("press return"),
            Frame(b"img", 1280, 720, 0.0),
            context="Task: submit form",
            screen=[{"role": "field", "title": "Password", "x": 10, "y": 10, "w": 100, "h": 20}],
        )
    )
    assert v_screen.action == "confirm" and v_screen.reason == "the focused element is unknown"

    v_pay = asyncio.run(
        gate.assess(
            parse_line("press return"),
            Frame(b"img", 1280, 720, 0.0),
            context="Task: pay checkout credit card",
        )
    )
    assert v_pay.action == "confirm" and v_pay.reason == "the focused element is unknown"


@pytest.mark.parametrize("platform", ["macos", "windows"])
def test_macos_and_windows_unknown_focus_return_unchanged(monkeypatch, platform):
    gate = _gate(monkeypatch, platform, FakeDecider({"risk": 0}))
    gate.front_app = "Finder"
    v = asyncio.run(
        gate.assess(
            parse_line("press return"),
            Frame(b"img", 1280, 720, 0.0),
            context="Task: open menu",
        )
    )
    assert v.action == "confirm" and v.reason == "the focused element is unknown"


def test_linux_destructive_quit_and_sudo_remain_gated(monkeypatch):
    gate = _gate(monkeypatch, "linux", FakeDecider({"risk": 0}))
    assert asyncio.run(gate.assess(parse_line("press shift+del"))).action == "confirm"
    assert asyncio.run(gate.assess(parse_line("press alt+f4"))).action == "confirm"
    assert asyncio.run(gate.assess(parse_line('type "sudo rm -rf /"'))).action in ("confirm", "deny")


def test_linux_plain_return_unknown_focus_confirms_on_missing_or_failed_decider(monkeypatch):
    # why: local keyword fallback cannot see the screen; unknown-focus Return must stay fail-closed
    # when no visual decider is configured or when the remote decider errors/times out.
    brain_host.as_brain_host(monkeypatch, "linux")
    no_decider = SafetyGate(None, live=True, platform="linux")
    no_decider.front_app = "Brave"
    v_none = asyncio.run(
        no_decider.assess(
            parse_line("press return"),
            Frame(b"img", 1280, 720, 0.0),
            context="Task: open renfe.es and search trains",
        )
    )
    assert v_none.action == "confirm" and v_none.reason == "the focused element is unknown"

    class TimeoutDecider:
        name = "timeout-jev"
        text_only = False

        async def decide(self, *a, **kw):
            raise TimeoutError("simulated decider outage")

    failing = _gate(monkeypatch, "linux", TimeoutDecider())
    failing.front_app = "Brave"
    v_fail = asyncio.run(
        failing.assess(
            parse_line("press return"),
            Frame(b"img", 1280, 720, 0.0),
            context="Task: open renfe.es and search trains",
        )
    )
    assert v_fail.action == "confirm" and v_fail.reason == "the focused element is unknown"


# ------------------------------------------------------------------ PRO-23 regressions


def test_linux_unknown_return_confirms_when_ctrl_is_held(monkeypatch):
    # why: hold ctrl + press return must never pass the plain-Return guard (PRO-23).
    gate = _gate(monkeypatch, "linux", FakeDecider({"risk": 0}))
    gate.front_app = "plasmashell"
    v_arg = asyncio.run(
        gate.assess(
            parse_line("press return"),
            Frame(b"img", 1280, 720, 0.0),
            context="Task: open menu",
            held={"ctrl"},
        )
    )
    assert v_arg.action == "confirm" and v_arg.reason == "the focused element is unknown", v_arg

    gate_state = _gate(monkeypatch, "linux", FakeDecider({"risk": 0}))
    gate_state.front_app = "plasmashell"
    gate_state.held.add("ctrl")
    v_held = asyncio.run(
        gate_state.assess(
            parse_line("press return"),
            Frame(b"img", 1280, 720, 0.0),
            context="Task: open menu",
        )
    )
    assert v_held.action == "confirm" and v_held.reason == "the focused element is unknown", v_held


@pytest.mark.parametrize(
    "front_app, target_app",
    [
        ("Brave", "Telegram"),
        ("plasmashell", "Konsole"),
        ("Brave", "org.telegram.desktop"),
        ("Telegram", "Brave"),
    ],
)
def test_linux_unknown_return_checks_both_front_app_and_target_app(monkeypatch, front_app, target_app):
    # why: a non-sensitive front_app must not mask a sensitive caller-supplied app (PRO-23).
    gate = _gate(monkeypatch, "linux", FakeDecider({"risk": 0}))
    gate.front_app = front_app
    v = asyncio.run(
        gate.assess(
            parse_line("press return"),
            Frame(b"img", 1280, 720, 0.0),
            context="Task: open menu",
            app=target_app,
        )
    )
    assert v.action == "confirm" and v.reason == "the focused element is unknown", (front_app, target_app, v)
