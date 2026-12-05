"""CLI tests with run_sandbox replaced by a fake: no Docker needed."""
import json
from pathlib import Path

import docker.errors
import pytest
import requests

from app import cli
from app.sandbox.runner import SandboxError, SandboxResult, StepResult

SPECS = Path(__file__).parent.parent / "fixtures" / "specs"
SHOP = SPECS / "shop-data.json"
GOLDEN = Path(__file__).parent.parent / "fixtures" / "golden" / "shop-data"

CHECKOV_OK = json.dumps(
    {"check_type": "terraform", "results": {}, "summary": {"passed": 37, "failed": 13, "skipped": 0,
                                                          "parsing_errors": 0, "resource_count": 20}}
)
# Checkov's shape when it finds no resources: counts at the top level.
CHECKOV_EMPTY = json.dumps({"passed": 0, "failed": 0, "skipped": 0, "parsing_errors": 0, "resource_count": 0})


def step(name, exit_code=0, stdout="", timed_out=False):
    return StepResult(name=name, exit_code=exit_code, timed_out=timed_out, duration_ms=1234,
                      stdout=stdout, stderr="")


def result(*steps, **flags):
    return SandboxResult(schema_version=1, steps=list(steps), **flags)


def passing(checkov=None):
    return result(step("fmt"), step("init"), step("validate"),
                  checkov or step("checkov", 1, CHECKOV_OK))


@pytest.fixture
def fake_sandbox(monkeypatch):
    """Replace run_sandbox; set .outcome to a SandboxResult or an exception."""
    class Fake:
        outcome = passing()
        calls: list = []

        def __call__(self, files, timeout_s):
            self.calls.append((files, timeout_s))
            if isinstance(self.outcome, BaseException):
                raise self.outcome
            return self.outcome

    fake = Fake()
    fake.calls = []
    monkeypatch.setattr(cli, "run_sandbox", fake)
    return fake


def run(capsys, spec, out):
    code = cli.main(["generate", str(spec), "--out", str(out)])
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def write_spec(tmp_path, data):
    p = tmp_path / "spec.json"
    p.write_text(json.dumps(data))
    return p


# --- exit 0 and files -----------------------------------------------------


def test_success_writes_rendered_files_and_result(tmp_path, capsys, fake_sandbox):
    out = tmp_path / "new" / "nested"
    code, stdout, _ = run(capsys, SHOP, out)
    assert code == 0
    expected = {p.name: p.read_text() for p in GOLDEN.glob("*.tf")}
    assert {p.name: p.read_text() for p in out.glob("*.tf")} == expected
    saved = json.loads((out / "result.json").read_text())
    assert saved["schema"] == 1
    assert [s["name"] for s in saved["steps"]] == ["fmt", "init", "validate", "checkov"]
    files, timeout = fake_sandbox.calls[0]
    assert files == expected and timeout == 120
    assert "Checkov: 37 passed, 13 failed" in stdout
    assert "warning: 13 Checkov check(s) failed" in stdout
    assert str(out.resolve()) in stdout
    assert "validate  pass" in stdout and "1.2s" in stdout


def test_empty_existing_dir_accepted(tmp_path, capsys, fake_sandbox):
    assert run(capsys, SHOP, tmp_path)[0] == 0
    assert (tmp_path / "database.tf").exists()


def test_empty_checkov_report_shape_is_complete(tmp_path, capsys, fake_sandbox):
    fake_sandbox.outcome = passing(step("checkov", 0, CHECKOV_EMPTY))
    code, stdout, _ = run(capsys, SHOP, tmp_path / "o")
    assert code == 0 and "Checkov: 0 passed, 0 failed" in stdout and "warning" not in stdout


# --- exit 1 ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("steps", "failed"),
    [
        ([step("fmt", 3), step("init"), step("validate"), step("checkov", 1, CHECKOV_OK)], "fmt"),
        ([step("fmt"), step("init", 1)], "init, validate"),  # runner stops after init
        ([step("fmt"), step("init"), step("validate", 1)], "validate"),
    ],
    ids=["fmt", "init", "validate"],
)
def test_terraform_step_failure_exits_1(tmp_path, capsys, fake_sandbox, steps, failed):
    fake_sandbox.outcome = result(*steps)
    code, stdout, _ = run(capsys, SHOP, tmp_path / "o")
    assert code == 1
    assert f"Terraform validation FAILED: {failed}" in stdout
    # Kept for inspection: every rendered file plus the result.
    assert sorted(p.name for p in (tmp_path / "o").iterdir()) == sorted(
        [p.name for p in GOLDEN.glob("*.tf")] + ["result.json"]
    )


# --- exit 2 ---------------------------------------------------------------


def test_invalid_spec_lists_field_paths_without_values(tmp_path, capsys, fake_sandbox):
    spec = write_spec(tmp_path, {"name": "shop", "databases": [{"name": "Secret-Value"}], "typo": 1})
    code, _, stderr = run(capsys, spec, tmp_path / "o")
    assert code == 2
    assert "databases.0.name: String should match pattern" in stderr
    assert "typo: Extra inputs are not permitted" in stderr
    assert "Secret-Value" not in stderr
    assert not (tmp_path / "o").exists() and fake_sandbox.calls == []


def test_model_level_error_shown_as_spec(tmp_path, capsys, fake_sandbox):
    spec = write_spec(tmp_path, {"name": "shop", "buckets": [{"name": "a1"}, {"name": "a1"}]})
    code, _, stderr = run(capsys, spec, tmp_path / "o")
    assert code == 2 and "(spec): Value error, duplicate bucket name" in stderr


@pytest.mark.parametrize("content", [None, "{not json", "[]"], ids=["missing", "bad-json", "not-object"])
def test_unreadable_spec_exits_2(tmp_path, capsys, fake_sandbox, content):
    spec = tmp_path / "spec.json"
    if content is not None:
        spec.write_text(content)
    code, _, stderr = run(capsys, spec, tmp_path / "o")
    assert code == 2 and "spec" in stderr and fake_sandbox.calls == []


def test_service_spec_renders_and_is_validated(tmp_path, capsys, fake_sandbox):
    spec = write_spec(tmp_path, {
        "name": "shop", "network": {"nat_gateway": "single"}, "services": [{"name": "api"}],
    })
    out = tmp_path / "o"
    code, stdout, _ = run(capsys, spec, out)
    assert code == 0
    written = {p.name for p in out.glob("*.tf")}
    assert "service_api.tf" in written and "variables.tf" in written
    files, _ = fake_sandbox.calls[0]
    assert "service_api.tf" in files


def test_non_empty_dir_refused_and_untouched(tmp_path, capsys, fake_sandbox):
    out = tmp_path / "o"
    out.mkdir()
    for i in range(7):
        (out / f"f{i}.tf").write_text(f"keep {i}")
    code, _, stderr = run(capsys, SHOP, out)
    assert code == 2
    assert "is a non-empty directory" in stderr and "f0.tf, f1.tf, f2.tf, f3.tf, f4.tf and 2 more" in stderr
    assert sorted(p.name for p in out.iterdir()) == [f"f{i}.tf" for i in range(7)]  # nothing deleted
    assert all((out / f"f{i}.tf").read_text() == f"keep {i}" for i in range(7))  # nothing overwritten
    assert fake_sandbox.calls == []


def test_non_tf_entry_also_refused(tmp_path, capsys, fake_sandbox):
    out = tmp_path / "o"
    out.mkdir()
    (out / ".hidden").write_text("x")
    code, _, stderr = run(capsys, SHOP, out)
    assert code == 2 and ".hidden" in stderr and (out / ".hidden").read_text() == "x"


def test_file_as_out_refused(tmp_path, capsys, fake_sandbox):
    out = tmp_path / "o"
    out.write_text("precious")
    code, _, stderr = run(capsys, SHOP, out)
    assert code == 2 and "is a file, not a directory" in stderr
    assert out.read_text() == "precious" and fake_sandbox.calls == []


def test_missing_out_argument_is_usage_error(capsys):
    with pytest.raises(SystemExit) as exc:
        cli.main(["generate", str(SHOP)])
    assert exc.value.code == 2


def test_out_under_a_file_exits_2_without_traceback(tmp_path, capsys, fake_sandbox):
    (tmp_path / "file").write_text("x")
    out = tmp_path / "file" / "sub"
    code, _, stderr = run(capsys, SHOP, out)
    assert code == 2
    assert f"cannot write {out}" in stderr and "Traceback" not in stderr
    assert fake_sandbox.calls == []


@pytest.mark.parametrize("failing", ["database.tf", "result.json"])
def test_write_error_exits_2_with_path_and_reason(tmp_path, capsys, fake_sandbox, monkeypatch, failing):
    real_write = Path.write_text

    def write_text(self, *args, **kwargs):
        if self.name == failing:
            raise PermissionError(13, "Permission denied", str(self))
        return real_write(self, *args, **kwargs)

    monkeypatch.setattr(Path, "write_text", write_text)
    out = tmp_path / "o"
    code, _, stderr = run(capsys, SHOP, out)
    assert code == 2
    assert stderr.strip() == f"error: cannot write {out / failing}: Permission denied"
    assert (out / "versions.tf").exists()  # earlier files stay: no atomic publish
    assert len(fake_sandbox.calls) == (failing == "result.json")


# --- exit 3 ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("outcome", "message"),
    [
        (SandboxError("result.json missing"), "sandbox failed: result.json missing"),
        (docker.errors.DockerException("daemon not running"), "Docker unavailable"),
        (requests.exceptions.ConnectionError("connection aborted"), "Docker unavailable or failed"),
        (result(timed_out=True), "exceeded 120s"),
        (result(step("fmt"), step("init"), step("validate"), oom_killed=True), "out of memory"),
        (result(step("fmt"), step("init"), step("validate", -1, timed_out=True)), "Terraform step timed out"),
        (result(step("fmt"), step("init", 1), disk_full=True), "ran out of writable space (/work 32 MiB"),
        (result(step("unpack", 1)), "could not write the input files"),
    ],
    ids=["sandbox-error", "docker-unavailable", "connection-lost", "timeout", "oom", "step-timeout",
         "disk-full", "unpack-failed"],
)
def test_sandbox_problems_exit_3(tmp_path, capsys, fake_sandbox, outcome, message):
    fake_sandbox.outcome = outcome
    code, _, stderr = run(capsys, SHOP, tmp_path / "o")
    assert code == 3 and message in stderr
    assert (tmp_path / "o" / "database.tf").exists()  # kept for inspection
    has_result = isinstance(outcome, SandboxResult)
    assert (tmp_path / "o" / "result.json").exists() == has_result


@pytest.mark.parametrize(
    "checkov",
    [
        None,
        step("checkov", 2, CHECKOV_OK),
        step("checkov", -1, timed_out=True),
        step("checkov", 1, "Traceback (most recent call last):"),
        step("checkov", 0, "[]"),
        step("checkov", 1, json.dumps({"summary": {"passed": "37", "failed": 1, "parsing_errors": 0}})),
        step("checkov", 1, json.dumps({"summary": {"passed": 3, "failed": 1, "parsing_errors": 2}})),
    ],
    ids=["missing", "crashed", "timed-out", "unreadable", "wrong-shape", "bad-count", "parsing-errors"],
)
def test_checkov_scan_incomplete_exits_3(tmp_path, capsys, fake_sandbox, checkov):
    steps = [step("fmt"), step("init"), step("validate")] + ([checkov] if checkov else [])
    fake_sandbox.outcome = result(*steps)
    code, stdout, stderr = run(capsys, SHOP, tmp_path / "o")
    assert code == 3
    assert "Terraform validation passed, but the Checkov security scan did not complete" in stderr
    assert "Checkov:" not in stdout


# --- exit 130 -------------------------------------------------------------


def test_ctrl_c_exits_130(tmp_path, capsys, fake_sandbox):
    fake_sandbox.outcome = KeyboardInterrupt()
    code, _, stderr = run(capsys, SHOP, tmp_path / "o")
    assert code == 130 and "interrupted" in stderr


def test_help_documents_exit_codes(capsys):
    with pytest.raises(SystemExit):
        cli.main(["generate", "--help"])
    out = capsys.readouterr().out
    for code in ("0 ", "1 ", "2 ", "3 ", "130"):
        assert f"\n  {code}" in out
    assert "Output files are kept on every exit code" in out
