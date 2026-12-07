"""Integration tests for FastAPI serving, A2A agent card discovery, and Agent Runtime routes."""

from __future__ import annotations

import os
from typing import Any
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from google.protobuf.json_format import MessageToDict

from app.app_utils.a2a import attach_a2a_routes, build_trailwise_agent_card
from app.app_utils.reasoning_engine_adapter import (
    attach_reasoning_engine_routes,
    build_adk_app,
)
from app.fast_api_app import app as fastapi_app


def _assert_canonical_agent_card(card: dict[str, object]) -> None:
    assert card["name"] == "trailwise"
    assert card["version"] == "1.0.0"
    assert "Cascadia Synthetic Parks" in str(card["description"])

    capabilities = card.get("capabilities")
    assert isinstance(capabilities, dict)
    assert capabilities.get("streaming") is True

    skills = card.get("skills")
    assert isinstance(skills, list)
    skill_ids = {skill["id"] for skill in skills if isinstance(skill, dict)}
    assert skill_ids == {
        "trail_status_lookup",
        "backcountry_itinerary_planning",
        "permit_reservation_concierge",
    }


def test_build_trailwise_agent_card_uses_synthetic_defaults() -> None:
    """AgentCard builder populates synthetic example.com URL and all 3 core skills."""
    card = build_trailwise_agent_card()
    dumped = (
        card.model_dump(mode="json", by_alias=True)
        if hasattr(card, "model_dump")
        else MessageToDict(card)
    )
    _assert_canonical_agent_card(dumped)
    assert "trailwise.example.com" in str(dumped)


def test_fastapi_app_serves_root_and_scoped_a2a_agent_cards_and_operations() -> None:
    """TestClient lifespan mounts both A2A discovery paths and Reasoning Engine operations."""
    with TestClient(fastapi_app) as client:
        root_card_resp = client.get("/.well-known/agent-card.json")
        assert root_card_resp.status_code == 200
        root_card = root_card_resp.json()
        _assert_canonical_agent_card(root_card)

        scoped_card_resp = client.get("/a2a/app/.well-known/agent-card.json")
        assert scoped_card_resp.status_code == 200
        scoped_card = scoped_card_resp.json()
        _assert_canonical_agent_card(scoped_card)
        assert scoped_card["name"] == root_card["name"]

        ops_resp = client.get("/v1/reasoning-engine/operations")
        assert ops_resp.status_code == 200
        ops_payload = ops_resp.json()
        assert ops_payload["app_name"] == "app"
        assert "operations" in ops_payload

        apps_resp = client.get("/list-apps")
        assert apps_resp.status_code == 200
        assert "app" in apps_resp.json()


async def test_a2a_and_reasoning_engine_route_attachment_is_idempotent() -> None:
    """Calling attach_a2a_routes and attach_reasoning_engine_routes twice avoids duplicate mounts."""
    isolated = FastAPI()
    first_card = await attach_a2a_routes(isolated, app_name="app")
    route_count_after_first = len(isolated.router.routes)

    second_card = await attach_a2a_routes(isolated, app_name="app")
    assert second_card == first_card
    assert len(isolated.router.routes) == route_count_after_first

    attach_reasoning_engine_routes(isolated)
    re_route_count = len(isolated.router.routes)
    attach_reasoning_engine_routes(isolated)
    assert len(isolated.router.routes) == re_route_count


def test_reasoning_engine_adapter_preserves_metadata_only_span_privacy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Finding #5 regression: AdkApp.set_up() must never flip ADK_CAPTURE_MESSAGE_CONTENT_IN_SPANS to true."""
    monkeypatch.setenv("ADK_CAPTURE_MESSAGE_CONTENT_IN_SPANS", "false")
    monkeypatch.setenv("OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT", "NO_CONTENT")
    monkeypatch.setenv("SESSION_SERVICE_URI", "memory://")
    monkeypatch.setenv("MEMORY_SERVICE_URI", "memory://")

    engine = build_adk_app(enable_tracing=True)
    engine.set_up()
    assert os.environ.get("ADK_CAPTURE_MESSAGE_CONTENT_IN_SPANS") == "false"


def test_reasoning_engine_query_dispatches_class_method_and_rejects_unknown() -> None:
    """Finding #5 regression: POST /:query dispatches session class_method and returns 400 on invalid."""
    stream_mock = AsyncMock()

    class _FakeAdkApp:
        async def async_create_session(self, *, user_id: str, **kwargs: Any) -> dict[str, Any]:
            return {"id": "sess_syn_created", "user_id": user_id, "extra": kwargs}

        async def async_stream_query(self, **kwargs: Any) -> Any:
            await stream_mock(**kwargs)
            yield {"text": "unexpected"}

        def register_operations(self) -> dict[str, list[str]]:
            return {"": ["async_create_session"]}

    isolated = FastAPI()
    attach_reasoning_engine_routes(isolated, adk_app_builder=lambda: _FakeAdkApp())  # type: ignore[arg-type,return-value]

    with TestClient(isolated) as client:
        create_resp = client.post(
            "/:query",
            json={
                "class_method": "async_create_session",
                "input": {"userId": "alex_synthetic"},
            },
        )
        assert create_resp.status_code == 200
        assert create_resp.json()["output"]["id"] == "sess_syn_created"
        assert create_resp.json()["output"]["user_id"] == "alex_synthetic"
        stream_mock.assert_not_called()

        bad_resp = client.post(
            "/:query",
            json={"class_method": "drop_all_sessions", "input": {}},
        )
        assert bad_resp.status_code == 400
        assert bad_resp.json()["error"] == "unsupported_class_method"

        bad_stream = client.post(
            "/:streamQuery",
            json={"class_method": "async_delete_session", "input": {}},
        )
        assert bad_stream.status_code == 400
        assert bad_stream.json()["error"] == "unsupported_class_method"
