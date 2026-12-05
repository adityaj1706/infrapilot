"""The e2e process launcher (scripts/e2e.py): its own database, replay worker, one CORS origin."""
from __future__ import annotations

import pytest

from scripts.e2e import command, e2e_url

DEV = "postgresql+psycopg://u:p%40ss@localhost:5432/infrapilot"


@pytest.mark.parametrize("db,expected", [
    ("infrapilot", "infrapilot_e2e"), ("infrapilot_e2e", "infrapilot_e2e"), ("shop_test", "shop_e2e"),
])
def test_the_e2e_database_is_derived_from_the_dev_one(db, expected):
    assert e2e_url(DEV.rsplit("/", 1)[0] + "/" + db).database == expected


@pytest.mark.parametrize("db", ["Prod-DB", "x;drop"])
def test_an_unexpected_database_name_is_refused(db):
    # reset drops the database, so only a plain <name>_e2e is accepted.
    with pytest.raises(SystemExit):
        e2e_url(DEV.rsplit("/", 1)[0] + "/" + db)


def test_the_worker_runs_in_replay_mode_with_no_github_token(monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_from_the_shell")
    argv, env = command("worker", e2e_url(DEV))
    assert argv[1:3] == ["-m", "app.runs.worker"]
    assert env["REPLAY_MODE"] == "1" and env["GITHUB_TOKEN"] == ""  # env beats .env
    assert env["DATABASE_URL"].endswith("/infrapilot_e2e") and "p%40ss" in env["DATABASE_URL"]


def test_the_api_allows_only_the_e2e_origin():
    argv, env = command("api", e2e_url(DEV), port=8001, origin="http://localhost:5174")
    assert argv[-4:] == ["--host", "127.0.0.1", "--port", "8001"]
    assert env["CORS_ORIGINS"] == "http://localhost:5174"
