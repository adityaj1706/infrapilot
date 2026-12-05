"""Unit tests for sandbox/runner.py, the script that runs inside the container.
It is not part of the app package, so it is loaded from its file path. The
tools are replaced by small local processes; no Docker needed."""
import errno
import importlib.util
import io
import json
import sys
import tarfile
import time
from pathlib import Path

import pytest

from app.sandbox.runner import MAX_RESULT_BYTES, build_archive, parse_result

RUNNER_PATH = Path(__file__).resolve().parents[3] / "sandbox" / "runner.py"
_spec = importlib.util.spec_from_file_location("container_runner", RUNNER_PATH)
cr = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(cr)


@pytest.fixture
def work(tmp_path, monkeypatch):
    monkeypatch.setattr(cr, "WORK", str(tmp_path))
    return tmp_path


def py(code: str) -> list[str]:
    return [sys.executable, "-c", code]


@pytest.mark.parametrize(
    "raw",
    [b"\x00" * 50_000, b"\xff" * 50_000, "é".encode() * 50_000, b'"\\' * 50_000],
    ids=["control", "invalid-utf8", "non-ascii", "quotes"],
)
def test_bounded_text_caps_encoded_size(raw):
    limit = 10_000
    text = cr.bounded_text(raw, limit)
    encoded = len(json.dumps(text))
    assert encoded <= limit
    assert encoded > limit - 10  # the largest prefix that fits, not something tiny


def test_bounded_text_keeps_small_output_intact():
    assert cr.bounded_text(b"hello\nworld") == "hello\nworld"


def test_drain_holds_at_most_the_limit():
    stream = io.BytesIO(b"x" * 1_000_000)
    buf = bytearray()
    cr._drain(stream, buf, 1000)
    assert len(buf) == 1000 and stream.closed  # read to the end, kept only the cap


def test_run_step_caps_output_without_holding_it(work):
    # 30 MB on stdout: must not deadlock, and only the cap is kept.
    step = cr.run_step("flood", py("import sys; sys.stdout.write('x' * 30_000_000)"))
    assert step["exit_code"] == 0 and not step["timed_out"]
    assert len(json.dumps(step["stdout"])) <= cr.MAX_OUTPUT
    assert step["stdout"].startswith("xxx")


def test_run_step_reports_exit_code_and_stderr(work):
    step = cr.run_step("fail", py("import sys; print('boom', file=sys.stderr); sys.exit(3)"))
    assert step["exit_code"] == 3 and step["stderr"].strip() == "boom"


def test_run_step_timeout_kills_whole_process_group(work):
    # The background sleep is a grandchild holding the pipes open. Killing only
    # the direct child would leave the readers blocked until their 5 s join.
    started = time.monotonic()
    step = cr.run_step("hang", ["sh", "-c", "sleep 30 & sleep 30"], timeout_s=1)
    assert step["timed_out"] and step["exit_code"] == -1
    assert time.monotonic() - started < 4


def alive(pid: int) -> bool:
    # Linux only: without /proc (macOS) this always says False, and the timing
    # assertion in the test is what catches a leftover child there.
    try:
        state = Path(f"/proc/{pid}/status").read_text()
    except (FileNotFoundError, ProcessLookupError):
        # Gone; or it exited between open() and read(), which Linux reports
        # as ESRCH (ProcessLookupError). That race made CI flaky once.
        return False
    return "\nState:\tZ" not in state  # a zombie is dead, just not yet reaped


def test_run_step_kills_children_after_normal_exit(work):
    # The shell exits at once, leaving a background child that holds the pipes.
    started = time.monotonic()
    step = cr.run_step("leak", ["sh", "-c", "sleep 30 & echo $!"])
    assert step["exit_code"] == 0 and not step["timed_out"]
    assert time.monotonic() - started < 4  # readers were not left waiting on the child
    pid = int(step["stdout"])
    deadline = time.monotonic() + 2
    while alive(pid) and time.monotonic() < deadline:
        time.sleep(0.05)
    assert not alive(pid)


def test_run_step_missing_tool(work):
    step = cr.run_step("nope", ["definitely-not-installed-tool"])
    assert step["exit_code"] == -2 and "not installed" in step["stderr"]


def test_emit_prints_one_parseable_result(work):
    out = io.BytesIO()
    cr.emit([cr.run_step("ok", py("print('hi')"))], disk_full=False, out=out)
    result = parse_result(out.getvalue())
    assert result.steps[0].stdout == "hi\n" and result.disk_full is False


def test_worst_case_result_fits_host_limit():
    # Every stream of every step at the cap, using the input that escapes worst.
    text = cr.bounded_text(b"\x00" * cr.MAX_OUTPUT)
    step = {"name": "s", "exit_code": 0, "timed_out": False, "duration_ms": 1, "stdout": text, "stderr": text}
    out = io.BytesIO()
    cr.emit([dict(step, name=n) for n, _, _ in cr.STEPS], disk_full=True, out=out)
    raw = out.getvalue()
    assert len(raw) <= MAX_RESULT_BYTES
    assert len(parse_result(raw).steps) == len(cr.STEPS)


# --- input unpacking ---------------------------------------------------------


def tar_stream(*members: tarfile.TarInfo, data: bytes = b"") -> io.BytesIO:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        for m in members:
            tar.addfile(m, io.BytesIO(data) if m.isreg() else None)
    buf.seek(0)
    return buf


def member(name: str, kind: bytes = tarfile.REGTYPE, size: int = 0) -> tarfile.TarInfo:
    info = tarfile.TarInfo(name)
    info.type, info.size = kind, size
    if kind in (tarfile.SYMTYPE, tarfile.LNKTYPE):
        info.linkname = "/etc/passwd"
    return info


def test_unpack_writes_flat_tf_files(work):
    cr.unpack(io.BytesIO(build_archive({"main.tf": "a", "versions.tf": "b"})), str(work))
    assert {p.name: p.read_text() for p in work.iterdir()} == {"main.tf": "a", "versions.tf": "b"}


@pytest.mark.parametrize(
    "info",
    [
        member("../x.tf"), member("sub/x.tf"), member("/etc/x.tf"), member("x.sh"),
        member("x.tf", tarfile.SYMTYPE), member("x.tf", tarfile.LNKTYPE), member("x.tf", tarfile.DIRTYPE),
        member("x.tf", tarfile.FIFOTYPE), member("x.tf", tarfile.CHRTYPE),
    ],
    ids=["dotdot", "subdir", "absolute", "not-tf", "symlink", "hardlink", "dir", "fifo", "device"],
)
def test_unpack_refuses_anything_but_flat_regular_tf_files(work, info):
    with pytest.raises(cr.UnpackError, match="unexpected archive member"):
        cr.unpack(tar_stream(info), str(work))
    assert list(work.iterdir()) == []


def test_unpack_refuses_a_repeated_name(work):
    with pytest.raises(FileExistsError):
        cr.unpack(tar_stream(member("a.tf", size=1), member("a.tf", size=1), data=b"x"), str(work))


def test_run_all_reports_unpack_failure_without_running_tools(work, monkeypatch):
    monkeypatch.setattr(cr, "WRITABLE", (str(work),))
    monkeypatch.setattr(cr, "run_step", lambda *a: pytest.fail("no tool may run"))
    stdin = tar_stream(member("x.tf", tarfile.SYMTYPE), member("y.tf", size=100_000), data=b"x" * 100_000)
    stdin.seek(0, io.SEEK_END)
    end = stdin.tell()
    stdin.seek(0)
    steps, disk_full = cr.run_all(stdin)
    assert stdin.tell() == end  # all input read, so Docker's stdin copy can finish
    assert [s["name"] for s in steps] == ["unpack"] and steps[0]["exit_code"] == 1
    assert "input archive rejected" in steps[0]["stderr"] and disk_full is False


def test_run_all_out_of_space_while_unpacking_is_disk_full(work, monkeypatch):
    monkeypatch.setattr(cr, "WRITABLE", (str(work),))

    def no_space(stream, dest=None):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(cr, "unpack", no_space)
    steps, disk_full = cr.run_all(io.BytesIO())
    assert disk_full is True and steps[0]["name"] == "unpack"
    assert "No space left on device" in steps[0]["stderr"]


def test_run_all_stops_after_a_step_that_fills_an_area(work, monkeypatch):
    monkeypatch.setattr(cr, "WRITABLE", (str(work),))
    monkeypatch.setattr(cr, "STEPS", [("one", py("pass"), False), ("two", py("pass"), False)])
    full_after = iter([[], [str(work)]])  # free after unpack, full after step one
    monkeypatch.setattr(cr, "full_areas", lambda: next(full_after))
    steps, disk_full = cr.run_all(io.BytesIO(build_archive({"main.tf": "x"})))
    assert [s["name"] for s in steps] == ["one"] and disk_full is True


def test_run_all_runs_every_step_when_space_is_left(work, monkeypatch):
    monkeypatch.setattr(cr, "WRITABLE", (str(work),))
    monkeypatch.setattr(cr, "STEPS", [("one", py("pass"), False), ("two", py("pass"), False)])
    steps, disk_full = cr.run_all(io.BytesIO(build_archive({"main.tf": "x"})))
    assert [s["name"] for s in steps] == ["one", "two"] and disk_full is False


def test_full_areas_uses_free_space(work, monkeypatch):
    monkeypatch.setattr(cr, "WRITABLE", (str(work),))
    assert cr.full_areas() == []
    monkeypatch.setattr(cr, "MIN_FREE_BYTES", 2**62)
    assert cr.full_areas() == [str(work)]
