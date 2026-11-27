"""Task 5 acceptance: one command takes an example spec to validated files.
Needs Docker and the image: `make test-integration`."""
import json
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.docker

BACKEND = Path(__file__).resolve().parents[2]
SHOP = BACKEND / "tests" / "fixtures" / "specs" / "shop-data.json"


def test_shop_data_generate_exits_0(tmp_path):
    out = tmp_path / "out"
    proc = subprocess.run(  # noqa: S603 - fixed argv
        [sys.executable, "-m", "app.cli", "generate", str(SHOP), "--out", str(out)],
        cwd=BACKEND, capture_output=True, text=True, timeout=300,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "Checkov:" in proc.stdout
    names = sorted(p.name for p in out.iterdir())
    assert names == sorted(["versions.tf", "providers.tf", "network.tf", "database.tf", "storage.tf",
                            "outputs.tf", "result.json"])
    steps = {s["name"]: s for s in json.loads((out / "result.json").read_text())["steps"]}
    assert all(steps[n]["exit_code"] == 0 for n in ("fmt", "init", "validate"))
