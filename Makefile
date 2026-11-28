.PHONY: install test test-integration test-db lint db migrate seed sandbox lock-sandbox

VENV := backend/.venv
PY := $(VENV)/bin/python

install:
	python3 -m venv $(VENV)
	$(PY) -m pip install -q --upgrade pip
	$(PY) -m pip install -e "backend[dev]"

test:
	cd backend && .venv/bin/python -m pytest -q

test-integration: sandbox
	cd backend && .venv/bin/python -m pytest -q -m docker tests/integration

# Needs PostgreSQL (make db). Creates and drops <DATABASE_URL db>_test, or TEST_DATABASE_URL.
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

# Re-lock checkov's dependencies (with hashes) inside the pinned base image,
# so the lock matches the image's Python and platform.
SANDBOX_BASE = $(shell sed -n 's/^ARG BASE_IMAGE=//p' sandbox/Dockerfile)
lock-sandbox:
	docker run --rm -i $(SANDBOX_BASE) sh -c 'pip install -q --root-user-action=ignore pip-tools==7.7.0 >&2 \
	  && cat > /tmp/r.in && pip-compile -q --generate-hashes --allow-unsafe --strip-extras --no-header \
	  --output-file - /tmp/r.in' < sandbox/requirements.in > sandbox/requirements.txt.new
	mv sandbox/requirements.txt.new sandbox/requirements.txt
