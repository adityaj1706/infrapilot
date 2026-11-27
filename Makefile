.PHONY: install test test-integration lint db sandbox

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

lint:
	cd backend && .venv/bin/python -m ruff check .

db:
	docker compose up -d db

sandbox:
	docker build -t infrapilot-sandbox:dev sandbox
