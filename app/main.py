"""FastAPI application entrypoint for the research-scout backend."""

from __future__ import annotations

from contextlib import asynccontextmanager

import structlog
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from starlette.middleware.base import BaseHTTPMiddleware

from app.api.router import router
from app.config import CORS_ORIGINS, settings
from app.pipelines import cron_scheduler

log = structlog.get_logger(__name__)


class ErrorEnvelopeMiddleware(BaseHTTPMiddleware):
    """Turn unhandled errors into JSON instead of a plain-text 500.

    A plain-text 500 from Starlette bypasses the CORS middleware, so the
    browser sees an opaque network error instead of the status code. Returning
    JSON keeps the failure readable for the admin dashboard.
    """

    async def dispatch(self, request: Request, call_next):
        try:
            return await call_next(request)
        except Exception as exc:  # noqa: BLE001 - last line of defence
            log.error(
                "unhandled_request_error",
                path=request.url.path,
                method=request.method,
                error=str(exc),
            )
            return JSONResponse(
                status_code=500,
                content={"detail": f"Unexpected server error: {exc}"},
            )


@asynccontextmanager
async def lifespan(_application: FastAPI):
    """Start and stop the daily research job around the app lifetime."""
    settings.validate_required()
    cron_scheduler.start_scheduler()
    log.info("application_started", env=settings.app_env)
    yield
    cron_scheduler.stop_scheduler()
    log.info("application_stopped")


def create_app() -> FastAPI:
    """Build the FastAPI application."""
    application = FastAPI(
        title="Toolpika Research Scout",
        version="2.1.0",
        lifespan=lifespan,
    )

    # Added first so it sits *inside* the CORS middleware below: Starlette
    # applies the last registered middleware outermost, which means CORS
    # headers are attached to every response, including error responses.
    application.add_middleware(ErrorEnvelopeMiddleware)
    application.add_middleware(
        CORSMiddleware,
        allow_origins=CORS_ORIGINS,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    application.include_router(router)
    return application


app = create_app()
