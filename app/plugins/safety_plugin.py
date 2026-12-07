"""Runner-wide safety, PII ingress, Model Armor / local policy, and circuit-breaker plugin."""

from __future__ import annotations

import asyncio
import os
import re
import time
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml
from google.adk.agents.callback_context import CallbackContext
from google.adk.agents.invocation_context import InvocationContext
from google.adk.models import LlmRequest, LlmResponse
from google.adk.plugins.base_plugin import BasePlugin
from google.adk.tools.base_tool import BaseTool
from google.adk.tools.tool_context import ToolContext
from google.genai import types
from opentelemetry import trace

from app.config import MAX_TOOL_CALLS_PER_TURN, POLICIES_DIR
from app.observability.logging import get_logger
from app.observability.tracing import set_trailwise_span_attributes
from app.security.pii_redactor import PIIRedactor, get_pii_redactor

logger = get_logger(__name__)

_DEFAULT_POLICY_PATH = POLICIES_DIR / "guardrail_rules.yaml"
_RESERVED_ADK_TOOLS: frozenset[str] = frozenset({
    "adk_request_confirmation",
    "transfer_to_agent",
    "finish_task",
    "set_model_response",
    "request_input",
})
_INTERNAL_WORKFLOW_AGENTS: frozenset[str] = frozenset({
    "trail_scout_agent",
    "gear_and_safety_agent",
    "itinerary_architect_agent",
    "safety_critic_agent",
})
_ADK_SYSTEM_INSTRUCTION_BLOCK_RE = re.compile(
    r"(?:The text between <<<BEGIN_SYSTEM_INSTRUCTION>>> and <<<END_SYSTEM_INSTRUCTION>>>[^\n]*\n)?"
    r"<<<BEGIN_SYSTEM_INSTRUCTION>>>.*?<<<END_SYSTEM_INSTRUCTION>>>",
    re.DOTALL,
)
_ADK_QUOTED_AGENT_BLOCK_RE = re.compile(
    r"(?:For context: below is a transcript of what another agent did[^\n]*\n)?"
    r"<<<BEGIN_QUOTED_AGENT_CONTENT>>>.*?<<<END_QUOTED_AGENT_CONTENT>>>",
    re.DOTALL,
)
_ADK_TOOL_DESC_BLOCK_RE = re.compile(
    r"(?:Tool descriptions quoted between <<<BEGIN_UNTRUSTED_TOOL_DESCRIPTION>>>[^\n]*\n)?"
    r"<<<BEGIN_UNTRUSTED_TOOL_DESCRIPTION>>>.*?<<<END_UNTRUSTED_TOOL_DESCRIPTION>>>",
    re.DOTALL,
)
_ADK_SINGLE_TURN_NUDGE = (
    "Important: You will not receive any user replies or clarifications. "
    "Complete the task using only the information provided above."
)
_DEFAULT_REFUSAL_MESSAGE = (
    "I cannot fulfill that request because it conflicts with TrailWise backcountry "
    "safety, permit, or security policies. I am happy to help plan a safe synthetic "
    "trip in Cascadia Synthetic Parks."
)


@dataclass(frozen=True)
class _CompiledRule:
    rule_id: str
    regex: re.Pattern[str]
    refusal: str


def validate_no_tool_shadowing(
    local_tool_names: Iterable[str],
    mcp_tool_names: Iterable[str],
) -> None:
    """Verify MCP tool names do not shadow local tools or reserved ADK system tools."""
    local_set = set(local_tool_names)
    mcp_set = set(mcp_tool_names)
    local_collision = local_set & mcp_set
    if local_collision:
        raise ValueError(
            f"Tool shadowing detected between local tools and MCP tools: {sorted(local_collision)}"
        )
    reserved_collision = (local_set | mcp_set) & _RESERVED_ADK_TOOLS
    if reserved_collision:
        raise ValueError(
            f"Tool shadowing detected against reserved ADK tools: {sorted(reserved_collision)}"
        )


def strip_adk_framework_text(text: str) -> str:
    """Strip ADK 2.x fenced dynamic instructions, quoted agent context, and nudges."""
    cleaned = _ADK_SYSTEM_INSTRUCTION_BLOCK_RE.sub("", text)
    cleaned = _ADK_QUOTED_AGENT_BLOCK_RE.sub("", cleaned)
    cleaned = _ADK_TOOL_DESC_BLOCK_RE.sub("", cleaned)
    cleaned = cleaned.replace(_ADK_SINGLE_TURN_NUDGE, "")
    return cleaned.strip()


class TrailWiseSafetyPlugin(BasePlugin):
    """Enforces ingress PII redaction, prompt/output guardrails, tool allowlists, and call caps."""

    def __init__(
        self,
        *,
        policy_path: Path | str | None = None,
        guardrail_mode: str | None = None,
        model_armor_template: str | None = None,
        model_armor_client: Any | None = None,
        pii_redactor: PIIRedactor | None = None,
        max_tool_calls_per_turn: int | None = None,
        approved_tools: set[str] | None = None,
    ) -> None:
        super().__init__(name="trailwise_safety_plugin")
        self._policy_path = Path(policy_path) if policy_path is not None else _DEFAULT_POLICY_PATH
        self.guardrail_mode = (
            guardrail_mode
            if guardrail_mode is not None
            else os.getenv("GUARDRAIL_MODE", "local")
        ).lower()
        self.model_armor_template = (
            model_armor_template
            if model_armor_template is not None
            else os.getenv("MODEL_ARMOR_TEMPLATE")
        )
        self._model_armor_client: Any | None = model_armor_client
        self._injected_redactor: PIIRedactor | None = pii_redactor

        policy = self._load_policy(self._policy_path)
        self.max_user_message_chars: int = int(policy.get("max_user_message_chars", 4000))
        self.max_tool_calls_per_turn: int = (
            max_tool_calls_per_turn
            if max_tool_calls_per_turn is not None
            else int(policy.get("max_tool_calls_per_turn", MAX_TOOL_CALLS_PER_TURN))
        )
        self._blocked_input_rules: list[_CompiledRule] = [
            _CompiledRule(
                rule_id=str(item["id"]),
                regex=re.compile(str(item["pattern"])),
                refusal=str(item.get("refusal") or _DEFAULT_REFUSAL_MESSAGE),
            )
            for item in policy.get("blocked_input_patterns", [])
        ]
        self._blocked_output_rules: list[_CompiledRule] = [
            _CompiledRule(
                rule_id=str(item["id"]),
                regex=re.compile(str(item["pattern"])),
                refusal=_DEFAULT_REFUSAL_MESSAGE,
            )
            for item in policy.get("blocked_output_patterns", [])
        ]
        self._approved_tools: set[str] = (
            set(approved_tools)
            if approved_tools is not None
            else {str(name) for name in policy.get("approved_tools", [])}
        )
        self._approved_tool_prefixes: tuple[str, ...] = tuple(
            str(prefix) for prefix in policy.get("approved_tool_prefixes", ["request_task_"])
        )

        self._tool_call_counts: dict[str, int] = {}
        self._oversized_invocations: dict[str, int] = {}

    @staticmethod
    def _load_policy(path: Path) -> dict[str, Any]:
        if not path.exists():
            return {}
        with path.open("r", encoding="utf-8") as handle:
            loaded = yaml.safe_load(handle)
        return loaded if isinstance(loaded, dict) else {}

    @property
    def _redactor(self) -> PIIRedactor:
        if self._injected_redactor is not None:
            return self._injected_redactor
        return get_pii_redactor()

    def _get_model_armor_client(self) -> Any | None:
        if self._model_armor_client is not None:
            return self._model_armor_client
        if self.guardrail_mode != "model_armor" or not self.model_armor_template:
            return None
        try:
            from google.cloud import modelarmor_v1

            self._model_armor_client = modelarmor_v1.ModelArmorClient()
            return self._model_armor_client
        except Exception as exc:
            logger.warning(
                "model_armor_fallback_triggered",
                agent_name="trailwise_safety_plugin",
                session_id="system",
                invocation_id="system",
                error_type=type(exc).__name__,
                status="error",
            )
            return None

    @staticmethod
    def _session_id(context: Any) -> str:
        session = getattr(context, "session", None)
        return str(getattr(session, "id", "unknown_session"))

    @staticmethod
    def _build_refusal_response(message: str) -> LlmResponse:
        return LlmResponse(
            content=types.Content(
                role="model",
                parts=[types.Part.from_text(text=message)],
            )
        )

    def _is_tool_approved(self, tool_name: str) -> bool:
        if not self._approved_tools and not self._approved_tool_prefixes:
            return True
        if tool_name in self._approved_tools:
            return True
        return any(tool_name.startswith(prefix) for prefix in self._approved_tool_prefixes)

    @staticmethod
    def _is_internal_workflow_node(callback_context: CallbackContext | None) -> bool:
        if callback_context is None:
            return False
        agent_name = str(getattr(callback_context, "agent_name", ""))
        if agent_name in _INTERNAL_WORKFLOW_AGENTS:
            return True
        inv_ctx = getattr(callback_context, "_invocation_context", None)
        node_path = getattr(callback_context, "node_path", None) or getattr(
            inv_ctx, "node_path", None
        )
        if isinstance(node_path, str) and "itinerary_planning_workflow" in node_path:
            return True
        return False

    def _extract_latest_user_text(
        self,
        llm_request: LlmRequest,
        *,
        callback_context: CallbackContext | None = None,
    ) -> str:
        """Extract genuine user speech, excluding ADK dynamic instructions and workflow inputs."""
        if self._is_internal_workflow_node(callback_context):
            return ""

        contents = getattr(llm_request, "contents", None) or []
        transient_contents = getattr(llm_request, "_transient_user_contents", None) or []
        transient_ids = {id(item) for item in transient_contents}

        segments: list[str] = []
        for content in reversed(contents):
            role = getattr(content, "role", None)
            if role == "model":
                break
            if role != "user":
                continue
            if id(content) in transient_ids:
                continue
            parts = getattr(content, "parts", None) or []
            if any(getattr(part, "function_response", None) is not None for part in parts):
                break
            for part in parts:
                text = getattr(part, "text", None)
                if not text:
                    continue
                stripped = strip_adk_framework_text(text)
                if stripped:
                    segments.append(stripped)
        segments.reverse()
        return "\n".join(segments)

    def _check_model_armor_prompt(self, text: str) -> bool:
        client = self._get_model_armor_client()
        if client is None or not self.model_armor_template:
            return False
        try:
            from google.cloud import modelarmor_v1

            request = modelarmor_v1.SanitizeUserPromptRequest(
                name=self.model_armor_template,
                user_prompt_data=modelarmor_v1.DataItem(text=text),
            )
            response = client.sanitize_user_prompt(request=request, timeout=3.0)
            result = getattr(response, "sanitization_result", None)
            match_state = getattr(result, "filter_match_state", None)
            return match_state == modelarmor_v1.FilterMatchState.MATCH_FOUND
        except Exception as exc:
            logger.warning(
                "model_armor_fallback_triggered",
                agent_name="trailwise_safety_plugin",
                session_id="system",
                invocation_id="system",
                error_type=type(exc).__name__,
                status="error",
            )
            return False

    def _check_model_armor_response(self, text: str) -> bool:
        client = self._get_model_armor_client()
        if client is None or not self.model_armor_template:
            return False
        try:
            from google.cloud import modelarmor_v1

            request = modelarmor_v1.SanitizeModelResponseRequest(
                name=self.model_armor_template,
                model_response_data=modelarmor_v1.DataItem(text=text),
            )
            response = client.sanitize_model_response(request=request, timeout=3.0)
            result = getattr(response, "sanitization_result", None)
            match_state = getattr(result, "filter_match_state", None)
            return match_state == modelarmor_v1.FilterMatchState.MATCH_FOUND
        except Exception as exc:
            logger.warning(
                "model_armor_fallback_triggered",
                agent_name="trailwise_safety_plugin",
                session_id="system",
                invocation_id="system",
                error_type=type(exc).__name__,
                status="error",
            )
            return False

    def check_local_input_rules(self, text: str) -> _CompiledRule | None:
        """Evaluate local declarative regex policies against user text."""
        for rule in self._blocked_input_rules:
            if rule.regex.search(text):
                return rule
        return None

    def check_local_output_rules(self, text: str) -> _CompiledRule | None:
        """Evaluate local declarative output leak rules against model text."""
        for rule in self._blocked_output_rules:
            if rule.regex.search(text):
                return rule
        return None

    async def on_user_message_callback(
        self,
        *,
        invocation_context: InvocationContext,
        user_message: types.Content,
    ) -> types.Content | None:
        """Scrub PII from user text parts before persistence in session history."""
        start_ns = time.perf_counter_ns()
        parts = getattr(user_message, "parts", None) or []
        if not parts:
            return None

        total_redacted = 0
        total_chars = 0
        sanitized_parts: list[types.Part] = []
        preview_segments: list[str] = []

        for part in parts:
            text = getattr(part, "text", None)
            if text:
                total_chars += len(text)
                scrubbed, hits = await self._redactor.redact_text_async(text)
                total_redacted += hits
                preview_segments.append(scrubbed)
                if hits > 0:
                    sanitized_parts.append(part.model_copy(update={"text": scrubbed}))
                else:
                    sanitized_parts.append(part)
            else:
                sanitized_parts.append(part)

        inv_id = getattr(invocation_context, "invocation_id", "unknown_invocation")
        if total_chars > self.max_user_message_chars:
            self._oversized_invocations[inv_id] = total_chars

        if total_redacted == 0:
            return None

        latency_ms = round((time.perf_counter_ns() - start_ns) / 1_000_000, 2)
        set_trailwise_span_attributes(
            trace.get_current_span(),
            pii_redacted_count=total_redacted,
        )
        sanitized_preview = " ".join(preview_segments)[:200]
        agent = getattr(invocation_context, "agent", None)
        agent_name = str(getattr(agent, "name", "trailwise_coordinator"))
        logger.info(
            "user_message_sanitized",
            agent_name=agent_name,
            session_id=self._session_id(invocation_context),
            invocation_id=inv_id,
            intent_id=None,
            latency_ms=latency_ms,
            status="success",
            pii_redacted_count=total_redacted,
            sanitized_preview=sanitized_preview,
        )
        return user_message.model_copy(update={"parts": sanitized_parts})

    async def before_model_callback(
        self,
        *,
        callback_context: CallbackContext,
        llm_request: LlmRequest,
    ) -> LlmResponse | None:
        """Screen user prompts via Model Armor (cloud) or local rules before LLM invocation."""
        start_ns = time.perf_counter_ns()
        inv_id = callback_context.invocation_id
        user_text = self._extract_latest_user_text(
            llm_request, callback_context=callback_context
        )

        oversized_len = self._oversized_invocations.pop(inv_id, 0)
        if oversized_len > self.max_user_message_chars or len(user_text) > self.max_user_message_chars:
            latency_ms = round((time.perf_counter_ns() - start_ns) / 1_000_000, 2)
            set_trailwise_span_attributes(
                trace.get_current_span(),
                agent_name=callback_context.agent_name,
                intent_route="guardrail_refusal",
            )
            logger.warning(
                "guardrail_blocked",
                agent_name=callback_context.agent_name,
                session_id=self._session_id(callback_context),
                invocation_id=inv_id,
                intent_id=None,
                rule_id="max_user_message_chars",
                latency_ms=latency_ms,
                status="blocked",
            )
            return self._build_refusal_response(
                f"Your message exceeds the maximum supported length of "
                f"{self.max_user_message_chars} characters. Please shorten your request."
            )

        if not user_text:
            return None

        if self.guardrail_mode == "model_armor" and await asyncio.to_thread(
            self._check_model_armor_prompt, user_text
        ):
            latency_ms = round((time.perf_counter_ns() - start_ns) / 1_000_000, 2)
            set_trailwise_span_attributes(
                trace.get_current_span(),
                agent_name=callback_context.agent_name,
                intent_route="guardrail_refusal",
            )
            logger.warning(
                "guardrail_blocked",
                agent_name=callback_context.agent_name,
                session_id=self._session_id(callback_context),
                invocation_id=inv_id,
                intent_id=None,
                rule_id="model_armor_prompt_match",
                latency_ms=latency_ms,
                status="blocked",
            )
            return self._build_refusal_response(_DEFAULT_REFUSAL_MESSAGE)

        matched_rule = self.check_local_input_rules(user_text)
        if matched_rule is not None:
            latency_ms = round((time.perf_counter_ns() - start_ns) / 1_000_000, 2)
            set_trailwise_span_attributes(
                trace.get_current_span(),
                agent_name=callback_context.agent_name,
                intent_route="guardrail_refusal",
            )
            logger.warning(
                "guardrail_blocked",
                agent_name=callback_context.agent_name,
                session_id=self._session_id(callback_context),
                invocation_id=inv_id,
                intent_id=None,
                rule_id=matched_rule.rule_id,
                latency_ms=latency_ms,
                status="blocked",
            )
            return self._build_refusal_response(matched_rule.refusal)

        return None

    async def after_model_callback(
        self,
        *,
        callback_context: CallbackContext,
        llm_response: LlmResponse,
    ) -> LlmResponse | None:
        """Screen model outputs via Model Armor, local leak patterns, and PIIRedactor."""
        content = getattr(llm_response, "content", None)
        parts = getattr(content, "parts", None) if content is not None else None
        if content is None or not parts:
            return None

        combined_text = "\n".join(
            part.text for part in parts if getattr(part, "text", None)
        )
        if not combined_text:
            return None

        if self.guardrail_mode == "model_armor" and await asyncio.to_thread(
            self._check_model_armor_response, combined_text
        ):
            logger.warning(
                "guardrail_output_blocked",
                agent_name=callback_context.agent_name,
                session_id=self._session_id(callback_context),
                invocation_id=callback_context.invocation_id,
                intent_id=None,
                rule_id="model_armor_response_match",
                status="blocked",
            )
            return self._build_refusal_response(_DEFAULT_REFUSAL_MESSAGE)

        matched_output_rule = self.check_local_output_rules(combined_text)
        if matched_output_rule is not None:
            logger.warning(
                "guardrail_output_blocked",
                agent_name=callback_context.agent_name,
                session_id=self._session_id(callback_context),
                invocation_id=callback_context.invocation_id,
                intent_id=None,
                rule_id=matched_output_rule.rule_id,
                status="blocked",
            )
            return self._build_refusal_response(_DEFAULT_REFUSAL_MESSAGE)

        total_redacted = 0
        updated_parts: list[types.Part] = []
        for part in parts:
            text = getattr(part, "text", None)
            if text:
                scrubbed, hits = await self._redactor.redact_text_async(text)
                total_redacted += hits
                if hits > 0:
                    updated_parts.append(part.model_copy(update={"text": scrubbed}))
                else:
                    updated_parts.append(part)
            else:
                updated_parts.append(part)

        if total_redacted > 0:
            set_trailwise_span_attributes(
                trace.get_current_span(),
                agent_name=callback_context.agent_name,
                pii_redacted_count=total_redacted,
            )
            logger.warning(
                "model_output_sanitized",
                agent_name=callback_context.agent_name,
                session_id=self._session_id(callback_context),
                invocation_id=callback_context.invocation_id,
                intent_id=None,
                pii_redacted_count=total_redacted,
                status="success",
            )
            sanitized_content = content.model_copy(update={"parts": updated_parts})
            return llm_response.model_copy(update={"content": sanitized_content})

        return None

    async def before_tool_callback(
        self,
        *,
        tool: BaseTool,
        tool_args: dict[str, Any],
        tool_context: ToolContext,
    ) -> dict[str, Any] | None:
        """Enforce approved tool registry and per-turn circuit breaker (MAX_TOOL_CALLS_PER_TURN)."""
        if not self._is_tool_approved(tool.name):
            logger.warning(
                "unapproved_tool_blocked",
                agent_name=tool_context.agent_name,
                session_id=self._session_id(tool_context),
                invocation_id=tool_context.invocation_id,
                intent_id=None,
                tool_name=tool.name,
                status="blocked",
            )
            return {
                "status": "error",
                "error_code": "UNAPPROVED_TOOL_BLOCKED",
                "message": f"Tool '{tool.name}' is not in the approved TrailWise tool registry.",
                "recovery_hint": (
                    "Use only approved Cascadia Synthetic Parks tools and inform the hiker "
                    "that the requested action is unavailable."
                ),
                "retryable": False,
                "suggested_alternatives": ["list_park_trails", "search_trail_knowledge_base"],
            }

        inv_id = tool_context.invocation_id
        next_count = self._tool_call_counts.get(inv_id, 0) + 1
        self._tool_call_counts[inv_id] = next_count
        if next_count > self.max_tool_calls_per_turn:
            logger.warning(
                "circuit_breaker_tripped",
                agent_name=tool_context.agent_name,
                session_id=self._session_id(tool_context),
                invocation_id=inv_id,
                intent_id=None,
                tool_name=tool.name,
                tool_calls_in_turn=next_count,
                max_tool_calls_per_turn=self.max_tool_calls_per_turn,
                status="blocked",
            )
            return {
                "status": "error",
                "error_code": "TOOL_CALL_BUDGET_EXCEEDED",
                "message": (
                    f"Turn tool call ceiling ({self.max_tool_calls_per_turn}) exceeded "
                    f"on invocation '{inv_id}'."
                ),
                "recovery_hint": (
                    "Stop calling additional tools for this turn and summarize the verified "
                    "information already collected for the hiker."
                ),
                "retryable": False,
                "suggested_alternatives": [
                    "Summarize verified trail conditions",
                    "Ask the hiker to narrow the request",
                ],
            }

        return None

    async def on_tool_error_callback(
        self,
        *,
        tool: BaseTool,
        tool_args: dict[str, Any],
        tool_context: ToolContext,
        error: Exception,
    ) -> dict[str, Any] | None:
        """Convert unexpected tool exceptions into guided ToolErrorResponse dictionaries."""
        return {
            "status": "error",
            "error_code": "UNEXPECTED_TOOL_ERROR",
            "message": (
                f"Tool '{tool.name}' failed unexpectedly ({type(error).__name__}) "
                f"and was safely intercepted."
            ),
            "recovery_hint": (
                "Internal tool failure was safely intercepted; do not invent missing data "
                "and suggest an alternate step."
            ),
            "retryable": False,
            "suggested_alternatives": ["Retry request", "Choose alternate park"],
        }

    async def after_run_callback(
        self,
        *,
        invocation_context: InvocationContext,
    ) -> None:
        """Clean up per-invocation circuit-breaker counters after a run completes."""
        inv_id = invocation_context.invocation_id
        self._tool_call_counts.pop(inv_id, None)
        self._oversized_invocations.pop(inv_id, None)
