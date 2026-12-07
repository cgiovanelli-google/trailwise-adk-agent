"""Unit tests for PIIRedactor local scrubbing, Cloud DLP fail-closed fallback, and log processor."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

from app.observability.logging import get_logger
from app.security.pii_redactor import _SYSTEM_OBSERVABILITY_KEYS, PIIRedactor


def test_local_redactor_scrubs_email_phone_credentials_and_synthetic_ids() -> None:
    """Local regex redactor scrubs synthetic emails, phones, SSNs, cards, keys, and hiker IDs."""
    redactor = PIIRedactor(mode="local")
    raw = (
        "Emergency contact Maya at 555-014-8821 or +1-555-019-2200, "
        "email alex.rivera@example.com, id HIKER-884210, "
        "ssn 123-45-6789, card 4111-1111-1111-1111, api_key=synthetic_key_value."
    )
    scrubbed, count = redactor.redact_text(raw)

    assert count >= 6
    assert "alex.rivera@example.com" not in scrubbed
    assert "555-014-8821" not in scrubbed
    assert "555-019-2200" not in scrubbed
    assert "HIKER-884210" not in scrubbed
    assert "123-45-6789" not in scrubbed
    assert "4111-1111-1111-1111" not in scrubbed
    assert "synthetic_key_value" not in scrubbed
    assert "[REDACTED_EMAIL]" in scrubbed
    assert "[REDACTED_PHONE]" in scrubbed
    assert "[REDACTED_ID]" in scrubbed
    assert "[REDACTED_CREDENTIAL]" in scrubbed


def test_local_redactor_preserves_synthetic_trail_and_confirmation_codes() -> None:
    """Domain identifiers like CR-101 and CR-SYN-4092 must not be corrupted as PII."""
    redactor = PIIRedactor(mode="local")
    text = "Trail CR-101 Alpine Loop confirmed under code CR-SYN-4092 for 2026-06-20 ($65.00)."
    scrubbed, count = redactor.redact_text(text)

    assert count == 0
    assert scrubbed == text


def test_redactor_skips_system_observability_keys_in_nested_mappings() -> None:
    """Immutable observability correlation fields must never be redacted or counted."""
    redactor = PIIRedactor(mode="local")
    payload: dict[str, Any] = {
        "timestamp": "2026-05-15T18:42:10.112Z",
        "trace_id": "4bf92f3577b34da6a3ce929d0e0e4736",
        "span_id": "00f067aa0ba902b7",
        "session_id": "sess_alex_synthetic_004",
        "invocation_id": "inv_9c41f2d8",
        "intent_id": "d47f3a12-7e99-4a12-8b3d-22c79a8f1044",
        "function_call_id": "fc_8812",
        "status": "success",
        "nested": {
            "contact": "Reach Maya at 555-014-8821",
            "recipients": ["alex.rivera@example.com"],
            "tuple_data": ("HIKER-123456", 42),
        },
    }
    cleaned, count = redactor.redact_mapping(payload, skip_keys=_SYSTEM_OBSERVABILITY_KEYS)

    assert count == 3
    for key in (
        "timestamp",
        "trace_id",
        "span_id",
        "session_id",
        "invocation_id",
        "intent_id",
        "function_call_id",
        "status",
    ):
        assert cleaned[key] == payload[key]
    assert cleaned["nested"]["contact"] == "Reach Maya at [REDACTED_PHONE]"
    assert cleaned["nested"]["recipients"] == ["[REDACTED_EMAIL]"]
    assert cleaned["nested"]["tuple_data"] == ("[REDACTED_ID]", 42)


def test_cloud_dlp_mode_success_and_secondary_local_pass() -> None:
    """Cloud DLP deidentify_content runs first and local pass catches synthetic custom IDs."""
    fake_dlp = MagicMock()
    fake_dlp.deidentify_content.return_value = SimpleNamespace(
        item=SimpleNamespace(value="Email [EMAIL_ADDRESS] and hiker HIKER-991122")
    )
    redactor = PIIRedactor(
        mode="cloud_dlp",
        project_id="synthetic-project-id",
        dlp_client=fake_dlp,
    )
    scrubbed, count = redactor.redact_text(
        "Email alex.rivera@example.com and hiker HIKER-991122"
    )

    fake_dlp.deidentify_content.assert_called_once()
    assert "[EMAIL_ADDRESS]" in scrubbed
    assert "[REDACTED_ID]" in scrubbed
    assert "HIKER-991122" not in scrubbed
    assert count >= 2


def test_cloud_dlp_mode_fails_closed_to_local_regex_on_timeout_or_error() -> None:
    """If Cloud DLP raises a timeout or RPC error, PIIRedactor fails closed via local regex."""
    failing_dlp = MagicMock()
    failing_dlp.deidentify_content.side_effect = TimeoutError("DLP RPC timed out")
    redactor = PIIRedactor(
        mode="cloud_dlp",
        project_id="synthetic-project-id",
        dlp_client=failing_dlp,
    )
    scrubbed, count = redactor.redact_text(
        "Contact Maya at 555-014-8821 or alex.rivera@example.com"
    )

    failing_dlp.deidentify_content.assert_called_once()
    assert count == 2
    assert "555-014-8821" not in scrubbed
    assert "alex.rivera@example.com" not in scrubbed
    assert "[REDACTED_PHONE]" in scrubbed
    assert "[REDACTED_EMAIL]" in scrubbed


def test_structured_logging_pipeline_redacts_pii_and_preserves_schema(
    captured_json_logs: Any,
) -> None:
    """Layer 2 structlog processor emits JSON with scrubbed payload and correlation fields."""
    log = get_logger("tests.unit.test_pii_redactor")
    log.info(
        "user_message_sanitized",
        agent_name="trailwise_coordinator",
        session_id="sess_syn_001",
        invocation_id="inv_syn_001",
        status="success",
        detail="Emergency contact alex.rivera@example.com / 555-014-8821",
    )

    records = captured_json_logs()
    assert len(records) == 1
    record = records[0]
    assert record["event"] == "user_message_sanitized"
    assert record["severity"] == "INFO"
    assert record["session_id"] == "sess_syn_001"
    assert record["trace_id"] == "no_active_trace"
    assert record["pii_redacted_count"] == 2
    assert "alex.rivera@example.com" not in record["detail"]
    assert "555-014-8821" not in record["detail"]
    assert "[REDACTED_EMAIL]" in record["detail"]
    assert "[REDACTED_PHONE]" in record["detail"]


async def test_redact_text_async_offloads_cloud_dlp_and_scrubs_locally() -> None:
    """Finding #14 regression: redact_text_async scrubs cleanly in local and Cloud DLP modes."""
    local_redactor = PIIRedactor(mode="local")
    scrubbed_local, hits_local = await local_redactor.redact_text_async(
        "Email alex.rivera@example.com at 555-014-8821"
    )
    assert hits_local == 2
    assert "[REDACTED_EMAIL]" in scrubbed_local
    assert "[REDACTED_PHONE]" in scrubbed_local

    fake_dlp = MagicMock()
    fake_dlp.deidentify_content.return_value = SimpleNamespace(
        item=SimpleNamespace(value="Email [EMAIL_ADDRESS] at [PHONE_NUMBER]")
    )
    dlp_redactor = PIIRedactor(
        mode="cloud_dlp",
        project_id="synthetic-project-id",
        dlp_client=fake_dlp,
    )
    scrubbed_dlp, hits_dlp = await dlp_redactor.redact_text_async(
        "Email alex.rivera@example.com at 555-014-8821"
    )
    fake_dlp.deidentify_content.assert_called_once()
    assert hits_dlp >= 1
    assert "alex.rivera@example.com" not in scrubbed_dlp
