"""LLM clients: one interface, a real Gemini client and a scripted fake.

The interface is one call: system text, user text and a JSON schema in, the
model's raw JSON text out. Everything above it (prompt building, retries,
validation) lives in app.spec.parser, so it is tested with the fake and
behaves the same for any provider.

Errors are split in two so the caller can decide what to retry:
  LLMTransientError  429, 5xx, timeouts, connection failures: worth retrying.
  LLMPermanentError  any other refusal (bad key, bad request): retrying won't help.

Neither the key nor the prompt is ever logged or put in an exception message.
"""
from __future__ import annotations

import importlib
import json
from collections.abc import Iterable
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
    def generate_json(self, system: str, user: str, schema: dict[str, Any]) -> str: ...


def _transport_errors() -> tuple[type[Exception], ...]:
    # The SDK sends requests through httpx or httpx2 depending on its backend
    # setting; a timeout or connection error from either is transient.
    found: list[type[Exception]] = []
    for name in ("httpx", "httpx2"):
        try:
            found.append(importlib.import_module(name).TransportError)
        except (ImportError, AttributeError):
            continue
    return tuple(found)


class GeminiClient:
    """Google Gemini through the official `google-genai` SDK.

    The SDK's own retries stay off (its default when no retry options are
    given), so the only retry loop is the parser's.
    """

    def __init__(self, api_key: str, model: str, timeout_s: float):
        from google import genai
        from google.genai import types

        self._types = types
        self._model = model
        # HttpOptions.timeout is in milliseconds.
        self._client = genai.Client(
            api_key=api_key, http_options=types.HttpOptions(timeout=int(timeout_s * 1000))
        )
        self._transport_errors = _transport_errors()

    def generate_json(self, system: str, user: str, schema: dict[str, Any]) -> str:
        from google.genai import errors

        config = self._types.GenerateContentConfig(
            system_instruction=system,
            response_mime_type="application/json",
            response_json_schema=schema,
            temperature=0,
        )
        try:
            response = self._client.models.generate_content(model=self._model, contents=user, config=config)
        except errors.APIError as exc:
            code = exc.code or 0
            if code == 429 or code >= 500:
                raise LLMTransientError(code) from None
            raise LLMPermanentError(code) from None
        except self._transport_errors as exc:
            raise LLMTransientError(type(exc).__name__) from None
        # `from None`: the SDK's exception text can echo the request; keep it out of logs.
        return response.text or ""


class FakeLLMClient:
    """Returns (or raises) scripted items in order and records every call.

    A str is returned as the model's output; an Exception is raised. With no
    script, every call returns the default (used by LLM_PROVIDER=fake).
    """

    def __init__(self, script: Iterable[str | Exception] = (), default: str | None = None):
        self.script = list(script)
        self.default = default
        self.calls: list[dict[str, Any]] = []

    def generate_json(self, system: str, user: str, schema: dict[str, Any]) -> str:
        self.calls.append({"system": system, "user": user, "schema": schema})
        if self.script:
            item = self.script.pop(0)
        elif self.default is not None:
            item = self.default
        else:
            raise AssertionError("FakeLLMClient script exhausted")
        if isinstance(item, Exception):
            raise item
        return item


def make_client(settings: Settings) -> LLMClient:
    if settings.llm_provider == "fake":
        from app.runs.steps import DEMO_SPEC

        return FakeLLMClient(default=json.dumps(DEMO_SPEC))
    key = settings.llm_api_key.get_secret_value().strip() if settings.llm_api_key else ""
    if not key:
        raise LLMConfigError("LLM_PROVIDER=gemini needs LLM_API_KEY (set it in .env or the environment)")
    return GeminiClient(api_key=key, model=settings.llm_model, timeout_s=settings.llm_timeout_s)
