"""Shared pytest fixtures for TrailWise unit, integration, and offline eval suites."""

from __future__ import annotations

import io
import json
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from app.observability.logging import configure_structured_logging
from app.security.pii_redactor import get_pii_redactor
from app.security.secrets import get_secret_provider
from data.seed_db import seed_database

SYNTHETIC_USER_ID = "alex_synthetic"
SYNTHETIC_EMAIL = "alex.rivera@example.com"
SYNTHETIC_PHONE = "555-014-8821"
SYNTHETIC_HIKER_ID = "HIKER-884210"
SYNTHETIC_CONFIRMATION_CODE = "CR-SYN-4092"


@pytest.fixture(autouse=True)
def isolated_local_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Ensure deterministic local-mode defaults and clean singleton caches per test."""
    monkeypatch.setenv("APP_ENV", "local")
    monkeypatch.setenv("PII_REDACTOR_MODE", "local")
    monkeypatch.setenv("GUARDRAIL_MODE", "local")
    monkeypatch.setenv("KNOWLEDGE_BACKEND", "sqlite")
    get_pii_redactor.cache_clear()
    get_secret_provider.cache_clear()
    yield
    get_pii_redactor.cache_clear()
    get_secret_provider.cache_clear()


@pytest.fixture
def seeded_kb_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Create an isolated, deterministically seeded Cascadia Synthetic Parks SQLite DB."""
    db_path = tmp_path / "trail_kb.db"
    seed_database(db_path=db_path, reset_permits=True)
    monkeypatch.setenv("TRAILWISE_KB_DB_PATH", str(db_path))
    monkeypatch.setenv("TRAIL_KB_DB_PATH", str(db_path))
    return db_path


@pytest.fixture
def captured_json_logs() -> Callable[[], list[dict[str, Any]]]:
    """Capture structured JSON logs emitted through TrailWise's structlog pipeline."""
    buffer = io.StringIO()
    configure_structured_logging(log_level="INFO", stream=buffer)

    def _read_records() -> list[dict[str, Any]]:
        lines = [line.strip() for line in buffer.getvalue().splitlines() if line.strip()]
        records: list[dict[str, Any]] = []
        for line in lines:
            try:
                parsed = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(parsed, dict):
                records.append(parsed)
        return records

    return _read_records
