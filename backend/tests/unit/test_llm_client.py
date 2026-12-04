"""GeminiClient error mapping and client selection, without network calls."""
from __future__ import annotations

import json
import logging
from types import SimpleNamespace

import httpx2
import pytest
from google import genai
from google.genai import errors

from app.core.logging import JsonFormatter
from app.core.settings import Settings
from app.integrations.llm import (
    FakeLLMClient,
    GeminiClient,
    LLMConfigError,
    LLMPermanentError,
    LLMTransientError,
    make_client,
    make_clients,
)
from app.runs.steps import DEMO_SPEC
from app.spec.parser import LLMUnavailable, parse_prompt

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


@pytest.mark.parametrize("code", [408, 429, 500, 503, 504])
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


@pytest.mark.parametrize("exc", [KeyError("MARKER-1"), RuntimeError("MARKER-1"), ValueError("MARKER-1")])
def test_unexpected_exception_becomes_transient_with_type_name_only(monkeypatch, exc):
    client, _, _ = gemini(monkeypatch, exc)
    with pytest.raises(LLMTransientError) as info:
        client.generate_json("s", "u", {})
    assert info.value.status == type(exc).__name__
    assert "MARKER-1" not in str(info.value) and info.value.__cause__ is None


@pytest.mark.parametrize("asked, sent_ms", [(None, 12500), (5.0, 5000), (100.0, 12500), (0.0001, 1)])
def test_per_call_timeout_is_capped_by_the_parser_budget(monkeypatch, asked, sent_ms):
    client, models, _ = gemini(monkeypatch, "{}")
    client.generate_json("s", "u", {}, timeout_s=asked)
    assert models.calls[0]["config"].http_options.timeout == sent_ms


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


@pytest.mark.parametrize("fallback, expected", [(None, None), ("", None), ("  ", None),
                                                ("gemini-other", "gemini-other")])
def test_fallback_client_only_when_configured(monkeypatch, fallback, expected):
    monkeypatch.setattr(genai, "Client", lambda **kw: SimpleNamespace(models=None))
    primary, fb = make_clients(settings(llm_provider="gemini", llm_api_key=KEY,
                                        llm_fallback_model=fallback))
    assert primary.model == "gemini-3.6-flash"
    assert (fb.model if fb else None) == expected


def test_provider_error_text_never_reaches_logs_or_the_run_error(monkeypatch, caplog):
    marker = "PROVIDER-ECHO-of-the-user-prompt"
    script = [errors.APIError(503, {"error": {"message": marker}}),
              httpx2.ReadTimeout(marker), RuntimeError(marker)]
    client, models, _ = gemini(monkeypatch, None)

    def generate_content(**kw):
        raise script.pop(0)

    models.generate_content = generate_content
    with caplog.at_level(logging.DEBUG), pytest.raises(LLMUnavailable) as info:
        parse_prompt("a bucket", client, sleep=lambda s: None)
    formatted = "\n".join(JsonFormatter().format(r) for r in caplog.records)
    assert "status=503" in formatted and "ReadTimeout" in formatted  # type and status are logged
    assert marker not in caplog.text and marker not in formatted
    assert marker not in str(info.value)
    # Only the type name and status are logged, never an exception object or a traceback.
    parser_records = [r for r in caplog.records if r.name == "app.spec.parser"]
    assert parser_records and all(r.exc_info is None for r in parser_records)
    assert not any(isinstance(arg, BaseException) for r in parser_records for arg in (r.args or ()))


def test_gemini_with_key_builds_gemini_client(monkeypatch):
    monkeypatch.setattr(genai, "Client", lambda **kw: SimpleNamespace(models=None))
    assert isinstance(make_client(settings(llm_provider="gemini", llm_api_key=KEY)), GeminiClient)


def test_fake_provider_needs_no_key_and_returns_demo_spec():
    client = make_client(settings(llm_provider="fake"))
    assert isinstance(client, FakeLLMClient)
    assert json.loads(client.generate_json("s", "u", {})) == DEMO_SPEC


def test_fake_provider_is_named_fake():
    assert make_client(settings(llm_provider="fake")).model == "fake"


def test_fake_spec_file_replaces_the_demo_spec_and_is_still_named_fake(tmp_path):
    f = tmp_path / "spec.json"
    f.write_text('{"name": "from-file"}')
    client = make_client(settings(llm_provider="fake", llm_fake_spec=f))
    assert json.loads(client.generate_json("s", "u", {})) == {"name": "from-file"}
    assert client.model == "fake"


def test_fake_spec_needs_the_fake_provider(tmp_path):
    with pytest.raises(LLMConfigError, match="LLM_PROVIDER=fake"):
        make_clients(settings(llm_provider="gemini", llm_api_key=KEY, llm_fake_spec=tmp_path / "x.json"))


def test_unreadable_fake_spec_is_a_config_error(tmp_path):
    with pytest.raises(LLMConfigError, match="cannot be read"):
        make_clients(settings(llm_provider="fake", llm_fake_spec=tmp_path / "missing.json"))


def test_gemini_client_reports_its_model(monkeypatch):
    client, _, _ = gemini(monkeypatch, "{}")
    assert client.model == "gemini-test"


def test_key_is_secret_in_settings_repr():
    s = settings(llm_provider="gemini", llm_api_key=KEY)
    assert KEY not in repr(s) and KEY not in str(s.model_dump())


def test_unknown_provider_is_rejected():
    with pytest.raises(ValueError):
        settings(llm_provider="openai")
