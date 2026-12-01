"""Score the LLM parser on evals/cases.json with the real provider.

    make eval        (from the repo root; needs LLM_API_KEY)

Each case lists checks: the outcome (components or rejected), component
counts, whether anything is unsupported, exact field values (JSON pointers),
and optionally the exact set of explicit pointers. A case scores
passed/total checks; the overall score sums all cases.

Free tier: calls are spaced CALL_SPACING_S apart and capped at MAX_CALLS for
the whole run (re-asks and retries count). Cases left when the cap is hit are
reported as not run. Never run in CI.
"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path
from typing import Any

from app.core.settings import get_settings
from app.integrations.llm import LLMClient, LLMConfigError, LLMPermanentError, make_client
from app.spec.models import resolve_pointer
from app.spec.parser import ParseError, parse_prompt

CASES = Path(__file__).with_name("cases.json")
MAX_CALLS = 20
CALL_SPACING_S = 5.0


class CappedClient:
    """Spaces calls out and refuses any call past the cap."""

    def __init__(self, inner: LLMClient, cap: int, spacing_s: float):
        self.inner, self.cap, self.spacing_s = inner, cap, spacing_s
        self.calls = 0
        self._last = 0.0

    def generate_json(self, system: str, user: str, schema: dict[str, Any]) -> str:
        if self.calls >= self.cap:
            raise LLMPermanentError("eval call cap reached")
        wait = self._last + self.spacing_s - time.monotonic()
        if self._last and wait > 0:
            time.sleep(wait)
        self.calls += 1
        self._last = time.monotonic()
        return self.inner.generate_json(system, user, schema)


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
    try:
        client = CappedClient(make_client(settings), MAX_CALLS, CALL_SPACING_S)
    except LLMConfigError as exc:
        print(f"cannot run evals: {exc}")
        return 2
    cases = json.loads(CASES.read_text())
    print(f"model {settings.llm_model}, {len(cases)} cases, cap {MAX_CALLS} calls\n")

    total_pass = total = full = 0
    for case in cases:
        before = client.calls
        try:
            spec = parse_prompt(case["prompt"], client)
        except ParseError as exc:
            n = 1 + len(case["expect"].get("counts", {})) + len(case["expect"].get("fields", {})) \
                + ("unsupported" in case["expect"]) + ("explicit" in case["expect"])
            total += n
            print(f"FAIL {case['id']:<24} 0/{n}  ({type(exc).__name__}: {exc})")
            continue
        checks = score(case["expect"], spec.model_dump(mode="json"))
        passed = sum(ok for _, ok, _ in checks)
        total_pass, total = total_pass + passed, total + len(checks)
        full += passed == len(checks)
        mark = "ok  " if passed == len(checks) else "FAIL"
        print(f"{mark} {case['id']:<24} {passed}/{len(checks)}  ({client.calls - before} call(s))")
        for name, ok, detail in checks:
            if not ok:
                print(f"       {name}: {detail}")

    pct = 100 * total_pass / total if total else 0.0
    print(f"\noverall {total_pass}/{total} checks ({pct:.0f}%), {full}/{len(cases)} cases fully correct, "
          f"{client.calls} API calls")
    return 0


if __name__ == "__main__":
    sys.exit(main())
