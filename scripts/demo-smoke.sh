#!/usr/bin/env bash
# Checks a running `docker compose up` demo: the web app is served, and a replay
# run submitted through the API reaches READY. Used by CI (job `compose`) and
# `make demo-smoke`. Needs curl and jq.
#
#   API_PORT  the API's host port (default 8000)
#   WEB_PORT  the web app's host port (default 8080)
set -euo pipefail

api="http://127.0.0.1:${API_PORT:-8000}/api"
web="http://127.0.0.1:${WEB_PORT:-8080}"
deadline_s=${SMOKE_DEADLINE_S:-300}

fail() { echo "demo-smoke: $*" >&2; exit 1; }

curl -sf "$web/" | grep -q '<div id="root">' || fail "the web app is not served at $web"
# A client-side route must get the app shell, not a 404.
curl -sf -o /dev/null "$web/runs/00000000-0000-4000-8000-000000000000" || fail "no app shell for /runs/<id>"

project=$(curl -sf -X POST "$api/projects" -H 'Content-Type: application/json' \
  -d "{\"name\": \"smoke $(date +%s)\"}" | jq -r .id)
run=$(curl -sf -X POST "$api/projects/$project/runs" -H 'Content-Type: application/json' \
  -H "Idempotency-Key: $(cat /proc/sys/kernel/random/uuid 2>/dev/null || uuidgen)" \
  -d '{"prompt": "a private bucket for release artifacts and a Postgres database"}' | jq -r .run_id)
echo "demo-smoke: run $run submitted"

start=$(date +%s)
while :; do
  status=$(curl -sf "$api/runs/$run" | jq -r .status)
  case "$status" in
    READY) break ;;
    FAILED|REJECTED|CANCELED) curl -sf "$api/runs/$run" | jq . >&2; fail "run ended $status" ;;
  esac
  (( $(date +%s) - start < deadline_s )) || fail "run still $status after ${deadline_s}s"
  sleep 2
done

replay=$(curl -sf "$api/runs/$run" | jq -r .replay)
[[ "$replay" == "true" ]] || fail "the run is not a replay run (replay=$replay)"
echo "demo-smoke: run $run READY in $(( $(date +%s) - start ))s (replay)"
