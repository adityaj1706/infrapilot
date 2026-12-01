"""GET /runs/{id}/events: run_events rows as a Server-Sent Events stream.

Each poll opens a short connection, reads, and returns it to the pool, so a
stream never holds a connection or transaction while it sleeps. The SSE id of
every event is its run_events.id, so a reconnect with Last-Event-ID resumes
with `id > last` and gets no gaps and no repeats.

Once the run is READY or terminal and every event is sent, the stream sends
`event: end` and closes. The browser's EventSource reconnects whenever a
stream closes, so the client must call close() on `end`; without it, it
would reconnect every few seconds forever.
"""
from __future__ import annotations

import json
import time
import uuid
from collections.abc import AsyncIterator
from typing import Annotated, Any

import anyio.to_thread
from fastapi import APIRouter, Header, Request
from fastapi.responses import StreamingResponse
from sqlalchemy import Engine, select

from app.api.deps import EngineDep, UserIdDep, assert_run_visible, runs
from app.api.errors import ApiError
from app.api.schemas import RunEventOut
from app.models.tables import RunEvent
from app.runs.states import TERMINAL, RunStatus

events = RunEvent.__table__

BATCH = 200
END_STATUSES: frozenset[str] = frozenset(s.value for s in TERMINAL | {RunStatus.READY})
DEFAULT_POLL_S = 0.5
DEFAULT_KEEPALIVE_S = 15.0
SSE_HEADERS = {"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}

router = APIRouter(tags=["events"])


def poll(engine: Engine, run_id: uuid.UUID, after_id: int) -> tuple[str | None, list[Any]]:
    """The run's status, then its events after `after_id`.

    Status is read FIRST. The worker commits a status change and its event in
    one transaction, so if this read sees READY, the READY event was already
    committed and the next statement returns it. In the other order we could
    read the events, miss READY's, then see READY and end the stream early.
    """
    with engine.connect() as conn:
        status = conn.scalar(select(runs.c.status).where(runs.c.id == run_id))
        rows = conn.execute(
            select(events.c.id, events.c.type, events.c.payload, events.c.created_at)
            .where(events.c.run_id == run_id, events.c.id > after_id)
            .order_by(events.c.id).limit(BATCH)
        ).all()
    return status, rows


def _data(obj: dict[str, Any]) -> str:
    # json.dumps without indent never emits a raw newline (newlines inside
    # strings become \n), so the data is always one SSE line.
    return json.dumps(obj, separators=(",", ":"), default=str)


def format_event(row: Any) -> str:
    data = {"id": row.id, "type": row.type, "payload": row.payload,
            "created_at": row.created_at.isoformat()}
    return f"id: {row.id}\ndata: {_data(data)}\n\n"


async def stream_events(request: Request, engine: Engine, run_id: uuid.UUID, last_id: int,
                        poll_s: float, keepalive_s: float) -> AsyncIterator[str]:
    last_write = time.monotonic()
    while True:
        # Starlette also cancels this generator on disconnect (ASGI spec < 2.4);
        # this check covers servers where it does not.
        if await request.is_disconnected():
            return
        # The query is blocking (psycopg), so it runs in a worker thread.
        status, rows = await anyio.to_thread.run_sync(poll, engine, run_id, last_id)
        for row in rows:
            yield format_event(row)
            last_id = row.id
        if rows:
            last_write = time.monotonic()
        if (status is None or status in END_STATUSES) and len(rows) < BATCH:
            yield f"event: end\ndata: {_data({'status': status})}\n\n"
            return
        if len(rows) == BATCH:
            continue  # more are waiting: read them now
        if time.monotonic() - last_write >= keepalive_s:
            yield ": keep-alive\n\n"  # a comment line: proxies keep the connection open
            last_write = time.monotonic()
        await anyio.sleep(poll_s)


class EventStream(StreamingResponse):
    # The route's media type, so OpenAPI lists the stream as text/event-stream.
    media_type = "text/event-stream"


# The schema of each `data:` line, for the generated frontend types.
# The frontend uses the RunEventOut component (FastAPI also writes "type": "string"
# beside the $ref, because the media type is not JSON).
SSE_RESPONSE = {200: {"model": RunEventOut,
                      "description": "Server-Sent Events; each data line is a RunEventOut"}}


@router.get("/runs/{run_id}/events", response_class=EventStream, responses=SSE_RESPONSE)
def run_events(run_id: uuid.UUID, request: Request, engine: EngineDep, user_id: UserIdDep,
               last_event_id: Annotated[str | None, Header(alias="Last-Event-ID")] = None
               ) -> EventStream:
    after = 0
    if last_event_id is not None and last_event_id.strip():
        if not last_event_id.strip().isdigit():
            raise ApiError(400, "bad_request", "Last-Event-ID must be a non-negative integer")
        after = int(last_event_id.strip())
    with engine.connect() as conn:
        assert_run_visible(conn, run_id, user_id)
    state = request.app.state
    return EventStream(
        stream_events(request, engine, run_id, after,
                      getattr(state, "sse_poll_s", DEFAULT_POLL_S),
                      getattr(state, "sse_keepalive_s", DEFAULT_KEEPALIVE_S)),
        headers=SSE_HEADERS,
    )
