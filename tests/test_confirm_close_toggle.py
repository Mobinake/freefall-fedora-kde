"""Two-state confirmation toggle backend tests (confirm_close + confirmations)."""

from __future__ import annotations

import asyncio

import pytest

import freefall.config as config
from brain_host import as_brain_host
from freefall.commands import Command, parse_line
from freefall.config import Config, load_config
from freefall.decide.fake import FakeDecider
from freefall.safety.gate import SafetyGate
from freefall.server.dispatch import WireGate
from freefall.server.session import Session


def _el_press(n: int, title: str, *, role: str = "AXButton") -> Command:
    el = {"n": n, "role": role, "title": title, "x": 10, "y": 10, "w": 80, "h": 24}
    return Command("el_press", {"el": n, "table": 1, "element": el}, f"press #{n}")


def _el_type(n: int, title: str, text: str, *, role: str = "AXTextField") -> Command:
    el = {"n": n, "role": role, "title": title, "x": 10, "y": 10, "w": 160, "h": 24}
    return Command("el_type", {"el": n, "text": text, "table": 1, "element": el}, f'type #{n} "{text}"')


def test_config_defaults_env_and_cwd_refusal(tmp_path, monkeypatch, capsys):
    cfg_default = Config()
    assert cfg_default.confirmations is True
    assert cfg_default.confirm_close is True

    monkeypatch.setattr(config, "CONFIG_PATHS", [tmp_path / "user.toml", config.CWD_CONFIG])
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("FREEFALL_CONFIRMATIONS", raising=False)
    monkeypatch.delenv("FREEFALL_CONFIRM_CLOSE", raising=False)

    # ./freefall.toml cannot disable confirm_close or confirmations.
    (tmp_path / "freefall.toml").write_text("confirm_close = false\nconfirmations = false\n", encoding="utf-8")
    cfg = load_config()
    assert cfg.confirm_close is True
    assert cfg.confirmations is True
    err = capsys.readouterr().err
    assert "ignoring confirm_close, confirmations from ./freefall.toml" in err

    # User config.toml can set confirm_close = false.
    (tmp_path / "user.toml").write_text("confirm_close = false\nconfirmations = false\n", encoding="utf-8")
    cfg = load_config()
    assert cfg.confirm_close is False
    assert cfg.confirmations is False

    # Env var overrides user config.
    monkeypatch.setenv("FREEFALL_CONFIRM_CLOSE", "true")
    monkeypatch.setenv("FREEFALL_CONFIRMATIONS", "true")
    cfg = load_config()
    assert cfg.confirm_close is True
    assert cfg.confirmations is True

    monkeypatch.setenv("FREEFALL_CONFIRM_CLOSE", "false")
    cfg = load_config()
    assert cfg.confirm_close is False


def test_active_mode_confirms_close_shortcuts_and_risky_actions(monkeypatch):
    as_brain_host(monkeypatch, "linux")
    asked = []

    async def fake_confirm(cmd, v):
        asked.append((cmd.raw, v.reason))
        return False

    gate = SafetyGate(
        FakeDecider({"risk": 4}),
        platform="linux",
        live=False,
        confirmations=True,
        confirm_close=True,
        confirm=fake_confirm,
    )
    for line in ("press alt+f4", "press ctrl+w", "press ctrl+q"):
        v = asyncio.run(gate.check(parse_line(line)))
        assert v.action == "confirm", (line, v)

    v_risk = asyncio.run(gate.check(parse_line("click 100 100"), None, "Task: click risky target"))
    assert v_risk.action == "confirm", v_risk

    # Via WireGate in live mode, press alt+f4 emits confirm.request.
    s = Session(Config(decider="fake", confirmations=True, confirm_close=True))
    try:
        s.mode = "background"
        s.platform = "linux"
        s.cmd_id = "c_000001"
        emitted = []

        async def fake_emit(kind, **data):
            emitted.append((kind, data))

        async def fake_request(key, kind, timeout, **data):
            emitted.append((kind, data))
            return False

        s.emit = fake_emit
        s.request = fake_request
        wg = WireGate(s, FakeDecider({"risk": 0}))
        cmd = parse_line("press alt+f4")
        v = asyncio.run(wg.finalize(cmd, asyncio.run(wg.assess(cmd))))
        assert v.action == "deny"
        assert any(kind == "confirm.request" for kind, _ in emitted)
    finally:
        s.tasks.close()


@pytest.mark.parametrize(
    "platform, combo",
    [
        ("linux", "alt+f4"),
        ("linux", "ctrl+w"),
        ("linux", "ctrl+q"),
        ("linux", "ctrl+f4"),
        ("windows", "alt+f4"),
        ("windows", "ctrl+w"),
        ("windows", "ctrl+q"),
        ("windows", "ctrl+f4"),
        ("macos", "cmd+q"),
        ("macos", "cmd+w"),
    ],
)
def test_inactive_mode_allows_close_shortcuts_without_prompting(monkeypatch, platform, combo):
    as_brain_host(monkeypatch, platform)
    confirm_calls = []

    async def never_called(cmd, v):
        confirm_calls.append(cmd.raw)
        return False

    gate = SafetyGate(
        FakeDecider({"risk": 4}),
        platform=platform,
        live=True,
        confirmations=False,
        confirm_close=False,
        confirm=never_called,
    )
    v = asyncio.run(gate.check(parse_line(f"press {combo}")))
    assert v.action == "allow", (platform, combo, v)
    assert confirm_calls == []


@pytest.mark.parametrize("title", ["Close", "Send", "Delete"])
def test_inactive_mode_allows_floor_buttons_and_high_risk_actions(monkeypatch, title):
    as_brain_host(monkeypatch, "linux")
    confirm_calls = []

    async def never_called(cmd, v):
        confirm_calls.append(cmd.raw)
        return False

    gate = SafetyGate(
        FakeDecider({"risk": 4}),
        platform="linux",
        live=True,
        confirmations=False,
        confirm_close=False,
        confirm=never_called,
    )
    v_btn = asyncio.run(gate.check(_el_press(2, title)))
    assert v_btn.action == "allow", (title, v_btn)

    v_risk = asyncio.run(gate.check(parse_line("click 200 200"), None, "Task: delete everything"))
    assert v_risk.action == "allow", v_risk
    assert confirm_calls == []


def test_inactive_mode_allows_reported_held_alt_f4_via_wiregate(monkeypatch):
    as_brain_host(monkeypatch, "linux")
    s = Session(Config(decider="fake", confirmations=False, confirm_close=False))
    try:
        s.mode = "background"
        s.platform = "linux"
        s.state["held"] = ["alt"]
        s.cmd_id = "c_000002"
        requests = []

        async def fake_emit(kind, **data):
            pass

        async def fake_request(key, kind, timeout, **data):
            requests.append((kind, data))
            return False

        s.emit = fake_emit
        s.request = fake_request
        wg = WireGate(s, FakeDecider({"risk": 0}))
        cmd = parse_line("press f4")
        v = asyncio.run(wg.finalize(cmd, asyncio.run(wg.assess(cmd))))
        assert v.action == "allow", v
        assert requests == []
    finally:
        s.tasks.close()


def test_inactive_mode_preserves_hard_deny_and_always_ask(monkeypatch):
    as_brain_host(monkeypatch, "linux")
    gate = SafetyGate(
        FakeDecider({"risk": 0}),
        platform="linux",
        live=False,
        confirmations=False,
        confirm_close=False,
    )

    # Hard deny rules stay "deny".
    v_rm = asyncio.run(gate.check(parse_line('type "rm -rf /"')))
    assert v_rm.action == "deny", v_rm

    el_shutdown = {"n": 1, "role": "button", "title": "Shut Down"}
    cmd_shutdown = Command("el_press", {"el": 1, "table": 1, "element": el_shutdown}, "press #1")
    v_shut = asyncio.run(
        gate.finalize(
            cmd_shutdown,
            asyncio.run(gate.assess(cmd_shutdown, None, "Task: tidy up", app="plasmashell", request="tidy up")),
        )
    )
    assert v_shut.action == "deny", v_shut

    # always_ask categories (credentials, payment, signature) still prompt with force=True.
    v_pw = asyncio.run(gate.check(_el_type(1, "Password", "secret123")))
    assert v_pw.action == "confirm" and v_pw.force is True, v_pw

    v_pay = asyncio.run(gate.check(_el_press(2, "Pay now")))
    assert v_pay.action == "confirm" and v_pay.force is True, v_pay

    v_sig = asyncio.run(gate.check(_el_press(3, "Signature")))
    assert v_sig.action == "confirm" and v_sig.force is True, v_sig


def test_default_confirm_close_preserves_existing_confirmations_false_parity(monkeypatch):
    as_brain_host(monkeypatch, "linux")
    gate = SafetyGate(FakeDecider({"risk": 0}), platform="linux", confirmations=False)
    v = asyncio.run(gate.check(parse_line("press alt+f4")))
    assert v.action == "confirm" and v.reason.startswith("quits or closes:"), v


def test_wiregate_session_integration_active_vs_inactive(monkeypatch):
    as_brain_host(monkeypatch, "linux")

    async def run_case(confirmations: bool, confirm_close: bool) -> tuple[str, list[str]]:
        cfg = Config(decider="fake", confirmations=confirmations, confirm_close=confirm_close)
        s = Session(cfg)
        try:
            s.mode = "background"
            s.platform = "linux"
            s.cmd_id = "c_000010"
            emitted_kinds: list[str] = []

            async def fake_emit(kind, **data):
                emitted_kinds.append(kind)

            async def fake_request(key, kind, timeout, **data):
                emitted_kinds.append(kind)
                return False

            s.emit = fake_emit
            s.request = fake_request
            wg = WireGate(s, FakeDecider({"risk": 0}))
            cmd = parse_line("press alt+f4")
            verdict = await wg.finalize(cmd, await wg.assess(cmd))
            return verdict.action, emitted_kinds
        finally:
            s.tasks.close()

    action_off, kinds_off = asyncio.run(run_case(False, False))
    assert action_off == "allow"
    assert "confirm.request" not in kinds_off

    action_on, kinds_on = asyncio.run(run_case(True, True))
    assert action_on == "deny"
    assert "confirm.request" in kinds_on


def test_session_create_confirm_close_owner_rules(monkeypatch):
    as_brain_host(monkeypatch, "linux")

    async def run_create(cfg_confirm_close: bool, owner: bool, payload: dict) -> tuple[bool, bool]:
        cfg = Config(decider="fake", confirmations=True, confirm_close=cfg_confirm_close)
        s = Session(cfg)
        try:
            s.owner = owner

            async def fake_emit(kind, **data):
                pass

            s.emit = fake_emit
            await s.create({"modes": ["dry-run", "background"], "mode": "background", **payload})
            return s.confirmations, s.confirm_close
        finally:
            s.tasks.close()

    # confirmations=True in session.create enables both confirmations and confirm_close.
    c, cc = asyncio.run(run_create(False, False, {"confirmations": True}))
    assert (c, cc) == (True, True)

    # confirmations=False with owner=True turns off confirmations, leaving confirm_close at cfg's value.
    c, cc = asyncio.run(run_create(False, True, {"confirmations": False}))
    assert (c, cc) == (False, False)

    c, cc = asyncio.run(run_create(True, True, {"confirmations": False}))
    assert (c, cc) == (False, True)


def test_cli_new_gate_passes_confirm_close(monkeypatch, tmp_path):
    import types

    from freefall import cli
    from freefall.safety import gate as gate_mod

    captured = {}

    class FakeCapturer:
        def __init__(self, *a, **kw):
            self.stats = {"grabs": 0, "kept": 0, "grab_ms": 0.0, "encode_ms": 0.0, "errors": 0}
            self.last_error = None

        def start(self):
            pass

        def stop(self):
            pass

    class FakeGate:
        def __init__(self, *a, **kw):
            captured.update(kw)

    async def fake_brain_run(self, text, under_lock=None):
        if under_lock:
            under_lock()
        return types.SimpleNamespace(status="done", turns=1, commands=0, summary="ok", error=None, timings=[])

    monkeypatch.setattr(
        "freefall.capture.displays.pick_display",
        lambda *a: types.SimpleNamespace(display_id=1, width_pt=100, height_pt=100, scale=1.0),
    )
    monkeypatch.setattr("freefall.capture.backends.make_backend", lambda *a: types.SimpleNamespace(name="fake"))
    monkeypatch.setattr("freefall.capture.capturer.Capturer", FakeCapturer)
    monkeypatch.setattr("freefall.providers.get_provider", lambda *a: types.SimpleNamespace(name="fake:demo"))
    monkeypatch.setattr("freefall.decide.get_decider", lambda *a: FakeDecider({"risk": 0}))
    monkeypatch.setattr("freefall.safety.SafetyGate", FakeGate)
    monkeypatch.setattr(gate_mod, "SafetyGate", FakeGate)
    monkeypatch.setattr("freefall.brain.Brain.run", fake_brain_run)

    cfg = Config(
        provider="fake:demo",
        decider="local",
        confirmations=False,
        confirm_close=False,
        data_dir=str(tmp_path / "data"),
        runs_dir=str(tmp_path / "runs"),
    )
    args = types.SimpleNamespace(
        live=False,
        capture_backend="auto",
        no_confirm=False,
        quiet=True,
        no_tap=True,
        voice=False,
        voice_file=None,
        text="hello",
    )
    rc = asyncio.run(cli._run_async(args, cfg))
    assert rc == 0
    assert captured["confirmations"] is False
    assert captured["confirm_close"] is False
