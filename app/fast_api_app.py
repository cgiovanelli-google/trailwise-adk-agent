"""FastAPI serving entry point wiring ADK telemetry, A2A lifespan, and Agent Runtime."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from google.adk.cli.fast_api import get_fast_api_app

from app.agent import drain_background_memory_tasks
from app.app_utils.a2a import attach_a2a_routes
from app.app_utils.reasoning_engine_adapter import attach_reasoning_engine_routes
from app.config import DATA_DIR, PROJECT_ROOT, TrailWiseSettings, settings
from app.observability.logging import configure_structured_logging


@asynccontextmanager
async def lifespan(fastapi_app: FastAPI) -> AsyncIterator[None]:
    """Mount A2A discovery/RPC routes once on startup and drain async memory on shutdown."""
    await attach_a2a_routes(fastapi_app, app_name="app")
    try:
        yield
    finally:
        await drain_background_memory_tasks()


def _uses_local_sqlite(uri: str | None) -> bool:
    return bool(uri and uri.startswith("sqlite"))


def create_fast_api_app(runtime_settings: TrailWiseSettings | None = None) -> FastAPI:
    """Create the TrailWise FastAPI application from explicit or environment settings.

    In non-local or Agent Runtime environments, ``session_service_uri`` and
    ``memory_service_uri`` default to ``None`` so ADK auto-configures managed
    ``VertexAiSessionService`` / ``VertexAiMemoryBankService`` instead of local
    SQLite files, and ``web`` defaults to ``False`` so dev UI routes are disabled.
    """
    active = runtime_settings if runtime_settings is not None else settings
    configure_structured_logging(active.log_level)
    if (
        active.app_env == "local"
        or _uses_local_sqlite(active.session_service_uri)
        or _uses_local_sqlite(active.memory_service_uri)
    ):
        DATA_DIR.mkdir(parents=True, exist_ok=True)

    fastapi_app: FastAPI = get_fast_api_app(
        agents_dir=str(PROJECT_ROOT),
        session_service_uri=active.session_service_uri,
        memory_service_uri=active.memory_service_uri,
        artifact_service_uri=active.artifact_service_uri,
        otel_to_cloud=active.otel_to_cloud,
        web=active.enable_adk_web,
        lifespan=lifespan,
    )
    attach_reasoning_engine_routes(fastapi_app)
    return fastapi_app


app: FastAPI = create_fast_api_app(settings)

__all__ = [
    "app",
    "create_fast_api_app",
    "lifespan",
]
