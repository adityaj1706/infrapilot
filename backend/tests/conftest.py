"""Opt-in fixtures for tests against a real PostgreSQL (markers: db, and docker+db).

Nothing here is autouse: a test that does not ask for these fixtures never
connects to a database, so `make test` needs no PostgreSQL.

Isolation: each pytest session creates its own database with a unique name,
<base>_<random>_test, migrates it to head once, and drops exactly that
database at the end. <base> is the TEST_DATABASE_URL database, else the
DATABASE_URL one; neither of those databases is touched. Tests using
`session` run in one connection-level transaction that is rolled back; the
Session works in a SAVEPOINT inside it, so a rejected insert does not end
the outer transaction. Tests that need committed rows (several connections,
subprocesses) use `committed_engine`, which empties the tables afterwards.
"""
from __future__ import annotations

import os
import re
import uuid
from collections.abc import Iterator
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import URL, Engine, create_engine, make_url, text
from sqlalchemy.orm import Session

from app.core.settings import get_settings

BACKEND = Path(__file__).parents[1]


def _test_url() -> URL:
    explicit = os.environ.get("TEST_DATABASE_URL")
    base = make_url(explicit or get_settings().database_url.get_secret_value())
    stem = re.sub(r"_test$", "", base.database or "infrapilot")[:40]
    url = base.set(database=f"{stem}_{uuid.uuid4().hex[:8]}_test")
    # This fixture drops the database, so refuse anything that is not clearly a test one.
    if not re.fullmatch(r"[a-z0-9_]+_[0-9a-f]{8}_test", url.database or ""):
        raise RuntimeError(f"refusing to use {url.database!r}: not a generated test database name")
    return url


def alembic_config(url: URL) -> Config:
    cfg = Config(str(BACKEND / "alembic.ini"))
    # ConfigParser treats % as interpolation, so escape it (passwords may contain %).
    cfg.set_main_option("sqlalchemy.url", url.render_as_string(hide_password=False).replace("%", "%%"))
    cfg.attributes["configure_logger"] = False
    return cfg


def _admin(url: URL, sql: str) -> None:
    admin = create_engine(url.set(database="postgres"), isolation_level="AUTOCOMMIT")
    try:
        with admin.connect() as conn:
            conn.execute(text(sql))
    finally:
        admin.dispose()


@pytest.fixture(scope="session")
def db_url() -> Iterator[URL]:
    """URL of this session's own test database. Subprocess tests pass it on."""
    url = _test_url()
    # Name validated above against [a-z0-9_]+, so quoting it is enough.
    _admin(url, f'CREATE DATABASE "{url.database}"')
    try:
        command.upgrade(alembic_config(url), "head")
        yield url
    finally:
        _admin(url, f'DROP DATABASE IF EXISTS "{url.database}" WITH (FORCE)')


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


TABLES_IN_DELETE_ORDER = ("run_events", "artifacts", "run_attempts", "runs", "projects", "users")


@pytest.fixture
def committed_engine(engine: Engine) -> Iterator[Engine]:
    """The test database engine for tests that commit; tables are emptied afterwards."""
    yield engine
    with engine.begin() as conn:
        conn.execute(text(f"TRUNCATE {', '.join(TABLES_IN_DELETE_ORDER)} RESTART IDENTITY CASCADE"))
