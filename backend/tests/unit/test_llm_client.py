"""GeminiClient error mapping and client selection, without network calls."""
from __future__ import annotations

import json
from types import SimpleNamespace

import httpx2
import pytest
from google import genai
from google.genai import errors

from app.core.settings import Settings
from app.integrations.llm import (
    FakeLLMClient,
    GeminiClient,
    LLMConfigError,
    LLMPermanentError,
    LLMTransientError,
    make_client,
)
from app.runs.steps import DEMO_SPEC

KEY = "test-key-not-real"


class FakeModels:
    def __init__(self, outcome):
        self.outcome = outcome
        self.calls = []

    def generate_content(self, **kw):
        self.calls.append(kw)
        if isinstance(self.outcome, Exception):
            raise self.outcome
        return SimpleNamespace(text=self.outcome)


def gemini(monkeypatch, outcome) -> tuple[GeminiClient, FakeModels, dict]:
    created: dict = {}
    models = FakeModels(outcome)

    def fake_client(**kw):
        created.update(kw)
        return SimpleNamespace(models=models)

    monkeypatch.setattr(genai, "Client", fake_client)
    return GeminiClient(api_key=KEY, model="gemini-test", timeout_s=12.5), models, created


def test_request_shape_and_timeout_in_ms(monkeypatch):
    client, models, created = gemini(monkeypatch, '{"name": "x"}')
    assert client.generate_json("SYS", "USER", {"type": "object"}) == '{"name": "x"}'
    assert created["api_key"] == KEY
    assert created["http_options"].timeout == 12500  # HttpOptions.timeout is milliseconds
    assert created["http_options"].retry_options is None  # SDK retries stay off
    (call,) = models.calls
    assert call["model"] == "gemini-test" and call["contents"] == "USER"
    cfg = call["config"]
    assert cfg.system_instruction == "SYS"
    assert cfg.response_mime_type == "application/json"
    assert cfg.response_json_schema == {"type": "object"}
    assert cfg.temperature == 0


@pytest.mark.parametrize("code", [429, 500, 503, 504])
def test_rate_limit_and_server_errors_are_transient(monkeypatch, code):
    client, _, _ = gemini(monkeypatch, errors.APIError(code, {"error": {"message": "busy"}}))
    with pytest.raises(LLMTransientError) as info:
        client.generate_json("s", "u", {})
    assert info.value.status == code


@pytest.mark.parametrize("code", [400, 401, 403, 404])
def test_other_client_errors_are_permanent(monkeypatch, code):
    client, _, _ = gemini(monkeypatch, errors.ClientError(code, {"error": {"message": "no"}}))
    with pytest.raises(LLMPermanentError):
        client.generate_json("s", "u", {})


@pytest.mark.parametrize("exc", [httpx2.ReadTimeout("slow"), httpx2.ConnectError("down")])
def test_timeouts_and_connection_errors_are_transient(monkeypatch, exc):
    client, _, _ = gemini(monkeypatch, exc)
    with pytest.raises(LLMTransientError) as info:
        client.generate_json("s", "u", {})
    assert info.value.status == type(exc).__name__


def test_unrelated_exception_is_not_swallowed(monkeypatch):
    client, _, _ = gemini(monkeypatch, KeyError("bug"))
    with pytest.raises(KeyError):
        client.generate_json("s", "u", {})


def test_error_does_not_chain_the_sdk_exception(monkeypatch):
    # The SDK error can carry request details; it must not be attached to ours.
    client, _, _ = gemini(monkeypatch, errors.APIError(503, {"error": {"message": "USER TEXT"}}))
    with pytest.raises(LLMTransientError) as info:
        client.generate_json("s", "u", {})
    assert info.value.__cause__ is None and info.value.__suppress_context__


def settings(**kw) -> Settings:
    return Settings(_env_file=None, database_url="postgresql://unused", **kw)


@pytest.mark.parametrize("key", [None, "", "  "])
def test_gemini_without_key_is_a_config_error(key):
    with pytest.raises(LLMConfigError, match="LLM_API_KEY"):
        make_client(settings(llm_provider="gemini", llm_api_key=key))


def test_gemini_with_key_builds_gemini_client(monkeypatch):
    monkeypatch.setattr(genai, "Client", lambda **kw: SimpleNamespace(models=None))
    assert isinstance(make_client(settings(llm_provider="gemini", llm_api_key=KEY)), GeminiClient)


def test_fake_provider_needs_no_key_and_returns_demo_spec():
    client = make_client(settings(llm_provider="fake"))
    assert isinstance(client, FakeLLMClient)
    assert json.loads(client.generate_json("s", "u", {})) == DEMO_SPEC


def test_key_is_secret_in_settings_repr():
    s = settings(llm_provider="gemini", llm_api_key=KEY)
    assert KEY not in repr(s) and KEY not in str(s.model_dump())


def test_unknown_provider_is_rejected():
    with pytest.raises(ValueError):
        settings(llm_provider="openai")
