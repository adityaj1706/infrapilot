"""Score the LLM parser on evals/cases.json with the real provider.

    make eval        (from the repo root; needs LLM_API_KEY)

Each case lists checks: the outcome (components or rejected), component
counts, whether anything is unsupported, exact field values (JSON pointers),
and optionally the exact set of explicit pointers. A case scores
passed/total checks; the overall score sums all cases.

Free tier: calls are spaced CALL_SPACING_S apart and capped at MAX_CALLS for
the whole run (re-asks, retries and fallback calls count). A case that needs a
call past the cap fails as LLMUnavailable. Never run in CI.

Each run's per-case results (with the parsed spec) and overall score are saved to
evals/results/<UTC timestamp>.json (git-ignored).
"""
from __future__ import annotations

import json
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from app.core.settings import get_settings
from app.integrations.llm import LLMClient, LLMConfigError, LLMPermanentError, make_clients
from app.spec.models import resolve_pointer
from app.spec.parser import ParseError, parse_prompt

CASES = Path(__file__).with_name("cases.json")
RESULTS = Path(__file__).with_name("results")
MAX_CALLS = 20
CALL_SPACING_S = 5.0


class CallBudget:
    """Shared by the primary and fallback clients: spacing and one cap for the run."""

    def __init__(self, cap: int, spacing_s: float):
        self.cap, self.spacing_s = cap, spacing_s
        self.calls = 0
        self._last = 0.0

    def take(self) -> None:
        if self.calls >= self.cap:
            raise LLMPermanentError("eval call cap reached")
        wait = self._last + self.spacing_s - time.monotonic()
        if self._last and wait > 0:
            time.sleep(wait)
        self.calls += 1
        self._last = time.monotonic()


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


def main() -> int:
    settings = get_settings()
    if settings.llm_provider != "gemini":
        print("make eval needs LLM_PROVIDER=gemini (the fake would score nothing real)")
        return 2
    budget = CallBudget(MAX_CALLS, CALL_SPACING_S)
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
          f"{len(cases)} cases, cap {MAX_CALLS} calls\n")

    results: list[dict[str, Any]] = []
    total_pass = total = full = 0
    for case in cases:
        before = budget.calls
        try:
            spec = parse_prompt(case["prompt"], client, fallback=fallback_client,
                                deadline_s=settings.llm_deadline_s)
        except ParseError as exc:
            n = 1 + len(case["expect"].get("counts", {})) + len(case["expect"].get("fields", {})) \
                + ("unsupported" in case["expect"]) + ("explicit" in case["expect"])
            total += n
            error = f"{type(exc).__name__}: {exc}"
            print(f"FAIL {case['id']:<24} 0/{n}  ({error})")
            results.append({"id": case["id"], "passed": 0, "total": n, "calls": budget.calls - before,
                            "error": error, "failures": []})
            continue
        data = spec.model_dump(mode="json")
        checks = score(case["expect"], data)
        passed = sum(ok for _, ok, _ in checks)
        total_pass, total = total_pass + passed, total + len(checks)
        full += passed == len(checks)
        mark = "ok  " if passed == len(checks) else "FAIL"
        print(f"{mark} {case['id']:<24} {passed}/{len(checks)}  ({budget.calls - before} call(s))")
        failures = [{"check": name, "detail": detail} for name, ok, detail in checks if not ok]
        for f in failures:
            print(f"       {f['check']}: {f['detail']}")
        results.append({"id": case["id"], "passed": passed, "total": len(checks),
                        "calls": budget.calls - before, "error": None, "failures": failures,
                        "spec": data})

    pct = 100 * total_pass / total if total else 0.0
    print(f"\noverall {total_pass}/{total} checks ({pct:.0f}%), {full}/{len(cases)} cases fully correct, "
          f"{budget.calls} API calls")
    RESULTS.mkdir(exist_ok=True)
    path = RESULTS / f"{started.strftime('%Y%m%dT%H%M%SZ')}.json"
    path.write_text(json.dumps({
        "started": started.isoformat(timespec="seconds"), "model": settings.llm_model,
        "fallback_model": settings.llm_fallback_model, "calls": budget.calls,
        "overall": {"passed": total_pass, "total": total, "percent": round(pct, 1),
                    "cases_fully_correct": full, "cases": len(cases)},
        "cases": results,
    }, indent=2) + "\n")
    print(f"saved {path.relative_to(Path.cwd()) if path.is_relative_to(Path.cwd()) else path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
