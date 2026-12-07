"""Secret Manager provider with strict local-only environment fallback."""

from __future__ import annotations

import os
from functools import lru_cache
from typing import Any


class SecretProvider:
    """Fetches secrets from Google Cloud Secret Manager with local-only fallback."""

    def __init__(
        self,
        *,
        app_env: str | None = None,
        project_id: str | None = None,
        client: Any | None = None,
    ) -> None:
        self.app_env = (app_env if app_env is not None else os.getenv("APP_ENV", "local")).lower()
        self.project_id = project_id if project_id is not None else os.getenv("GOOGLE_CLOUD_PROJECT")
        self._client: Any | None = client

    def _get_client(self) -> Any:
        if self._client is None:
            from google.cloud import secretmanager

            self._client = secretmanager.SecretManagerServiceClient()
        return self._client

    def get_secret(
        self,
        *,
        secret_id: str,
        env_var_fallback: str | None = None,
        version: str = "latest",
    ) -> str:
        """Resolve a named secret according to the active runtime environment.

        In `APP_ENV=local`, resolves only from `env_var_fallback` and rejects
        unpopulated placeholders starting with `<SET_`. In non-local environments
        (`staging`, `prod`), allows platform-injected Secret Manager environment
        variables mounted via `agents-cli deploy --secrets`, otherwise fetches
        directly from Google Cloud Secret Manager and fails closed if
        `GOOGLE_CLOUD_PROJECT` is unset.
        """
        if self.app_env == "local":
            if env_var_fallback:
                value = os.getenv(env_var_fallback)
                if value and not value.startswith("<SET_"):
                    return value
            raise RuntimeError(
                f"Local secret '{env_var_fallback or secret_id}' is missing or still a placeholder."
            )

        # Allow platform-injected Secret Manager env vars mounted via `agents-cli deploy --secrets`.
        if env_var_fallback and os.getenv(env_var_fallback):
            injected = os.environ[env_var_fallback]
            if not injected.startswith("<SET_"):
                return injected

        if not self.project_id:
            raise RuntimeError(
                f"GOOGLE_CLOUD_PROJECT is required to access Secret Manager secret '{secret_id}' "
                f"in environment '{self.app_env}'."
            )

        client = self._get_client()
        resource_name = f"projects/{self.project_id}/secrets/{secret_id}/versions/{version}"
        response = client.access_secret_version(request={"name": resource_name})
        return response.payload.data.decode("utf-8")


@lru_cache(maxsize=1)
def get_secret_provider() -> SecretProvider:
    """Return a cached SecretProvider instance configured from environment."""
    return SecretProvider()
