"""A2A Agent Card and JSON-RPC route wiring for TrailWise FastAPI serving."""

from __future__ import annotations

import os
from collections.abc import Callable
from typing import Any

from a2a.server.request_handlers import DefaultRequestHandler
from a2a.server.routes import create_agent_card_routes, create_jsonrpc_routes
from a2a.server.tasks import InMemoryPushNotificationConfigStore, InMemoryTaskStore
from a2a.types import AgentCard
from fastapi import FastAPI
from google.adk.a2a import _compat
from google.adk.a2a.executor.a2a_agent_executor import A2aAgentExecutor
from google.adk.runners import Runner
from starlette.routing import Mount

from app.agent import app as trailwise_adk_app
from app.app_utils.services import (
    build_artifact_service,
    build_memory_service,
    build_session_service,
)
from app.observability.logging import get_logger

logger = get_logger(__name__)

DEFAULT_A2A_BASE_URL = "https://trailwise.example.com"


def build_trailwise_agent_card(
    *,
    base_url: str | None = None,
    app_name: str = "app",
) -> AgentCard:
    """Build the canonical A2A AgentCard describing TrailWise skills and capabilities."""
    resolved_base = (
        base_url
        if base_url is not None
        else os.getenv("A2A_BASE_URL", DEFAULT_A2A_BASE_URL)
    ).rstrip("/")
    rpc_url = f"{resolved_base}/a2a/{app_name}"

    skills = [
        _compat.build_agent_skill(
            id="trail_status_lookup",
            name="Trail Status and Conditions Lookup",
            description=(
                "Fast single-turn read-only lookup of synthetic Cascadia Synthetic Parks "
                "trail conditions, seasonal closures, bear-canister rules, and permit quotas."
            ),
            tags=["trails", "conditions", "closures", "cascadia-synthetic-parks"],
            examples=[
                "Is CR-101 Alpine Loop open next weekend and do I need a bear canister?"
            ],
        ),
        _compat.build_agent_skill(
            id="backcountry_itinerary_planning",
            name="Multi-Day Backcountry Itinerary Planning",
            description=(
                "Parallel trail scouting and Leave-No-Trace safety research, Pro-tier "
                "route synthesis, and bounded safety critic auditing."
            ),
            tags=["itinerary", "planning", "leave-no-trace", "safety"],
            examples=[
                "Plan a 2-day moderate backpacking trip in Cedar Ridge Wilderness under 8 miles per day."
            ],
        ),
        _compat.build_agent_skill(
            id="permit_reservation_concierge",
            name="HITL Backcountry Permit Concierge",
            description=(
                "Resumable Human-in-the-Loop synthetic backcountry permit reservations "
                "and cancellations with session-scoped idempotency protection."
            ),
            tags=["permits", "hitl", "reservations", "idempotency"],
            examples=[
                "Book a $15 day-use pass for MP-201 Fern Valley Walk on 2026-06-20 for 2 hikers."
            ],
        ),
    ]

    capabilities: dict[str, Any] = {
        "streaming": True,
        "push_notifications": False,
    }
    if not _compat.IS_A2A_V1:
        capabilities["stateTransitionHistory"] = True

    return _compat.build_agent_card(
        name="trailwise",
        description=(
            "Synthetic backcountry trip planning and permit concierge for "
            "Cascadia Synthetic Parks."
        ),
        version="1.0.0",
        url=rpc_url,
        protocol_binding="JSONRPC",
        skills=skills,
        capabilities=capabilities,
    )


def build_a2a_runner(*, app_name: str = "app") -> Runner:
    """Create an A2A Runner wired with TrailWise's persistent session, memory, and artifact services."""
    del app_name
    return Runner(
        app=trailwise_adk_app,
        session_service=build_session_service(),
        artifact_service=build_artifact_service(),
        memory_service=build_memory_service(),
    )


def insert_routes_before_catchall(fastapi_app: FastAPI, new_routes: list[Any]) -> None:
    """Insert Starlette/FastAPI routes ahead of any root static catch-all mount."""
    insert_index = len(fastapi_app.router.routes)
    for idx, route in enumerate(fastapi_app.router.routes):
        if isinstance(route, Mount) and route.path in {"", "/"}:
            insert_index = idx
            break
    fastapi_app.router.routes[insert_index:insert_index] = new_routes


async def attach_a2a_routes(
    fastapi_app: FastAPI,
    *,
    app_name: str = "app",
    base_url: str | None = None,
    runner_factory: Callable[[], Runner] | None = None,
) -> AgentCard:
    """Mount A2A Agent Card and JSON-RPC endpoints once during FastAPI lifespan startup.

    Mounts:
    - ``/a2a/{app_name}/.well-known/agent-card.json`` (canonical ADK A2A discovery path)
    - ``/.well-known/agent-card.json`` (root A2A discovery alias)
    - ``/a2a/{app_name}`` (A2A JSON-RPC invocation endpoint)
    """
    if getattr(fastapi_app.state, "_trailwise_a2a_mounted", False):
        existing_card: AgentCard = fastapi_app.state.trailwise_agent_card
        return existing_card

    agent_card = build_trailwise_agent_card(base_url=base_url, app_name=app_name)
    resolved_runner_factory = (
        runner_factory
        if runner_factory is not None
        else (lambda: build_a2a_runner(app_name=app_name))
    )
    agent_executor = A2aAgentExecutor(runner=resolved_runner_factory)
    task_store = InMemoryTaskStore()
    push_config_store = InMemoryPushNotificationConfigStore()

    prefix = f"/a2a/{app_name}"
    scoped_card_url = f"{prefix}/.well-known/agent-card.json"
    root_card_url = "/.well-known/agent-card.json"

    if _compat.IS_A2A_V1:
        handler_factory: Any = DefaultRequestHandler
        request_handler = handler_factory(
            agent_executor=agent_executor,
            task_store=task_store,
            push_config_store=push_config_store,
            agent_card=agent_card,
        )
        routes = [
            *create_agent_card_routes(agent_card, card_url=scoped_card_url),
            *create_agent_card_routes(agent_card, card_url=root_card_url),
            *create_jsonrpc_routes(
                request_handler,
                prefix,
                enable_v0_3_compat=True,
            ),
        ]
        insert_routes_before_catchall(fastapi_app, routes)
    else:
        _compat.attach_a2a_routes_to_app(
            fastapi_app,
            agent_card=agent_card,
            agent_executor=agent_executor,
            task_store=task_store,
            push_config_store=push_config_store,
            prefix=prefix,
        )

    fastapi_app.state._trailwise_a2a_mounted = True
    fastapi_app.state.trailwise_agent_card = agent_card
    logger.info(
        "a2a_routes_mounted",
        agent_name="trailwise_coordinator",
        app_name=app_name,
        card_paths=[scoped_card_url, root_card_url],
        rpc_path=prefix,
        status="success",
    )
    return agent_card


__all__ = [
    "DEFAULT_A2A_BASE_URL",
    "attach_a2a_routes",
    "build_a2a_runner",
    "build_trailwise_agent_card",
    "insert_routes_before_catchall",
]
