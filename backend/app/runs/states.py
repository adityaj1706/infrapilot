"""Run lifecycle: the statuses and the only legal moves between them."""
from __future__ import annotations

from enum import StrEnum


class RunStatus(StrEnum):
    QUEUED = "QUEUED"
    PARSING = "PARSING"
    GENERATING = "GENERATING"
    VALIDATING = "VALIDATING"
    REPAIRING = "REPAIRING"
    ESTIMATING = "ESTIMATING"
    READY = "READY"
    PUBLISHING = "PUBLISHING"
    PUBLISHED = "PUBLISHED"
    REJECTED = "REJECTED"
    FAILED = "FAILED"
    CANCELED = "CANCELED"


S = RunStatus

MAX_REPAIR_ATTEMPTS = 3

TERMINAL: frozenset[RunStatus] = frozenset({S.PUBLISHED, S.REJECTED, S.FAILED, S.CANCELED})

# Statuses in which a worker is (or will be) doing work. Used for the
# "one active run per project" rule and for crash recovery.
ACTIVE: frozenset[RunStatus] = frozenset(
    {S.QUEUED, S.PARSING, S.GENERATING, S.VALIDATING, S.REPAIRING, S.ESTIMATING, S.PUBLISHING}
)

_FORWARD: dict[RunStatus, frozenset[RunStatus]] = {
    S.QUEUED: frozenset({S.PARSING}),
    S.PARSING: frozenset({S.GENERATING, S.REJECTED, S.FAILED}),
    S.GENERATING: frozenset({S.VALIDATING, S.FAILED}),
    S.VALIDATING: frozenset({S.REPAIRING, S.ESTIMATING, S.FAILED}),
    S.REPAIRING: frozenset({S.GENERATING, S.ESTIMATING, S.FAILED}),
    # A cost-tool failure never blocks a run: it records cost as unavailable and
    # goes to READY. FAILED is only for system errors (worker_error,
    # too_many_recoveries), so a broken or crash-looping worker cannot leave the
    # run stuck here. The worker enforces which error classes may use it.
    S.ESTIMATING: frozenset({S.READY, S.FAILED}),
    S.READY: frozenset({S.PUBLISHING}),
    S.PUBLISHING: frozenset({S.PUBLISHED, S.READY}),  # READY again on GitHub error
}

# A run can be canceled from any non-terminal status except PUBLISHING,
# where a half-created PR would be worse than finishing.
_CANCELABLE: frozenset[RunStatus] = frozenset(set(S) - TERMINAL - {S.PUBLISHING})

TRANSITIONS: dict[RunStatus, frozenset[RunStatus]] = {
    s: _FORWARD.get(s, frozenset()) | (frozenset({S.CANCELED}) if s in _CANCELABLE else frozenset())
    for s in S
}


class IllegalTransition(Exception):
    pass


def can_transition(src: RunStatus, dst: RunStatus) -> bool:
    return dst in TRANSITIONS[src]


def assert_transition(src: RunStatus, dst: RunStatus) -> None:
    if not can_transition(src, dst):
        raise IllegalTransition(f"{src} -> {dst}")
