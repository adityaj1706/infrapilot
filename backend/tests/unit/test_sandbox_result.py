"""Unit tests for the host-side sandbox runner. No Docker needed: the
container is a fake whose attach socket is one end of a real socketpair; the
other end plays the daemon (reads stdin to EOF, sends framed stdout/stderr)."""
import io
import json
import socket
import struct
import tarfile
import threading

import docker.errors
import pytest
import requests

from app.sandbox import runner
from app.sandbox.runner import (
    MAX_RESULT_BYTES,
    SandboxError,
    SandboxResult,
    _archive_bound,
    _run,
    build_archive,
    parse_result,
    read_file,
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
        b"{not json",
        b"[]",
        json.dumps({"schema": 1}).encode(),  # no steps
        json.dumps({"schema": 2, "steps": []}).encode(),  # unknown schema version
        json.dumps({"schema": 1, "steps": [{**STEP, "exit_code": "zero"}]}).encode(),
        json.dumps({"schema": 1, "steps": [{**STEP, "extra": 1}]}).encode(),
        json.dumps({"schema": 1, "steps": [], "timed_out": True}).encode(),  # host-only field
        json.dumps({"schema": 1, "steps": [], "disk_full": "maybe"}).encode(),
    ],
)
def test_parse_malformed_result_raises(raw):
    with pytest.raises(SandboxError, match="malformed"):
        parse_result(raw)


@pytest.mark.parametrize("raw", [None, b""])
def test_parse_missing_result_raises(raw):
    with pytest.raises(SandboxError, match="missing"):
        parse_result(raw)


def test_parse_disk_full_and_old_results_without_it():
    full = json.dumps({"schema": 1, "steps": [STEP], "disk_full": True}).encode()
    assert parse_result(full).disk_full is True
    assert parse_result(GOOD).disk_full is False  # stored before Task 18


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


def frame(kind: int, data: bytes) -> bytes:
    return struct.pack(">BxxxI", kind, len(data)) + data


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


LOG = b"".join(f"line {i}\n".encode() for i in range(200))


class FakeContainer:
    def __init__(
        self,
        result: bytes | None,
        oom: bool = False,
        exit_code: int = 0,
        hang: bool = False,
        clock: FakeClock | None = None,
        wait_error_after: float | None = None,
        stderr: bytes = LOG,
        output: bytes | None = None,  # raw framed output, replacing result + stderr
    ):
        self.result, self.hang = result, hang
        self.clock, self.wait_error_after = clock, wait_error_after
        self.status = "running" if hang else "exited"
        self.attrs = {"State": {"OOMKilled": oom, "ExitCode": exit_code}}
        self.killed = False
        self.id = "fake"
        self.stdin = b""
        if output is None:
            output = frame(2, stderr[: len(stderr) // 2]) + frame(1, result or b"") + frame(
                2, stderr[len(stderr) // 2 :])
        self.output = output
        self._ended = threading.Event()

    def attach_socket(self, params):
        assert params == {"stdin": 1, "stdout": 1, "stderr": 1, "stream": 1}
        ours, self.peer = socket.socketpair()
        self.daemon = threading.Thread(target=self._serve, daemon=True)
        self.daemon.start()
        return ours

    def _serve(self):
        while chunk := self.peer.recv(65536):
            self.stdin += chunk
        if self.hang:
            self._ended.wait(10)  # output ends when the container is killed
        else:
            # Odd chunk sizes, so frames and headers straddle reads.
            for i in range(0, len(self.output), 7001):
                self.peer.sendall(self.output[i : i + 7001])
        self.peer.close()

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
        self._ended.set()


ARCHIVE = build_archive({"main.tf": "x"})


def run(c, timeout_s=5):
    return _run(c, ARCHIVE, timeout_s)


def test_run_sends_archive_on_stdin_and_parses_stdout():
    c = FakeContainer(GOOD)
    assert run(c).steps[0].name == "validate"
    c.daemon.join(5)
    assert c.stdin == ARCHIVE  # all of it, then EOF (the half-close)


def test_run_timeout_kills_and_reports(clock):
    c = FakeContainer(None, hang=True, clock=clock)
    result = run(c, timeout_s=1)
    assert c.killed and result.timed_out and result.steps == []


def test_run_early_connection_error_is_not_a_timeout(clock):
    # Connection dropped after 0.2 s of a 5 s budget, container still running.
    c = FakeContainer(None, hang=True, clock=clock, wait_error_after=0.2)
    with pytest.raises(requests.exceptions.ConnectionError):
        run(c)
    assert not c.killed


def test_run_exit_at_deadline_reads_result(clock):
    # wait() timed out, but the container finished just in time.
    c = FakeContainer(GOOD, clock=clock)  # its output arrives normally

    def wait_times_out(timeout):
        clock.now += timeout
        raise requests.exceptions.ConnectionError("read timed out")

    c.wait, c.status = wait_times_out, "running"
    c.reload = lambda: setattr(c, "status", "exited")
    result = run(c, timeout_s=1)
    assert not c.killed and not result.timed_out and result.steps[0].name == "validate"


def test_run_oom_without_result_says_memory_limit():
    with pytest.raises(SandboxError, match="memory limit exceeded") as exc:
        run(FakeContainer(None, oom=True, exit_code=137))
    assert "line 199" in str(exc.value)  # stderr tail included


def test_run_missing_result_includes_exit_code_and_stderr():
    with pytest.raises(SandboxError) as exc:
        run(FakeContainer(None, exit_code=1))
    msg = str(exc.value)
    assert "missing" in msg and "exit code 1" in msg and "line 199" in msg


def test_run_malformed_result_includes_stderr():
    with pytest.raises(SandboxError, match="malformed") as exc:
        run(FakeContainer(b"{oops"))
    assert "container stderr" in str(exc.value)


def test_run_flags_oom_when_result_present():
    # A child process can be OOM-killed while runner.py still prints its result.
    assert run(FakeContainer(GOOD, oom=True)).oom_killed is True


def test_run_daemon_failure_is_not_a_timeout(clock):
    c = FakeContainer(None, hang=True, clock=clock)

    def broken_reload():
        raise requests.exceptions.ConnectionError("daemon gone")

    c.reload = broken_reload
    with pytest.raises(requests.exceptions.ConnectionError):
        run(c, timeout_s=1)
    assert not c.killed


def test_stderr_tail_is_size_capped():
    with pytest.raises(SandboxError) as exc:
        run(FakeContainer(None, stderr=b"x" * 1_000_000))
    assert len(str(exc.value)) < runner.MAX_LOG_BYTES + 500


def test_stdout_over_the_cap_is_refused_not_held(monkeypatch):
    big = b"x" * (MAX_RESULT_BYTES + 1)
    with pytest.raises(SandboxError, match="too large"):
        run(FakeContainer(None, output=frame(1, big)))


def test_stdout_split_over_many_frames_is_joined():
    output = b"".join(frame(1, GOOD[i : i + 10]) + frame(2, b"log\n") for i in range(0, len(GOOD), 10))
    assert run(FakeContainer(None, output=output)).steps[0].name == "validate"


@pytest.mark.parametrize(
    ("output", "match"),
    [
        (frame(3, b"x"), "unexpected stream header"),
        (frame(1, GOOD)[:-5], "inside a frame"),
        (frame(1, GOOD) + b"\x01\x00", "inside a frame header"),
    ],
    ids=["bad-stream-id", "truncated-payload", "truncated-header"],
)
def test_broken_output_stream_is_an_error(output, match):
    with pytest.raises(SandboxError, match=match):
        run(FakeContainer(None, output=output))


def test_close_attached_closes_the_response_before_the_socket():
    order = []

    class Sock:
        def close(self):
            order.append("socket")

    class Attached:
        def __init__(self):
            self._sock, self._response = Sock(), Response(self)

    class Response:
        def __init__(self, attached):
            self.attached = attached

        def close(self):
            order.append("response")
            self.attached._sock = None  # as the real one does: it closes the SocketIO

    runner.close_attached(Attached())
    assert order == ["response", "socket"]


def test_result_model_constructible_for_timeouts():
    assert SandboxResult(schema_version=1, steps=[], timed_out=True).timed_out


class ArchiveContainer:
    """For read_file (the cost runner's report): get_archive with canned bytes."""

    def __init__(self, result: bytes | None = None, archive: bytes | None = None, stat: dict | None = None):
        self.result, self.archive, self.stat = result, archive, stat
        self.id = "fake"

    def get_archive(self, path):
        if self.result is None and self.archive is None:
            raise docker.errors.NotFound("no such file")
        archive = self.archive if self.archive is not None else tar_of("result.json", self.result)
        stat = self.stat or {"name": "result.json", "size": len(self.result or b""), "linkTarget": ""}
        # Split into chunks like the real stream.
        return (archive[i : i + 4096] for i in range(0, len(archive), 4096)), stat

    def logs(self, tail):
        return LOG[-tail * 9 :]


def read_result(c):
    return read_file(c, "/out/result.json", MAX_RESULT_BYTES)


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
def test_read_file_rejects_unexpected_archives(archive, stat, match):
    c = ArchiveContainer(None, archive=archive, stat=stat)
    with pytest.raises(SandboxError, match=match):
        read_result(c)


@pytest.mark.parametrize("size", [0, 1, 511, 512, 513, 100_000])
def test_archive_bound_covers_a_real_single_file_tar(size):
    # Docker's measured sizes: 512 + data padded to 512 + 1024 (e.g. 513 -> 2560).
    docker_size = 512 + -(-size // 512) * 512 + 1024
    assert docker_size <= _archive_bound(size) <= docker_size + 1024


def test_read_file_returns_bytes_for_valid_archive():
    assert read_result(ArchiveContainer(GOOD)) == GOOD


def test_read_file_missing_is_none():
    assert read_result(ArchiveContainer()) is None
