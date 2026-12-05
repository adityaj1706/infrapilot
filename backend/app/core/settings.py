"""Process settings, read from the environment and the repo-root .env file.

Environment variables win over .env. Values that hold credentials are
SecretStr, so they never appear in a repr, a log line or a traceback.
"""
from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import urlsplit

from pydantic import SecretStr, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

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

    # REPLAY_MODE=1 (worker only): recorded LLM and Infracost responses and a fake
    # publisher (app.integrations.replay); the sandbox stays real. The worker
    # refuses to start if GITHUB_TOKEN is also set.
    replay_mode: bool = False


# The Vite dev server, by either host name (a browser treats them as different origins).
DEFAULT_CORS_ORIGINS = ("http://localhost:5173", "http://127.0.0.1:5173")


class ApiSettings(BaseSettings):
    """The API's own settings. Separate from Settings because the app (and its CORS
    middleware) is built without a database, e.g. by `make api-types` in CI."""

    model_config = SettingsConfigDict(env_file=_REPO_ROOT / ".env", extra="ignore")

    # CORS_ORIGINS: comma-separated exact origins (scheme://host:port), e.g. the
    # e2e API allows only http://localhost:5174.
    cors_origins: Annotated[tuple[str, ...], NoDecode] = DEFAULT_CORS_ORIGINS

    @field_validator("cors_origins", mode="before")
    @classmethod
    def _split(cls, v: object) -> object:
        if isinstance(v, str):
            v = tuple(o.strip() for o in v.split(",") if o.strip())
            if not v:
                raise ValueError("CORS_ORIGINS must list at least one origin")
        return v

    @field_validator("cors_origins")
    @classmethod
    def _exact(cls, v: tuple[str, ...]) -> tuple[str, ...]:
        for origin in v:
            if (problem := origin_problem(origin)) is not None:
                raise ValueError(
                    f"CORS_ORIGINS: {origin!r} is not an origin (scheme://host[:port]): {problem}")
        return v


def origin_problem(origin: str) -> str | None:
    """Why `origin` is not an exact browser origin, or None if it is one.

    A browser sends Origin as scheme://host[:port] and nothing else, and CORS
    compares it as a string: a path, a trailing slash or a wildcard would simply
    never match, so a typo would silently block (or wrongly seem to allow) the UI.
    """
    try:
        parts = urlsplit(origin)
        port = parts.port  # raises ValueError for a non-numeric or out-of-range port
    except ValueError as exc:
        return f"unreadable ({exc})"
    if parts.scheme not in ("http", "https"):
        return "the scheme must be http or https"
    if parts.username is not None or parts.password is not None:
        return "it must not contain a user name or password"
    if not parts.hostname:
        return "it needs a host"
    if any(c.isspace() for c in parts.netloc):
        return "the host must not contain spaces"
    if parts.netloc.endswith(":") and port is None:
        return "the port is empty"
    if parts.path:
        return "it must not have a path (not even a trailing /)"
    if parts.query or origin.endswith("?"):
        return "it must not have a query"
    if parts.fragment or origin.endswith("#"):
        return "it must not have a fragment"
    return None


@lru_cache
def get_settings() -> Settings:
    return Settings()  # type: ignore[call-arg]  # filled from the environment
