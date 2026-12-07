"""Centralized configuration, strategic model routing, and retry factories for TrailWise."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from google.adk.agents.context_cache_config import ContextCacheConfig
from google.adk.models.google_llm import Gemini
from google.genai import types

PROJECT_ROOT: Path = Path(__file__).resolve().parent.parent
DATA_DIR: Path = PROJECT_ROOT / "data"
SKILLS_DIR: Path = PROJECT_ROOT / "skills"
POLICIES_DIR: Path = PROJECT_ROOT / "policies"

FAST_MODEL: str = os.getenv("TRAILWISE_FAST_MODEL", "gemini-3.8-flash")
PLANNER_MODEL: str = os.getenv("TRAILWISE_PLANNER_MODEL", "gemini-3.1-pro-preview")
COMPACTION_MODEL: str = os.getenv("TRAILWISE_COMPACTION_MODEL", "gemini-3.5-flash-lite")

ENABLE_EXPLICIT_CONTEXT_CACHE: bool = (
    os.getenv("ENABLE_EXPLICIT_CONTEXT_CACHE", "false").lower() == "true"
)
MAX_TOOL_CALLS_PER_TURN: int = 12
MAX_ITINERARY_REVISIONS: int = 2
DEFAULT_HTTP_TIMEOUT_MS: int = 60_000


def _env_bool(name: str, default: bool = False) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _is_local_env() -> bool:
    return os.getenv("APP_ENV", "local").strip().lower() == "local"


def _resolve_agent_engine_location() -> str:
    explicit = os.getenv("GOOGLE_CLOUD_AGENT_ENGINE_LOCATION", "").strip()
    if explicit:
        return explicit
    loc = os.getenv("GOOGLE_CLOUD_LOCATION", "").strip()
    if loc and loc.lower() != "global":
        return loc
    return "us-central1"


def _resolve_session_service_uri() -> str | None:
    explicit = os.getenv("SESSION_SERVICE_URI", "").strip()
    if explicit:
        return explicit
    if os.getenv("GOOGLE_CLOUD_AGENT_ENGINE_ID") or not _is_local_env():
        return None
    return "sqlite+aiosqlite:///./data/sessions.db"


def _resolve_memory_service_uri() -> str | None:
    explicit = os.getenv("MEMORY_SERVICE_URI", "").strip()
    if explicit:
        return explicit
    if os.getenv("GOOGLE_CLOUD_AGENT_ENGINE_ID") or not _is_local_env():
        return None
    return "sqlite:///./data/memory.db"


def _resolve_artifact_service_uri() -> str | None:
    explicit = os.getenv("ARTIFACT_SERVICE_URI", "").strip()
    if explicit:
        return explicit
    bucket = (os.getenv("ARTIFACT_BUCKET") or os.getenv("LOGS_BUCKET_NAME") or "").strip()
    if bucket:
        return bucket if bucket.startswith("gs://") else f"gs://{bucket}"
    return None


def _resolve_enable_adk_web() -> bool:
    return _env_bool("ENABLE_ADK_WEB", default=_is_local_env())


def enable_adk_feature_flags() -> None:
    """Enable required ADK 2.x feature flags for snake_case Agent Skills directories."""
    try:
        from google.adk.features import FeatureName, override_feature_enabled

        if hasattr(FeatureName, "SNAKE_CASE_SKILL_NAME"):
            override_feature_enabled(FeatureName.SNAKE_CASE_SKILL_NAME, True)
    except Exception:
        # Gracefully skip if a different ADK minor version removes this feature gate.
        return


@dataclass(frozen=True)
class TrailWiseSettings:
    """Immutable runtime settings populated from environment variables."""

    app_env: str = field(default_factory=lambda: os.getenv("APP_ENV", "local").strip().lower())
    google_cloud_project: str | None = field(
        default_factory=lambda: os.getenv("GOOGLE_CLOUD_PROJECT") or None
    )
    google_cloud_location: str = field(
        default_factory=lambda: os.getenv("GOOGLE_CLOUD_LOCATION", "us-central1")
    )
    google_cloud_agent_engine_location: str = field(default_factory=_resolve_agent_engine_location)
    fast_model: str = field(default_factory=lambda: os.getenv("TRAILWISE_FAST_MODEL", FAST_MODEL))
    planner_model: str = field(
        default_factory=lambda: os.getenv("TRAILWISE_PLANNER_MODEL", PLANNER_MODEL)
    )
    compaction_model: str = field(
        default_factory=lambda: os.getenv("TRAILWISE_COMPACTION_MODEL", COMPACTION_MODEL)
    )
    pii_redactor_mode: str = field(
        default_factory=lambda: os.getenv("PII_REDACTOR_MODE", "local").lower()
    )
    guardrail_mode: str = field(
        default_factory=lambda: os.getenv("GUARDRAIL_MODE", "local").lower()
    )
    model_armor_template: str | None = field(
        default_factory=lambda: os.getenv("MODEL_ARMOR_TEMPLATE") or None
    )
    enable_explicit_context_cache: bool = field(
        default_factory=lambda: _env_bool("ENABLE_EXPLICIT_CONTEXT_CACHE", False)
    )
    knowledge_backend: str = field(
        default_factory=lambda: os.getenv("KNOWLEDGE_BACKEND", "sqlite").lower()
    )
    use_vertex_ai_search_tool: bool = field(
        default_factory=lambda: _env_bool("USE_VERTEX_AI_SEARCH_TOOL", False)
    )
    vertex_ai_search_data_store_id: str | None = field(
        default_factory=lambda: os.getenv("VERTEX_AI_SEARCH_DATA_STORE_ID") or None
    )
    kb_db_path: str = field(
        default_factory=lambda: os.getenv("TRAILWISE_KB_DB_PATH", str(DATA_DIR / "trail_kb.db"))
    )
    session_service_uri: str | None = field(default_factory=_resolve_session_service_uri)
    memory_service_uri: str | None = field(default_factory=_resolve_memory_service_uri)
    artifact_service_uri: str | None = field(default_factory=_resolve_artifact_service_uri)
    mcp_transport: str = field(default_factory=lambda: os.getenv("MCP_TRANSPORT", "stdio").lower())
    mcp_server_url: str = field(
        default_factory=lambda: os.getenv(
            "MCP_SERVER_URL", "https://cascadia-parks-mcp.example.com"
        )
    )
    log_level: str = field(default_factory=lambda: os.getenv("LOG_LEVEL", "INFO").upper())
    otel_service_name: str = field(
        default_factory=lambda: os.getenv("OTEL_SERVICE_NAME", "trailwise-adk-agent")
    )
    otel_to_cloud: bool = field(default_factory=lambda: _env_bool("OTEL_TO_CLOUD", False))
    enable_adk_web: bool = field(default_factory=_resolve_enable_adk_web)


def build_http_retry_options() -> types.HttpRetryOptions:
    """Return exponential backoff retry options for transient Gemini API errors."""
    return types.HttpRetryOptions(
        attempts=5,
        exp_base=2,
        initial_delay=1,
        http_status_codes=[429, 500, 503, 504],
    )


def build_gemini_model(
    model_name: str = FAST_MODEL,
    *,
    location: str | None = None,
    client_kwargs: dict[str, Any] | None = None,
) -> Gemini:
    """Wrap a Gemini model identifier with standard TrailWise HTTP retry options.

    Pass `location="global"` (or `client_kwargs={"location": "global"}`) when
    targeting preview models such as `gemini-3.1-pro-preview` on Vertex AI.
    """
    merged_kwargs = dict(client_kwargs or {})
    if location is not None:
        merged_kwargs.setdefault("location", location)
    return Gemini(
        model=model_name,
        retry_options=build_http_retry_options(),
        client_kwargs=merged_kwargs or None,
    )


def build_fast_generate_content_config() -> types.GenerateContentConfig:
    """Return Flash-tier GenerateContentConfig with low thinking level and timeout."""
    return types.GenerateContentConfig(
        thinking_config=types.ThinkingConfig(thinking_level=types.ThinkingLevel.LOW),
        http_options=types.HttpOptions(timeout=DEFAULT_HTTP_TIMEOUT_MS),
    )


def build_planner_generate_content_config() -> types.GenerateContentConfig:
    """Return Pro-tier GenerateContentConfig with full reasoning and timeout."""
    return types.GenerateContentConfig(
        http_options=types.HttpOptions(timeout=DEFAULT_HTTP_TIMEOUT_MS),
    )


def build_context_cache_config(
    *,
    enabled: bool | None = None,
) -> ContextCacheConfig | None:
    """Return explicit ContextCacheConfig only when explicitly opted in."""
    is_enabled = ENABLE_EXPLICIT_CONTEXT_CACHE if enabled is None else enabled
    if not is_enabled:
        return None
    return ContextCacheConfig(
        min_tokens=4096,
        ttl_seconds=1800,
        cache_intervals=10,
    )


enable_adk_feature_flags()
settings = TrailWiseSettings()
