"""Unit tests for sandbox/runner.py, the script that runs inside the container.
It is not part of the app package, so it is loaded from its file path. The
tools are replaced by small local processes; no Docker needed."""
import importlib.util
import io
import json
import sys
import time
from pathlib import Path

import pytest

from app.sandbox.runner import MAX_RESULT_BYTES, parse_result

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


def test_write_result_is_atomic_and_parseable(work):
    cr.write_result([cr.run_step("ok", py("print('hi')"))])
    assert sorted(p.name for p in work.iterdir()) == ["result.json"]  # no temp file left
    assert parse_result((work / "result.json").read_bytes()).steps[0].stdout == "hi\n"


def test_worst_case_result_fits_host_limit(work):
    # Every stream of every step at the cap, using the input that escapes worst.
    text = cr.bounded_text(b"\x00" * cr.MAX_OUTPUT)
    step = {"name": "s", "exit_code": 0, "timed_out": False, "duration_ms": 1, "stdout": text, "stderr": text}
    cr.write_result([dict(step, name=n) for n, _, _ in cr.STEPS])
    raw = (work / "result.json").read_bytes()
    assert len(raw) <= MAX_RESULT_BYTES
    assert len(parse_result(raw).steps) == len(cr.STEPS)
