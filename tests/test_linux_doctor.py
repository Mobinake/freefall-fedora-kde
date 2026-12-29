"""Unit tests for Linux/Fedora KDE detection and `freefall doctor` behavior."""

from __future__ import annotations

import ctypes
import importlib
import os
import shutil
from types import SimpleNamespace

import msgpack
import pytest

from brain_host import as_brain_host

from freefall import cli, platforms
from freefall.brain import prompt
from freefall.config import Config
from freefall.point import wire
from freefall.providers import gemini_computer_use
from freefall.types import DisplayGeometry, Frame


def _which_both(name: str) -> str | None:
    return f"/usr/bin/{name}" if name in {"xdg-desktop-portal", "at-spi-bus-launcher"} else None


@pytest.mark.parametrize(
    ("sys_platform", "expected"),
    [
        ("linux", "linux"),
        ("linux2", "linux"),
        ("win32", "windows"),
        ("darwin", "macos"),
    ],
)
def test_local_platform(monkeypatch, sys_platform, expected):
    monkeypatch.setattr(platforms, "sys", SimpleNamespace(platform=sys_platform))
    assert platforms.local_platform() == expected


def test_perm_checks_linux_wayland_kde_all_ok(monkeypatch):
    monkeypatch.setenv("WAYLAND_DISPLAY", "wayland-0")
    monkeypatch.delenv("DISPLAY", raising=False)
    monkeypatch.setenv("XDG_CURRENT_DESKTOP", "KDE")
    monkeypatch.setenv("DBUS_SESSION_BUS_ADDRESS", "unix:path=/run/user/1000/bus")
    monkeypatch.setattr(ctypes, "CDLL", lambda name: object() if name == "libpipewire-0.3.so.0" else None)
    monkeypatch.setattr(shutil, "which", _which_both)
    monkeypatch.setattr(os.path, "isfile", lambda p: p == "/usr/libexec/xdg-desktop-portal-kde")

    rows = dict((name, (status, why)) for name, status, why in cli._perm_checks_linux())
    assert rows["Display session"][0] == "ok" and "Wayland" in rows["Display session"][1]
    assert rows["PipeWire"][0] == "ok"
    assert rows["Desktop portal"][0] == "ok" and "KDE" in rows["Desktop portal"][1]
    assert rows["Accessibility bus"][0] == "ok"
    assert cli.terminal_permission_fixes(cli._perm_checks_linux(), "Konsole") == []


def test_perm_checks_linux_reports_missing_deps_without_macos_links(monkeypatch):
    monkeypatch.setattr(cli.sys, "platform", "linux")
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    monkeypatch.delenv("DISPLAY", raising=False)
    monkeypatch.setenv("XDG_CURRENT_DESKTOP", "KDE")
    monkeypatch.delenv("DBUS_SESSION_BUS_ADDRESS", raising=False)

    def fail_cdll(_name):
        raise OSError("missing libpipewire")

    monkeypatch.setattr(ctypes, "CDLL", fail_cdll)
    monkeypatch.setattr(shutil, "which", lambda _name: None)
    monkeypatch.setattr(os.path, "isfile", lambda _p: False)

    perms = cli._perm_checks()
    rows = {name: (status, why) for name, status, why in perms}
    assert rows["Display session"][0] == "MISSING"
    assert rows["PipeWire"][0] == "MISSING" and "pipewire-libs" in rows["PipeWire"][1]
    assert rows["Desktop portal"][0] == "MISSING" and "xdg-desktop-portal-kde" in rows["Desktop portal"][1]
    assert rows["Accessibility bus"][0] == "MISSING" and "at-spi2-core" in rows["Accessibility bus"][1]

    fixes = cli.terminal_permission_fixes(perms, "Konsole")
    assert len(fixes) == 4
    assert all("x-apple.systempreferences:" not in fix for fix in fixes)


def test_perm_checks_linux_x11_and_missing_kde_portal_backend(monkeypatch):
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    monkeypatch.setenv("DISPLAY", ":0")
    monkeypatch.setenv("XDG_CURRENT_DESKTOP", "KDE")
    monkeypatch.delenv("DBUS_SESSION_BUS_ADDRESS", raising=False)
    monkeypatch.setattr(ctypes, "CDLL", lambda _name: object())
    monkeypatch.setattr(shutil, "which", _which_both)
    monkeypatch.setattr(os.path, "isfile", lambda _p: False)

    rows = {name: (status, why) for name, status, why in cli._perm_checks_linux()}
    assert rows["Display session"][0] == "ok" and "X11" in rows["Display session"][1]
    assert rows["Desktop portal"][0] == "limited" and "xdg-desktop-portal-kde" in rows["Desktop portal"][1]
    assert rows["Accessibility bus"][0] == "limited" and "DBUS_SESSION_BUS_ADDRESS" in rows["Accessibility bus"][1]


def test_doctor_runs_cleanly_on_linux(monkeypatch, capsys, tmp_path):
    monkeypatch.setattr(cli.sys, "platform", "linux")
    monkeypatch.setenv("WAYLAND_DISPLAY", "wayland-0")
    monkeypatch.setenv("XDG_CURRENT_DESKTOP", "KDE")
    monkeypatch.setenv("DBUS_SESSION_BUS_ADDRESS", "unix:path=/run/user/1000/bus")
    for env in (
        "OPENAI_API_KEY",
        "ANTHROPIC_API_KEY",
        "GEMINI_API_KEY",
        "OPENROUTER_API_KEY",
        "DEEPSEEK_API_KEY",
        "AI_GATEWAY_API_KEY",
    ):
        monkeypatch.delenv(env, raising=False)

    monkeypatch.setattr(ctypes, "CDLL", lambda _name: object())
    monkeypatch.setattr(shutil, "which", _which_both)
    real_isfile = os.path.isfile
    monkeypatch.setattr(
        os.path,
        "isfile",
        lambda p: (
            p == "/usr/libexec/xdg-desktop-portal-kde" if "portal" in str(p) or "at-spi" in str(p) else real_isfile(p)
        ),
    )
    monkeypatch.setattr(cli, "_port_open", lambda *_a: False)
    monkeypatch.setattr(cli, "chatgpt_plan_check", lambda _cfg: ("not used", None))
    monkeypatch.setattr(cli, "agent_accounts_check", lambda: [])

    async def no_local(_cfg):
        return [("ollama", "not running"), ("lmstudio", "not running"), ("vllm", "not running")]

    monkeypatch.setattr(cli, "_local_servers", no_local)

    def fail_run(*_a, **_kw):
        raise AssertionError("Linux doctor must not invoke /usr/bin/defaults or /usr/bin/security")

    monkeypatch.setattr(cli, "_run_quiet", fail_run)
    assert cli.app_selection() == (None, None)

    cfg = tmp_path / "config.toml"
    cfg.write_text('provider = "openrouter:google/gemini-3.1-flash-lite"\ndecider = "local"\n', encoding="utf-8")
    rc = cli.main(["doctor", "--config", str(cfg)])
    assert rc == 0
    out = capsys.readouterr().out
    assert "ModuleNotFoundError" not in out and "Quartz" not in out
    assert "x-apple.systempreferences:" not in out
    assert "freefall-linux" in out
    assert "start with freefall serve" in out
    assert "Freefall.app starts one by itself" not in out
    assert "Agent CLIs signed in on this computer" in out
    assert "~/.config/freefall/config.toml" in out


def test_build_context_unit_is_px_on_linux_and_pt_on_macos(monkeypatch):
    d = DisplayGeometry(display_id=1, x=0.0, y=0.0, width_pt=1920.0, height_pt=1080.0, scale=1.5, is_main=True)
    f = Frame(jpeg=b"", width=1920, height=1080, t=1.0, display=d)

    as_brain_host(monkeypatch, "linux")
    ctx_linux = prompt.build_context(
        task="test",
        frame=f,
        turn=1,
        max_turns=3,
        held="none",
        confirmed=[],
        feedback=[],
    )
    assert "1920x1080 px" in ctx_linux

    as_brain_host(monkeypatch, "macos")
    ctx_macos = prompt.build_context(
        task="test",
        frame=f,
        turn=1,
        max_turns=3,
        held="none",
        confirmed=[],
        feedback=[],
    )
    assert "1920x1080 pt" in ctx_macos


def test_gemini_clear_before_typing_and_wire_config_follow_platform(monkeypatch):
    as_brain_host(monkeypatch, "linux")
    lines = gemini_computer_use.action_to_lines(
        "type", {"x": 500, "y": 100, "text": "hi", "clear_before_typing": True}, width=1280, height=800
    )
    assert "press ctrl+a" in lines and "press cmd+a" not in lines
    assert msgpack.unpackb(wire.config("0.3.0"), raw=False)["platform"] == "linux"

    as_brain_host(monkeypatch, "macos")
    lines = gemini_computer_use.action_to_lines(
        "type", {"x": 500, "y": 100, "text": "hi", "clear_before_typing": True}, width=1280, height=800
    )
    assert "press cmd+a" in lines
    assert msgpack.unpackb(wire.config("0.3.0"), raw=False)["platform"] == "macos"


def test_live_prompt_uses_linux_and_ctrl_a(monkeypatch):
    import freefall.live.agent as live_agent

    monkeypatch.setattr(platforms, "sys", SimpleNamespace(platform="linux"))
    reloaded = importlib.reload(live_agent)
    try:
        assert "user's Linux." in reloaded.LIVE_PROMPT
        assert "press ctrl+a" in reloaded.LIVE_PROMPT
        assert "press cmd+a" not in reloaded.LIVE_PROMPT
    finally:
        monkeypatch.undo()
        importlib.reload(live_agent)


def test_linux_cli_guards_live_and_bench_live(monkeypatch, capsys, tmp_path):
    cfg = tmp_path / "config.toml"
    cfg.write_text('provider = "openai:gpt-6-luna"\ndecider = "local"\npii_redaction = "off"\n', encoding="utf-8")
    monkeypatch.setattr(cli.sys, "platform", "linux")
    assert (
        cli.main(["run", "--config", str(cfg), "--live", "--no-tap", "--provider", "openai:gpt-6-luna", "--text", "hi"])
        == 2
    )
    assert "freefall-linux" in capsys.readouterr().err

    monkeypatch.setenv("OPENAI_API_KEY", "test-only")
    assert (
        cli.main(
            ["run", "--config", str(cfg), "--live", "--yes-live", "--provider", "openai:gpt-6-luna", "--text", "hi"]
        )
        == 2
    )
    assert "freefall-linux" in capsys.readouterr().err

    assert cli.main(["bench", "live"]) == 2
    assert "macOS app" in capsys.readouterr().err

    notes = cli.serve_notes(Config(provider="fake:demo", decider="local", stt="whisper-local"))
    assert any("audio stays on this computer" in n for n in notes)
    monkeypatch.setattr(cli.sys, "platform", "darwin")
    notes_mac = cli.serve_notes(Config(provider="fake:demo", decider="local", stt="whisper-local"))
    assert any("audio stays on this Mac" in n for n in notes_mac)


def test_doctor_pii_redaction_check(monkeypatch):
    from freefall.capture import pii_redactor

    monkeypatch.setattr(pii_redactor, "runtime_available", lambda: True)
    monkeypatch.setattr(pii_redactor, "installed", lambda _spec: False)
    line, fix = cli.pii_redaction_check(Config(pii_redaction="off", pii_redaction_model="rfdetr:v11"))
    assert "off" in line and "rfdetr:v11" in line
    assert fix is None

    monkeypatch.setattr(
        pii_redactor,
        "problem",
        lambda spec: f"The PII redaction model {spec} is not installed. Run: freefall pii-model install {spec}",
    )
    line, fix = cli.pii_redaction_check(Config(pii_redaction="on", pii_redaction_model="rfdetr:v11"))
    assert "on" in line and "NOT READY" in line and "missing" in line
    assert fix is not None and "freefall pii-model install rfdetr:v11" in fix

    monkeypatch.setattr(pii_redactor, "installed", lambda _spec: True)
    monkeypatch.setattr(pii_redactor, "problem", lambda _spec: None)
    line, fix = cli.pii_redaction_check(Config(pii_redaction="on", pii_redaction_model="rfdetr:v11"))
    assert "on" in line and "installed" in line and "ready" in line
    assert fix is None


def test_perm_checks_linux_physical_takeover_ok_and_optional(monkeypatch, tmp_path):
    from pathlib import Path

    monkeypatch.setenv("WAYLAND_DISPLAY", "wayland-0")
    monkeypatch.setenv("XDG_CURRENT_DESKTOP", "KDE")
    monkeypatch.setenv("DBUS_SESSION_BUS_ADDRESS", "unix:path=/run/user/1000/bus")
    monkeypatch.setattr(ctypes, "CDLL", lambda name: object() if name == "libpipewire-0.3.so.0" else None)
    monkeypatch.setattr(shutil, "which", _which_both)
    monkeypatch.setattr(os.path, "isfile", lambda p: p == "/usr/libexec/xdg-desktop-portal-kde")

    fake_dev = tmp_path / "input"
    fake_dev.mkdir()
    ev0 = fake_dev / "event0"
    ev0.write_text("", encoding="utf-8")
    real_path_cls = Path
    monkeypatch.setattr(
        cli,
        "Path",
        lambda p: fake_dev if str(p) == "/dev/input" else real_path_cls(p),
    )

    monkeypatch.setattr(os, "access", lambda _p, _m: False)
    rows_opt = {name: (status, why) for name, status, why in cli._perm_checks_linux()}
    assert rows_opt["Physical takeover"][0] == "optional"
    assert "input" in rows_opt["Physical takeover"][1]
    assert cli.terminal_permission_fixes(cli._perm_checks_linux(), "Konsole") == []

    monkeypatch.setattr(os, "access", lambda p, _m: str(p).endswith("event0"))
    rows_ok = {name: (status, why) for name, status, why in cli._perm_checks_linux()}
    assert rows_ok["Physical takeover"][0] == "ok"
    assert "/dev/input/event*" in rows_ok["Physical takeover"][1]
    assert cli.terminal_permission_fixes(cli._perm_checks_linux(), "Konsole") == []
