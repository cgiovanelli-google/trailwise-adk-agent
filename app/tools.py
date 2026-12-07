"""Cohesive ADK function tools, guided error recovery, and HITL confirmation hooks."""

from __future__ import annotations

import json
import sqlite3
from typing import Any

from google.adk.tools import FunctionTool, ToolContext
from google.genai import types as genai_types
from pydantic import ValidationError

from app.app_utils.services import (
    cancel_permit_reservation,
    create_permit_reservation,
    get_knowledge_store,
    lookup_authoritative_permit_policy_sync,
)
from app.observability.logging import get_logger
from app.schemas import (
    KnowledgeSnippet,
    PackWeightInput,
    PackWeightOutput,
    PermitCancellationInput,
    PermitReservationInput,
    ToolErrorResponse,
    TrailSearchInput,
    TrailSearchOutput,
)

logger = get_logger(__name__)

ARTIFACT_OFFLOAD_THRESHOLD_BYTES = 4096

_SEASON_BASE_WEIGHT_LBS: dict[str, float] = {
    "summer": 11.5,
    "shoulder": 14.5,
    "winter": 19.5,
}


async def offload_large_artifact_if_needed(
    *,
    filename: str,
    payload: dict[str, Any],
    tool_context: ToolContext | None,
) -> str | None:
    """Save optional large payloads (> 4 KB) into ADK ArtifactService and return the handle."""
    if tool_context is None:
        return None
    encoded = json.dumps(payload, sort_keys=True).encode("utf-8")
    if len(encoded) <= ARTIFACT_OFFLOAD_THRESHOLD_BYTES:
        return None
    artifact = genai_types.Part.from_bytes(data=encoded, mime_type="application/json")
    version = await tool_context.save_artifact(filename=filename, artifact=artifact)
    return f"{filename}@v{version}"


def requires_permit_approval(
    request: dict[str, Any] | PermitReservationInput,
    **kwargs: Any,
) -> bool:
    """Determine whether a backcountry permit booking must pause for Human-in-the-Loop approval.

    Verifies BOTH model-supplied parameters AND authoritative SQLite trail metadata
    (failing closed by returning True if the trail cannot be verified as a low-stakes,
    open, non-restricted < $50.00 day pass). Returns True when any trigger holds:
    - ``permit_type == "overnight_backcountry"``
    - model-supplied or authoritative DB fee ``>= 50.0``
    - model-supplied or authoritative DB ``restricted_zone is True``
    - trail is missing from the authoritative park database or ``closed_seasonal``

    Low-stakes non-restricted day-use passes below $50.00 (for example, the $15.00
    MP-201 Fern Valley Walk day pass) return False and execute directly.
    """
    payload = (
        request
        if isinstance(request, PermitReservationInput)
        else PermitReservationInput.model_validate(request)
    )
    tool_context = kwargs.get("tool_context")
    if tool_context is not None and hasattr(tool_context, "state"):
        if not tool_context.state.get("pending_permit_request_id"):
            tool_context.state["pending_permit_request_id"] = payload.reservation_request_id

    if (
        payload.permit_type == "overnight_backcountry"
        or payload.estimated_fee_usd >= 50.0
        or payload.restricted_zone
    ):
        return True

    authoritative = lookup_authoritative_permit_policy_sync(
        payload.trail_id,
        payload.start_date,
    )
    if authoritative is None:
        # Fail closed when trail metadata cannot be verified from the authoritative store.
        return True

    return (
        authoritative["trail_status"] == "closed_seasonal"
        or float(authoritative["estimated_fee_usd"]) >= 50.0
        or bool(authoritative["restricted_zone"])
    )


async def search_trail_knowledge_base(
    request: TrailSearchInput,
    tool_context: ToolContext | None = None,
) -> dict[str, Any]:
    """Search the Cascadia Synthetic Parks knowledge base for rules, campsites, gear, and LNT guidance.

    Use this read-only retrieval tool to ground park regulations, Leave-No-Trace
    practices, designated backcountry campsites, dog policies, and bear-canister
    standards. Do not use this tool to check live permit slot quotas (call
    `check_permit_quota` instead) or to book permits.

    Args:
        request: Validated `TrailSearchInput` containing `query` (2 to 200 chars),
            optional `park_id` ("cedar_ridge_wilderness", "misty_pine_loop", or
            "granite_tarn_basin"), `category` ("regulations", "leave_no_trace",
            "campsites", "gear", or "all"), and `top_k` (1 to 10, default 5).

    Returns:
        `TrailSearchOutput` dict (`status="success"`, `results` list of concise
        `KnowledgeSnippet` records capped at 600 chars, `source_backend`) or
        `ToolErrorResponse` dict (`status="error"`, `error_code`, `message`,
        `recovery_hint`, `retryable`, `suggested_alternatives`).

    Side Effects:
        Read-only on the knowledge store. Offloads serialized payloads exceeding
        4 KB into ADK ArtifactService when `tool_context` is available, returning
        concise summary snippets and an `artifact_handle`.
    """
    try:
        validated = (
            request
            if isinstance(request, TrailSearchInput)
            else TrailSearchInput.model_validate(request)
        )
    except ValidationError as exc:
        return ToolErrorResponse(
            error_code="INVALID_SEARCH_INPUT",
            message=f"Invalid knowledge base search parameters: {exc.errors()[0]['msg']}",
            recovery_hint=(
                "Provide a query of 2 to 200 characters, top_k in 1..10, and a valid category."
            ),
            retryable=False,
            suggested_alternatives=["Set category='all'", "Shorten or clarify query"],
        ).model_dump()

    store = get_knowledge_store()
    try:
        snippets = await store.search(validated)
    except (sqlite3.OperationalError, OSError) as exc:
        logger.warning("knowledge_store_unavailable", error_type=type(exc).__name__)
        return ToolErrorResponse(
            error_code="STORE_TEMPORARILY_UNAVAILABLE",
            message="The Cascadia Synthetic Parks knowledge store is temporarily unavailable.",
            recovery_hint=(
                "Transient DB/search lock occurred; retry once, else report safely without fabricating data."
            ),
            retryable=True,
            suggested_alternatives=["Retry once after backoff"],
        ).model_dump()

    if not snippets:
        return ToolErrorResponse(
            error_code="NO_KNOWLEDGE_MATCH",
            message=f"No synthetic park guide articles matched query '{validated.query}'.",
            recovery_hint=(
                "Broaden query terms or set category='all', and check list_park_trails for structured metadata."
            ),
            retryable=True,
            suggested_alternatives=["Set category='all'"],
        ).model_dump()

    full_output = TrailSearchOutput(
        status="success",
        results=snippets,
        source_backend=store.source_backend,
    )
    full_payload = full_output.model_dump(exclude_none=True)
    artifact_handle: str | None = None
    if tool_context is not None and hasattr(tool_context, "save_artifact"):
        artifact_handle = await offload_large_artifact_if_needed(
            filename="trail_knowledge_results.json",
            payload=full_payload,
            tool_context=tool_context,
        )

    if artifact_handle is not None:
        concise_snippets = [
            KnowledgeSnippet(
                doc_id=item.doc_id,
                title=item.title,
                park_id=item.park_id,
                category=item.category,
                excerpt=(
                    item.excerpt[:197] + "..."
                    if len(item.excerpt) > 200
                    else item.excerpt
                ),
                score=item.score,
            )
            for item in snippets[:3]
        ]
        return TrailSearchOutput(
            status="success",
            results=concise_snippets,
            source_backend=store.source_backend,
            artifact_handle=artifact_handle,
        ).model_dump(exclude_none=True)

    return full_payload


async def calculate_pack_weight_budget(
    request: PackWeightInput,
    tool_context: ToolContext | None = None,
) -> dict[str, Any]:
    """Calculate deterministic backcountry base weight, food/water load, and safety warnings.

    Use this pure calculation tool during itinerary planning to estimate pack weight
    and determine alpine bear-canister requirements. Do not use this tool to query
    park closures or reserve permits.

    Args:
        request: Validated `PackWeightInput` containing `num_days` (1 to 14),
            `season` ("summer", "shoulder", or "winter"), `alpine_zone` (bool),
            and `dog_companion` (bool, default False).

    Returns:
        `PackWeightOutput` dict (`status="success"`, `base_weight_lbs`,
        `food_water_lbs`, `total_estimated_lbs`, `bear_canister_required`,
        `warnings`) or `ToolErrorResponse` dict if input validation fails.

    Side Effects:
        Pure computation with zero database or network side effects.
    """
    del tool_context
    try:
        validated = (
            request
            if isinstance(request, PackWeightInput)
            else PackWeightInput.model_validate(request)
        )
    except ValidationError as exc:
        return ToolErrorResponse(
            error_code="INVALID_PACK_WEIGHT_INPUT",
            message=f"Invalid pack weight parameters: {exc.errors()[0]['msg']}",
            recovery_hint=(
                "Provide num_days in 1..14, season in ('summer', 'shoulder', 'winter'), and boolean alpine_zone."
            ),
            retryable=False,
            suggested_alternatives=["Use season='shoulder'", "Keep num_days between 1 and 14"],
        ).model_dump()

    base_weight = _SEASON_BASE_WEIGHT_LBS[validated.season]
    warnings: list[str] = []

    bear_canister_required = validated.alpine_zone
    if validated.alpine_zone:
        # Approved hard-sided bear canister (~2.5 lbs) plus alpine exposure/traction margin (2.0 lbs).
        base_weight += 4.5
        warnings.append(
            "Hard-sided bear canister (~2.5 lbs) is mandatory in Cascadia Synthetic Parks alpine zones."
        )

    if validated.dog_companion:
        base_weight += 1.2
        warnings.append(
            "Pack out all dog waste in sealed bags and verify trail allows leashed dogs (prohibited in Granite Tarn Basin and CR-103)."
        )

    food_per_day = 2.0 if (validated.alpine_zone or validated.season == "winter") else 1.8
    dog_food_per_day = 1.5 if validated.dog_companion else 0.0
    water_carry_lbs = 4.4  # Standard 2.0 liters carried between filtered water sources.
    food_water = round(
        (validated.num_days * (food_per_day + dog_food_per_day)) + water_carry_lbs,
        2,
    )
    base_weight = round(base_weight, 2)
    total_weight = round(base_weight + food_water, 2)

    if validated.season == "winter":
        warnings.append(
            "Winter travel requires a 10F-rated sleep system, traction devices, and cold-weather stove fuel."
        )

    if total_weight > 35.0:
        warnings.append(
            f"Total estimated pack weight ({total_weight:.1f} lbs) exceeds 35.0 lbs; "
            "trim base gear or distribute group shelter and stove weight."
        )

    return PackWeightOutput(
        status="success",
        base_weight_lbs=base_weight,
        food_water_lbs=food_water,
        total_estimated_lbs=total_weight,
        bear_canister_required=bear_canister_required,
        warnings=warnings,
    ).model_dump()


async def reserve_backcountry_permit(
    request: PermitReservationInput,
    tool_context: ToolContext | None = None,
) -> dict[str, Any]:
    """Reserve a synthetic Cascadia Synthetic Parks day-use or overnight backcountry permit.

    Use only after checking availability and fees via `check_permit_quota`. Do not
    call for seasonally closed trails (such as CR-103) or pure price checks.
    Overnight permits, fees >= $50.00, or restricted alpine zones pause for human
    confirmation via ADK resumable confirmation hooks.

    Args:
        request: Validated `PermitReservationInput` containing `trail_id` (for
            example, "CR-101"), `start_date` ("YYYY-MM-DD"), `num_nights` (0..7),
            `party_size` (1..6), `permit_type` ("day_use" or
            "overnight_backcountry"), `estimated_fee_usd` (0.0..500.0),
            `restricted_zone` (bool), and `reservation_request_id` (session-scoped
            idempotency identifier from `pending_permit_request_id`).

    Returns:
        `PermitReservationOutput` dict (`status="success"`, `confirmation_code`,
        `trail_id`, `total_fee_usd`, `idempotent_replay`) or `ToolErrorResponse`
        dict (`status="error"`, `error_code`, `message`, `recovery_hint`,
        `retryable`, `suggested_alternatives`).

    Side Effects:
        Inserts at most one synthetic permit row guarded by
        `UNIQUE(reservation_request_id)`. Clears `pending_permit_request_id` and
        updates `user:last_visited_park` in session state upon success.
    """
    try:
        validated = (
            request
            if isinstance(request, PermitReservationInput)
            else PermitReservationInput.model_validate(request)
        )
    except ValidationError as exc:
        return ToolErrorResponse(
            error_code="INVALID_PERMIT_REQUEST",
            message=f"Invalid permit reservation parameters: {exc.errors()[0]['msg']}",
            recovery_hint=(
                "Verify trail_id (CR/MP/GT-NNN), YYYY-MM-DD start_date, num_nights (0..7), "
                "party_size (1..6), and reservation_request_id (8..64 chars)."
            ),
            retryable=False,
            suggested_alternatives=["Call check_permit_quota first"],
        ).model_dump()

    enforce_hitl_confirmation = tool_context is not None
    confirmation = getattr(tool_context, "tool_confirmation", None) if tool_context is not None else None
    hitl_confirmed = bool(getattr(confirmation, "confirmed", False))

    result, park_id = await create_permit_reservation(
        validated,
        enforce_hitl_confirmation=enforce_hitl_confirmation,
        hitl_confirmed=hitl_confirmed,
    )
    if isinstance(result, ToolErrorResponse):
        return result.model_dump()

    if tool_context is not None and hasattr(tool_context, "state"):
        tool_context.state["pending_permit_request_id"] = ""
        if park_id:
            tool_context.state["user:last_visited_park"] = park_id

    return result.model_dump()


async def cancel_backcountry_permit(
    request: PermitCancellationInput,
    tool_context: ToolContext | None = None,
) -> dict[str, Any]:
    """Cancel an existing synthetic Cascadia Synthetic Parks backcountry permit.

    Use only when the hiker explicitly requests cancellation of a known synthetic
    confirmation code (for example, "CR-SYN-4092"). Do not call speculatively or
    without explicit human confirmation; this tool always pauses via ADK
    `require_confirmation=True`.

    Args:
        request: Validated `PermitCancellationInput` containing
            `confirmation_code` (matching `^[A-Z]{2}-SYN-\\d{4}$`) and `reason`
            (3 to 200 characters explaining why the permit is being cancelled).

    Returns:
        `PermitCancellationOutput` dict (`status="success"`, `confirmation_code`,
        `refund_eligible`) or `ToolErrorResponse` dict (`status="error"`,
        `error_code`, `message`, `recovery_hint`, `retryable`,
        `suggested_alternatives`).

    Side Effects:
        Irreversibly marks the matching synthetic permit row as `cancelled` in
        SQLite and records the cancellation reason.
    """
    del tool_context
    try:
        validated = (
            request
            if isinstance(request, PermitCancellationInput)
            else PermitCancellationInput.model_validate(request)
        )
    except ValidationError as exc:
        return ToolErrorResponse(
            error_code="INVALID_CANCELLATION_REQUEST",
            message=f"Invalid cancellation request: {exc.errors()[0]['msg']}",
            recovery_hint=(
                "Provide a valid synthetic confirmation_code (for example, CR-SYN-4092) "
                "and a reason between 3 and 200 characters."
            ),
            retryable=False,
            suggested_alternatives=["Verify confirmation code with hiker"],
        ).model_dump()

    result = await cancel_permit_reservation(validated)
    return result.model_dump()


search_trail_knowledge_base_tool = FunctionTool(func=search_trail_knowledge_base)
calculate_pack_weight_budget_tool = FunctionTool(func=calculate_pack_weight_budget)
reserve_backcountry_permit_tool = FunctionTool(
    func=reserve_backcountry_permit,
    require_confirmation=requires_permit_approval,
)
cancel_backcountry_permit_tool = FunctionTool(
    func=cancel_backcountry_permit,
    require_confirmation=True,
)

LOCAL_FUNCTION_TOOL_NAMES: frozenset[str] = frozenset(
    {
        "search_trail_knowledge_base",
        "calculate_pack_weight_budget",
        "reserve_backcountry_permit",
        "cancel_backcountry_permit",
    }
)

__all__ = [
    "ARTIFACT_OFFLOAD_THRESHOLD_BYTES",
    "LOCAL_FUNCTION_TOOL_NAMES",
    "calculate_pack_weight_budget",
    "calculate_pack_weight_budget_tool",
    "cancel_backcountry_permit",
    "cancel_backcountry_permit_tool",
    "offload_large_artifact_if_needed",
    "requires_permit_approval",
    "reserve_backcountry_permit",
    "reserve_backcountry_permit_tool",
    "search_trail_knowledge_base",
    "search_trail_knowledge_base_tool",
]
