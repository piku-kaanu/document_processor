"""HTTP API for bulk contract extraction and review."""

from __future__ import annotations

import logging
import time
from uuid import uuid4

from fastapi import FastAPI
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, RedirectResponse

from app import __version__
from app.api import batches, documents, findings, health
from app.core.config import get_settings
from app.core.errors import AppError
from app.core.logging import configure_logging, request_id_var

settings = get_settings()
configure_logging(settings.log_level)

app = FastAPI(
    title="Document Processor",
    version=__version__,
    summary="Upload contract archives, extract variables, and review each finding.",
)
app.include_router(health.router, prefix="/api/v1")
app.include_router(batches.router, prefix="/api/v1")
app.include_router(documents.router, prefix="/api/v1")
app.include_router(findings.router, prefix="/api/v1")


@app.get("/", include_in_schema=False)
def root() -> RedirectResponse:
    return RedirectResponse("/docs")


@app.exception_handler(AppError)
async def handle_app_error(_request, exc: AppError) -> JSONResponse:
    return JSONResponse(status_code=exc.status_code, content=exc.as_body())


@app.exception_handler(RequestValidationError)
async def handle_validation_error(_request, exc: RequestValidationError) -> JSONResponse:
    return JSONResponse(
        status_code=400,
        content={
            "error_code": "validation_error",
            "message": "Request validation failed.",
            "details": {"errors": jsonable_encoder(exc.errors())},
        },
    )


@app.exception_handler(Exception)
async def handle_unexpected(_request, _exc: Exception) -> JSONResponse:
    logging.getLogger("app").exception("unhandled error")
    return JSONResponse(
        status_code=500,
        content={"error_code": "internal_error", "message": "Unexpected error.", "details": {}},
    )


class RequestContextMiddleware:
    def __init__(self, asgi_app):
        self.asgi_app = asgi_app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.asgi_app(scope, receive, send)
            return

        request_id = str(uuid4())
        for key, value in scope.get("headers", []):
            if key.lower() == b"x-request-id" and value:
                request_id = value.decode("latin-1")[:100]
                break
        token = request_id_var.set(request_id)
        started = time.perf_counter()
        status_code = 500

        async def send_wrapper(message):
            nonlocal status_code
            if message["type"] == "http.response.start":
                status_code = message["status"]
                headers = list(message.get("headers", []))
                headers.append((b"x-request-id", request_id.encode("latin-1")))
                message = {**message, "headers": headers}
            await send(message)

        try:
            await self.asgi_app(scope, receive, send_wrapper)
        finally:
            duration_ms = int((time.perf_counter() - started) * 1000)
            logging.getLogger("app.access").info(
                "%s %s %s %sms",
                scope.get("method"),
                scope.get("path"),
                status_code,
                duration_ms,
            )
            request_id_var.reset(token)


app.add_middleware(RequestContextMiddleware)
