"""Tests for KDE Plasma / Polkit / keyring entries in ADOPT_NEVER."""

import asyncio

import pytest

from brain_host import as_brain_host
from freefall.act.executor import Executor
from freefall.act.quartz import DryRunBackend
from freefall.brain import Brain, BrainConfig
from freefall.brain.loop import ADOPT_NEVER
from freefall.capture.ring import FrameRing
from freefall.clock import SessionClock
from freefall.commands import parse_line
from freefall.decide.fake import FakeDecider
from freefall.providers.fake import FakeProvider
from freefall.safety.gate import SafetyGate
from freefall.safety.killswitch import KillSwitch
from freefall.types import Frame
from test_brain import DISPLAY

KDE_ADOPT_NEVER_ENTRIES = (
    "polkit-kde-authentication-agent-1",
    "org.kde.polkit-kde-authentication-agent-1",
    "kwalletd6",
    "kwalletmanager5",
    "pinentry-qt",
    "pinentry-gtk-2",
    "pinentry-gnome3",
    "xdg-desktop-portal-kde",
)


class _StubFrontApp:
    def __init__(self, pid: int, bundle: str, name: str = "KDE Dialog"):
        self._pid = pid
        self._bundle = bundle
        self._name = name

    def front_pid(self) -> int:
        return self._pid

    def activate(self, pid: int) -> bool:
        return False

    def bundle_id(self, pid: int) -> str | None:
        return self._bundle if pid == self._pid else None

    def app_name(self, pid: int) -> str | None:
        return self._name if pid == self._pid else None


def _linux_brain(monkeypatch, *, front_app=None, confirm=None):
    as_brain_host(monkeypatch, "linux")
    clock = SessionClock()
    ring = FrameRing()
    ring.push(Frame(b"\xff\xd8jpeg", 1280, 831, clock.now(), display=DISPLAY))
    ks = KillSwitch()
    decider = FakeDecider({"risk": 0, "step_done": 0.9})
    gate = SafetyGate(decider, platform="linux", confirm=confirm, live=confirm is not None)
    executor = Executor(DryRunBackend(), clock, ks)
    brain = Brain(
        provider=FakeProvider(script='done "x"\n'),
        decider=decider,
        ring=ring,
        executor=executor,
        gate=gate,
        clock=clock,
        killswitch=ks,
        config=BrainConfig(max_turns=1, platform="linux"),
        printer=lambda msg: None,
        front_app=front_app,
    )
    return brain


def test_adopt_never_contains_all_kde_and_polkit_entries():
    assert all(entry == entry.lower() for entry in ADOPT_NEVER)
    for expected in KDE_ADOPT_NEVER_ENTRIES:
        assert expected in ADOPT_NEVER


@pytest.mark.parametrize(
    "bundle",
    [
        *KDE_ADOPT_NEVER_ENTRIES,
        "Polkit-KDE-Authentication-Agent-1",
        "KWalletd6",
        "Pinentry-Qt",
    ],
)
def test_ask_to_adopt_refuses_kde_dialogs_without_prompting(monkeypatch, bundle: str):
    prompts: list[tuple[str, str]] = []

    async def confirm(cmd, verdict):
        prompts.append((cmd.raw, verdict.reason))
        return True

    brain = _linux_brain(monkeypatch, front_app=_StubFrontApp(4242, bundle), confirm=confirm)
    brain._target_pending = True
    cmd = parse_line('type "secret"')

    reason = asyncio.run(brain._ask_to_adopt(cmd, 4242))

    assert reason == "adopt_never"
    assert prompts == []
    assert brain._refocus_target is None
