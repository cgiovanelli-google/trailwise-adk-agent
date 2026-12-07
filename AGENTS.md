# TrailWise Coding Agent Guide

This repository contains **TrailWise**, a synthetic backcountry trip and permit concierge agent built on Google ADK in Python (`google-adk`) and `google-agents-cli 1.17.0`.

## Synthetic Domain and Security Boundaries

- Operate strictly within the fictional **Cascadia Synthetic Parks** domain (`Cedar Ridge Wilderness`, `Misty Pine Loop`, and `Granite Tarn Basin`), using RFC 2606 example emails (`alex.rivera@example.com`), fictional 555-01xx telephone numbers (`555-014-8821`), and synthetic codes (`CR-SYN-4092`).
- Keep `pyproject.toml` pinned to public PyPI (`[[tool.uv.index]]` pointing to `https://pypi.org/simple`) so `uv.lock` contains only `pypi.org` and `files.pythonhosted.org` URLs.
- Never commit `.env`, service account JSON keys, private key files, Terraform state files, or local SQLite database files.
- Never hardcode API keys or secrets. Use `app/security/secrets.py` (`SecretProvider`), which restricts local environment fallback to `APP_ENV=local` and requires Google Cloud Secret Manager in non-local environments.

## Architecture Contracts

- `app/agent.py` exports `root_agent` (`trailwise_coordinator`) and `app = App(name="app", root_agent=trailwise_coordinator, ...)`. Keep `App.name` equal to `"app"` so `adk web`, `adk api_server`, `agents-cli run`, and `agents-cli eval run` resolve sessions cleanly.
- Keep `TrailWiseObservabilityPlugin()` registered before `TrailWiseSafetyPlugin()` in `App(plugins=[...])` so `on_tool_error_callback` logs `tool_outcome` before safety returns a guided `ToolErrorResponse`, and `after_run_callback` emits paired `status="blocked"` outcomes for short-circuited tools.
- Place immutable persona, safety, grounding, and HITL rules in `TRAILWISE_CONSTITUTION` (`static_instruction`) and reserve dynamic `instruction` for optional session state placeholders (`{user:hiking_profile?}`, `{temp:active_itinerary_id?}`). `TrailWiseSafetyPlugin` excludes ADK 2.x fenced dynamic instructions and internal workflow `node_input` payloads from raw user message length checks.
- Keep high-stakes permit tools (`reserve_backcountry_permit`, `cancel_backcountry_permit`) directly under `permit_concierge_agent` beneath the top-level resumable `App` with unprefixed session-scoped `pending_permit_request_id`, authoritative database HITL verification (`HITL_CONFIRMATION_REQUIRED`), and atomic `BEGIN IMMEDIATE` quota checks.
- Keep regional Vertex AI Agent Engine resources (`VertexAiSessionService`, `VertexAiMemoryBankService`) on `GOOGLE_CLOUD_AGENT_ENGINE_LOCATION` (never `global`), while routing Gemini 3 preview models (`gemini-3.1-pro-preview`) to `location="global"` on Vertex AI.
- Keep `session_service_uri` and `memory_service_uri` equal to `None` when `GOOGLE_CLOUD_AGENT_ENGINE_ID` is set or `APP_ENV != "local"`, keep `ENABLE_ADK_WEB=false` in containers and cloud deployments, and wire `MODEL_ARMOR_TEMPLATE` when `GUARDRAIL_MODE=model_armor`.
- Never call bare `print()` inside `app/` or `mcp_server/` (enforced by Ruff rule `T201`). Always use structured JSON logging via `app.observability.logging.get_logger(__name__)`.
- Return structured `ToolErrorResponse` dictionaries with actionable `recovery_hint` text instead of raising raw exceptions for expected domain failures (such as closed trail `CR-103` or exhausted permit quotas).

## Standard Local Commands

```bash
# Install dependencies strictly from public PyPI lockfile
uv sync --frozen --dev

# Seed deterministic synthetic Cascadia Synthetic Parks SQLite database
uv run python data/seed_db.py

# Lint and static typecheck
uv run ruff check .
uv run mypy app mcp_server

# Deterministic unit, integration, and offline eval schema/metric tests
uv run pytest tests/ -v

# Opt-in live golden evaluation suites (require GEMINI_API_KEY or Vertex AI auth)
RUN_LIVE_EVALS=true uv run pytest tests/eval/test_golden_eval.py -m eval -v
agents-cli eval run --project "$GOOGLE_CLOUD_PROJECT" --region "${GOOGLE_CLOUD_AGENT_ENGINE_LOCATION:-us-central1}" --dataset tests/eval/datasets/golden_cases.json --config tests/eval/eval_config.yaml

# Terraform validation
terraform -chdir=deployment/terraform/single-project fmt -check -recursive
terraform -chdir=deployment/terraform/single-project init -backend=false
terraform -chdir=deployment/terraform/single-project validate
```

## Change Discipline

- Verify changes with both deterministic tests (`pytest tests/`) and golden evaluations before proposing deployment.
- Keep infrastructure changes in `deployment/terraform/` and ask for explicit approval before running `terraform apply` or deploying to staging or production.
- Preserve privacy-first metadata-only OpenTelemetry defaults (`OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT=NO_CONTENT`, `OTEL_INSTRUMENTATION_GENAI_COMPLETION_HOOK=none`, `ADK_CAPTURE_MESSAGE_CONTENT_IN_SPANS=false`) and omit `expiration_time` on BigQuery partitioned tables so daily partitions expire cleanly after 30 days.
