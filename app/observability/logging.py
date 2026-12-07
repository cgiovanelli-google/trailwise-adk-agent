"""Centralized structlog JSON logging pipeline with OTel correlation and PII redaction."""

from __future__ import annotations

import logging
import os
import sys
from collections.abc import MutableMapping
from typing import Any, TextIO

import structlog
from opentelemetry import trace

from app.security.pii_redactor import _SYSTEM_OBSERVABILITY_KEYS, get_pii_redactor

_SEVERITY_MAP = {
    "debug": "DEBUG",
    "info": "INFO",
    "warning": "WARNING",
    "error": "ERROR",
    "critical": "CRITICAL",
}


def normalize_severity(
    _: Any, method_name: str, event_dict: MutableMapping[str, Any]
) -> MutableMapping[str, Any]:
    """Map Python logging levels to Cloud Logging severity strings."""
    event_dict["severity"] = _SEVERITY_MAP.get(method_name.lower(), "INFO")
    return event_dict


def inject_otel_trace_context(
    _: Any, __: str, event_dict: MutableMapping[str, Any]
) -> MutableMapping[str, Any]:
    """Inject active OpenTelemetry trace_id, span_id, and Cloud Logging correlation keys."""
    span = trace.get_current_span()
    span_ctx = span.get_span_context() if span else None
    if span_ctx and span_ctx.is_valid:
        trace_id = f"{span_ctx.trace_id:032x}"
        span_id = f"{span_ctx.span_id:016x}"
        project_id = os.getenv("GOOGLE_CLOUD_PROJECT")
        if project_id:
            event_dict.setdefault(
                "logging.googleapis.com/trace",
                f"projects/{project_id}/traces/{trace_id}",
            )
        event_dict.setdefault("logging.googleapis.com/spanId", span_id)
    else:
        trace_id = "no_active_trace"
        span_id = "no_active_span"
    event_dict.setdefault("trace_id", trace_id)
    event_dict.setdefault("span_id", span_id)
    return event_dict


def pii_redaction_processor(
    _: Any, __: str, event_dict: MutableMapping[str, Any]
) -> MutableMapping[str, Any]:
    """Recursively scrub PII from log payloads while skipping system correlation keys."""
    redactor = get_pii_redactor()
    sanitized, redacted_count = redactor.redact_mapping(
        event_dict, skip_keys=_SYSTEM_OBSERVABILITY_KEYS
    )
    if redacted_count > 0:
        sanitized["pii_redacted_count"] = redacted_count
    return sanitized


def configure_structured_logging(
    log_level: str = "INFO",
    stream: TextIO | None = None,
) -> None:
    """Configure structlog to emit single-line PII-redacted JSON records."""
    target_stream = stream if stream is not None else sys.stdout
    level = getattr(logging, log_level.upper(), logging.INFO)
    logging.basicConfig(
        format="%(message)s",
        stream=target_stream,
        level=level,
    )
    structlog.configure(
        processors=[
            structlog.contextvars.merge_contextvars,
            structlog.processors.TimeStamper(fmt="iso", utc=True),
            normalize_severity,
            inject_otel_trace_context,
            pii_redaction_processor,
            structlog.processors.format_exc_info,
            structlog.processors.JSONRenderer(),
        ],
        wrapper_class=structlog.make_filtering_bound_logger(level),
        logger_factory=structlog.PrintLoggerFactory(file=target_stream),
        cache_logger_on_first_use=False,
    )


def get_logger(name: str) -> Any:
    """Return a lazy structlog logger proxy bound with its module name."""
    return structlog.get_logger(logger_name=name)


if not structlog.is_configured():
    configure_structured_logging(os.getenv("LOG_LEVEL", "INFO"))
