"""The initial migration freezes the status lists; they must match states.py.

If this fails, RunStatus or ACTIVE changed: write a new migration that
replaces ck_runs_status and uq_runs_one_active_per_project, then point this
test at the newest frozen lists.
"""
import importlib.util
from pathlib import Path

import pytest

from app.models.tables import ACTIVE_WHERE_SQL, STATUS_CHECK_SQL
from app.runs.states import ACTIVE, RunStatus

MIGRATION = Path(__file__).parents[2] / "migrations" / "versions" / "0001_initial.py"


def _load():
    spec = importlib.util.spec_from_file_location("migration_0001", MIGRATION)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def check_frozen(run_statuses, active_statuses) -> None:
    assert set(run_statuses) == {s.value for s in RunStatus}, "RUN_STATUSES drifted from RunStatus"
    assert set(active_statuses) == {s.value for s in ACTIVE}, "ACTIVE_STATUSES drifted from ACTIVE"


def test_frozen_status_lists_match_states():
    m = _load()
    check_frozen(m.RUN_STATUSES, m.ACTIVE_STATUSES)


def test_frozen_lists_render_the_same_sql_as_the_model():
    m = _load()
    assert f"status IN ({m._in_list(m.RUN_STATUSES)})" == STATUS_CHECK_SQL
    assert f"status IN ({m._in_list(m.ACTIVE_STATUSES)})" == ACTIVE_WHERE_SQL


@pytest.mark.parametrize(
    "run_extra, active_extra",
    [(("WAITING",), ()), ((), ("READY",))],
    ids=["status-added-without-migration", "active-set-changed-without-migration"],
)
def test_drift_is_detected(run_extra, active_extra):
    m = _load()
    with pytest.raises(AssertionError, match="drifted"):
        check_frozen((*m.RUN_STATUSES, *run_extra), (*m.ACTIVE_STATUSES, *active_extra))
