.PHONY: install test lint db sandbox

VENV := backend/.venv
PY := $(VENV)/bin/python

install:
	python3 -m venv $(VENV)
	$(PY) -m pip install -q --upgrade pip
	$(PY) -m pip install -e "backend[dev]"

test:
	cd backend && .venv/bin/python -m pytest -q

lint:
	cd backend && .venv/bin/python -m ruff check .

db:
	docker compose up -d db

sandbox:
	docker build -t infrapilot-sandbox:dev sandbox
