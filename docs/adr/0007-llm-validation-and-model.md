# 0007. Schema-validated LLM output; Gemini 3.6 Flash

Status: Accepted (blueprint section 1; invariant 1; `backend/evals/README.md`)

## Context
The LLM is the one non-deterministic part of the pipeline, and the system uses
the free tier, which has rate limits and changing models. Output that isn't
checked would flow straight into templates.

## Decision
- **Gemini answers in JSON mode** with the spec's schema. The answer must
  validate against the Pydantic `InfraSpec`. One re-ask quotes the errors, and a
  second failure ends the run FAILED `llm_invalid_output`.
- **The prompt treats the user's text as data**, with no instructions taken from
  it.
- **One deadline covers the whole parse** (60 s), including retries on 429, 5xx
  and timeouts, and an optional fallback model.
- **The model is `gemini-3.6-flash`**, behind a small `LLMClient` interface (a
  fake for tests, plus replay recordings).

## Alternatives
- **Free-form text parsed loosely.** Rejected: no guarantees.
- **`gemini-3.5-flash-lite`**: in 3 eval runs (2026-12-01) it replaced 3 of 6
  insecure values the user had stated with secure defaults, every time. 3.6 Flash
  replaced 0 of 6 and scored 112/112 in its one run.
- **Another provider.** Possible through the interface, but not needed.

## Consequences
- Invalid output can't reach the renderer, and it fails loudly. On 2026-12-06 a
  real-mode run failed this way (a malformed `explicit` pointer, twice), and the
  retry passed.
- 3.6 Flash does not always keep stated values: in a partial run on 2026-12-06 it
  turned encryption back on in 1 of 2 counted cases (`backend/evals/README.md`).
- The "You asked" tag and the repair lock depend on the model's `explicit` list.
  A model that changes a value but still lists its pointer isn't caught, so the
  user must read the values.
- The evals are a live-API job outside CI, bounded to 20 calls, and the prompt is
  not tuned toward the eval cases.
