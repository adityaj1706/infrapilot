"""Alembic environment: online migrations only, against PostgreSQL."""
from __future__ import annotations

from logging.config import fileConfig

from alembic import context

import app.models.tables  # noqa: F401  (registers the tables on Base.metadata)
from app.core.db import make_engine
from app.models.base import Base

config = context.config
if config.config_file_name is not None and config.attributes.get("configure_logger", True):
    fileConfig(config.config_file_name, disable_existing_loggers=False)

target_metadata = Base.metadata


def run_migrations_online() -> None:
    # Tests point at their own database with sqlalchemy.url; otherwise DATABASE_URL.
    engine = make_engine(config.get_main_option("sqlalchemy.url"))
    try:
        with engine.connect() as connection:
            context.configure(connection=connection, target_metadata=target_metadata)
            with context.begin_transaction():
                context.run_migrations()
    finally:
        engine.dispose()


if context.is_offline_mode():
    raise SystemExit("Offline (--sql) migrations are not supported.")
run_migrations_online()
