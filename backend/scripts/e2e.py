"""Processes for the Playwright end-to-end test (make test-e2e), on their own database.

    python -m scripts.e2e reset                 drop and recreate <db>_e2e, migrate, seed
    python -m scripts.e2e api --port 8001 --origin http://localhost:5174
    python -m scripts.e2e worker                the worker in replay mode

The e2e database is derived from DATABASE_URL (`infrapilot` -> `infrapilot_e2e`), so
a dev worker never claims e2e runs (it would send their prompts to the real LLM)
and the replay worker never touches dev runs. Its URL is put in the child's
environment only; it is never printed (it holds the database password).

The worker gets REPLAY_MODE=1 and an empty GITHUB_TOKEN (environment variables win
over .env), so the .env token cannot reach it; the worker would refuse to start
with one anyway (app.integrations.replay.replay_conflicts).
"""
from __future__ import annotations

import argparse
import os
import re
import sys

from sqlalchemy import URL, create_engine, make_url, text

E2E_SUFFIX = "_e2e"


def e2e_url(database_url: str) -> URL:
    base = make_url(database_url)
    stem = re.sub(r"(_e2e|_test)$", "", base.database or "infrapilot")[:40]
    url = base.set(database=stem + E2E_SUFFIX)
    # reset drops this database: refuse anything that is not clearly the e2e one.
    if not re.fullmatch(r"[a-z0-9_]+_e2e", url.database or ""):
        raise SystemExit(f"refusing to use database {url.database!r}: not an e2e database name")
    return url


def _url() -> URL:
    from app.core.settings import get_settings

    return e2e_url(get_settings().database_url.get_secret_value())


def child_env(url: URL, **extra: str) -> dict[str, str]:
    env = dict(os.environ)
    env["DATABASE_URL"] = url.render_as_string(hide_password=False)
    env.update(extra)
    return env


def reset(url: URL) -> None:
    from alembic import command
    from alembic.config import Config
    from sqlalchemy.orm import Session

    from app.models.seed import seed_demo_user

    admin = create_engine(url.set(database="postgres"), isolation_level="AUTOCOMMIT")
    try:
        with admin.connect() as conn:
            conn.execute(text(f'DROP DATABASE IF EXISTS "{url.database}" WITH (FORCE)'))
            conn.execute(text(f'CREATE DATABASE "{url.database}"'))
    finally:
        admin.dispose()
    cfg = Config("alembic.ini")
    cfg.set_main_option("sqlalchemy.url", url.render_as_string(hide_password=False).replace("%", "%%"))
    cfg.attributes["configure_logger"] = False
    command.upgrade(cfg, "head")
    engine = create_engine(url)
    try:
        with Session(engine) as session, session.begin():
            seed_demo_user(session)
    finally:
        engine.dispose()
    print(f"e2e database {url.database} ready", file=sys.stderr)


def command(cmd: str, url: URL, *, port: int = 0, origin: str = "") -> tuple[list[str], dict[str, str]]:
    """The argv and environment for the `api` or `worker` process. Fixed argv lists only."""
    py = sys.executable
    if cmd == "api":
        argv = [py, "-m", "uvicorn", "--factory", "app.api.main:create_app",
                "--host", "127.0.0.1", "--port", str(port)]
        return argv, child_env(url, CORS_ORIGINS=origin)
    if cmd == "worker":
        # A short idle wait so a new run is claimed at once.
        argv = [py, "-m", "app.runs.worker", "--idle", "0.2"]
        return argv, child_env(url, REPLAY_MODE="1", GITHUB_TOKEN="")
    raise ValueError(cmd)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="python -m scripts.e2e")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("reset")
    api = sub.add_parser("api")
    api.add_argument("--port", type=int, required=True)
    api.add_argument("--origin", required=True, help="the one origin CORS allows (the e2e web server)")
    sub.add_parser("worker")
    args = p.parse_args(argv)

    url = _url()
    if args.cmd == "reset":
        reset(url)
        return 0
    argv_, env = command(args.cmd, url, port=getattr(args, "port", 0), origin=getattr(args, "origin", ""))
    # No shell. Replaces this process, so signals reach the server directly.
    os.execve(argv_[0], argv_, env)  # noqa: S606
    return 0  # not reached


if __name__ == "__main__":
    raise SystemExit(main())
