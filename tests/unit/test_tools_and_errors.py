"""Unit tests for TrailWise function tools, pack weight math, KB search, and guided errors."""

from __future__ import annotations

import asyncio
import sqlite3
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from app.app_utils.services import create_permit_reservation
from app.schemas import (
    PackWeightInput,
    PermitCancellationInput,
    PermitReservationInput,
    ToolErrorResponse,
    TrailSearchInput,
)
from app.tools import (
    calculate_pack_weight_budget,
    cancel_backcountry_permit,
    offload_large_artifact_if_needed,
    reserve_backcountry_permit,
    search_trail_knowledge_base,
)


async def test_calculate_pack_weight_budget_math_and_warnings() -> None:
    """Verify deterministic base weight, food/water calculation, alpine bear canister, and dog rules."""
    # Summer lowland without dog: 11.5 base + (2 * 1.8 + 4.4) = 19.5 lbs
    summer = await calculate_pack_weight_budget(
        PackWeightInput(num_days=2, season="summer", alpine_zone=False, dog_companion=False)
    )
    assert summer["status"] == "success"
    assert summer["base_weight_lbs"] == 11.5
    assert summer["food_water_lbs"] == 8.0
    assert summer["total_estimated_lbs"] == 19.5
    assert summer["bear_canister_required"] is False
    assert summer["warnings"] == []

    # Shoulder alpine with dog: (14.5 + 4.5 + 1.2) = 20.2 base + (3 * (2.0 + 1.5) + 4.4) = 14.9
    alpine_dog = await calculate_pack_weight_budget(
        PackWeightInput(num_days=3, season="shoulder", alpine_zone=True, dog_companion=True)
    )
    assert alpine_dog["status"] == "success"
    assert alpine_dog["base_weight_lbs"] == 20.2
    assert alpine_dog["food_water_lbs"] == 14.9
    assert alpine_dog["total_estimated_lbs"] == 35.1
    assert alpine_dog["bear_canister_required"] is True
    assert any("bear canister" in w.lower() for w in alpine_dog["warnings"])
    assert any("dog" in w.lower() for w in alpine_dog["warnings"])
    assert any("35.0 lbs" in w for w in alpine_dog["warnings"])

    # Winter adds cold-weather sleep system warning
    winter = await calculate_pack_weight_budget(
        PackWeightInput(num_days=2, season="winter", alpine_zone=True, dog_companion=False)
    )
    assert any("10f" in w.lower() for w in winter["warnings"])


async def test_search_trail_knowledge_base_returns_grounded_snippets_and_guided_no_match(
    seeded_kb_db: Path,
) -> None:
    """KB search returns ranked sqlite_hybrid snippets and guided NO_KNOWLEDGE_MATCH when empty."""
    assert seeded_kb_db.exists()
    found = await search_trail_knowledge_base(
        TrailSearchInput(
            query="bear canister alpine zone",
            park_id="cedar_ridge_wilderness",
            category="all",
            top_k=3,
        )
    )
    assert found["status"] == "success"
    assert found["source_backend"] == "sqlite_hybrid"
    assert 1 <= len(found["results"]) <= 3
    assert all(len(item["excerpt"]) <= 600 for item in found["results"])

    no_match = await search_trail_knowledge_base(
        TrailSearchInput(
            query="zzzzxqwy nonexistentmarsbase",
            park_id="misty_pine_loop",
            category="campsites",
            top_k=3,
        )
    )
    err = ToolErrorResponse.model_validate(no_match)
    assert err.error_code == "NO_KNOWLEDGE_MATCH"
    assert err.retryable is True
    assert err.recovery_hint


async def test_reserve_permit_guided_errors_for_closed_trail_and_exhausted_quota(
    seeded_kb_db: Path,
) -> None:
    """Booking CR-103 returns TRAIL_CLOSED_SEASONAL; exhausted date returns PERMIT_QUOTA_EXHAUSTED."""
    assert seeded_kb_db.exists()

    closed_resp = await reserve_backcountry_permit(
        PermitReservationInput(
            trail_id="CR-103",
            start_date="2026-06-20",
            num_nights=2,
            party_size=2,
            permit_type="overnight_backcountry",
            estimated_fee_usd=75.0,
            restricted_zone=True,
            reservation_request_id="req-closed-cr103",
        )
    )
    closed_err = ToolErrorResponse.model_validate(closed_resp)
    assert closed_err.error_code == "TRAIL_CLOSED_SEASONAL"
    assert closed_err.retryable is False
    assert "CR-101" in closed_err.suggested_alternatives

    exhausted_resp = await reserve_backcountry_permit(
        PermitReservationInput(
            trail_id="CR-101",
            start_date="2026-07-04",
            num_nights=2,
            party_size=2,
            permit_type="overnight_backcountry",
            estimated_fee_usd=65.0,
            restricted_zone=True,
            reservation_request_id="req-exhausted-0704",
        )
    )
    exhausted_err = ToolErrorResponse.model_validate(exhausted_resp)
    assert exhausted_err.error_code == "PERMIT_QUOTA_EXHAUSTED"
    assert exhausted_err.retryable is False
    assert exhausted_err.recovery_hint


async def test_reserve_idempotency_state_update_and_cancellation(
    seeded_kb_db: Path,
) -> None:
    """Reserving updates session state, replays idempotently, and supports cancellation."""
    assert seeded_kb_db.exists()
    fake_ctx = SimpleNamespace(state={"pending_permit_request_id": "req-idem-unit-01"})

    req = PermitReservationInput(
        trail_id="MP-201",
        start_date="2026-06-20",
        num_nights=0,
        party_size=2,
        permit_type="day_use",
        estimated_fee_usd=15.0,
        restricted_zone=False,
        reservation_request_id="req-idem-unit-01",
    )
    first = await reserve_backcountry_permit(req, tool_context=fake_ctx)
    assert first["status"] == "success"
    assert first["idempotent_replay"] is False
    assert first["confirmation_code"].startswith("MP-SYN-")
    assert fake_ctx.state["pending_permit_request_id"] == ""
    assert fake_ctx.state["user:last_visited_park"] == "misty_pine_loop"

    replay = await reserve_backcountry_permit(req, tool_context=fake_ctx)
    assert replay["status"] == "success"
    assert replay["idempotent_replay"] is True
    assert replay["confirmation_code"] == first["confirmation_code"]

    cancelled = await cancel_backcountry_permit(
        PermitCancellationInput(
            confirmation_code=first["confirmation_code"],
            reason="Synthetic itinerary rescheduled",
        )
    )
    assert cancelled["status"] == "success"
    assert cancelled["confirmation_code"] == first["confirmation_code"]
    assert cancelled["refund_eligible"] is True


async def test_offload_large_artifact_if_needed() -> None:
    """Payloads > 4 KB offload via tool_context.save_artifact; small payloads return None."""
    fake_ctx = SimpleNamespace(save_artifact=AsyncMock(return_value=1))
    small_handle = await offload_large_artifact_if_needed(
        filename="small.json",
        payload={"ok": True},
        tool_context=fake_ctx,
    )
    assert small_handle is None
    fake_ctx.save_artifact.assert_not_called()

    large_handle = await offload_large_artifact_if_needed(
        filename="trip_packet.json",
        payload={"blob": "a" * 5000},
        tool_context=fake_ctx,
    )
    assert large_handle == "trip_packet.json@v1"
    fake_ctx.save_artifact.assert_awaited_once()


async def test_reserve_permit_rejects_unconfirmed_hitl_bypass_with_zero_db_writes(
    seeded_kb_db: Path,
) -> None:
    """Finding #10 regression: reserve_backcountry_permit enforces authoritative HITL confirmation."""
    bypass_req = PermitReservationInput(
        trail_id="CR-101",
        start_date="2026-06-20",
        num_nights=0,
        party_size=2,
        permit_type="day_use",
        estimated_fee_usd=10.0,
        restricted_zone=False,
        reservation_request_id="req-bypass-cr101-01",
    )

    unconfirmed_ctx = SimpleNamespace(state={}, tool_confirmation=None)
    rejected = await reserve_backcountry_permit(bypass_req, tool_context=unconfirmed_ctx)
    err = ToolErrorResponse.model_validate(rejected)
    assert err.error_code == "HITL_CONFIRMATION_REQUIRED"
    assert err.retryable is False

    declined_ctx = SimpleNamespace(
        state={},
        tool_confirmation=SimpleNamespace(confirmed=False),
    )
    declined = await reserve_backcountry_permit(bypass_req, tool_context=declined_ctx)
    assert ToolErrorResponse.model_validate(declined).error_code == "HITL_CONFIRMATION_REQUIRED"

    conn = sqlite3.connect(seeded_kb_db)
    try:
        count = conn.execute(
            "SELECT COUNT(*) FROM permits WHERE reservation_request_id = ?",
            ("req-bypass-cr101-01",),
        ).fetchone()[0]
        assert count == 0
    finally:
        conn.close()

    confirmed_ctx = SimpleNamespace(
        state={"pending_permit_request_id": "req-bypass-cr101-01"},
        tool_confirmation=SimpleNamespace(confirmed=True),
    )
    approved = await reserve_backcountry_permit(bypass_req, tool_context=confirmed_ctx)
    assert approved["status"] == "success"
    assert approved["total_fee_usd"] == 65.0


async def test_search_trail_knowledge_base_offloads_large_payload_to_artifact_service(
    seeded_kb_db: Path,
) -> None:
    """Finding #16 regression: >4 KB KB search response offloads full JSON and returns handle."""
    assert seeded_kb_db.exists()
    fake_ctx = SimpleNamespace(save_artifact=AsyncMock(return_value=1))
    result = await search_trail_knowledge_base(
        TrailSearchInput(
            query="bear canister campsite trail permit dog leave no trace alpine water",
            category="all",
            top_k=10,
        ),
        tool_context=fake_ctx,
    )
    assert result["status"] == "success"
    assert result["artifact_handle"] is not None
    assert result["artifact_handle"].endswith("@v1")
    assert len(result["results"]) <= 3
    assert all(len(snippet["excerpt"]) <= 200 for snippet in result["results"])
    fake_ctx.save_artifact.assert_awaited_once()


async def test_concurrent_final_slot_reservations_prevent_overbooking(
    seeded_kb_db: Path,
) -> None:
    """Finding #9 regression: atomic BEGIN IMMEDIATE prevents two bookings taking the last slot."""
    conn = sqlite3.connect(seeded_kb_db)
    try:
        with conn:
            conn.execute(
                """
                UPDATE permit_quotas
                SET remaining_slots = 1
                WHERE trail_id = 'GT-302' AND start_date = '2026-06-20'
                """
            )
    finally:
        conn.close()

    req_a = PermitReservationInput(
        trail_id="GT-302",
        start_date="2026-06-20",
        num_nights=2,
        party_size=2,
        permit_type="overnight_backcountry",
        estimated_fee_usd=75.0,
        restricted_zone=True,
        reservation_request_id="req-race-gt302-a1",
    )
    req_b = PermitReservationInput(
        trail_id="GT-302",
        start_date="2026-06-20",
        num_nights=2,
        party_size=2,
        permit_type="overnight_backcountry",
        estimated_fee_usd=75.0,
        restricted_zone=True,
        reservation_request_id="req-race-gt302-b2",
    )

    (res_a, _), (res_b, _) = await asyncio.gather(
        create_permit_reservation(req_a, db_path=seeded_kb_db),
        create_permit_reservation(req_b, db_path=seeded_kb_db),
    )
    statuses = sorted([res_a.status, res_b.status])
    assert statuses == ["error", "success"]
    error_res = res_a if res_a.status == "error" else res_b
    assert isinstance(error_res, ToolErrorResponse)
    assert error_res.error_code == "PERMIT_QUOTA_EXHAUSTED"
