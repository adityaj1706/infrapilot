.PHONY: install demo-smoke api web api-types test test-e2e test-llm test-github eval test-integration test-acceptance test-db lint db migrate seed sandbox infracost lock-sandbox

VENV := backend/.venv
PY := $(VENV)/bin/python

install:
	python3 -m venv $(VENV)
	$(PY) -m pip install -q --upgrade pip
	$(PY) -m pip install -e "backend[dev]"

# Checks a running `docker compose up` demo (API_PORT, WEB_PORT): a replay run submitted through the API reaches READY.
demo-smoke:
	scripts/demo-smoke.sh

# HTTP API on localhost only. Needs make db, make migrate and make seed.
API_HOST ?= 127.0.0.1
API_PORT ?= 8000
api:
	cd backend && .venv/bin/python -m uvicorn --factory app.api.main:create_app --host $(API_HOST) --port $(API_PORT)

# Frontend dev server on http://localhost:5173 (talks to make api).
web:
	cd frontend && (test -d node_modules || npm ci) && npm run dev

# Regenerate frontend/src/api/schema.d.ts from the API's OpenAPI schema (no database needed).
# CI runs this and fails if the committed file differs.
api-types:
	cd backend && .venv/bin/python -m app.api.openapi > ../frontend/openapi.json
	cd frontend && npm run gen:api

test:
	cd backend && .venv/bin/python -m pytest -q

# Real LLM API calls (needs LLM_API_KEY). Never run in CI.
test-llm:
	cd backend && .venv/bin/python -m pytest -q -m llm tests/live

# Opens a real PR in the sandbox test repository (needs GITHUB_TOKEN and
# INFRAPILOT_GITHUB_TEST_REPO=adityaj1706/infrapilot-sandbox-repo). Never run in CI.
test-github:
	cd backend && .venv/bin/python -m pytest -q -s -m github tests/live

# Scores the parser against backend/evals/cases.json with the real API (10-20 calls,
# 12 s apart by default: EVAL_SPACING_S=<seconds> make eval).
eval:
	cd backend && .venv/bin/python -m evals.run

test-integration: sandbox infracost
	cd backend && .venv/bin/python -m pytest -q -m docker tests/integration

# Worker crash/recovery and cost acceptance tests: need Docker and PostgreSQL (make db);
# the priced cost test also needs network and INFRACOST_API_KEY (skipped without it).
test-acceptance: sandbox infracost
	cd backend && .venv/bin/python -m pytest -q -s -m "docker and db" tests/acceptance

# Playwright end to end (frontend/e2e): replay-mode worker, real API, sandbox and PostgreSQL
# (make db), on database <db>_e2e, API port 8001 and web port 5174. Fails if those ports
# are taken; never reuses a running server. Downloads Chromium on first use.
test-e2e: sandbox
	cd frontend && (test -d node_modules || npm ci) && npx playwright install chromium && npx playwright test

# Needs PostgreSQL (make db). Each session creates and drops its own <db>_<random>_test database.
test-db:
	cd backend && .venv/bin/python -m pytest -q -m db tests/db

lint:
	cd backend && .venv/bin/python -m ruff check .

db:
	docker compose up -d db

migrate:
	cd backend && .venv/bin/python -m alembic upgrade head

seed:
	cd backend && .venv/bin/python -m app.models.seed

sandbox:
	docker build -t infrapilot-sandbox:dev sandbox

# Cost image (Infracost v0.10 CLI). Always built for this machine's architecture
# (the release has amd64 and arm64 binaries), even when DOCKER_DEFAULT_PLATFORM
# is set for the amd64-only sandbox.
infracost:
	env -u DOCKER_DEFAULT_PLATFORM docker build -t infrapilot-infracost:dev infracost

# Re-lock checkov's dependencies (with hashes) inside the pinned base image,
# so the lock matches the image's Python and platform.
SANDBOX_BASE = $(shell sed -n 's/^ARG BASE_IMAGE=//p' sandbox/Dockerfile)
lock-sandbox:
	docker run --rm -i $(SANDBOX_BASE) sh -c 'pip install -q --root-user-action=ignore pip-tools==7.7.0 >&2 \
	  && cat > /tmp/r.in && pip-compile -q --generate-hashes --allow-unsafe --strip-extras --no-header \
	  --output-file - /tmp/r.in' < sandbox/requirements.in > sandbox/requirements.txt.new
	mv sandbox/requirements.txt.new sandbox/requirements.txt
