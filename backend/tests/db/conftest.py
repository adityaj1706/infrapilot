"""Fixtures for tests against a real PostgreSQL (marker: db).

Isolation: the session builds a fresh database, <dev db>_test (or
TEST_DATABASE_URL), and migrates it to head once. Each test then runs in one
connection-level transaction that is rolled back afterwards; the Session
works in a SAVEPOINT inside it, so a rejected insert does not end the
outer transaction. The dev database itself is never touched.
"""
from __future__ import annotations

import os
import re
from collections.abc import Iterator
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import URL, Engine, create_engine, make_url, text
from sqlalchemy.orm import Session

from app.core.settings import get_settings

BACKEND = Path(__file__).parents[2]


def _test_url() -> URL:
    explicit = os.environ.get("TEST_DATABASE_URL")
    if explicit:
        url = make_url(explicit)
    else:
        dev = make_url(get_settings().database_url.get_secret_value())
        url = dev.set(database=f"{dev.database}_test")
    # This fixture drops the database, so refuse anything that is not clearly a test one.
    if not re.fullmatch(r"[a-z0-9_]+_test", url.database or ""):
        raise RuntimeError(f"refusing to use {url.database!r}: test database names must end in _test")
    return url


def alembic_config(url: URL) -> Config:
    cfg = Config(str(BACKEND / "alembic.ini"))
    # ConfigParser treats % as interpolation, so escape it (passwords may contain %).
    cfg.set_main_option("sqlalchemy.url", url.render_as_string(hide_password=False).replace("%", "%%"))
    cfg.attributes["configure_logger"] = False
    return cfg


@pytest.fixture(scope="session")
def db_url() -> URL:
    url = _test_url()
    admin = create_engine(url.set(database="postgres"), isolation_level="AUTOCOMMIT")
    with admin.connect() as conn:
        # Name validated above against [a-z0-9_]+, so quoting it is enough.
        conn.execute(text(f'DROP DATABASE IF EXISTS "{url.database}" WITH (FORCE)'))
        conn.execute(text(f'CREATE DATABASE "{url.database}"'))
    admin.dispose()
    command.upgrade(alembic_config(url), "head")
    return url


@pytest.fixture
def alembic_cfg(db_url: URL) -> Config:
    return alembic_config(db_url)


@pytest.fixture(scope="session")
def engine(db_url: URL) -> Iterator[Engine]:
    eng = create_engine(db_url)
    yield eng
    eng.dispose()


@pytest.fixture
def session(engine: Engine) -> Iterator[Session]:
    with engine.connect() as conn:
        outer = conn.begin()
        s = Session(bind=conn, join_transaction_mode="create_savepoint")
        try:
            yield s
        finally:
            s.close()
            outer.rollback()
