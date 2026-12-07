"""Unit tests for HITL permit approval predicate boundaries and FunctionTool gates."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from app.schemas import PermitReservationInput
from app.tools import (
    cancel_backcountry_permit_tool,
    requires_permit_approval,
    reserve_backcountry_permit_tool,
)


def _reservation(**overrides: object) -> dict[str, object]:
    base: dict[str, object] = {
        "trail_id": "MP-201",
        "start_date": "2026-06-20",
        "num_nights": 0,
        "party_size": 2,
        "permit_type": "day_use",
        "estimated_fee_usd": 15.0,
        "restricted_zone": False,
        "reservation_request_id": "req-syn-boundary-01",
    }
    base.update(overrides)
    return base


@pytest.mark.parametrize(
    ("overrides", "expected"),
    [
        # Low-stakes $15 day pass auto-approves
        ({"estimated_fee_usd": 15.0, "permit_type": "day_use", "restricted_zone": False}, False),
        # Exact sub-threshold $49.99 non-restricted day pass auto-approves
        ({"estimated_fee_usd": 49.99, "permit_type": "day_use", "restricted_zone": False}, False),
        # Exact $50.00 threshold pauses for human confirmation
        ({"estimated_fee_usd": 50.00, "permit_type": "day_use", "restricted_zone": False}, True),
        # Above threshold fee pauses
        ({"estimated_fee_usd": 65.00, "permit_type": "day_use", "restricted_zone": False}, True),
        # Any overnight_backcountry permit pauses even below $50
        (
            {
                "trail_id": "MP-202",
                "num_nights": 1,
                "estimated_fee_usd": 40.0,
                "permit_type": "overnight_backcountry",
                "restricted_zone": False,
            },
            True,
        ),
        # Zero-fee overnight permit still pauses
        (
            {
                "trail_id": "CR-102",
                "num_nights": 1,
                "estimated_fee_usd": 0.0,
                "permit_type": "overnight_backcountry",
                "restricted_zone": False,
            },
            True,
        ),
        # Restricted alpine zone pauses even for low-cost day pass ($20 GT-301)
        (
            {
                "trail_id": "GT-301",
                "num_nights": 0,
                "estimated_fee_usd": 20.0,
                "permit_type": "day_use",
                "restricted_zone": True,
            },
            True,
        ),
    ],
)
def test_requires_permit_approval_boundary_matrix(
    overrides: dict[str, object], expected: bool
) -> None:
    """Verify every threshold, permit_type, and restricted_zone boundary for HITL gating."""
    payload_dict = _reservation(**overrides)
    assert requires_permit_approval(payload_dict) is expected

    payload_model = PermitReservationInput.model_validate(payload_dict)
    assert requires_permit_approval(payload_model) is expected


def test_requires_permit_approval_persists_pending_request_id_in_session_state() -> None:
    """Predicate seeds unprefixed session-scoped pending_permit_request_id before pause."""
    fake_ctx = SimpleNamespace(state={})
    approved_needed = requires_permit_approval(
        _reservation(
            trail_id="CR-101",
            num_nights=2,
            permit_type="overnight_backcountry",
            estimated_fee_usd=65.0,
            restricted_zone=True,
            reservation_request_id="req-syn-persist-99",
        ),
        tool_context=fake_ctx,
    )
    assert approved_needed is True
    assert fake_ctx.state["pending_permit_request_id"] == "req-syn-persist-99"


def test_function_tool_confirmation_wiring() -> None:
    """Reserve tool uses callable predicate; cancel tool always requires confirmation."""
    assert reserve_backcountry_permit_tool._require_confirmation is requires_permit_approval
    assert cancel_backcountry_permit_tool._require_confirmation is True


def test_requires_permit_approval_blocks_understated_model_arguments(
    seeded_kb_db: Path,
) -> None:
    """Finding #10 regression: understated fee/type/restricted flags cannot bypass HITL."""
    assert seeded_kb_db.exists()

    # CR-101 is $65 restricted alpine in SQLite even if model passes day_use/$10/unrestricted.
    assert (
        requires_permit_approval(
            _reservation(
                trail_id="CR-101",
                permit_type="day_use",
                estimated_fee_usd=10.0,
                restricted_zone=False,
            )
        )
        is True
    )

    # GT-301 ($20 restricted alpine) and GT-302 ($75 restricted alpine) must pause.
    assert (
        requires_permit_approval(
            _reservation(
                trail_id="GT-301",
                permit_type="day_use",
                estimated_fee_usd=10.0,
                restricted_zone=False,
            )
        )
        is True
    )
    assert (
        requires_permit_approval(
            _reservation(
                trail_id="GT-302",
                permit_type="day_use",
                estimated_fee_usd=10.0,
                restricted_zone=False,
            )
        )
        is True
    )

    # Closed trail CR-103 and unknown trail CR-999 fail closed (True).
    assert (
        requires_permit_approval(
            _reservation(
                trail_id="CR-103",
                permit_type="day_use",
                estimated_fee_usd=0.0,
                restricted_zone=False,
            )
        )
        is True
    )
    assert (
        requires_permit_approval(
            _reservation(
                trail_id="CR-999",
                permit_type="day_use",
                estimated_fee_usd=15.0,
                restricted_zone=False,
            )
        )
        is True
    )

    # Legitimate low-stakes open non-restricted MP-201 ($15 day pass) still auto-approves.
    assert (
        requires_permit_approval(
            _reservation(
                trail_id="MP-201",
                permit_type="day_use",
                estimated_fee_usd=15.0,
                restricted_zone=False,
            )
        )
        is False
    )
