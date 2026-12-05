# Replay recordings (REPLAY_MODE=1)

Real responses, replayed by `app/integrations/replay.py`. The spec was recorded once with
gemini-3.6-flash (2026-12-05); replay mode calls no model, and no Infracost or GitHub API either.

| File | What | How it was recorded |
|---|---|---|
| `spec.json` | Gemini's raw JSON answer (`gemini-3.6-flash`) to the prompt in `metadata.json` (the first example prompt on the home page) | The real parser (`parse_prompt_detailed`) with the Gemini client, capturing the text the model returned. It validated on the first call of that parse; an attempt a minute earlier failed validation twice (an invalid `explicit` pointer), a reminder that live parses vary. |
| `infracost.json` | The Infracost v0.10.54 report for the files that spec renders | One run of the real worker steps on that spec (real sandbox, real `run_infracost`), capturing the bytes passed to `parse_output`. $29.11/month. |

Replay ignores the prompt: every replayed run gets this spec. If the templates
change, the files differ from the ones priced here; the report is still parsed
(keyed on the new files' hash) but its prices describe the old files. Re-record
both files and `metadata.json` when that matters. A unit test checks that no
recording holds an Infracost key (`tests/unit/test_fixture_secrets.py`).
