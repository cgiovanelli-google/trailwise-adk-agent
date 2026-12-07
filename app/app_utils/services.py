"""Storage, session, memory, artifact, knowledge store, MCP, and skill service builders."""

from __future__ import annotations

import asyncio
import json
import math
import os
import re
import sqlite3
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any, Literal, Protocol, runtime_checkable

import aiosqlite
from google.adk.artifacts import (
    BaseArtifactService,
    GcsArtifactService,
    InMemoryArtifactService,
)
from google.adk.memory import (
    BaseMemoryService,
    InMemoryMemoryService,
    SqliteMemoryService,
    VertexAiMemoryBankService,
)
from google.adk.sessions import (
    BaseSessionService,
    DatabaseSessionService,
    InMemorySessionService,
    VertexAiSessionService,
)
from google.adk.skills import load_skill_from_dir
from google.adk.tools.mcp_tool import (
    McpToolset,
    StdioConnectionParams,
    StreamableHTTPConnectionParams,
)
from google.adk.tools.skill_toolset import SkillToolset
from google.adk.tools.vertex_ai_search_tool import VertexAiSearchTool
from mcp import StdioServerParameters

from app.config import (
    DATA_DIR,
    PROJECT_ROOT,
    SKILLS_DIR,
    enable_adk_feature_flags,
)
from app.observability.logging import get_logger
from app.observability.tracing import build_mcp_trace_headers
from app.schemas import (
    KnowledgeSnippet,
    PermitCancellationInput,
    PermitCancellationOutput,
    PermitQuotaOutput,
    PermitReservationInput,
    PermitReservationOutput,
    ToolErrorResponse,
    TrailConditionsOutput,
    TrailListOutput,
    TrailSearchInput,
    TrailSummary,
)
from app.security.secrets import get_secret_provider
from data.seed_db import compute_text_embedding, seed_database

logger = get_logger(__name__)

READ_ONLY_PARK_TOOLS: list[str] = [
    "list_park_trails",
    "get_trail_conditions",
    "check_permit_quota",
]

_PARK_ALIASES: dict[str, str] = {
    "cedar_ridge_wilderness": "cedar_ridge_wilderness",
    "cedar ridge wilderness": "cedar_ridge_wilderness",
    "cedar-ridge-wilderness": "cedar_ridge_wilderness",
    "cedar ridge": "cedar_ridge_wilderness",
    "cedar_ridge": "cedar_ridge_wilderness",
    "cr": "cedar_ridge_wilderness",
    "misty_pine_loop": "misty_pine_loop",
    "misty pine loop": "misty_pine_loop",
    "misty-pine-loop": "misty_pine_loop",
    "misty pine": "misty_pine_loop",
    "misty_pine": "misty_pine_loop",
    "mp": "misty_pine_loop",
    "granite_tarn_basin": "granite_tarn_basin",
    "granite tarn basin": "granite_tarn_basin",
    "granite-tarn-basin": "granite_tarn_basin",
    "granite tarn": "granite_tarn_basin",
    "granite_tarn": "granite_tarn_basin",
    "gt": "granite_tarn_basin",
    "all": "all",
    "all_parks": "all",
}

_VALID_PARK_IDS: tuple[str, ...] = (
    "cedar_ridge_wilderness",
    "misty_pine_loop",
    "granite_tarn_basin",
)

_FTS_TOKEN_RE = re.compile(r"[a-zA-Z0-9]+")
_SYNTHETIC_MIN_DATE = date(2025, 1, 1)
_SYNTHETIC_MAX_DATE = date(2030, 12, 31)
_DEFAULT_REFERENCE_DATE = date(2026, 6, 1)
_DEFAULT_CONFIRMATION_START = 4092


def normalize_park_id(park_id: str) -> str:
    """Normalize friendly synthetic park names or prefixes to canonical park_id values."""
    cleaned = " ".join(park_id.strip().lower().split())
    return _PARK_ALIASES.get(cleaned, cleaned.replace(" ", "_").replace("-", "_"))


def get_kb_db_path(db_path: Path | str | None = None) -> Path:
    """Resolve the active SQLite path for the Cascadia Synthetic Parks knowledge and permits DB."""
    if db_path is not None:
        return Path(db_path)
    env_path = os.getenv("TRAILWISE_KB_DB_PATH")
    if env_path:
        return Path(env_path)
    return DATA_DIR / "trail_kb.db"


def ensure_kb_db_ready(db_path: Path | str | None = None) -> Path:
    """Ensure the SQLite knowledge base exists and contains seeded Cascadia Synthetic Parks tables."""
    target = get_kb_db_path(db_path)
    if not target.exists():
        seed_database(db_path=target)
        return target

    conn = sqlite3.connect(target)
    try:
        row = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='trails'"
        ).fetchone()
        if row is None:
            conn.close()
            seed_database(db_path=target)
            return target
    finally:
        conn.close()
    return target


@asynccontextmanager
async def open_kb_connection(
    db_path: Path | str | None = None,
    *,
    isolation_level: str | None = "",
) -> AsyncIterator[aiosqlite.Connection]:
    """Open an async-safe SQLite connection configured with row access and busy timeout."""
    resolved = ensure_kb_db_ready(db_path)
    conn = await aiosqlite.connect(
        resolved,
        timeout=5.0,
        isolation_level=isolation_level,
    )
    try:
        conn.row_factory = aiosqlite.Row
        await conn.execute("PRAGMA foreign_keys = ON")
        await conn.execute("PRAGMA busy_timeout = 5000")
        yield conn
    finally:
        await conn.close()


def get_synthetic_reference_date() -> date:
    """Return the synthetic reference date used for refund eligibility checks."""
    raw = os.getenv("TRAILWISE_REFERENCE_DATE")
    if raw:
        try:
            return datetime.strptime(raw.strip(), "%Y-%m-%d").date()
        except ValueError:
            pass
    return _DEFAULT_REFERENCE_DATE


def validate_synthetic_date(date_str: str) -> date | None:
    """Parse a strict YYYY-MM-DD date within the supported synthetic planning window."""
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", date_str.strip()):
        return None
    try:
        parsed = datetime.strptime(date_str.strip(), "%Y-%m-%d").date()
    except ValueError:
        return None
    min_raw = os.getenv("TRAILWISE_MIN_VALID_DATE")
    min_date = _SYNTHETIC_MIN_DATE
    if min_raw:
        try:
            min_date = datetime.strptime(min_raw.strip(), "%Y-%m-%d").date()
        except ValueError:
            min_date = _SYNTHETIC_MIN_DATE
    if parsed < min_date or parsed > _SYNTHETIC_MAX_DATE:
        return None
    return parsed


def _ensure_sqlite_parent_dir(uri_or_path: str) -> str:
    """Create parent directories for local SQLite file URIs or paths."""
    raw_path = uri_or_path
    for prefix in ("sqlite+aiosqlite:///", "sqlite:///"):
        if raw_path.startswith(prefix):
            raw_path = raw_path[len(prefix) :]
            break
    if raw_path and raw_path != ":memory:":
        path_obj = Path(raw_path)
        if not path_obj.is_absolute():
            path_obj = PROJECT_ROOT / path_obj
        path_obj.parent.mkdir(parents=True, exist_ok=True)
        return str(path_obj)
    return raw_path


def resolve_agent_engine_location() -> str:
    """Resolve the regional Vertex AI Agent Engine location (never 'global')."""
    engine_loc = (os.getenv("GOOGLE_CLOUD_AGENT_ENGINE_LOCATION") or "").strip()
    if engine_loc and engine_loc.lower() != "global":
        return engine_loc
    cloud_loc = (os.getenv("GOOGLE_CLOUD_LOCATION") or "").strip()
    if cloud_loc and cloud_loc.lower() != "global":
        return cloud_loc
    return "us-central1"


def build_session_service(
    session_service_uri: str | None = None,
) -> BaseSessionService:
    """Build the configured ADK SessionService (Vertex AI Agent Runtime or SQLite/SQL DB)."""
    agent_engine_id = os.getenv("GOOGLE_CLOUD_AGENT_ENGINE_ID")
    explicit_uri = session_service_uri
    if agent_engine_id and not explicit_uri:
        return VertexAiSessionService(
            project=os.getenv("GOOGLE_CLOUD_PROJECT"),
            location=resolve_agent_engine_location(),
            agent_engine_id=agent_engine_id,
        )

    uri = (
        explicit_uri
        or os.getenv("SESSION_SERVICE_URI")
        or f"sqlite+aiosqlite:///{DATA_DIR / 'sessions.db'}"
    )
    if uri == "memory://":
        return InMemorySessionService()
    if uri.startswith("sqlite"):
        _ensure_sqlite_parent_dir(uri)
    return DatabaseSessionService(db_url=uri)


def build_memory_service(
    memory_service_uri: str | None = None,
) -> BaseMemoryService:
    """Build the configured ADK MemoryService (VertexAiMemoryBankService or SqliteMemoryService)."""
    agent_engine_id = os.getenv("GOOGLE_CLOUD_AGENT_ENGINE_ID")
    memory_backend = os.getenv("MEMORY_BACKEND", "").lower()
    if (agent_engine_id or memory_backend == "vertex_ai") and not memory_service_uri:
        return VertexAiMemoryBankService(
            project=os.getenv("GOOGLE_CLOUD_PROJECT"),
            location=resolve_agent_engine_location(),
            agent_engine_id=agent_engine_id,
        )

    raw_uri = (
        memory_service_uri
        or os.getenv("MEMORY_SERVICE_URI")
        or f"sqlite:///{DATA_DIR / 'memory.db'}"
    )
    if raw_uri == "memory://":
        return InMemoryMemoryService()
    db_path = _ensure_sqlite_parent_dir(raw_uri)
    return SqliteMemoryService(db_path=db_path)


def build_artifact_service(
    artifact_service_uri: str | None = None,
) -> BaseArtifactService:
    """Build the configured ADK ArtifactService (GCS in cloud, InMemory locally)."""
    uri = artifact_service_uri or os.getenv("ARTIFACT_SERVICE_URI")
    if uri and uri.startswith("gs://"):
        bucket_name = uri[len("gs://") :].strip("/").split("/")[0]
        return GcsArtifactService(bucket_name=bucket_name)
    bucket_env = os.getenv("ARTIFACT_BUCKET") or os.getenv("LOGS_BUCKET_NAME")
    if bucket_env:
        cleaned_bucket = bucket_env.strip()
        if cleaned_bucket.startswith("gs://"):
            cleaned_bucket = cleaned_bucket[len("gs://") :]
        cleaned_bucket = cleaned_bucket.strip("/").split("/")[0]
        if cleaned_bucket:
            return GcsArtifactService(bucket_name=cleaned_bucket)
    return InMemoryArtifactService()


# --- Hybrid Domain Knowledge Store Protocol and Implementations ---


@runtime_checkable
class TrailKnowledgeStore(Protocol):
    """Protocol abstracting local SQLite hybrid RAG and cloud Vertex AI Search retrieval."""

    @property
    def source_backend(self) -> Literal["sqlite_hybrid", "discovery_engine"]:
        """Identify the active retrieval backend."""
        ...

    async def search(self, query: TrailSearchInput) -> list[KnowledgeSnippet]:
        """Execute a grounded knowledge search and return ranked concise snippets."""
        ...


def _cosine_similarity(vec_a: list[float], vec_b: list[float]) -> float:
    """Compute cosine similarity between two equal-length L2-normalized vectors."""
    if not vec_a or len(vec_a) != len(vec_b):
        return 0.0
    dot = sum(a * b for a, b in zip(vec_a, vec_b, strict=True))
    norm_a = math.sqrt(sum(a * a for a in vec_a))
    norm_b = math.sqrt(sum(b * b for b in vec_b))
    if norm_a == 0.0 or norm_b == 0.0:
        return 0.0
    return max(0.0, dot / (norm_a * norm_b))


def _build_fts_match_query(raw_query: str) -> str:
    """Convert free-text query into a safe FTS5 OR expression avoiding syntax errors."""
    tokens = [tok.lower() for tok in _FTS_TOKEN_RE.findall(raw_query) if len(tok) >= 2]
    unique_tokens = list(dict.fromkeys(tokens))
    if not unique_tokens:
        return ""
    return " OR ".join(f'"{tok}"' for tok in unique_tokens)


class SqliteHybridKnowledgeStore:
    """Local hybrid knowledge store fusing SQLite FTS5 BM25 and local cosine vectors via RRF."""

    source_backend: Literal["sqlite_hybrid"] = "sqlite_hybrid"

    def __init__(self, db_path: Path | str | None = None) -> None:
        self._db_path = db_path

    async def search(self, query: TrailSearchInput) -> list[KnowledgeSnippet]:
        """Search Cascadia Synthetic Parks knowledge documents via hybrid FTS5 + vector RRF."""
        normalized_park = normalize_park_id(query.park_id) if query.park_id else None
        if normalized_park == "all":
            normalized_park = None

        query_vec = compute_text_embedding(query.query)
        fts_expr = _build_fts_match_query(query.query)

        async with open_kb_connection(self._db_path) as conn:
            doc_sql = "SELECT doc_id, title, park_id, category, content FROM knowledge_docs WHERE 1=1"
            params: list[Any] = []
            if normalized_park:
                doc_sql += " AND (park_id = ? OR park_id = 'all_parks')"
                params.append(normalized_park)
            if query.category != "all":
                doc_sql += " AND category = ?"
                params.append(query.category)

            cursor = await conn.execute(doc_sql, params)
            doc_rows = await cursor.fetchall()
            if not doc_rows:
                return []

            docs_by_id: dict[str, dict[str, str]] = {
                str(row["doc_id"]): {
                    "doc_id": str(row["doc_id"]),
                    "title": str(row["title"]),
                    "park_id": str(row["park_id"]),
                    "category": str(row["category"]),
                    "content": str(row["content"]),
                }
                for row in doc_rows
            }

            fts_ranks: dict[str, int] = {}
            if fts_expr:
                fts_cursor = await conn.execute(
                    """
                    SELECT doc_id, bm25(trails_fts) AS bm25_score
                    FROM trails_fts
                    WHERE trails_fts MATCH ?
                    ORDER BY bm25_score ASC
                    """,
                    (fts_expr,),
                )
                fts_rows = await fts_cursor.fetchall()
                rank_idx = 1
                for row in fts_rows:
                    doc_id = str(row["doc_id"])
                    if doc_id in docs_by_id:
                        fts_ranks[doc_id] = rank_idx
                        rank_idx += 1

            vec_cursor = await conn.execute(
                "SELECT doc_id, embedding_json FROM trails_vectors"
            )
            vec_rows = await vec_cursor.fetchall()
            vec_scores: dict[str, float] = {}
            for row in vec_rows:
                doc_id = str(row["doc_id"])
                if doc_id in docs_by_id:
                    doc_vec = json.loads(str(row["embedding_json"]))
                    vec_scores[doc_id] = _cosine_similarity(query_vec, doc_vec)

        vec_ordered = sorted(vec_scores.items(), key=lambda item: item[1], reverse=True)
        vec_ranks: dict[str, int] = {
            doc_id: idx for idx, (doc_id, _score) in enumerate(vec_ordered, start=1)
        }

        rrf_k = 60.0
        scored: list[tuple[str, float]] = []
        for doc_id in docs_by_id:
            cos_sim = vec_scores.get(doc_id, 0.0)
            in_fts = doc_id in fts_ranks
            if not in_fts and cos_sim < 0.28:
                continue
            score = 0.0
            if in_fts:
                score += 1.0 / (rrf_k + fts_ranks[doc_id])
            if cos_sim > 0.0:
                score += (1.0 / (rrf_k + vec_ranks.get(doc_id, 100))) + (0.25 * cos_sim)
            if normalized_park and docs_by_id[doc_id]["park_id"] == normalized_park:
                score += 0.02
            scored.append((doc_id, round(score, 6)))

        scored.sort(key=lambda item: (-item[1], item[0]))
        snippets: list[KnowledgeSnippet] = []
        for doc_id, score in scored[: query.top_k]:
            doc = docs_by_id[doc_id]
            excerpt = doc["content"][:597] + "..." if len(doc["content"]) > 600 else doc["content"]
            snippets.append(
                KnowledgeSnippet(
                    doc_id=doc["doc_id"],
                    title=doc["title"],
                    park_id=doc["park_id"],
                    category=doc["category"],
                    excerpt=excerpt,
                    score=max(0.0, score),
                )
            )
        return snippets


class DiscoveryEngineKnowledgeStore:
    """Cloud Vertex AI Search (Discovery Engine) implementation of TrailKnowledgeStore."""

    source_backend: Literal["discovery_engine"] = "discovery_engine"

    def __init__(
        self,
        *,
        project_id: str,
        data_store_id: str,
        location: str = "global",
        collection: str = "default_collection",
        serving_config: str = "default_search",
        client: Any | None = None,
    ) -> None:
        self.project_id = project_id
        self.data_store_id = data_store_id
        self.location = location
        self.collection = collection
        self.serving_config = serving_config
        self._client = client

    def _get_client(self) -> Any:
        if self._client is None:
            from google.cloud import discoveryengine_v1

            self._client = discoveryengine_v1.SearchServiceClient()
        return self._client

    def _serving_config_path(self) -> str:
        return (
            f"projects/{self.project_id}/locations/{self.location}/"
            f"collections/{self.collection}/dataStores/{self.data_store_id}/"
            f"servingConfigs/{self.serving_config}"
        )

    def _search_sync(self, query: TrailSearchInput) -> list[KnowledgeSnippet]:
        from google.cloud import discoveryengine_v1

        client = self._get_client()
        filters: list[str] = []
        if query.park_id:
            normalized = normalize_park_id(query.park_id)
            if normalized != "all":
                filters.append(f'park_id: ANY("{normalized}", "all_parks")')
        if query.category != "all":
            filters.append(f'category: ANY("{query.category}")')

        request = discoveryengine_v1.SearchRequest(
            serving_config=self._serving_config_path(),
            query=query.query,
            page_size=query.top_k,
            filter=" AND ".join(filters) if filters else "",
        )
        response = client.search(request=request)
        snippets: list[KnowledgeSnippet] = []
        for idx, result in enumerate(response.results):
            doc = result.document
            struct_data = dict(getattr(doc, "struct_data", {}) or {})
            derived = dict(getattr(doc, "derived_struct_data", {}) or {})
            raw_excerpt = str(
                struct_data.get("content")
                or struct_data.get("excerpt")
                or derived.get("extractive_answers", [{}])[0].get("content", "")
                or ""
            )
            excerpt = raw_excerpt[:597] + "..." if len(raw_excerpt) > 600 else raw_excerpt
            snippets.append(
                KnowledgeSnippet(
                    doc_id=str(getattr(doc, "id", f"de-{idx + 1}")),
                    title=str(struct_data.get("title") or derived.get("title") or "Park Guide"),
                    park_id=str(struct_data.get("park_id") or query.park_id or "all_parks"),
                    category=str(struct_data.get("category") or query.category),
                    excerpt=excerpt or "No excerpt available.",
                    score=round(max(0.0, 1.0 - (idx * 0.05)), 4),
                )
            )
            if len(snippets) >= query.top_k:
                break
        return snippets

    async def search(self, query: TrailSearchInput) -> list[KnowledgeSnippet]:
        """Run Vertex AI Search off the asyncio event loop and return typed snippets."""
        return await asyncio.to_thread(self._search_sync, query)


def get_knowledge_store(db_path: Path | str | None = None) -> TrailKnowledgeStore:
    """Return the active TrailKnowledgeStore backend selected by KNOWLEDGE_BACKEND."""
    backend = os.getenv("KNOWLEDGE_BACKEND", "sqlite").lower()
    if backend == "discovery_engine":
        project_id = os.getenv("GOOGLE_CLOUD_PROJECT")
        data_store_id = os.getenv("VERTEX_AI_SEARCH_DATA_STORE_ID") or os.getenv(
            "DISCOVERY_ENGINE_DATA_STORE_ID"
        )
        if project_id and data_store_id:
            return DiscoveryEngineKnowledgeStore(
                project_id=project_id,
                data_store_id=data_store_id,
                location=os.getenv("DISCOVERY_ENGINE_LOCATION", "global"),
            )
        logger.warning(
            "discovery_engine_config_incomplete_falling_back_to_sqlite",
            has_project=bool(project_id),
            has_data_store=bool(data_store_id),
        )
    return SqliteHybridKnowledgeStore(db_path=db_path)


def build_vertex_ai_search_tool() -> VertexAiSearchTool | None:
    """Return ADK VertexAiSearchTool when USE_VERTEX_AI_SEARCH_TOOL=true is configured."""
    enabled = os.getenv("USE_VERTEX_AI_SEARCH_TOOL", "false").strip().lower() in {
        "1",
        "true",
        "yes",
    }
    data_store_id = os.getenv("VERTEX_AI_SEARCH_DATA_STORE_ID") or os.getenv(
        "DISCOVERY_ENGINE_DATA_STORE_ID"
    )
    if not enabled or not data_store_id:
        return None
    return VertexAiSearchTool(
        data_store_id=data_store_id,
        bypass_multi_tools_limit=True,
    )


# --- MCP Toolset and Leave-No-Trace Skill Builders ---


def _resolve_mcp_oidc_audience() -> str | None:
    """Resolve the MCP OIDC audience via SecretProvider with safe fallback to MCP_SERVER_URL."""
    try:
        secret_value = get_secret_provider().get_secret(
            secret_id="trailwise-mcp-oidc-audience",
            env_var_fallback="MCP_OIDC_AUDIENCE",
        )
        if secret_value and not secret_value.startswith("<SET_"):
            return secret_value.strip()
    except Exception as exc:
        logger.debug(
            "mcp_oidc_audience_secret_fallback",
            error_type=type(exc).__name__,
        )

    fallback = (os.getenv("MCP_OIDC_AUDIENCE") or os.getenv("MCP_SERVER_URL") or "").strip()
    if fallback and not fallback.startswith("<SET_"):
        return fallback
    return None


def get_cloud_run_oidc_headers(readonly_context: Any = None) -> dict[str, str]:
    """Mint per-call Cloud Run OIDC ID token headers and inject W3C traceparent propagation."""
    del readonly_context
    base_headers: dict[str, str] = {}
    transport = os.getenv("MCP_TRANSPORT", "stdio").strip().lower()
    if transport in {"streamable_http", "streamable-http"}:
        audience = _resolve_mcp_oidc_audience()
        if audience:
            try:
                from google.auth.transport.requests import Request as GoogleAuthRequest
                from google.oauth2 import id_token

                token = id_token.fetch_id_token(GoogleAuthRequest(), audience.rstrip("/"))
                base_headers["Authorization"] = f"Bearer {token}"
            except Exception as exc:
                logger.warning(
                    "mcp_oidc_token_fetch_failed",
                    error_type=type(exc).__name__,
                )
    return build_mcp_trace_headers(base_headers)


def build_cascadia_mcp_toolset(
    allowed_tools: list[str] | None = None,
    *,
    kb_db_path: str | None = None,
) -> McpToolset:
    """Build an allowlisted dual-transport McpToolset for Cascadia Synthetic Parks.

    Enforces a strict allowlist against ``READ_ONLY_PARK_TOOLS`` to mitigate MCP
    Capability Injection and Confused Deputy threats.
    """
    requested = list(allowed_tools) if allowed_tools is not None else list(READ_ONLY_PARK_TOOLS)
    disallowed = [name for name in requested if name not in READ_ONLY_PARK_TOOLS]
    if disallowed:
        raise ValueError(
            f"Unapproved MCP tools requested (blocked by allowlist): {disallowed}"
        )

    transport = os.getenv("MCP_TRANSPORT", "stdio").strip().lower()
    header_provider = None
    connection_params: StdioConnectionParams | StreamableHTTPConnectionParams

    if transport in {"streamable_http", "streamable-http"}:
        mcp_url = os.environ["MCP_SERVER_URL"].rstrip("/")
        connection_params = StreamableHTTPConnectionParams(
            url=f"{mcp_url}/mcp",
            timeout=15.0,
        )
        header_provider = get_cloud_run_oidc_headers
    else:
        env = dict(os.environ)
        env["MCP_TRANSPORT"] = "stdio"
        resolved_kb = kb_db_path or os.getenv("TRAILWISE_KB_DB_PATH")
        if resolved_kb:
            env["TRAILWISE_KB_DB_PATH"] = resolved_kb
        connection_params = StdioConnectionParams(
            server_params=StdioServerParameters(
                command=sys.executable,
                args=["-m", "mcp_server.cascadia_parks_mcp"],
                cwd=str(PROJECT_ROOT),
                env=env,
            ),
            timeout=15.0,
        )

    return McpToolset(
        connection_params=connection_params,
        tool_filter=requested,
        header_provider=header_provider,
    )


def build_leave_no_trace_skill_toolset(
    skill_dir: Path | None = None,
) -> SkillToolset:
    """Load the progressive-disclosure leave_no_trace_packing Agent Skill into SkillToolset."""
    enable_adk_feature_flags()
    target_dir = skill_dir or (SKILLS_DIR / "leave_no_trace_packing")
    skill = load_skill_from_dir(target_dir)
    return SkillToolset(skills=[skill])


# --- Shared Async Synthetic Park Repository Helpers ---


async def _open_alternatives_for_park(
    conn: aiosqlite.Connection,
    park_id: str | None = None,
    exclude_trail_id: str | None = None,
) -> list[str]:
    if park_id:
        cursor = await conn.execute(
            """
            SELECT trail_id FROM trails
            WHERE park_id = ? AND trail_status != 'closed_seasonal'
            ORDER BY trail_id ASC
            """,
            (park_id,),
        )
        rows = await cursor.fetchall()
        alts = [str(r["trail_id"]) for r in rows if str(r["trail_id"]) != exclude_trail_id]
        if alts:
            return alts

    cursor = await conn.execute(
        """
        SELECT trail_id FROM trails
        WHERE trail_status != 'closed_seasonal'
        ORDER BY trail_id ASC
        """
    )
    rows = await cursor.fetchall()
    return [str(r["trail_id"]) for r in rows if str(r["trail_id"]) != exclude_trail_id][:3]


async def _compute_remaining_slots(
    conn: aiosqlite.Connection,
    trail_row: aiosqlite.Row,
    start_date: str,
) -> tuple[int, float, bool]:
    trail_id = str(trail_row["trail_id"])
    quota_cursor = await conn.execute(
        """
        SELECT remaining_slots, estimated_fee_usd, restricted_zone
        FROM permit_quotas
        WHERE trail_id = ? AND start_date = ?
        """,
        (trail_id, start_date),
    )
    quota_row = await quota_cursor.fetchone()
    if quota_row is not None:
        base_slots = int(quota_row["remaining_slots"])
        fee = float(quota_row["estimated_fee_usd"])
        restricted = bool(quota_row["restricted_zone"])
    else:
        base_slots = int(trail_row["default_remaining_slots"])
        fee = float(trail_row["estimated_fee_usd"])
        restricted = bool(trail_row["restricted_zone"])

    booked_cursor = await conn.execute(
        """
        SELECT COUNT(*) AS cnt FROM permits
        WHERE trail_id = ? AND start_date = ? AND status = 'confirmed'
        """,
        (trail_id, start_date),
    )
    booked_row = await booked_cursor.fetchone()
    booked_count = int(booked_row["cnt"]) if booked_row is not None else 0
    return max(0, base_slots - booked_count), fee, restricted


async def query_park_trails(
    park_id: str,
    *,
    difficulty: str | None = None,
    dog_friendly_only: bool = False,
    db_path: Path | str | None = None,
) -> TrailListOutput | ToolErrorResponse:
    """List synthetic Cascadia Synthetic Parks trails for a park with optional filters."""
    canonical_park = normalize_park_id(park_id)
    if canonical_park != "all" and canonical_park not in _VALID_PARK_IDS:
        return ToolErrorResponse(
            error_code="INVALID_PARK_ID",
            message=f"Unknown synthetic park_id '{park_id}'.",
            recovery_hint=(
                "Pass a valid Cascadia Synthetic Parks identifier or 'all' to list all parks."
            ),
            retryable=False,
            suggested_alternatives=list(_VALID_PARK_IDS),
        )

    normalized_diff: str | None = None
    if difficulty is not None:
        normalized_diff = difficulty.strip().lower()
        if normalized_diff not in {"easy", "moderate", "strenuous"}:
            return ToolErrorResponse(
                error_code="INVALID_FILTER",
                message=f"Unsupported difficulty filter '{difficulty}'.",
                recovery_hint="Use one of 'easy', 'moderate', or 'strenuous', or omit difficulty.",
                retryable=False,
                suggested_alternatives=["easy", "moderate", "strenuous"],
            )

    try:
        async with open_kb_connection(db_path) as conn:
            sql = """
                SELECT trail_id, name, park_id, distance_miles, elevation_gain_ft,
                       difficulty, dog_friendly, alpine_zone
                FROM trails
                WHERE 1=1
            """
            params: list[Any] = []
            if canonical_park != "all":
                sql += " AND park_id = ?"
                params.append(canonical_park)
            if normalized_diff is not None:
                sql += " AND difficulty = ?"
                params.append(normalized_diff)
            if dog_friendly_only:
                sql += " AND dog_friendly = 1"
            sql += " ORDER BY trail_id ASC"

            cursor = await conn.execute(sql, params)
            rows = await cursor.fetchall()
    except sqlite3.OperationalError:
        return ToolErrorResponse(
            error_code="STORE_TEMPORARILY_UNAVAILABLE",
            message="The Cascadia Synthetic Parks database is temporarily busy.",
            recovery_hint="Retry once after brief backoff without fabricating trail metadata.",
            retryable=True,
            suggested_alternatives=["Retry once after backoff"],
        )

    summaries = [
        TrailSummary(
            trail_id=str(row["trail_id"]),
            name=str(row["name"]),
            park_id=str(row["park_id"]),
            distance_miles=float(row["distance_miles"]),
            elevation_gain_ft=int(row["elevation_gain_ft"]),
            difficulty=str(row["difficulty"]),  # type: ignore[arg-type]
            dog_friendly=bool(row["dog_friendly"]),
            alpine_zone=bool(row["alpine_zone"]),
        )
        for row in rows
    ]
    return TrailListOutput(
        status="success",
        park_id=canonical_park,
        trails=summaries,
    )


async def query_trail_conditions(
    trail_id: str,
    target_date: str | None = None,
    *,
    db_path: Path | str | None = None,
) -> TrailConditionsOutput | ToolErrorResponse:
    """Fetch trail open/advisory/closure conditions and bear-canister rules."""
    if target_date is not None and validate_synthetic_date(target_date) is None:
        return ToolErrorResponse(
            error_code="INVALID_DATE_RANGE",
            message=f"Invalid target_date '{target_date}'. Expected YYYY-MM-DD in 2025..2030.",
            recovery_hint=(
                "Validate YYYY-MM-DD format within the synthetic park season before retrying."
            ),
            retryable=False,
            suggested_alternatives=["Use YYYY-MM-DD within 180 days"],
        )

    normalized_trail = trail_id.strip().upper()
    try:
        async with open_kb_connection(db_path) as conn:
            cursor = await conn.execute(
                "SELECT * FROM trails WHERE trail_id = ?",
                (normalized_trail,),
            )
            row = await cursor.fetchone()
            if row is None:
                return ToolErrorResponse(
                    error_code="INVALID_TRAIL_ID",
                    message=f"Synthetic trail '{trail_id}' does not exist in Cascadia Synthetic Parks.",
                    recovery_hint=(
                        "Call list_park_trails(park_id=...) to inspect valid synthetic trail IDs before retrying."
                    ),
                    retryable=False,
                    suggested_alternatives=["CR-101", "CR-102", "MP-201"],
                )

            if str(row["trail_status"]) == "closed_seasonal":
                alternatives = await _open_alternatives_for_park(
                    conn, str(row["park_id"]), exclude_trail_id=normalized_trail
                )
                return ToolErrorResponse(
                    error_code="TRAIL_CLOSED_SEASONAL",
                    message=(
                        f"Trail {normalized_trail} ({row['name']}) has status closed_seasonal: "
                        f"{row['weather_summary']}"
                    ),
                    recovery_hint=(
                        "Exclude this seasonally closed trail from itineraries and bookings; "
                        "select an open alternative and inform the hiker."
                    ),
                    retryable=False,
                    suggested_alternatives=alternatives,
                )

            advisories = json.loads(str(row["advisories_json"]))
            return TrailConditionsOutput(
                status="success",
                trail_id=normalized_trail,
                trail_status=str(row["trail_status"]),  # type: ignore[arg-type]
                weather_summary=str(row["weather_summary"]),
                advisories=[str(item) for item in advisories],
                bear_canister_required=bool(row["bear_canister_required"]),
            )
    except sqlite3.OperationalError:
        return ToolErrorResponse(
            error_code="STORE_TEMPORARILY_UNAVAILABLE",
            message="The Cascadia Synthetic Parks database is temporarily locked.",
            recovery_hint="Retry once after brief backoff without fabricating trail conditions.",
            retryable=True,
            suggested_alternatives=["Retry once after backoff"],
        )


async def query_permit_quota(
    trail_id: str,
    start_date: str,
    *,
    db_path: Path | str | None = None,
) -> PermitQuotaOutput | ToolErrorResponse:
    """Check synthetic remaining permit slots, estimated fees, and restricted-zone flags."""
    if validate_synthetic_date(start_date) is None:
        return ToolErrorResponse(
            error_code="INVALID_DATE_RANGE",
            message=f"Invalid start_date '{start_date}'. Expected YYYY-MM-DD in 2025..2030.",
            recovery_hint=(
                "Validate YYYY-MM-DD format (not in the past) and num_nights in 0..7 before asking user to confirm dates."
            ),
            retryable=False,
            suggested_alternatives=["Use YYYY-MM-DD within 180 days"],
        )

    normalized_trail = trail_id.strip().upper()
    try:
        async with open_kb_connection(db_path) as conn:
            cursor = await conn.execute(
                "SELECT * FROM trails WHERE trail_id = ?",
                (normalized_trail,),
            )
            row = await cursor.fetchone()
            if row is None:
                return ToolErrorResponse(
                    error_code="INVALID_TRAIL_ID",
                    message=f"Synthetic trail '{trail_id}' does not exist in Cascadia Synthetic Parks.",
                    recovery_hint=(
                        "Call list_park_trails(park_id=...) to inspect valid synthetic trail IDs before retrying."
                    ),
                    retryable=False,
                    suggested_alternatives=["CR-101", "CR-102", "MP-201"],
                )

            if str(row["trail_status"]) == "closed_seasonal":
                alternatives = await _open_alternatives_for_park(
                    conn, str(row["park_id"]), exclude_trail_id=normalized_trail
                )
                return ToolErrorResponse(
                    error_code="TRAIL_CLOSED_SEASONAL",
                    message=(
                        f"Permit bookings are suspended for {normalized_trail} ({row['name']}) "
                        "because the trail is closed_seasonal."
                    ),
                    recovery_hint=(
                        "Exclude this seasonally closed trail from itineraries and bookings; "
                        "select an open alternative and inform the hiker."
                    ),
                    retryable=False,
                    suggested_alternatives=alternatives,
                )

            remaining, fee, restricted = await _compute_remaining_slots(conn, row, start_date)
            if remaining <= 0:
                alternatives = await _open_alternatives_for_park(
                    conn, None, exclude_trail_id=normalized_trail
                )
                return ToolErrorResponse(
                    error_code="PERMIT_QUOTA_EXHAUSTED",
                    message=(
                        f"Permit quota is exhausted for {normalized_trail} on {start_date} "
                        "(0 remaining slots)."
                    ),
                    recovery_hint=(
                        "Inform the hiker slots are exhausted; propose an adjacent date or an open lower-demand trail."
                    ),
                    retryable=False,
                    suggested_alternatives=alternatives or ["MP-202", "GT-301"],
                )

            return PermitQuotaOutput(
                status="success",
                trail_id=normalized_trail,
                start_date=start_date,
                remaining_slots=remaining,
                estimated_fee_usd=fee,
                restricted_zone=restricted,
            )
    except sqlite3.OperationalError:
        return ToolErrorResponse(
            error_code="STORE_TEMPORARILY_UNAVAILABLE",
            message="The Cascadia Synthetic Parks quota store is temporarily busy.",
            recovery_hint="Retry once after brief backoff without fabricating quota availability.",
            retryable=True,
            suggested_alternatives=["Retry once after backoff"],
        )


async def _generate_confirmation_code(conn: aiosqlite.Connection, trail_id: str) -> str:
    prefix = trail_id.split("-", maxsplit=1)[0].upper()
    cursor = await conn.execute(
        "SELECT COUNT(*) AS cnt FROM permits WHERE confirmation_code LIKE ?",
        (f"{prefix}-SYN-%",),
    )
    row = await cursor.fetchone()
    offset = int(row["cnt"]) if row is not None else 0
    candidate_num = _DEFAULT_CONFIRMATION_START + offset
    while True:
        code = f"{prefix}-SYN-{candidate_num:04d}"
        exists_cursor = await conn.execute(
            "SELECT 1 FROM permits WHERE confirmation_code = ?",
            (code,),
        )
        if await exists_cursor.fetchone() is None:
            return code
        candidate_num += 1


def lookup_authoritative_permit_policy_sync(
    trail_id: str,
    start_date: str | None = None,
    *,
    db_path: Path | str | None = None,
) -> dict[str, Any] | None:
    """Synchronously read authoritative trail fee, restricted zone, and status from SQLite.

    Returns ``None`` when the trail cannot be verified (unknown trail ID or DB
    error) so HITL callers fail closed and require explicit human approval.
    """
    normalized_trail = trail_id.strip().upper()
    try:
        resolved = ensure_kb_db_ready(db_path)
        conn = sqlite3.connect(resolved, timeout=5.0)
        try:
            conn.row_factory = sqlite3.Row
            trail_row = conn.execute(
                """
                SELECT trail_id, trail_status, estimated_fee_usd, restricted_zone
                FROM trails
                WHERE trail_id = ?
                """,
                (normalized_trail,),
            ).fetchone()
            if trail_row is None:
                return None

            fee = float(trail_row["estimated_fee_usd"])
            restricted = bool(trail_row["restricted_zone"])
            if start_date:
                quota_row = conn.execute(
                    """
                    SELECT estimated_fee_usd, restricted_zone
                    FROM permit_quotas
                    WHERE trail_id = ? AND start_date = ?
                    """,
                    (normalized_trail, start_date.strip()),
                ).fetchone()
                if quota_row is not None:
                    fee = max(fee, float(quota_row["estimated_fee_usd"]))
                    restricted = restricted or bool(quota_row["restricted_zone"])

            return {
                "trail_id": str(trail_row["trail_id"]),
                "trail_status": str(trail_row["trail_status"]),
                "estimated_fee_usd": fee,
                "restricted_zone": restricted,
            }
        finally:
            conn.close()
    except (sqlite3.Error, OSError):
        return None


async def create_permit_reservation(
    request: PermitReservationInput,
    *,
    db_path: Path | str | None = None,
    enforce_hitl_confirmation: bool = False,
    hitl_confirmed: bool = False,
) -> tuple[PermitReservationOutput | ToolErrorResponse, str | None]:
    """Create or idempotently replay a synthetic permit reservation atomically in SQLite."""
    if validate_synthetic_date(request.start_date) is None:
        return (
            ToolErrorResponse(
                error_code="INVALID_DATE_RANGE",
                message=(
                    f"Invalid start_date '{request.start_date}'. Expected YYYY-MM-DD in 2025..2030."
                ),
                recovery_hint=(
                    "Validate YYYY-MM-DD format (not in the past) and num_nights in 0..7 before asking user to confirm dates."
                ),
                retryable=False,
                suggested_alternatives=["Use YYYY-MM-DD within 180 days"],
            ),
            None,
        )

    if request.permit_type == "overnight_backcountry" and request.num_nights < 1:
        return (
            ToolErrorResponse(
                error_code="INVALID_DATE_RANGE",
                message="Overnight backcountry permits require num_nights between 1 and 7.",
                recovery_hint=(
                    "Set num_nights >= 1 for overnight_backcountry or switch permit_type to day_use."
                ),
                retryable=False,
                suggested_alternatives=["Set num_nights=1", "Use permit_type='day_use'"],
            ),
            None,
        )

    if request.permit_type == "day_use" and request.num_nights != 0:
        return (
            ToolErrorResponse(
                error_code="INVALID_DATE_RANGE",
                message="Day-use passes require num_nights=0.",
                recovery_hint=(
                    "Set num_nights=0 for day_use or switch permit_type to overnight_backcountry."
                ),
                retryable=False,
                suggested_alternatives=["Set num_nights=0", "Use permit_type='overnight_backcountry'"],
            ),
            None,
        )

    normalized_trail = request.trail_id.strip().upper()
    try:
        async with open_kb_connection(db_path, isolation_level=None) as conn:
            committed = False
            await conn.execute("BEGIN IMMEDIATE")
            try:
                # 1. Check idempotency key FIRST inside the atomic write lock so retries never double-book.
                existing_cursor = await conn.execute(
                    """
                    SELECT p.confirmation_code, p.trail_id, p.total_fee_usd, t.park_id
                    FROM permits p
                    LEFT JOIN trails t ON p.trail_id = t.trail_id
                    WHERE p.reservation_request_id = ?
                    """,
                    (request.reservation_request_id,),
                )
                existing = await existing_cursor.fetchone()
                if existing is not None:
                    return (
                        PermitReservationOutput(
                            status="success",
                            confirmation_code=str(existing["confirmation_code"]),
                            trail_id=str(existing["trail_id"]),
                            total_fee_usd=float(existing["total_fee_usd"]),
                            idempotent_replay=True,
                        ),
                        str(existing["park_id"]) if existing["park_id"] else None,
                    )

                # 2. Verify trail existence and seasonal closure status.
                trail_cursor = await conn.execute(
                    "SELECT * FROM trails WHERE trail_id = ?",
                    (normalized_trail,),
                )
                trail_row = await trail_cursor.fetchone()
                if trail_row is None:
                    return (
                        ToolErrorResponse(
                            error_code="INVALID_TRAIL_ID",
                            message=(
                                f"Synthetic trail '{request.trail_id}' does not exist in Cascadia Synthetic Parks."
                            ),
                            recovery_hint=(
                                "Call list_park_trails(park_id=...) to inspect valid synthetic trail IDs before retrying."
                            ),
                            retryable=False,
                            suggested_alternatives=["CR-101", "CR-102", "MP-201"],
                        ),
                        None,
                    )

                park_id = str(trail_row["park_id"])
                if str(trail_row["trail_status"]) == "closed_seasonal":
                    alternatives = await _open_alternatives_for_park(
                        conn, park_id, exclude_trail_id=normalized_trail
                    )
                    return (
                        ToolErrorResponse(
                            error_code="TRAIL_CLOSED_SEASONAL",
                            message=(
                                f"Cannot reserve permit for {normalized_trail} ({trail_row['name']}): "
                                "trail is closed_seasonal."
                            ),
                            recovery_hint=(
                                "Exclude this seasonally closed trail from itineraries and bookings; "
                                "select an open alternative and inform the hiker."
                            ),
                            retryable=False,
                            suggested_alternatives=alternatives,
                        ),
                        None,
                    )

                remaining, authoritative_fee, authoritative_restricted = (
                    await _compute_remaining_slots(conn, trail_row, request.start_date)
                )

                # 3. Defense-in-depth HITL gate against authoritative DB metadata before any insert.
                total_fee = authoritative_fee if authoritative_fee > 0 else request.estimated_fee_usd
                restricted = authoritative_restricted or request.restricted_zone
                requires_hitl = (
                    request.permit_type == "overnight_backcountry"
                    or total_fee >= 50.0
                    or request.estimated_fee_usd >= 50.0
                    or restricted
                )
                if enforce_hitl_confirmation and requires_hitl and not hitl_confirmed:
                    return (
                        ToolErrorResponse(
                            error_code="HITL_CONFIRMATION_REQUIRED",
                            message=(
                                f"Explicit human confirmation is required before reserving {normalized_trail} "
                                f"(authoritative fee ${total_fee:.2f}, restricted_zone={restricted}, "
                                f"permit_type={request.permit_type})."
                            ),
                            recovery_hint=(
                                "Obtain explicit user confirmation via ADK resumable confirmation hooks "
                                "using authoritative fee and restricted_zone values from check_permit_quota "
                                "before retrying reserve_backcountry_permit."
                            ),
                            retryable=False,
                            suggested_alternatives=["Request user confirmation before booking"],
                        ),
                        None,
                    )

                if remaining <= 0:
                    alternatives = await _open_alternatives_for_park(
                        conn, None, exclude_trail_id=normalized_trail
                    )
                    return (
                        ToolErrorResponse(
                            error_code="PERMIT_QUOTA_EXHAUSTED",
                            message=(
                                f"No remaining permit slots on {normalized_trail} for {request.start_date}."
                            ),
                            recovery_hint=(
                                "Inform the hiker slots are exhausted; propose an adjacent date or an open lower-demand trail."
                            ),
                            retryable=False,
                            suggested_alternatives=alternatives or ["MP-202", "GT-301"],
                        ),
                        None,
                    )

                now_iso = datetime.now(UTC).isoformat()
                confirmation_code = await _generate_confirmation_code(conn, normalized_trail)

                try:
                    await conn.execute(
                        """
                        INSERT INTO permits (
                            reservation_request_id, confirmation_code, trail_id,
                            start_date, num_nights, party_size, permit_type,
                            total_fee_usd, restricted_zone, status, created_at, updated_at
                        )
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'confirmed', ?, ?)
                        """,
                        (
                            request.reservation_request_id,
                            confirmation_code,
                            normalized_trail,
                            request.start_date,
                            request.num_nights,
                            request.party_size,
                            request.permit_type,
                            total_fee,
                            int(bool(restricted)),
                            now_iso,
                            now_iso,
                        ),
                    )
                    await conn.execute("COMMIT")
                    committed = True
                except sqlite3.IntegrityError:
                    replay_cursor = await conn.execute(
                        """
                        SELECT confirmation_code, trail_id, total_fee_usd
                        FROM permits
                        WHERE reservation_request_id = ?
                        """,
                        (request.reservation_request_id,),
                    )
                    replay = await replay_cursor.fetchone()
                    if replay is not None:
                        return (
                            PermitReservationOutput(
                                status="success",
                                confirmation_code=str(replay["confirmation_code"]),
                                trail_id=str(replay["trail_id"]),
                                total_fee_usd=float(replay["total_fee_usd"]),
                                idempotent_replay=True,
                            ),
                            park_id,
                        )
                    raise

                return (
                    PermitReservationOutput(
                        status="success",
                        confirmation_code=confirmation_code,
                        trail_id=normalized_trail,
                        total_fee_usd=total_fee,
                        idempotent_replay=False,
                    ),
                    park_id,
                )
            finally:
                if not committed:
                    await conn.execute("ROLLBACK")
    except sqlite3.OperationalError:
        return (
            ToolErrorResponse(
                error_code="STORE_TEMPORARILY_UNAVAILABLE",
                message="Synthetic permit ledger is temporarily locked.",
                recovery_hint=(
                    "Transient DB/search lock occurred; retry once preserving "
                    "reservation_request_id, else report safely without fabricating data."
                ),
                retryable=True,
                suggested_alternatives=["Retry once after backoff"],
            ),
            None,
        )


async def cancel_permit_reservation(
    request: PermitCancellationInput,
    *,
    db_path: Path | str | None = None,
) -> PermitCancellationOutput | ToolErrorResponse:
    """Cancel an existing synthetic Cascadia Synthetic Parks permit by confirmation code."""
    normalized_code = request.confirmation_code.strip().upper()
    try:
        async with open_kb_connection(db_path) as conn:
            cursor = await conn.execute(
                """
                SELECT confirmation_code, start_date, status
                FROM permits
                WHERE confirmation_code = ?
                """,
                (normalized_code,),
            )
            row = await cursor.fetchone()
            if row is None:
                return ToolErrorResponse(
                    error_code="PERMIT_NOT_FOUND",
                    message=f"No synthetic permit found with confirmation code '{normalized_code}'.",
                    recovery_hint=(
                        "Confirm the synthetic confirmation code format (for example, CR-SYN-4092) "
                        "with the hiker before retrying cancellation."
                    ),
                    retryable=False,
                    suggested_alternatives=["Verify confirmation code with hiker"],
                )

            if str(row["status"]) == "cancelled":
                return ToolErrorResponse(
                    error_code="PERMIT_ALREADY_CANCELLED",
                    message=f"Permit '{normalized_code}' has already been cancelled.",
                    recovery_hint=(
                        "Inform the hiker that this permit is already cancelled; no further write is needed."
                    ),
                    retryable=False,
                    suggested_alternatives=["Inform hiker permit is already cancelled"],
                )

            parsed_start = validate_synthetic_date(str(row["start_date"]))
            ref_date = get_synthetic_reference_date()
            refund_eligible = bool(
                parsed_start is not None and (parsed_start - ref_date).days >= 7
            )
            now_iso = datetime.now(UTC).isoformat()
            await conn.execute(
                """
                UPDATE permits
                SET status = 'cancelled', cancellation_reason = ?, updated_at = ?
                WHERE confirmation_code = ?
                """,
                (request.reason, now_iso, normalized_code),
            )
            await conn.commit()

            return PermitCancellationOutput(
                status="success",
                confirmation_code=normalized_code,
                refund_eligible=refund_eligible,
            )
    except sqlite3.OperationalError:
        return ToolErrorResponse(
            error_code="STORE_TEMPORARILY_UNAVAILABLE",
            message="Synthetic permit ledger is temporarily locked during cancellation.",
            recovery_hint="Retry once after brief backoff; never assume cancellation succeeded without confirmation.",
            retryable=True,
            suggested_alternatives=["Retry once after backoff"],
        )


__all__ = [
    "DiscoveryEngineKnowledgeStore",
    "READ_ONLY_PARK_TOOLS",
    "SqliteHybridKnowledgeStore",
    "TrailKnowledgeStore",
    "build_artifact_service",
    "build_cascadia_mcp_toolset",
    "build_leave_no_trace_skill_toolset",
    "build_memory_service",
    "build_session_service",
    "build_vertex_ai_search_tool",
    "cancel_permit_reservation",
    "create_permit_reservation",
    "ensure_kb_db_ready",
    "get_cloud_run_oidc_headers",
    "get_kb_db_path",
    "get_knowledge_store",
    "get_synthetic_reference_date",
    "lookup_authoritative_permit_policy_sync",
    "normalize_park_id",
    "open_kb_connection",
    "query_park_trails",
    "query_permit_quota",
    "query_trail_conditions",
    "resolve_agent_engine_location",
    "validate_synthetic_date",
]
