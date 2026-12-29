"""Spanish instant commands: matched locally in ~1 ms without a model call,
and routed through `instant.plan()` and `SafetyGate` unchanged."""

from __future__ import annotations

import asyncio
import unicodedata

import pytest

from brain_host import as_brain_host
from freefall import instant
from freefall.commands import Command, parse_line
from freefall.safety.gate import SafetyGate


@pytest.mark.parametrize(
    "text, kind, extra",
    [
        # Scroll (tuteo, voseo, infinitive, accents, punctuation)
        ("baja", "scroll", dict(dy=360)),
        ("¡Bajá!", "scroll", dict(dy=360)),
        ("bajar", "scroll", dict(dy=360)),
        ("baja un poco", "scroll", dict(dy=120)),
        ("bajá un poquito, por favor.", "scroll", dict(dy=120)),
        ("desliza abajo", "scroll", dict(dy=360)),
        ("deslizá hacia abajo", "scroll", dict(dy=360)),
        ("baja mucho", "scroll", dict(dy=960)),
        ("bajá 4", "scroll", dict(dy=480)),
        ("sube", "scroll", dict(dy=-360)),
        ("¡Subí!", "scroll", dict(dy=-360)),
        ("arriba", "scroll", dict(dy=-360)),
        ("subí un poco", "scroll", dict(dy=-120)),
        ("hasta abajo", "scroll", dict(pages=5.0)),
        ("al final", "scroll", dict(pages=5.0)),
        ("arriba de todo", "scroll", dict(pages=-5.0)),
        ("bajá una página", "scroll", dict(pages=1.0)),
        ("sube media página", "scroll", dict(pages=-0.5)),
        ("página abajo", "scroll", dict(pages=1.0)),
        # Tabs & zoom
        ("siguiente pestaña", "press", dict(keys=("control", "tab"))),
        ("pestaña anterior", "press", dict(keys=("control", "shift", "tab"))),
        ("cierra pestaña", "press", dict(keys=("control", "w"))),
        ("cerrá esta pestaña", "press", dict(keys=("control", "w"))),
        ("cerrar la pestaña", "press", dict(keys=("control", "w"))),
        ("acerca", "press", dict(keys=("control", "="))),
        ("acercá", "press", dict(keys=("control", "="))),
        ("aleja", "press", dict(keys=("control", "-"))),
        ("alejá", "press", dict(keys=("control", "-"))),
        # Browser-only shortcuts (Firefox)
        ("nueva pestaña", "press", dict(keys=("control", "t"))),
        ("abrí una pestaña", "press", dict(keys=("control", "t"))),
        ("recarga", "press", dict(keys=("control", "r"))),
        ("actualizá la página", "press", dict(keys=("control", "r"))),
        ("volvé", "press", dict(keys=("alt", "left"))),
        ("regresá", "press", dict(keys=("alt", "left"))),
        ("adelante", "press", dict(keys=("alt", "right"))),
        ("avanzá", "press", dict(keys=("alt", "right"))),
        ("buscá en esta página", "press", dict(keys=("control", "f"))),
        # Editing shortcuts (global)
        ("copia", "press", dict(keys=("control", "c"))),
        ("copiá eso", "press", dict(keys=("control", "c"))),
        ("pega", "press", dict(keys=("control", "v"))),
        ("pegá acá", "press", dict(keys=("control", "v"))),
        ("corta", "press", dict(keys=("control", "x"))),
        ("cortá eso", "press", dict(keys=("control", "x"))),
        ("deshacé", "press", dict(keys=("control", "z"))),
        ("rehacer", "press", dict(keys=("control", "shift", "z"))),
        ("seleccioná todo", "press", dict(keys=("control", "a"))),
        # Quick open
        ("abre Firefox", "open", dict(text="Firefox")),
        ("abrí Telegram", "open", dict(text="Telegram")),
        ("abrir Kate", "open", dict(text="Kate")),
        ("entrá a github.com", "open", dict(text="https://github.com")),
        ("andá a wikipedia.org.", "open", dict(text="https://wikipedia.org")),
        ("abrí la carpeta Descargas", "open", dict(text="Descargas")),
    ],
)
def test_spanish_positive_commands_match(text, kind, extra):
    intent = instant.match(text, platform="linux", app="Firefox")
    assert intent is not None and intent.kind == kind, text
    for k, v in extra.items():
        assert getattr(intent, k) == v, (text, k, getattr(intent, k), v)


@pytest.mark.parametrize(
    "text",
    [
        # Compound multi-step phrases that must stay on the planner
        "abre Firefox y busca noticias",
        "abrí Configuración para cambiar el tema",
        "entrá a gmail y escribí un correo",
        "baja y haz click en enviar",
        "cerrá esta pestaña luego abre otra",
        "copia eso después pégalo",
        "abre Telegram o Signal",
        "abrí la carpeta Descargas, por favor, y busca el pdf",
        "entrá a youtube.com y pon música",
        "abrí una pestaña con github",
        # Ambiguous / imperative / quoted phrases that must go to the model
        "¡Deshaz eso!",
        "¿Puedes volver atrás?",
        "busca Jev en esta página",
        '"copiá"',
        "abrí la barra de herramientas",
        "otra vez",  # no prior scroll
        "un poco más",  # no prior scroll
        "más abajo",  # no prior scroll
        "más arriba",  # no prior scroll
        "baja 500",  # exceeds MAX_NOTCHES
    ],
)
def test_spanish_negative_and_compound_clauses_return_none(text):
    assert instant.match(text, platform="linux", app="Firefox") is None, text


def test_spanish_browser_only_respects_non_browser_app():
    for phrase in ("abrí una pestaña", "recargá", "volvé", "avanzá", "buscá en esta página"):
        assert instant.match(phrase, platform="linux", app="Kate") is None, phrase
        assert instant.match(phrase, platform="linux", app=None) is None, phrase
    # Editing commands stay global outside browsers.
    assert instant.match("copiá", platform="linux", app="Kate").keys == ("control", "c")
    assert instant.match("pegá", platform="linux", app=None).keys == ("control", "v")
    assert instant.match("deshacé", platform="linux", app="Kate").keys == ("control", "z")


def test_spanish_decomposed_nfd_accents_match():
    for phrase, keys in (
        ("abrí una pestaña", ("control", "t")),
        ("cerrá esta pestaña", ("control", "w")),
        ("volvé atrás", ("alt", "left")),
        ("deshacé", ("control", "z")),
    ):
        decomposed = unicodedata.normalize("NFD", phrase)
        assert decomposed != phrase
        intent = instant.match(decomposed, platform="linux", app="Firefox")
        assert intent is not None and intent.keys == keys, phrase


def test_spanish_repeat_commands_within_window():
    last = (100.0, 0, 360)
    assert instant.match("otra vez", last_scroll=last, now=105.0) == instant.Intent("repeat", dx=0, dy=360, scale=1.0)
    assert instant.match("de nuevo", last_scroll=last, now=110.0) == instant.Intent("repeat", dx=0, dy=360, scale=1.0)
    assert instant.match("un poco más", last_scroll=last, now=102.0) == instant.Intent(
        "repeat", dx=0, dy=360, scale=0.5
    )
    assert instant.match("más abajo", last_scroll=(100.0, 0, -360), now=103.0) == instant.Intent(
        "repeat", dx=0, dy=360, scale=1.0
    )
    assert instant.match("más arriba", last_scroll=last, now=103.0) == instant.Intent(
        "repeat", dx=0, dy=-360, scale=1.0
    )
    assert instant.match("un poco más abajo", last_scroll=(100.0, 0, -360), now=103.0) == instant.Intent(
        "repeat", dx=0, dy=360, scale=0.5
    )
    assert instant.match("otra vez", last_scroll=last, now=116.0) is None


def test_spanish_open_home_folder_resolution(tmp_path):
    home = tmp_path / "home"
    (home / "Proyectos").mkdir(parents=True)
    intent = instant.match("abrí la carpeta Proyectos", platform="macos", home=home)
    assert intent == instant.Intent("open", text="~/Proyectos")


def test_spanish_intents_plan_and_respect_safety_gate(monkeypatch):
    as_brain_host(monkeypatch, "linux")
    gate = SafetyGate(platform="linux", confirmations=True, confirm_close=True)

    # Close tab still requires confirmation under SafetyGate.
    close_intent = instant.match("cerrá esta pestaña", platform="linux", app="Firefox")
    close_lines = instant.plan(close_intent, 1280, 800)
    assert close_lines == ["press control+w"]
    close_cmd = parse_line(close_lines[0], width=1280, height=800)
    assert isinstance(close_cmd, Command)
    assert asyncio.run(gate.check(close_cmd)).action == "confirm"

    # Safe navigation and editing intents pass through plan() and SafetyGate.
    for phrase in ("bajá", "copiá", "siguiente pestaña", "recargá"):
        intent = instant.match(phrase, platform="linux", app="Firefox")
        lines = instant.plan(intent, 1280, 800)
        assert len(lines) == 1
        cmd = parse_line(lines[0], width=1280, height=800)
        assert isinstance(cmd, Command)
        assert asyncio.run(gate.check(cmd)).action == "allow", phrase


@pytest.mark.parametrize(
    "text",
    [
        "entrá a github.com sin cerrar esto",
        "abrí Kate sin guardar",
        "abre Firefox antes",
        "abrí Terminal hasta ver algo",
        "abre Firefox mientras carga",
        "entrá a github.com ni cierres",
        "abre Chrome no Firefox",
    ],
)
def test_spanish_compound_negation_and_temporal_clauses_return_none(text):
    assert instant.match(text, platform="linux", app="Firefox") is None, text
