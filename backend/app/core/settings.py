"""Process settings, read from the environment and the repo-root .env file.

Environment variables win over .env. Values that hold credentials are
SecretStr, so they never appear in a repr, a log line or a traceback.
"""
from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

# backend/app/core/settings.py -> repo root
_REPO_ROOT = Path(__file__).resolve().parents[3]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=_REPO_ROOT / ".env", extra="ignore")

    # No default: a missing URL must fail loudly, not fall back to guessed credentials.
    database_url: SecretStr

    # LLM used by the worker's PARSING step. "fake" needs no key and returns a
    # fixed spec (offline demos). The key is only checked when the worker builds
    # its client, so the API and the tests never need one.
    llm_provider: Literal["gemini", "fake"] = "gemini"
    llm_api_key: SecretStr | None = None
    # Kept every stated value in the evals; 3.5-flash-lite replaced insecure ones (evals/README.md).
    llm_model: str = "gemini-3.6-flash"
    llm_timeout_s: float = 30.0  # one HTTP call
    llm_deadline_s: float = 60.0  # the whole parse: retries, backoff, re-ask, fallback
    # Tried once when the primary model's retries end in transient errors. Unset = none.
    llm_fallback_model: str | None = None
    # LLM_PROVIDER=fake only: a JSON file the fake returns instead of DEMO_SPEC
    # (e.g. tests/fixtures/specs/repair-demo.json). Any other provider refuses it.
    llm_fake_spec: Path | None = None

    # The Infracost dashboard's "CLI v0.1 token" (v0.10 CLI). Optional: without
    # it every run records "Cost unavailable" and still reaches READY. Only the
    # worker reads it, and only the cost container receives it.
    infracost_api_key: SecretStr | None = None

    # Fine-grained token for one repository (Contents and Pull requests read/write).
    # Optional: without it, approved runs return to READY with "GitHub token not
    # configured". Only the worker reads it; it is sent only to api.github.com.
    github_token: SecretStr | None = None


@lru_cache
def get_settings() -> Settings:
    return Settings()  # type: ignore[call-arg]  # filled from the environment
