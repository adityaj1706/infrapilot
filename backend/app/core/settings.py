"""Process settings, read from the environment and the repo-root .env file.

Environment variables win over .env. Values that hold credentials are
SecretStr, so they never appear in a repr, a log line or a traceback.
"""
from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

# backend/app/core/settings.py -> repo root
_REPO_ROOT = Path(__file__).resolve().parents[3]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=_REPO_ROOT / ".env", extra="ignore")

    # No default: a missing URL must fail loudly, not fall back to guessed credentials.
    database_url: SecretStr


@lru_cache
def get_settings() -> Settings:
    return Settings()  # type: ignore[call-arg]  # filled from the environment
