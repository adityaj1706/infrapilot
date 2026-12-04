"""LLM clients: one interface, a real Gemini client and a scripted fake.

The interface is one call: system text, user text and a JSON schema in, the
model's raw JSON text out. Everything above it (prompt building, retries,
validation) lives in app.spec.parser, so it is tested with the fake and
behaves the same for any provider.

Errors are split in two so the caller can decide what to retry:
  LLMTransientError  408, 429, 5xx, timeouts, connection failures, and any
                     unexpected exception from the SDK: worth retrying.
  LLMPermanentError  any other HTTP refusal (bad key, bad request).
Both carry only a status code or an exception type name, never a message:
provider messages can echo the request.

Neither the key nor the prompt is ever logged or put in an exception message.
"""
from __future__ import annotations

import json
from collections.abc import Callable, Iterable
from typing import Any, Protocol

from app.core.settings import Settings


class LLMError(Exception):
    pass


class LLMTransientError(LLMError):
    def __init__(self, status: int | str):
        self.status = status
        super().__init__(f"transient LLM error ({status})")


class LLMPermanentError(LLMError):
    def __init__(self, status: int | str):
        self.status = status
        super().__init__(f"LLM request refused ({status})")


class LLMConfigError(LLMError):
    """The LLM settings cannot work (e.g. Gemini selected but no key)."""


class LLMClient(Protocol):
    model: str  # the model name recorded in the run's "parsed" event

    def generate_json(self, system: str, user: str, schema: dict[str, Any], *,
                      timeout_s: float | None = None) -> str:
        """`timeout_s` caps this one call (the parser passes its remaining budget)."""
        ...


class GeminiClient:
    """Google Gemini through the official `google-genai` SDK.

    The SDK's own retries stay off (its default when no retry options are
    given), so the only retry loop is the parser's.
    """

    def __init__(self, api_key: str, model: str, timeout_s: float):
        from google import genai
        from google.genai import types

        self._types = types
        self.model = model
        self._timeout_s = timeout_s
        # HttpOptions.timeout is in milliseconds.
        self._client = genai.Client(
            api_key=api_key, http_options=types.HttpOptions(timeout=int(timeout_s * 1000))
        )

    def generate_json(self, system: str, user: str, schema: dict[str, Any], *,
                      timeout_s: float | None = None) -> str:
        from google.genai import errors

        timeout = self._timeout_s if timeout_s is None else min(self._timeout_s, timeout_s)
        config = self._types.GenerateContentConfig(
            system_instruction=system,
            response_mime_type="application/json",
            response_json_schema=schema,
            temperature=0,
            # Per-request options override the client's; timeout is milliseconds (min 1).
            http_options=self._types.HttpOptions(timeout=max(1, int(timeout * 1000))),
        )
        # `from None` everywhere: the SDK's exception text can echo the request.
        try:
            response = self._client.models.generate_content(model=self.model, contents=user, config=config)
            return response.text or ""
        except errors.APIError as exc:
            code = exc.code or 0
            if code in (408, 429) or code >= 500:
                raise LLMTransientError(code) from None
            raise LLMPermanentError(code) from None
        except Exception as exc:  # noqa: BLE001
            # Safety net: transport errors (timeouts, connection) and anything the SDK
            # raises unexpectedly end as llm_unavailable, never as a worker_error.
            raise LLMTransientError(type(exc).__name__) from None


class FakeLLMClient:
    """Returns (or raises) scripted items in order and records every call.

    A str is returned as the model's output; an Exception is raised; a callable
    is called and its result returned. With no
    script, every call returns the default (used by LLM_PROVIDER=fake).
    """

    def __init__(self, script: Iterable[str | Exception | Callable[[], str]] = (),
                 default: str | None = None, model: str = "fake"):
        self.model = model  # "fake" in the parsed event: a demo is never mistaken for a real parse
        self.script = list(script)
        self.default = default
        self.calls: list[dict[str, Any]] = []

    def generate_json(self, system: str, user: str, schema: dict[str, Any], *,
                      timeout_s: float | None = None) -> str:
        self.calls.append({"system": system, "user": user, "schema": schema, "timeout_s": timeout_s})
        if self.script:
            item = self.script.pop(0)
        elif self.default is not None:
            item = self.default
        else:
            raise AssertionError("FakeLLMClient script exhausted")
        if isinstance(item, Exception):
            raise item
        if callable(item):  # lets a test act during the call (e.g. advance a fake clock)
            return item()
        return item


def make_clients(settings: Settings) -> tuple[LLMClient, LLMClient | None]:
    """The primary client and, if LLM_FALLBACK_MODEL is set, a fallback client."""
    if settings.llm_provider == "fake":
        if settings.llm_fake_spec is not None:
            try:
                text = settings.llm_fake_spec.read_text(encoding="utf-8")
            except OSError as exc:
                raise LLMConfigError(f"LLM_FAKE_SPEC cannot be read: {type(exc).__name__}") from None
            return FakeLLMClient(default=text), None
        from app.runs.steps import DEMO_SPEC

        return FakeLLMClient(default=json.dumps(DEMO_SPEC)), None
    if settings.llm_fake_spec is not None:
        raise LLMConfigError("LLM_FAKE_SPEC only works with LLM_PROVIDER=fake")
    key = settings.llm_api_key.get_secret_value().strip() if settings.llm_api_key else ""
    if not key:
        raise LLMConfigError("LLM_PROVIDER=gemini needs LLM_API_KEY (set it in .env or the environment)")
    primary = GeminiClient(api_key=key, model=settings.llm_model, timeout_s=settings.llm_timeout_s)
    fallback_model = (settings.llm_fallback_model or "").strip()
    fallback = (GeminiClient(api_key=key, model=fallback_model, timeout_s=settings.llm_timeout_s)
                if fallback_model else None)
    return primary, fallback


def make_client(settings: Settings) -> LLMClient:
    return make_clients(settings)[0]
