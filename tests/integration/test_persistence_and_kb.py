"""Integration tests for SQLite sessions, hybrid KB, memory redaction, permits, and skills."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from google.adk.events import Event
from google.adk.sessions import Session
from google.genai import types

import app.app_utils.services as services_module
from app.app_utils.services import (
    DiscoveryEngineKnowledgeStore,
    SqliteHybridKnowledgeStore,
    build_artifact_service,
    build_leave_no_trace_skill_toolset,
    build_memory_service,
    build_session_service,
    create_permit_reservation,
    get_cloud_run_oidc_headers,
    resolve_agent_engine_location,
)
from app.schemas import PermitReservationInput, TrailSearchInput
from app.security.pii_redactor import PIIRedactor
from data.seed_db import seed_database


@pytest.mark.integration
async def test_sqlite_database_session_service_persists_across_restarts(
    tmp_path: Path,
) -> None:
    """Session state including pending_permit_request_id persists across DB service restarts."""
    sessions_db = tmp_path / "sessions.db"
    db_url = f"sqlite+aiosqlite:///{sessions_db}"

    service_1 = build_session_service(session_service_uri=db_url)
    created = await service_1.create_session(
        app_name="app",
        user_id="alex_synthetic",
        session_id="sess_persist_001",
        state={
            "user:hiking_profile": {
                "experience_level": "moderate",
                "max_daily_miles": 8.0,
                "dog_friendly": True,
                "dietary_notes": "vegetarian",
            },
            "pending_permit_request_id": "req-restart-proof-01",
        },
    )
    assert created.id == "sess_persist_001"
    await service_1.close()

    # Re-open from scratch to simulate process restart.
    service_2 = build_session_service(session_service_uri=db_url)
    reloaded = await service_2.get_session(
        app_name="app",
        user_id="alex_synthetic",
        session_id="sess_persist_001",
    )
    await service_2.close()

    assert reloaded is not None
    assert reloaded.state["pending_permit_request_id"] == "req-restart-proof-01"
    assert reloaded.state["user:hiking_profile"]["max_daily_miles"] == 8.0
    assert reloaded.state["user:hiking_profile"]["dog_friendly"] is True


@pytest.mark.integration
async def test_sqlite_hybrid_kb_idempotent_seeding_and_discovery_engine_protocol(
    tmp_path: Path,
) -> None:
    """Re-seeding is idempotent; hybrid FTS5+vector search and DiscoveryEngine adapter work."""
    db_path = tmp_path / "trail_kb.db"
    counts_first = seed_database(db_path=db_path, reset_permits=True)
    counts_second = seed_database(db_path=db_path, reset_permits=False)
    assert counts_first == counts_second
    assert counts_first["parks"] == 3
    assert counts_first["trails"] == 7
    assert counts_first["knowledge_docs"] == counts_first["trails_fts"] == counts_first["trails_vectors"]

    store = SqliteHybridKnowledgeStore(db_path=db_path)
    results = await store.search(
        TrailSearchInput(
            query="Meadow Saddle Camp 7.4 miles",
            park_id="cedar_ridge_wilderness",
            category="campsites",
            top_k=3,
        )
    )
    assert results
    assert results[0].doc_id == "KB-CAMP-001"

    # Verify cloud DiscoveryEngineKnowledgeStore Protocol implementation with mocked client.
    fake_de = MagicMock()
    fake_de.search.return_value = SimpleNamespace(
        results=[
            SimpleNamespace(
                document=SimpleNamespace(
                    id="de-cr-01",
                    struct_data={
                        "title": "Cedar Ridge Alpine Bear Rules",
                        "park_id": "cedar_ridge_wilderness",
                        "category": "regulations",
                        "content": "Hard-sided bear canister mandatory on CR-101.",
                    },
                    derived_struct_data={},
                )
            )
        ]
    )
    cloud_store = DiscoveryEngineKnowledgeStore(
        project_id="synthetic-gcp-project",
        data_store_id="cascadia-kb",
        client=fake_de,
    )
    cloud_results = await cloud_store.search(
        TrailSearchInput(query="bear canister", park_id="cedar_ridge_wilderness")
    )
    assert len(cloud_results) == 1
    assert cloud_results[0].doc_id == "de-cr-01"
    assert cloud_store.source_backend == "discovery_engine"


@pytest.mark.integration
async def test_sqlite_memory_service_persists_redacted_events_with_zero_raw_pii(
    tmp_path: Path,
) -> None:
    """SqliteMemoryService indexes redacted events and stores zero raw synthetic PII."""
    memory_db = tmp_path / "memory.db"
    memory_service = build_memory_service(memory_service_uri=f"sqlite:///{memory_db}")

    redactor = PIIRedactor(mode="local")
    raw_text = (
        "Remember my max daily limit is 8 miles and I hike with a dog. "
        "My emergency contact is Maya at 555-014-8821 and email alex.rivera@example.com."
    )
    scrubbed_text, hits = redactor.redact_text(raw_text)
    assert hits == 2

    event = Event(
        invocation_id="inv_mem_01",
        author="user",
        content=types.Content(
            role="user",
            parts=[types.Part.from_text(text=scrubbed_text)],
        ),
    )
    session = Session(
        id="sess_mem_01",
        app_name="app",
        user_id="alex_synthetic",
        events=[event],
    )
    await memory_service.add_events_to_memory(
        app_name="app",
        user_id="alex_synthetic",
        events=session.events,
        session_id=session.id,
    )

    response = await memory_service.search_memory(
        app_name="app",
        user_id="alex_synthetic",
        query="max daily miles dog",
    )
    assert response.memories
    combined = " ".join(
        part.text
        for mem in response.memories
        if mem.content and mem.content.parts
        for part in mem.content.parts
        if part.text
    )
    assert "8 miles" in combined
    assert "alex.rivera@example.com" not in combined
    assert "555-014-8821" not in combined

    # Directly scan the SQLite database file bytes to guarantee zero raw PII on disk.
    raw_db_bytes = memory_db.read_bytes()
    assert b"alex.rivera@example.com" not in raw_db_bytes
    assert b"555-014-8821" not in raw_db_bytes


@pytest.mark.integration
async def test_permits_table_unique_idempotency_creates_single_row(
    seeded_kb_db: Path,
) -> None:
    """Replaying the same reservation_request_id produces exactly one SQLite permits row."""
    req = PermitReservationInput(
        trail_id="CR-101",
        start_date="2026-06-20",
        num_nights=2,
        party_size=2,
        permit_type="overnight_backcountry",
        estimated_fee_usd=65.0,
        restricted_zone=True,
        reservation_request_id="req-sqlite-unique-4092",
    )
    first, park_1 = await create_permit_reservation(req, db_path=seeded_kb_db)
    second, park_2 = await create_permit_reservation(req, db_path=seeded_kb_db)

    assert park_1 == park_2 == "cedar_ridge_wilderness"
    assert first.status == "success"
    assert second.status == "success"
    assert first.idempotent_replay is False
    assert second.idempotent_replay is True
    assert first.confirmation_code == second.confirmation_code

    conn = sqlite3.connect(seeded_kb_db)
    try:
        row_count = conn.execute(
            "SELECT COUNT(*) FROM permits WHERE reservation_request_id = ?",
            ("req-sqlite-unique-4092",),
        ).fetchone()[0]
        assert row_count == 1
    finally:
        conn.close()


@pytest.mark.integration
async def test_leave_no_trace_skill_toolset_progressive_disclosure() -> None:
    """SkillToolset loads L1 discovery metadata, L2 SKILL.md runbook, and L3 alpine checklist."""
    toolset = build_leave_no_trace_skill_toolset()
    tools = await toolset.get_tools()
    by_name = {tool.name: tool for tool in tools}
    assert {"list_skills", "load_skill", "load_skill_resource"}.issubset(by_name.keys())

    fake_ctx = SimpleNamespace(
        invocation_id="inv_skill_01",
        agent_name="gear_and_safety_agent",
        state={},
        session=SimpleNamespace(id="sess_skill_01"),
    )

    # L1: Discovery metadata
    listed = await by_name["list_skills"].run_async(args={}, tool_context=fake_ctx)
    assert "leave_no_trace_packing" in str(listed)

    # L2: Core SKILL.md body
    loaded = await by_name["load_skill"].run_async(
        args={"skill_name": "leave_no_trace_packing"},
        tool_context=fake_ctx,
    )
    assert "bear canister" in str(loaded).lower()

    # L3: Deep alpine checklist reference asset
    resource = await by_name["load_skill_resource"].run_async(
        args={
            "skill_name": "leave_no_trace_packing",
            "file_path": "references/alpine_checklist.md",
        },
        tool_context=fake_ctx,
    )
    assert "alpine" in str(resource).lower()


def test_agent_engine_regional_location_never_uses_global(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Finding #6 regression: Vertex AI session and memory services always use a regional location."""
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "trailwise-staging-synthetic")
    monkeypatch.setenv("GOOGLE_CLOUD_AGENT_ENGINE_ID", "1234567890")
    monkeypatch.setenv("GOOGLE_CLOUD_LOCATION", "global")
    monkeypatch.delenv("GOOGLE_CLOUD_AGENT_ENGINE_LOCATION", raising=False)

    assert resolve_agent_engine_location() == "us-central1"

    monkeypatch.setenv("GOOGLE_CLOUD_AGENT_ENGINE_LOCATION", "us-west1")
    assert resolve_agent_engine_location() == "us-west1"

    captured_session: dict[str, object] = {}
    captured_memory: dict[str, object] = {}

    def _fake_session_cls(**kwargs: object) -> object:
        captured_session.update(kwargs)
        return SimpleNamespace(**kwargs)

    def _fake_memory_cls(**kwargs: object) -> object:
        captured_memory.update(kwargs)
        return SimpleNamespace(**kwargs)

    monkeypatch.setattr(services_module, "VertexAiSessionService", _fake_session_cls)
    monkeypatch.setattr(services_module, "VertexAiMemoryBankService", _fake_memory_cls)

    build_session_service()
    build_memory_service()
    assert captured_session["location"] == "us-west1"
    assert captured_memory["location"] == "us-west1"


def test_artifact_service_falls_back_to_logs_bucket_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Finding #7 regression: build_artifact_service wires LOGS_BUCKET_NAME into GcsArtifactService."""
    monkeypatch.delenv("ARTIFACT_SERVICE_URI", raising=False)
    monkeypatch.delenv("ARTIFACT_BUCKET", raising=False)
    monkeypatch.setenv("LOGS_BUCKET_NAME", "gs://trailwise-artifacts-synthetic/")

    captured: dict[str, object] = {}

    def _fake_gcs_cls(*, bucket_name: str) -> object:
        captured["bucket_name"] = bucket_name
        return SimpleNamespace(bucket_name=bucket_name)

    monkeypatch.setattr(services_module, "GcsArtifactService", _fake_gcs_cls)
    svc = build_artifact_service()
    assert svc is not None
    assert captured["bucket_name"] == "trailwise-artifacts-synthetic"


def test_cloud_run_oidc_headers_accept_hyphenated_transport_and_secret_provider(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Findings #8 and #15 regression: streamable-http resolves audience via SecretProvider."""
    monkeypatch.setenv("MCP_TRANSPORT", "streamable-http")
    monkeypatch.delenv("MCP_OIDC_AUDIENCE", raising=False)
    monkeypatch.setenv("MCP_SERVER_URL", "https://fallback-mcp.example.com")

    fake_provider = MagicMock()
    fake_provider.get_secret.return_value = "https://cascadia-parks-mcp.example.com/"
    monkeypatch.setattr(services_module, "get_secret_provider", lambda: fake_provider)

    fetched: dict[str, str] = {}

    def _fake_fetch_id_token(_request: object, audience: str) -> str:
        fetched["audience"] = audience
        return "synthetic-oidc-id-token"

    import google.oauth2.id_token as id_token_module

    monkeypatch.setattr(id_token_module, "fetch_id_token", _fake_fetch_id_token)

    headers = get_cloud_run_oidc_headers()
    fake_provider.get_secret.assert_called_once_with(
        secret_id="trailwise-mcp-oidc-audience",
        env_var_fallback="MCP_OIDC_AUDIENCE",
    )
    assert fetched["audience"] == "https://cascadia-parks-mcp.example.com"
    assert headers["Authorization"] == "Bearer synthetic-oidc-id-token"
