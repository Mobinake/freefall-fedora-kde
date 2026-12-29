"""Phase 1 brain-control tests: prompt hygiene, config, providers, barrier, fast paths."""

from __future__ import annotations

import asyncio
import json
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from PIL import Image

from freefall import config
from freefall.act.events import HeldState
from freefall.brain.loop import Brain, BrainConfig
from freefall.brain.prompt import system_prompt
from freefall.capture.ring import FrameRing
from freefall.clock import SessionClock
from freefall.config import CWD_CONFIG, Config, ConfigError, fields, load_config
from freefall.decide.fake import FakeDecider
from freefall.live import interactions
from freefall.providers.base import Message, ProviderError
from freefall.providers.deepseek import DeepSeekProvider, THINKING_HEADROOM
from freefall.providers.gemini import GeminiProvider, thinking_for_effort
from freefall.providers.openai_responses import OpenAIResponses, REASONING_HEADROOM as OPENAI_HEADROOM
from freefall.providers.openrouter import OpenRouterProvider, REASONING_HEADROOM as OR_HEADROOM
from freefall.providers.fake import FakeProvider
from freefall.safety.gate import SafetyGate, Verdict
from freefall.safety.killswitch import KillSwitch
from freefall.server.session import Session
from freefall.telemetry import VisualRingBuffer
from freefall.types import Frame


def _make_jpeg(width: int, height: int) -> bytes:
    buf = BytesIO()
    Image.new("RGB", (width, height), (40, 80, 120)).save(buf, format="JPEG")
    return buf.getvalue()


def _make_frame(width: int = 1920, height: int = 1080) -> Frame:
    return Frame(_make_jpeg(width, height), width, height, 0.0)


# ------------------------------------------------------------------ prompt


@pytest.mark.parametrize("can_open", [False, True])
@pytest.mark.parametrize("elements", [False, True])
def test_linux_prompt_hygiene_and_universal_principles(can_open: bool, elements: bool):
    text = system_prompt("pixels", platform="linux", can_open=can_open, elements=elements)
    low = text.lower()
    forbidden = (
        "finder",
        "control center",
        "macos",
        "batch confident short actions",
        "youtube",
        "udm=2",
        "mail compose",
        "cmd+option+v",
        "in notes,",
    )
    for term in forbidden:
        assert term not in low, f"unexpected app/OS recipe {term!r} in linux prompt"
    # No standalone Mail app instructions or hardcoded YouTube seek shortcuts.
    assert " mail " not in low
    assert "j (10 seconds" not in low
    assert "l (10 seconds" not in low
    assert "digit 1-9" not in low
    # Universal single-action + atomic text-entry rule.
    assert "1 single spatial/state-changing action per turn" in text
    assert "atomic composite text-entry sequence" in text
    # Last-click ring / no-effect guidance.
    assert "last-click ring" in low
    assert "inspect" in low


def test_macos_open_prompt_drops_app_specific_recipes():
    text = system_prompt("pixels", platform="macos", app_client=True, elements=True)
    low = text.lower()
    for term in ("finder", "in notes,", "control center", "youtube", "mail compose", "batch confident short actions"):
        assert term not in low, f"unexpected recipe {term!r} in macos prompt"


# ------------------------------------------------------------------ config


def test_config_defaults_and_cwd_refusal(tmp_path, monkeypatch, capsys):
    cfg = Config()
    assert cfg.reasoning_effort == "low"
    assert cfg.enable_fast_paths is False
    assert config.FREEFALL_ENVS["FREEFALL_REASONING_EFFORT"] == "reasoning_effort"
    assert config.FREEFALL_ENVS["FREEFALL_ENABLE_FAST_PATHS"] == "enable_fast_paths"
    assert "reasoning_effort" in config._CWD_CONFIG_REFUSED
    assert "enable_fast_paths" in config._CWD_CONFIG_REFUSED

    monkeypatch.setattr(config, "CONFIG_PATHS", [tmp_path / "none.toml", CWD_CONFIG])
    monkeypatch.chdir(tmp_path)
    for f in fields(Config):
        monkeypatch.delenv(f"FREEFALL_{f.name.upper()}", raising=False)
    (tmp_path / "freefall.toml").write_text(
        'reasoning_effort = "medium"\nenable_fast_paths = true\nring_size = 4\n',
        encoding="utf-8",
    )
    loaded = load_config()
    assert loaded.reasoning_effort == "low"
    assert loaded.enable_fast_paths is False
    assert loaded.ring_size == 4
    err = capsys.readouterr().err
    assert "reasoning_effort" in err
    assert "enable_fast_paths" in err


@pytest.mark.parametrize("value", ["off", "low", "medium", " LOW ", "Off"])
def test_reasoning_effort_valid_values(tmp_path, monkeypatch, value: str):
    monkeypatch.delenv("FREEFALL_REASONING_EFFORT", raising=False)
    path = tmp_path / "cfg.toml"
    path.write_text(f'reasoning_effort = "{value}"\n', encoding="utf-8")
    assert load_config(path).reasoning_effort == value.strip().lower()


@pytest.mark.parametrize("value", ["", "none", "minimal", "high", "xhigh", "turbo"])
def test_reasoning_effort_invalid_values_rejected(tmp_path, monkeypatch, value: str):
    monkeypatch.delenv("FREEFALL_REASONING_EFFORT", raising=False)
    path = tmp_path / "cfg.toml"
    path.write_text(f'reasoning_effort = "{value}"\n', encoding="utf-8")
    with pytest.raises(ConfigError, match="reasoning_effort"):
        load_config(path)


def test_env_overrides_for_reasoning_effort_and_fast_paths(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "CONFIG_PATHS", [tmp_path / "none.toml"])
    monkeypatch.setenv("FREEFALL_REASONING_EFFORT", "medium")
    monkeypatch.setenv("FREEFALL_ENABLE_FAST_PATHS", "true")
    cfg = load_config()
    assert cfg.reasoning_effort == "medium"
    assert cfg.enable_fast_paths is True


# ------------------------------------------------------------ interactions


def test_interactions_respects_max_edge_1920_and_config():
    assert interactions.MAX_EDGE == 1920
    frame = _make_frame(1920, 1080)
    # Default fit_frame keeps a 1920x1080 JPEG untouched instead of capping at 1280.
    assert interactions.fit_frame(frame) == frame.jpeg

    cfg_1920 = SimpleNamespace(
        max_edge=1920,
        api_key=lambda _v: "fake-key",
        base_url=lambda _v: "https://generativelanguage.googleapis.com/v1beta",
    )
    backend_1920 = interactions.create("gemini-live-duplex-1", cfg_1920)
    assert backend_1920.max_edge == 1920

    cfg_1280 = SimpleNamespace(
        max_edge=1280,
        api_key=lambda _v: "fake-key",
        base_url=lambda _v: "https://generativelanguage.googleapis.com/v1beta",
    )
    backend_1280 = interactions.create("gemini-live-duplex-1", cfg_1280)
    assert backend_1280.max_edge == 1280
    with Image.open(BytesIO(interactions.fit_frame(frame, backend_1280.max_edge))) as im:
        assert max(im.size) == 1280


# --------------------------------------------------------------- providers


class _FakeStreamResp:
    def __init__(self, status_code: int, body: bytes = b"", lines: list[str] | None = None):
        self.status_code = status_code
        self.is_success = 200 <= status_code < 300
        self._body = body
        self._lines = lines or []
        self.headers = {"content-type": "text/event-stream"}

    async def aread(self) -> bytes:
        return self._body

    async def aiter_lines(self):
        for line in self._lines:
            yield line

    async def aclose(self) -> None:
        return None


def test_openrouter_reasoning_payloads_and_400_fallback():
    msgs = [Message("user", "click ok")]
    p_low = OpenRouterProvider("m", "k", "https://openrouter.ai/api/v1", reasoning_effort="low")
    body_low = p_low.payload(msgs, (), 600)
    assert body_low["reasoning"] == {"effort": "low", "exclude": True}
    assert body_low["max_tokens"] == 600 + OR_HEADROOM

    p_med = OpenRouterProvider("m", "k", "https://openrouter.ai/api/v1", reasoning_effort="medium")
    body_med = p_med.payload(msgs, (), 600)
    assert body_med["reasoning"] == {"effort": "medium", "exclude": True}
    assert body_med["max_tokens"] == 600 + OR_HEADROOM

    p_off = OpenRouterProvider("m", "k", "https://openrouter.ai/api/v1", reasoning_effort="off")
    body_off = p_off.payload(msgs, (), 600)
    assert body_off["reasoning"] == {"enabled": False}
    assert body_off["max_tokens"] == 600

    # Mandatory reasoning fallback on HTTP 400 when effort="off".
    calls = 0

    async def fake_super_stream(self, messages, *, images=(), tools=(), max_tokens=800):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise ProviderError("HTTP 400 from openrouter.ai: Reasoning is mandatory for this model")
        yield 'done "ok"\n'

    async def run():
        with patch("freefall.providers.openai_compatible.OpenAICompatibleProvider.stream", new=fake_super_stream):
            out = "".join([chunk async for chunk in p_off.stream(msgs, max_tokens=600)])
        return out

    assert asyncio.run(run()) == 'done "ok"\n'
    assert calls == 2
    assert p_off.reasoning_required is True
    assert p_off.payload(msgs, (), 600)["reasoning"] == {"effort": "low", "exclude": True}


def test_deepseek_reasoning_payloads_and_400_fallback():
    msgs = [Message("user", "click ok")]
    p_off = DeepSeekProvider("deepseek-flash", "k", "https://api.deepseek.com", reasoning_effort="off")
    assert p_off.payload(msgs, (), 600)["thinking"] == {"type": "disabled"}
    assert p_off.payload(msgs, (), 600)["max_tokens"] == 600

    p_low = DeepSeekProvider("deepseek-flash", "k", "https://api.deepseek.com", reasoning_effort="low")
    body_low = p_low.payload(msgs, (), 600)
    assert body_low["thinking"] == {"type": "enabled"}
    assert body_low["max_tokens"] == 600 + THINKING_HEADROOM

    calls = 0

    async def fake_super_stream(self, messages, *, images=(), tools=(), max_tokens=800):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise ProviderError("HTTP 400 from api.deepseek.com: unknown parameter thinking")
        yield 'done "ok"\n'

    async def run():
        with patch("freefall.providers.openai_compatible.OpenAICompatibleProvider.stream", new=fake_super_stream):
            out = "".join([chunk async for chunk in p_low.stream(msgs, max_tokens=600)])
        return out

    assert asyncio.run(run()) == 'done "ok"\n'
    assert calls == 2
    assert p_low.thinking_unsupported is True
    assert "thinking" not in p_low.payload(msgs, (), 600)


def test_gemini_thinking_mapping_and_400_fallback():
    assert thinking_for_effort("gemini-2.5-flash", "off") == {"thinkingBudget": 0}
    assert thinking_for_effort("gemini-2.5-flash", "low") == {"thinkingBudget": 512}
    assert thinking_for_effort("gemini-2.5-flash", "medium") == {"thinkingBudget": 1024}
    assert thinking_for_effort("gemini-3.5-flash-lite", "off") == {"thinkingLevel": "minimal"}
    assert thinking_for_effort("gemini-3.5-flash-lite", "low") == {"thinkingLevel": "low"}
    assert thinking_for_effort("gemini-3.5-flash-lite", "medium") == {"thinkingLevel": "medium"}
    assert thinking_for_effort("gemini-3.8-flash", "off") == {"thinkingLevel": "low"}
    assert thinking_for_effort("gemini-4-hydrogen", "medium") == {"thinkingLevel": "medium"}

    provider = GeminiProvider("gemini-3.5-flash-lite", "k", "https://generativelanguage.googleapis.com/v1beta", reasoning_effort="medium")
    assert provider.thinking == {"thinkingLevel": "medium"}
    seen_payloads: list[dict] = []

    async def fake_sse_json(url, *, headers, payload, timing, base_url, model_spec):
        seen_payloads.append(json.loads(json.dumps(payload)))
        if len(seen_payloads) == 1:
            raise ProviderError("HTTP 400 from generativelanguage.googleapis.com: invalid thinkingConfig")
        yield {"candidates": [{"content": {"parts": [{"text": 'done "ok"\n'}]}}]}

    async def run():
        with patch("freefall.providers.gemini.sse_json", new=fake_sse_json):
            return "".join([chunk async for chunk in provider.stream([Message("user", "hi")], max_tokens=500)])

    assert asyncio.run(run()) == 'done "ok"\n'
    assert len(seen_payloads) == 2
    assert seen_payloads[0]["generationConfig"]["thinkingConfig"] == {"thinkingLevel": "medium"}
    assert "thinkingConfig" not in seen_payloads[1]["generationConfig"]
    assert provider.thinking is None


def test_openai_responses_reasoning_payload_and_400_fallback():
    msgs = [Message("user", "hi")]
    p_off = OpenAIResponses("gpt-6-luna", api_key="k", reasoning_effort="off")
    body_off = p_off._build_body(msgs, (), (), 600)
    assert "reasoning" not in body_off
    assert body_off["max_output_tokens"] == 600

    p_med = OpenAIResponses("gpt-6-luna", api_key="k", reasoning_effort="medium")
    body_med = p_med._build_body(msgs, (), (), 600)
    assert body_med["reasoning"] == {"effort": "medium"}
    assert body_med["max_output_tokens"] == 600 + OPENAI_HEADROOM

    sent_bodies: list[dict] = []

    class _FakeClient:
        def build_request(self, method, url, *, headers, json):
            sent_bodies.append(dict(json))
            return httpx.Request(method, url, headers=headers, json=json)

        async def send(self, req, *, stream=True):
            if len(sent_bodies) == 1:
                return _FakeStreamResp(400, b'{"error":{"message":"Unsupported parameter: reasoning"}}')
            completed = {
                "type": "response.completed",
                "response": {"usage": {"input_tokens": 10, "output_tokens": 4}},
            }
            delta = {"type": "response.output_text.delta", "delta": 'done "ok"\n'}
            return _FakeStreamResp(
                200,
                lines=[f"data: {json.dumps(delta)}", f"data: {json.dumps(completed)}", "data: [DONE]"],
            )

    async def run():
        with patch("freefall.providers.openai_responses._http.client", return_value=_FakeClient()):
            with patch("freefall.providers.openai_responses._http.finish_later"):
                return "".join([chunk async for chunk in p_med.stream(msgs, max_tokens=600)])

    assert asyncio.run(run()) == 'done "ok"\n'
    assert len(sent_bodies) == 2
    assert sent_bodies[0]["reasoning"] == {"effort": "medium"}
    assert "reasoning" not in sent_bodies[1]
    assert p_med.reasoning_unsupported is True


# ---------------------------------------------- post-confirmation barrier


def test_post_confirmation_barrier_discards_remaining_actions(tmp_path):
    from freefall.act.executor import ExecResult

    class _ConfirmingGate(SafetyGate):
        async def assess(self, cmd, frame, context, **kw):
            if cmd.verb == "click" and cmd.args["x"] == 100:
                return Verdict("confirm", "needs confirmation", force=True)
            return Verdict("allow", "ok")

    executed: list[str] = []

    class _FakeExecutor:
        def __init__(self):
            self.held = HeldState()

        async def execute(self, cmd, frame):
            executed.append(cmd.raw)
            return ExecResult(cmd)

        def release_all(self):
            return []

    async def confirm_yes(cmd, verdict):
        return True

    ring = FrameRing(4)
    ring.push(_make_frame(320, 240))
    vring = VisualRingBuffer(tmp_path, session_id="s_barrier")
    gate = _ConfirmingGate(FakeDecider({"risk": 0, "step_done": 1.0}), live=True, confirm=confirm_yes)
    brain = Brain(
        provider=FakeProvider(script=["click 100 100\nclick 200 200\n", 'done "ok"\n']),
        decider=FakeDecider({"risk": 0, "step_done": 1.0}),
        ring=ring,
        executor=_FakeExecutor(),
        gate=gate,
        clock=SessionClock(),
        killswitch=KillSwitch(),
        config=BrainConfig(max_turns=2, dry_run=False, show_events=False, platform="linux", app_client=True),
        visual_ring=vring,
    )
    brain.print = lambda *_a, **_kw: None
    result = asyncio.run(brain.run("perform confirmed click"))
    assert result.status != "error", result.error
    assert result.turns >= 1
    assert executed == ["click 100 100", 'done "ok"']
    assert "click 200 200" not in executed

    meta_path = tmp_path / "s_barrier" / "turn_01_meta.json"
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    reasons = [entry["reason"] for entry in meta["drop_reasons"]]
    assert "batch_barrier_skipped" in reasons
    skipped_raws = [entry["raw"] for entry in meta["drop_reasons"] if entry["reason"] == "batch_barrier_skipped"]
    assert "click 200 200" in skipped_raws


# ----------------------------------------------------------- fast paths


def test_enable_fast_paths_false_skips_instant_matching():
    async def run():
        cfg = Config(provider="fake:demo", decider="local", enable_fast_paths=False)
        session = Session(cfg)
        session.emit = AsyncMock()
        try:
            assert session.plain_request("scroll down") is True
            with patch("freefall.server.session.instant.match") as match_mock:
                session.start_instant = AsyncMock(return_value={"id": 999})
                await session.start("scroll down", mode="dry-run", user=True)
                match_mock.assert_not_called()
                session.start_instant.assert_not_called()
            if session.job is not None:
                await asyncio.gather(session.job, return_exceptions=True)
        finally:
            await session.close()

    asyncio.run(run())


def test_enable_fast_paths_true_uses_instant_matching():
    async def run():
        cfg = Config(provider="fake:demo", decider="local", enable_fast_paths=True)
        session = Session(cfg)
        session.emit = AsyncMock()
        try:
            assert session.plain_request("scroll down") is False
            session.start_instant = MagicMock(return_value={"id": 999})
            res = await session.start("scroll down", mode="dry-run", user=True)
            assert res == {"id": 999}
            session.start_instant.assert_called_once()
        finally:
            await session.close()

    asyncio.run(run())
