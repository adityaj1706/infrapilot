"""The HTTP API.

    make api      # uvicorn --factory app.api.main:create_app on 127.0.0.1:8000

Only reads and writes the database (invariant 7): submitting a run inserts a
QUEUED row and the worker does the rest. Every request acts as the seeded
demo user until login exists.
"""
from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import APIRouter, FastAPI
from fastapi.middleware.cors import CORSMiddleware
from sqlalchemy import Engine

from app.api import errors, events, projects, runs
from app.api.events import DEFAULT_KEEPALIVE_S, DEFAULT_POLL_S
from app.api.schemas import ErrorBody
from app.core.settings import ApiSettings

ALLOWED_METHODS = ["GET", "POST", "DELETE"]


def create_app(engine: Engine | None = None, *, sse_poll_s: float = DEFAULT_POLL_S,
               sse_keepalive_s: float = DEFAULT_KEEPALIVE_S,
               cors_origins: list[str] | None = None) -> FastAPI:
    """Build the app. Tests pass their own engine; otherwise one is made from DATABASE_URL.
    CORS origins come from CORS_ORIGINS (default: the Vite dev server on 5173)."""
    origins = list(ApiSettings().cors_origins) if cors_origins is None else cors_origins

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        owned = engine is None
        if owned:
            from app.core.db import make_engine
            from app.core.logging import configure_logging
            configure_logging()  # JSON lines on stderr, as the worker does
            app.state.engine = make_engine()
        try:
            yield
        finally:
            if owned:
                app.state.engine.dispose()

    app = FastAPI(title="InfraPilot", lifespan=lifespan)
    if engine is not None:
        app.state.engine = engine
    app.state.sse_poll_s = sse_poll_s
    app.state.sse_keepalive_s = sse_keepalive_s

    # Added first, so it runs inside CORS: a 500 still carries CORS headers.
    app.add_middleware(errors.CatchUnhandled)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=origins,
        allow_methods=ALLOWED_METHODS,
        allow_headers=["Content-Type", "Idempotency-Key", "Last-Event-ID"],
    )
    errors.install(app)

    # Every route can answer with the error shape; listed so the generated types include it.
    api = APIRouter(prefix="/api", responses={"4XX": {"model": ErrorBody}, "5XX": {"model": ErrorBody}})
    for module in (projects, runs, events):
        api.include_router(module.router)
    app.include_router(api)
    return app
