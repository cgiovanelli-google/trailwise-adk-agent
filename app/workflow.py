"""ADK 2.x multi-agent workflow graph and sub-agent factories for TrailWise.

Combines four multi-agent patterns:
1. Coordinator delegation (``trail_lookup_agent`` single-turn lookup and
   top-level resumable ``permit_concierge_agent``).
2. Parallel fan-out / fan-in (``trail_scout_agent`` and ``gear_and_safety_agent``
   synchronized by ``JoinNode(name="merge_trip_research")``).
3. Sequential typed pipeline (``itinerary_architect_agent`` on Pro tier ->
   ``safety_critic_agent`` on Flash tier -> deterministic routing/packaging).
4. Bounded critic/refiner revision loop (``evaluate_audit_route`` with a
   2-tuple RoutingMap capped strictly at ``MAX_ITINERARY_REVISIONS = 2``).
"""

from __future__ import annotations

import os
from typing import Any

from google.adk.agents import LlmAgent
from google.adk.agents.context import Context
from google.adk.events import Event
from google.adk.workflow import (
    DEFAULT_ROUTE,
    START,
    JoinNode,
    RetryConfig,
    Workflow,
    node,
)
from opentelemetry import trace

from app.app_utils.services import (
    READ_ONLY_PARK_TOOLS,
    build_cascadia_mcp_toolset,
    build_leave_no_trace_skill_toolset,
    build_vertex_ai_search_tool,
)
from app.config import (
    FAST_MODEL,
    MAX_ITINERARY_REVISIONS,
    PLANNER_MODEL,
    build_fast_generate_content_config,
    build_gemini_model,
    build_planner_generate_content_config,
)
from app.observability.logging import get_logger
from app.observability.tracing import set_trailwise_span_attributes
from app.plugins.safety_plugin import validate_no_tool_shadowing
from app.prompts import (
    GEAR_AND_SAFETY_INSTRUCTION,
    ITINERARY_ARCHITECT_INSTRUCTION,
    PERMIT_CONCIERGE_INSTRUCTION,
    SAFETY_CRITIC_INSTRUCTION,
    TRAIL_LOOKUP_INSTRUCTION,
    TRAIL_SCOUT_INSTRUCTION,
    TRAILWISE_CONSTITUTION,
)
from app.schemas import (
    ApprovedTripPackage,
    DraftTripItinerary,
    GearSafetyBrief,
    PermitQuotaOutput,
    SafetyAuditVerdict,
    TrailLookupResult,
    TrailScoutReport,
    TripPlanRequest,
)
from app.tools import (
    LOCAL_FUNCTION_TOOL_NAMES,
    calculate_pack_weight_budget_tool,
    cancel_backcountry_permit_tool,
    reserve_backcountry_permit_tool,
    search_trail_knowledge_base_tool,
)

logger = get_logger(__name__)

# Startup MCP Tool Shadowing defense: guarantee zero overlap with local or ADK reserved tools.
validate_no_tool_shadowing(LOCAL_FUNCTION_TOOL_NAMES, READ_ONLY_PARK_TOOLS)


def _match_primary_quote(
    scout_report_data: Any,
    itinerary: DraftTripItinerary,
) -> PermitQuotaOutput | None:
    """Match the primary PermitQuotaOutput from TrailScoutReport to the drafted itinerary."""
    if not scout_report_data:
        return None
    report = (
        scout_report_data
        if isinstance(scout_report_data, TrailScoutReport)
        else TrailScoutReport.model_validate(scout_report_data)
    )
    if not report.quota_summary:
        return None
    scheduled_trail_ids = {day.trail_id.strip().upper() for day in itinerary.days}
    for quote in report.quota_summary:
        if quote.trail_id.strip().upper() in scheduled_trail_ids:
            return quote
    return report.quota_summary[0]


@node
async def evaluate_audit_route(ctx: Context) -> Event:
    """Deterministically route critic verdicts while capping revisions at MAX_ITINERARY_REVISIONS."""
    raw_audit = ctx.state["safety_audit"]
    audit = (
        raw_audit
        if isinstance(raw_audit, SafetyAuditVerdict)
        else SafetyAuditVerdict.model_validate(raw_audit)
    )
    rev = int(ctx.state.get("temp:revision_count", 0))
    if audit.verdict == "REVISE" and rev < MAX_ITINERARY_REVISIONS:
        next_rev = rev + 1
        set_trailwise_span_attributes(
            trace.get_current_span(),
            agent_name="evaluate_audit_route",
            revision_count=next_rev,
        )
        logger.info(
            "itinerary_revision_routed",
            agent_name="evaluate_audit_route",
            revision_count=next_rev,
            violation_count=len(audit.violations),
            status="intended",
        )
        return Event(  # type: ignore[call-arg]
            output={
                "violations": audit.violations,
                "instructions": audit.revision_instructions,
                "revision_count": next_rev,
            },
            route="revise",
            state={"temp:revision_count": next_rev},
        )

    set_trailwise_span_attributes(
        trace.get_current_span(),
        agent_name="evaluate_audit_route",
        revision_count=rev,
    )
    logger.info(
        "itinerary_audit_completed",
        agent_name="evaluate_audit_route",
        verdict=audit.verdict,
        revision_count=rev,
        status="success",
    )
    return Event(  # type: ignore[call-arg]
        output={"revision_count": rev, "verdict": audit.verdict},
        route="approved",
    )


@node
async def package_itinerary_output(ctx: Context) -> Event:
    """Package the verified itinerary, gear brief, audit verdict, and permit quote."""
    raw_itinerary = ctx.state["draft_itinerary"]
    itinerary = (
        raw_itinerary
        if isinstance(raw_itinerary, DraftTripItinerary)
        else DraftTripItinerary.model_validate(raw_itinerary)
    )
    raw_gear = ctx.state["gear_safety_brief"]
    gear_brief = (
        raw_gear
        if isinstance(raw_gear, GearSafetyBrief)
        else GearSafetyBrief.model_validate(raw_gear)
    )
    raw_audit = ctx.state["safety_audit"]
    audit_verdict = (
        raw_audit
        if isinstance(raw_audit, SafetyAuditVerdict)
        else SafetyAuditVerdict.model_validate(raw_audit)
    )
    revision_count = min(
        max(int(ctx.state.get("temp:revision_count", 0)), 0),
        MAX_ITINERARY_REVISIONS,
    )
    permit_quote = _match_primary_quote(ctx.state.get("trail_scout_report"), itinerary)

    package = ApprovedTripPackage(
        itinerary=itinerary,
        gear_brief=gear_brief,
        audit_verdict=audit_verdict,
        revision_count=revision_count,
        permit_quote=permit_quote,
    )
    set_trailwise_span_attributes(
        trace.get_current_span(),
        agent_name="package_itinerary_output",
        revision_count=revision_count,
    )
    logger.info(
        "itinerary_packaged",
        agent_name="package_itinerary_output",
        itinerary_id=itinerary.itinerary_id,
        park_id=itinerary.park_id,
        revision_count=revision_count,
        status="success",
    )
    return Event(  # type: ignore[call-arg]
        output=package.model_dump(),
        state={
            "temp:active_itinerary_id": itinerary.itinerary_id,
            "temp:revision_count": 0,
            "user:last_visited_park": itinerary.park_id,
        },
    )


def build_trail_lookup_agent(
    *,
    model: Any | None = None,
    mcp_toolset: Any | None = None,
) -> LlmAgent:
    """Create a fresh Flash-tier single-turn read-only lookup sub-agent."""
    tools: list[Any] = [
        mcp_toolset if mcp_toolset is not None else build_cascadia_mcp_toolset(READ_ONLY_PARK_TOOLS),
        search_trail_knowledge_base_tool,
    ]
    vertex_search_tool = build_vertex_ai_search_tool()
    if vertex_search_tool is not None:
        tools.append(vertex_search_tool)

    return LlmAgent(
        name="trail_lookup_agent",
        description=(
            "Fast single-turn read-only Cascadia Synthetic Parks specialist for trail "
            "status, seasonal closures, weather advisories, bear-canister rules, "
            "permit quotas, and Leave-No-Trace regulations."
        ),
        mode="single_turn",
        model=model if model is not None else build_gemini_model(FAST_MODEL),
        generate_content_config=build_fast_generate_content_config(),
        static_instruction=TRAILWISE_CONSTITUTION,
        instruction=TRAIL_LOOKUP_INSTRUCTION,
        tools=tools,
        output_schema=TrailLookupResult,
    )


def build_permit_concierge_agent(
    *,
    model: Any | None = None,
    mcp_toolset: Any | None = None,
) -> LlmAgent:
    """Create a fresh Flash-tier top-level resumable HITL permit concierge sub-agent."""
    quota_mcp = (
        mcp_toolset
        if mcp_toolset is not None
        else build_cascadia_mcp_toolset(["check_permit_quota"])
    )
    return LlmAgent(
        name="permit_concierge_agent",
        description=(
            "Top-level resumable Human-in-the-Loop concierge for checking synthetic "
            "permit quotas, reserving Cascadia Synthetic Parks day-use or overnight "
            "permits, and cancelling existing permits."
        ),
        model=model if model is not None else build_gemini_model(FAST_MODEL),
        generate_content_config=build_fast_generate_content_config(),
        static_instruction=TRAILWISE_CONSTITUTION,
        instruction=PERMIT_CONCIERGE_INSTRUCTION,
        tools=[
            quota_mcp,
            reserve_backcountry_permit_tool,
            cancel_backcountry_permit_tool,
        ],
    )


def _build_trail_scout_agent(
    *,
    model: Any | None = None,
    mcp_toolset: Any | None = None,
) -> LlmAgent:
    """Create a fresh parallel Trail Scout node backed by allowlisted read-only MCP tools."""
    return LlmAgent(
        name="trail_scout_agent",
        description=(
            "Parallel scout querying Cascadia Synthetic Parks MCP tools for open trails, "
            "seasonal closures, weather advisories, and permit quotas."
        ),
        model=model if model is not None else build_gemini_model(FAST_MODEL),
        generate_content_config=build_fast_generate_content_config(),
        static_instruction=TRAILWISE_CONSTITUTION,
        instruction=TRAIL_SCOUT_INSTRUCTION,
        tools=[
            mcp_toolset
            if mcp_toolset is not None
            else build_cascadia_mcp_toolset(READ_ONLY_PARK_TOOLS)
        ],
        output_schema=TrailScoutReport,
        output_key="trail_scout_report",
    )


def _build_gear_and_safety_agent(
    *,
    model: Any | None = None,
    skill_toolset: Any | None = None,
) -> LlmAgent:
    """Create a fresh parallel Gear and Safety node using RAG, pack math, and SkillToolset."""
    tools: list[Any] = [
        search_trail_knowledge_base_tool,
        calculate_pack_weight_budget_tool,
        skill_toolset if skill_toolset is not None else build_leave_no_trace_skill_toolset(),
    ]
    vertex_search_tool = build_vertex_ai_search_tool()
    if vertex_search_tool is not None:
        tools.append(vertex_search_tool)

    return LlmAgent(
        name="gear_and_safety_agent",
        description=(
            "Parallel gear and Leave-No-Trace safety specialist searching park rules, "
            "calculating pack weight budgets, and loading the leave_no_trace_packing skill."
        ),
        model=model if model is not None else build_gemini_model(FAST_MODEL),
        generate_content_config=build_fast_generate_content_config(),
        static_instruction=TRAILWISE_CONSTITUTION,
        instruction=GEAR_AND_SAFETY_INSTRUCTION,
        tools=tools,
        output_schema=GearSafetyBrief,
        output_key="gear_safety_brief",
    )


def _uses_vertex_ai_backend() -> bool:
    """Return True when Gemini calls target Vertex AI rather than AI Studio."""
    use_vertex = os.getenv("GOOGLE_GENAI_USE_VERTEXAI", "").strip().lower() in {
        "1",
        "true",
        "yes",
    }
    app_env = os.getenv("APP_ENV", "local").strip().lower()
    return use_vertex or app_env != "local"


def _build_itinerary_architect_agent(*, model: Any | None = None) -> LlmAgent:
    """Create a fresh Pro-tier Itinerary Architect node for multi-constraint synthesis."""
    planner_client_kwargs: dict[str, Any] | None = (
        {"location": "global"} if _uses_vertex_ai_backend() else None
    )
    resolved_model = (
        model
        if model is not None
        else build_gemini_model(PLANNER_MODEL, client_kwargs=planner_client_kwargs)
    )
    return LlmAgent(
        name="itinerary_architect_agent",
        description=(
            "Pro-tier itinerary architect synthesizing and revising multi-day "
            "Cascadia Synthetic Parks routes across safety, mileage, gear, and budget rules."
        ),
        model=resolved_model,
        generate_content_config=build_planner_generate_content_config(),
        static_instruction=TRAILWISE_CONSTITUTION,
        instruction=ITINERARY_ARCHITECT_INSTRUCTION,
        output_schema=DraftTripItinerary,
        output_key="draft_itinerary",
    )


def _build_safety_critic_agent(*, model: Any | None = None) -> LlmAgent:
    """Create a fresh Flash-tier Safety Critic node auditing five hard invariants."""
    return LlmAgent(
        name="safety_critic_agent",
        description=(
            "Independent Flash-tier safety auditor checking mileage limits, seasonal "
            "closures, alpine bear-canister rules, dog-friendly rules, and permit budgets."
        ),
        model=model if model is not None else build_gemini_model(FAST_MODEL),
        generate_content_config=build_fast_generate_content_config(),
        static_instruction=TRAILWISE_CONSTITUTION,
        instruction=SAFETY_CRITIC_INSTRUCTION,
        output_schema=SafetyAuditVerdict,
        output_key="safety_audit",
    )


def build_itinerary_planning_workflow(
    *,
    trail_scout_agent: Any | None = None,
    gear_and_safety_agent: Any | None = None,
    itinerary_architect_agent: Any | None = None,
    safety_critic_agent: Any | None = None,
    retry_config: RetryConfig | None = None,
) -> Workflow:
    """Build a fresh ADK 2.x itinerary_planning_workflow graph with isolated node instances."""
    scout_node = (
        trail_scout_agent if trail_scout_agent is not None else _build_trail_scout_agent()
    )
    gear_node = (
        gear_and_safety_agent
        if gear_and_safety_agent is not None
        else _build_gear_and_safety_agent()
    )
    architect_node = (
        itinerary_architect_agent
        if itinerary_architect_agent is not None
        else _build_itinerary_architect_agent()
    )
    critic_node = (
        safety_critic_agent if safety_critic_agent is not None else _build_safety_critic_agent()
    )
    merge_trip_research = JoinNode(name="merge_trip_research")

    return Workflow(
        name="itinerary_planning_workflow",
        description=(
            "Plans and safety-audits a multi-day Cascadia Synthetic Parks backcountry "
            "itinerary using parallel trail scouting and gear/Leave-No-Trace research, "
            "Pro-tier itinerary synthesis, and a bounded safety critic revision loop."
        ),
        input_schema=TripPlanRequest,
        output_schema=ApprovedTripPackage,
        retry_config=(
            retry_config
            if retry_config is not None
            else RetryConfig(max_attempts=3, initial_delay=1.0, backoff_factor=2.0)
        ),
        edges=[
            (START, (scout_node, gear_node)),
            ((scout_node, gear_node), merge_trip_research),
            (merge_trip_research, architect_node),
            (architect_node, critic_node),
            (critic_node, evaluate_audit_route),
            (
                evaluate_audit_route,
                {
                    "revise": architect_node,
                    "approved": package_itinerary_output,
                    DEFAULT_ROUTE: package_itinerary_output,
                },
            ),
        ],
    )


# Standalone module-level instances for direct inspection or isolated testing.
# Coordinator assembly in app/agent.py calls the factories above to guarantee one parent per agent.
trail_lookup_agent: LlmAgent = build_trail_lookup_agent()
permit_concierge_agent: LlmAgent = build_permit_concierge_agent()
itinerary_planning_workflow: Workflow = build_itinerary_planning_workflow()

__all__ = [
    "MAX_ITINERARY_REVISIONS",
    "build_itinerary_planning_workflow",
    "build_permit_concierge_agent",
    "build_trail_lookup_agent",
    "evaluate_audit_route",
    "itinerary_planning_workflow",
    "package_itinerary_output",
    "permit_concierge_agent",
    "trail_lookup_agent",
]
