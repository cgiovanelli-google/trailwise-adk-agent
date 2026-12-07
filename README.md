# TrailWise: Backcountry Trip and Permit Concierge Agent

**TrailWise** is an open-source multi-agent backcountry trip planner and wilderness permit concierge built with **Google ADK in Python** (`google-adk >= 2.14.1`, Python `>= 3.11`) and **google-agents-cli 1.17.0**.

All parks, trails, advisories, quotas, fees, confirmation codes, and hiker profiles in this repository belong strictly to the fictional **Cascadia Synthetic Parks** domain (`Cedar Ridge Wilderness`, `Misty Pine Loop`, and `Granite Tarn Basin`). The repository contains zero proprietary code, production data, private URLs, or credentials, and `uv.lock` resolves strictly against public PyPI (`https://pypi.org/simple`).

---

## Architecture Overview

TrailWise implements a Level 3 (L3) multi-agent harness inside a top-level ADK 2.x `App` container (`app/agent.py`, `name="app"`):

```text
App(name="app", resumable=True, compaction=EventsCompactionConfig,
    plugins=[TrailWiseObservabilityPlugin, TrailWiseSafetyPlugin, ContextFilterPlugin(8)])
  +-- trailwise_coordinator (gemini-3.8-flash, ThinkingLevel.LOW)
        |-- Tools: PreloadMemoryTool, LoadMemoryTool, itinerary_planning_workflow (NodeTool)
        |-- Sub-agent: trail_lookup_agent (mode="single_turn", gemini-3.8-flash)
        |-- Sub-agent: permit_concierge_agent (gemini-3.8-flash, resumable HITL)
        +-- Workflow Tool: itinerary_planning_workflow (input_schema=TripPlanRequest)
              START -> (trail_scout_agent [Flash], gear_and_safety_agent [Flash])
                    -> merge_trip_research (JoinNode)
                    -> itinerary_architect_agent [gemini-3.1-pro-preview, Vertex global]
                    -> safety_critic_agent [gemini-3.8-flash]
                    -> evaluate_audit_route (@node)
                         |-- route="revise" (revision_count < 2) -> itinerary_architect_agent
                         +-- route="approved" / DEFAULT_ROUTE -> package_itinerary_output
```

### Core Capabilities

1. **Synthetic Cascadia Synthetic Parks Domain**:
   - **Cedar Ridge Wilderness**: `CR-101` Alpine Loop (open, alpine bear canister required, $65 overnight permit), `CR-102` Pine Creek Out-and-Back, `CR-103` Summit Traverse (seasonally closed for synthetic snowpack).
   - **Misty Pine Loop**: `MP-201` Fern Valley Walk (dog-friendly, $15 day-use pass), `MP-202` Riverbend Overnight.
   - **Granite Tarn Basin**: `GT-301` Tarn Overlook Day Trail, `GT-302` High Pass Backcountry Circuit (restricted alpine zone).
2. **Typed Tools, Allowlisted MCP, and A2A Interoperability**:
   - Four Python `FunctionTool` operations in `app/tools.py`: `search_trail_knowledge_base` (with automatic artifact offload above 4 KB), `calculate_pack_weight_budget`, `reserve_backcountry_permit`, and `cancel_backcountry_permit`.
   - Three read-only synthetic MCP tools served by `mcp_server/cascadia_parks_mcp.py` (`list_park_trails`, `get_trail_conditions`, `check_permit_quota`) via `McpToolset` with an explicit `tool_filter` allowlist over stdio locally or Streamable HTTP (`streamable_http` / `streamable-http`) with per-call OIDC tokens resolved via `SecretProvider` (`trailwise-mcp-oidc-audience`) in cloud deployments.
   - Strict Pydantic v2 input, output, and `ToolErrorResponse` schemas (`extra="forbid"`) in `app/schemas.py` returning actionable `recovery_hint` text on domain failures.
   - A2A Agent Card mounted via FastAPI lifespan in `app/fast_api_app.py` and `app/app_utils/a2a.py`, alongside Vertex AI Reasoning Engine routes (`app/app_utils/reasoning_engine_adapter.py`) dispatching session and query methods while preserving metadata-only span privacy.
3. **Context Engineering, Compaction, Persistent Storage, Memory, and Skills**:
   - Immutable `TRAILWISE_CONSTITUTION` bound to `static_instruction` for implicit prefix caching, with scoped dynamic templates (`{user:hiking_profile?}`, `{user:last_visited_park?}`, `{app:park_season_mode?}`, `{temp:active_itinerary_id?}`, `{pending_permit_request_id?}`).
   - `EventsCompactionConfig` backed by `LlmEventSummarizer` on `gemini-3.5-flash-lite` paired with `ContextFilterPlugin(num_invocations_to_keep=8)`.
   - Cloud-safe service wiring in `app/config.py` and `app/app_utils/services.py`: SQLite `DatabaseSessionService` and `SqliteMemoryService` locally, transitioning cleanly to regional `VertexAiSessionService` and `VertexAiMemoryBankService` (pinned to `GOOGLE_CLOUD_AGENT_ENGINE_LOCATION`, never `global`) and GCS `GcsArtifactService` (`ARTIFACT_BUCKET` or `LOGS_BUCKET_NAME`) on Vertex AI Agent Runtime.
   - Hybrid SQLite FTS5 plus vector `TrailKnowledgeStore` with a `DiscoveryEngineKnowledgeStore` cloud adapter and optional `VertexAiSearchTool(bypass_multi_tools_limit=True)`.
   - Non-blocking, deep-copied, PII-scrubbed background `add_events_to_memory` tasks and progressive-disclosure `SkillToolset` loading `skills/leave_no_trace_packing/SKILL.md` and `references/alpine_checklist.md`.
4. **Resumable Human-in-the-Loop (HITL) and Defense-in-Depth Guardrails**:
   - `ResumabilityConfig(is_resumable=True)` with `requires_permit_approval` verifying authoritative database trail fees and restricted-zone flags (failing closed on unknown trails) before auto-approving $15 day passes or pausing `reserve_backcountry_permit` for overnight permits, restricted zones, or fees `>= $50.00`. `reserve_backcountry_permit` re-verifies `tool_confirmation` against authoritative DB metadata before inserting inside an atomic `BEGIN IMMEDIATE` transaction, rejecting unconfirmed high-stakes bookings with `HITL_CONFIRMATION_REQUIRED`. `cancel_backcountry_permit` always requires confirmation.
   - Session-scoped `pending_permit_request_id` combined with SQLite `UNIQUE(reservation_request_id)` guarantees idempotent pause and resume replay.
   - `TrailWiseSafetyPlugin` enforces async-safe ingress PII redaction (`redact_text_async`), Model Armor (`MODEL_ARMOR_TEMPLATE` offloaded via `asyncio.to_thread`) or local regex prompt/output screening (`policies/guardrail_rules.yaml`), exclusion of ADK 2.x fenced dynamic instructions and internal workflow `node_input` payloads from raw user length checks, approved tool allowlisting (including `trail_lookup_agent`, `discovery_engine_search`, `search_skills`, and `unload_skill`), a 12-call-per-turn circuit breaker, and safe `UNEXPECTED_TOOL_ERROR` recovery.
5. **Three-Pillar Observability and Privacy-First Telemetry**:
   - `structlog` JSON logging (`app/observability/logging.py`) with zero bare `print()` calls in `app/` (enforced by Ruff `T201`), OpenTelemetry `trace_id`/`span_id` correlation, and recursive `PIIRedactor` scrubbing.
   - `TrailWiseObservabilityPlugin` pairs `tool_intent`/`tool_outcome` records by `tool_context.function_call_id` (including paired `status="blocked"` outcome emission during `after_run_callback` for short-circuited tools) and records `llm_intent`/`llm_outcome` token metrics.
   - OpenTelemetry helper attributes (`trailwise.*`) and W3C `traceparent` propagation (`app/observability/tracing.py`) paired with metadata-only capture defaults (`OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT=NO_CONTENT`, `ADK_CAPTURE_MESSAGE_CONTENT_IN_SPANS=false`) and `ENABLE_ADK_WEB=false` in containers and cloud deployments.

---

## Repository Structure

```text
trailwise-adk-agent/
├── README.md
├── AGENTS.md
├── pyproject.toml
├── uv.lock
├── agents-cli-manifest.yaml
├── Dockerfile
├── .env.example
├── .gitignore
├── app/
│   ├── __init__.py
│   ├── agent.py                     # trailwise_coordinator + App(name="app", ...)
│   ├── config.py                    # Strategic model tiers, cloud-safe defaults, retry factories
│   ├── prompts.py                   # TRAILWISE_CONSTITUTION static_instruction + templates
│   ├── schemas.py                   # Strict Pydantic v2 models + ToolErrorResponse
│   ├── tools.py                     # 4 cohesive FunctionTools + authoritative DB HITL gate
│   ├── workflow.py                  # ADK 2.x Workflow graph + sub-agent factories
│   ├── fast_api_app.py              # get_fast_api_app + A2A lifespan + Agent Runtime routes
│   ├── app_utils/                   # a2a.py, services.py, reasoning_engine_adapter.py
│   ├── plugins/                     # observability_plugin.py, safety_plugin.py
│   ├── observability/               # logging.py (structlog JSON), tracing.py (OTel)
│   └── security/                    # pii_redactor.py (Cloud DLP + local), secrets.py
├── mcp_server/
│   ├── __init__.py
│   └── cascadia_parks_mcp.py        # Synthetic FastMCP server (stdio / Streamable HTTP)
├── skills/
│   └── leave_no_trace_packing/      # Progressive-disclosure SKILL.md + alpine_checklist.md
├── policies/
│   └── guardrail_rules.yaml         # Declarative injection, output, and tool-budget rules
├── data/
│   ├── seed_cascadia_parks.json     # Synthetic parks, trails, quotas, Leave-No-Trace corpus
│   └── seed_db.py                   # Deterministic SQLite FTS5 + permits table seeder
├── tests/
│   ├── unit/                        # Deterministic zero-network unit tests
│   ├── integration/                 # SQLite, FastMCP stdio, InMemoryRunner, HITL, A2A tests
│   └── eval/                        # ADK evalset, agents-cli eval config, custom metrics
├── deployment/
│   └── terraform/                   # Modular single-project and CI/CD Terraform IaC
└── .github/
    └── workflows/                   # 3-phase CI/CD (pr_checks, staging, deploy-to-prod)
```

---

## 95-Point Capstone Rubric Summary

| Category | Criteria (5 pts each) | Max Pts | Primary Code Evidence |
| :--- | :--- | :---: | :--- |
| **1. Tool and Interface Design** | Comprehensive Docstrings, Descriptive Naming, Explicit JSON Schemas, Guided Error Handling | 20 | `app/tools.py`, `app/schemas.py`, `mcp_server/cascadia_parks_mcp.py`, `app/app_utils/a2a.py` |
| **2. Context and Memory** | Robust System Instructions, History Compaction, Persistent Session State, Async Memory Operations | 20 | `app/prompts.py`, `app/agent.py`, `app/app_utils/services.py`, `skills/leave_no_trace_packing/` |
| **3. Orchestration and Logic** | Multi-Agent Patterns, Strategic Model Routing, Guardrails and Policy Plugins, Human-in-the-Loop Hooks | 20 | `app/workflow.py`, `app/config.py`, `app/plugins/safety_plugin.py`, `policies/guardrail_rules.yaml`, `app/tools.py` |
| **4. Observability and Tracing** | Structured JSON Logging, Intent vs. Outcome Capture, Distributed Tracing, Active PII Redaction | 20 | `app/observability/logging.py`, `app/plugins/observability_plugin.py`, `app/observability/tracing.py`, `app/security/pii_redactor.py` |
| **5. Infrastructure and CI/CD** | Automated Evaluation Suites, Infrastructure as Code, Secure Secret Management | 15 | `tests/eval/`, `deployment/terraform/`, `.github/workflows/`, `app/security/secrets.py` |
| **Total** | **19 Criteria** | **95** | All modules verified via unit, integration, eval, lint, and Terraform checks |

---

## Local Setup and Quick Start

Prerequisites: Python `3.11` to `3.13`, `uv`, and optionally `google-agents-cli 1.17.0` and `terraform >= 1.7.0`.

```bash
# 1. Install runtime and development dependencies from public PyPI
uv sync --frozen --dev

# 2. Seed the deterministic synthetic Cascadia Synthetic Parks SQLite database
uv run python data/seed_db.py

# 3. Create a local environment file from placeholders (never commit .env)
cp .env.example .env

# 4. Run the interactive ADK web UI locally (requires GEMINI_API_KEY in .env)
uv run adk web .
```

---

## Using `google-agents-cli` (1.17.0)

TrailWise ships an `agents-cli-manifest.yaml` aligned with `google-agents-cli 1.17.0` (`framework: google-adk`, `deployment_target: agent_runtime`, `region: us-central1`, `is_a2a: true`):

```bash
# Install google-agents-cli
uv tool install google-agents-cli==1.17.0

# Inspect manifest metadata and active agent directory
agents-cli info

# Execute a local single-turn smoke prompt against app/agent.py
agents-cli run "Check conditions on CR-101 Alpine Loop for next Saturday."

# Run managed Vertex AI + custom code-metric evaluations (requires GCP auth and --project)
agents-cli eval run \
  --project "$GOOGLE_CLOUD_PROJECT" \
  --region "${GOOGLE_CLOUD_AGENT_ENGINE_LOCATION:-us-central1}" \
  --dataset tests/eval/datasets/golden_cases.json \
  --config tests/eval/eval_config.yaml

# Preview Terraform infrastructure and deployment plan without mutating cloud resources
agents-cli infra single-project
agents-cli deploy --dry-run --project "$GOOGLE_CLOUD_PROJECT"

# Deploy to Vertex AI Agent Runtime with Secret Manager references and Model Armor wiring
agents-cli deploy \
  --project "$GOOGLE_CLOUD_PROJECT" \
  --secrets "MCP_OIDC_AUDIENCE=trailwise-mcp-oidc-audience" \
  --env-vars "APP_ENV=staging,GOOGLE_GENAI_USE_VERTEXAI=True,GOOGLE_CLOUD_LOCATION=global,GOOGLE_CLOUD_AGENT_ENGINE_LOCATION=us-central1,ENABLE_ADK_WEB=false,PII_REDACTOR_MODE=cloud_dlp,GUARDRAIL_MODE=model_armor,MODEL_ARMOR_TEMPLATE=$MODEL_ARMOR_TEMPLATE"

# Verify a deployed Agent Runtime endpoint over A2A
agents-cli run --url "$DEPLOYED_AGENT_URL" --mode a2a \
  "Check conditions on CR-101 Alpine Loop."
```

---

## Testing, Linting, Evaluation, and Infrastructure Checks

All unit, integration, and eval-schema/metric tests run deterministically offline without live API keys. Live LLM evaluation suites are explicitly opt-in (`RUN_LIVE_EVALS=true`).

```bash
# Lint (includes Ruff T201 banning bare print() calls in app/ and mcp_server/)
uv run ruff check .

# Static type checking
uv run mypy app mcp_server

# Unit, integration, and offline evaluation schema/metric suites
uv run pytest tests/ -v

# Opt-in live ADK golden evaluation suite (requires GEMINI_API_KEY or Vertex AI auth)
RUN_LIVE_EVALS=true uv run pytest tests/eval/test_golden_eval.py -m eval -v

# Terraform formatting and syntax validation (no cloud state mutation)
terraform -chdir=deployment/terraform/single-project fmt -check -recursive
terraform -chdir=deployment/terraform/single-project init -backend=false
terraform -chdir=deployment/terraform/single-project validate
terraform -chdir=deployment/terraform/cicd fmt -check -recursive
terraform -chdir=deployment/terraform/cicd init -backend=false
terraform -chdir=deployment/terraform/cicd validate
```

### CI/CD Opt-In Cloud Gates

- **Phase 1 (`.github/workflows/pr_checks.yaml`)**: Runs on every `pull_request` and `push` to `main` for secret scanning, public PyPI lockfile validation, Ruff, mypy, unit/integration/offline eval tests, and Terraform validation. Live LLM evaluations (`pytest -m eval`) run only when `vars.ENABLE_PR_LLM_EVALS == 'true'` and `secrets.STAGING_EVAL_GEMINI_KEY` is configured; Vertex AI `agents-cli eval run` runs in a separate WIF-authenticated job only when `STAGING_WIF_PROVIDER` and `STAGING_PROJECT_ID` are set.
- **Phase 2 (`.github/workflows/staging.yaml`)**: Triggers on `push` to `main` or `workflow_dispatch` only when `STAGING_WIF_PROVIDER`, `STAGING_DEPLOYER_SA`, and `STAGING_PROJECT_ID` repository variables are configured, cleanly skipping on public forks or unconfigured repositories.
- **Phase 3 (`.github/workflows/deploy-to-prod.yaml`)**: Protected by the `production` GitHub Environment manual approval gate and keyless WIF guards, verifying `guardrail_output_blocked` and multi-agent error rates after rollout.

---

## Security and Privacy Posture

- **Secrets**: `app/security/secrets.py` (`SecretProvider`) permits environment fallback only when `APP_ENV=local` and rejects `<SET_...>` placeholders. In `staging` and `prod`, it reads platform-injected Secret Manager values or queries Google Cloud Secret Manager directly and fails closed if `GOOGLE_CLOUD_PROJECT` is unset. Per-secret `roles/secretmanager.secretAccessor` bindings live in `deployment/terraform/single-project/secrets.tf`.
- **Three-Layer PII Redaction**: `PIIRedactor` (`app/security/pii_redactor.py`) supports Cloud DLP (offloaded via `asyncio.to_thread` in async plugin callbacks) with fail-closed local regex fallback and runs at user ingress (`TrailWiseSafetyPlugin.on_user_message_callback`), structured logs (`pii_redaction_processor`), and async memory consolidation (`schedule_async_memory_consolidation`).
- **Privacy-First Telemetry**: Deployment defaults set `OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT=NO_CONTENT`, `OTEL_INSTRUMENTATION_GENAI_COMPLETION_HOOK=none`, `ADK_CAPTURE_MESSAGE_CONTENT_IN_SPANS=false`, and `ENABLE_ADK_WEB=false`, with 30-day retention caps on optional GCS `completions/` objects and BigQuery `agent_events` daily partitions (`time_partitioning.expiration_ms = 2592000000` with `expiration_time` omitted so the table remains intact).

---

## Public Documentation References

- [ADK Official Documentation](https://google.github.io/adk-docs/)
- [ADK Python Repository](https://github.com/google/adk-python)
- [Agent2Agent (A2A) Protocol Specification](https://a2a-protocol.org/latest/)
- [Agent Skills Specification](https://agentskills.io/)
- [Vertex AI Agent Engine Overview](https://docs.cloud.google.com/agent-builder/agent-engine/overview)
