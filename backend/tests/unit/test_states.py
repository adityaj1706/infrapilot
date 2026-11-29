import pytest

from app.findings.models import Finding, FindingClass, fingerprint, made_progress
from app.runs.states import (
    ACTIVE,
    TERMINAL,
    TRANSITIONS,
    IllegalTransition,
    assert_transition,
    can_transition,
)
from app.runs.states import (
    RunStatus as S,
)


def test_happy_path_is_legal():
    path = [S.QUEUED, S.PARSING, S.GENERATING, S.VALIDATING, S.ESTIMATING, S.READY, S.PUBLISHING, S.PUBLISHED]
    for src, dst in zip(path, path[1:], strict=False):
        assert_transition(src, dst)


def test_repair_loop_is_legal():
    for src, dst in [(S.VALIDATING, S.REPAIRING), (S.REPAIRING, S.GENERATING), (S.REPAIRING, S.ESTIMATING)]:
        assert can_transition(src, dst)


@pytest.mark.parametrize(
    "src,dst",
    [
        (S.QUEUED, S.READY),  # cannot skip the pipeline
        (S.GENERATING, S.PUBLISHING),  # cannot publish unreviewed
        (S.VALIDATING, S.PUBLISHED),
        (S.PUBLISHING, S.CANCELED),  # no cancel mid-publish
    ],
)
def test_illegal_moves_raise(src, dst):
    with pytest.raises(IllegalTransition):
        assert_transition(src, dst)


def test_every_state_a_worker_holds_can_fail():
    # The worker's generic error path and recovery cap need FAILED from every
    # state it can hold. QUEUED is never held: the claim moves it to PARSING.
    for s in (S.PARSING, S.GENERATING, S.VALIDATING, S.REPAIRING, S.ESTIMATING):
        assert can_transition(s, S.FAILED), s


def test_estimating_cannot_skip_to_publishing_or_back():
    assert TRANSITIONS[S.ESTIMATING] == frozenset({S.READY, S.FAILED, S.CANCELED})


def test_terminal_states_have_no_exits():
    for s in TERMINAL:
        assert TRANSITIONS[s] == frozenset()


def test_every_non_terminal_state_can_progress():
    for s in set(S) - TERMINAL:
        assert TRANSITIONS[s], f"{s} is a dead end"


def test_only_publishing_reaches_published():
    sources = {s for s in S if S.PUBLISHED in TRANSITIONS[s]}
    assert sources == {S.PUBLISHING}


def test_cancel_allowed_everywhere_else():
    for s in set(S) - TERMINAL - {S.PUBLISHING}:
        assert can_transition(s, S.CANCELED)


def test_active_and_terminal_do_not_overlap_and_ready_is_neither():
    assert not (ACTIVE & TERMINAL)
    assert S.READY not in ACTIVE and S.READY not in TERMINAL


def _f(check, cls):
    return Finding(tool="checkov", check_id=check, resource="aws_s3_bucket.a", finding_class=cls)


def test_progress_counts_only_fixable_findings():
    before = [_f("A", FindingClass.AUTO_FIX), _f("B", FindingClass.NEEDS_USER)]
    assert made_progress(before, [_f("B", FindingClass.NEEDS_USER)])
    assert not made_progress(before, before)
    assert not made_progress(before, [_f("C", FindingClass.AUTO_FIX)])  # swapped one for another


def test_fingerprint_is_order_independent():
    a, b = _f("A", FindingClass.AUTO_FIX), _f("B", FindingClass.AUTO_FIX)
    assert fingerprint([a, b]) == fingerprint([b, a])
