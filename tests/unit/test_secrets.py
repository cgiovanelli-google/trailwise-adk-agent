"""Unit tests for SecretProvider local fallback and non-local fail-closed behavior."""

from __future__ import annotations

import re
from types import SimpleNamespace
from unittest.mock import MagicMock
from urllib.parse import urlparse

import pytest

from app.config import PROJECT_ROOT, TrailWiseSettings
from app.security.secrets import SecretProvider


def test_local_env_reads_valid_env_var_and_rejects_placeholders(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """In APP_ENV=local, valid env vars resolve while placeholders and missing values fail."""
    monkeypatch.setenv("SYNTHETIC_TEST_SECRET", "synthetic-local-secret-value")
    provider = SecretProvider(app_env="local")
    assert (
        provider.get_secret(
            secret_id="trailwise-gemini-api-key",
            env_var_fallback="SYNTHETIC_TEST_SECRET",
        )
        == "synthetic-local-secret-value"
    )

    monkeypatch.setenv("SYNTHETIC_TEST_SECRET", "<SET_IN_SECRET_MANAGER>")
    with pytest.raises(RuntimeError, match="missing or still a placeholder"):
        provider.get_secret(
            secret_id="trailwise-gemini-api-key",
            env_var_fallback="SYNTHETIC_TEST_SECRET",
        )

    monkeypatch.delenv("SYNTHETIC_TEST_SECRET", raising=False)
    with pytest.raises(RuntimeError, match="missing or still a placeholder"):
        provider.get_secret(
            secret_id="trailwise-gemini-api-key",
            env_var_fallback="SYNTHETIC_TEST_SECRET",
        )


def test_non_local_env_fails_closed_without_project_or_injected_secret(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """In staging/prod, missing GOOGLE_CLOUD_PROJECT and unset secret fails closed."""
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GOOGLE_CLOUD_PROJECT", raising=False)

    provider = SecretProvider(app_env="prod", project_id="")
    with pytest.raises(RuntimeError, match="GOOGLE_CLOUD_PROJECT is required"):
        provider.get_secret(
            secret_id="trailwise-gemini-api-key",
            env_var_fallback="GEMINI_API_KEY",
        )


def test_non_local_env_rejects_placeholder_env_and_fetches_from_secret_manager(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """In staging/prod, placeholder env values are ignored and Secret Manager is queried."""
    monkeypatch.setenv("GEMINI_API_KEY", "<SET_IN_SECRET_MANAGER>")
    fake_client = MagicMock()
    fake_client.access_secret_version.return_value = SimpleNamespace(
        payload=SimpleNamespace(data=b"synthetic-sm-secret-value")
    )

    provider = SecretProvider(
        app_env="staging",
        project_id="trailwise-staging-synthetic",
        client=fake_client,
    )
    resolved = provider.get_secret(
        secret_id="trailwise-gemini-api-key",
        env_var_fallback="GEMINI_API_KEY",
        version="2",
    )

    assert resolved == "synthetic-sm-secret-value"
    fake_client.access_secret_version.assert_called_once_with(
        request={
            "name": "projects/trailwise-staging-synthetic/secrets/trailwise-gemini-api-key/versions/2"
        }
    )


def test_non_local_env_accepts_platform_injected_secret_env_var(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Platform-mounted Secret Manager env vars resolve without extra RPC calls."""
    monkeypatch.setenv("GEMINI_API_KEY", "injected-platform-secret-value")
    fake_client = MagicMock()

    provider = SecretProvider(
        app_env="prod",
        project_id="trailwise-prod-synthetic",
        client=fake_client,
    )
    resolved = provider.get_secret(
        secret_id="trailwise-gemini-api-key",
        env_var_fallback="GEMINI_API_KEY",
    )

    assert resolved == "injected-platform-secret-value"
    fake_client.access_secret_version.assert_not_called()


def test_uv_lock_uses_public_pypi_only_with_zero_internal_proxy_urls() -> None:
    """Finding #23 regression: pyproject.toml (and any local uv.lock) uses HTTPS public PyPI only."""
    pyproject_text = (PROJECT_ROOT / "pyproject.toml").read_text(encoding="utf-8")
    assert 'url = "https://pypi.org/simple"' in pyproject_text
    assert "airlock" not in pyproject_text.lower()
    assert "uplink.goog" not in pyproject_text.lower()

    lock_path = PROJECT_ROOT / "uv.lock"
    if not lock_path.is_file():
        return
    lock_text = lock_path.read_text(encoding="utf-8")

    urls = re.findall(r'https?://[^\s"\']+', lock_text)
    assert urls, "Expected locked package URLs in uv.lock."
    allowed_hosts = {"pypi.org", "files.pythonhosted.org"}
    for url in urls:
        parsed = urlparse(url)
        assert parsed.scheme == "https", f"Non-HTTPS registry URL in uv.lock: {url}"
        assert parsed.hostname in allowed_hosts, (
            f"Unexpected non-PyPI host in uv.lock: {parsed.hostname}"
        )
    assert "https://pypi.org/simple" in lock_text


def test_trailwise_settings_non_local_and_agent_runtime_defaults(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Finding #11 regression: non-local and Agent Runtime envs default URIs to None and disable web UI."""
    monkeypatch.delenv("SESSION_SERVICE_URI", raising=False)
    monkeypatch.delenv("MEMORY_SERVICE_URI", raising=False)
    monkeypatch.delenv("ARTIFACT_SERVICE_URI", raising=False)
    monkeypatch.delenv("ARTIFACT_BUCKET", raising=False)
    monkeypatch.delenv("ENABLE_ADK_WEB", raising=False)
    monkeypatch.delenv("GOOGLE_CLOUD_AGENT_ENGINE_ID", raising=False)

    monkeypatch.setenv("APP_ENV", "prod")
    monkeypatch.setenv("LOGS_BUCKET_NAME", "trailwise-prod-artifacts")
    prod_settings = TrailWiseSettings()
    assert prod_settings.session_service_uri is None
    assert prod_settings.memory_service_uri is None
    assert prod_settings.artifact_service_uri == "gs://trailwise-prod-artifacts"
    assert prod_settings.enable_adk_web is False

    # Local env with GOOGLE_CLOUD_AGENT_ENGINE_ID also leaves session/memory URIs as None.
    monkeypatch.setenv("APP_ENV", "local")
    monkeypatch.setenv("GOOGLE_CLOUD_AGENT_ENGINE_ID", "987654321")
    ae_settings = TrailWiseSettings()
    assert ae_settings.session_service_uri is None
    assert ae_settings.memory_service_uri is None
    assert ae_settings.enable_adk_web is True

    # Plain local dev env restores SQLite defaults and enables ADK web.
    monkeypatch.delenv("GOOGLE_CLOUD_AGENT_ENGINE_ID", raising=False)
    monkeypatch.delenv("LOGS_BUCKET_NAME", raising=False)
    local_settings = TrailWiseSettings()
    assert local_settings.session_service_uri == "sqlite+aiosqlite:///./data/sessions.db"
    assert local_settings.memory_service_uri == "sqlite:///./data/memory.db"
    assert local_settings.artifact_service_uri is None
    assert local_settings.enable_adk_web is True

