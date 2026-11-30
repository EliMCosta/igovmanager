from __future__ import annotations

import logging
import ssl
import time
from contextlib import contextmanager
from datetime import datetime, timedelta
from itertools import takewhile
from typing import Any
from urllib.parse import urljoin, urlsplit

import httpx
from django.conf import settings
from django.core.exceptions import ValidationError
from django.utils import timezone
from django.utils.translation import gettext

from core.outbound import normalized_origin, pinned_request
from integrations.identifiers import ExternalNumber
from integrations.models import GLPIConnection, GLPIVersion
from integrations.security import validate_outbound_url

logger = logging.getLogger(__name__)

_MISSING = object()
COMPATIBILITY_ITEM_TYPES = (
    "Computer",
    "NetworkEquipment",
    "Appliance",
    "Software",
    "Supplier",
    "Ticket",
    "Change",
)


class GLPIError(RuntimeError):
    pass


def validate_external_id(value: str) -> str:
    if not isinstance(value, str):
        raise ValidationError("Invalid external identifier.")
    cleaned = value.strip()
    if not (1 <= len(cleaned) <= 120) or not cleaned.isascii() or not cleaned.isdecimal():
        raise ValidationError("Invalid external identifier.")
    return cleaned


def resolve_by_external_id(queryset, external_id: str, *, error_message: str):
    """Return the unique row matching normalized ``external_id``, including legacy padded rows."""
    matches = list(queryset.alias(number=ExternalNumber()).filter(number=external_id).order_by()[:2])
    if len(matches) > 1:
        raise ValidationError(error_message)
    return matches[0] if matches else None


def _resolve_api_url(api_root: str, path: str) -> str:
    raw_path = str(path or "")
    lowered = raw_path.lower()
    if (
        not raw_path.strip("/")
        or "\\" in raw_path
        or "?" in raw_path
        or "#" in raw_path
        or "%2e" in lowered
        or "%2f" in lowered
        or "%5c" in lowered
        or ".." in raw_path.split("/")
    ):
        raise GLPIError("GLPI target path escapes API root.")
    prefix = api_root.rstrip("/") + "/"
    target = urljoin(prefix, raw_path.lstrip("/"))
    if target != api_root.rstrip("/") and not target.startswith(prefix):
        raise GLPIError("GLPI target URL escapes API root.")
    return target


def _modified_at_or_after(item: dict, since: datetime) -> bool:
    from integrations.operations import source_date

    try:
        modified = source_date(item.get("date_mod"))
    except (ValidationError, ValueError):
        return True  # Unreadable date: keep the item so its own sync reports the error.
    return modified is None or modified >= since


class _ClientPool:
    """Reuse DNS validation, SSLContext, and a keep-alive httpx.Client across a GLPI session."""

    def __init__(self, timeout: httpx.Timeout):
        self.timeout = timeout
        self._ca_bundle: str | None = None
        self._tls: ssl.SSLContext | None = None
        self._client: httpx.Client | None = None
        self._addresses: dict[str, str] = {}

    def address_for(self, url: str) -> str:
        parsed = urlsplit(url)
        if parsed.username or parsed.password or parsed.fragment:
            # Delegate to validate_outbound_url to reject credentials/fragments consistently.
            return validate_outbound_url(url)
        origin = normalized_origin(url.split("?", 1)[0])
        address = self._addresses.get(origin)
        if address is None:
            address = validate_outbound_url(url)
            self._addresses[origin] = address
        return address

    def client(self) -> httpx.Client:
        ca_bundle = settings.GLPI_CA_BUNDLE or None
        if self._client is not None and self._ca_bundle == ca_bundle:
            return self._client
        self.close()
        self._tls = ssl.create_default_context(cafile=ca_bundle)
        self._ca_bundle = ca_bundle
        self._client = httpx.Client(
            timeout=self.timeout,
            verify=self._tls,
            follow_redirects=False,
            trust_env=False,
            limits=httpx.Limits(max_connections=8, max_keepalive_connections=4, keepalive_expiry=15.0),
        )
        return self._client

    def close(self) -> None:
        if self._client is not None:
            try:
                self._client.close()
            finally:
                self._client = None
                self._tls = None


def _bounded_request(
    method: str,
    url: str,
    *,
    timeout: httpx.Timeout,
    verify: bool,
    pool: _ClientPool | None = None,
    **kwargs: Any,
) -> httpx.Response:
    try:
        address = pool.address_for(url) if pool is not None else validate_outbound_url(url)
    except ValidationError as exc:
        raise GLPIError(
            gettext("The GLPI destination did not go through the approved network policy.")
        ) from exc
    if not verify:
        raise GLPIError(gettext("TLS certificate verification cannot be disabled."))
    try:
        if pool is not None:
            client_ctx = None
            active_client = pool.client()
        else:
            tls = ssl.create_default_context(cafile=settings.GLPI_CA_BUNDLE or None)
            client_ctx = httpx.Client(timeout=timeout, verify=tls, follow_redirects=False, trust_env=False)
            active_client = client_ctx
    except (ssl.SSLError, OSError) as exc:
        raise GLPIError(gettext("Invalid TLS CA bundle configuration for GLPI.")) from exc
    pinned_url, host_headers, extensions = pinned_request(url, address)
    headers = dict(kwargs.pop("headers", {}))
    headers.update(host_headers)
    headers.setdefault("Accept-Encoding", "identity")

    def _execute(active_client: httpx.Client) -> httpx.Response:
        with active_client.stream(
            method, pinned_url, headers=headers, extensions=extensions, **kwargs
        ) as streamed:
            if 300 <= streamed.status_code < 400:
                raise GLPIError(gettext("GLPI redirects are not allowed."))
            declared_length = streamed.headers.get("Content-Length")
            if declared_length:
                try:
                    if int(declared_length) > settings.GLPI_MAX_RESPONSE_BYTES:
                        raise GLPIError(gettext("GLPI's response exceeds the size limit."))
                except ValueError as exc:
                    raise GLPIError(gettext("GLPI returned invalid Content-Length.")) from exc
            chunks = []
            received = 0
            for chunk in streamed.iter_bytes():
                received += len(chunk)
                if received > settings.GLPI_MAX_RESPONSE_BYTES:
                    raise GLPIError(gettext("GLPI's response exceeds the size limit."))
                chunks.append(chunk)
            return httpx.Response(
                status_code=streamed.status_code,
                headers=streamed.headers,
                content=b"".join(chunks),
                request=httpx.Request(method, url),
            )

    try:
        try:
            return _execute(active_client)
        except httpx.RemoteProtocolError:
            if pool is not None and method.upper() == "GET":
                # Retry once on a fresh socket when an upstream proxy drops an idle keep-alive connection.
                pool.close()
                return _execute(pool.client())
            raise
    except GLPIError:
        raise
    except (httpx.HTTPError, ssl.SSLError, OSError) as exc:
        raise GLPIError(gettext("Network failure when consulting GLPI.")) from exc
    finally:
        if client_ctx is not None:
            client_ctx.close()


class BaseGLPIClient:
    timeout = httpx.Timeout(20, connect=5)

    def __init__(self, connection: GLPIConnection):
        self.connection = connection
        self.base_url = connection.base_url.rstrip("/") + "/"
        self._sync_pages_fetched: int = 0
        self._pool = _ClientPool(self.timeout)

    @contextmanager
    def preserve_list_cache(self):
        yield

    @property
    def pages_fetched(self) -> int:
        return self._sync_pages_fetched

    def _has_cached_list(self, item_type: str, modified_since: datetime | None = None) -> bool:
        return False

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

    def delete(self, item_type: str, external_id: str) -> Any:
        raise NotImplementedError

    def test_connection(self) -> None:
        for item_type in COMPATIBILITY_ITEM_TYPES:
            self.list(item_type, start=0, limit=1)

    def close(self) -> None:
        self._pool.close()


class LegacyGLPIClient(BaseGLPIClient):
    """GLPI legacy API client used by GLPI 10 and as GLPI 11's compatibility bridge."""

    TRASHABLE_TYPES = {
        "Computer",
        "NetworkEquipment",
        "Appliance",
        "Software",
        "Supplier",
        "Ticket",
        "Change",
        "Problem",
    }

    def __init__(self, connection: GLPIConnection):
        super().__init__(connection)
        self._token: str | None = None
        self._item_lists: dict[tuple[str, datetime | None], list[dict]] = {}
        self._preserve_depth = 0
        self._deferred_invalidations: set[str] = set()

    @contextmanager
    def preserve_list_cache(self):
        """Keep buffered TRASHABLE_TYPES pagination slices intact during mid-sync updates."""
        self._preserve_depth += 1
        try:
            yield
        finally:
            self._preserve_depth -= 1
            if self._preserve_depth == 0 and self._deferred_invalidations:
                to_clear = set(self._deferred_invalidations)
                self._deferred_invalidations.clear()
                for item_type in to_clear:
                    self._invalidate_item_list(item_type)

    def _has_cached_list(self, item_type: str, modified_since: datetime | None = None) -> bool:
        return (item_type, modified_since) in self._item_lists

    @property
    def api_root(self) -> str:
        return urljoin(self.base_url, "apirest.php/")

    def _session_token(self) -> str:
        if self._token:
            return self._token
        response = _bounded_request(
            "GET",
            urljoin(self.api_root, "initSession"),
            headers={
                "App-Token": self.connection.app_token,
                "Authorization": f"user_token {self.connection.user_token}",
                "Content-Type": "application/json",
            },
            timeout=self.timeout,
            verify=self.connection.verify_tls,
            pool=self._pool,
        )
        if response.is_error:
            raise GLPIError(
                gettext("GLPI's legacy API refused initsession with HTTP {value0}.").format(
                    value0=f"{response.status_code}"
                )
            )
        try:
            payload = response.json()
            token = payload["session_token"] if isinstance(payload, dict) else None
        except (KeyError, TypeError, ValueError) as exc:
            raise GLPIError(gettext("GLPI did not return a valid session token.")) from exc
        if not isinstance(token, str) or not token.strip():
            raise GLPIError(gettext("GLPI did not return a valid session token."))
        self._token = token
        return self._token

    def close(self) -> None:
        try:
            if not self._token:
                return
            try:
                _bounded_request(
                    "GET",
                    urljoin(self.api_root, "killSession"),
                    headers={
                        "App-Token": self.connection.app_token,
                        "Session-Token": self._token,
                        "Content-Type": "application/json",
                    },
                    timeout=self.timeout,
                    verify=self.connection.verify_tls,
                    pool=self._pool,
                )
            finally:
                self._token = None
        finally:
            super().close()

    def _send(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        target_url = _resolve_api_url(self.api_root, path)
        headers = dict(kwargs.pop("headers", {}))
        headers.update(
            {
                "App-Token": self.connection.app_token,
                "Session-Token": self._session_token(),
                "Content-Type": "application/json",
            }
        )
        return _bounded_request(
            method,
            target_url,
            headers=headers,
            timeout=self.timeout,
            verify=self.connection.verify_tls,
            pool=self._pool,
            **kwargs,
        )

    def request(self, method: str, path: str, **kwargs: Any) -> Any:
        response = self._send(method, path, **kwargs)
        if response.status_code == 401:
            self._token = None
            response = self._send(method, path, **kwargs)
        if response.is_error:
            raise GLPIError(
                gettext("GLPI legacy API returned HTTP {value0}.").format(value0=f"{response.status_code}")
            )
        if not response.content:
            return None
        try:
            return response.json()
        except ValueError as exc:
            raise GLPIError(gettext("GLPI returned an invalid JSON response.")) from exc

    def _raw_list(
        self,
        item_type: str,
        *,
        start: int = 0,
        limit: int = 200,
        is_deleted: bool | None = None,
        newest_first: bool = False,
    ) -> list[dict]:
        params: dict[str, Any] = {"range": f"{start}-{start + limit - 1}"}
        if is_deleted is not None:
            params["is_deleted"] = int(is_deleted)
        if newest_first:
            params.update(sort="date_mod", order="DESC")
        result = self.request(
            "GET",
            item_type,
            params=params,
        )
        if isinstance(result, list):
            return [item for item in result if isinstance(item, dict)]
        if isinstance(result, dict) and isinstance(result.get("data"), list):
            return [item for item in result["data"] if isinstance(item, dict)]
        return []

    def _all_raw(
        self,
        item_type: str,
        *,
        is_deleted: bool | None = None,
        modified_since: datetime | None = None,
        deadline: float | None = None,
        max_pages: int | None = None,
        max_items: int | None = None,
    ) -> list[dict]:
        """List every item, or only those modified at or after ``modified_since`` (newest first)."""
        result: list[dict] = []
        start = 0
        limit = 200
        seen_pages = set()
        page_limit = (
            settings.GLPI_SYNC_MAX_PAGES
            if max_pages is None
            else min(settings.GLPI_SYNC_MAX_PAGES, max(0, max_pages))
        )
        item_limit = (
            settings.GLPI_SYNC_MAX_ITEMS
            if max_items is None
            else min(settings.GLPI_SYNC_MAX_ITEMS, max(0, max_items))
        )
        for _page_number in range(page_limit):
            if deadline is not None and time.monotonic() >= deadline:
                raise GLPIError(gettext("GLPI synchronization exceeded the total deadline."))
            self._sync_pages_fetched += 1
            page = self._raw_list(
                item_type,
                start=start,
                limit=limit,
                is_deleted=is_deleted,
                newest_first=modified_since is not None,
            )
            if deadline is not None and time.monotonic() >= deadline:
                raise GLPIError(gettext("GLPI synchronization exceeded the total deadline."))
            fingerprint = tuple("" if item.get("id") is None else str(item.get("id")) for item in page)
            if page and fingerprint in seen_pages:
                raise GLPIError(
                    gettext("The pagination of {value0} did not advance.").format(value0=f"{item_type}")
                )
            seen_pages.add(fingerprint)
            if modified_since is not None:
                # Pages arrive newest first: stop at the first older item. GLPI sorts undated items last,
                # so they are only read by full listings; any later edit dates them.
                recent = list(takewhile(lambda item: _modified_at_or_after(item, modified_since), page))
                if len(recent) < len(page):
                    combined = result + recent
                    if len(combined) > item_limit:
                        raise GLPIError(
                            gettext("The {value0} listing exceeded the item limit.").format(
                                value0=f"{item_type}"
                            )
                        )
                    return combined
            result.extend(page)
            if len(result) > item_limit:
                raise GLPIError(
                    gettext("The {value0} listing exceeded the item limit.").format(value0=f"{item_type}")
                )
            if len(page) < limit:
                return result
            start += len(page)
        raise GLPIError(
            gettext("The {value0} listing exceeded the page limit.").format(value0=f"{item_type}")
        )

    def _invalidate_item_list(self, item_type: str) -> None:
        if self._preserve_depth > 0:
            self._deferred_invalidations.add(item_type)
            return
        self._item_lists = {key: items for key, items in self._item_lists.items() if key[0] != item_type}

    def list(
        self,
        item_type: str,
        *,
        start: int = 0,
        limit: int = 200,
        modified_since: datetime | None = None,
        deadline: float | None = None,
        max_pages: int | None = None,
        max_items: int | None = None,
    ) -> list[dict]:
        if item_type in self.TRASHABLE_TYPES:
            key = (item_type, modified_since)
            if key not in self._item_lists:
                pages_before = self._sync_pages_fetched
                active = self._all_raw(
                    item_type,
                    is_deleted=False,
                    modified_since=modified_since,
                    deadline=deadline,
                    max_pages=max_pages,
                    max_items=max_items,
                )
                remaining_pages = (
                    None
                    if max_pages is None
                    else max(0, max_pages - (self._sync_pages_fetched - pages_before))
                )
                remaining_items = None if max_items is None else max(0, max_items - len(active))
                deleted = self._all_raw(
                    item_type,
                    is_deleted=True,
                    modified_since=modified_since,
                    deadline=deadline,
                    max_pages=remaining_pages,
                    max_items=remaining_items,
                )
                self._item_lists[key] = active + deleted
            cached = self._item_lists[key]
            items = cached[start : start + limit]
            if len(items) < limit:
                self._item_lists.pop(key, None)
        else:
            if deadline is not None and time.monotonic() >= deadline:
                raise GLPIError(gettext("GLPI synchronization exceeded the total deadline."))
            if max_pages is not None and max_pages <= 0:
                raise GLPIError(
                    gettext("The {value0} listing exceeded the page limit.").format(value0=f"{item_type}")
                )
            self._sync_pages_fetched += 1
            items = self._raw_list(item_type, start=start, limit=limit)
        return items

    def get(self, item_type: str, external_id: str) -> dict:
        external_id = validate_external_id(external_id)
        result = self.request("GET", f"{item_type}/{external_id}")
        if not isinstance(result, dict):
            raise GLPIError(gettext("The GLPI returned one {value0}  invalid.").format(value0=f"{item_type}"))
        return result

    @staticmethod
    def _supplier_payload(payload: dict) -> dict:
        translated = dict(payload)
        commercial_name = translated.pop("commercial_name", _MISSING)
        if commercial_name is not _MISSING and "comment" not in translated:
            translated["comment"] = commercial_name
        return translated

    def update(self, item_type: str, external_id: str, payload: dict) -> Any:
        external_id = validate_external_id(external_id)
        if item_type == "Supplier":
            payload = self._supplier_payload(payload)
        result = self.request("PUT", f"{item_type}/{external_id}", json={"input": payload})
        self._invalidate_item_list(item_type)
        return result

    def create(self, item_type: str, payload: dict) -> Any:
        if item_type == "Supplier":
            payload = self._supplier_payload(payload)
        result = self.request("POST", item_type, json={"input": payload})
        self._invalidate_item_list(item_type)
        return result

    def delete(self, item_type: str, external_id: str) -> Any:
        external_id = validate_external_id(external_id)
        result = self.request(
            "DELETE",
            f"{item_type}/{external_id}",
            params={"force_purge": "true"},
        )
        self._invalidate_item_list(item_type)
        return result

    def test_connection(self) -> None:
        for item_type in COMPATIBILITY_ITEM_TYPES:
            self._raw_list(item_type, start=0, limit=1)


class V11GLPIClient(BaseGLPIClient):
    """GLPI 11 high-level API plus its legacy bridge for unsupported data."""

    ROUTES = {
        "Computer": "Assets/Computer",
        "NetworkEquipment": "Assets/NetworkEquipment",
        "Appliance": "Assets/Appliance",
        "Software": "Assets/Software",
        "Ticket": "Assistance/Ticket",
        "Change": "Assistance/Change",
        "Problem": "Assistance/Problem",
    }
    LEGACY_TYPES = {"Supplier"}

    def __init__(self, connection: GLPIConnection):
        super().__init__(connection)
        self.legacy = LegacyGLPIClient(connection)

    @property
    def pages_fetched(self) -> int:
        return self._sync_pages_fetched + self.legacy.pages_fetched

    def _has_cached_list(self, item_type: str, modified_since: datetime | None = None) -> bool:
        return item_type in self.LEGACY_TYPES and self.legacy._has_cached_list(item_type, modified_since)

    def _clear_access_token(self) -> None:
        self.connection.access_token = ""
        self.connection.token_expires_at = None
        if not self.connection._state.adding:
            self.connection.save(update_fields=["access_token", "token_expires_at", "updated_at"])

    def _access_token(self) -> str:
        if (
            self.connection.access_token
            and self.connection.token_expires_at
            and self.connection.token_expires_at > timezone.now() + timedelta(seconds=30)
        ):
            return self.connection.access_token
        response = _bounded_request(
            "POST",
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
            pool=self._pool,
        )
        if response.is_error:
            raise GLPIError(
                gettext("GLPI 11 OAuth2 returned HTTP {value0}.").format(value0=f"{response.status_code}")
            )
        try:
            data = response.json()
            if not isinstance(data, dict):
                raise TypeError("OAuth2 token payload must be a JSON object.")
            token = data["access_token"]
            expires_in = int(data.get("expires_in", 3600))
        except (KeyError, TypeError, ValueError, OverflowError) as exc:
            raise GLPIError(gettext("GLPI 11 did not return a valid OAuth2 token.")) from exc
        if not isinstance(token, str) or not token.strip() or expires_in <= 0:
            raise GLPIError(gettext("GLPI 11 did not return a valid OAuth2 token."))
        expires_in = min(expires_in, 86400 * 30)
        refresh_token = data.get("refresh_token", "")
        self.connection.access_token = token
        self.connection.refresh_token = refresh_token if isinstance(refresh_token, str) else ""
        self.connection.token_expires_at = timezone.now() + timedelta(seconds=expires_in)
        if not self.connection._state.adding:
            self.connection.save(
                update_fields=[
                    "access_token",
                    "refresh_token",
                    "token_expires_at",
                    "updated_at",
                ]
            )
        return self.connection.access_token

    @property
    def api_root(self) -> str:
        return urljoin(self.base_url, f"api.php/{self.connection.api_version}/")

    def _send(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        target_url = _resolve_api_url(self.api_root, path)
        headers = dict(kwargs.pop("headers", {}))
        headers.update(
            {
                "Authorization": f"Bearer {self._access_token()}",
                "Accept": "application/json",
            }
        )
        return _bounded_request(
            method,
            target_url,
            headers=headers,
            timeout=self.timeout,
            verify=self.connection.verify_tls,
            pool=self._pool,
            **kwargs,
        )

    def request(self, method: str, path: str, **kwargs: Any) -> Any:
        response = self._send(method, path, **kwargs)
        if response.status_code == 401:
            self._clear_access_token()
            response = self._send(method, path, **kwargs)
        if response.is_error:
            raise GLPIError(
                gettext("GLPI 11 v2.3 API returned HTTP {value0}.").format(value0=f"{response.status_code}")
            )
        if not response.content:
            return None
        try:
            return response.json()
        except ValueError as exc:
            raise GLPIError(gettext("GLPI returned an invalid JSON response.")) from exc

    def _route(self, item_type: str) -> str:
        try:
            return self.ROUTES[item_type]
        except KeyError as exc:
            raise GLPIError(
                gettext("Type {value0} does not have a compatible route in the GLPI 11 API.").format(
                    value0=f"{item_type}"
                )
            ) from exc

    def list(
        self,
        item_type: str,
        *,
        start: int = 0,
        limit: int = 200,
        modified_since: datetime | None = None,
        deadline: float | None = None,
        max_pages: int | None = None,
        max_items: int | None = None,
    ) -> list[dict]:
        if item_type in self.LEGACY_TYPES:
            extra: dict[str, Any] = {}
            if modified_since is not None:
                extra["modified_since"] = modified_since
            if deadline is not None:
                extra["deadline"] = deadline
            if max_pages is not None:
                extra["max_pages"] = max_pages
            if max_items is not None:
                extra["max_items"] = max_items
            return self.legacy.list(item_type, start=start, limit=limit, **extra)
        if deadline is not None and time.monotonic() >= deadline:
            raise GLPIError(gettext("GLPI synchronization exceeded the total deadline."))
        if max_pages is not None and max_pages <= 0:
            raise GLPIError(
                gettext("The {value0} listing exceeded the page limit.").format(value0=f"{item_type}")
            )
        route = self._route(item_type)
        self._sync_pages_fetched += 1
        result = self.request(
            "GET",
            route,
            params={"start": start, "limit": limit},
        )
        if isinstance(result, list):
            return [item for item in result if isinstance(item, dict)]
        if isinstance(result, dict) and isinstance(result.get("data"), list):
            return [item for item in result["data"] if isinstance(item, dict)]
        return []

    def get(self, item_type: str, external_id: str) -> dict:
        external_id = validate_external_id(external_id)
        if item_type in self.LEGACY_TYPES:
            return self.legacy.get(item_type, external_id)
        result = self.request("GET", f"{self._route(item_type)}/{external_id}")
        if not isinstance(result, dict):
            raise GLPIError(gettext("GLPI 11 returned an invalid {value0}.").format(value0=f"{item_type}"))
        return result

    def update(self, item_type: str, external_id: str, payload: dict) -> Any:
        external_id = validate_external_id(external_id)
        if item_type in self.LEGACY_TYPES:
            return self.legacy.update(item_type, external_id, payload)
        return self.request("PATCH", f"{self._route(item_type)}/{external_id}", json=payload)

    def create(self, item_type: str, payload: dict) -> Any:
        if item_type in self.LEGACY_TYPES:
            return self.legacy.create(item_type, payload)
        return self.request("POST", self._route(item_type), json=payload)

    def delete(self, item_type: str, external_id: str) -> Any:
        external_id = validate_external_id(external_id)
        if item_type in self.LEGACY_TYPES:
            return self.legacy.delete(item_type, external_id)
        return self.request("DELETE", f"{self._route(item_type)}/{external_id}")

    def test_connection(self) -> None:
        for item_type in self.ROUTES:
            self.list(item_type, start=0, limit=1)
        for item_type in self.LEGACY_TYPES:
            self.legacy._raw_list(item_type, start=0, limit=1)

    @contextmanager
    def preserve_list_cache(self):
        with self.legacy.preserve_list_cache():
            yield

    def close(self) -> None:
        try:
            self.legacy.close()
        finally:
            super().close()


def client_for(connection: GLPIConnection) -> BaseGLPIClient:
    if connection.version == GLPIVersion.V10:
        return LegacyGLPIClient(connection)
    return V11GLPIClient(connection)


def close_client(client: BaseGLPIClient) -> None:
    try:
        client.close()
    except Exception:
        logger.warning(gettext("Failed to close the GLPI client session."), exc_info=True)
