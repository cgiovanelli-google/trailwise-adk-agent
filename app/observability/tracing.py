"""OpenTelemetry span attribute and W3C traceparent propagation helpers."""

from __future__ import annotations

from typing import Any

from opentelemetry import propagate, trace
from opentelemetry.trace import Span, Tracer


def get_tracer(name: str = "trailwise-adk-agent") -> Tracer:
    """Return an OpenTelemetry tracer scoped to TrailWise."""
    return trace.get_tracer(name)


def set_trailwise_span_attributes(
    span: Span | None,
    *,
    agent_name: str | None = None,
    intent_route: str | None = None,
    revision_count: int | None = None,
    hitl_paused: bool | None = None,
    hitl_confirmed: bool | None = None,
    pii_redacted_count: int | None = None,
    intent_id: str | None = None,
) -> None:
    """Attach canonical GenAI and TrailWise attributes onto an active recording span."""
    if span is None or not span.is_recording():
        return
    mapping: dict[str, Any] = {
        "gen_ai.agent.name": agent_name,
        "trailwise.intent_route": intent_route,
        "trailwise.revision_count": revision_count,
        "trailwise.hitl_paused": hitl_paused,
        "trailwise.hitl_confirmed": hitl_confirmed,
        "trailwise.pii_redacted_count": pii_redacted_count,
        "trailwise.intent_id": intent_id,
    }
    for key, value in mapping.items():
        if value is not None:
            span.set_attribute(key, value)


def build_mcp_trace_headers(
    base_headers: dict[str, str] | None = None,
) -> dict[str, str]:
    """Propagate W3C traceparent and tracestate headers into outbound MCP HTTP calls."""
    headers = dict(base_headers or {})
    propagate.inject(headers)
    return headers
