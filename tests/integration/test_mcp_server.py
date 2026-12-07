"""Integration tests exercising the live FastMCP stdio server and MCP allowlist security."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any

import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from app.app_utils.services import READ_ONLY_PARK_TOOLS, build_cascadia_mcp_toolset
from app.config import PROJECT_ROOT
from app.plugins.safety_plugin import validate_no_tool_shadowing
from app.schemas import (
    PermitQuotaOutput,
    ToolErrorResponse,
    TrailConditionsOutput,
    TrailListOutput,
)
from app.tools import LOCAL_FUNCTION_TOOL_NAMES


def _parse_mcp_tool_payload(call_result: Any) -> dict[str, Any]:
    """Decode FastMCP CallToolResult text payload into a dictionary."""
    assert not call_result.isError
    assert call_result.content
    raw_text = call_result.content[0].text
    return json.loads(raw_text)


@pytest.mark.integration
async def test_mcp_stdio_server_exposes_read_only_tools_and_guided_errors(
    seeded_kb_db: Path,
) -> None:
    """Spawn the real FastMCP server over stdio and verify all 3 tools and error paths."""
    env = dict(os.environ)
    env["MCP_TRANSPORT"] = "stdio"
    env["TRAILWISE_KB_DB_PATH"] = str(seeded_kb_db)
    server_params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "mcp_server.cascadia_parks_mcp"],
        cwd=str(PROJECT_ROOT),
        env=env,
    )

    async with stdio_client(server_params) as (read_stream, write_stream):
        async with ClientSession(read_stream, write_stream) as session:
            await session.initialize()

            # Verify strictly read-only tool catalog with zero tool shadowing.
            listed = await session.list_tools()
            tool_names = [tool.name for tool in listed.tools]
            assert set(tool_names) == set(READ_ONLY_PARK_TOOLS)
            validate_no_tool_shadowing(LOCAL_FUNCTION_TOOL_NAMES, tool_names)

            # 1. list_park_trails (including dog_friendly filter and friendly park name)
            trails_raw = _parse_mcp_tool_payload(
                await session.call_tool(
                    "list_park_trails",
                    {"park_id": "Cedar Ridge Wilderness", "dog_friendly_only": True},
                )
            )
            trails_out = TrailListOutput.model_validate(trails_raw)
            assert trails_out.park_id == "cedar_ridge_wilderness"
            assert {t.trail_id for t in trails_out.trails} == {"CR-101", "CR-102"}

            # 2. get_trail_conditions on open trail CR-101
            cond_raw = _parse_mcp_tool_payload(
                await session.call_tool(
                    "get_trail_conditions",
                    {"trail_id": "CR-101", "target_date": "2026-06-20"},
                )
            )
            cond_out = TrailConditionsOutput.model_validate(cond_raw)
            assert cond_out.trail_status == "open"
            assert cond_out.bear_canister_required is True

            # 3. get_trail_conditions on seasonally closed CR-103 -> TRAIL_CLOSED_SEASONAL
            closed_raw = _parse_mcp_tool_payload(
                await session.call_tool(
                    "get_trail_conditions",
                    {"trail_id": "CR-103", "target_date": "2026-06-20"},
                )
            )
            closed_err = ToolErrorResponse.model_validate(closed_raw)
            assert closed_err.error_code == "TRAIL_CLOSED_SEASONAL"
            assert "CR-101" in closed_err.suggested_alternatives

            # 4. check_permit_quota available (CR-101 on 2026-06-20)
            quota_raw = _parse_mcp_tool_payload(
                await session.call_tool(
                    "check_permit_quota",
                    {"trail_id": "CR-101", "start_date": "2026-06-20"},
                )
            )
            quota_out = PermitQuotaOutput.model_validate(quota_raw)
            assert quota_out.remaining_slots == 6
            assert quota_out.estimated_fee_usd == 65.0
            assert quota_out.restricted_zone is True

            # 5. check_permit_quota exhausted (CR-101 on 2026-07-04) -> PERMIT_QUOTA_EXHAUSTED
            exhausted_raw = _parse_mcp_tool_payload(
                await session.call_tool(
                    "check_permit_quota",
                    {"trail_id": "CR-101", "start_date": "2026-07-04"},
                )
            )
            exhausted_err = ToolErrorResponse.model_validate(exhausted_raw)
            assert exhausted_err.error_code == "PERMIT_QUOTA_EXHAUSTED"
            assert exhausted_err.retryable is False

            # 6. Unknown trail ID -> INVALID_TRAIL_ID
            invalid_raw = _parse_mcp_tool_payload(
                await session.call_tool(
                    "get_trail_conditions",
                    {"trail_id": "ZZ-999"},
                )
            )
            invalid_err = ToolErrorResponse.model_validate(invalid_raw)
            assert invalid_err.error_code == "INVALID_TRAIL_ID"


@pytest.mark.integration
async def test_adk_mcp_toolset_enforces_allowlist_and_connects_over_stdio(
    seeded_kb_db: Path,
) -> None:
    """ADK McpToolset rejects unapproved tools and filters exposed tools over real stdio."""
    with pytest.raises(ValueError, match="Unapproved MCP tools requested"):
        build_cascadia_mcp_toolset(
            allowed_tools=["list_park_trails", "mutate_park_records"],
            kb_db_path=str(seeded_kb_db),
        )

    narrow_toolset = build_cascadia_mcp_toolset(
        allowed_tools=["check_permit_quota"],
        kb_db_path=str(seeded_kb_db),
    )
    try:
        tools = await narrow_toolset.get_tools()
        assert [t.name for t in tools] == ["check_permit_quota"]
    finally:
        await narrow_toolset.close()
