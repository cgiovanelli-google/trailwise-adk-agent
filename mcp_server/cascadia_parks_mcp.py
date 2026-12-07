"""Strictly read-only FastMCP server for Cascadia Synthetic Parks trail and quota data.

Supports dual transport:
- Local development (`MCP_TRANSPORT=stdio`, default): runs over stdio against `data/trail_kb.db`.
- Cloud deployment (`MCP_TRANSPORT=streamable_http`): exposes Streamable HTTP at `/mcp`.
"""

from __future__ import annotations

import logging
import os
import sys
from typing import Any

from mcp.server.fastmcp import FastMCP

from app.app_utils.services import (
    ensure_kb_db_ready,
    query_park_trails,
    query_permit_quota,
    query_trail_conditions,
)


def _configure_stderr_logging() -> None:
    """Force all standard and structlog handlers onto stderr for clean stdio JSON-RPC framing."""
    level_name = os.getenv("MCP_LOG_LEVEL", "WARNING").upper()
    level = getattr(logging, level_name, logging.WARNING)
    logging.basicConfig(
        level=level,
        stream=sys.stderr,
        format="%(levelname)s %(name)s %(message)s",
        force=True,
    )
    for name in ("mcp", "mcp.server", "mcp.server.lowlevel.server"):
        mcp_logger = logging.getLogger(name)
        mcp_logger.setLevel(level)
        for handler in list(mcp_logger.handlers):
            if isinstance(handler, logging.StreamHandler):
                handler.setStream(sys.stderr)
    if os.getenv("MCP_TRANSPORT", "stdio").strip().lower() == "stdio":
        from app.observability.logging import configure_structured_logging

        configure_structured_logging(log_level=level_name, stream=sys.stderr)


logger = logging.getLogger(__name__)

_HOST = os.getenv("MCP_HOST", "0.0.0.0")
_PORT = int(os.getenv("PORT", os.getenv("MCP_PORT", "8081")))

mcp = FastMCP(
    name="cascadia_synthetic_parks",
    instructions=(
        "Strictly read-only MCP server for fictional Cascadia Synthetic Parks trail "
        "metadata, seasonal conditions, and backcountry permit quotas."
    ),
    host=_HOST,
    port=_PORT,
    streamable_http_path="/mcp",
    log_level="WARNING",
)


@mcp.tool()
async def list_park_trails(
    park_id: str,
    difficulty: str | None = None,
    dog_friendly_only: bool = False,
) -> dict[str, Any]:
    """List synthetic trails available in a Cascadia Synthetic Parks wilderness area.

    Use this read-only MCP tool to discover valid synthetic trail IDs, distances,
    elevation gains, difficulty ratings, dog-friendly flags, and alpine zone status.
    Do not use this tool to check weather advisories or reserve permits.

    Args:
        park_id: Synthetic park identifier ("cedar_ridge_wilderness",
            "misty_pine_loop", "granite_tarn_basin", or "all"). Friendly names
            such as "Cedar Ridge Wilderness" are normalized automatically.
        difficulty: Optional difficulty filter ("easy", "moderate", or "strenuous").
        dog_friendly_only: When True, returns only trails permitting leashed dogs.

    Returns:
        `TrailListOutput` dict (`status="success"`, `park_id`, `trails`) or
        `ToolErrorResponse` dict (`status="error"`, `error_code`, `message`,
        `recovery_hint`, `retryable`, `suggested_alternatives`).

    Side Effects:
        Read-only query against the synthetic SQLite park catalog.
    """
    result = await query_park_trails(
        park_id=park_id,
        difficulty=difficulty,
        dog_friendly_only=dog_friendly_only,
    )
    return result.model_dump()


@mcp.tool()
async def get_trail_conditions(
    trail_id: str,
    target_date: str | None = None,
) -> dict[str, Any]:
    """Retrieve open status, weather summary, advisories, and bear-canister rules for a trail.

    Use this read-only MCP tool to verify whether a trail is open, under an advisory,
    or seasonally closed before recommending routes or checking quotas. Do not call
    for permit slot counts (use `check_permit_quota`) or booking writes.

    Args:
        trail_id: Synthetic trail identifier (for example, "CR-101", "CR-103",
            "MP-201", or "GT-302").
        target_date: Optional planned hike date in strict "YYYY-MM-DD" format.

    Returns:
        `TrailConditionsOutput` dict (`status="success"`, `trail_id`,
        `trail_status`, `weather_summary`, `advisories`,
        `bear_canister_required`) for open or advisory trails, or a guided
        `ToolErrorResponse` dict (`TRAIL_CLOSED_SEASONAL` for closed trails like
        CR-103, `INVALID_TRAIL_ID`, or `INVALID_DATE_RANGE`).

    Side Effects:
        Read-only query against the synthetic SQLite park database.
    """
    result = await query_trail_conditions(
        trail_id=trail_id,
        target_date=target_date,
    )
    return result.model_dump()


@mcp.tool()
async def check_permit_quota(
    trail_id: str,
    start_date: str,
) -> dict[str, Any]:
    """Check remaining synthetic permit slots, fees, and restricted-zone flags for a date.

    Use this read-only MCP tool before calling `reserve_backcountry_permit` to verify
    remaining quota availability and authoritative permit fees. Do not use this tool
    to mutate or create reservations.

    Args:
        trail_id: Synthetic trail identifier (for example, "CR-101", "MP-201",
            or "GT-302").
        start_date: Requested permit entry date in strict "YYYY-MM-DD" format.

    Returns:
        `PermitQuotaOutput` dict (`status="success"`, `trail_id`, `start_date`,
        `remaining_slots`, `estimated_fee_usd`, `restricted_zone`) when slots are
        available, or a guided `ToolErrorResponse` dict (`PERMIT_QUOTA_EXHAUSTED`,
        `TRAIL_CLOSED_SEASONAL`, `INVALID_TRAIL_ID`, or `INVALID_DATE_RANGE`).

    Side Effects:
        Read-only query against the synthetic SQLite quotas and permits tables.
    """
    result = await query_permit_quota(
        trail_id=trail_id,
        start_date=start_date,
    )
    return result.model_dump()


def main() -> None:
    """Run the Cascadia Synthetic Parks FastMCP server on stdio or Streamable HTTP."""
    _configure_stderr_logging()
    ensure_kb_db_ready()
    transport = os.getenv("MCP_TRANSPORT", "stdio").strip().lower()
    if transport in {"streamable_http", "streamable-http"}:
        logger.info("Starting Cascadia Synthetic Parks MCP server via streamable-http")
        mcp.run(transport="streamable-http")
    else:
        mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
