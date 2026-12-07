"""Runner-wide observability plugin capturing correlated intent vs. outcome events."""

from __future__ import annotations

import time
from typing import Any
from uuid import uuid4

from google.adk.agents.callback_context import CallbackContext
from google.adk.agents.invocation_context import InvocationContext
from google.adk.models import LlmRequest, LlmResponse
from google.adk.plugins.base_plugin import BasePlugin
from google.adk.tools.base_tool import BaseTool
from google.adk.tools.tool_context import ToolContext
from opentelemetry import trace

from app.observability.logging import get_logger
from app.observability.tracing import set_trailwise_span_attributes

logger = get_logger(__name__)


class TrailWiseObservabilityPlugin(BasePlugin):
    """Logs paired intent and outcome events for every LLM and tool invocation."""

    def __init__(self) -> None:
        super().__init__(name="trailwise_observability_plugin")
        self._inflight_tools: dict[str, dict[str, Any]] = {}
        self._inflight_llms: dict[tuple[str, str], dict[str, Any]] = {}

    def _tool_call_key(
        self,
        tool: BaseTool,
        tool_context: ToolContext,
        tool_args: dict[str, Any],
    ) -> str:
        if getattr(tool_context, "function_call_id", None):
            return str(tool_context.function_call_id)
        return (
            f"{tool_context.invocation_id}:{tool_context.agent_name}:"
            f"{tool.name}:{id(tool_args)}"
        )

    @staticmethod
    def _session_id(context: Any) -> str:
        session = getattr(context, "session", None)
        return str(getattr(session, "id", "unknown_session"))

    async def before_tool_callback(
        self,
        *,
        tool: BaseTool,
        tool_args: dict[str, Any],
        tool_context: ToolContext,
    ) -> dict[str, Any] | None:
        intent_id = str(uuid4())
        call_key = self._tool_call_key(tool, tool_context, tool_args)
        self._inflight_tools[call_key] = {
            "intent_id": intent_id,
            "start_ns": time.perf_counter_ns(),
            "tool_name": tool.name,
            "invocation_id": tool_context.invocation_id,
            "agent_name": tool_context.agent_name,
            "session_id": self._session_id(tool_context),
        }
        set_trailwise_span_attributes(
            trace.get_current_span(),
            agent_name=tool_context.agent_name,
            intent_id=intent_id,
        )
        logger.info(
            "tool_intent",
            agent_name=tool_context.agent_name,
            session_id=self._session_id(tool_context),
            invocation_id=tool_context.invocation_id,
            intent_id=intent_id,
            function_call_id=call_key,
            tool_name=tool.name,
            intended_args=tool_args,
            latency_ms=None,
            status="intended",
        )
        return None

    async def after_tool_callback(
        self,
        *,
        tool: BaseTool,
        tool_args: dict[str, Any],
        tool_context: ToolContext,
        result: dict[str, Any],
    ) -> dict[str, Any] | None:
        call_key = self._tool_call_key(tool, tool_context, tool_args)
        meta = self._inflight_tools.pop(call_key, None)
        intent_id = meta["intent_id"] if meta else str(uuid4())
        latency_ms = (
            round((time.perf_counter_ns() - meta["start_ns"]) / 1_000_000, 2)
            if meta
            else None
        )
        actions = getattr(tool_context, "actions", None)
        requested_confirmations = getattr(actions, "requested_tool_confirmations", None)
        hitl_paused = bool(requested_confirmations)
        confirmation = getattr(tool_context, "tool_confirmation", None)
        hitl_confirmed = (
            bool(getattr(confirmation, "confirmed", False))
            if confirmation is not None
            else None
        )

        if hitl_paused:
            outcome_status = "paused_hitl"
        elif isinstance(result, dict) and result.get("status") == "error":
            outcome_status = "error"
        else:
            outcome_status = "success"

        set_trailwise_span_attributes(
            trace.get_current_span(),
            agent_name=tool_context.agent_name,
            intent_id=intent_id,
            hitl_paused=True if hitl_paused else None,
            hitl_confirmed=hitl_confirmed,
        )
        logger.info(
            "tool_outcome",
            agent_name=tool_context.agent_name,
            session_id=self._session_id(tool_context),
            invocation_id=tool_context.invocation_id,
            intent_id=intent_id,
            function_call_id=call_key,
            tool_name=tool.name,
            outcome_status=outcome_status,
            hitl_paused=hitl_paused,
            hitl_confirmed=hitl_confirmed,
            error_code=result.get("error_code") if isinstance(result, dict) else None,
            outcome_summary=result,
            latency_ms=latency_ms,
            status=outcome_status,
        )
        return None

    async def on_tool_error_callback(
        self,
        *,
        tool: BaseTool,
        tool_args: dict[str, Any],
        tool_context: ToolContext,
        error: Exception,
    ) -> dict[str, Any] | None:
        call_key = self._tool_call_key(tool, tool_context, tool_args)
        meta = self._inflight_tools.pop(call_key, None)
        intent_id = meta["intent_id"] if meta else str(uuid4())
        latency_ms = (
            round((time.perf_counter_ns() - meta["start_ns"]) / 1_000_000, 2)
            if meta
            else None
        )
        logger.error(
            "tool_outcome",
            agent_name=tool_context.agent_name,
            session_id=self._session_id(tool_context),
            invocation_id=tool_context.invocation_id,
            intent_id=intent_id,
            function_call_id=call_key,
            tool_name=tool.name,
            outcome_status="exception_recovered",
            error_code="UNEXPECTED_TOOL_ERROR",
            exception_type=type(error).__name__,
            latency_ms=latency_ms,
            status="exception_recovered",
        )
        return None

    async def before_model_callback(
        self,
        *,
        callback_context: CallbackContext,
        llm_request: LlmRequest,
    ) -> LlmResponse | None:
        intent_id = str(uuid4())
        llm_key = (callback_context.invocation_id, callback_context.agent_name)
        model_name = getattr(llm_request, "model", None) or "unknown_model"
        self._inflight_llms[llm_key] = {
            "intent_id": intent_id,
            "start_ns": time.perf_counter_ns(),
            "model": model_name,
        }
        set_trailwise_span_attributes(
            trace.get_current_span(),
            agent_name=callback_context.agent_name,
            intent_id=intent_id,
        )
        logger.info(
            "llm_intent",
            agent_name=callback_context.agent_name,
            session_id=self._session_id(callback_context),
            invocation_id=callback_context.invocation_id,
            intent_id=intent_id,
            model=model_name,
            message_count=len(llm_request.contents or []),
            latency_ms=None,
            status="intended",
        )
        return None

    async def after_model_callback(
        self,
        *,
        callback_context: CallbackContext,
        llm_response: LlmResponse,
    ) -> LlmResponse | None:
        llm_key = (callback_context.invocation_id, callback_context.agent_name)
        meta = self._inflight_llms.pop(llm_key, None)
        intent_id = meta["intent_id"] if meta else str(uuid4())
        latency_ms = (
            round((time.perf_counter_ns() - meta["start_ns"]) / 1_000_000, 2)
            if meta
            else None
        )
        usage = getattr(llm_response, "usage_metadata", None)
        logger.info(
            "llm_outcome",
            agent_name=callback_context.agent_name,
            session_id=self._session_id(callback_context),
            invocation_id=callback_context.invocation_id,
            intent_id=intent_id,
            model=meta["model"] if meta else "unknown_model",
            prompt_tokens=getattr(usage, "prompt_token_count", 0) if usage else 0,
            candidate_tokens=getattr(usage, "candidates_token_count", 0) if usage else 0,
            thought_tokens=getattr(usage, "thoughts_token_count", 0) if usage else 0,
            cached_tokens=getattr(usage, "cached_content_token_count", 0) if usage else 0,
            latency_ms=latency_ms,
            status="success",
        )
        return None

    async def on_model_error_callback(
        self,
        *,
        callback_context: CallbackContext,
        llm_request: LlmRequest,
        error: Exception,
    ) -> LlmResponse | None:
        llm_key = (callback_context.invocation_id, callback_context.agent_name)
        meta = self._inflight_llms.pop(llm_key, None)
        intent_id = meta["intent_id"] if meta else str(uuid4())
        latency_ms = (
            round((time.perf_counter_ns() - meta["start_ns"]) / 1_000_000, 2)
            if meta
            else None
        )
        logger.error(
            "llm_outcome",
            agent_name=callback_context.agent_name,
            session_id=self._session_id(callback_context),
            invocation_id=callback_context.invocation_id,
            intent_id=intent_id,
            model=(
                meta["model"]
                if meta
                else (getattr(llm_request, "model", None) or "unknown_model")
            ),
            exception_type=type(error).__name__,
            latency_ms=latency_ms,
            status="error",
        )
        return None

    async def after_run_callback(
        self,
        *,
        invocation_context: InvocationContext,
    ) -> None:
        """Defensively sweep any short-circuited in-flight entries for this invocation."""
        inv_id = invocation_context.invocation_id
        for llm_key in [k for k in self._inflight_llms if k[0] == inv_id]:
            self._inflight_llms.pop(llm_key, None)
        for tool_key in [
            k
            for k, meta in self._inflight_tools.items()
            if meta.get("invocation_id") == inv_id
        ]:
            meta = self._inflight_tools.pop(tool_key, None)
            if meta is None:
                continue
            latency_ms = round((time.perf_counter_ns() - meta["start_ns"]) / 1_000_000, 2)
            logger.warning(
                "tool_outcome",
                agent_name=meta.get("agent_name", "unknown_agent"),
                session_id=meta.get("session_id", self._session_id(invocation_context)),
                invocation_id=inv_id,
                intent_id=meta["intent_id"],
                function_call_id=tool_key,
                tool_name=meta["tool_name"],
                outcome_status="blocked",
                error_code="TOOL_BLOCKED_OR_SHORT_CIRCUITED",
                latency_ms=latency_ms,
                status="blocked",
            )
