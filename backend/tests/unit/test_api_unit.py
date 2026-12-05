"""API pieces that need no database: CORS preflight, SSE framing, unexpected errors."""
from __future__ import annotations

import json
import logging
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.exc import OperationalError

from app.api.events import format_event
from app.api.main import create_app
from app.runs.states import RunStatus

PREFLIGHT = {
    "Origin": "http://localhost:5173",
    "Access-Control-Request-Method": "POST",
    "Access-Control-Request-Headers": "content-type,idempotency-key",
}


def client() -> TestClient:
    # Not entered as a context manager: no lifespan, so no engine and no database.
    return TestClient(create_app())


@pytest.mark.parametrize("origin", ["http://localhost:5173", "http://127.0.0.1:5173"])
def test_preflight_from_vite_origin_allows_idempotency_key(origin):
    r = client().options("/api/projects/1/runs", headers={**PREFLIGHT, "Origin": origin})
    assert r.status_code == 200
    assert r.headers["access-control-allow-origin"] == origin
    allowed = {h.strip().lower() for h in r.headers["access-control-allow-headers"].split(",")}
    assert {"idempotency-key", "content-type"} <= allowed


@pytest.mark.parametrize("origin", ["http://evil.example", "http://127.0.0.1:5174",
                                    "https://localhost:5173"])
def test_preflight_from_another_origin_is_refused(origin):
    r = client().options("/api/projects/1/runs", headers={**PREFLIGHT, "Origin": origin})
    assert r.status_code == 400
    assert "access-control-allow-origin" not in r.headers


def test_preflight_allows_delete_from_an_allowed_origin():
    headers = {**PREFLIGHT, "Access-Control-Request-Method": "DELETE"}
    r = client().options("/api/projects/1", headers=headers)
    assert r.status_code == 200
    assert "DELETE" in {m.strip() for m in r.headers["access-control-allow-methods"].split(",")}


def test_preflight_refuses_a_method_not_listed():
    headers = {**PREFLIGHT, "Access-Control-Request-Method": "PUT"}
    assert client().options("/api/projects/1", headers=headers).status_code == 400


def test_cors_origins_setting_replaces_the_defaults(monkeypatch):
    """The e2e API (CORS_ORIGINS=http://localhost:5174) allows that origin and no other."""
    monkeypatch.setenv("CORS_ORIGINS", "http://localhost:5174")
    c = TestClient(create_app())
    ok = c.options("/api/projects/1/runs", headers={**PREFLIGHT, "Origin": "http://localhost:5174"})
    assert ok.status_code == 200 and ok.headers["access-control-allow-origin"] == "http://localhost:5174"
    dev = c.options("/api/projects/1/runs", headers=PREFLIGHT)  # the dev server's 5173
    assert dev.status_code == 400 and "access-control-allow-origin" not in dev.headers


@pytest.mark.parametrize("value,expected", [
    ("http://localhost:5174", ("http://localhost:5174",)),
    (" http://a:1 , https://b.example ,", ("http://a:1", "https://b.example")),
])
def test_cors_origins_parse_a_comma_separated_list(monkeypatch, value, expected):
    from app.core.settings import ApiSettings

    monkeypatch.setenv("CORS_ORIGINS", value)
    assert ApiSettings(_env_file=None).cors_origins == expected


@pytest.mark.parametrize("origin", [
    "http://localhost:5174", "https://app.example.com", "http://127.0.0.1", "https://example.com:443",
    "http://[::1]:5174",  # IPv6 in brackets
])
def test_valid_origins_are_accepted(monkeypatch, origin):
    from app.core.settings import ApiSettings, origin_problem

    assert origin_problem(origin) is None
    monkeypatch.setenv("CORS_ORIGINS", origin)
    assert ApiSettings(_env_file=None).cors_origins == (origin,)


@pytest.mark.parametrize("origin,why", [
    ("http://localhost:5174/", "path"),  # a trailing slash is a path
    ("http://localhost:5174/app", "path"),
    ("http://localhost:5174?x=1", "query"),
    ("http://localhost:5174?", "query"),
    ("http://localhost:5174#top", "fragment"),
    ("http://user:pw@localhost:5174", "user name or password"),
    ("http://user@localhost:5174", "user name or password"),
    ("localhost:5174", "scheme"),  # missing scheme (urlsplit reads "localhost" as one)
    ("//localhost:5174", "scheme"),
    ("ftp://localhost", "scheme"),
    ("*", "scheme"),
    ("http://", "host"),
    ("http://local host", "spaces"),
    ("http://localhost:", "port is empty"),
    ("http://localhost:99999", "unreadable"),
    ("http://localhost:abc", "unreadable"),
    ("http://[::1", "unreadable"),
])
def test_anything_but_an_exact_origin_is_refused_with_the_reason(monkeypatch, origin, why):
    from pydantic import ValidationError

    from app.core.settings import ApiSettings, origin_problem

    assert why in (origin_problem(origin) or "")
    monkeypatch.setenv("CORS_ORIGINS", f"http://localhost:5173,{origin}")
    with pytest.raises(ValidationError) as exc:
        ApiSettings(_env_file=None)
    assert f"CORS_ORIGINS: {origin!r} is not an origin" in str(exc.value) and why in str(exc.value)


@pytest.mark.parametrize("value", ["", " , "])
def test_an_empty_origin_list_is_refused(monkeypatch, value):
    from pydantic import ValidationError

    from app.core.settings import ApiSettings

    monkeypatch.setenv("CORS_ORIGINS", value)
    with pytest.raises(ValidationError, match="at least one origin"):
        ApiSettings(_env_file=None)


def test_the_app_refuses_to_start_with_a_bad_origin(monkeypatch):
    """create_app is what uvicorn calls at startup: a bad setting stops it there."""
    from pydantic import ValidationError

    monkeypatch.setenv("CORS_ORIGINS", "http://localhost:5174/")
    with pytest.raises(ValidationError, match="must not have a path"):
        create_app()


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


# --- unexpected errors -------------------------------------------------------------

SQL = "SELECT users.id FROM users WHERE users.name = %(name)s"
LEAK_MARKER = "leak-marker-not-for-clients"


class BrokenEngine:
    """Stands in for the engine: every connect() fails the way the given exception says."""

    def __init__(self, exc: Exception):
        self.exc = exc

    def connect(self):
        raise self.exc


def db_error() -> Exception:
    return OperationalError(SQL, {"name": LEAK_MARKER}, Exception("server closed the connection"))


@pytest.mark.parametrize("exc", [db_error(), RuntimeError(f"bug with {LEAK_MARKER}")],
                         ids=["database", "plain"])
def test_unexpected_error_is_a_generic_500_and_logged(exc, caplog):
    c = TestClient(create_app(BrokenEngine(exc)), raise_server_exceptions=False)
    with caplog.at_level(logging.ERROR, logger="app.api"):
        r = c.get("/api/projects", headers={"Origin": "http://localhost:5173"})

    assert r.status_code == 500
    assert r.json() == {"error": {"code": "internal_error", "message": "internal server error",
                                  "details": {}}}
    for leak in ("Traceback", "SELECT", LEAK_MARKER, type(exc).__name__):
        assert leak not in r.text
    # Inside CORS, so the browser can read the 500 instead of reporting a network error.
    assert r.headers["access-control-allow-origin"] == "http://localhost:5173"

    (record,) = [rec for rec in caplog.records if rec.name == "app.api"]
    assert record.getMessage() == "unhandled error: GET /api/projects"
    assert record.exc_info is not None and record.exc_info[1] is exc  # full detail, server side only


def test_error_after_the_stream_started_is_reraised_not_a_second_response():
    """Mid-SSE there is no way to send a 500: headers are out. The error must propagate."""
    from fastapi import FastAPI
    from fastapi.responses import StreamingResponse

    from app.api.errors import CatchUnhandled

    async def body():
        yield "id: 1\ndata: {}\n\n"
        raise RuntimeError("database went away mid-stream")

    app = FastAPI()
    app.add_middleware(CatchUnhandled)
    app.get("/s")(lambda: StreamingResponse(body(), media_type="text/event-stream"))
    with pytest.raises(RuntimeError, match="mid-stream"):
        with TestClient(app).stream("GET", "/s") as r:
            assert r.status_code == 200
            r.read()


def test_openapi_schema_carries_the_types_the_frontend_generates():
    schema = create_app().openapi()
    comps = schema["components"]["schemas"]
    # Statuses are an enum, so a misspelt status fails the frontend typecheck.
    assert set(comps["RunStatus"]["enum"]) == {s.value for s in RunStatus}
    assert comps["RunOut"]["properties"]["status"] == {"$ref": "#/components/schemas/RunStatus"}
    assert {"ErrorBody", "RunEventOut"} <= set(comps)
    sse = schema["paths"]["/api/runs/{run_id}/events"]["get"]["responses"]["200"]["content"]
    assert set(sse) == {"text/event-stream"}
    assert sse["text/event-stream"]["schema"]["$ref"] == "#/components/schemas/RunEventOut"
    submit = schema["paths"]["/api/projects/{project_id}/runs"]["post"]["responses"]
    assert submit["4XX"]["content"]["application/json"]["schema"] == {
        "$ref": "#/components/schemas/ErrorBody"}
