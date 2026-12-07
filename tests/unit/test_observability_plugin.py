"""Unit tests for TrailWiseObservabilityPlugin correlation, HITL telemetry, and cleanup."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

from opentelemetry import trace
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from app.observability.tracing import build_mcp_trace_headers
from app.plugins.observability_plugin import TrailWiseObservabilityPlugin


def _fake_tool(name: str) -> Any:
    return SimpleNamespace(name=name)


def _fake_tool_context(
    *,
    agent_name: str = "trail_scout_agent",
    session_id: str = "sess_syn_01",
    invocation_id: str = "inv_syn_01",
    function_call_id: str | None = "fc_01",
    requested_confirmations: dict[str, Any] | None = None,
    tool_confirmation: Any = None,
) -> Any:
    actions = SimpleNamespace(requested_tool_confirmations=requested_confirmations or {})
    return SimpleNamespace(
        agent_name=agent_name,
        session=SimpleNamespace(id=session_id),
        invocation_id=invocation_id,
        function_call_id=function_call_id,
        actions=actions,
        tool_confirmation=tool_confirmation,
    )


def _fake_callback_context(
    *,
    agent_name: str = "trailwise_coordinator",
    session_id: str = "sess_syn_01",
    invocation_id: str = "inv_syn_01",
) -> Any:
    return SimpleNamespace(
        agent_name=agent_name,
        session=SimpleNamespace(id=session_id),
        invocation_id=invocation_id,
    )


async def test_parallel_tool_calls_correlate_independently_by_function_call_id(
    captured_json_logs: Any,
) -> None:
    """Overlapping parallel tool calls must keep separate intent_ids and pop cleanly."""
    plugin = TrailWiseObservabilityPlugin()
    tool_a = _fake_tool("get_trail_conditions")
    tool_b = _fake_tool("calculate_pack_weight_budget")
    ctx_a = _fake_tool_context(
        agent_name="trail_scout_agent",
        invocation_id="inv_parallel_1",
        function_call_id="fc_scout_001",
    )
    ctx_b = _fake_tool_context(
        agent_name="gear_and_safety_agent",
        invocation_id="inv_parallel_1",
        function_call_id="fc_gear_002",
    )

    await plugin.before_tool_callback(
        tool=tool_a, tool_args={"trail_id": "CR-101"}, tool_context=ctx_a
    )
    await plugin.before_tool_callback(
        tool=tool_b, tool_args={"num_days": 2}, tool_context=ctx_b
    )
    assert set(plugin._inflight_tools.keys()) == {"fc_scout_001", "fc_gear_002"}

    # Finish out of order (B before A) to verify race-free correlation.
    await plugin.after_tool_callback(
        tool=tool_b,
        tool_args={"num_days": 2},
        tool_context=ctx_b,
        result={"status": "success", "total_estimated_lbs": 22.0},
    )
    await plugin.after_tool_callback(
        tool=tool_a,
        tool_args={"trail_id": "CR-101"},
        tool_context=ctx_a,
        result={"status": "error", "error_code": "TRAIL_CLOSED_SEASONAL"},
    )
    assert plugin._inflight_tools == {}

    records = captured_json_logs()
    intents = {
        rec["function_call_id"]: rec for rec in records if rec["event"] == "tool_intent"
    }
    outcomes = {
        rec["function_call_id"]: rec for rec in records if rec["event"] == "tool_outcome"
    }
    assert set(intents.keys()) == {"fc_scout_001", "fc_gear_002"}
    assert set(outcomes.keys()) == {"fc_scout_001", "fc_gear_002"}

    assert intents["fc_scout_001"]["intent_id"] == outcomes["fc_scout_001"]["intent_id"]
    assert intents["fc_gear_002"]["intent_id"] == outcomes["fc_gear_002"]["intent_id"]
    assert intents["fc_scout_001"]["intent_id"] != intents["fc_gear_002"]["intent_id"]
    assert outcomes["fc_gear_002"]["status"] == "success"
    assert outcomes["fc_scout_001"]["status"] == "error"
    assert outcomes["fc_scout_001"]["error_code"] == "TRAIL_CLOSED_SEASONAL"
    assert outcomes["fc_gear_002"]["latency_ms"] is not None


async def test_hitl_pause_and_resume_telemetry_and_span_attributes(
    captured_json_logs: Any,
) -> None:
    """HITL pause sets status='paused_hitl'; resumed approval sets hitl_confirmed=True."""
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    tracer = provider.get_tracer("tests.unit.observability")

    plugin = TrailWiseObservabilityPlugin()
    tool = _fake_tool("reserve_backcountry_permit")

    with tracer.start_as_current_span("hitl_pause_span") as pause_span:
        ctx_pause = _fake_tool_context(
            agent_name="permit_concierge_agent",
            invocation_id="inv_hitl_1",
            function_call_id="fc_hitl_pause",
            requested_confirmations={"fc_hitl_pause": {"hint": "Confirm $65"}},
        )
        await plugin.before_tool_callback(
            tool=tool, tool_args={"trail_id": "CR-101"}, tool_context=ctx_pause
        )
        await plugin.after_tool_callback(
            tool=tool,
            tool_args={"trail_id": "CR-101"},
            tool_context=ctx_pause,
            result={"status": "pending"},
        )
        assert pause_span.is_recording()

    with tracer.start_as_current_span("hitl_resume_span"):
        ctx_resume = _fake_tool_context(
            agent_name="permit_concierge_agent",
            invocation_id="inv_hitl_2",
            function_call_id="fc_hitl_resume",
            tool_confirmation=SimpleNamespace(confirmed=True),
        )
        await plugin.before_tool_callback(
            tool=tool, tool_args={"trail_id": "CR-101"}, tool_context=ctx_resume
        )
        await plugin.after_tool_callback(
            tool=tool,
            tool_args={"trail_id": "CR-101"},
            tool_context=ctx_resume,
            result={"status": "success", "confirmation_code": "CR-SYN-4092"},
        )

    records = [r for r in captured_json_logs() if r["event"] == "tool_outcome"]
    by_fc = {r["function_call_id"]: r for r in records}
    assert by_fc["fc_hitl_pause"]["status"] == "paused_hitl"
    assert by_fc["fc_hitl_pause"]["hitl_paused"] is True
    assert by_fc["fc_hitl_resume"]["status"] == "success"
    assert by_fc["fc_hitl_resume"]["hitl_confirmed"] is True

    spans = {span.name: span.attributes for span in exporter.get_finished_spans()}
    assert spans["hitl_pause_span"] is not None
    assert spans["hitl_pause_span"].get("trailwise.hitl_paused") is True
    assert spans["hitl_resume_span"] is not None
    assert spans["hitl_resume_span"].get("trailwise.hitl_confirmed") is True


async def test_tool_error_llm_lifecycle_and_after_run_defensive_sweep(
    captured_json_logs: Any,
) -> None:
    """Tool errors, LLM intent/outcome pairs, and after_run cleanup leave zero stale entries."""
    plugin = TrailWiseObservabilityPlugin()
    tool = _fake_tool("search_trail_knowledge_base")
    ctx_err = _fake_tool_context(invocation_id="inv_err_1", function_call_id="fc_err_1")

    await plugin.before_tool_callback(tool=tool, tool_args={"query": "bear"}, tool_context=ctx_err)
    res = await plugin.on_tool_error_callback(
        tool=tool,
        tool_args={"query": "bear"},
        tool_context=ctx_err,
        error=RuntimeError("db locked"),
    )
    # Observability plugin must return None so SafetyPlugin can return ToolErrorResponse.
    assert res is None
    assert "fc_err_1" not in plugin._inflight_tools

    cb_ctx = _fake_callback_context(invocation_id="inv_llm_1")
    llm_req = SimpleNamespace(model="gemini-3.8-flash", contents=["hi"])
    llm_resp = SimpleNamespace(
        usage_metadata=SimpleNamespace(
            prompt_token_count=120,
            candidates_token_count=45,
            thoughts_token_count=10,
            cached_content_token_count=30,
        )
    )
    await plugin.before_model_callback(callback_context=cb_ctx, llm_request=llm_req)
    await plugin.after_model_callback(callback_context=cb_ctx, llm_response=llm_resp)
    assert plugin._inflight_llms == {}

    # Seed short-circuited entries for inv_orphan_1 and confirm after_run_callback sweeps them.
    ctx_orphan = _fake_tool_context(invocation_id="inv_orphan_1", function_call_id="fc_orphan")
    await plugin.before_tool_callback(tool=tool, tool_args={}, tool_context=ctx_orphan)
    cb_orphan = _fake_callback_context(invocation_id="inv_orphan_1")
    await plugin.before_model_callback(callback_context=cb_orphan, llm_request=llm_req)
    assert "fc_orphan" in plugin._inflight_tools
    assert ("inv_orphan_1", "trailwise_coordinator") in plugin._inflight_llms

    await plugin.after_run_callback(
        invocation_context=SimpleNamespace(invocation_id="inv_orphan_1")
    )
    assert plugin._inflight_tools == {}
    assert plugin._inflight_llms == {}

    records = captured_json_logs()
    llm_outcomes = [r for r in records if r["event"] == "llm_outcome"]
    assert len(llm_outcomes) == 1
    assert llm_outcomes[0]["prompt_tokens"] == 120
    assert llm_outcomes[0]["candidate_tokens"] == 45
    assert llm_outcomes[0]["thought_tokens"] == 10
    assert llm_outcomes[0]["cached_tokens"] == 30

    # Finding #12 regression: unclosed short-circuited tool emits a paired blocked tool_outcome.
    orphan_intents = [
        r
        for r in records
        if r["event"] == "tool_intent" and r.get("function_call_id") == "fc_orphan"
    ]
    orphan_outcomes = [
        r
        for r in records
        if r["event"] == "tool_outcome" and r.get("function_call_id") == "fc_orphan"
    ]
    assert len(orphan_intents) == 1
    assert len(orphan_outcomes) == 1
    assert orphan_outcomes[0]["intent_id"] == orphan_intents[0]["intent_id"]
    assert orphan_outcomes[0]["outcome_status"] == "blocked"
    assert orphan_outcomes[0]["status"] == "blocked"
    assert orphan_outcomes[0]["tool_name"] == "search_trail_knowledge_base"
    assert orphan_outcomes[0]["latency_ms"] is not None


def test_build_mcp_trace_headers_preserves_base_headers() -> None:
    """build_mcp_trace_headers copies base headers cleanly and injects trace context when active."""
    headers = build_mcp_trace_headers({"Authorization": "Bearer synthetic-oidc"})
    assert headers["Authorization"] == "Bearer synthetic-oidc"
    # Verify non-mutating copy and compatibility with active OpenTelemetry spans.
    tracer = trace.get_tracer("tests.unit.observability")
    with tracer.start_as_current_span("mcp_outbound"):
        propagated = build_mcp_trace_headers({"X-Custom": "1"})
        assert propagated["X-Custom"] == "1"
