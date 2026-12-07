"""Root TrailWise coordinator agent, async memory hooks, and ADK 2.x App container."""

from __future__ import annotations

import asyncio
import copy
from typing import Any

from google.adk.agents import LlmAgent
from google.adk.agents.callback_context import CallbackContext
from google.adk.apps.app import App, EventsCompactionConfig, ResumabilityConfig
from google.adk.apps.llm_event_summarizer import LlmEventSummarizer
from google.adk.plugins.base_plugin import BasePlugin
from google.adk.plugins.context_filter_plugin import ContextFilterPlugin
from google.adk.tools.load_memory_tool import LoadMemoryTool
from google.adk.tools.preload_memory_tool import PreloadMemoryTool
from opentelemetry import trace

from app.config import (
    COMPACTION_MODEL,
    ENABLE_EXPLICIT_CONTEXT_CACHE,
    FAST_MODEL,
    build_context_cache_config,
    build_fast_generate_content_config,
    build_gemini_model,
)
from app.observability.logging import get_logger
from app.observability.tracing import set_trailwise_span_attributes
from app.plugins.observability_plugin import TrailWiseObservabilityPlugin
from app.plugins.safety_plugin import TrailWiseSafetyPlugin
from app.prompts import COORDINATOR_DYNAMIC_INSTRUCTION, TRAILWISE_CONSTITUTION
from app.security.pii_redactor import get_pii_redactor
from app.workflow import (
    build_itinerary_planning_workflow,
    build_permit_concierge_agent,
    build_trail_lookup_agent,
)

logger = get_logger(__name__)

DEFAULT_HIKING_PROFILE: dict[str, Any] = {
    "experience_level": "moderate",
    "max_daily_miles": 10.0,
    "dog_friendly": False,
    "dietary_notes": "",
}

_BACKGROUND_MEMORY_TASKS: set[asyncio.Task[None]] = set()


def initialize_session_state(callback_context: CallbackContext) -> None:
    """Initialize all six canonical TrailWise state keys before Turn 1 executes."""
    state = callback_context.state
    if "user:hiking_profile" not in state:
        state["user:hiking_profile"] = dict(DEFAULT_HIKING_PROFILE)
    if "user:last_visited_park" not in state:
        state["user:last_visited_park"] = ""
    if "app:park_season_mode" not in state:
        state["app:park_season_mode"] = "shoulder_season"
    if "pending_permit_request_id" not in state:
        state["pending_permit_request_id"] = ""
    if "temp:active_itinerary_id" not in state:
        state["temp:active_itinerary_id"] = ""
    if "temp:revision_count" not in state:
        state["temp:revision_count"] = 0

    set_trailwise_span_attributes(
        trace.get_current_span(),
        agent_name=callback_context.agent_name,
    )


def schedule_async_memory_consolidation(callback_context: CallbackContext) -> None:
    """Schedule non-blocking, deep-copied, PII-scrubbed background memory persistence."""
    session = getattr(callback_context, "session", None)
    events = getattr(session, "events", None) or []
    invocation_id = callback_context.invocation_id
    turn_events = [e for e in events if getattr(e, "invocation_id", None) == invocation_id]
    if not turn_events:
        return

    # 1. Immutable deep copy prevents concurrent-mutation races across rapid turns.
    redacted_events = copy.deepcopy(turn_events)
    redactor = get_pii_redactor()
    total_redacted = 0

    # 2. Pre-write PII scrubbing guarantees raw contact data never reaches MemoryService.
    try:
        for event in redacted_events:
            content = getattr(event, "content", None)
            parts = getattr(content, "parts", None) or []
            for part in parts:
                text = getattr(part, "text", None)
                if text:
                    scrubbed, hits = redactor.redact_text(text)
                    part.text = scrubbed
                    total_redacted += hits
                func_call = getattr(part, "function_call", None)
                if func_call is not None and isinstance(getattr(func_call, "args", None), dict):
                    scrubbed_args, hits = redactor.redact_mapping(func_call.args)
                    func_call.args = scrubbed_args
                    total_redacted += hits
                func_resp = getattr(part, "function_response", None)
                if func_resp is not None and isinstance(
                    getattr(func_resp, "response", None), dict
                ):
                    scrubbed_resp, hits = redactor.redact_mapping(func_resp.response)
                    func_resp.response = scrubbed_resp
                    total_redacted += hits
    except Exception as exc:
        logger.warning(
            "memory_redaction_aborted",
            agent_name=callback_context.agent_name,
            session_id=str(getattr(session, "id", "unknown_session")),
            invocation_id=invocation_id,
            error_type=type(exc).__name__,
            status="error",
        )
        return

    if total_redacted > 0:
        set_trailwise_span_attributes(
            trace.get_current_span(),
            agent_name=callback_context.agent_name,
            pii_redacted_count=total_redacted,
        )

    session_id = str(getattr(session, "id", "unknown_session"))
    logger.info(
        "memory_consolidation_scheduled",
        agent_name=callback_context.agent_name,
        session_id=session_id,
        invocation_id=invocation_id,
        event_count=len(redacted_events),
        pii_redacted_count=total_redacted,
        status="intended",
    )

    async def _run() -> None:
        try:
            # 3. Persist scrubbed turn events only (never raw add_session_to_memory).
            await callback_context.add_events_to_memory(events=redacted_events)
        except Exception as exc:
            logger.warning(
                "memory_consolidation_failed",
                agent_name=callback_context.agent_name,
                session_id=session_id,
                invocation_id=invocation_id,
                error_type=type(exc).__name__,
                status="error",
            )

    # 4. Tracked background task with done_callback cleanup + shutdown drain helper.
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        logger.warning(
            "memory_consolidation_skipped_no_event_loop",
            agent_name=callback_context.agent_name,
            session_id=session_id,
            invocation_id=invocation_id,
            status="error",
        )
        return

    task = loop.create_task(_run())
    _BACKGROUND_MEMORY_TASKS.add(task)
    task.add_done_callback(_BACKGROUND_MEMORY_TASKS.discard)


async def drain_background_memory_tasks(timeout: float = 5.0) -> None:
    """Await any pending background memory consolidation tasks during shutdown or tests."""
    pending = list(_BACKGROUND_MEMORY_TASKS)
    if not pending:
        return
    await asyncio.wait(pending, timeout=timeout)


def build_trailwise_coordinator(
    *,
    model: Any | None = None,
    workflow_tool: Any | None = None,
    lookup_agent: LlmAgent | None = None,
    permit_agent: LlmAgent | None = None,
) -> LlmAgent:
    """Create a fresh TrailWise root coordinator with isolated child agent instances."""
    itinerary_workflow = (
        workflow_tool if workflow_tool is not None else build_itinerary_planning_workflow()
    )
    trail_lookup = lookup_agent if lookup_agent is not None else build_trail_lookup_agent()
    permit_concierge = (
        permit_agent if permit_agent is not None else build_permit_concierge_agent()
    )

    coordinator_tools: list[Any] = [
        PreloadMemoryTool(),
        LoadMemoryTool(),
        itinerary_workflow,
    ]
    return LlmAgent(
        name="trailwise_coordinator",
        description=(
            "Root TrailWise Backcountry Trip and Permit Concierge Agent for the "
            "synthetic Cascadia Synthetic Parks network."
        ),
        model=model if model is not None else build_gemini_model(FAST_MODEL),
        generate_content_config=build_fast_generate_content_config(),
        static_instruction=TRAILWISE_CONSTITUTION,
        instruction=COORDINATOR_DYNAMIC_INSTRUCTION,
        tools=coordinator_tools,
        sub_agents=[
            trail_lookup,
            permit_concierge,
        ],
        before_agent_callback=initialize_session_state,
        after_agent_callback=schedule_async_memory_consolidation,
    )


def build_trailwise_app(
    *,
    root_agent: LlmAgent | None = None,
    plugins: list[BasePlugin] | None = None,
    enable_explicit_context_cache: bool | None = None,
) -> App:
    """Wrap the TrailWise root coordinator inside the ADK 2.x App container.

    Plugin order is significant: ``TrailWiseObservabilityPlugin`` MUST precede
    ``TrailWiseSafetyPlugin`` so observability records ``tool_outcome`` with
    ``status="exception_recovered"`` and clears ``_inflight_tools`` before safety
    short-circuits ``on_tool_error_callback`` with a guided ``ToolErrorResponse``.
    """
    resolved_root = root_agent if root_agent is not None else build_trailwise_coordinator()
    resolved_plugins: list[BasePlugin] = (
        plugins
        if plugins is not None
        else [
            TrailWiseObservabilityPlugin(),
            TrailWiseSafetyPlugin(),
            ContextFilterPlugin(num_invocations_to_keep=8),
        ]
    )
    cache_enabled = (
        ENABLE_EXPLICIT_CONTEXT_CACHE
        if enable_explicit_context_cache is None
        else enable_explicit_context_cache
    )
    return App(
        name="app",
        root_agent=resolved_root,
        resumability_config=ResumabilityConfig(is_resumable=True),
        events_compaction_config=EventsCompactionConfig(
            token_threshold=16000,
            event_retention_size=4,
            compaction_interval=6,
            overlap_size=2,
            summarizer=LlmEventSummarizer(llm=build_gemini_model(COMPACTION_MODEL)),
        ),
        context_cache_config=build_context_cache_config(enabled=cache_enabled),
        plugins=resolved_plugins,
    )


trailwise_coordinator: LlmAgent = build_trailwise_coordinator()
root_agent: LlmAgent = trailwise_coordinator
app: App = build_trailwise_app(root_agent=trailwise_coordinator)

__all__ = [
    "DEFAULT_HIKING_PROFILE",
    "app",
    "build_trailwise_app",
    "build_trailwise_coordinator",
    "drain_background_memory_tasks",
    "initialize_session_state",
    "root_agent",
    "schedule_async_memory_consolidation",
    "trailwise_coordinator",
]
