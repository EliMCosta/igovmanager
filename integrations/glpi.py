from __future__ import annotations

import logging
from datetime import timedelta
from typing import Any
from urllib.parse import urljoin

import httpx
from django.utils import timezone

from integrations.models import GLPIConnection, GLPIVersion

logger = logging.getLogger(__name__)


class GLPIError(RuntimeError):
    pass


class BaseGLPIClient:
    timeout = httpx.Timeout(20, connect=5)

    def __init__(self, connection: GLPIConnection):
        self.connection = connection
        self.base_url = connection.base_url.rstrip("/") + "/"

    def request(self, method: str, path: str, **kwargs: Any) -> Any:
        raise NotImplementedError

    def list(self, item_type: str, *, start: int = 0, limit: int = 200) -> list[dict]:
        raise NotImplementedError

    def get(self, item_type: str, external_id: str) -> dict:
        raise NotImplementedError

    def update(self, item_type: str, external_id: str, payload: dict) -> Any:
        raise NotImplementedError

    def create(self, item_type: str, payload: dict) -> Any:
        raise NotImplementedError


class LegacyGLPIClient(BaseGLPIClient):
    _token: str | None = None

    @property
    def api_root(self) -> str:
        return urljoin(self.base_url, "apirest.php/")

    def _session_token(self) -> str:
        if self._token:
            return self._token
        response = httpx.get(
            urljoin(self.api_root, "initSession"),
            headers={
                "App-Token": self.connection.app_token,
                "Authorization": f"user_token {self.connection.user_token}",
                "Content-Type": "application/json",
            },
            timeout=self.timeout,
            verify=self.connection.verify_tls,
        )
        if response.is_error:
            raise GLPIError(f"GLPI 10 initSession retornou HTTP {response.status_code}")
        self._token = response.json()["session_token"]
        return self._token

    def close(self) -> None:
        if not self._token:
            return
        try:
            httpx.get(
                urljoin(self.api_root, "killSession"),
                headers={
                    "App-Token": self.connection.app_token,
                    "Session-Token": self._token,
                    "Content-Type": "application/json",
                },
                timeout=self.timeout,
                verify=self.connection.verify_tls,
            )
        finally:
            self._token = None

    def request(self, method: str, path: str, **kwargs: Any) -> Any:
        token = self._session_token()
        headers = kwargs.pop("headers", {})
        headers.update(
            {
                "App-Token": self.connection.app_token,
                "Session-Token": token,
                "Content-Type": "application/json",
            }
        )
        response = httpx.request(
            method,
            urljoin(self.api_root, path.lstrip("/")),
            headers=headers,
            timeout=self.timeout,
            verify=self.connection.verify_tls,
            **kwargs,
        )
        if response.is_error:
            raise GLPIError(f"GLPI 10 retornou HTTP {response.status_code}: {response.text[:500]}")
        return response.json() if response.content else None

    def list(self, item_type: str, *, start: int = 0, limit: int = 200) -> list[dict]:
        result = self.request("GET", item_type, params={"range": f"{start}-{start + limit - 1}"})
        return result if isinstance(result, list) else []

    def get(self, item_type: str, external_id: str) -> dict:
        return self.request("GET", f"{item_type}/{external_id}")

    def update(self, item_type: str, external_id: str, payload: dict) -> Any:
        return self.request("PUT", f"{item_type}/{external_id}", json={"input": payload})

    def create(self, item_type: str, payload: dict) -> Any:
        return self.request("POST", item_type, json={"input": payload})


class V11GLPIClient(BaseGLPIClient):
    def _access_token(self) -> str:
        if (
            self.connection.access_token
            and self.connection.token_expires_at
            and self.connection.token_expires_at > timezone.now() + timedelta(seconds=30)
        ):
            return self.connection.access_token
        response = httpx.post(
            urljoin(self.base_url, "api.php/token"),
            data={
                "grant_type": "password",
                "client_id": self.connection.client_id,
                "client_secret": self.connection.client_secret,
                "username": self.connection.oauth_username,
                "password": self.connection.oauth_password,
                "scope": "api",
            },
            timeout=self.timeout,
            verify=self.connection.verify_tls,
        )
        if response.is_error:
            raise GLPIError(f"OAuth2 do GLPI 11 retornou HTTP {response.status_code}")
        data = response.json()
        self.connection.access_token = data["access_token"]
        self.connection.refresh_token = data.get("refresh_token", "")
        self.connection.token_expires_at = timezone.now() + timedelta(
            seconds=int(data.get("expires_in", 3600))
        )
        self.connection.save(
            update_fields=["access_token", "refresh_token", "token_expires_at", "updated_at"]
        )
        return self.connection.access_token

    @property
    def api_root(self) -> str:
        return urljoin(self.base_url, f"api.php/{self.connection.api_version}/")

    def request(self, method: str, path: str, **kwargs: Any) -> Any:
        headers = kwargs.pop("headers", {})
        headers.update({"Authorization": f"Bearer {self._access_token()}", "Accept": "application/json"})
        response = httpx.request(
            method,
            urljoin(self.api_root, path.lstrip("/")),
            headers=headers,
            timeout=self.timeout,
            verify=self.connection.verify_tls,
            **kwargs,
        )
        if response.status_code == 401:
            self.connection.access_token = ""
            self.connection.token_expires_at = None
            self.connection.save(update_fields=["access_token", "token_expires_at", "updated_at"])
        if response.is_error:
            raise GLPIError(f"GLPI 11 retornou HTTP {response.status_code}: {response.text[:500]}")
        return response.json() if response.content else None

    def list(self, item_type: str, *, start: int = 0, limit: int = 200) -> list[dict]:
        result = self.request("GET", item_type, params={"offset": start, "limit": limit})
        if isinstance(result, list):
            return result
        return result.get("data", []) if isinstance(result, dict) else []

    def get(self, item_type: str, external_id: str) -> dict:
        return self.request("GET", f"{item_type}/{external_id}")

    def update(self, item_type: str, external_id: str, payload: dict) -> Any:
        return self.request("PATCH", f"{item_type}/{external_id}", json=payload)

    def create(self, item_type: str, payload: dict) -> Any:
        return self.request("POST", item_type, json=payload)


def client_for(connection: GLPIConnection) -> BaseGLPIClient:
    if connection.version == GLPIVersion.V10:
        return LegacyGLPIClient(connection)
    return V11GLPIClient(connection)


def close_client(client: BaseGLPIClient) -> None:
    close = getattr(client, "close", None)
    if not close:
        return
    try:
        close()
    except Exception:
        logger.warning("Falha ao encerrar a sessão do cliente GLPI.", exc_info=True)
