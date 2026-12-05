"""Task 3 and Task 18 acceptance tests. Need Docker and the image: `make test-integration`.

Tests that need a command other than the fixed entrypoint (network probe,
audit hook, write probes) build their container from the same CONTAINER_KWARGS
that run_sandbox uses (read-only root, tmpfs, no network), overriding only the
entrypoint. run_sandbox itself takes no command.
"""
import json
import time
from pathlib import Path

import docker
import docker.errors
import pytest

from app.sandbox.outcome import DISK_FULL_MESSAGE, failure
from app.sandbox.runner import (
    CONTAINER_KWARGS,
    MAX_FILE_BYTES,
    MAX_RESULT_BYTES,
    MEMORY_LIMIT_BYTES,
    SANDBOX_IMAGE,
    SHM_BYTES,
    TMPFS,
    SandboxError,
    StreamPump,
    _raw_socket,
    build_archive,
    close_attached,
    read_file,
    run_sandbox,
)
from app.spec.models import InfraSpec
from app.terraform.renderer import render
from tests.integration.netcheck import NET_PROBE, isolation_problems

pytestmark = pytest.mark.docker

SPECS = sorted((Path(__file__).parent.parent / "fixtures" / "specs").glob("*.json"))
RUN_TIMEOUT_S = 120


@pytest.fixture(scope="module")
def client():
    try:
        c = docker.from_env()
        c.ping()
        c.images.get(SANDBOX_IMAGE)
    except docker.errors.ImageNotFound:
        pytest.fail(f"image {SANDBOX_IMAGE} not found: run `make sandbox`")
    except docker.errors.DockerException as exc:
        pytest.fail(f"Docker is not available: {exc}")
    yield c
    c.close()


def sandbox_containers(client) -> set[str]:
    return {c.id for c in client.containers.list(all=True, filters={"ancestor": SANDBOX_IMAGE})}


def run_command(client, argv: list[str], files: dict[str, str] | None = None) -> tuple[int, str, str]:
    """Test-only: run a fixed argv in a container with the sandbox settings.

    `files` arrive as a tar on stdin, as in run_sandbox; the probe unpacks them
    itself (runner.unpack). Output is read back from the log driver.
    """
    c = client.containers.create(**{**CONTAINER_KWARGS, "entrypoint": argv})
    try:
        attached = c.attach_socket(params={"stdin": 1, "stdout": 1, "stderr": 1, "stream": 1})
        pump = StreamPump(_raw_socket(attached), build_archive(files) if files else b"")
        pump.start()
        c.start()
        code = c.wait(timeout=RUN_TIMEOUT_S)["StatusCode"]
        pump.join(10)
        close_attached(attached)
        out = c.logs(stdout=True, stderr=False).decode()
        err = c.logs(stdout=False, stderr=True).decode()
        return code, out, err
    finally:
        c.remove(force=True)


def fixture_files(spec_path: Path) -> dict[str, str]:
    return render(InfraSpec.model_validate_json(spec_path.read_text()))


# 1. Rendered fixtures pass init and validate with no network.
@pytest.mark.parametrize("spec_path", SPECS, ids=lambda p: p.stem)
def test_rendered_fixture_validates_offline(client, spec_path):
    result = run_sandbox(fixture_files(spec_path), RUN_TIMEOUT_S)
    steps = {s.name: s for s in result.steps}
    assert not result.timed_out and not result.oom_killed
    assert list(steps) == ["fmt", "init", "validate", "checkov"]
    assert steps["fmt"].exit_code == 0, steps["fmt"].stdout
    assert steps["init"].exit_code == 0, steps["init"].stderr
    assert steps["validate"].exit_code == 0, steps["validate"].stdout
    assert json.loads(steps["validate"].stdout)["valid"] is True
    # checkov: 0 = all passed, 1 = failed checks (data), anything else = crash.
    assert steps["checkov"].exit_code in (0, 1), steps["checkov"].stderr
    assert json.loads(steps["checkov"].stdout)


# 2. A broken .tf file yields a structured failure, not a crash.
BROKEN = {
    "syntax": ('resource "aws_s3_bucket" "x" {\n', "init"),
    "unknown_attribute": ('resource "aws_s3_bucket" "x" {\n  no_such_argument = true\n}\n', "validate"),
}


@pytest.mark.parametrize("case", BROKEN, ids=list(BROKEN))
def test_broken_tf_gives_structured_failure(client, case):
    body, failing_step = BROKEN[case]
    files = {**fixture_files(SPECS[0]), "broken.tf": body}
    before = sandbox_containers(client)

    result = run_sandbox(files, RUN_TIMEOUT_S)

    last = result.steps[-1]
    assert not result.timed_out
    assert last.name == failing_step and last.exit_code != 0
    assert "checkov" not in {s.name for s in result.steps}  # stopped after the failure
    if failing_step == "validate":
        diags = json.loads(last.stdout)
        assert diags["valid"] is False
        assert any("no_such_argument" in d["detail"] + d["summary"] for d in diags["diagnostics"])
    else:
        assert "Error" in last.stderr
    assert sandbox_containers(client) == before  # container removed


# 3. A network call inside a container with the same settings fails.
def test_network_call_fails(client):
    code, out, err = run_command(client, ["python", "-c", NET_PROBE])
    assert code == 0, err
    probe = json.loads(out)
    assert isolation_problems(probe) == [], probe


def test_container_settings_applied(client):
    c = client.containers.create(**CONTAINER_KWARGS)
    try:
        host = c.attrs["HostConfig"]
        assert host["NetworkMode"] == "none"
        assert host["CapDrop"] == ["ALL"]
        assert host["SecurityOpt"] == ["no-new-privileges:true"]
        assert host["Memory"] == host["MemorySwap"] == MEMORY_LIMIT_BYTES == 1608 * 1024**2
        assert host["NanoCpus"] == 1_000_000_000 and host["PidsLimit"] == 256
        assert not host.get("Binds") and not host.get("Mounts") and not c.attrs["Mounts"]
        assert host["ReadonlyRootfs"] is True
        assert host["Tmpfs"] == TMPFS and host["ShmSize"] == SHM_BYTES
        assert c.attrs["Config"]["OpenStdin"] is True and c.attrs["Config"]["Tty"] is False
        assert c.attrs["Config"]["User"] == "10001:10001"
        assert host["Ulimits"] == [{"Name": "fsize", "Soft": MAX_FILE_BYTES, "Hard": MAX_FILE_BYTES}]
        assert host["LogConfig"] == {"Type": "json-file", "Config": {"max-size": "1m", "max-file": "1"}}
        # Docker never forwards the caller's environment; the container gets
        # exactly the image's variables and nothing added on top.
        image_env = client.images.get(SANDBOX_IMAGE).attrs["Config"]["Env"]
        assert sorted(c.attrs["Config"]["Env"]) == sorted(image_env)
    finally:
        c.remove(force=True)
    code, out, _ = run_command(
        client,
        ["python", "-c", "import os; print(os.getuid(), os.path.exists('/var/run/docker.sock'))"],
    )
    assert out.split() == ["10001", "False"]


def test_runtime_identity_and_env(client):
    probe = (
        "import json, os; print(json.dumps({'ids': [os.getuid(), os.geteuid(), os.getgid()],"
        " 'groups': os.getgroups(), 'env': sorted(os.environ),"
        " 'caps': [l for l in open('/proc/self/status') if l.startswith(('CapEff', 'NoNewPrivs'))]}))"
    )
    code, out, err = run_command(client, ["python", "-c", probe])
    assert code == 0, err
    got = json.loads(out)
    assert got["ids"] == [10001, 10001, 10001] and got["groups"] in ([], [10001])
    assert "CapEff:\t0000000000000000\n" in got["caps"] and "NoNewPrivs:\t1\n" in got["caps"]
    allowed = {
        "PATH", "LANG", "GPG_KEY", "PYTHON_VERSION", "PYTHON_SHA256", "HOME", "HOSTNAME",
        "TF_CLI_CONFIG_FILE", "TF_IN_AUTOMATION", "CHECKPOINT_DISABLE", "CKV_SKIP_PACKAGE_UPDATE_CHECK",
    }
    assert set(got["env"]) <= allowed, set(got["env"]) - allowed


# read_file now serves only the cost runner, whose container has a writable
# root (the archive API cannot read a tmpfs), so this uses a writable root too.
WRITABLE_ROOT = {**CONTAINER_KWARGS, "read_only": False, "tmpfs": {}}


@pytest.mark.parametrize(
    ("make_result", "match"),
    [
        ("ln -s /etc/passwd /work/result.json", "not a regular file"),
        ("mkdir /work/result.json", "unexpected archive member"),
        ("mkfifo /work/result.json", "unexpected archive member"),
    ],
    ids=["symlink", "directory", "fifo"],
)
def test_untrusted_report_types_rejected(client, make_result, match):
    c = client.containers.create(**{**WRITABLE_ROOT, "entrypoint": ["sh", "-c", make_result]})
    try:
        c.start()
        assert c.wait(timeout=RUN_TIMEOUT_S)["StatusCode"] == 0
        with pytest.raises(SandboxError, match=match):
            read_file(c, "/work/result.json", MAX_RESULT_BYTES)
    finally:
        c.remove(force=True)


def test_mirror_serves_only_the_aws_provider(client):
    other = 'terraform {\n  required_providers {\n    random = { source = "hashicorp/random" }\n  }\n}\n'
    result = run_sandbox({"versions.tf": other}, RUN_TIMEOUT_S)
    assert [s.name for s in result.steps] == ["fmt", "init"]
    assert result.steps[-1].exit_code != 0
    assert "hashicorp/random" in result.steps[-1].stderr


FILE_PROBE = """
import errno, json, os
def write(path, mib):
    try:
        with open(path, "wb") as f:
            for _ in range(mib):
                f.write(b"\\0" * 1048576)
        return "ok"
    except OSError as exc:
        return errno.errorcode.get(exc.errno, str(exc.errno))
out = {"under": write("/work/under", 14)}
os.remove("/work/under")
out.update(over=write("/work/over", 20), tmp=write("/tmp/over", 20))
out["over_size"] = os.path.getsize("/work/over")
print(json.dumps(out))
"""


def test_file_larger_than_limit_cannot_be_written(client):
    code, out, err = run_command(client, ["python", "-c", FILE_PROBE])
    assert code == 0, err
    got = json.loads(out)
    assert got["under"] == "ok"  # 14 MiB: below the limit, so the limit is the cause below
    # 20 MiB fits in either 32 MiB tmpfs, so EFBIG (not ENOSPC) is the file size limit.
    assert got["over"] == "EFBIG" and got["tmp"] == "EFBIG"
    assert got["over_size"] == MAX_FILE_BYTES  # stopped exactly at the limit
    # Tools that don't ignore SIGXFSZ (Python does) are killed by it: 128 + 25.
    dd = "dd if=/dev/zero of=/work/x bs=1M count=20 2>/dev/null; echo $?"
    code, out, _ = run_command(client, ["sh", "-c", dd])
    assert out.strip() == "153"


def test_container_log_output_is_capped(client):
    code, out, _ = run_command(client, ["sh", "-c", "head -c 30000000 /dev/zero | tr '\\0' x"])
    assert code == 0
    assert len(out) <= 1_100_000  # 30 MB written, only the last ~1 MB kept


RUNNER_CLEANUP = """
import json, os, sys, time
sys.path.insert(0, "/opt")
import runner
started = time.monotonic()
# The background sleep leaves the process group (setsid) and keeps the pipes.
step = runner.run_step("escape", ["sh", "-c", "setsid sleep 300 & echo $!"])
left = [e for e in os.listdir("/proc") if e.isdigit() and e != "1"]
print(json.dumps({"pid": os.getpid(), "secs": time.monotonic() - started, "left": left, "step": step}))
"""


def test_runner_kills_escaped_children_between_steps(client):
    code, out, err = run_command(client, ["python", "-c", RUNNER_CLEANUP])
    assert code == 0, err
    got = json.loads(out)
    assert got["pid"] == 1  # same position as the real entrypoint
    assert got["step"]["exit_code"] == 0 and got["step"]["stdout"].strip().isdigit()
    assert got["left"] == []  # killed and reaped: no process, no zombie
    assert got["secs"] < 4


# Checkov makes no network calls at all (not merely blocked ones): Python
# audit hooks see every DNS lookup and connect attempt, even ones that fail.
CHECKOV_AUDIT = """
import json, sys
sys.path.insert(0, "/opt")
import runner
runner.unpack(sys.stdin.buffer)  # the files, exactly as the real entrypoint receives them
events = []
WATCH = {"socket.getaddrinfo", "socket.gethostbyname", "socket.connect", "urllib.Request"}
sys.addaudithook(lambda e, a: events.append([e, repr(a)[:200]]) if e in WATCH else None)
argv = next(a for name, a, _ in runner.STEPS if name == "checkov")
sys.argv = argv
import runpy
try:  # run the installed console script exactly as runner.py would
    runpy.run_path("/usr/local/bin/checkov", run_name="__main__")
    code = 0
except SystemExit as exc:
    code = exc.code
print(json.dumps({"exit": code, "net_events": events}), file=sys.stderr)
"""


def test_checkov_makes_no_network_calls(client):
    code, out, err = run_command(client, ["python", "-c", CHECKOV_AUDIT], fixture_files(SPECS[-1]))
    report = json.loads(err.strip().splitlines()[-1])
    assert report["exit"] in (0, 1), err
    assert json.loads(out)  # checkov actually scanned and produced JSON
    assert report["net_events"] == []


# Task 18: read-only root filesystem, sized tmpfs, a clean result when one fills.
WRITE_PROBE = """
import errno, json, os, subprocess
def try_write(path):
    try:
        with open(path, "ab") as f:
            f.write(b"x")
        return "ok"
    except OSError as exc:
        return errno.errorcode.get(exc.errno, str(exc.errno))
paths = ["/x", "/etc/x", "/opt/runner.py", "/opt/mirror/x", "/usr/local/bin/terraform",
         "/home/sandbox/x", "/var/tmp/x", "/root/x", "/work/x", "/tmp/x", "/dev/shm/x"]
out = {p: try_write(p) for p in paths}
# noexec on the tmpfs mounts: a binary copied there cannot be run.
subprocess.run(["cp", "/bin/true", "/tmp/t"], check=True)
try:
    subprocess.run(["/tmp/t"], check=True)
    out["exec_tmp"] = "ok"
except PermissionError:
    out["exec_tmp"] = "EACCES"
# /dev/shm is a tmpfs too: sized, so filling it fails with ENOSPC.
try:
    with open("/dev/shm/fill", "wb") as f:
        for _ in range(12):
            f.write(b"\\0" * 1048576)
    out["shm_fill"] = "ok"
except OSError as exc:
    out["shm_fill"] = errno.errorcode.get(exc.errno)
print(json.dumps(out))
"""


def test_writes_outside_the_writable_area_fail(client):
    code, out, err = run_command(client, ["python", "-c", WRITE_PROBE])
    assert code == 0, err
    got = json.loads(out)
    # New files, and the sandbox user's own HOME: only the read-only root can refuse these.
    for path in ("/x", "/etc/x", "/opt/mirror/x", "/home/sandbox/x", "/var/tmp/x"):  # noqa: S108
        assert got[path] == "EROFS", (path, got[path])
    # Existing root-owned files: the permission check comes first (EACCES); either way, no write.
    for path in ("/opt/runner.py", "/usr/local/bin/terraform", "/root/x"):
        assert got[path] in ("EACCES", "EROFS"), (path, got[path])
    assert got["/work/x"] == got["/tmp/x"] == got["/dev/shm/x"] == "ok"  # noqa: S108 - in the container
    assert got["exec_tmp"] == "EACCES"
    assert got["shm_fill"] == "ENOSPC"  # 12 MiB into the 8 MiB /dev/shm


def test_filling_the_work_area_fails_cleanly(client):
    # Each file is under the 16 MiB file limit; together they exceed /work (32 MiB).
    files = {f"fill_{i}.tf": "#" * 12_000_000 + "\n" for i in range(3)}
    before = sandbox_containers(client)

    result = run_sandbox(files, RUN_TIMEOUT_S)

    assert result.disk_full is True and not result.timed_out and not result.oom_killed
    assert [s.name for s in result.steps] == ["unpack"]
    assert "No space left on device" in result.steps[0].stderr
    assert failure(result) == ("sandbox_disk_full", DISK_FULL_MESSAGE)
    assert sandbox_containers(client) == before  # container removed


TOOL_FILL = """
import io, json, sys
sys.path.insert(0, "/opt")
import runner
# A tool that fills /work (three files, each under the 16 MiB file limit).
fill = "for i in 1 2 3; do head -c 15000000 /dev/zero > /work/f$i || exit 1; done"
runner.STEPS = [("fill", ["sh", "-c", fill], False), ("after", ["true"], False)]
steps, disk_full = runner.run_all(sys.stdin.buffer)
print(json.dumps({"steps": [[s["name"], s["stderr"]] for s in steps], "disk_full": disk_full}))
"""


def test_a_tool_that_fills_the_work_area_stops_the_run(client):
    code, out, err = run_command(client, ["python", "-c", TOOL_FILL], {"main.tf": "# x\n"})
    assert code == 0, err
    got = json.loads(out)
    assert got["disk_full"] is True
    assert [s[0] for s in got["steps"]] == ["fill"]  # "after" never ran
    assert "No space left on device" in got["steps"][0][1]


# 4. A run exceeding the timeout is killed and reported.
def test_timeout_kills_and_reports(client):
    # A fixture run takes ~11 s (init ~1 s, validate ~4 s, checkov ~5 s), so
    # 2 s is exceeded with a wide margin.
    before = sandbox_containers(client)
    started = time.monotonic()

    result = run_sandbox(fixture_files(SPECS[0]), timeout_s=2)

    elapsed = time.monotonic() - started
    assert result.timed_out is True
    assert result.steps == []
    assert elapsed < 8, f"took {elapsed:.1f}s: container was not killed at the timeout"
    assert sandbox_containers(client) == before  # container removed
