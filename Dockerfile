FROM python:3.12-slim

COPY --from=ghcr.io/astral-sh/uv:0.8.13 /uv /uvx /bin/

WORKDIR /code

RUN useradd --create-home --uid 10001 appuser

COPY ./pyproject.toml ./README.md ./uv.lock* ./
COPY ./app ./app
COPY ./mcp_server ./mcp_server
COPY ./skills ./skills
COPY ./policies ./policies
COPY ./data/seed_cascadia_parks.json ./data/seed_db.py ./data/

RUN uv sync --frozen --no-dev \
    && uv run python data/seed_db.py \
    && chown -R appuser:appuser /code

ENV PATH="/code/.venv/bin:$PATH"
ENV ENABLE_ADK_WEB="false"
ENV OTEL_SERVICE_NAME="trailwise-adk-agent"
ENV OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT="NO_CONTENT"
ENV OTEL_INSTRUMENTATION_GENAI_COMPLETION_HOOK="none"
ENV ADK_CAPTURE_MESSAGE_CONTENT_IN_SPANS="false"

ARG AGENT_VERSION=0.1.0
ENV AGENT_VERSION=${AGENT_VERSION}

USER appuser

EXPOSE 8080

CMD ["uvicorn", "app.fast_api_app:app", "--host", "0.0.0.0", "--port", "8080"]
