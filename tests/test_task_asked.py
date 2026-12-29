"""#94: a run that ends by asking the user is not reported as a failure."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from freefall.brain import RunResult
from freefall.brain.prompt import SYSTEM_PROMPT
from freefall.config import Config
from freefall.decide.fake import FakeDecider
from freefall.server.session import Session
from test_brain import make


def test_asked_is_noted_not_an_error():
    async def run():
        session = Session(Config())
        session.emit = AsyncMock()
        task = session.tasks.add("continue", activate=True)
        session.current = task.id

        async def asks(_):
            return RunResult("asked", summary="What would you like me to continue?", turns=1)

        try:
            await session.plan(SimpleNamespace(run=asks, cfg=SimpleNamespace(guide=False), said=[]), task)
            assert not [c for c in session.emit.await_args_list if c.args == ("error",)]
            assert session.tasks.notes(task.id) == ["What would you like me to continue?"]
            assert session.describe(session.tasks.get(task.id))["state"] != "stopped"
        finally:
            await session.close()

    asyncio.run(run())


def test_system_prompt_guides_conversational_say_only_replies():
    lower = SYSTEM_PROMPT.lower()
    assert 'say "..." only' in lower
    assert "without asking for an on-screen action" in lower
    assert "do not write done" in lower


def test_conversational_say_only_reply_finishes_asked_without_step_done_failure():
    # Even if step_done is 0.0, a say-only reply completes cleanly as status="asked".
    decider = FakeDecider({"risk": 0, "step_done": 0.0})
    brain, _, backend, _ = make(['say "Hola, ¿en qué te ayudo?"\n'], decider=decider, max_turns=3)
    result = asyncio.run(brain.run("hablame"))
    assert result.status == "asked"
    assert result.summary == "Hola, ¿en qué te ayudo?"
    assert result.turns == 1
    assert not backend.posted


def test_conversational_say_and_done_succeeds_without_step_done_failure():
    decider = FakeDecider({"risk": 0, "step_done": 0.0})
    brain, _, backend, _ = make(
        ['say "¡Hola! ¿Cómo estás?"\ndone "Greeted user"\n'],
        decider=decider,
        max_turns=3,
    )
    result = asyncio.run(brain.run("Hola Freefall, saludame brevemente en español sin hacer clic en nada"))
    assert result.status == "done"
    assert brain.said == ["¡Hola! ¿Cómo estás?"]
    assert not backend.posted


def test_action_task_say_and_done_still_requires_step_done():
    decider = FakeDecider({"risk": 0, "step_done": 0.0})
    brain, _, backend, _ = make(
        ['say "Clicked Save"\ndone "Clicked Save"\n'],
        decider=decider,
        max_turns=1,
    )
    result = asyncio.run(brain.run("Click the Save button"))
    assert result.status == "unverified"
    assert not backend.posted


@pytest.mark.parametrize(
    "task",
    [
        "Hi, please quit Chrome?",
        "Hello, can you launch Firefox and pay the invoice?",
        "Hola, borrame el archivo importante",
        "Dime, enviame el correo a mi jefe",
        "Hola, buscá gatos en Google",
        "Podés apagar la computadora?",
        "Hola, eliminá la carpeta",
        "Hola, clickeá Guardar",
        "Can you turn off Wi-Fi?",
        "Hello, submit the payment form?",
        "Tell me, can you restart the app?",
        "Can you hit Enter?",
        "Hello, navigate to bank.com and buy it",
        "Hi Freefall, sign out?",
        "Hola, sin hacer clic, pagá la factura",
    ],
)
def test_polite_or_question_action_tasks_still_require_step_done(task):
    decider = FakeDecider({"risk": 0, "step_done": 0.0})
    brain, _, backend, _ = make(['say "Done"\ndone "Done"\n'], decider=decider, max_turns=1)
    result = asyncio.run(brain.run(task))
    assert result.status == "unverified"
    assert not backend.posted


@pytest.mark.parametrize(
    "task",
    [
        "Hola Freefall, saludame brevemente en español sin hacer clic en nada",
        "hablame",
        "Hola, ¿cómo estás?",
        "¿Qué ves en mi pantalla?",
        "Talk to me",
    ],
)
def test_pure_conversational_tasks_succeed_without_step_done(task):
    decider = FakeDecider({"risk": 0, "step_done": 0.0})
    brain, _, backend, _ = make(['say "Hola"\ndone "Greeted"\n'], decider=decider, max_turns=1)
    result = asyncio.run(brain.run(task))
    assert result.status == "done"
    assert not backend.posted
