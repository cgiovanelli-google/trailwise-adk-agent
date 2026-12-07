"""Structured JSON logging and OpenTelemetry tracing helpers for TrailWise."""

from app.observability.logging import (
    configure_structured_logging,
    get_logger,
    inject_otel_trace_context,
    normalize_severity,
    pii_redaction_processor,
)
from app.observability.tracing import (
    build_mcp_trace_headers,
    get_tracer,
    set_trailwise_span_attributes,
)

__all__ = [
    "build_mcp_trace_headers",
    "configure_structured_logging",
    "get_logger",
    "get_tracer",
    "inject_otel_trace_context",
    "normalize_severity",
    "pii_redaction_processor",
    "set_trailwise_span_attributes",
]
