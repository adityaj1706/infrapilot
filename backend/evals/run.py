"""Score the LLM parser on evals/cases.json with the real provider.

    make eval        (from the repo root; needs LLM_API_KEY)

Each case lists checks: the outcome (components or rejected), component
counts, whether anything is unsupported, exact field values (JSON pointers),
and optionally the exact set of explicit pointers. A case scores
passed/total checks; the overall score sums all cases.

Free tier: calls are spaced EVAL_SPACING_S apart (default 12 s, to stay under
per-minute limits) and capped at MAX_CALLS for the whole run (re-asks, retries
and fallback calls count). The spacing waits are not charged to the parse
deadline (LLM_DEADLINE_S), so a long spacing cannot time a case out.

A case whose parse ends in LLMUnavailable (rate limits, the call cap, an outage)
got no answer from the model: it is reported NOT RUN with the reason and left
out of the accuracy score. Output that fails validation twice is the model's
answer, so it counts as FAIL (0 checks passed). The summary gives accuracy over
the completed cases and how many cases did not run. Never run in CI.

Each run's per-case results (status, the model that answered, the parsed spec)
and the summary are saved to evals/results/<UTC timestamp>.json (git-ignored).
"""
from __future__ import annotations

import json
import os
import sys
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from app.core.settings import get_settings
from app.integrations.llm import LLMClient, LLMConfigError, LLMPermanentError, make_clients
from app.spec.models import resolve_pointer
from app.spec.parser import LLMUnavailable, ParseError, parse_prompt_detailed

CASES = Path(__file__).with_name("cases.json")
RESULTS = Path(__file__).with_name("results")
MAX_CALLS = 20
DEFAULT_SPACING_S = 12.0  # free tier: about 5 calls a minute at most


def spacing_from_env() -> float:
    """EVAL_SPACING_S: seconds between calls (default 12). Raises ValueError if not >= 0."""
    raw = os.environ.get("EVAL_SPACING_S", "").strip()
    if not raw:
        return DEFAULT_SPACING_S
    value = float(raw)  # ValueError for text
    if not value >= 0:  # also rejects nan
        raise ValueError(f"must be a number >= 0, got {raw!r}")
    return value


class CallBudget:
    """Shared by the primary and fallback clients: spacing and one cap for the run.

    `clock()` is the time minus every spacing wait so far. The parser gets it as its
    clock, so the deadline covers the model's own time (calls, its backoff, the
    re-ask) and never the waits this eval adds between calls."""

    def __init__(self, cap: int, spacing_s: float, *,
                 clock: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], None] = time.sleep):
        self.cap, self.spacing_s = cap, spacing_s
        self._clock, self.sleep = clock, sleep
        self.calls = 0
        self.spaced_s = 0.0
        self._last: float | None = None

    @property
    def exhausted(self) -> bool:
        return self.calls >= self.cap

    def clock(self) -> float:
        return self._clock() - self.spaced_s

    def take(self) -> None:
        if self.exhausted:
            raise LLMPermanentError("eval call cap reached")
        if self._last is not None:
            wait = self._last + self.spacing_s - self._clock()
            if wait > 0:
                self.sleep(wait)
                self.spaced_s += wait
        self.calls += 1
        self._last = self._clock()


class CappedClient:
    """An LLMClient that charges every call to the run's budget. It must offer the whole
    LLMClient interface (`model` and `generate_json`): the parser reads both
    (tests/unit/test_eval_runner.py runs main() with a fake client to keep it so)."""

    def __init__(self, inner: LLMClient, budget: CallBudget):
        self.inner, self.budget = inner, budget
        self.model = inner.model

    def generate_json(self, system: str, user: str, schema: dict[str, Any], *,
                      timeout_s: float | None = None) -> str:
        self.budget.take()
        return self.inner.generate_json(system, user, schema, timeout_s=timeout_s)


def _get(data: dict[str, Any], pointer: str) -> Any:
    try:
        return resolve_pointer(data, pointer)
    except ValueError:
        return "<missing>"


def score(expect: dict[str, Any], data: dict[str, Any]) -> list[tuple[str, bool, str]]:
    """Return (check, passed, detail) for each check of one case."""
    checks: list[tuple[str, bool, str]] = []
    has_components = bool(data["services"] or data["databases"] or data["buckets"])
    got_outcome = "components" if has_components else "rejected"
    checks.append(("outcome", got_outcome == expect["outcome"], got_outcome))
    for pointer, n in expect.get("counts", {}).items():
        got = len(_get(data, pointer))
        checks.append((f"count {pointer}", got == n, f"got {got}, want {n}"))
    if "unsupported" in expect:
        got = "some" if data["unsupported"] else "none"
        checks.append(("unsupported", got == expect["unsupported"], f"got {got}"))
    for pointer, want in expect.get("fields", {}).items():
        got = _get(data, pointer)
        checks.append((pointer, got == want, f"got {got!r}, want {want!r}"))
    if "explicit" in expect:
        got_set, want_set = set(data["explicit"]), set(expect["explicit"])
        detail = f"missing {sorted(want_set - got_set)}, extra {sorted(got_set - want_set)}"
        checks.append(("explicit", got_set == want_set, detail))
    return checks


def _check_count(expect: dict[str, Any]) -> int:
    return (1 + len(expect.get("counts", {})) + len(expect.get("fields", {}))
            + ("unsupported" in expect) + ("explicit" in expect))


def main() -> int:
    settings = get_settings()
    if settings.llm_provider != "gemini":
        print("make eval needs LLM_PROVIDER=gemini (the fake would score nothing real)")
        return 2
    try:
        spacing = spacing_from_env()
    except ValueError as exc:
        print(f"EVAL_SPACING_S: {exc}")
        return 2
    budget = CallBudget(MAX_CALLS, spacing)
    try:
        primary, fallback = make_clients(settings)
    except LLMConfigError as exc:
        print(f"cannot run evals: {exc}")
        return 2
    client = CappedClient(primary, budget)
    fallback_client = CappedClient(fallback, budget) if fallback else None
    cases = json.loads(CASES.read_text())
    started = datetime.now(UTC)
    print(f"model {settings.llm_model}, fallback {settings.llm_fallback_model or 'none'}, "
          f"{len(cases)} cases, cap {MAX_CALLS} calls, {spacing:g} s apart\n")

    results: list[dict[str, Any]] = []
    total_pass = total = full = 0
    not_run: list[str] = []
    for case in cases:
        before = budget.calls
        result: dict[str, Any] = {"id": case["id"]}
        try:
            parsed = parse_prompt_detailed(case["prompt"], client, fallback=fallback_client,
                                           deadline_s=settings.llm_deadline_s,
                                           sleep=budget.sleep, clock=budget.clock)
        except LLMUnavailable as exc:
            # No answer from the model: not an accuracy result.
            reason = f"call cap of {MAX_CALLS} reached" if budget.exhausted else str(exc)
            not_run.append(case["id"])
            print(f"NOT RUN {case['id']:<21} ({reason}; {budget.calls - before} call(s))")
            results.append({**result, "status": "not_run", "reason": reason,
                            "calls": budget.calls - before})
            continue
        except ParseError as exc:
            # The model answered, but invalidly twice: a real failure, scored 0.
            n = _check_count(case["expect"])
            total += n
            error = f"{type(exc).__name__}: {exc}"
            print(f"FAIL    {case['id']:<21} 0/{n}  ({error})")
            results.append({**result, "status": "fail", "passed": 0, "total": n,
                            "calls": budget.calls - before, "error": error, "failures": []})
            continue
        data = parsed.spec.model_dump(mode="json")
        checks = score(case["expect"], data)
        passed = sum(ok for _, ok, _ in checks)
        total_pass, total = total_pass + passed, total + len(checks)
        full += passed == len(checks)
        ok = passed == len(checks)
        answered = f"{parsed.model}{' (fallback)' if parsed.fallback else ''}"
        print(f"{'ok     ' if ok else 'FAIL   '} {case['id']:<21} {passed}/{len(checks)}  "
              f"({budget.calls - before} call(s), {answered})")
        failures = [{"check": name, "detail": detail} for name, good, detail in checks if not good]
        for f in failures:
            print(f"        {f['check']}: {f['detail']}")
        results.append({**result, "status": "ok" if ok else "fail", "passed": passed,
                        "total": len(checks), "calls": budget.calls - before, "model": parsed.model,
                        "fallback": parsed.fallback, "error": None, "failures": failures,
                        "spec": data})

    completed = len(cases) - len(not_run)
    pct = 100 * total_pass / total if total else 0.0
    print(f"\naccuracy {total_pass}/{total} checks ({pct:.0f}%) over {completed} completed case(s), "
          f"{full}/{completed} fully correct; {budget.calls} API calls")
    if not_run:
        print(f"NOT RUN: {len(not_run)} of {len(cases)} case(s) got no answer ({', '.join(not_run)}); "
              f"the accuracy above leaves them out. Rerun when the rate limit resets.")
    RESULTS.mkdir(exist_ok=True)
    path = RESULTS / f"{started.strftime('%Y%m%dT%H%M%SZ')}.json"
    path.write_text(json.dumps({
        "started": started.isoformat(timespec="seconds"), "model": settings.llm_model,
        "fallback_model": settings.llm_fallback_model, "calls": budget.calls, "spacing_s": spacing,
        "accuracy": {"passed": total_pass, "total": total, "percent": round(pct, 1),
                     "cases_fully_correct": full, "cases_completed": completed},
        "not_run": {"count": len(not_run), "cases": not_run},
        "cases": results,
    }, indent=2) + "\n")
    print(f"saved {path.relative_to(Path.cwd()) if path.is_relative_to(Path.cwd()) else path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
