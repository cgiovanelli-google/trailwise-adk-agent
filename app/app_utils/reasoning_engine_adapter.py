"""Vertex AI Agent Runtime (Reasoning Engine) AdkApp adapter and FastAPI routes."""

from __future__ import annotations

import json
import os
from collections.abc import AsyncIterator, Callable
from typing import Any

from fastapi import APIRouter, FastAPI, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from google.auth.exceptions import GoogleAuthError
from vertexai.agent_engines import AdkApp

from app.agent import app as trailwise_adk_app
from app.app_utils.a2a import insert_routes_before_catchall
from app.app_utils.services import (
    build_artifact_service,
    build_memory_service,
    build_session_service,
    resolve_agent_engine_location,
)
from app.observability.logging import get_logger

logger = get_logger(__name__)

_SESSION_AND_MEMORY_METHOD_ALIASES: dict[str, str] = {
    "create_session": "async_create_session",
    "async_create_session": "async_create_session",
    "get_session": "async_get_session",
    "async_get_session": "async_get_session",
    "list_sessions": "async_list_sessions",
    "async_list_sessions": "async_list_sessions",
    "delete_session": "async_delete_session",
    "async_delete_session": "async_delete_session",
    "async_add_session_to_memory": "async_add_session_to_memory",
    "async_search_memory": "async_search_memory",
}
_DEFAULT_QUERY_METHODS: frozenset[str] = frozenset(
    {"query", "stream_query", "async_stream_query"}
)
_SUPPORTED_QUERY_CLASS_METHODS: frozenset[str] = frozenset(
    set(_SESSION_AND_MEMORY_METHOD_ALIASES) | set(_DEFAULT_QUERY_METHODS)
)
_SUPPORTED_STREAM_CLASS_METHODS: frozenset[str] = frozenset(
    {"stream_query", "async_stream_query", "streaming_agent_run_with_events"}
)


def _is_metadata_only_telemetry() -> bool:
    """Return True when privacy-first metadata-only telemetry mode is configured."""
    capture_spans = os.getenv("ADK_CAPTURE_MESSAGE_CONTENT_IN_SPANS", "").strip().lower()
    genai_capture = (
        os.getenv("OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT", "").strip().upper()
    )
    return capture_spans == "false" or genai_capture == "NO_CONTENT"


class _PrivacyPreservingAdkApp(AdkApp):
    """AdkApp wrapper preserving metadata-only span privacy and ADC-free local/CI startup."""

    def __init__(self, **kwargs: Any) -> None:
        try:
            super().__init__(**kwargs)
        except (GoogleAuthError, ValueError) as exc:
            if isinstance(exc, ValueError) and "Unable to find your project" not in str(exc):
                raise
            # Local and CI environments without GCP ADC or GOOGLE_CLOUD_PROJECT should still
            # initialize AdkApp cleanly for operations discovery and offline testing.
            self._tmpl_attrs: dict[str, Any] = {
                "project": os.getenv("GOOGLE_CLOUD_PROJECT") or None,
                "location": resolve_agent_engine_location(),
                "agent": kwargs.get("agent"),
                "app": kwargs.get("app"),
                "app_name": kwargs.get("app_name"),
                "plugins": kwargs.get("plugins"),
                "enable_tracing": kwargs.get("enable_tracing"),
                "session_service_builder": kwargs.get("session_service_builder"),
                "artifact_service_builder": kwargs.get("artifact_service_builder"),
                "memory_service_builder": kwargs.get("memory_service_builder"),
                "instrumentor_builder": kwargs.get("instrumentor_builder"),
                "express_mode_api_key": os.getenv("GOOGLE_API_KEY"),
            }

    def set_up(self) -> None:
        prev_capture = os.environ.get("ADK_CAPTURE_MESSAGE_CONTENT_IN_SPANS")
        metadata_only = _is_metadata_only_telemetry()
        super().set_up()
        if metadata_only:
            os.environ["ADK_CAPTURE_MESSAGE_CONTENT_IN_SPANS"] = (
                prev_capture if prev_capture is not None else "false"
            )


def build_adk_app(*, enable_tracing: bool | None = None) -> AdkApp:
    """Build a Vertex AI Agent Runtime AdkApp wired with TrailWise's shared services.

    Leaves ``enable_tracing`` unset (``None``) by default so ``AdkApp.set_up()``
    honors ``GOOGLE_CLOUD_AGENT_ENGINE_ENABLE_TELEMETRY`` without flipping
    ``ADK_CAPTURE_MESSAGE_CONTENT_IN_SPANS`` to ``"true"``.
    """
    resolved_tracing = enable_tracing
    if resolved_tracing is True and _is_metadata_only_telemetry():
        resolved_tracing = None
    return _PrivacyPreservingAdkApp(
        app=trailwise_adk_app,
        session_service_builder=build_session_service,
        artifact_service_builder=build_artifact_service,
        memory_service_builder=build_memory_service,
        enable_tracing=resolved_tracing,
    )


def _get_or_create_adk_app(
    fastapi_app: FastAPI,
    adk_app_builder: Callable[[], AdkApp],
) -> AdkApp:
    cached = getattr(fastapi_app.state, "reasoning_engine_adk_app", None)
    if cached is None:
        cached = adk_app_builder()
        fastapi_app.state.reasoning_engine_adk_app = cached
    return cached


def _extract_input_mapping(payload: dict[str, Any]) -> dict[str, Any]:
    raw_inner = payload.get("input")
    if isinstance(raw_inner, dict):
        return raw_inner
    return {k: v for k, v in payload.items() if k != "class_method"}


def _normalize_method_kwargs(raw_kwargs: dict[str, Any]) -> dict[str, Any]:
    normalized: dict[str, Any] = {}
    key_map = {
        "userId": "user_id",
        "sessionId": "session_id",
        "appName": "app_name",
    }
    for key, value in raw_kwargs.items():
        mapped_key = key_map.get(key, key)
        if mapped_key not in normalized:
            normalized[mapped_key] = value
    return normalized


def _extract_query_kwargs(payload: dict[str, Any]) -> dict[str, Any]:
    inner = _extract_input_mapping(payload)
    user_id = str(inner.get("user_id") or inner.get("userId") or "synthetic_user")
    message = inner.get("message") or inner.get("new_message") or inner.get("prompt") or ""
    kwargs: dict[str, Any] = {
        "user_id": user_id,
        "message": message,
    }
    session_id = inner.get("session_id") or inner.get("sessionId")
    if session_id:
        kwargs["session_id"] = str(session_id)
    return kwargs


def _serialize_event(event: Any) -> Any:
    if hasattr(event, "model_dump"):
        return event.model_dump(mode="json")
    if isinstance(event, dict):
        return {k: _serialize_event(v) for k, v in event.items()}
    if isinstance(event, list):
        return [_serialize_event(item) for item in event]
    return event


def attach_reasoning_engine_routes(
    fastapi_app: FastAPI,
    *,
    adk_app_builder: Callable[[], AdkApp] | None = None,
) -> FastAPI:
    """Attach Vertex AI Agent Runtime query and streamQuery routes idempotently."""
    if getattr(fastapi_app.state, "_trailwise_reasoning_engine_mounted", False):
        return fastapi_app

    resolved_builder = adk_app_builder if adk_app_builder is not None else build_adk_app
    router = APIRouter()

    @router.get("/v1/reasoning-engine/operations")
    async def list_reasoning_engine_operations() -> JSONResponse:
        engine = _get_or_create_adk_app(fastapi_app, resolved_builder)
        return JSONResponse(
            content={
                "app_name": trailwise_adk_app.name,
                "operations": engine.register_operations(),
            }
        )

    @router.post("/v1/query")
    @router.post("/:query")
    async def reasoning_engine_query(request: Request) -> JSONResponse:
        raw_payload = await request.json()
        payload = raw_payload if isinstance(raw_payload, dict) else {}
        raw_class_method = payload.get("class_method")
        class_method = (
            raw_class_method.strip()
            if isinstance(raw_class_method, str) and raw_class_method.strip()
            else None
        )

        if class_method is not None and class_method not in _SUPPORTED_QUERY_CLASS_METHODS:
            return JSONResponse(
                status_code=400,
                content={
                    "error": "unsupported_class_method",
                    "class_method": class_method,
                    "supported_class_methods": sorted(_SUPPORTED_QUERY_CLASS_METHODS),
                },
            )

        engine = _get_or_create_adk_app(fastapi_app, resolved_builder)

        if class_method is not None and class_method in _SESSION_AND_MEMORY_METHOD_ALIASES:
            target_method_name = _SESSION_AND_MEMORY_METHOD_ALIASES[class_method]
            method = getattr(engine, target_method_name)
            method_kwargs = _normalize_method_kwargs(_extract_input_mapping(payload))
            try:
                result = await method(**method_kwargs)
            except (TypeError, ValueError) as exc:
                return JSONResponse(
                    status_code=400,
                    content={
                        "error": "invalid_class_method_arguments",
                        "class_method": class_method,
                        "detail": str(exc),
                    },
                )
            return JSONResponse(content={"output": _serialize_event(result)})

        query_kwargs = _extract_query_kwargs(payload)
        events: list[Any] = []
        async for event in engine.async_stream_query(**query_kwargs):
            events.append(_serialize_event(event))
        return JSONResponse(content={"events": events})

    @router.post("/v1/streamQuery", response_model=None)
    @router.post("/:streamQuery", response_model=None)
    async def reasoning_engine_stream_query(
        request: Request,
    ) -> Response:
        raw_payload = await request.json()
        payload = raw_payload if isinstance(raw_payload, dict) else {}
        raw_class_method = payload.get("class_method")
        class_method = (
            raw_class_method.strip()
            if isinstance(raw_class_method, str) and raw_class_method.strip()
            else None
        )

        if class_method is not None and class_method not in _SUPPORTED_STREAM_CLASS_METHODS:
            return JSONResponse(
                status_code=400,
                content={
                    "error": "unsupported_class_method",
                    "class_method": class_method,
                    "supported_class_methods": sorted(_SUPPORTED_STREAM_CLASS_METHODS),
                },
            )

        engine = _get_or_create_adk_app(fastapi_app, resolved_builder)

        if class_method == "streaming_agent_run_with_events":
            inner_input = _extract_input_mapping(payload)
            request_json = json.dumps(inner_input)

            async def _raw_event_stream() -> AsyncIterator[str]:
                async for event in engine.streaming_agent_run_with_events(
                    request_json=request_json
                ):
                    yield json.dumps(_serialize_event(event)) + "\n"

            return StreamingResponse(_raw_event_stream(), media_type="application/x-ndjson")

        query_kwargs = _extract_query_kwargs(payload)

        async def _event_stream() -> AsyncIterator[str]:
            async for event in engine.async_stream_query(**query_kwargs):
                yield json.dumps(_serialize_event(event)) + "\n"

        return StreamingResponse(_event_stream(), media_type="application/x-ndjson")

    insert_routes_before_catchall(fastapi_app, list(router.routes))
    fastapi_app.state._trailwise_reasoning_engine_mounted = True
    logger.info(
        "reasoning_engine_routes_mounted",
        agent_name="trailwise_coordinator",
        app_name=trailwise_adk_app.name,
        status="success",
    )
    return fastapi_app


__all__ = [
    "attach_reasoning_engine_routes",
    "build_adk_app",
]
