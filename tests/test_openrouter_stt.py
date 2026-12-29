"""OpenRouter speech-to-text (`openrouter:<model>`) support."""

from __future__ import annotations

import asyncio
from email import policy
from email.parser import BytesParser

import httpx
import pytest

from freefall import cli
from freefall.audio import stt as stt_mod
from freefall.config import Config
from freefall.safety import egress
from freefall.server import dispatch

MODEL = "openai/whisper-large-v3-turbo"
SPEC = f"openrouter:{MODEL}"
PCM = b"\x00\x00" * 1600
RATE = 16000


def _clear_openrouter_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.delenv("FREEFALL_OPENROUTER_BASE_URL", raising=False)


def test_make_stt_openrouter_resolves_model_and_base_url(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_openrouter_env(monkeypatch)
    rec = stt_mod.make_stt(SPEC, Config())
    assert isinstance(rec, stt_mod.OpenAITranscription)
    assert rec.vendor == "openrouter"
    assert rec.model == MODEL
    assert rec.name == SPEC
    assert rec.base_url == "https://openrouter.ai/api/v1"


def test_openrouter_stt_missing_key_raises_with_env_var_name(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_openrouter_env(monkeypatch)
    rec = stt_mod.make_stt(SPEC, Config())
    assert stt_mod.missing_key(rec)
    with pytest.raises(stt_mod.MissingSTTKey) as exc:
        asyncio.run(rec.transcribe(PCM, RATE))
    assert exc.value.vendor_label == "OpenRouter"
    assert "OPENROUTER_API_KEY" in str(exc.value)


@pytest.mark.parametrize("language,expected_lang", [("", None), ("es", b"es")])
def test_openrouter_stt_posts_multipart_and_strips_text(
    monkeypatch: pytest.MonkeyPatch, language: str, expected_lang: bytes | None
) -> None:
    _clear_openrouter_env(monkeypatch)
    secret = "sk-or-v1-synthetic-secret-value-12345"
    monkeypatch.setenv("OPENROUTER_API_KEY", secret)
    seen: dict[str, object] = {}

    def handler(req: httpx.Request) -> httpx.Response:
        seen["method"] = req.method
        seen["url"] = str(req.url)
        seen["auth"] = req.headers.get("authorization")
        header = f"Content-Type: {req.headers['content-type']}\r\n\r\n".encode("ascii")
        parts = BytesParser(policy=policy.default).parsebytes(header + req.content)
        fields = {part.get_param("name", header="content-disposition"): part for part in parts.iter_parts()}
        seen["model"] = fields["model"].get_payload(decode=True)
        seen["response_format"] = fields["response_format"].get_payload(decode=True)
        seen["filename"] = fields["file"].get_filename()
        seen["file_bytes"] = fields["file"].get_payload(decode=True)
        seen["language"] = fields["language"].get_payload(decode=True) if "language" in fields else None
        return httpx.Response(200, json={"text": " Hola, abre el navegador por favor. "})

    async def run() -> str:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as mock_client:
            monkeypatch.setattr(stt_mod._http, "client", lambda _: mock_client)
            rec = stt_mod.make_stt(SPEC, Config(stt_language=language))
            assert not stt_mod.missing_key(rec)
            return await rec.transcribe(PCM, RATE)

    assert asyncio.run(run()) == "Hola, abre el navegador por favor."
    assert seen["method"] == "POST"
    assert seen["url"] == "https://openrouter.ai/api/v1/audio/transcriptions"
    assert seen["auth"] == f"Bearer {secret}"
    assert seen["model"] == MODEL.encode("ascii")
    assert seen["response_format"] == b"json"
    assert seen["filename"] == "audio.wav"
    assert seen["file_bytes"] == stt_mod.pcm_to_wav(PCM, RATE)
    assert seen["language"] == expected_lang


def test_openrouter_stt_respects_base_url_override(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_openrouter_env(monkeypatch)
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-v1-synthetic-override-key-99")
    monkeypatch.setenv("FREEFALL_OPENROUTER_BASE_URL", "https://openrouter-proxy.example/api/v1/")
    seen: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(str(req.url))
        return httpx.Response(200, json={"text": " ok "})

    async def run() -> str:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as mock_client:
            monkeypatch.setattr(stt_mod._http, "client", lambda _: mock_client)
            return await stt_mod.make_stt(SPEC, Config()).transcribe(PCM, RATE)

    assert asyncio.run(run()) == "ok"
    assert seen == ["https://openrouter-proxy.example/api/v1/audio/transcriptions"]


@pytest.mark.parametrize(
    "secret",
    [
        "sk-or-v1-synthetic-leaked-key-987654321",
        "non-prefix-synthetic-secret-token-987654321",
    ],
)
def test_openrouter_stt_http_error_does_not_leak_api_key(monkeypatch: pytest.MonkeyPatch, secret: str) -> None:
    _clear_openrouter_env(monkeypatch)
    monkeypatch.setenv("OPENROUTER_API_KEY", secret)

    def handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"error": {"message": f"Invalid key {secret}", "code": 401}})

    async def run() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as mock_client:
            monkeypatch.setattr(stt_mod._http, "client", lambda _: mock_client)
            await stt_mod.make_stt(SPEC, Config()).transcribe(PCM, RATE)

    with pytest.raises(RuntimeError, match="STT HTTP 401") as exc:
        asyncio.run(run())
    assert secret not in str(exc.value)


def test_openrouter_stt_classified_as_hosted_openrouter() -> None:
    cfg = Config()
    assert not egress.stt_is_local(SPEC, cfg)
    assert cfg.key_envs["openrouter"] == ["OPENROUTER_API_KEY"]
    assert cfg.base_urls["openrouter"] == "https://openrouter.ai/api/v1"
    assert cli._key_vendor(SPEC) == "openrouter"
    assert cli.KEY_ENV_FOR["openrouter"] == "OPENROUTER_API_KEY"
    assert dispatch.VENDOR_NAMES["openrouter"] == "OpenRouter"
