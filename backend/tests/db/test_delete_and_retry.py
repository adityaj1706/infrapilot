"""Task 19 against a real PostgreSQL: retry (parent_run_id), the replay label, and
DELETE /projects/{id} with its cascade and its race with submit."""
from __future__ import annotations

import threading
import uuid

import pytest
from sqlalchemy import func, insert, select

from app.api import projects as projects_module
from app.models.base import Base
from app.models.seed import DEMO_USER_NAME
from app.runs.steps import parse_stub
from app.runs.worker import Worker
from tests.db.test_api import (
    artifacts,
    assert_error,
    attempts,
    event_types,
    events,
    make_client,
    new_project,
    projects,
    runs,
    set_run,
    submit,
    users,
    wait_for_lock_waiter,
)
from tests.db.test_worker import FakePublisher, FakeSandbox

pytestmark = pytest.mark.db


@pytest.fixture
def client(committed_engine):
    with committed_engine.begin() as conn:
        conn.execute(insert(users).values(name=DEMO_USER_NAME))
    with make_client(committed_engine) as c:
        yield c


def retry(client, project_id, parent, prompt="a private bucket", key=None):
    headers = {"Idempotency-Key": key or str(uuid.uuid4())}
    return client.post(f"/api/projects/{project_id}/runs", json={"prompt": prompt, "parent_run_id": parent},
                       headers=headers)


def finish(engine, run_id, status="FAILED"):
    set_run(engine, run_id, status=status, locked_by=None, heartbeat_at=None)


# --- retry ------------------------------------------------------------------------


def test_a_retry_records_its_parent(client, committed_engine):
    pid = new_project(client)
    parent = submit(client, pid).json()["run_id"]
    finish(committed_engine, parent)
    r = retry(client, pid, parent)
    assert r.status_code == 202, r.text
    child = client.get(f"/api/runs/{r.json()['run_id']}").json()
    assert child["parent_run_id"] == parent and child["prompt"] == "a private bucket"
    assert client.get(f"/api/runs/{parent}").json()["parent_run_id"] is None


@pytest.mark.parametrize("where", ["other_project", "other_user", "missing"])
def test_a_parent_outside_the_project_is_refused_without_saying_why(client, committed_engine, where):
    pid = new_project(client, "mine")
    if where == "other_project":
        other = new_project(client, "other")
        parent = submit(client, other).json()["run_id"]
    elif where == "other_user":
        with committed_engine.begin() as conn:
            uid = conn.execute(insert(users).values(name="someone").returning(users.c.id)).scalar_one()
            opid = conn.execute(insert(projects).values(user_id=uid, name="theirs")
                                .returning(projects.c.id)).scalar_one()
            parent = str(conn.execute(insert(runs).values(project_id=opid, prompt="x")
                                      .returning(runs.c.id)).scalar_one())
    else:
        parent = str(uuid.uuid4())
    err = assert_error(retry(client, pid, parent), 422, "invalid_parent_run")
    assert err["details"] == {}
    with committed_engine.connect() as conn:
        assert conn.scalar(select(func.count()).select_from(runs).where(runs.c.project_id == pid)) == 0


def test_the_same_key_with_another_parent_is_a_reused_key(client, committed_engine):
    pid = new_project(client)
    a = submit(client, pid).json()["run_id"]
    finish(committed_engine, a)
    first = retry(client, pid, a, key="k")
    assert first.status_code == 202
    assert retry(client, pid, a, key="k").json()["run_id"] == first.json()["run_id"]  # a replay
    finish(committed_engine, first.json()["run_id"])
    assert_error(retry(client, pid, first.json()["run_id"], key="k"), 409, "idempotency_key_reused")
    assert_error(submit(client, pid, key="k"), 409, "idempotency_key_reused")  # no parent


def test_a_retry_while_another_run_is_active_is_refused(client, committed_engine):
    pid = new_project(client)
    parent = submit(client, pid).json()["run_id"]
    finish(committed_engine, parent)
    active = submit(client, pid).json()["run_id"]
    err = assert_error(retry(client, pid, parent), 409, "run_active")
    assert err["details"]["active_run_id"] == active


# --- replay label --------------------------------------------------------------------


@pytest.mark.parametrize("replay", [True, False])
def test_only_a_replay_worker_labels_its_runs(client, committed_engine, replay):
    run_id = submit(client, new_project(client)).json()["run_id"]
    worker = Worker(committed_engine, publish=FakePublisher(), parse=parse_stub, sandbox=FakeSandbox(),
                    replay=replay)
    assert worker.run_once()
    body = client.get(f"/api/runs/{run_id}").json()
    assert body["status"] == "READY" and body["replay"] is replay
    types = [t for t, _ in event_types(committed_engine, run_id)]
    if replay:
        # Written with QUEUED -> PARSING, so the label is there from the first transition.
        assert types[1:3] == ["status", "replay"]
        payload = dict(event_types(committed_engine, run_id))["replay"]
        assert payload == {"message": "Replay mode: recorded responses"}
    else:
        assert "replay" not in types


# --- delete --------------------------------------------------------------------------


def _fk_targets() -> dict[str, list[tuple[str, str]]]:
    """Every (table, column) whose foreign key points at projects or runs, transitively,
    read from the models: a table added later is covered without editing this test."""
    reach = {"projects"}
    cols: dict[str, list[tuple[str, str]]] = {}
    changed = True
    while changed:
        changed = False
        for table in Base.metadata.sorted_tables:
            for fk in table.foreign_keys:
                target = fk.column.table.name
                if target in reach:
                    pair = (fk.parent.name, target)
                    if pair not in cols.setdefault(table.name, []):
                        cols[table.name].append(pair)
                        changed = True
                    if table.name not in reach:
                        reach.add(table.name)
                        changed = True
    return cols


def _populate(engine, pid: int) -> list[uuid.UUID]:
    """Two finished runs (the second a retry of the first), each with an attempt,
    an artifact and events."""
    ids = []
    with engine.begin() as conn:
        for parent in (None, "first"):
            rid = conn.execute(insert(runs).values(
                project_id=pid, prompt="p", status="FAILED" if parent is None else "READY",
                parent_run_id=ids[0] if parent else None).returning(runs.c.id)).scalar_one()
            ids.append(rid)
            conn.execute(insert(attempts).values(run_id=rid, attempt_no=1, spec={}, spec_hash="h"))
            conn.execute(insert(artifacts).values(run_id=rid, attempt_no=1, path="main.tf", content="",
                                                  sha256="x"))
            conn.execute(insert(events).values(run_id=rid, type="created", payload={}))
    return ids


def _rows_pointing_at(engine, project_ids: list[int], run_ids: list[uuid.UUID]) -> dict[str, int]:
    targets = {"projects": project_ids, "runs": run_ids}
    out = {}
    with engine.connect() as conn:
        for name, pairs in _fk_targets().items():
            table = Base.metadata.tables[name]
            for col, target in pairs:
                out[f"{name}.{col}"] = conn.scalar(select(func.count()).select_from(table)
                                                   .where(table.c[col].in_(targets[target])))
            if name in targets:  # the rows themselves
                out[name] = conn.scalar(select(func.count()).select_from(table)
                                        .where(table.c.id.in_(targets[name])))
    return out


def test_the_cascade_covers_every_table_that_points_at_a_project(client, committed_engine):
    assert set(_fk_targets()) >= {"runs", "run_attempts", "artifacts", "run_events"}
    pid, keep = new_project(client, "doomed"), new_project(client, "kept")
    ids, kept_ids = _populate(committed_engine, pid), _populate(committed_engine, keep)
    before = _rows_pointing_at(committed_engine, [pid], ids)
    assert all(n > 0 for n in before.values()), before  # every table is really exercised

    r = client.delete(f"/api/projects/{pid}")
    assert r.status_code == 204 and r.content == b""

    assert set(_rows_pointing_at(committed_engine, [pid], ids).values()) == {0}
    assert _rows_pointing_at(committed_engine, [keep], kept_ids) == before  # the other project untouched
    assert [p["id"] for p in client.get("/api/projects").json()] == [keep]
    assert_error(client.get(f"/api/runs/{ids[0]}"), 404, "not_found")
    assert_error(client.get(f"/api/runs/{ids[0]}/events"), 404, "not_found")


@pytest.mark.parametrize("where", ["missing", "other_user"])
def test_deleting_a_project_you_do_not_own_is_404(client, committed_engine, where):
    pid = 999_999
    if where == "other_user":
        with committed_engine.begin() as conn:
            uid = conn.execute(insert(users).values(name="someone").returning(users.c.id)).scalar_one()
            pid = conn.execute(insert(projects).values(user_id=uid, name="theirs")
                               .returning(projects.c.id)).scalar_one()
    assert_error(client.delete(f"/api/projects/{pid}"), 404, "not_found")
    if where == "other_user":
        with committed_engine.connect() as conn:
            assert conn.scalar(select(func.count()).select_from(projects).where(projects.c.id == pid)) == 1


@pytest.mark.parametrize("status", ["QUEUED", "PARSING", "VALIDATING", "ESTIMATING", "PUBLISHING"])
def test_a_project_with_an_active_run_is_busy_and_nothing_is_deleted(client, committed_engine, status):
    pid = new_project(client)
    done = submit(client, pid).json()["run_id"]
    finish(committed_engine, done, "CANCELED")
    active = submit(client, pid).json()["run_id"]
    set_run(committed_engine, active, status=status)
    err = assert_error(client.delete(f"/api/projects/{pid}"), 409, "project_busy")
    assert err["details"] == {"active_run_ids": [active]}
    with committed_engine.connect() as conn:
        assert conn.scalar(select(func.count()).select_from(runs).where(runs.c.project_id == pid)) == 2


@pytest.mark.parametrize("status", ["READY", "PUBLISHED", "FAILED", "REJECTED", "CANCELED"])
def test_a_project_whose_runs_are_settled_can_be_deleted(client, committed_engine, status):
    pid = new_project(client)
    finish(committed_engine, submit(client, pid).json()["run_id"], status)
    assert client.delete(f"/api/projects/{pid}").status_code == 204


def test_submit_racing_a_delete_that_locked_first_is_404_and_leaves_nothing(
        client, committed_engine, monkeypatch):
    """Delete holds the project lock; the submit's insert waits on its foreign key
    check, then fails once the delete commits: 404, and no orphan rows."""
    pid = new_project(client)
    inside, release = threading.Event(), threading.Event()
    real_delete = projects_module.delete

    def paused_delete(table):
        inside.set()  # locks taken, nothing deleted or committed yet
        assert release.wait(10)
        return real_delete(table)

    monkeypatch.setattr(projects_module, "delete", paused_delete)
    result: dict = {}
    d = threading.Thread(target=lambda: result.update(d=client.delete(f"/api/projects/{pid}")))
    d.start()
    assert inside.wait(10)
    s = threading.Thread(target=lambda: result.update(s=submit(client, pid, key="k")))
    s.start()
    wait_for_lock_waiter(committed_engine)  # the insert is blocked on the project row
    release.set()
    d.join(10)
    s.join(10)
    assert result["d"].status_code == 204
    assert_error(result["s"], 404, "not_found")
    with committed_engine.connect() as conn:
        assert conn.scalar(select(func.count()).select_from(runs)) == 0
        assert conn.scalar(select(func.count()).select_from(events)) == 0


def test_delete_racing_a_submit_that_inserted_first_is_busy(client, committed_engine):
    """The other order: an uncommitted run insert holds FOR KEY SHARE on the project;
    the delete waits on it, then sees the new QUEUED run and refuses."""
    pid = new_project(client)
    result: dict = {}
    with committed_engine.connect() as conn:
        tx = conn.begin()
        rid = conn.execute(insert(runs).values(project_id=pid, prompt="p").returning(runs.c.id)).scalar_one()
        t = threading.Thread(target=lambda: result.update(r=client.delete(f"/api/projects/{pid}")))
        t.start()
        wait_for_lock_waiter(committed_engine)
        tx.commit()
    t.join(10)
    err = assert_error(result["r"], 409, "project_busy")
    assert err["details"] == {"active_run_ids": [str(rid)]}
