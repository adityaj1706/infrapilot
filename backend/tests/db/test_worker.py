"""Worker against a real PostgreSQL with a fake sandbox (make test-db).

These tests commit, so they use `committed_engine`, which empties the
tables afterwards.
"""
from __future__ import annotations

import json
import threading
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path

import docker.errors
import pytest
import requests
from sqlalchemy import create_engine, func, select, text, update
from sqlalchemy.exc import OperationalError

from app.integrations.github import PublishError, PublishRequest, PullRequest
from app.integrations.infracost import InfracostError, files_hash, parse_output
from app.integrations.llm import FakeLLMClient, LLMTransientError
from app.models.tables import Artifact, Project, Run, RunAttempt, RunEvent, User
from app.runs import steps
from app.runs.enqueue import enqueue
from app.runs.states import RunStatus as S
from app.runs.steps import DEMO_SPEC, StepContext, generating, parse_stub, validating
from app.runs.worker import Claimed, Worker
from app.sandbox.runner import SandboxError, SandboxResult, StepResult
from app.spec.models import InfraSpec
from app.spec.parser import parse_prompt_detailed
from app.terraform.renderer import render

pytestmark = pytest.mark.db

runs, events = Run.__table__, RunEvent.__table__
attempts, artifacts = RunAttempt.__table__, Artifact.__table__
DEMO_FILES = set(render(InfraSpec.model_validate(DEMO_SPEC)))
# Shaped like real Checkov output: failed checks are listed under "results".
CHECKOV_OK = json.dumps({
    "check_type": "terraform",
    "results": {"passed_checks": [], "failed_checks": [], "skipped_checks": [], "parsing_errors": []},
    "summary": {"passed": 3, "failed": 0, "skipped": 0, "parsing_errors": 0},
})
HAPPY_EVENTS = [("QUEUED", "PARSING"), ("parsed",), ("PARSING", "GENERATING"),
                ("GENERATING", "VALIDATING"),
                ("VALIDATING", "ESTIMATING"), ("cost",), ("ESTIMATING", "READY")]


def _step(name, code=0, stdout="", timed_out=False):
    return StepResult(name=name, exit_code=code, timed_out=timed_out, duration_ms=5, stdout=stdout, stderr="")


def passing() -> SandboxResult:
    return SandboxResult(schema_version=1, steps=[
        _step("fmt"), _step("init"), _step("validate"), _step("checkov", 1, CHECKOV_OK)])


class FakeSandbox:
    """Returns `outcome` (or raises it). `during` runs inside the call, while it 'blocks'."""

    def __init__(self, outcome=None, during=None):
        self.outcome = outcome if outcome is not None else passing()
        self.during = during
        self.calls: list[tuple[dict, int, str]] = []

    def __call__(self, files, timeout_s, run_id):
        self.calls.append((files, timeout_s, run_id))
        if self.during:
            self.during()
        if isinstance(self.outcome, BaseException):
            raise self.outcome
        return self.outcome


class FakePublisher:
    """Records each PublishRequest; returns a PR or raises `outcome`."""

    def __init__(self, outcome=None):
        self.outcome = outcome
        self.calls: list[PublishRequest] = []

    def __call__(self, req: PublishRequest) -> PullRequest:
        self.calls.append(req)
        if isinstance(self.outcome, BaseException):
            raise self.outcome
        return PullRequest(url="https://github.com/acme/infra/pull/7", number=7, branch=req.branch)


def new_run(engine, prompt="a bucket", repo="acme/infra", project_name="p", **values) -> uuid.UUID:
    """A committed run in its own project (one active run per project)."""
    with engine.begin() as conn:
        user_id = conn.execute(User.__table__.insert().values(name="u").returning(User.id)).scalar_one()
        project_id = conn.execute(
            Project.__table__.insert().values(user_id=user_id, name=project_name, github_repo=repo)
            .returning(Project.id)
        ).scalar_one()
        return conn.execute(
            runs.insert().values(project_id=project_id, prompt=prompt, **values).returning(runs.c.id)
        ).scalar_one()


def get_run(engine, run_id):
    with engine.connect() as conn:
        return conn.execute(select(runs).where(runs.c.id == run_id)).one()


def status_events(engine, run_id):
    with engine.connect() as conn:
        rows = conn.execute(select(events.c.type, events.c.payload)
                            .where(events.c.run_id == run_id).order_by(events.c.id)).all()
    return [(r.payload["from"], r.payload["to"]) if r.type == "status" else (r.type,) for r in rows]


def count(engine, table, run_id):
    with engine.connect() as conn:
        return conn.scalar(select(func.count()).select_from(table).where(table.c.run_id == run_id))


def make_worker(engine, **kw) -> Worker:
    kw.setdefault("sandbox", FakeSandbox())
    kw.setdefault("parse", parse_stub)
    kw.setdefault("publish", FakePublisher())
    return Worker(engine, worker_id=kw.pop("worker_id", f"test-{uuid.uuid4().hex[:6]}"), **kw)


def set_run(engine, run_id, **values):
    with engine.begin() as conn:
        conn.execute(update(runs).where(runs.c.id == run_id).values(**values))


# --- happy path ----------------------------------------------------------------

def test_run_reaches_ready_with_one_attempt_and_its_files(committed_engine):
    eng = committed_engine
    run_id = new_run(eng)
    sandbox = FakeSandbox()
    w = make_worker(eng, sandbox=sandbox)

    assert w.run_once() is True
    run = get_run(eng, run_id)
    assert run.status == "READY"
    assert run.spec == parse_stub("").model_dump(mode="json")
    assert run.attempt_count == 1 and run.cost_source == "unavailable"  # no estimator: no key
    assert run.cost == {"source": "unavailable", "reason": "no_api_key",
                        "message": "INFRACOST_API_KEY is not set"}
    assert run.locked_by is None and run.heartbeat_at is None and run.error is None
    assert status_events(eng, run_id) == HAPPY_EVENTS
    with eng.connect() as conn:
        att = conn.execute(select(attempts).where(attempts.c.run_id == run_id)).one()
        paths = conn.scalars(select(artifacts.c.path).where(artifacts.c.run_id == run_id)).all()
    assert att.attempt_no == 1 and att.tool_results["steps"][0]["name"] == "fmt"
    assert att.duration_ms is not None and att.spec_hash == InfraSpec.model_validate(run.spec).spec_hash()
    assert sorted(paths) == sorted(DEMO_FILES)
    # The sandbox got the stored files and the run id for its container labels.
    files, timeout_s, label_run_id = sandbox.calls[0]
    assert set(files) == DEMO_FILES and label_run_id == str(run_id) and timeout_s == 120
    assert w.run_once() is False  # READY is not claimable


# --- failure paths -----------------------------------------------------------------

@pytest.mark.parametrize(
    "outcome,cls,has_results",
    [
        (SandboxResult(schema_version=1, steps=[_step("fmt", 3), _step("init"), _step("validate"),
                                                 _step("checkov", 0, CHECKOV_OK)]), "internal", True),
        (SandboxResult(schema_version=1, steps=[], timed_out=True), "sandbox_timeout", True),
        (passing().model_copy(update={"oom_killed": True}), "sandbox_oom", True),
        (SandboxResult(schema_version=1, steps=[_step("fmt"), _step("init"), _step("validate"),
                                                 _step("checkov", 2)]), "sandbox_error", True),
        (SandboxError("result missing"), "sandbox_error", False),
        (docker.errors.DockerException("daemon down"), "sandbox_unavailable", False),
        (SandboxResult(schema_version=1, steps=[_step("unpack", 1)], disk_full=True), "sandbox_disk_full",
         True),
    ],
    ids=["fmt-fails", "timeout", "oom", "checkov-incomplete", "sandbox-error", "docker-down", "disk-full"],
)
def test_validating_failures_end_failed_with_class(committed_engine, outcome, cls, has_results):
    eng = committed_engine
    run_id = new_run(eng)
    make_worker(eng, sandbox=FakeSandbox(outcome)).run_once()
    run = get_run(eng, run_id)
    assert run.status == "FAILED" and run.locked_by is None
    assert run.error["state"] == "VALIDATING" and run.error["class"] == cls and run.error["message"]
    with eng.connect() as conn:
        last = conn.execute(select(events.c.payload).where(events.c.run_id == run_id)
                            .order_by(events.c.id.desc()).limit(1)).scalar_one()
        tool_results = conn.scalar(select(attempts.c.tool_results).where(attempts.c.run_id == run_id))
    assert last == {"from": "VALIDATING", "to": "FAILED", "error": run.error}
    assert (tool_results is not None) == has_results  # kept for inspection when there is a result


# --- findings ---------------------------------------------------------------------------

FIXTURES = Path(__file__).parent.parent / "fixtures" / "tools"


def with_checkov(report: str) -> SandboxResult:
    """A passing Terraform run whose Checkov step printed `report`."""
    return SandboxResult(schema_version=1, steps=[
        _step("fmt"), _step("init"), _step("validate"), _step("checkov", 1, report)])


def attempt_findings(engine, run_id):
    with engine.connect() as conn:
        return conn.scalar(select(attempts.c.findings).where(attempts.c.run_id == run_id))


def test_validating_stores_classified_findings(committed_engine):
    eng = committed_engine
    report = (FIXTURES / "checkov-site-assets.json").read_text(encoding="utf-8")
    run_id = new_run(eng)
    make_worker(eng, sandbox=FakeSandbox(with_checkov(report))).run_once()
    assert get_run(eng, run_id).status == "READY"  # findings are data, not a failure (no repair yet)
    findings = attempt_findings(eng, run_id)
    assert len(findings) == 17
    by_key = {(f["check_id"], f["resource"]): f for f in findings}
    public_block = by_key[("CKV_AWS_54", "aws_s3_bucket_public_access_block.public-www")]
    assert public_block["finding_class"] == "auto_fix" and public_block["severity"] == "high"
    assert by_key[("CKV_AWS_144", "aws_s3_bucket.assets")]["finding_class"] == "accepted_baseline"
    assert by_key[("CKV_AWS_21", "aws_s3_bucket.public-www")]["file"] == "storage.tf"


def test_unreadable_checkov_report_fails_instead_of_looking_clean(committed_engine):
    """Counts say 1 failed but no failed check is listed: a report we cannot trust."""
    eng = committed_engine
    summary_only = json.dumps({"summary": {"passed": 3, "failed": 1, "parsing_errors": 0}})
    run_id = new_run(eng)
    make_worker(eng, sandbox=FakeSandbox(with_checkov(summary_only))).run_once()
    run = get_run(eng, run_id)
    assert run.status == "FAILED" and run.error["class"] == "sandbox_error"
    assert "unreadable" in run.error["message"]


def test_template_errors_are_kept_as_internal_findings(committed_engine):
    eng = committed_engine
    fmt_out = (FIXTURES / "fmt-diff.txt").read_text(encoding="utf-8")
    validate_out = (FIXTURES / "validate-error.json").read_text(encoding="utf-8")
    outcome = SandboxResult(schema_version=1, steps=[
        _step("fmt", 3, fmt_out), _step("init"), _step("validate", 1, validate_out)])
    run_id = new_run(eng)
    make_worker(eng, sandbox=FakeSandbox(outcome)).run_once()
    run = get_run(eng, run_id)
    assert run.status == "FAILED" and run.error["class"] == "internal"  # never repaired
    findings = attempt_findings(eng, run_id)
    assert {(f["tool"], f["finding_class"]) for f in findings} == {
        ("terraform_fmt", "internal"), ("terraform_validate", "internal")}


# --- PARSING with the real parser and a scripted LLM -------------------------------

def llm_parse(*script):
    client = FakeLLMClient(script)
    return client, lambda prompt: parse_prompt_detailed(prompt, client, sleep=lambda s: None)


def parsed_payload(eng, run_id):
    with eng.connect() as conn:
        return conn.scalar(select(events.c.payload).where(events.c.run_id == run_id,
                                                          events.c.type == "parsed"))


def test_prompt_is_parsed_by_the_llm_and_reaches_ready(committed_engine):
    eng = committed_engine
    run_id = new_run(eng)
    spec = {"name": "shop", "region": "eu-west-1", "network": {"nat_gateway": "none"},
            "buckets": [{"name": "invoices", "versioning": False}],
            "explicit": ["/region", "/buckets/0/versioning"],
            "assumptions": ["Project name not stated; used shop"],
            "unsupported": [{"request": "CDN", "reason": "not a supported component"}]}
    client, parse = llm_parse(json.dumps({**spec, "name": "Bad Name"}), json.dumps(spec))
    make_worker(eng, parse=parse).run_once()

    run = get_run(eng, run_id)
    assert run.status == "READY" and run.error is None
    assert run.spec == InfraSpec.model_validate(spec).model_dump(mode="json")
    assert run.explicit_paths == ["/region", "/buckets/0/versioning"]
    assert run.spec["unsupported"] == spec["unsupported"]  # partial ask: kept on the spec
    assert client.calls[0]["user"] == "<user_request>a bucket</user_request>"
    assert len(client.calls) == 2  # one re-ask
    assert status_events(eng, run_id) == HAPPY_EVENTS
    assert parsed_payload(eng, run_id) == {"services": 0, "databases": 0, "buckets": 1, "assumptions": 1,
                                           "unsupported": 1, "model": "fake", "fallback": False}


def test_unsupported_prompt_is_rejected_with_reasons(committed_engine):
    eng = committed_engine
    run_id = new_run(eng)
    spec = {"name": "gke", "network": {"nat_gateway": "none"},
            "unsupported": [{"request": "GKE cluster", "reason": "Only AWS is supported"}]}
    sandbox = FakeSandbox()
    make_worker(eng, parse=llm_parse(json.dumps(spec))[1], sandbox=sandbox).run_once()

    run = get_run(eng, run_id)
    assert run.status == "REJECTED" and run.locked_by is None
    assert run.error["state"] == "PARSING" and run.error["class"] == "unsupported"
    assert "GKE cluster: Only AWS is supported" in run.error["message"]
    assert run.spec["unsupported"] == spec["unsupported"]
    assert status_events(eng, run_id) == [("QUEUED", "PARSING"), ("parsed",), ("PARSING", "REJECTED")]
    assert parsed_payload(eng, run_id)["unsupported"] == 1
    assert count(eng, artifacts, run_id) == 0 and sandbox.calls == []


def test_prompt_with_a_secret_is_rejected_before_the_llm(committed_engine):
    eng = committed_engine
    token = "ghp_" + "Z9" * 18  # built at runtime: no token-shaped literal in git
    run_id = new_run(eng, prompt=f"a bucket; push with {token}")  # stored directly, bypassing the API
    client, parse = llm_parse()  # empty script: any LLM call would fail the test
    make_worker(eng, parse=parse).run_once()

    run = get_run(eng, run_id)
    assert run.status == "REJECTED" and run.locked_by is None and run.spec is None
    assert run.error["state"] == "PARSING" and run.error["class"] == "possible_secret"
    assert "GitHub token" in run.error["message"] and token not in run.error["message"]
    assert client.calls == []
    assert status_events(eng, run_id) == [("QUEUED", "PARSING"), ("PARSING", "REJECTED")]
    with eng.connect() as conn:
        payloads = conn.scalars(select(events.c.payload).where(events.c.run_id == run_id)).all()
    assert token not in json.dumps(payloads)


@pytest.mark.parametrize("script, cls", [
    ([LLMTransientError(503)] * 3, "llm_unavailable"),
    (['{"name": "Bad"}', '{"name": "Bad"}'], "llm_invalid_output"),
])
def test_llm_failures_end_failed_with_class(committed_engine, script, cls):
    eng = committed_engine
    run_id = new_run(eng)
    make_worker(eng, parse=llm_parse(*script)[1]).run_once()
    run = get_run(eng, run_id)
    assert run.status == "FAILED" and run.error["class"] == cls and run.spec is None
    assert status_events(eng, run_id) == [("QUEUED", "PARSING"), ("PARSING", "FAILED")]


def test_service_spec_generates_and_reaches_ready(committed_engine):
    eng = committed_engine
    run_id = new_run(eng)
    spec = InfraSpec.model_validate({**DEMO_SPEC, "network": {"nat_gateway": "single"},
                                     "services": [{"name": "api"}]})
    sandbox = FakeSandbox()
    make_worker(eng, parse=lambda prompt: spec, sandbox=sandbox).run_once()
    run = get_run(eng, run_id)
    assert run.status == S.READY.value
    paths = {p for (p,) in _paths(eng, run_id)}
    assert {"service_api.tf", "variables.tf"} <= paths  # the service template was rendered
    files = sandbox.calls[0][0]
    assert "service_api.tf" in files  # and handed to the sandbox for validation


def test_injected_parse_spec_is_used(committed_engine):
    eng = committed_engine
    run_id = new_run(eng)
    other = InfraSpec.model_validate({"name": "other", "network": {"nat_gateway": "none"}})
    make_worker(eng, parse=lambda prompt: other).run_once()
    assert get_run(eng, run_id).spec["name"] == "other"
    assert "storage.tf" not in {p for (p,) in _paths(eng, run_id)}


def _paths(eng, run_id):
    with eng.connect() as conn:
        return conn.execute(select(artifacts.c.path).where(artifacts.c.run_id == run_id)).all()


def test_unexpected_exception_is_a_worker_error(committed_engine):
    eng = committed_engine
    run_id = new_run(eng)

    def broken(prompt):
        raise KeyError("bug")

    make_worker(eng, parse=broken).run_once()
    run = get_run(eng, run_id)
    assert run.status == "FAILED"
    assert run.error == {"state": "PARSING", "class": "worker_error", "message": "KeyError: 'bug'"}


def test_estimating_rejects_non_system_failure(committed_engine):
    eng = committed_engine
    run_id = new_run(eng)
    w = make_worker(eng)
    with eng.begin() as conn, pytest.raises(ValueError):
        w._set_status(conn, run_id, S.ESTIMATING, S.FAILED, {"class": "cost_unavailable"})


# --- cancellation ---------------------------------------------------------------------

def test_cancel_before_start(committed_engine):
    eng = committed_engine
    run_id = new_run(eng, cancel_requested=True)
    sandbox = FakeSandbox()
    make_worker(eng, sandbox=sandbox).run_once()
    assert get_run(eng, run_id).status == "CANCELED"
    assert status_events(eng, run_id) == [("QUEUED", "PARSING"), ("PARSING", "CANCELED")]
    assert sandbox.calls == []


def test_cancel_while_sandbox_blocks_ends_canceled_not_ready(committed_engine):
    eng = committed_engine
    run_id = new_run(eng)
    started, release = threading.Event(), threading.Event()

    def block():
        started.set()
        assert release.wait(10)

    w = make_worker(eng, sandbox=FakeSandbox(during=block))
    t = threading.Thread(target=w.run_once)
    t.start()
    assert started.wait(10)
    set_run(eng, run_id, cancel_requested=True)  # what the API's cancel will do
    release.set()
    t.join(10)

    run = get_run(eng, run_id)
    assert run.status == "CANCELED" and run.locked_by is None
    assert status_events(eng, run_id)[-1] == ("VALIDATING", "CANCELED")
    with eng.connect() as conn:  # the step's results were discarded with the cancel
        assert conn.scalar(select(attempts.c.tool_results).where(attempts.c.run_id == run_id)) is None


# --- repeating a step -------------------------------------------------------------------

def _in_state(eng, w, status, **values):
    run_id = new_run(eng, status=status.value, locked_by=w.id, heartbeat_at=func.now(), **values)
    return run_id, w._load(run_id)


def test_repeated_generating_and_validating_writes_create_no_duplicates(committed_engine):
    eng = committed_engine
    w = make_worker(eng)
    run_id, run = _in_state(eng, w, S.GENERATING, spec=DEMO_SPEC)
    ctx = StepContext(parse=parse_stub, sandbox=FakeSandbox(), sandbox_timeout_s=10)
    for _ in range(2):
        out = generating(ctx, eng, run)
        with eng.begin() as conn:
            out.write(conn)
    run = w._load(run_id)
    for _ in range(2):
        out = validating(ctx, eng, run)
        with eng.begin() as conn:
            out.write(conn)
    assert count(eng, attempts, run_id) == 1
    assert count(eng, artifacts, run_id) == len(DEMO_FILES)


def test_rerun_of_generating_replaces_leftover_files(committed_engine):
    """A state restarted after a crash ends with exactly the rendered files."""
    eng = committed_engine
    w = make_worker(eng)
    run_id, _ = _in_state(eng, w, S.GENERATING, spec=DEMO_SPEC)
    with eng.begin() as conn:
        conn.execute(artifacts.insert().values(run_id=run_id, attempt_no=1, path="old.tf", content="x",
                                               sha256="x"))
        conn.execute(artifacts.insert().values(run_id=run_id, attempt_no=1, path="storage.tf",
                                               content="stale", sha256="x"))
    w.process(Claimed(run_id, S.GENERATING))
    assert get_run(eng, run_id).status == "READY"
    with eng.connect() as conn:
        rows = dict(conn.execute(select(artifacts.c.path, artifacts.c.content)
                                 .where(artifacts.c.run_id == run_id)).all())
    assert set(rows) == DEMO_FILES and rows["storage.tf"] != "stale"
    assert count(eng, attempts, run_id) == 1


def test_rerun_of_generating_clears_stale_findings(committed_engine):
    eng = committed_engine
    w = make_worker(eng)
    run_id, run = _in_state(eng, w, S.GENERATING, spec=DEMO_SPEC)
    stale = {"tool": "checkov", "check_id": "CKV_X", "finding_class": "llm_fix"}
    with eng.begin() as conn:
        conn.execute(attempts.insert().values(run_id=run_id, attempt_no=1, spec=DEMO_SPEC, spec_hash="x",
                                              findings=[stale]))
    out = generating(w.ctx, eng, run)
    with eng.begin() as conn:
        out.write(conn)
    assert attempt_findings(eng, run_id) == []


# --- lease check ----------------------------------------------------------------------------

def test_worker_that_lost_its_lease_writes_nothing(committed_engine):
    eng = committed_engine
    run_id = new_run(eng)

    def stolen_mid_step(prompt):
        set_run(eng, run_id, locked_by="other-worker")  # recovery by another worker
        return parse_stub(prompt)

    make_worker(eng, parse=stolen_mid_step).run_once()
    run = get_run(eng, run_id)
    assert run.status == "PARSING" and run.spec is None and run.locked_by == "other-worker"
    assert status_events(eng, run_id) == [("QUEUED", "PARSING")]


# --- heartbeat ----------------------------------------------------------------------------------

def test_heartbeat_advances_while_the_sandbox_blocks(committed_engine):
    eng = committed_engine
    run_id = new_run(eng)
    seen = []

    def block():
        seen.append(get_run(eng, run_id).heartbeat_at)
        time.sleep(0.5)
        seen.append(get_run(eng, run_id).heartbeat_at)

    make_worker(eng, sandbox=FakeSandbox(during=block), heartbeat_s=0.1, stale_after_s=1).run_once()
    assert seen[1] > seen[0]


def test_database_error_stops_heartbeat_and_run_is_recovered(committed_engine):
    eng = committed_engine
    run_id = new_run(eng)

    def db_down(prompt):
        raise OperationalError("SELECT 1", {}, Exception("connection lost"))

    a = make_worker(eng, parse=db_down, heartbeat_s=0.1, stale_after_s=0.5)
    a.run_once()
    assert not a.last_heartbeat.alive
    run = get_run(eng, run_id)
    assert run.status == "PARSING" and run.locked_by == a.id and run.error is None
    time.sleep(0.6)
    assert get_run(eng, run_id).heartbeat_at == run.heartbeat_at  # nobody is beating any more

    b = make_worker(eng, heartbeat_s=0.1, stale_after_s=0.5)
    assert b.claim() == Claimed(run_id, S.PARSING)
    b.process(Claimed(run_id, S.PARSING))
    assert get_run(eng, run_id).status == "READY"
    assert status_events(eng, run_id) == [HAPPY_EVENTS[0], ("recovered",), *HAPPY_EVENTS[1:]]


def test_database_error_in_commit_writes_nothing_and_run_is_recovered(committed_engine, monkeypatch):
    """The step's work is done and its rows are written; then the status update fails."""
    eng = committed_engine
    run_id = new_run(eng)
    failures = []
    real_set_status = Worker._set_status

    def set_status_then_db_error(self, conn, rid, src, dst, err=None):
        # By now GENERATING's attempt and artifact upserts ran in this same transaction.
        if src == S.GENERATING and not failures:
            failures.append(1)
            raise OperationalError("UPDATE runs", {}, Exception("server closed the connection"))
        return real_set_status(self, conn, rid, src, dst, err)

    monkeypatch.setattr(Worker, "_set_status", set_status_then_db_error)

    a = make_worker(eng, heartbeat_s=0.1, stale_after_s=0.5)
    a.run_once()
    assert failures == [1]
    assert not a.last_heartbeat.alive
    run = get_run(eng, run_id)
    assert run.status == "GENERATING" and run.locked_by == a.id and run.error is None
    assert run.attempt_count == 0
    assert count(eng, attempts, run_id) == 0 and count(eng, artifacts, run_id) == 0  # rolled back
    assert status_events(eng, run_id) == HAPPY_EVENTS[:3]  # up to PARSING -> GENERATING
    time.sleep(0.6)
    assert get_run(eng, run_id).heartbeat_at == run.heartbeat_at  # went stale

    b = make_worker(eng, heartbeat_s=0.1, stale_after_s=0.5)
    claimed = b.claim()
    assert claimed == Claimed(run_id, S.GENERATING)
    b.process(claimed)
    assert get_run(eng, run_id).status == "READY"
    assert count(eng, attempts, run_id) == 1 and count(eng, artifacts, run_id) == len(DEMO_FILES)
    assert status_events(eng, run_id) == [*HAPPY_EVENTS[:3], ("recovered",), *HAPPY_EVENTS[3:]]


# --- claiming ----------------------------------------------------------------------------------------

def test_claim_skips_a_row_another_transaction_holds(committed_engine, db_url):
    eng = committed_engine
    first, second = new_run(eng), new_run(eng)
    # Without SKIP LOCKED the claim would wait; lock_timeout turns that wait into a failure.
    impatient = create_engine(db_url, connect_args={"options": "-c lock_timeout=2000"})
    try:
        with eng.connect() as holder, holder.begin():
            holder.execute(select(runs.c.id).where(runs.c.id == first).with_for_update())
            claimed = make_worker(impatient).claim()
            assert claimed is not None and claimed.run_id == second
            assert make_worker(impatient).claim() is None  # first is locked, second is held
    finally:
        impatient.dispose()


def test_concurrent_claims_never_return_the_same_run(committed_engine):
    eng = committed_engine
    run_ids = {new_run(eng) for _ in range(12)}
    barrier = threading.Barrier(4)
    claimed: list[uuid.UUID] = []
    lock = threading.Lock()

    def claimer():
        w = make_worker(eng)
        barrier.wait()
        while (c := w.claim()) is not None:
            with lock:
                claimed.append(c.run_id)

    threads = [threading.Thread(target=claimer) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    assert sorted(claimed) == sorted(run_ids)  # every run once, none twice


def test_stale_run_is_reclaimed_and_fresh_one_is_not(committed_engine):
    eng = committed_engine
    stale = new_run(eng, status="VALIDATING", locked_by="dead", spec=DEMO_SPEC,
                    heartbeat_at=func.now() - text("interval '10 minutes'"))
    fresh = new_run(eng, status="VALIDATING", locked_by="alive", spec=DEMO_SPEC, heartbeat_at=func.now())
    before = get_run(eng, stale).updated_at
    w = make_worker(eng, stale_after_s=180)

    assert w.claim() == Claimed(stale, S.VALIDATING)
    assert w.claim() is None
    run = get_run(eng, stale)
    assert run.locked_by == w.id and run.updated_at > before
    assert get_run(eng, fresh).locked_by == "alive"
    with eng.connect() as conn:
        ev = conn.execute(select(events.c.type, events.c.payload).where(events.c.run_id == stale)).one()
    assert ev.type == "recovered"
    assert ev.payload == {"status": "VALIDATING", "previous_worker": "dead", "worker": w.id, "recovery": 1}


@pytest.mark.parametrize("state", [S.GENERATING, S.ESTIMATING])
@pytest.mark.parametrize("max_recoveries", [3, 1])
def test_recovery_cap_fails_the_run(committed_engine, state, max_recoveries):
    eng = committed_engine
    run_id = new_run(eng, status=state.value, locked_by="dead", spec=DEMO_SPEC,
                     heartbeat_at=func.now() - text("interval '10 minutes'"))
    with eng.begin() as conn:
        for _ in range(max_recoveries - 1):
            conn.execute(events.insert().values(run_id=run_id, type="recovered", payload={}))
    w = make_worker(eng, max_recoveries=max_recoveries)

    # One recovery still allowed...
    assert w.claim() == Claimed(run_id, state)
    set_run(eng, run_id, heartbeat_at=func.now() - text("interval '10 minutes'"))
    # ...the next stale claim is over the cap.
    assert w.claim() == Claimed(run_id, S.FAILED)
    run = get_run(eng, run_id)
    assert run.status == "FAILED" and run.locked_by is None
    assert run.error["class"] == "too_many_recoveries" and run.error["state"] == state.value
    assert status_events(eng, run_id)[-1] == (state.value, "FAILED")
    assert w.claim() is None


def test_enqueue_writes_the_created_event_with_the_run(session):
    run = enqueue(session, "a private bucket for assets")
    rows = session.execute(select(RunEvent.type, RunEvent.payload)
                           .where(RunEvent.run_id == run.id)).all()
    assert [(r.type, r.payload) for r in rows] == [("created", {"status": "QUEUED"})]


# --- Task 12: repair loop --------------------------------------------------------------

def checkov_report(*checks: tuple[str, str]) -> str:
    """A Checkov JSON report whose failed checks are the given (check_id, resource)."""
    failed = [{"check_id": cid, "resource": res, "file_path": "/storage.tf", "check_name": cid}
              for cid, res in checks]
    return json.dumps({
        "check_type": "terraform",
        "results": {"failed_checks": failed, "passed_checks": [], "skipped_checks": [],
                    "parsing_errors": []},
        "summary": {"passed": 0, "failed": len(failed), "skipped": 0, "parsing_errors": 0},
    })


class ScriptedSandbox:
    """Returns one recorded Checkov report per call, in order: attempt 1, 2, 3..."""

    def __init__(self, *reports: str):
        self.reports = list(reports)
        self.calls: list[tuple[dict, int, str]] = []

    def __call__(self, files, timeout_s, run_id):
        self.calls.append((files, timeout_s, run_id))
        return with_checkov(self.reports.pop(0))  # IndexError if the loop runs longer than scripted


def insecure_spec(**over) -> InfraSpec:
    data = {"name": "demo", "region": "us-east-1", "environment": "dev",
            "network": {"nat_gateway": "none"}, "buckets": [{"name": "assets", "versioning": False}]}
    data.update(over)
    return InfraSpec.model_validate(data)


def attempt_row(engine, run_id, attempt_no):
    with engine.connect() as conn:
        return conn.execute(select(attempts).where(
            attempts.c.run_id == run_id, attempts.c.attempt_no == attempt_no)).one()


def repair_events(engine, run_id):
    with engine.connect() as conn:
        return conn.scalars(select(events.c.payload).where(
            events.c.run_id == run_id, events.c.type == "repair").order_by(events.c.id)).all()


def run_with(engine, run_id, spec, sandbox):
    make_worker(engine, parse=lambda prompt: spec, sandbox=sandbox).run_once()
    return get_run(engine, run_id)


def test_insecure_defaults_are_repaired_in_the_timeline(committed_engine):
    eng = committed_engine
    run_id = new_run(eng)
    sandbox = ScriptedSandbox(
        checkov_report(("CKV_AWS_21", "aws_s3_bucket.assets")),  # attempt 1: versioning off
        checkov_report(),                                        # attempt 2: clean
    )
    run = run_with(eng, run_id, insecure_spec(), sandbox)

    assert run.status == "READY" and run.error is None and run.attempt_count == 2
    assert run.spec["buckets"][0]["versioning"] is True  # the repair changed the spec
    assert status_events(eng, run_id) == [
        ("QUEUED", "PARSING"), ("parsed",), ("PARSING", "GENERATING"), ("GENERATING", "VALIDATING"),
        ("VALIDATING", "REPAIRING"), ("repair",), ("REPAIRING", "GENERATING"),
        ("GENERATING", "VALIDATING"), ("VALIDATING", "ESTIMATING"), ("cost",), ("ESTIMATING", "READY"),
    ]
    assert attempt_row(eng, run_id, 1).patches == [{
        "attempt": 1, "path": "/buckets/0/versioning", "from": False, "to": True,
        "by": "rule", "finding": "CKV_AWS_21", "applied": True}]
    assert attempt_row(eng, run_id, 2).findings == []  # the next attempt validated clean
    assert [e["path"] for e in repair_events(eng, run_id)] == ["/buckets/0/versioning"]


def test_locked_field_becomes_a_user_decision(committed_engine):
    eng = committed_engine
    run_id = new_run(eng)
    spec = insecure_spec(buckets=[{"name": "site", "public_read": True}],
                         explicit=["/buckets/0/public_read"])
    sandbox = ScriptedSandbox(checkov_report(("CKV_AWS_56", "aws_s3_bucket_public_access_block.site")))
    run = run_with(eng, run_id, spec, sandbox)

    assert run.status == "READY" and run.attempt_count == 1  # no second attempt: nothing to apply
    assert run.spec["buckets"][0]["public_read"] is True  # the user's choice is kept
    assert [f["finding_class"] for f in attempt_findings(eng, run_id)] == ["needs_user"]
    assert attempt_findings(eng, run_id)[0]["decision"]["kind"] == "locked_by_user"  # recorded, not derived
    assert attempt_row(eng, run_id, 1).patches == [{
        "attempt": 1, "path": "/buckets/0/public_read", "from": True, "to": False, "by": "rule",
        "finding": "CKV_AWS_56", "applied": False, "why": "locked_by_user"}]
    seq = status_events(eng, run_id)
    assert ("VALIDATING", "REPAIRING") in seq and ("REPAIRING", "ESTIMATING") in seq
    assert len(repair_events(eng, run_id)) == 1


def test_loop_stops_at_three_attempts_and_reaches_ready_with_open_findings(committed_engine):
    eng = committed_engine
    run_id = new_run(eng)
    spec = insecure_spec(buckets=[{"name": "assets", "versioning": False, "public_read": True}],
                         databases=[{"name": "main", "backup_days": 0}])
    # Fixable count drops 2 -> 1 across the repairs (progress), then the cap stops attempt 3.
    sandbox = ScriptedSandbox(
        checkov_report(("CKV_AWS_133", "aws_db_instance.main"),
                       ("CKV_AWS_21", "aws_s3_bucket.assets")),               # attempt 1: 2 fixable
        checkov_report(("CKV_AWS_56", "aws_s3_bucket_public_access_block.assets")),  # attempt 2: 1
        checkov_report(("CKV_AWS_21", "aws_s3_bucket.assets")),               # attempt 3: still 1
    )
    run = run_with(eng, run_id, spec, sandbox)

    assert run.status == "READY" and run.attempt_count == 3
    # all three independent fixes were applied along the way
    assert run.spec["buckets"][0] == {**run.spec["buckets"][0], "versioning": True, "public_read": False}
    assert run.spec["databases"][0]["backup_days"] == 7
    third = attempt_row(eng, run_id, 3).findings
    assert [f["check_id"] for f in third] == ["CKV_AWS_21"]
    assert third[0]["finding_class"] == "auto_fix"  # left open: the cap, not cleanliness, stopped it
    assert third[0]["decision"] == {"kind": "repair_stopped",
                                    "detail": "Automatic repair stopped: attempt limit reached."}
    # an attempt the loop went on from carries no stop decision
    assert all(f["decision"] is None for f in attempt_row(eng, run_id, 1).findings)
    # attempt 3 still enters REPAIRING (where locks are applied), but only to stop at the cap
    assert status_events(eng, run_id).count(("VALIDATING", "REPAIRING")) == 3
    assert status_events(eng, run_id).count(("REPAIRING", "GENERATING")) == 2
    assert stop_events(eng, run_id) == [{"attempt": 3, "reason": "cap"}]


def test_no_progress_stops_the_loop_before_the_cap(committed_engine):
    eng = committed_engine
    run_id = new_run(eng)
    spec = insecure_spec(buckets=[{"name": "assets", "versioning": False, "public_read": True}])
    # Attempt 2 fixes a different field but the fixable count does not drop (1 -> 1):
    # no progress, so the loop stops and the attempt-2 patch is abandoned.
    sandbox = ScriptedSandbox(
        checkov_report(("CKV_AWS_21", "aws_s3_bucket.assets")),  # attempt 1: versioning
        checkov_report(("CKV_AWS_56", "aws_s3_bucket_public_access_block.assets")),  # attempt 2: public
    )
    run = run_with(eng, run_id, spec, sandbox)

    assert run.status == "READY" and run.attempt_count == 2
    assert run.spec["buckets"][0]["versioning"] is True   # attempt-1 repair kept
    assert run.spec["buckets"][0]["public_read"] is True  # attempt-2 patch abandoned (no progress)
    assert attempt_row(eng, run_id, 2).patches == []      # nothing committed at the stopping attempt
    assert len(repair_events(eng, run_id)) == 1           # only attempt 1's repair
    seq = status_events(eng, run_id)
    assert seq.count(("VALIDATING", "REPAIRING")) == 2 and ("REPAIRING", "ESTIMATING") in seq
    assert stop_events(eng, run_id) == [{"attempt": 2, "reason": "no_progress"}]


def stop_events(engine, run_id):
    with engine.connect() as conn:
        return conn.scalars(select(events.c.payload).where(
            events.c.run_id == run_id, events.c.type == "repair_stopped").order_by(events.c.id)).all()


PUBLIC_DOCS = ("CKV_AWS_56", "aws_s3_bucket_public_access_block.pubdocs")


def test_locked_finding_stays_a_user_decision_when_the_cap_stops_the_loop(committed_engine):
    """The cap used to skip REPAIRING, storing a locked finding as auto_fix (so an
    approve gate on high needs_user findings would not see the user's public bucket)."""
    eng = committed_engine
    run_id = new_run(eng)
    spec = insecure_spec(buckets=[{"name": "pubdocs", "public_read": True},
                                  {"name": "betadata", "versioning": False, "public_read": True},
                                  {"name": "gammadata", "versioning": False, "public_read": True}],
                         explicit=["/buckets/0/public_read"])
    sandbox = ScriptedSandbox(
        checkov_report(PUBLIC_DOCS, ("CKV_AWS_21", "aws_s3_bucket.betadata"),
                       ("CKV_AWS_56", "aws_s3_bucket_public_access_block.betadata"),
                       ("CKV_AWS_21", "aws_s3_bucket.gammadata")),
        checkov_report(PUBLIC_DOCS, ("CKV_AWS_56", "aws_s3_bucket_public_access_block.gammadata")),
        checkov_report(PUBLIC_DOCS),
    )
    run = run_with(eng, run_id, spec, sandbox)

    assert run.status == "READY" and run.attempt_count == 3
    assert run.spec["buckets"][0]["public_read"] is True  # the user's choice is kept
    third = attempt_row(eng, run_id, 3).findings
    assert [(f["check_id"], f["finding_class"], f["severity"]) for f in third] == [
        ("CKV_AWS_56", "needs_user", "high")]
    assert stop_events(eng, run_id) == [{"attempt": 3, "reason": "cap"}]


@pytest.mark.parametrize("locked", [False, True])
def test_a_locked_finding_does_not_stop_a_repair_that_made_progress(committed_engine, locked):
    """Progress compares like with like: a locked finding is needs_user in both
    attempts, so it never makes a real drop (2 -> 1) look like no progress."""
    eng = committed_engine
    run_id = new_run(eng)
    spec = insecure_spec(buckets=[{"name": "pubdocs", "public_read": True},
                                  {"name": "betadata", "versioning": False, "public_read": True},
                                  {"name": "gammadata", "versioning": False}],
                         explicit=["/buckets/0/public_read"])
    extra = [PUBLIC_DOCS] if locked else []
    sandbox = ScriptedSandbox(
        checkov_report(*extra, ("CKV_AWS_21", "aws_s3_bucket.betadata"),
                       ("CKV_AWS_56", "aws_s3_bucket_public_access_block.betadata")),  # 2 fixable
        checkov_report(*extra, ("CKV_AWS_21", "aws_s3_bucket.gammadata")),  # 1 fixable: progress
        checkov_report(*extra),
    )
    run = run_with(eng, run_id, spec, sandbox)

    assert run.attempt_count == 3
    assert run.spec["buckets"][2]["versioning"] is True


@pytest.mark.parametrize(("environment", "expected"),
                         [("prod", "needs_user"), ("staging", "accepted_baseline")])
def test_validating_classifies_by_environment(committed_engine, environment, expected):
    """VALIDATING passes the spec to classify_for_spec: a public prod load balancer
    without a WAF is the user's decision; in staging it stays the baseline."""
    eng = committed_engine
    run_id = new_run(eng)
    spec = InfraSpec.model_validate({"name": "shop", "environment": environment,
                                     "network": {"nat_gateway": "single"},
                                     "services": [{"name": "web", "public": True}]})
    run = run_with(eng, run_id, spec, ScriptedSandbox(checkov_report(("CKV2_AWS_28", "aws_lb.web"))))
    assert run.status == "READY"
    assert [(f["check_id"], f["finding_class"]) for f in attempt_findings(eng, run_id)] == [
        ("CKV2_AWS_28", expected)]


# --- Task 15: cost estimate ----------------------------------------------------------------

RECORDED_REPORT = (Path(__file__).resolve().parents[1] / "fixtures" / "infracost"
                   / "shop-data.json").read_bytes()


class FakeEstimate:
    """Prices any files with a recorded Infracost report, or raises `outcome`."""

    def __init__(self, outcome: BaseException | None = None):
        self.outcome = outcome
        self.calls: list[tuple[dict, str]] = []

    def __call__(self, files, run_id):
        self.calls.append((files, run_id))
        if self.outcome is not None:
            raise self.outcome
        return parse_output(RECORDED_REPORT, files_hash=files_hash(files), estimated_at=datetime.now(UTC))


def cost_events(engine, run_id):
    with engine.connect() as conn:
        return conn.scalars(select(events.c.payload).where(
            events.c.run_id == run_id, events.c.type == "cost")).all()


def test_estimate_is_stored_with_a_cost_event(committed_engine):
    eng = committed_engine
    run_id = new_run(eng)
    estimate = FakeEstimate()
    make_worker(eng, estimate=estimate).run_once()
    run = get_run(eng, run_id)
    assert run.status == "READY" and run.cost_source == "infracost"
    assert run.cost["monthly_total"] == "58.95"
    assert run.cost["resources"][0]["name"] == "aws_db_instance.orders"
    assert cost_events(eng, run_id) == [{"source": "infracost", "monthly_total": "58.95",
                                         "currency": "USD", "cached": False}]
    files, label_run_id = estimate.calls[0]
    assert set(files) == DEMO_FILES and label_run_id == str(run_id)  # the stored final files
    assert run.cost["files_hash"] == files_hash(files)


@pytest.mark.parametrize(("outcome", "reason", "message"), [
    (InfracostError("error", "Infracost exited with code 1: Error: Invalid API Key"), "error",
     "Infracost exited with code 1: Error: Invalid API Key"),
    (InfracostError("timeout", "Infracost did not finish within 60 s"), "timeout",
     "Infracost did not finish within 60 s"),
    (docker.errors.ImageNotFound("No such image: infrapilot-infracost:dev"), "error",
     "ImageNotFound: No such image: infrapilot-infracost:dev"),
    (requests.exceptions.ConnectionError("daemon gone"), "error", "ConnectionError: daemon gone"),
], ids=["tool-error", "timeout", "image-missing", "docker-down"])
def test_cost_failure_is_unavailable_and_the_run_still_reaches_ready(committed_engine, outcome, reason,
                                                                      message):
    eng = committed_engine
    run_id = new_run(eng)
    make_worker(eng, estimate=FakeEstimate(outcome)).run_once()
    run = get_run(eng, run_id)
    assert run.status == "READY" and run.error is None
    assert run.cost_source == "unavailable"
    assert run.cost == {"source": "unavailable", "reason": reason, "message": message}
    assert cost_events(eng, run_id) == [run.cost]
    assert status_events(eng, run_id) == HAPPY_EVENTS


def test_a_bug_in_the_estimator_fails_the_run_as_a_worker_error(committed_engine):
    # Only cost-tool failures are "unavailable"; a programming error is not hidden.
    eng = committed_engine
    run_id = new_run(eng)
    make_worker(eng, estimate=FakeEstimate(KeyError("bug"))).run_once()
    run = get_run(eng, run_id)
    assert run.status == "FAILED" and run.error["class"] == "worker_error"
    assert run.error["state"] == "ESTIMATING"


def test_same_files_reuse_a_cached_estimate(committed_engine):
    eng = committed_engine
    first, second = new_run(eng), new_run(eng)  # same stub spec, so the same files
    estimate = FakeEstimate()
    w = make_worker(eng, estimate=estimate)
    w.run_once()
    w.run_once()
    assert len(estimate.calls) == 1
    assert get_run(eng, second).cost == get_run(eng, first).cost
    assert cost_events(eng, second)[0]["cached"] is True


def _age_cost(engine, run_id, **changes):
    cost = {**get_run(engine, run_id).cost, **changes}
    set_run(engine, run_id, cost=cost)


@pytest.mark.parametrize("changes", [
    {"estimated_at": "2026-01-01T00:00:00Z"},  # older than the TTL
    {"infracost_version": "v0.10.1"},  # another CLI version may price differently
    {"files_hash": "0" * 64},  # different files
    {"monthly_total": "lots"},  # unreadable: price again rather than fail
], ids=["expired", "other-version", "other-files", "unreadable"])
def test_cache_miss_prices_again(committed_engine, changes):
    eng = committed_engine
    first = new_run(eng)
    estimate = FakeEstimate()
    w = make_worker(eng, estimate=estimate)
    w.run_once()
    _age_cost(eng, first, **changes)
    second = new_run(eng)
    w.run_once()
    assert len(estimate.calls) == 2
    assert cost_events(eng, second)[0]["cached"] is False


def test_failures_are_not_cached(committed_engine):
    eng = committed_engine
    new_run(eng)
    make_worker(eng, estimate=FakeEstimate(InfracostError("timeout", "slow"))).run_once()
    second = new_run(eng)
    estimate = FakeEstimate()
    make_worker(eng, estimate=estimate).run_once()
    assert len(estimate.calls) == 1 and get_run(eng, second).cost_source == "infracost"


# --- PUBLISHING (Task 17) and its safe exits ---------------------------------------------


def publishing_run(engine, approval_attempt=1, **kw) -> uuid.UUID:
    """An approved run in PUBLISHING with one rendered attempt."""
    approval = None if approval_attempt is None else {"attempt": approval_attempt, "findings": [
        {"tool": "checkov", "check_id": "CKV_X", "resource": "aws_s3_bucket.assets", "severity": "low",
         "message": "m", "reason": "reviewed"}]}
    run_id = new_run(engine, prompt="@octocat a bucket", status="PUBLISHING", spec=DEMO_SPEC,
                     attempt_count=1, accepted_findings=approval, **kw)
    with engine.begin() as conn:
        conn.execute(attempts.insert().values(run_id=run_id, attempt_no=1, spec=DEMO_SPEC, spec_hash="h"))
        for path, content in render(InfraSpec.model_validate(DEMO_SPEC)).items():
            conn.execute(artifacts.insert().values(run_id=run_id, attempt_no=1, path=path, content=content,
                                                   sha256="x"))
    return run_id


def project_id_of(engine, run_id):
    with engine.connect() as conn:
        return conn.scalar(select(runs.c.project_id).where(runs.c.id == run_id))


def test_publishing_success_stores_the_pr_and_ends_published(committed_engine):
    eng = committed_engine
    run_id = publishing_run(eng, project_name="Shop Data!")
    pub = FakePublisher()
    assert make_worker(eng, publish=pub).run_once()
    run = get_run(eng, run_id)
    assert run.status == "PUBLISHED" and run.error is None and run.locked_by is None
    assert (run.pr_url, run.pr_number) == ("https://github.com/acme/infra/pull/7", 7)
    assert run.branch == f"infrapilot/run-{run_id.hex[:12]}"
    assert status_events(eng, run_id) == [("published",), ("PUBLISHING", "PUBLISHED")]
    with eng.connect() as conn:
        payload = conn.scalar(select(events.c.payload).where(events.c.run_id == run_id,
                                                             events.c.type == "published"))
    assert payload == {"url": run.pr_url, "number": 7, "branch": run.branch}

    [req] = pub.calls
    folder = f"infra/shop-data-{project_id_of(eng, run_id)}"
    assert (req.repo, req.folder, req.branch) == ("acme/infra", folder, run.branch)
    stored = render(InfraSpec.model_validate(DEMO_SPEC))
    assert set(req.files) == {*stored, "README.md"}
    assert all(req.files[p] == c for p, c in stored.items())  # the stored files, unchanged
    assert "Validated and policy-checked, not deployed" in req.files["README.md"]
    assert "` reviewed `" in req.body and "@octocat" in req.body  # the prompt, inside a code fence
    # Title and commit message: fixed text, the slug and the run id only.
    assert req.title == f"InfraPilot: {folder} (run {str(run_id)[:8]})"
    assert req.message.startswith(req.title) and str(run_id) in req.message
    assert "@" not in req.title + req.message and "!" not in req.title
    assert make_worker(eng).claim() is None  # PUBLISHED is terminal


@pytest.mark.parametrize("cls,message", [
    ("github_auth", "GitHub rejected the token (401): check GITHUB_TOKEN"),
    ("github_not_configured", "GitHub token not configured"),
    ("github_unavailable", "GitHub error 503 (read the repository); try approving again later"),
])
def test_publishing_failure_returns_to_ready_with_the_error(committed_engine, cls, message):
    eng = committed_engine
    run_id = publishing_run(eng)
    assert make_worker(eng, publish=FakePublisher(PublishError(cls, message))).run_once()
    run = get_run(eng, run_id)
    assert run.status == "READY" and run.locked_by is None and run.pr_url is None
    assert run.error == {"state": "PUBLISHING", "class": cls, "message": message}
    assert run.accepted_findings is not None  # kept, so the user can approve again
    assert status_events(eng, run_id) == [("publish_failed",), ("PUBLISHING", "READY")]
    assert make_worker(eng).claim() is None  # READY is never claimed


@pytest.mark.parametrize("approval_attempt", [None, 0, 2], ids=["never", "older", "newer"])
def test_publishing_refuses_without_an_approval_of_the_latest_attempt(committed_engine, approval_attempt):
    eng = committed_engine
    run_id = publishing_run(eng, approval_attempt=approval_attempt)
    pub = FakePublisher()
    assert make_worker(eng, publish=pub).run_once()
    run = get_run(eng, run_id)
    assert run.status == "READY" and run.error["class"] == "not_approved" and pub.calls == []


def test_publishing_refuses_an_unreadable_approval(committed_engine):
    eng = committed_engine
    run_id = publishing_run(eng)
    set_run(eng, run_id, accepted_findings={"attempt": 1, "findings": [{"oops": True}]})
    pub = FakePublisher()
    assert make_worker(eng, publish=pub).run_once()
    assert get_run(eng, run_id).error["class"] == "not_approved" and pub.calls == []


def test_publishing_without_a_repository_never_calls_the_publisher(committed_engine):
    eng = committed_engine
    run_id = publishing_run(eng, repo=None)
    pub = FakePublisher()
    assert make_worker(eng, publish=pub).run_once()
    run = get_run(eng, run_id)
    assert run.status == "READY" and run.error["class"] == "no_github_repo" and pub.calls == []


def test_publishing_rerun_after_a_crash_before_commit_publishes_once(committed_engine):
    """The worker dies after GitHub answered but before PUBLISHED was committed:
    nothing was written, so recovery runs PUBLISHING again with the same request."""
    eng = committed_engine
    run_id = publishing_run(eng)
    pub = FakePublisher()

    class Crash(Exception):
        pass

    def crash_on_commit(*a, **kw):
        raise Crash()

    w = make_worker(eng, publish=pub)
    original = w._commit
    w._commit = crash_on_commit
    with pytest.raises(Crash):
        w.run_once()
    assert get_run(eng, run_id).status == "PUBLISHING" and status_events(eng, run_id) == []
    w._commit = original
    set_run(eng, run_id, heartbeat_at=func.now() - text("interval '10 minutes'"))  # gone stale
    assert make_worker(eng, publish=pub).run_once()
    assert get_run(eng, run_id).status == "PUBLISHED"
    assert len(pub.calls) == 2 and pub.calls[0] == pub.calls[1]  # same branch, folder and files


def test_a_bug_in_publishing_returns_to_ready_not_failed(committed_engine, monkeypatch):
    # PUBLISHING -> FAILED is illegal; before Task 16 this path raised IllegalTransition
    eng = committed_engine
    run_id = new_run(eng, status="PUBLISHING")

    def broken(ctx, engine, run):
        raise KeyError("bug")

    monkeypatch.setitem(steps.HANDLERS, S.PUBLISHING, broken)
    assert make_worker(eng).run_once()
    run = get_run(eng, run_id)
    assert run.status == "READY"
    assert run.error == {"state": "PUBLISHING", "class": "worker_error", "message": "KeyError: 'bug'"}


def test_recovery_cap_in_publishing_returns_to_ready(committed_engine):
    eng = committed_engine
    run_id = new_run(eng, status="PUBLISHING", locked_by="dead",
                     heartbeat_at=func.now() - text("interval '10 minutes'"))
    w = make_worker(eng, max_recoveries=0)
    assert w.claim() == Claimed(run_id, S.READY)
    run = get_run(eng, run_id)
    assert run.status == "READY" and run.error["class"] == "too_many_recoveries"


def test_cancel_flag_is_ignored_in_publishing(committed_engine):
    # PUBLISHING -> CANCELED is illegal; the API refuses the cancel, but a stray flag must not crash
    eng = committed_engine
    run_id = new_run(eng, status="PUBLISHING", cancel_requested=True)
    assert make_worker(eng).run_once()
    assert get_run(eng, run_id).status == "READY"
