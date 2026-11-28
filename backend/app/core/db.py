"""Engine construction. Sessions and queries belong to the callers (worker, API)."""
from __future__ import annotations

from sqlalchemy import Engine, create_engine

from app.core.settings import get_settings


def make_engine(url: str | None = None) -> Engine:
    return create_engine(url or get_settings().database_url.get_secret_value())
