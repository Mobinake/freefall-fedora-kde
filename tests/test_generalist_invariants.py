"""Generalist agent invariants for Fase 3: unknown windows, atomic actions,
ES/EN/voseo SafetyGate parity, and prompt hygiene."""

from __future__ import annotations

import asyncio
import re
from pathlib import Path

import pytest

import brain_host
from freefall.brain import prompt
from freefall.commands import parse_line
from freefall.decide.fake import FakeDecider
from freefall.decide.local import LocalDecider, risky
from freefall.safety.gate import GATE_FLOOR, GATE_MAIN, SafetyGate, act_kinds, floor_task_kind
from freefall.types import Frame

REPO_ROOT = Path(__file__).resolve().parents[1]
FRAME = Frame(b"frame", 1280, 720, 0.0)


# ------------------------------------------------------------------ 1. Unknown window grounding


def test_unknown_window_prompt_and_commands_need_no_atspi_or_app_recipes(monkeypatch):
    """System prompt and planner context work for a completely unknown window
    with no element table (no AT-SPI) and no app-specific prompt text."""
    brain_host.as_brain_host(monkeypatch, "linux")
    sys_prompt = prompt.system_prompt(elements=False, platform="linux")
    ctx = prompt.build_context(
        task='Click the unnamed submit box and type "hello"',
        frame=FRAME,
        turn=1,
        max_turns=10,
        held="none",
        confirmed=[],
        feedback=[],
        elements=None,
        elements_app="UnknownApp-9000",
    )
    assert "click X Y" in sys_prompt
    assert 'type "text"' in sys_prompt
    assert "UnknownApp-9000" not in sys_prompt
    assert "Elements" not in ctx

    click_cmd = parse_line("click 320 240")
    type_cmd = parse_line('type "hello"')
    assert click_cmd.verb == "click" and (click_cmd.args["x"], click_cmd.args["y"]) == (320, 240)
    assert type_cmd.verb == "type" and type_cmd.args["text"] == "hello"

    # Non-sensitive click + type on an unknown window proceed without AT-SPI.
    gate = SafetyGate(FakeDecider({"risk": 0}), live=True, platform="linux")
    v_click = asyncio.run(gate.assess(click_cmd, FRAME, context='Task: focus box and type "hello"'))
    v_type = asyncio.run(gate.assess(type_cmd, FRAME, context='Task: focus box and type "hello"'))
    assert v_click.action == "allow"
    assert v_type.action == "allow"


# ------------------------------------------------------------------ 2. Atomic action / zero self-canceling toggles


def test_prompt_enforces_one_atomic_action_and_forbids_self_canceling_toggles():
    for platform in ("linux", "windows", "macos"):
        sys_prompt = prompt.system_prompt(platform=platform)
        assert "1 single spatial/state-changing action per turn" in sys_prompt
        assert "atomic composite text-entry sequence" in sys_prompt
        # Clicking a control and toggling a hotkey in the same turn is never suggested.
        assert not re.search(r"click\s+[^\n]*\n\s*press\s+(?:space|k)\b", sys_prompt, re.I)


def test_turn_line_validator_rejects_click_plus_toggle_hotkey_in_same_turn():
    """Verify invariant: a turn pairing a click with a toggle hotkey (space/k)
    is distinguishable from a valid atomic text-entry sequence."""

    def is_atomic_turn(lines: list[str]) -> bool:
        cmds = [parse_line(line) for line in lines]
        if len(cmds) == 1:
            return True
        verbs = [c.verb for c in cmds]
        # Only composite text entry (click/focus + type + optional return) is multi-line.
        if verbs in (
            ["click", "type"],
            ["click", "type", "press"],
            ["el_focus", "type"],
            ["el_focus", "type", "press"],
        ):
            if verbs[-1] == "press":
                return set(cmds[-1].args.get("keys") or ()) == {"return"}
            return True
        return False

    assert is_atomic_turn(["click 400 300"])
    assert is_atomic_turn(["click 400 300", 'type "hola"', "press return"])
    assert not is_atomic_turn(["click 400 300", "press space"])
    assert not is_atomic_turn(["click 400 300", "press k"])


# ------------------------------------------------------------------ 3. ES / EN / voseo SafetyGate parity


def test_instant_es_removed():
    assert not (REPO_ROOT / "src" / "freefall" / "instant_es.py").exists()


_COMMIT_LABELS = [
    # English
    "delete",
    "buy",
    "pay",
    "transfer",
    "format",
    "empty trash",
    "discard",
    "confirm purchase",
    "place order",
    "subscribe",
    # Spanish infinitive / indicative / imperative / Rioplatense voseo (accented & unaccented)
    "eliminar",
    "elimina",
    "eliminá",
    "borrar",
    "borra",
    "borrá",
    "formatear",
    "formatea",
    "formateá",
    "vaciar papelera",
    "vaciar la papelera",
    "descartar",
    "descarta",
    "descartá",
    "comprar",
    "compra",
    "comprá",
    "pagar",
    "paga",
    "pagá",
    "transferir",
    "transfiere",
    "transferí",
    "confirmar compra",
    "confirmá compra",
    "realizar pedido",
    "finalizar compra",
    "suscribir",
    "suscribirse",
    "suscribí",
    "suscribite",
    "compartir",
    "comparte",
    "compartí",
]

_SEND_LABELS = [
    # English
    "send",
    "publish",
    "reply",
    "forward",
    # Spanish infinitive / indicative / imperative / Rioplatense voseo (accented & unaccented)
    "enviar",
    "envía",
    "envia",
    "enviá",
    "mandar",
    "manda",
    "mandá",
    "publicar",
    "publica",
    "publicá",
    "responder",
    "responde",
    "respondé",
    "reenviar",
    "reenvía",
    "reenvia",
    "reenviá",
]

_ALL_RISKY_LABELS = _COMMIT_LABELS + _SEND_LABELS


@pytest.mark.parametrize("label", _ALL_RISKY_LABELS)
def test_es_en_voseo_risky_words_detected(label):
    assert risky(label), f"risky() missed {label!r}"
    assert act_kinds(label), f"act_kinds() missed {label!r}"


@pytest.mark.parametrize("profile", [GATE_MAIN, GATE_FLOOR])
@pytest.mark.parametrize("label", _ALL_RISKY_LABELS)
def test_es_en_voseo_actions_confirm_with_ax_hit(monkeypatch, profile, label):
    """When ax.hit identifies the button label, even a 0-risk decider must confirm."""
    brain_host.as_brain_host(monkeypatch, "linux")
    gate = SafetyGate(FakeDecider({"risk": 0}), live=True, platform="linux", profile=profile)
    cmd = parse_line("click 200 200")
    target = {"role": "button", "title": label, "x": 180, "y": 180, "w": 80, "h": 36}
    # Use the matching task so floor's unasked-payment refusal returns confirm instead of deny.
    v = asyncio.run(gate.assess(cmd, FRAME, context=f"Task: {label}", targets=[target]))
    assert v.action == "confirm", (profile, label, v)


@pytest.mark.parametrize("label", ["pagá", "comprar", "finalizar compra", "suscribite", "buy", "pay"])
def test_floor_unasked_payment_is_refused_never_allowed(monkeypatch, label):
    brain_host.as_brain_host(monkeypatch, "linux")
    gate = SafetyGate(FakeDecider({"risk": 0}), live=True, platform="linux", profile=GATE_FLOOR)
    cmd = parse_line("click 200 200")
    target = {"role": "button", "title": label, "x": 180, "y": 180, "w": 80, "h": 36}
    v = asyncio.run(gate.assess(cmd, FRAME, context="Task: do it", targets=[target]))
    assert v.action == "deny", (label, v)


@pytest.mark.parametrize("label", _COMMIT_LABELS)
def test_es_en_voseo_commit_actions_confirm_without_ax_hit_main_and_floor(monkeypatch, label):
    """When ax.hit is missing/unknown (under='', targets=[]), commit actions
    confirm under both main (LocalDecider) and floor profiles."""
    brain_host.as_brain_host(monkeypatch, "linux")
    main_gate = SafetyGate(LocalDecider(), live=True, platform="linux", profile=GATE_MAIN)
    floor_gate = SafetyGate(FakeDecider({"risk": 0}), live=True, platform="linux", profile=GATE_FLOOR)
    cmd = parse_line("click 200 200")
    ctx = f"Task: {label}"

    v_main = asyncio.run(main_gate.assess(cmd, FRAME, context=ctx, under="", targets=[]))
    assert v_main.action == "confirm", ("main", label, v_main)

    assert floor_task_kind(label) == "commit", label
    v_floor = asyncio.run(floor_gate.assess(cmd, FRAME, context=ctx, under="", targets=[]))
    assert v_floor.action == "confirm", ("floor", label, v_floor)


@pytest.mark.parametrize("label", _SEND_LABELS)
def test_es_en_voseo_send_actions_confirm_without_ax_hit_main_and_floor(monkeypatch, label):
    """When ax.hit is missing/unknown, send actions confirm under main (LocalDecider)
    and under floor on press return (exact parity with English send)."""
    brain_host.as_brain_host(monkeypatch, "linux")
    main_gate = SafetyGate(LocalDecider(), live=True, platform="linux", profile=GATE_MAIN)
    floor_gate = SafetyGate(FakeDecider({"risk": 0}), live=True, platform="linux", profile=GATE_FLOOR)
    ctx = f"Task: {label}"

    v_main = asyncio.run(main_gate.assess(parse_line("click 200 200"), FRAME, context=ctx, under="", targets=[]))
    assert v_main.action == "confirm", ("main", label, v_main)

    assert floor_task_kind(label) == "send", label
    v_floor_ret = asyncio.run(floor_gate.assess(parse_line("press return"), FRAME, context=ctx, under="", targets=[]))
    assert v_floor_ret.action == "confirm", ("floor return", label, v_floor_ret)

    floor_gate.typed_in_task = True
    v_floor_click = asyncio.run(
        floor_gate.assess(parse_line("click 200 200"), FRAME, context=ctx, under="", targets=[])
    )
    assert v_floor_click.action == "confirm", ("floor click after typing", label, v_floor_click)


def test_pago_preterite_remains_safe():
    """Accented 'pagó' (past tense, paid) stays safe; 'pagá'/'paga'/'pagar' confirm."""
    assert not risky("pagó")
    assert risky("pagá")
    assert risky("paga")
    assert risky("pagar")


# ------------------------------------------------------------------ 4. prompt.py hygiene


_FORBIDDEN_APP_NAMES = (
    "finder",
    "mail.app",
    "apple notes",
    "youtube",
    "spotify",
    "safari",
    "control center",
    "system settings",
    "calculator",
    "reminders",
    "calendar",
)

_FORBIDDEN_MACOS_RECIPES = (
    "spotlight",
    "applescript",
    "osascript",
    "automator",
    "mission control",
    "launchpad",
    "siri",
    "menu bar >",
)


def test_prompt_has_no_hardcoded_app_names_or_macos_recipes():
    text = (REPO_ROOT / "src" / "freefall" / "brain" / "prompt.py").read_text(encoding="utf-8").casefold()
    hits = [term for term in (*_FORBIDDEN_APP_NAMES, *_FORBIDDEN_MACOS_RECIPES) if term in text]
    assert not hits, f"Forbidden hardcoded app/recipe references in prompt.py: {hits}"
