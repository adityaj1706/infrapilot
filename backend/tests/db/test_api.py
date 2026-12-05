"""HTTP API against a real PostgreSQL (make test-db).

The API commits through its own connections, so these tests use
`committed_engine`, which empties the tables afterwards.
"""
from __future__ import annotations

import json
import random
import threading
import time
import uuid

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, insert, select, text, update

from app.api import events as events_module
from app.api import runs as runs_module
from app.api.main import create_app
from app.findings import rules
from app.findings.models import FindingClass
from app.integrations.github import PublishError
from app.models.seed import DEMO_USER_NAME
from app.models.tables import Artifact, Project, Run, RunAttempt, RunEvent, User
from app.runs.steps import DEMO_SPEC, parse_stub
from app.runs.worker import Worker
from app.sandbox.runner import SandboxResult
from app.spec.models import InfraSpec
from tests.db.test_worker import (
    HAPPY_EVENTS,
    FakeEstimate,
    FakePublisher,
    FakeSandbox,
    ScriptedSandbox,
    _step,
    checkov_report,
    passing,
    with_checkov,
)

pytestmark = pytest.mark.db

runs, events, artifacts = Run.__table__, RunEvent.__table__, Artifact.__table__
attempts = RunAttempt.__table__
projects, users = Project.__table__, User.__table__


# --- helpers ------------------------------------------------------------------


def make_client(engine, **kw) -> TestClient:
    kw.setdefault("sse_poll_s", 0.02)
    return TestClient(create_app(engine, **kw))


@pytest.fixture
def client(committed_engine):
    with committed_engine.begin() as conn:
        conn.execute(insert(users).values(name=DEMO_USER_NAME))
    with make_client(committed_engine) as c:
        yield c


def new_project(client, name="p", github_repo="acme/infra") -> int:
    r = client.post("/api/projects", json={"name": name, "github_repo": github_repo})
    assert r.status_code == 201, r.text
    return r.json()["id"]


def submit(client, project_id, prompt="a private bucket", key=None):
    headers = {"Idempotency-Key": key} if key else {}
    return client.post(f"/api/projects/{project_id}/runs", json={"prompt": prompt}, headers=headers)


def set_run(engine, run_id, **values):
    with engine.begin() as conn:
        conn.execute(update(runs).where(runs.c.id == run_id).values(**values))


CREATED = ("created", {"status": "QUEUED"})


def run_row(engine, run_id):
    with engine.connect() as conn:
        return conn.execute(select(runs).where(runs.c.id == run_id)).one()


def event_types(engine, run_id):
    with engine.connect() as conn:
        return conn.execute(select(events.c.type, events.c.payload).where(events.c.run_id == run_id)
                            .order_by(events.c.id)).all()


def add_event(engine, run_id, type_="status", payload=None) -> int:
    with engine.begin() as conn:
        return conn.execute(insert(events).values(run_id=run_id, type=type_, payload=payload or {})
                            .returning(events.c.id)).scalar_one()


def assert_error(resp, status, code):
    assert resp.status_code == status, resp.text
    body = resp.json()
    assert set(body) == {"error"} and set(body["error"]) == {"code", "message", "details"}
    assert body["error"]["code"] == code
    return body["error"]


def wait_for_lock_waiter(engine, timeout=5.0, at_least=1):
    """Block until `at_least` sessions in this database are waiting on a row/index lock."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        with engine.connect() as conn:
            n = conn.scalar(text("SELECT count(*) FROM pg_stat_activity WHERE datname = current_database()"
                                 " AND wait_event_type = 'Lock'"))
        if n >= at_least:
            return
        time.sleep(0.02)
    raise AssertionError(f"fewer than {at_least} sessions started waiting on a lock")


def parse_sse(raw: str) -> list[dict]:
    """Split a stream into events: {"id", "event", "data"} per block; comments ignored."""
    out = []
    for block in raw.split("\n\n"):
        fields: dict = {}
        for line in block.split("\n"):
            if not line or line.startswith(":"):
                continue
            name, _, value = line.partition(": ")
            assert name not in fields, f"repeated field {name!r} in one event: {block[:200]!r}"
            fields[name] = value
        if fields:
            fields["data"] = json.loads(fields["data"])
            out.append(fields)
    return out


def read_stream(client, run_id, headers=None):
    with client.stream("GET", f"/api/runs/{run_id}/events", headers=headers or {}) as r:
        assert r.status_code == 200
        return r, parse_sse(r.read().decode())


# --- projects, submit, status, files --------------------------------------------


def test_project_run_status_and_files_end_to_end(client, committed_engine):
    pid = new_project(client, "infra", github_repo=None)
    listed = client.get("/api/projects").json()
    assert listed == [{"id": pid, "name": "infra", "github_repo": None,
                       "created_at": listed[0]["created_at"], "last_run": None}]

    r = submit(client, pid)
    assert r.status_code == 202 and r.json()["status"] == "QUEUED"
    run_id = r.json()["run_id"]
    assert client.get("/api/projects").json()[0]["last_run"]["id"] == run_id

    run = client.get(f"/api/runs/{run_id}").json()
    assert run["status"] == "QUEUED" and run["spec"] is None and run["attempts"] == []
    assert client.get(f"/api/runs/{run_id}/files").json() == {"attempt": None, "files": []}

    # The worker (fake sandbox) takes it to READY; the API only reads the result.
    assert Worker(committed_engine, publish=FakePublisher(), parse=parse_stub,
                  sandbox=FakeSandbox()).run_once()
    run = client.get(f"/api/runs/{run_id}").json()
    assert run["status"] == "READY" and run["spec"]["name"] == "demo"
    assert [a["attempt_no"] for a in run["attempts"]] == [1]
    assert run["attempts"][0]["findings_count"] == 0
    assert client.get(f"/api/runs/{run_id}/findings").json() == {
        "attempt": 1, "validated": True, "findings": [], "fixed": [], "no_longer_reported": []}
    assert run["repairs"] == []

    files = client.get(f"/api/runs/{run_id}/files").json()
    assert files["attempt"] == 1 and "storage.tf" in {f["path"] for f in files["files"]}
    assert client.get(f"/api/runs/{run_id}/files?attempt=1").json() == files
    assert_error(client.get(f"/api/runs/{run_id}/files?attempt=2"), 404, "not_found")
    assert_error(client.get(f"/api/runs/{run_id}/files?attempt=0"), 422, "validation_error")


def test_files_default_to_the_newest_attempt(client, committed_engine):
    run_id = submit(client, new_project(client)).json()["run_id"]
    with committed_engine.begin() as conn:
        for n in (1, 2):
            conn.execute(insert(artifacts).values(run_id=run_id, attempt_no=n, path="main.tf",
                                                  content=f"# attempt {n}", sha256="x"))
    assert client.get(f"/api/runs/{run_id}/files").json()["attempt"] == 2
    assert client.get(f"/api/runs/{run_id}/files?attempt=1").json()["files"][0]["content"] == "# attempt 1"


FINDING = {"tool": "checkov", "check_id": "CKV_AWS_21", "severity": "medium",
           "resource": "aws_s3_bucket.a", "file": "storage.tf", "message": "versioning",
           "finding_class": "auto_fix"}


def test_findings_default_to_the_newest_attempt(client, committed_engine):
    run_id = submit(client, new_project(client)).json()["run_id"]
    assert client.get(f"/api/runs/{run_id}/findings").json() == {
        "attempt": None, "validated": False, "findings": [], "fixed": [], "no_longer_reported": []}
    with committed_engine.begin() as conn:
        conn.execute(insert(attempts).values(run_id=run_id, attempt_no=1, spec={}, spec_hash="a",
                                             findings=[FINDING]))
        conn.execute(insert(attempts).values(run_id=run_id, attempt_no=2, spec={}, spec_hash="b"))
    # attempt 2 is not validated: FINDING missing from it does not make it "fixed"
    assert client.get(f"/api/runs/{run_id}/findings").json() == {
        "attempt": 2, "validated": False, "findings": [], "fixed": [], "no_longer_reported": []}
    first = client.get(f"/api/runs/{run_id}/findings?attempt=1").json()
    # stored before Task 14: no reason or decision, shown as null rather than guessed
    assert first["findings"] == [{**FINDING, "reason": None, "decision": None}]
    assert_error(client.get(f"/api/runs/{run_id}/findings?attempt=3"), 404, "not_found")
    assert_error(client.get(f"/api/runs/{run_id}/findings?attempt=0"), 422, "validation_error")


class ResultSandbox:
    """Returns one SandboxResult per call, in order: attempt 1, 2, ..."""

    def __init__(self, *results):
        self.results = list(results)

    def __call__(self, files, timeout_s, run_id):
        return self.results.pop(0)


def run_two_attempts(client, engine, second) -> str:
    """Attempt 1 has an auto_fix finding (repaired); attempt 2's sandbox result is `second`."""
    run_id = submit(client, new_project(client)).json()["run_id"]
    sandbox = ResultSandbox(with_checkov(checkov_report(("CKV_AWS_21", "aws_s3_bucket.uploads"))), second)
    assert Worker(engine, publish=FakePublisher(), parse=lambda p: REPAIR_SPEC, sandbox=sandbox).run_once()
    return run_id


CHECKOV_CRASH = _step("checkov", 2, "Traceback (most recent call last): ...")


@pytest.mark.parametrize("second", [
    SandboxResult(schema_version=1, steps=[_step("fmt"), _step("init"), _step("validate"), CHECKOV_CRASH]),
    SandboxResult(schema_version=1, steps=[_step("fmt"), _step("init"), _step("validate", 1)]),
], ids=["checkov-crashed", "validate-failed"])
def test_an_attempt_whose_scan_did_not_complete_fixes_nothing(client, committed_engine, second):
    run_id = run_two_attempts(client, committed_engine, second)
    run = client.get(f"/api/runs/{run_id}").json()
    assert run["status"] == "FAILED" and run["attempt_count"] == 2  # the worker refused attempt 2 too
    second_view = client.get(f"/api/runs/{run_id}/findings?attempt=2").json()
    assert second_view["validated"] is False
    assert second_view["fixed"] == [] and second_view["no_longer_reported"] == []
    assert client.get(f"/api/runs/{run_id}/findings?attempt=1").json()["validated"] is True


def test_a_completed_second_scan_does_fix(client, committed_engine):
    # failing input for the test above: the same run with a clean attempt 2 shows the fix
    run_id = run_two_attempts(client, committed_engine, passing())
    latest = client.get(f"/api/runs/{run_id}/findings").json()
    assert latest["validated"] is True
    assert [x["finding"]["check_id"] for x in latest["fixed"]] == ["CKV_AWS_21"]


REPAIR_SPEC = InfraSpec.model_validate({
    "name": "demo", "network": {"nat_gateway": "none"},
    "buckets": [{"name": "uploads", "versioning": False},
                {"name": "site", "public_read": True}],
    "explicit": ["/buckets/1/public_read"],
})


def repaired_run(client, engine) -> str:
    """Attempt 1: versioning off (fixed by repair) and a locked public bucket; attempt 2: only the lock."""
    run_id = submit(client, new_project(client)).json()["run_id"]
    locked = ("CKV_AWS_56", "aws_s3_bucket_public_access_block.site")
    sandbox = ScriptedSandbox(checkov_report(("CKV_AWS_21", "aws_s3_bucket.uploads"), locked),
                              checkov_report(locked))
    assert Worker(engine, publish=FakePublisher(), parse=lambda p: REPAIR_SPEC, sandbox=sandbox).run_once()
    return run_id


def test_fixed_by_repair_and_recorded_decisions(client, committed_engine):
    run_id = repaired_run(client, committed_engine)
    run = client.get(f"/api/runs/{run_id}").json()
    assert run["status"] == "READY" and [a["attempt_no"] for a in run["attempts"]] == [1, 2]
    assert run["repairs"] == [{"attempt": 1, "path": "/buckets/0/versioning", "from_value": False,
                               "to_value": True, "by": "rule", "finding": "CKV_AWS_21"}]

    latest = client.get(f"/api/runs/{run_id}/findings").json()
    assert latest["attempt"] == 2 and latest["validated"] is True
    [open_] = latest["findings"]
    assert open_["check_id"] == "CKV_AWS_56" and open_["finding_class"] == "needs_user"
    assert open_["decision"]["kind"] == "locked_by_user"
    [fixed] = latest["fixed"]
    assert fixed["finding"]["check_id"] == "CKV_AWS_21"
    assert (fixed["last_seen_attempt"], fixed["fixed_in_attempt"]) == (1, 2)
    assert fixed["patch"]["path"] == "/buckets/0/versioning"
    # failing input: the first attempt has nothing fixed yet
    assert client.get(f"/api/runs/{run_id}/findings?attempt=1").json()["fixed"] == []


LOCKED_CASES = [  # (spec, explicit path, auto_fix check, resource) for every tunable rule field
    ({"buckets": [{"name": "data", "versioning": False}]}, "/buckets/0/versioning",
     "CKV_AWS_21", "aws_s3_bucket.data"),
    ({"buckets": [{"name": "data", "public_read": True}]}, "/buckets/0/public_read",
     "CKV_AWS_56", "aws_s3_bucket_public_access_block.data"),
    ({"databases": [{"name": "main", "backup_days": 0}]}, "/databases/0/backup_days",
     "CKV_AWS_133", "aws_db_instance.main"),
    ({"databases": [{"name": "main", "deletion_protection": False}]}, "/databases/0/deletion_protection",
     "CKV_AWS_293", "aws_db_instance.main"),
]


@pytest.mark.parametrize("components,path,check,resource", LOCKED_CASES, ids=[c[1] for c in LOCKED_CASES])
def test_a_stated_field_is_never_repaired_and_is_the_users_decision(client, committed_engine, components,
                                                                    path, check, resource):
    """Invariant (CLAUDE.md 3): an explicit field with an auto_fix finding is never patched.
    A second, unstated bucket is repaired in the same run, so the loop really ran."""
    data = {"name": "demo", "network": {"nat_gateway": "none"}, **components, "explicit": [path]}
    data["buckets"] = [*data.get("buckets", []), {"name": "other", "versioning": False}]
    spec = InfraSpec.model_validate(data)
    stated = (check, resource)
    other = ("CKV_AWS_21", "aws_s3_bucket.other")
    run_id = submit(client, new_project(client)).json()["run_id"]
    sandbox = ScriptedSandbox(checkov_report(stated, other), checkov_report(stated))
    assert Worker(committed_engine, publish=FakePublisher(), parse=lambda p: spec, sandbox=sandbox).run_once()

    run = client.get(f"/api/runs/{run_id}").json()
    assert run["status"] == "READY"
    repaired = [r["path"] for r in run["repairs"]]
    assert path not in repaired and repaired  # the other bucket was repaired, the stated field never
    # the user's value is kept
    assert _pointer(run["spec"], path) == _pointer(spec.model_dump(mode="json"), path)
    for attempt in (1, 2):
        findings = client.get(f"/api/runs/{run_id}/findings?attempt={attempt}").json()["findings"]
        [f] = [f for f in findings if (f["check_id"], f["resource"]) == stated]
        assert f["finding_class"] == "needs_user"
        assert f["decision"]["kind"] == "locked_by_user"
        assert "You stated this value" in f["decision"]["detail"]


def _pointer(doc, path):
    for part in path.strip("/").split("/"):
        doc = doc[int(part)] if isinstance(doc, list) else doc[part]
    return doc


def test_run_returns_the_estimate_or_why_there_is_none(client, committed_engine):
    run_id = submit(client, new_project(client)).json()["run_id"]
    assert client.get(f"/api/runs/{run_id}").json()["cost"] is None  # not estimated yet
    assert Worker(committed_engine, publish=FakePublisher(), parse=parse_stub, sandbox=FakeSandbox(),
                  estimate=FakeEstimate()).run_once()
    run = client.get(f"/api/runs/{run_id}").json()
    assert run["cost_source"] == "infracost"
    cost = run["cost"]
    assert cost["source"] == "infracost" and cost["monthly_total"] == "58.95" and cost["currency"] == "USD"
    assert cost["resources"][0] == {"name": "aws_db_instance.orders", "type": "aws_db_instance",
                                    "monthly_cost": "58.95", "usage_based": True, "price_not_found": False}

    unavailable = {"source": "unavailable", "reason": "timeout", "message": "slow"}
    set_run(committed_engine, run_id, cost=unavailable, cost_source="unavailable")
    assert client.get(f"/api/runs/{run_id}").json()["cost"] == unavailable


@pytest.mark.parametrize("stored", [
    {"source": "infracost", "monthly_total": "lots"},
    {"source": "guess", "reason": "x", "message": "y"},
], ids=["bad-estimate", "unknown-source"])
def test_unreadable_stored_cost_is_null_not_a_500(client, committed_engine, stored):
    run_id = submit(client, new_project(client)).json()["run_id"]
    set_run(committed_engine, run_id, cost=stored, cost_source="infracost")
    r = client.get(f"/api/runs/{run_id}")
    assert r.status_code == 200 and r.json()["cost"] is None


def test_a_later_rule_table_change_does_not_alter_an_old_runs_reasons(client, committed_engine, monkeypatch):
    run_id = repaired_run(client, committed_engine)
    before = client.get(f"/api/runs/{run_id}/findings").json()
    monkeypatch.setitem(rules.RULES, "CKV_AWS_56", rules.Rule(FindingClass.NEEDS_USER, "high", "changed"))
    monkeypatch.setattr(rules, "NO_AUTOMATIC_FIX", "changed")
    after = client.get(f"/api/runs/{run_id}/findings").json()
    assert after == before
    assert after["findings"][0]["reason"] == "public buckets not restricted: set public_read = false"


def test_invalid_bodies_use_the_error_shape(client):
    pid = new_project(client)
    assert_error(submit(client, pid, prompt="   "), 422, "validation_error")
    assert_error(submit(client, pid, prompt="x" * 4001), 422, "validation_error")
    assert_error(client.post("/api/projects", json={"name": "a", "extra": 1}), 422, "validation_error")


# --- one active run per project ----------------------------------------------------


def test_second_active_run_is_409_with_the_active_run_id(client, committed_engine):
    pid = new_project(client)
    first = submit(client, pid).json()["run_id"]
    err = assert_error(submit(client, pid, prompt="another"), 409, "run_active")
    assert err["details"] == {"active_run_id": first}

    # Another project is not affected; and once the first run ends, a new one is accepted.
    assert submit(client, new_project(client, "other")).status_code == 202
    set_run(committed_engine, first, status="FAILED")
    assert submit(client, pid, prompt="another").status_code == 202


# --- idempotency -----------------------------------------------------------------------


def test_same_key_returns_the_same_run(client, committed_engine):
    pid = new_project(client)
    a = submit(client, pid, key="k1")
    b = submit(client, pid, key="k1")
    assert a.status_code == b.status_code == 202 and a.json() == b.json()

    # Replay also works after the run moved on (only the key constraint is hit then).
    set_run(committed_engine, a.json()["run_id"], status="READY")
    c = submit(client, pid, key="k1")
    assert c.json() == {"run_id": a.json()["run_id"], "status": "READY"}
    with committed_engine.connect() as conn:
        assert conn.scalar(select(func.count()).select_from(runs)) == 1


def test_submit_writes_one_created_event_and_a_replay_adds_none(client, committed_engine):
    pid = new_project(client)
    run_id = submit(client, pid, key="k1").json()["run_id"]
    assert [(e.type, e.payload) for e in event_types(committed_engine, run_id)] == [CREATED]
    assert submit(client, pid, key="k1").json()["run_id"] == run_id
    assert [(e.type, e.payload) for e in event_types(committed_engine, run_id)] == [CREATED]


def test_refused_submits_write_no_event(client, committed_engine):
    pid = new_project(client)
    submit(client, pid)  # active
    assert_error(submit(client, pid, prompt="another"), 409, "run_active")
    with committed_engine.connect() as conn:
        assert conn.scalar(select(func.count()).select_from(events)) == 1  # the first run's only


def test_same_key_with_a_different_prompt_is_409(client):
    pid = new_project(client)
    run_id = submit(client, pid, prompt="a bucket", key="k1").json()["run_id"]
    err = assert_error(submit(client, pid, prompt="a database", key="k1"), 409, "idempotency_key_reused")
    assert err["details"] == {"run_id": run_id}


def test_same_key_in_another_project_is_a_new_run(client):
    a = submit(client, new_project(client, "a"), key="k1").json()["run_id"]
    b = submit(client, new_project(client, "b"), key="k1").json()["run_id"]
    assert a != b


def test_concurrent_same_key_waits_for_the_first_insert_and_returns_it(client, committed_engine):
    """Deterministic race: the first insert is uncommitted while the API submits the same key."""
    pid = new_project(client)
    result = {}
    with committed_engine.connect() as conn:
        tx = conn.begin()
        first = conn.execute(insert(runs).values(project_id=pid, prompt="p", idempotency_key="k")
                             .returning(runs.c.id)).scalar_one()
        t = threading.Thread(target=lambda: result.update(r=submit(client, pid, prompt="p", key="k")))
        t.start()
        wait_for_lock_waiter(committed_engine)  # the API insert is blocked on the unique index
        tx.commit()
    t.join(10)
    assert result["r"].status_code == 202 and result["r"].json()["run_id"] == str(first)


def test_many_threads_same_key_create_exactly_one_run(client, committed_engine):
    pid = new_project(client)
    n = 8
    barrier = threading.Barrier(n)
    results = [None] * n

    def go(i):
        barrier.wait()
        results[i] = submit(client, pid, key="same")

    threads = [threading.Thread(target=go, args=(i,)) for i in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(20)
    assert {r.status_code for r in results} == {202}
    assert len({r.json()["run_id"] for r in results}) == 1
    with committed_engine.connect() as conn:
        assert conn.scalar(select(func.count()).select_from(runs)) == 1


# --- cancel ----------------------------------------------------------------------------


def test_cancel_unclaimed_queued_run_is_immediate(client, committed_engine):
    run_id = submit(client, new_project(client)).json()["run_id"]
    r = client.post(f"/api/runs/{run_id}/cancel")
    assert r.status_code == 202 and r.json() == {"status": "CANCELED", "cancel_requested": False}
    assert run_row(committed_engine, run_id).status == "CANCELED"
    assert [(e.type, e.payload) for e in event_types(committed_engine, run_id)] == [
        CREATED, ("status", {"from": "QUEUED", "to": "CANCELED"})]
    assert Worker(committed_engine, publish=FakePublisher(), parse=parse_stub,
                  sandbox=FakeSandbox()).claim() is None


@pytest.mark.parametrize("status,locked_by", [("PARSING", "w1"), ("VALIDATING", "w1"),
                                              ("QUEUED", "w1")])  # QUEUED but held: not immediate
def test_cancel_working_run_sets_the_flag_once(client, committed_engine, status, locked_by):
    run_id = submit(client, new_project(client)).json()["run_id"]
    set_run(committed_engine, run_id, status=status, locked_by=locked_by)
    for _ in range(2):  # repeated cancel: same answer, one event
        r = client.post(f"/api/runs/{run_id}/cancel")
        assert r.status_code == 202 and r.json() == {"status": status, "cancel_requested": True}
    row = run_row(committed_engine, run_id)
    assert row.status == status and row.cancel_requested is True
    assert [e.type for e in event_types(committed_engine, run_id)] == ["created", "cancel_requested"]


def test_cancel_ready_run_is_immediate(client, committed_engine):
    run_id = submit(client, new_project(client)).json()["run_id"]
    set_run(committed_engine, run_id, status="READY")
    assert client.post(f"/api/runs/{run_id}/cancel").json()["status"] == "CANCELED"
    assert run_row(committed_engine, run_id).status == "CANCELED"


@pytest.mark.parametrize("status", ["PUBLISHING", "PUBLISHED", "REJECTED", "FAILED", "CANCELED"])
def test_cancel_publishing_or_terminal_is_409(client, committed_engine, status):
    run_id = submit(client, new_project(client)).json()["run_id"]
    set_run(committed_engine, run_id, status=status)
    err = assert_error(client.post(f"/api/runs/{run_id}/cancel"), 409, "not_cancelable")
    assert err["details"] == {"status": status} and status in err["message"]
    row = run_row(committed_engine, run_id)
    assert row.status == status and row.cancel_requested is False
    assert [(e.type, e.payload) for e in event_types(committed_engine, run_id)] == [CREATED]


def test_cancel_waits_for_a_claim_in_progress(client, committed_engine):
    """A claim holds the row lock; cancel waits, then sees the claimed run and only sets the flag."""
    run_id = submit(client, new_project(client)).json()["run_id"]
    result = {}
    with committed_engine.connect() as conn:
        tx = conn.begin()
        conn.execute(select(runs.c.id).where(runs.c.id == run_id).with_for_update())
        conn.execute(update(runs).where(runs.c.id == run_id).values(
            status="PARSING", locked_by="w1", heartbeat_at=func.now()))
        t = threading.Thread(target=lambda: result.update(r=client.post(f"/api/runs/{run_id}/cancel")))
        t.start()
        wait_for_lock_waiter(committed_engine)
        tx.commit()
    t.join(10)
    assert result["r"].json() == {"status": "PARSING", "cancel_requested": True}
    row = run_row(committed_engine, run_id)
    assert row.status == "PARSING" and row.cancel_requested and row.locked_by == "w1"


def test_claim_skips_a_run_while_cancel_holds_its_lock(client, committed_engine, monkeypatch):
    """The other order: cancel holds the row lock; the claim skips it and the run ends CANCELED."""
    run_id = submit(client, new_project(client)).json()["run_id"]
    inside, release = threading.Event(), threading.Event()
    real_event = runs_module._event

    def paused_event(*a):
        real_event(*a)
        inside.set()  # the cancel transaction holds the lock and has not committed
        assert release.wait(10)

    monkeypatch.setattr(runs_module, "_event", paused_event)
    result = {}
    t = threading.Thread(target=lambda: result.update(r=client.post(f"/api/runs/{run_id}/cancel")))
    t.start()
    assert inside.wait(10)
    worker = Worker(committed_engine, publish=FakePublisher(), parse=parse_stub, sandbox=FakeSandbox())
    assert worker.claim() is None  # SKIP LOCKED: does not wait, does not take it
    release.set()
    t.join(10)
    assert result["r"].json()["status"] == "CANCELED"
    assert worker.claim() is None  # and a CANCELED run is never claimable afterwards
    row = run_row(committed_engine, run_id)
    assert row.status == "CANCELED" and row.locked_by is None


def race_claim_and_cancel(client, worker, run_id):
    """Start a worker claim and an API cancel at the same moment; return what each got."""
    barrier = threading.Barrier(2)
    got: dict = {}

    def claim():
        barrier.wait()
        time.sleep(random.uniform(0, 0.01))  # noqa: S311 (vary which side wins)
        got["claimed"] = worker.claim()

    def cancel():
        barrier.wait()
        got["cancel"] = client.post(f"/api/runs/{run_id}/cancel")

    threads = [threading.Thread(target=claim), threading.Thread(target=cancel)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(10)
    return got["claimed"], got["cancel"]


def test_cancel_racing_a_claim_is_canceled_or_claimed_never_both(client, committed_engine):
    worker = Worker(committed_engine, publish=FakePublisher(), parse=parse_stub, sandbox=FakeSandbox(),
                    worker_id="racer")
    outcomes = set()
    for i in range(25):
        run_id = submit(client, new_project(client, f"p{i}")).json()["run_id"]
        claimed, cancel = race_claim_and_cancel(client, worker, run_id)
        row = run_row(committed_engine, run_id)
        assert cancel.status_code == 202
        if claimed is None:
            assert row.status == "CANCELED" and row.locked_by is None
            outcomes.add("canceled")
        else:
            assert str(claimed.run_id) == run_id
            assert row.status == "PARSING" and row.locked_by == "racer" and row.cancel_requested
            outcomes.add("claimed")
    print(f"race outcomes seen: {sorted(outcomes)}")


# --- SSE ---------------------------------------------------------------------------------


def test_sse_streams_a_live_run_in_order_until_ready(client, committed_engine):
    run_id = submit(client, new_project(client)).json()["run_id"]

    def work():
        time.sleep(0.2)  # the stream is already polling a QUEUED run
        Worker(committed_engine, publish=FakePublisher(), parse=parse_stub, sandbox=FakeSandbox()).run_once()

    t = threading.Thread(target=work)
    t.start()
    r, evs = read_stream(client, run_id)
    t.join(10)
    assert r.headers["content-type"].startswith("text/event-stream")
    assert r.headers["cache-control"] == "no-cache" and r.headers["x-accel-buffering"] == "no"

    *body, end = evs
    assert end == {"event": "end", "data": {"status": "READY"}} and "id" not in end
    assert [(e["data"]["payload"]["from"], e["data"]["payload"]["to"]) if e["data"]["type"] == "status"
            else (e["data"]["type"],) for e in body] == [("created",), *HAPPY_EVENTS]
    assert body[0]["data"]["payload"] == {"status": "QUEUED"}  # every stream starts at QUEUED
    ids = [int(e["id"]) for e in body]
    assert ids == sorted(ids) and len(set(ids)) == len(ids)
    assert all(e["data"]["id"] == int(e["id"]) for e in body)


def test_sse_resume_with_last_event_id_sends_only_newer_events(client, committed_engine):
    run_id = submit(client, new_project(client)).json()["run_id"]
    ids = [add_event(committed_engine, run_id, payload={"n": n}) for n in range(5)]
    set_run(committed_engine, run_id, status="CANCELED")

    _, evs = read_stream(client, run_id, {"Last-Event-ID": str(ids[1])})
    assert [int(e["id"]) for e in evs[:-1]] == ids[2:]
    assert evs[-1] == {"event": "end", "data": {"status": "CANCELED"}}

    _, evs = read_stream(client, run_id, {"Last-Event-ID": str(ids[-1])})
    assert evs == [{"event": "end", "data": {"status": "CANCELED"}}]

    assert_error(client.get(f"/api/runs/{run_id}/events", headers={"Last-Event-ID": "abc"}),
                 400, "bad_request")


def test_sse_sends_more_than_one_batch(client, committed_engine):
    run_id = submit(client, new_project(client)).json()["run_id"]
    with committed_engine.begin() as conn:
        conn.execute(insert(events), [{"run_id": run_id, "type": "t", "payload": {"n": n}}
                                      for n in range(events_module.BATCH + 5)])
    set_run(committed_engine, run_id, status="FAILED")
    _, evs = read_stream(client, run_id)
    assert evs[0]["data"]["type"] == "created"
    assert [e["data"]["payload"]["n"] for e in evs[1:-1]] == list(range(events_module.BATCH + 5))


def test_sse_long_multiline_payload_is_one_event(client, committed_engine):
    run_id = submit(client, new_project(client)).json()["run_id"]
    payload = {"stderr": "line one\nline two\n\n" + "x" * 200_000, "nested": {"a": [1, 2]}}
    eid = add_event(committed_engine, run_id, type_="tool_output", payload=payload)
    set_run(committed_engine, run_id, status="READY")
    with client.stream("GET", f"/api/runs/{run_id}/events") as r:
        raw = r.read().decode()
    _created, first, end = raw.split("\n\n")[:3]
    assert first.count("\n") == 1  # exactly "id: ..." and "data: ..."
    evs = parse_sse(raw)
    assert len(evs) == 3 and evs[1]["id"] == str(eid)
    assert evs[1]["data"]["type"] == "tool_output" and evs[1]["data"]["payload"] == payload


def test_sse_keepalive_and_stops_polling_after_disconnect(committed_engine, monkeypatch):
    with committed_engine.begin() as conn:
        conn.execute(insert(users).values(name=DEMO_USER_NAME))
    polls = []
    real_poll = events_module.poll
    monkeypatch.setattr(events_module, "poll", lambda *a: (polls.append(1), real_poll(*a))[1])

    with make_client(committed_engine, sse_poll_s=0.02, sse_keepalive_s=0.05) as client:
        run_id = submit(client, new_project(client)).json()["run_id"]  # stays QUEUED
        with client.stream("GET", f"/api/runs/{run_id}/events") as r:
            seen = ""
            for chunk in r.iter_text():
                seen += chunk
                if ": keep-alive" in seen:
                    break
        # Leaving the block closed the stream mid-way (a client disconnect).
        time.sleep(0.2)
        after_close = len(polls)
        time.sleep(0.3)
        assert len(polls) == after_close, "the stream kept polling after the client left"
        assert after_close > 0


# --- 404 / 503 -------------------------------------------------------------------------


def test_unknown_or_foreign_ids_are_404(client, committed_engine):
    missing = uuid.uuid4()
    for method, path in [("GET", f"/api/runs/{missing}"), ("GET", f"/api/runs/{missing}/files"),
                         ("GET", f"/api/runs/{missing}/findings"),
                         ("GET", f"/api/runs/{missing}/events"), ("POST", f"/api/runs/{missing}/cancel")]:
        assert_error(client.request(method, path), 404, "not_found")
    assert_error(submit(client, 999_999), 404, "not_found")
    assert_error(client.get("/api/runs/not-a-uuid"), 422, "validation_error")
    assert_error(client.get("/api/nope"), 404, "not_found")

    # Another user's project and run are invisible to the demo user.
    with committed_engine.begin() as conn:
        other = conn.execute(insert(users).values(name="someone").returning(users.c.id)).scalar_one()
        pid = conn.execute(insert(projects).values(user_id=other, name="x")
                           .returning(projects.c.id)).scalar_one()
        rid = conn.execute(insert(runs).values(project_id=pid, prompt="p")
                           .returning(runs.c.id)).scalar_one()
    assert_error(submit(client, pid), 404, "not_found")
    assert_error(client.get(f"/api/runs/{rid}"), 404, "not_found")
    assert_error(client.get(f"/api/runs/{rid}/findings"), 404, "not_found")
    assert_error(client.post(f"/api/runs/{rid}/cancel"), 404, "not_found")
    assert run_row(committed_engine, rid).status == "QUEUED"
    assert client.get("/api/projects").json() == []


def test_missing_demo_user_is_503(committed_engine):
    with make_client(committed_engine) as client:
        assert_error(client.get("/api/projects"), 503, "demo_user_missing")


def test_key_lookup_wins_even_if_the_active_index_is_reported(client, committed_engine):
    """Postgres reports whichever unique index it checks first (today: the key index, the older
    one). If that order flips, a retry must still get its own run back, not a run_active 409."""
    pid = new_project(client)
    run_id = submit(client, pid, key="k").json()["run_id"]
    with committed_engine.connect() as conn:
        replay = runs_module._explain_conflict(conn, pid, "a private bucket", "k", None,
                                               runs_module.ONE_ACTIVE_INDEX)
    assert str(replay.run_id) == run_id


def test_prompt_with_a_secret_is_refused_before_it_is_stored(client, committed_engine):
    pid = new_project(client)
    key_id = "AKIA" + "IOSFODNN7EXAMPL" + "E"  # built at runtime: no key-shaped literal in git
    r = submit(client, pid, prompt=f"a private bucket; use {key_id}", key="k-secret")
    assert_error(r, 422, "possible_secret")
    assert "AWS access key ID" in r.json()["error"]["message"]
    assert key_id not in r.text  # never echoed
    with committed_engine.connect() as conn:
        assert conn.scalar(select(func.count()).select_from(runs)) == 0
    # A normal prompt that mentions passwords is accepted.
    assert submit(client, pid, prompt="a postgres db with a strict password policy").status_code == 202


# --- approve (Task 16) ----------------------------------------------------------------


def blocker(check_id, cls, severity="medium", resource="aws_s3_bucket.a"):
    return {"tool": "checkov", "check_id": check_id, "severity": severity, "resource": resource,
            "file": "storage.tf", "message": f"msg {check_id}", "finding_class": cls}


BASELINE_F = blocker("CKV_BASE", "accepted_baseline", "high")


def ready_run(client, engine, findings, project_id=None) -> str:
    """A READY run whose latest attempt (2) has `findings`; attempt 1 has others."""
    run_id = submit(client, project_id or new_project(client)).json()["run_id"]
    with engine.begin() as conn:
        conn.execute(insert(attempts).values(run_id=run_id, attempt_no=1, spec={}, spec_hash="a",
                                             findings=[blocker("CKV_OLD", "needs_user")]))
        conn.execute(insert(attempts).values(run_id=run_id, attempt_no=2, spec={}, spec_hash="b",
                                             findings=findings))
    set_run(engine, run_id, status="READY", attempt_count=2)
    return run_id


def approve(client, run_id, *acceptances):
    body = {"accepted_findings": [{"check_id": c, "resource": r, "reason": why} for c, r, why in acceptances]}
    return client.post(f"/api/runs/{run_id}/approve", json=body)


def snapshot(engine, run_id):
    row = run_row(engine, run_id)
    return row.status, row.accepted_findings, row.error, event_types(engine, run_id)


def ref(check_id, resource="aws_s3_bucket.a"):
    return {"check_id": check_id, "resource": resource}


@pytest.mark.parametrize("status", ["QUEUED", "VALIDATING", "PUBLISHING", "PUBLISHED", "FAILED", "CANCELED"])
def test_approve_is_409_unless_ready(client, committed_engine, status):
    run_id = ready_run(client, committed_engine, [BASELINE_F])
    set_run(committed_engine, run_id, status=status)
    before = snapshot(committed_engine, run_id)
    err = assert_error(approve(client, run_id), 409, "not_ready")
    assert err["details"] == {"status": status}
    assert snapshot(committed_engine, run_id) == before


@pytest.mark.parametrize("finding", [
    blocker("CKV_LOW", "needs_user", "low"),
    blocker("CKV_AWS_21", "auto_fix"),  # left open when repair stopped
    blocker("CKV_NEW", "llm_fix", "high"),
], ids=["low-needs_user", "open-auto_fix", "llm_fix"])
def test_each_unaccepted_blocker_blocks_and_accepting_it_passes(client, committed_engine, finding):
    run_id = ready_run(client, committed_engine, [finding, BASELINE_F])
    before = snapshot(committed_engine, run_id)
    err = assert_error(approve(client, run_id), 409, "approval_incomplete")
    assert err["details"] == {"missing": [ref(finding["check_id"])], "blank": [], "duplicate": [],
                              "unmatched": []}
    assert snapshot(committed_engine, run_id) == before
    # the same run, accepted: passes (baseline needs no acceptance; attempt 1's CKV_OLD is ignored)
    r = approve(client, run_id, (finding["check_id"], "aws_s3_bucket.a", "we accept it"))
    assert r.status_code == 202 and r.json() == {"status": "PUBLISHING"}


def test_blank_reason_is_409_naming_the_finding(client, committed_engine):
    run_id = ready_run(client, committed_engine, [blocker("A", "needs_user"), blocker("B", "llm_fix")])
    r = approve(client, run_id, ("A", "aws_s3_bucket.a", "   "), ("B", "aws_s3_bucket.a", "ok"))
    err = assert_error(r, 409, "approval_incomplete")
    assert err["details"]["blank"] == [ref("A")] and err["details"]["missing"] == []
    assert run_row(committed_engine, run_id).status == "READY"


def test_acceptance_that_matches_nothing_is_rejected(client, committed_engine):
    run_id = ready_run(client, committed_engine, [blocker("A", "needs_user"), BASELINE_F])
    err = assert_error(approve(client, run_id, ("A", "aws_s3_bucket.a", "ok"),
                               ("CKV_OLD", "aws_s3_bucket.a", "from attempt 1"),
                               ("CKV_BASE", "aws_s3_bucket.a", "baseline")),
                       409, "approval_incomplete")
    assert err["details"]["unmatched"] == [ref("CKV_OLD"), ref("CKV_BASE")]
    assert "2 acceptances match no open finding" in err["message"]
    assert run_row(committed_engine, run_id).status == "READY"


@pytest.mark.parametrize("reason,code", [("x" * 500, 202), ("  " + "x" * 500 + "  ", 202), ("x" * 501, 422)])
def test_reason_length_limit_counts_after_trimming(client, committed_engine, reason, code):
    run_id = ready_run(client, committed_engine, [blocker("A", "needs_user")])
    r = approve(client, run_id, ("A", "aws_s3_bucket.a", reason))
    assert r.status_code == code, r.text


def test_malformed_body_is_422(client, committed_engine):
    run_id = ready_run(client, committed_engine, [])
    assert_error(client.post(f"/api/runs/{run_id}/approve", json={"accepted_findings": [{"check_id": "A"}]}),
                 422, "validation_error")
    assert_error(client.post(f"/api/runs/{run_id}/approve", json={"accepted": []}), 422, "validation_error")
    assert_error(approve(client, run_id, *[("A", f"r{i}", "x") for i in range(201)]), 422, "validation_error")
    assert_error(approve(client, uuid.uuid4()), 404, "not_found")


def test_another_active_run_is_409_with_its_id_and_nothing_written(client, committed_engine):
    pid = new_project(client)
    run_id = ready_run(client, committed_engine, [blocker("A", "needs_user")], project_id=pid)
    other = submit(client, pid, prompt="another").json()["run_id"]  # READY is not active, so allowed
    before = snapshot(committed_engine, run_id)
    err = assert_error(approve(client, run_id, ("A", "aws_s3_bucket.a", "ok")), 409, "run_active")
    assert err["details"] == {"active_run_id": other}
    assert snapshot(committed_engine, run_id) == before
    assert before[1] is None  # no acceptances stored


def test_success_writes_transition_events_and_acceptances(client, committed_engine):
    run_id = ready_run(client, committed_engine, [blocker("A", "needs_user", "low"),
                                                  blocker("B", "llm_fix", "high"), BASELINE_F])
    set_run(committed_engine, run_id, error={"class": "github_unavailable"})  # from an earlier try
    before = event_types(committed_engine, run_id)
    r = approve(client, run_id, ("B", "aws_s3_bucket.a", " no rule yet; reviewed by hand "),
                ("A", "aws_s3_bucket.a", "<b>@octocat</b> [x](y)"))
    assert r.status_code == 202, r.text
    row = run_row(committed_engine, run_id)
    assert row.status == "PUBLISHING" and row.error is None
    assert row.accepted_findings == {"attempt": 2, "findings": [
        {"tool": "checkov", "check_id": "A", "resource": "aws_s3_bucket.a", "severity": "low",
         "message": "msg A", "reason": "<b>@octocat</b> [x](y)"},  # stored as typed; escaped on output
        {"tool": "checkov", "check_id": "B", "resource": "aws_s3_bucket.a", "severity": "high",
         "message": "msg B", "reason": "no rule yet; reviewed by hand"},
    ]}
    assert event_types(committed_engine, run_id)[len(before):] == [
        ("status", {"from": "READY", "to": "PUBLISHING"}), ("approved", {"attempt": 2, "accepted": 2})]
    run = client.get(f"/api/runs/{run_id}").json()
    assert run["accepted_findings"] == row.accepted_findings


def test_two_approves_at_once_exactly_one_succeeds(client, committed_engine):
    run_id = ready_run(client, committed_engine, [blocker("A", "needs_user")])
    results = []
    with committed_engine.connect() as conn:
        tx = conn.begin()
        conn.execute(select(runs.c.id).where(runs.c.id == run_id).with_for_update())  # hold the row
        threads = [threading.Thread(target=lambda: results.append(
            approve(client, run_id, ("A", "aws_s3_bucket.a", "ok")))) for _ in range(2)]
        for t in threads:
            t.start()
        wait_for_lock_waiter(committed_engine, at_least=2)  # both approves queue on the row lock
        tx.commit()
    for t in threads:
        t.join(10)
    assert sorted(r.status_code for r in results) == [202, 409]
    loser = next(r for r in results if r.status_code == 409)
    assert loser.json()["error"]["code"] == "not_ready"
    assert [t for t, _ in event_types(committed_engine, run_id)].count("approved") == 1


def test_approve_then_publish_ends_published_with_the_pr(client, committed_engine):
    run_id = ready_run(client, committed_engine, [blocker("A", "needs_user")])
    assert_error(client.get(f"/api/runs/{run_id}/pr"), 404, "not_found")  # not published yet
    assert client.get(f"/api/runs/{run_id}").json()["pr"] is None
    assert approve(client, run_id, ("A", "aws_s3_bucket.a", "ok")).status_code == 202
    publish = FakePublisher()
    worker = Worker(committed_engine, publish=publish, parse=parse_stub)
    with committed_engine.begin() as conn:  # files of the approved attempt
        conn.execute(insert(artifacts).values(run_id=run_id, attempt_no=2, path="versions.tf",
                                              content="terraform {}\n", sha256="x"))
    set_run(committed_engine, run_id, spec=DEMO_SPEC)
    assert worker.run_once()
    pr = {"url": "https://github.com/acme/infra/pull/7", "number": 7,
          "branch": f"infrapilot/run-{run_id.replace('-', '')[:12]}"}
    assert run_row(committed_engine, run_id).status == "PUBLISHED"
    assert client.get(f"/api/runs/{run_id}/pr").json() == pr
    assert client.get(f"/api/runs/{run_id}").json()["pr"] == pr
    assert publish.calls[0].repo == "acme/infra"
    assert_error(client.get(f"/api/runs/{uuid.uuid4()}/pr"), 404, "not_found")


def test_publish_failure_returns_to_ready_and_allows_another_approval(client, committed_engine):
    run_id = ready_run(client, committed_engine, [blocker("A", "needs_user")])
    assert approve(client, run_id, ("A", "aws_s3_bucket.a", "ok")).status_code == 202
    failing = FakePublisher(PublishError("github_not_configured", "GitHub token not configured"))
    with committed_engine.begin() as conn:
        conn.execute(insert(artifacts).values(run_id=run_id, attempt_no=2, path="versions.tf",
                                              content="terraform {}\n", sha256="x"))
    set_run(committed_engine, run_id, spec=DEMO_SPEC)
    assert Worker(committed_engine, publish=failing, parse=parse_stub).run_once()
    row = run_row(committed_engine, run_id)
    assert row.status == "READY" and row.locked_by is None
    assert row.error == {"state": "PUBLISHING", "class": "github_not_configured",
                         "message": "GitHub token not configured"}
    assert row.accepted_findings["findings"][0]["reason"] == "ok"  # kept for the next try
    assert event_types(committed_engine, run_id)[-2:] == [
        ("publish_failed", {"class": "github_not_configured", "message": "GitHub token not configured"}),
        ("status", {"from": "PUBLISHING", "to": "READY", "error": row.error}),
    ]
    assert client.get(f"/api/runs/{run_id}").json()["error"] == row.error  # what the run page shows
    assert_error(client.get(f"/api/runs/{run_id}/pr"), 404, "not_found")
    # READY again, so the stream ends and another approval is accepted
    assert approve(client, run_id, ("A", "aws_s3_bucket.a", "ok")).status_code == 202
    assert run_row(committed_engine, run_id).error is None


def test_approve_without_a_github_repo_is_409_and_writes_nothing(client, committed_engine):
    pid = new_project(client, github_repo=None)
    run_id = ready_run(client, committed_engine, [blocker("A", "needs_user")], project_id=pid)
    before = snapshot(committed_engine, run_id)
    err = assert_error(approve(client, run_id, ("A", "aws_s3_bucket.a", "ok")), 409, "no_github_repo")
    assert "GitHub repository" in err["message"]
    assert snapshot(committed_engine, run_id) == before and before[0] == "READY"



@pytest.mark.parametrize("reason,stored", [
    (" \n  first line\nsecond line 　\t", "first line\nsecond line"),  # inner newline kept
    (" " * 20 + "x" * 500 + "\n\n", "x" * 500),  # Unicode spaces never count toward 500
])
def test_multiline_and_unicode_whitespace_trimmed_before_limit(client, committed_engine, reason, stored):
    run_id = ready_run(client, committed_engine, [blocker("A", "needs_user")])
    assert approve(client, run_id, ("A", "aws_s3_bucket.a", reason)).status_code == 202
    assert run_row(committed_engine, run_id).accepted_findings["findings"][0]["reason"] == stored


@pytest.mark.parametrize("reason", [" 　\n\t\r", "   "])
def test_unicode_only_whitespace_is_a_blank_reason(client, committed_engine, reason):
    run_id = ready_run(client, committed_engine, [blocker("A", "needs_user")])
    err = assert_error(approve(client, run_id, ("A", "aws_s3_bucket.a", reason)), 409, "approval_incomplete")
    assert err["details"]["blank"] == [ref("A")]
