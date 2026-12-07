"""Dual-mode active PII redactor (Cloud DLP with fail-closed local fallback)."""

from __future__ import annotations

import asyncio
import logging
import os
import re
from collections.abc import Mapping
from functools import lru_cache
from typing import Any

# Use stdlib logger inside the redactor to avoid recursive structlog calls.
_stdlib_logger = logging.getLogger(__name__)

# Immutable observability correlation fields that must never be redacted or counted as PII.
_SYSTEM_OBSERVABILITY_KEYS: frozenset[str] = frozenset({
    "timestamp",
    "severity",
    "event",
    "agent_name",
    "session_id",
    "invocation_id",
    "trace_id",
    "span_id",
    "intent_id",
    "function_call_id",
    "status",
    "logging.googleapis.com/trace",
    "logging.googleapis.com/spanId",
    "logger_name",
})

_LOCAL_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (
        re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b"),
        "[REDACTED_EMAIL]",
    ),
    (
        re.compile(
            r"(?<![A-Za-z0-9_])(?:\+1[-.\s])?(?:\(\d{3}\)[-.\s]?\d{3}[-.\s]\d{4}|\d{3}[-.\s]\d{3}[-.\s]\d{4})(?![A-Za-z0-9_])"
        ),
        "[REDACTED_PHONE]",
    ),
    (
        re.compile(r"(?<![A-Za-z0-9_])\d{3}-\d{2}-\d{4}(?![A-Za-z0-9_])"),
        "[REDACTED_CREDENTIAL]",
    ),
    (
        re.compile(r"(?<![A-Za-z0-9_])(?:\d{4}[ -]){3}\d{4}(?![A-Za-z0-9_])"),
        "[REDACTED_CREDENTIAL]",
    ),
    (
        re.compile(r"(?i)\b(?:api[_-]?key|token|secret|password)\s*[:=]\s*[^\s,;\"']+"),
        "[REDACTED_CREDENTIAL]",
    ),
    (
        re.compile(r"(?<![A-Za-z0-9_])(?:HIKER|DL)-[A-Z0-9]{6,10}(?![A-Za-z0-9_])"),
        "[REDACTED_ID]",
    ),
]

_DLP_INFO_TYPES = [
    "EMAIL_ADDRESS",
    "PHONE_NUMBER",
    "STREET_ADDRESS",
    "CREDIT_CARD_NUMBER",
    "US_SOCIAL_SECURITY_NUMBER",
]


class PIIRedactor:
    """Dual-mode active PII redactor (Cloud DLP with fail-closed local fallback)."""

    def __init__(
        self,
        mode: str = "local",
        project_id: str | None = None,
        dlp_client: Any | None = None,
    ) -> None:
        self.mode = mode.lower()
        self.project_id = project_id
        self._dlp_client: Any = dlp_client
        if self.mode == "cloud_dlp" and self.project_id and self._dlp_client is None:
            try:
                from google.cloud import dlp_v2

                self._dlp_client = dlp_v2.DlpServiceClient()
            except Exception as exc:
                _stdlib_logger.warning(
                    "dlp_fallback_triggered: client_init_failed (%s)", type(exc).__name__
                )
                self._dlp_client = None

    def _redact_local(self, text: str) -> tuple[str, int]:
        count = 0
        scrubbed = text
        for pattern, replacement in _LOCAL_PATTERNS:
            scrubbed, hits = pattern.subn(replacement, scrubbed)
            count += hits
        return scrubbed, count

    def redact_text(self, text: str) -> tuple[str, int]:
        """Scrub PII from a string and return `(redacted_text, redaction_count)`."""
        if not text:
            return text, 0
        if self.mode == "cloud_dlp" and self._dlp_client and self.project_id:
            try:
                response = self._dlp_client.deidentify_content(
                    request={
                        "parent": f"projects/{self.project_id}/locations/global",
                        "inspect_config": {
                            "info_types": [{"name": t} for t in _DLP_INFO_TYPES],
                        },
                        "deidentify_config": {
                            "info_type_transformations": {
                                "transformations": [
                                    {
                                        "primitive_transformation": {
                                            "replace_with_info_type_config": {}
                                        }
                                    }
                                ]
                            }
                        },
                        "item": {"value": text},
                    },
                    timeout=3.0,
                )
                dlp_text = response.item.value
                # Apply local pass after DLP to catch synthetic custom IDs and credentials.
                final_text, local_hits = self._redact_local(dlp_text)
                changed = (1 if dlp_text != text else 0) + local_hits
                return final_text, changed
            except Exception as exc:
                # Fail closed: never allow raw text through if Cloud DLP is unreachable.
                _stdlib_logger.warning(
                    "dlp_fallback_triggered: deidentify_failed (%s)", type(exc).__name__
                )
                return self._redact_local(text)
        return self._redact_local(text)

    async def redact_text_async(self, text: str) -> tuple[str, int]:
        """Async-safe wrapper offloading blocking Cloud DLP RPCs via `asyncio.to_thread`."""
        if not text:
            return text, 0
        if self.mode == "cloud_dlp" and self._dlp_client and self.project_id:
            return await asyncio.to_thread(self.redact_text, text)
        return self._redact_local(text)

    def redact_value(
        self,
        value: Any,
        *,
        skip_keys: frozenset[str] = _SYSTEM_OBSERVABILITY_KEYS,
    ) -> tuple[Any, int]:
        """Recursively scrub strings inside nested mappings, lists, and tuples."""
        if isinstance(value, str):
            return self.redact_text(value)
        if isinstance(value, dict):
            return self.redact_mapping(value, skip_keys=skip_keys)
        if isinstance(value, list):
            total = 0
            out: list[Any] = []
            for item in value:
                cleaned, hits = self.redact_value(item, skip_keys=skip_keys)
                out.append(cleaned)
                total += hits
            return out, total
        if isinstance(value, tuple):
            total = 0
            items: list[Any] = []
            for item in value:
                cleaned, hits = self.redact_value(item, skip_keys=skip_keys)
                items.append(cleaned)
                total += hits
            return tuple(items), total
        return value, 0

    def redact_mapping(
        self,
        data: Mapping[str, Any],
        *,
        skip_keys: frozenset[str] = _SYSTEM_OBSERVABILITY_KEYS,
    ) -> tuple[dict[str, Any], int]:
        """Scrub a dictionary while preserving immutable system observability keys."""
        total = 0
        cleaned: dict[str, Any] = {}
        for key, value in data.items():
            if key in skip_keys:
                cleaned[key] = value
                continue
            redacted_val, hits = self.redact_value(value, skip_keys=skip_keys)
            cleaned[key] = redacted_val
            total += hits
        return cleaned, total


@lru_cache(maxsize=1)
def get_pii_redactor() -> PIIRedactor:
    """Return a cached PIIRedactor configured from environment variables."""
    return PIIRedactor(
        mode=os.getenv("PII_REDACTOR_MODE", "local"),
        project_id=os.getenv("GOOGLE_CLOUD_PROJECT"),
    )
