"""One error shape for every failure: {"error": {"code", "message", "details"}}.

Unexpected exceptions become a generic 500 in that shape; the traceback, SQL
and parameters go only to the server log, never into the response.
"""
from __future__ import annotations

import logging
from typing import Any

from fastapi import FastAPI, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.api.schemas import ErrorBody, ErrorDetail

log = logging.getLogger("app.api")


class ApiError(Exception):
    def __init__(self, http_status: int, code: str, message: str, **details: Any):
        super().__init__(message)
        self.http_status, self.code, self.message, self.details = http_status, code, message, details


def not_found(what: str) -> ApiError:
    return ApiError(404, "not_found", f"{what} not found")


def _respond(status: int, code: str, message: str, details: dict[str, Any] | None = None,
             headers: dict[str, str] | None = None) -> JSONResponse:
    body = ErrorBody(error=ErrorDetail(code=code, message=message, details=details or {}))
    return JSONResponse(jsonable_encoder(body), status_code=status, headers=headers)


_HTTP_CODES = {400: "bad_request", 404: "not_found", 405: "method_not_allowed"}


def install(app: FastAPI) -> None:
    @app.exception_handler(ApiError)
    async def _api_error(_: Request, exc: ApiError) -> JSONResponse:
        return _respond(exc.http_status, exc.code, exc.message, exc.details)

    @app.exception_handler(RequestValidationError)
    async def _validation(_: Request, exc: RequestValidationError) -> JSONResponse:
        # Only location and message: echoing "input" back could repeat a long prompt.
        errors = [{"loc": list(e["loc"]), "msg": e["msg"]} for e in exc.errors()]
        return _respond(422, "validation_error", "request is invalid", {"errors": errors})

    @app.exception_handler(StarletteHTTPException)
    async def _http(_: Request, exc: StarletteHTTPException) -> JSONResponse:
        code = _HTTP_CODES.get(exc.status_code, "http_error")
        return _respond(exc.status_code, code, str(exc.detail), headers=exc.headers)


class CatchUnhandled:
    """ASGI middleware: any exception no handler took becomes a generic 500.

    Not an `exception_handler(Exception)`: FastAPI runs those in its outermost
    ServerErrorMiddleware, outside CORS, so the browser would block the 500
    and the frontend would only see a network error. This sits inside CORS.
    """

    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        started = False

        async def _send(message: Message) -> None:
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
            await send(message)

        try:
            await self.app(scope, receive, _send)
        except Exception:
            # Method and path only: the query string and body could hold anything.
            log.exception("unhandled error: %s %s", scope["method"], scope["path"])
            if started:
                raise  # mid-stream (SSE): headers are sent, so the only option is to drop it
            await _respond(500, "internal_error", "internal server error")(scope, receive, send)
