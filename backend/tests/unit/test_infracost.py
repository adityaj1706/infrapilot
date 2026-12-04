"""Infracost runner and report parsing. No Docker, no network: reports are real
v0.10.54 outputs recorded from the golden fixtures (tests/fixtures/infracost),
and the container is a fake that records what it was given."""
from __future__ import annotations

import io
import json
import logging
import re
import tarfile
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import docker.errors
import pytest
import requests
from pydantic import SecretStr

from app.integrations import infracost
from app.integrations.infracost import (
    INFRACOST_UID,
    INFRACOST_VERSION,
    OUTPUT_PATH,
    WORKDIR,
    InfracostError,
    files_hash,
    parse_output,
    run_infracost,
)
from app.sandbox import runner

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "infracost"
DOCKERFILE = Path(__file__).resolve().parents[3] / "infracost" / "Dockerfile"
NOW = datetime(2026, 12, 4, tzinfo=UTC)
KEY = "ico-TESTKEYtestkey0123456789abcdef"
FILES = {"main.tf": 'resource "aws_vpc" "main" {}\n', "versions.tf": "terraform {}\n"}


def recorded(name: str) -> bytes:
    return (FIXTURES / name).read_bytes()


def parse(raw: bytes):
    return parse_output(raw, files_hash="h", estimated_at=NOW)


# --- report parsing ---------------------------------------------------------


def test_shop_data_report():
    est = parse(recorded("shop-data.json"))
    assert est.monthly_total == Decimal("58.95") and est.currency == "USD"
    db, bucket = est.resources
    assert (db.name, db.type) == ("aws_db_instance.orders", "aws_db_instance")
    assert db.monthly_cost == Decimal("58.95")
    assert db.usage_based is True  # backup storage is billed by usage
    assert bucket.name == "aws_s3_bucket.uploads" and bucket.monthly_cost is None
    assert bucket.usage_based is True  # found only in the bucket's subresource
    assert est.free_resources == 18 and est.unsupported == {}
    assert est.infracost_version == INFRACOST_VERSION and est.files_hash == "h"


def test_two_services_report_is_sorted_most_expensive_first():
    est = parse(recorded("two-services.json"))
    assert est.monthly_total == Decimal("122.8221")
    names = [r.name for r in est.resources]
    assert names[:3] == ["aws_nat_gateway.main", "aws_lb.api", "aws_lb.worker"]
    costs = [r.monthly_cost or Decimal(0) for r in est.resources]
    assert costs == sorted(costs, reverse=True)
    assert not any(r.price_not_found for r in est.resources)


def test_usage_only_report_totals_zero():
    # v0.10 omits monthlyCost on these resources rather than sending null.
    est = parse(recorded("site-assets.json"))
    assert est.monthly_total == Decimal(0)
    assert all(r.monthly_cost is None and r.usage_based for r in est.resources)


def test_stored_form_keeps_exact_decimals():
    data = parse(recorded("two-services.json")).model_dump(mode="json")
    assert data["monthly_total"] == "122.8221" and data["source"] == "infracost"
    assert data["resources"][0]["monthly_cost"] == "35.04"


def _edit(**changes) -> bytes:
    data = json.loads(recorded("shop-data.json"))
    data.update(changes)
    return json.dumps(data).encode()


@pytest.mark.parametrize("raw", [
    b"",
    b"{not json",
    b"[]",
    _edit(version="0.3"),  # a report shape this code was not written for
    _edit(totalMonthlyCost="lots"),
    _edit(totalMonthlyCost=None),
    _edit(projects=[]),
    _edit(currency="dollars"),
], ids=["empty", "garbage", "array", "schema-version", "non-numeric", "null-total", "no-project",
        "bad-currency"])
def test_unreadable_report_is_an_error(raw):
    with pytest.raises(InfracostError, match="unreadable") as exc:
        parse(raw)
    assert exc.value.reason == "error"


def test_files_hash_is_order_independent_and_content_sensitive():
    a = files_hash({"a.tf": "1", "b.tf": "2"})
    assert a == files_hash({"b.tf": "2", "a.tf": "1"})
    assert a != files_hash({"a.tf": "1", "b.tf": "3"})
    assert a != files_hash({"a.tf": "1", "c.tf": "2"})
    assert a != files_hash({"a.tf": "12", "b.tf": ""})  # no ambiguity between name and content


# --- the image --------------------------------------------------------------


def test_dockerfile_matches_the_runner():
    text = DOCKERFILE.read_text()
    assert f"ARG INFRACOST_VERSION={INFRACOST_VERSION}\n" in text
    entry = re.search(r"^ENTRYPOINT (\[.*\])$", text, re.M)
    assert entry is not None
    assert json.loads(entry.group(1)) == [
        "/usr/local/bin/infracost", "breakdown", "--path", WORKDIR, "--format", "json",
        "--out-file", OUTPUT_PATH]
    assert f"USER {INFRACOST_UID}:{INFRACOST_UID}" in text
    for setting in ("INFRACOST_SKIP_UPDATE_CHECK=true", "INFRACOST_ENABLE_CLOUD=false",
                    "INFRACOST_DISABLE_ENVFILE=true"):
        assert setting in text


# --- the container run ------------------------------------------------------


class FakeClock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now


@pytest.fixture
def clock(monkeypatch):
    c = FakeClock()
    monkeypatch.setattr(runner, "monotonic", c)
    return c


def tar_of(name: str, data: bytes) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w", format=tarfile.USTAR_FORMAT) as tar:
        info = tarfile.TarInfo(name)
        info.size = len(data)
        tar.addfile(info, io.BytesIO(data))
        end = tar.offset
    return buf.getvalue()[: end + 1024]


class FakeContainer:
    def __init__(self, output: bytes | None, *, exit_code=0, stderr=b"", oom=False, hang=False,
                 clock: FakeClock | None = None):
        self.output, self.stderr, self.hang, self.clock = output, stderr, hang, clock
        self.attrs = {"State": {"ExitCode": exit_code, "OOMKilled": oom}}
        self.status = "running" if hang else "exited"
        self.archives: list[tuple[str, bytes]] = []
        self.killed = self.removed = False
        self.id = "fake"

    def put_archive(self, path, data):
        self.archives.append((path, data))
        return True

    def start(self):
        pass

    def wait(self, timeout):
        if self.hang:
            assert self.clock is not None
            self.clock.now += timeout
            raise requests.exceptions.ConnectionError("read timed out")

    def reload(self):
        pass

    def kill(self):
        self.killed, self.status = True, "exited"

    def get_archive(self, path):
        assert path == OUTPUT_PATH
        if self.output is None:
            raise docker.errors.NotFound("no such file")
        return iter([tar_of("infracost.json", self.output)]), {"size": len(self.output), "linkTarget": ""}

    def logs(self, stdout=True, stderr=True, tail="all"):
        return self.stderr if stderr and not stdout else b""

    def remove(self, force):
        self.removed = True


class FakeClient:
    def __init__(self, container: FakeContainer):
        self.container = container
        self.created: dict | None = None
        self.closed = False
        outer = self

        class Containers:
            def create(self, **kw):
                outer.created = kw
                return container

        self.containers = Containers()

    def close(self):
        self.closed = True


@pytest.fixture
def docker_with(monkeypatch):
    def install(container: FakeContainer) -> FakeClient:
        client = FakeClient(container)
        monkeypatch.setattr(infracost.docker, "from_env", lambda: client)
        return client
    return install


RUN_ID = "0b4c9d3e-5a7f-4c41-9a52-0d2f7a1e6b11"


def run(**kw):
    return run_infracost(FILES, RUN_ID, api_key=SecretStr(KEY), **kw)


def test_success_returns_the_estimate_and_removes_the_container(docker_with):
    client = docker_with(FakeContainer(recorded("shop-data.json")))
    est = run()
    assert est.monthly_total == Decimal("58.95") and est.files_hash == files_hash(FILES)
    assert client.container.removed and client.closed


def test_container_gets_only_the_key_and_no_command(docker_with):
    client = docker_with(FakeContainer(recorded("shop-data.json")))
    run()
    kw = client.created
    assert kw is not None
    assert kw["environment"] == {"INFRACOST_API_KEY": KEY}  # nothing else from the worker
    assert "command" not in kw and "entrypoint" not in kw  # the image's fixed entrypoint only
    assert "volumes" not in kw and "mounts" not in kw  # files only through the archive API
    assert kw["network_mode"] == "bridge"  # egress for the pricing API
    assert kw["cap_drop"] == ["ALL"] and kw["security_opt"] == ["no-new-privileges:true"]
    assert kw["user"] == f"{INFRACOST_UID}:{INFRACOST_UID}"
    assert kw["labels"] == {"infrapilot.infracost": "1", "infrapilot.run_id": RUN_ID}
    path, archive = client.container.archives[0]
    assert path == WORKDIR
    with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
        members = tar.getmembers()
    assert sorted(m.name for m in members) == sorted(FILES)
    assert all(m.uid == INFRACOST_UID for m in members)


def test_invalid_key_is_an_error_with_infracost_message(docker_with):
    client = docker_with(FakeContainer(None, exit_code=1, stderr=recorded("invalid-key.stderr")))
    with pytest.raises(InfracostError) as exc:
        run()
    assert exc.value.reason == "error"
    assert "exited with code 1" in str(exc.value) and "Invalid API Key" in str(exc.value)
    assert client.container.removed


def test_key_echoed_by_the_tool_is_redacted(docker_with, caplog):
    stderr = f"Error: key {KEY} rejected\n".encode()
    docker_with(FakeContainer(None, exit_code=1, stderr=stderr))
    with caplog.at_level(logging.DEBUG), pytest.raises(InfracostError) as exc:
        run()
    assert KEY not in str(exc.value) and "[redacted]" in str(exc.value)
    assert KEY not in caplog.text


def test_long_stderr_is_capped(docker_with):
    docker_with(FakeContainer(None, exit_code=1, stderr=b"x" * 100_000))
    with pytest.raises(InfracostError) as exc:
        run()
    assert len(str(exc.value)) <= infracost.MAX_MESSAGE_CHARS


def test_exit_zero_without_a_report_is_an_error(docker_with):
    docker_with(FakeContainer(None, exit_code=0))
    with pytest.raises(InfracostError, match="no output"):
        run()


def test_unreadable_report_from_the_container_is_an_error(docker_with):
    docker_with(FakeContainer(b"{oops"))
    with pytest.raises(InfracostError, match="unreadable"):
        run()


def test_timeout_kills_and_removes(docker_with, clock):
    client = docker_with(FakeContainer(None, hang=True, clock=clock))
    with pytest.raises(InfracostError) as exc:
        run(timeout_s=5)
    assert exc.value.reason == "timeout" and "5 s" in str(exc.value)
    assert client.container.killed and client.container.removed


def test_out_of_memory_is_an_error(docker_with):
    docker_with(FakeContainer(None, exit_code=137, oom=True))
    with pytest.raises(InfracostError, match="memory limit"):
        run()


@pytest.mark.parametrize("key", ["", "   "])
def test_blank_key_never_starts_a_container(monkeypatch, key):
    def boom():
        raise AssertionError("docker must not be called")
    monkeypatch.setattr(infracost.docker, "from_env", boom)
    with pytest.raises(InfracostError) as exc:
        run_infracost(FILES, RUN_ID, api_key=SecretStr(key))
    assert exc.value.reason == "no_api_key"


def test_unsafe_file_names_are_refused_before_docker(monkeypatch):
    monkeypatch.setattr(infracost.docker, "from_env", lambda: pytest.fail("docker called"))
    with pytest.raises(ValueError, match="invalid file name"):
        run_infracost({".env": "INFRACOST_TRUST_ENVFILE=true"}, RUN_ID, api_key=SecretStr(KEY))
