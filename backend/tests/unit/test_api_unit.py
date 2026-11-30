"""API pieces that need no database: CORS preflight and SSE event framing."""
from __future__ import annotations

import json
from datetime import UTC, datetime
from types import SimpleNamespace

from fastapi.testclient import TestClient

from app.api.events import format_event
from app.api.main import create_app

PREFLIGHT = {
    "Origin": "http://localhost:5173",
    "Access-Control-Request-Method": "POST",
    "Access-Control-Request-Headers": "content-type,idempotency-key",
}


def client() -> TestClient:
    # Not entered as a context manager: no lifespan, so no engine and no database.
    return TestClient(create_app())


def test_preflight_from_vite_origin_allows_idempotency_key():
    r = client().options("/api/projects/1/runs", headers=PREFLIGHT)
    assert r.status_code == 200
    assert r.headers["access-control-allow-origin"] == "http://localhost:5173"
    allowed = {h.strip().lower() for h in r.headers["access-control-allow-headers"].split(",")}
    assert {"idempotency-key", "content-type"} <= allowed


def test_preflight_from_another_origin_is_refused():
    r = client().options("/api/projects/1/runs", headers={**PREFLIGHT, "Origin": "http://evil.example"})
    assert r.status_code == 400
    assert "access-control-allow-origin" not in r.headers


def test_preflight_with_an_unlisted_header_is_refused():
    headers = {**PREFLIGHT, "Access-Control-Request-Headers": "x-secret"}
    assert client().options("/api/projects/1/runs", headers=headers).status_code == 400


def test_event_with_newlines_is_one_sse_event():
    row = SimpleNamespace(id=7, type="tool_output", payload={"out": "a\nb\r\n\n" + "y" * 50_000},
                          created_at=datetime(2026, 1, 1, tzinfo=UTC))
    text = format_event(row)
    assert text.endswith("\n\n") and text.count("\n") == 3  # id line, data line, blank line
    id_line, data_line = text.rstrip("\n").split("\n")
    assert id_line == "id: 7" and data_line.startswith("data: ")
    data = json.loads(data_line.removeprefix("data: "))
    assert data == {"id": 7, "type": "tool_output", "payload": row.payload,
                    "created_at": "2026-01-01T00:00:00+00:00"}
