"""Strict Pydantic v2 schemas for TrailWise tools, MCP responses, workflows, and errors."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class StrictSchema(BaseModel):
    """Base schema forbidding unknown keys to prevent hallucinated tool arguments."""

    model_config = ConfigDict(extra="forbid")


# --- Function Tool Schemas ---


class TrailSearchInput(StrictSchema):
    """Validated query parameters for `search_trail_knowledge_base`."""

    query: str = Field(..., min_length=2, max_length=200)
    park_id: str | None = None
    category: Literal["regulations", "leave_no_trace", "campsites", "gear", "all"] = "all"
    top_k: int = Field(default=5, ge=1, le=10)


class KnowledgeSnippet(StrictSchema):
    """Concise knowledge base result snippet returned from hybrid or cloud search."""

    doc_id: str
    title: str
    park_id: str
    category: str
    excerpt: str = Field(..., max_length=600)
    score: float = Field(..., ge=0.0)


class TrailSearchOutput(StrictSchema):
    """Structured output for `search_trail_knowledge_base`."""

    status: Literal["success"] = "success"
    results: list[KnowledgeSnippet]
    source_backend: Literal["sqlite_hybrid", "discovery_engine"]
    artifact_handle: str | None = None


class PackWeightInput(StrictSchema):
    """Validated input parameters for `calculate_pack_weight_budget`."""

    num_days: int = Field(..., ge=1, le=14)
    season: Literal["summer", "shoulder", "winter"]
    alpine_zone: bool
    dog_companion: bool = False


class PackWeightOutput(StrictSchema):
    """Deterministic pack weight breakdown and safety warnings."""

    status: Literal["success"] = "success"
    base_weight_lbs: float = Field(..., ge=0.0)
    food_water_lbs: float = Field(..., ge=0.0)
    total_estimated_lbs: float = Field(..., ge=0.0)
    bear_canister_required: bool
    warnings: list[str] = Field(default_factory=list)


class PermitReservationInput(StrictSchema):
    """Validated input for `reserve_backcountry_permit` with idempotency key."""

    trail_id: str = Field(..., pattern=r"^(CR|MP|GT)-\d{3}$")
    start_date: str = Field(..., pattern=r"^\d{4}-\d{2}-\d{2}$")
    num_nights: int = Field(..., ge=0, le=7)
    party_size: int = Field(..., ge=1, le=6)
    permit_type: Literal["day_use", "overnight_backcountry"]
    estimated_fee_usd: float = Field(..., ge=0.0, le=500.0)
    restricted_zone: bool = False
    reservation_request_id: str = Field(..., min_length=8, max_length=64)


class PermitReservationOutput(StrictSchema):
    """Structured confirmation returned after synthetic permit booking or idempotent replay."""

    status: Literal["success"] = "success"
    confirmation_code: str
    trail_id: str
    total_fee_usd: float = Field(..., ge=0.0)
    idempotent_replay: bool = False


class PermitCancellationInput(StrictSchema):
    """Validated input for `cancel_backcountry_permit`."""

    confirmation_code: str = Field(..., pattern=r"^[A-Z]{2}-SYN-\d{4}$")
    reason: str = Field(..., min_length=3, max_length=200)


class PermitCancellationOutput(StrictSchema):
    """Structured result returned after synthetic permit cancellation."""

    status: Literal["success"] = "success"
    confirmation_code: str
    refund_eligible: bool


# --- MCP Tool Output and Guided Error Schemas ---


class TrailSummary(StrictSchema):
    """Concise structured metadata describing a synthetic Cascadia Parks trail."""

    trail_id: str
    name: str
    park_id: str
    distance_miles: float = Field(..., gt=0.0)
    elevation_gain_ft: int = Field(..., ge=0)
    difficulty: Literal["easy", "moderate", "strenuous"]
    dog_friendly: bool
    alpine_zone: bool


class TrailListOutput(StrictSchema):
    """Structured response returned by MCP tool `list_park_trails`."""

    status: Literal["success"] = "success"
    park_id: str
    trails: list[TrailSummary]


class TrailConditionsOutput(StrictSchema):
    """Structured response returned by MCP tool `get_trail_conditions`."""

    status: Literal["success"] = "success"
    trail_id: str
    trail_status: Literal["open", "advisory", "closed_seasonal"]
    weather_summary: str
    advisories: list[str] = Field(default_factory=list)
    bear_canister_required: bool


class PermitQuotaOutput(StrictSchema):
    """Structured response returned by MCP tool `check_permit_quota`."""

    status: Literal["success"] = "success"
    trail_id: str
    start_date: str
    remaining_slots: int = Field(..., ge=0)
    estimated_fee_usd: float = Field(..., ge=0.0)
    restricted_zone: bool


class ToolErrorResponse(StrictSchema):
    """Guided, actionable error payload returned instead of raising raw tool exceptions."""

    status: Literal["error"] = "error"
    error_code: str
    message: str
    recovery_hint: str
    retryable: bool
    suggested_alternatives: list[str] = Field(default_factory=list)


# --- Workflow Input and Agent Output Schemas ---


class TripPlanRequest(StrictSchema):
    """Validated workflow input contract for `itinerary_planning_workflow`."""

    park_id: str
    num_days: int = Field(..., ge=1, le=7)
    start_date: str = Field(..., pattern=r"^\d{4}-\d{2}-\d{2}$")
    difficulty_level: Literal["easy", "moderate", "strenuous"] = "moderate"
    max_daily_miles: float = Field(..., ge=1.0, le=25.0)
    dog_friendly: bool = False
    dietary_notes: str = ""
    budget_usd: float = Field(default=150.0, ge=0.0, le=1000.0)
    requires_overnight_permit: bool = True


class TrailLookupResult(StrictSchema):
    """Single-turn read-only lookup output returned by `trail_lookup_agent`."""

    trail_id: str
    summary: str
    conditions: TrailConditionsOutput | None = None
    citations: list[str] = Field(default_factory=list)


class TrailScoutReport(StrictSchema):
    """Parallel research output returned by `trail_scout_agent`."""

    candidate_trails: list[TrailSummary]
    closed_trails: list[str] = Field(default_factory=list)
    weather_advisories: list[str] = Field(default_factory=list)
    quota_summary: list[PermitQuotaOutput] = Field(default_factory=list)


class GearSafetyBrief(StrictSchema):
    """Parallel research output returned by `gear_and_safety_agent`."""

    pack_weight: PackWeightOutput
    mandatory_gear: list[str]
    leave_no_trace_rules: list[str]
    skill_loaded: bool


class ItineraryDay(StrictSchema):
    """Single day leg inside a multi-day synthetic backcountry itinerary."""

    day_number: int = Field(..., ge=1, le=7)
    trail_id: str
    route_segment: str
    distance_miles: float = Field(..., gt=0.0)
    campsite_or_stop: str
    notes: list[str] = Field(default_factory=list)


class DraftTripItinerary(StrictSchema):
    """Synthesized multi-day itinerary produced by `itinerary_architect_agent`."""

    itinerary_id: str
    park_id: str
    days: list[ItineraryDay]
    max_single_day_miles: float = Field(..., gt=0.0)
    bear_canister_included: bool
    estimated_permit_fee_usd: float = Field(..., ge=0.0)
    requires_overnight_permit: bool


class SafetyAuditVerdict(StrictSchema):
    """Self-evaluation guardrail verdict produced by `safety_critic_agent`."""

    verdict: Literal["APPROVED", "REVISE"]
    violations: list[str] = Field(default_factory=list)
    revision_instructions: str = ""


class ApprovedTripPackage(StrictSchema):
    """Final verified trip package emitted by `package_itinerary_output`."""

    itinerary: DraftTripItinerary
    gear_brief: GearSafetyBrief
    audit_verdict: SafetyAuditVerdict
    revision_count: int = Field(..., ge=0, le=2)
    permit_quote: PermitQuotaOutput | None = None


__all__ = [
    "ApprovedTripPackage",
    "DraftTripItinerary",
    "GearSafetyBrief",
    "ItineraryDay",
    "KnowledgeSnippet",
    "PackWeightInput",
    "PackWeightOutput",
    "PermitCancellationInput",
    "PermitCancellationOutput",
    "PermitQuotaOutput",
    "PermitReservationInput",
    "PermitReservationOutput",
    "SafetyAuditVerdict",
    "StrictSchema",
    "ToolErrorResponse",
    "TrailConditionsOutput",
    "TrailListOutput",
    "TrailLookupResult",
    "TrailScoutReport",
    "TrailSearchInput",
    "TrailSearchOutput",
    "TrailSummary",
    "TripPlanRequest",
]
