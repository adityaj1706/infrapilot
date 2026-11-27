"""Unit tests for the host-side sandbox runner. No Docker needed: the
container is a fake that records calls and returns canned state."""
import io
import json
import tarfile

import docker.errors
import pytest
import requests

from app.sandbox import runner
from app.sandbox.runner import SandboxError, SandboxResult, _build_archive, _run, parse_result

STEP = {
    "name": "validate",
    "exit_code": 0,
    "timed_out": False,
    "duration_ms": 12,
    "stdout": '{"valid": true}',
    "stderr": "",
}
GOOD = json.dumps({"schema": 1, "steps": [STEP]}).encode()


def test_parse_good_result():
    result = parse_result(GOOD)
    assert result.schema_version == 1
    assert result.steps[0].name == "validate"
    assert result.steps[0].exit_code == 0
    assert result.timed_out is False and result.oom_killed is False


@pytest.mark.parametrize(
    "raw",
    [
        b"",
        b"{not json",
        b"[]",
        json.dumps({"schema": 1}).encode(),  # no steps
        json.dumps({"schema": 2, "steps": []}).encode(),  # unknown schema version
        json.dumps({"schema": 1, "steps": [{**STEP, "exit_code": "zero"}]}).encode(),
        json.dumps({"schema": 1, "steps": [{**STEP, "extra": 1}]}).encode(),
        json.dumps({"schema": 1, "steps": [], "timed_out": True}).encode(),  # host-only field
    ],
)
def test_parse_malformed_result_raises(raw):
    with pytest.raises(SandboxError, match="malformed"):
        parse_result(raw)


def test_parse_missing_result_raises():
    with pytest.raises(SandboxError, match="missing"):
        parse_result(None)


@pytest.mark.parametrize("name", ["../etc/x.tf", "a/b.tf", "main.tf.json", ".tf", "x.sh", "main tf.tf"])
def test_archive_rejects_unsafe_names(name):
    with pytest.raises(ValueError, match="invalid file name"):
        _build_archive({name: ""})


def test_archive_rejects_empty_files():
    with pytest.raises(ValueError):
        _build_archive({})


def test_archive_members_owned_by_sandbox_user():
    raw = _build_archive({"main.tf": "x", "versions.tf": "y"})
    with tarfile.open(fileobj=io.BytesIO(raw)) as tar:
        members = tar.getmembers()
    assert [m.name for m in members] == ["main.tf", "versions.tf"]
    assert all(m.uid == m.gid == 10001 and m.mode == 0o644 for m in members)


def tar_of(name: str, data: bytes) -> list[bytes]:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        info = tarfile.TarInfo(name)
        info.size = len(data)
        tar.addfile(info, io.BytesIO(data))
    return [buf.getvalue()]


class FakeContainer:
    def __init__(self, result: bytes | None, oom: bool = False, exit_code: int = 0, hang: bool = False):
        self.result, self.hang = result, hang
        self.status = "running" if hang else "exited"
        self.attrs = {"State": {"OOMKilled": oom, "ExitCode": exit_code}}
        self.killed = False
        self.id = "fake"

    def start(self):
        pass

    def wait(self, timeout):
        if self.hang:
            raise requests.exceptions.ConnectionError("read timed out")

    def reload(self):
        pass

    def kill(self):
        self.killed, self.status = True, "exited"

    def get_archive(self, path):
        if self.result is None:
            raise docker.errors.NotFound("no such file")
        return iter(tar_of("result.json", self.result)), {"size": len(self.result)}

    def logs(self, tail):
        return b"".join(f"line {i}\n".encode() for i in range(200))[-tail * 9 :]


def test_run_returns_parsed_result():
    assert _run(FakeContainer(GOOD), timeout_s=5).steps[0].name == "validate"


def test_run_timeout_kills_and_reports():
    c = FakeContainer(None, hang=True)
    result = _run(c, timeout_s=1)
    assert c.killed and result.timed_out and result.steps == []


def test_run_oom_without_result_says_memory_limit():
    with pytest.raises(SandboxError, match="memory limit exceeded") as exc:
        _run(FakeContainer(None, oom=True, exit_code=137), timeout_s=5)
    assert "line 199" in str(exc.value)  # log tail included


def test_run_missing_result_includes_exit_code_and_logs():
    with pytest.raises(SandboxError) as exc:
        _run(FakeContainer(None, exit_code=1), timeout_s=5)
    msg = str(exc.value)
    assert "missing" in msg and "exit code 1" in msg and "line 199" in msg


def test_run_malformed_result_includes_logs():
    with pytest.raises(SandboxError, match="malformed") as exc:
        _run(FakeContainer(b"{oops"), timeout_s=5)
    assert "container logs" in str(exc.value)


def test_run_flags_oom_when_result_present():
    # A child process can be OOM-killed while runner.py still writes result.json.
    assert _run(FakeContainer(GOOD, oom=True), timeout_s=5).oom_killed is True


def test_run_daemon_failure_is_not_a_timeout():
    c = FakeContainer(None, hang=True)

    def broken_reload():
        raise requests.exceptions.ConnectionError("daemon gone")

    c.reload = broken_reload
    with pytest.raises(requests.exceptions.ConnectionError):
        _run(c, timeout_s=1)
    assert not c.killed


def test_log_tail_is_size_capped():
    class Noisy(FakeContainer):
        def logs(self, tail):
            return b"x" * 1_000_000

    with pytest.raises(SandboxError) as exc:
        _run(Noisy(None), timeout_s=5)
    assert len(str(exc.value)) < runner.MAX_LOG_BYTES + 500


def test_result_model_constructible_for_timeouts():
    assert SandboxResult(schema_version=1, steps=[], timed_out=True).timed_out
