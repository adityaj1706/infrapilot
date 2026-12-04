"""Unit tests for the host-side sandbox runner. No Docker needed: the
container is a fake that records calls and returns canned state."""
import io
import json
import tarfile

import docker.errors
import pytest
import requests

from app.sandbox import runner
from app.sandbox.runner import (
    SandboxError,
    SandboxResult,
    _archive_bound,
    _read_result,
    _run,
    build_archive,
    parse_result,
)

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
        build_archive({name: ""})


def test_archive_rejects_empty_files():
    with pytest.raises(ValueError):
        build_archive({})


def test_archive_members_owned_by_sandbox_user():
    raw = build_archive({"main.tf": "x", "versions.tf": "y"})
    with tarfile.open(fileobj=io.BytesIO(raw)) as tar:
        members = tar.getmembers()
    assert [m.name for m in members] == ["main.tf", "versions.tf"]
    assert all(m.uid == m.gid == 10001 and m.mode == 0o644 for m in members)


def tar_of(name: str, data: bytes, kind: bytes = tarfile.REGTYPE, extra: int = 0) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w", format=tarfile.USTAR_FORMAT) as tar:
        info = tarfile.TarInfo(name)
        info.type = kind
        if kind == tarfile.SYMTYPE:
            info.linkname = "/etc/passwd"
        else:
            info.size = len(data)
        tar.addfile(info, io.BytesIO(data) if kind == tarfile.REGTYPE else None)
        for i in range(extra):
            more = tarfile.TarInfo(f"extra{i}")
            tar.addfile(more, io.BytesIO(b""))
        end = tar.offset
    # Docker's tar ends with two zero blocks; Python pads to a 10 KiB record.
    return buf.getvalue()[: end + 1024]


class FakeClock:
    """Stands in for time.monotonic; a hanging wait() advances it."""

    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now


@pytest.fixture(autouse=True)
def clock(monkeypatch):
    c = FakeClock()
    monkeypatch.setattr(runner, "monotonic", c)
    return c


class FakeContainer:
    def __init__(
        self,
        result: bytes | None,
        oom: bool = False,
        exit_code: int = 0,
        hang: bool = False,
        archive: bytes | None = None,
        stat: dict | None = None,
        clock: FakeClock | None = None,
        wait_error_after: float | None = None,
    ):
        self.result, self.hang = result, hang
        self.archive, self.stat = archive, stat
        self.clock, self.wait_error_after = clock, wait_error_after
        self.status = "running" if hang else "exited"
        self.attrs = {"State": {"OOMKilled": oom, "ExitCode": exit_code}}
        self.killed = False
        self.id = "fake"

    def start(self):
        pass

    def wait(self, timeout):
        if self.hang:
            # Real docker-py: ConnectionError after `timeout` seconds; a broken
            # connection can raise the same error earlier.
            if self.clock is not None:
                self.clock.now += timeout if self.wait_error_after is None else self.wait_error_after
            raise requests.exceptions.ConnectionError("read timed out")

    def reload(self):
        pass

    def kill(self):
        self.killed, self.status = True, "exited"

    def get_archive(self, path):
        if self.result is None and self.archive is None:
            raise docker.errors.NotFound("no such file")
        archive = self.archive if self.archive is not None else tar_of("result.json", self.result)
        stat = self.stat or {"name": "result.json", "size": len(self.result or b""), "linkTarget": ""}
        # Split into chunks like the real stream.
        return (archive[i : i + 4096] for i in range(0, len(archive), 4096)), stat

    def logs(self, tail):
        return b"".join(f"line {i}\n".encode() for i in range(200))[-tail * 9 :]


def test_run_returns_parsed_result():
    assert _run(FakeContainer(GOOD), timeout_s=5).steps[0].name == "validate"


def test_run_timeout_kills_and_reports(clock):
    c = FakeContainer(None, hang=True, clock=clock)
    result = _run(c, timeout_s=1)
    assert c.killed and result.timed_out and result.steps == []


def test_run_early_connection_error_is_not_a_timeout(clock):
    # Connection dropped after 0.2 s of a 5 s budget, container still running.
    c = FakeContainer(None, hang=True, clock=clock, wait_error_after=0.2)
    with pytest.raises(requests.exceptions.ConnectionError):
        _run(c, timeout_s=5)
    assert not c.killed


def test_run_exit_at_deadline_reads_result(clock):
    # wait() timed out, but the container finished just in time.
    c = FakeContainer(GOOD, hang=True, clock=clock)
    c.reload = lambda: setattr(c, "status", "exited")
    result = _run(c, timeout_s=1)
    assert not c.killed and not result.timed_out and result.steps[0].name == "validate"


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


def test_run_daemon_failure_is_not_a_timeout(clock):
    c = FakeContainer(None, hang=True, clock=clock)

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


NO_LINK = {"size": 0, "linkTarget": ""}


@pytest.mark.parametrize(
    ("archive", "stat", "match"),
    [
        (tar_of("result.json", b"", tarfile.SYMTYPE), {"size": 11, "linkTarget": "/x"}, "not a regular"),
        (tar_of("result.json", b"", tarfile.SYMTYPE), NO_LINK, "unexpected archive member"),
        (tar_of("result.json", b"", tarfile.DIRTYPE), NO_LINK, "unexpected archive member"),
        (tar_of("result.json", b"", tarfile.FIFOTYPE), NO_LINK, "unexpected archive member"),
        (tar_of("other.json", GOOD), {"size": len(GOOD), "linkTarget": ""}, "unexpected archive member"),
        (tar_of("result.json", GOOD, extra=1), {"size": len(GOOD), "linkTarget": ""}, "2 members"),
        (tar_of("result.json", GOOD), {"size": 5, "linkTarget": ""}, "unexpected archive member"),
        (tar_of("result.json", b"x" * 10_000), {"size": 5, "linkTarget": ""}, "exceeds"),
        (b"not a tar" * 100, {"size": 10, "linkTarget": ""}, "unreadable"),
        # Header says len(GOOD) bytes, the stream stops early: never a short read.
        (tar_of("result.json", GOOD)[: 512 + len(GOOD) // 2], {"size": len(GOOD), "linkTarget": ""},
         "unreadable"),
        (tar_of("result.json", GOOD), {"size": runner.MAX_RESULT_BYTES + 1, "linkTarget": ""}, "too large"),
    ],
    ids=["symlink-stat", "symlink-member", "directory", "fifo", "wrong-name", "extra-member",
         "size-mismatch", "stream-over-bound", "garbage", "truncated-data", "too-large"],
)
def test_read_result_rejects_unexpected_archives(archive, stat, match):
    c = FakeContainer(None, archive=archive, stat=stat)
    with pytest.raises(SandboxError, match=match):
        _read_result(c)


@pytest.mark.parametrize("size", [0, 1, 511, 512, 513, 100_000])
def test_archive_bound_covers_a_real_single_file_tar(size):
    # Docker's measured sizes: 512 + data padded to 512 + 1024 (e.g. 513 -> 2560).
    docker_size = 512 + -(-size // 512) * 512 + 1024
    assert docker_size <= _archive_bound(size) <= docker_size + 1024


def test_read_result_returns_bytes_for_valid_archive():
    assert _read_result(FakeContainer(GOOD)) == GOOD
