"""Unit tests verifying strict Pydantic v2 contracts across TrailWise schemas."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from app.schemas import (
    ApprovedTripPackage,
    DraftTripItinerary,
    GearSafetyBrief,
    ItineraryDay,
    KnowledgeSnippet,
    PackWeightInput,
    PackWeightOutput,
    PermitCancellationInput,
    PermitQuotaOutput,
    PermitReservationInput,
    PermitReservationOutput,
    SafetyAuditVerdict,
    ToolErrorResponse,
    TrailConditionsOutput,
    TrailListOutput,
    TrailLookupResult,
    TrailScoutReport,
    TrailSearchInput,
    TrailSearchOutput,
    TrailSummary,
    TripPlanRequest,
)


def test_strict_schema_forbids_unknown_fields() -> None:
    """Hallucinated extra keys must fail validation on every StrictSchema model."""
    with pytest.raises(ValidationError):
        TrailSearchInput(query="bear canister", hallucinated_flag=True)  # type: ignore[call-arg]

    with pytest.raises(ValidationError):
        TripPlanRequest(
            park_id="cedar_ridge_wilderness",
            num_days=2,
            start_date="2026-06-20",
            max_daily_miles=8.0,
            extra_field="unexpected",  # type: ignore[call-arg]
        )

    with pytest.raises(ValidationError):
        ToolErrorResponse(
            error_code="INVALID_TRAIL_ID",
            message="Unknown trail",
            recovery_hint="Call list_park_trails",
            retryable=False,
            unexpected_key=123,  # type: ignore[call-arg]
        )


def test_permit_reservation_input_validation_rules() -> None:
    """Validate trail ID regex, ISO date regex, nights, party size, fee, and request ID bounds."""
    valid = PermitReservationInput(
        trail_id="CR-101",
        start_date="2026-06-20",
        num_nights=2,
        party_size=2,
        permit_type="overnight_backcountry",
        estimated_fee_usd=65.0,
        restricted_zone=True,
        reservation_request_id="req-syn-12345678",
    )
    assert valid.trail_id == "CR-101"
    assert valid.permit_type == "overnight_backcountry"

    # Invalid trail prefix
    with pytest.raises(ValidationError):
        PermitReservationInput(
            trail_id="XX-999",
            start_date="2026-06-20",
            num_nights=1,
            party_size=2,
            permit_type="overnight_backcountry",
            estimated_fee_usd=65.0,
            reservation_request_id="req-syn-12345678",
        )

    # Invalid date format
    with pytest.raises(ValidationError):
        PermitReservationInput(
            trail_id="CR-101",
            start_date="06/20/2026",
            num_nights=1,
            party_size=2,
            permit_type="overnight_backcountry",
            estimated_fee_usd=65.0,
            reservation_request_id="req-syn-12345678",
        )

    # Out-of-range fee and short request ID
    with pytest.raises(ValidationError):
        PermitReservationInput(
            trail_id="MP-201",
            start_date="2026-06-20",
            num_nights=0,
            party_size=1,
            permit_type="day_use",
            estimated_fee_usd=501.0,
            reservation_request_id="short",
        )


def test_permit_cancellation_input_pattern() -> None:
    """Cancellation codes must match synthetic XX-SYN-#### format."""
    valid = PermitCancellationInput(
        confirmation_code="CR-SYN-4092",
        reason="Weather plans changed",
    )
    assert valid.confirmation_code == "CR-SYN-4092"

    with pytest.raises(ValidationError):
        PermitCancellationInput(confirmation_code="REAL-1234", reason="Weather")

    with pytest.raises(ValidationError):
        PermitCancellationInput(confirmation_code="CR-SYN-4092", reason="No")


def test_search_and_pack_weight_bounds() -> None:
    """Verify excerpt truncation bounds, top_k limits, and pack weight constraints."""
    search_in = TrailSearchInput(query="alpine bear canister", top_k=5)
    assert search_in.category == "all"

    with pytest.raises(ValidationError):
        TrailSearchInput(query="a")

    with pytest.raises(ValidationError):
        TrailSearchInput(query="bear canister", top_k=11)

    with pytest.raises(ValidationError):
        KnowledgeSnippet(
            doc_id="doc-1",
            title="Long Excerpt",
            park_id="cedar_ridge",
            category="regulations",
            excerpt="x" * 601,
            score=0.9,
        )

    pack_in = PackWeightInput(num_days=3, season="shoulder", alpine_zone=True)
    assert pack_in.dog_companion is False

    with pytest.raises(ValidationError):
        PackWeightInput(num_days=0, season="summer", alpine_zone=False)


def test_tool_error_response_and_workflow_package_composition() -> None:
    """Verify guided ToolErrorResponse and full ApprovedTripPackage serialization round-trip."""
    error = ToolErrorResponse(
        error_code="TRAIL_CLOSED_SEASONAL",
        message="CR-103 Summit Traverse is closed for seasonal snowpack.",
        recovery_hint="Exclude CR-103 and choose CR-101 or CR-102.",
        retryable=False,
        suggested_alternatives=["CR-101", "CR-102"],
    )
    assert error.status == "error"
    assert error.model_dump()["suggested_alternatives"] == ["CR-101", "CR-102"]

    trail = TrailSummary(
        trail_id="CR-101",
        name="Alpine Loop",
        park_id="cedar_ridge_wilderness",
        distance_miles=14.2,
        elevation_gain_ft=2450,
        difficulty="moderate",
        dog_friendly=True,
        alpine_zone=True,
    )
    conditions = TrailConditionsOutput(
        trail_id="CR-101",
        trail_status="open",
        weather_summary="Clear alpine skies, cool nights.",
        advisories=["Carry 2L water"],
        bear_canister_required=True,
    )
    quota = PermitQuotaOutput(
        trail_id="CR-101",
        start_date="2026-06-20",
        remaining_slots=4,
        estimated_fee_usd=65.0,
        restricted_zone=True,
    )
    list_out = TrailListOutput(park_id="cedar_ridge", trails=[trail])
    lookup = TrailLookupResult(
        trail_id="CR-101",
        summary="CR-101 is open and requires a bear canister.",
        conditions=conditions,
        citations=["doc-cr-lnt-01"],
    )
    scout = TrailScoutReport(
        candidate_trails=list_out.trails,
        closed_trails=["CR-103"],
        weather_advisories=["Cool alpine nights"],
        quota_summary=[quota],
    )
    pack = PackWeightOutput(
        base_weight_lbs=16.5,
        food_water_lbs=7.0,
        total_estimated_lbs=23.5,
        bear_canister_required=True,
        warnings=["Pack an approved bear canister."],
    )
    gear = GearSafetyBrief(
        pack_weight=pack,
        mandatory_gear=["Bear canister", "10 essentials"],
        leave_no_trace_rules=["Pack out all trash"],
        skill_loaded=True,
    )
    draft = DraftTripItinerary(
        itinerary_id="itin-cr-001",
        park_id="cedar_ridge",
        days=[
            ItineraryDay(
                day_number=1,
                trail_id="CR-101",
                route_segment="Trailhead to Ridge Camp",
                distance_miles=7.4,
                campsite_or_stop="Ridge Camp",
                notes=["Store food in bear canister."],
            ),
            ItineraryDay(
                day_number=2,
                trail_id="CR-101",
                route_segment="Ridge Camp to Trailhead",
                distance_miles=6.8,
                campsite_or_stop="Cedar Ridge Trailhead",
            ),
        ],
        max_single_day_miles=7.4,
        bear_canister_included=True,
        estimated_permit_fee_usd=65.0,
        requires_overnight_permit=True,
    )
    audit = SafetyAuditVerdict(verdict="APPROVED", violations=[], revision_instructions="")
    package = ApprovedTripPackage(
        itinerary=draft,
        gear_brief=gear,
        audit_verdict=audit,
        revision_count=1,
        permit_quote=quota,
    )
    assert lookup.conditions is not None
    assert scout.closed_trails == ["CR-103"]
    assert package.revision_count == 1

    # Revision count cap is strictly <= 2
    with pytest.raises(ValidationError):
        ApprovedTripPackage(
            itinerary=draft,
            gear_brief=gear,
            audit_verdict=audit,
            revision_count=3,
        )

    # Search and reservation outputs round-trip cleanly
    search_out = TrailSearchOutput(
        results=[
            KnowledgeSnippet(
                doc_id="doc-1",
                title="Bear Canister Rule",
                park_id="cedar_ridge",
                category="regulations",
                excerpt="Bear canisters are mandatory above 5,000 feet.",
                score=0.95,
            )
        ],
        source_backend="sqlite_hybrid",
    )
    res_out = PermitReservationOutput(
        confirmation_code="CR-SYN-4092",
        trail_id="CR-101",
        total_fee_usd=65.0,
        idempotent_replay=False,
    )
    assert search_out.source_backend == "sqlite_hybrid"
    assert res_out.confirmation_code == "CR-SYN-4092"
