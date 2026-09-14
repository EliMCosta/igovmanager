from __future__ import annotations

import logging
import ssl
from collections import defaultdict
from datetime import timedelta
from decimal import Decimal, InvalidOperation
from typing import Any
from urllib.parse import urljoin

import httpx
from django.conf import settings
from django.core.exceptions import ValidationError
from django.utils import timezone
from django.utils.translation import gettext

from core.outbound import pinned_request
from integrations.models import GLPIConnection, GLPIVersion
from integrations.security import validate_outbound_url

logger = logging.getLogger(__name__)

GOVTIC_CONTRACT_COST_NAME = "GovTIC — valor vigente"  # Stable name of existing remote cost records.
_MISSING = object()
COMPATIBILITY_ITEM_TYPES = (
    "Computer",
    "NetworkEquipment",
    "Appliance",
    "Software",
    "Supplier",
    "Contract",
    "Contract_Item",
    "Ticket",
    "Change",
)


class GLPIError(RuntimeError):
    pass


def _bounded_request(
    method: str,
    url: str,
    *,
    timeout: httpx.Timeout,
    verify: bool,
    **kwargs: Any,
) -> httpx.Response:
    try:
        address = validate_outbound_url(url)
    except ValidationError as exc:
        raise GLPIError(
            gettext("The GLPI destination did not go through the approved network policy.")
        ) from exc
    if not verify:
        raise GLPIError("TLS certificate verification cannot be disabled.")
    tls = ssl.create_default_context(cafile=settings.GLPI_CA_BUNDLE or None)
    pinned_url, host_headers, extensions = pinned_request(url, address)
    headers = dict(kwargs.pop("headers", {}))
    headers.update(host_headers)
    headers.setdefault("Accept-Encoding", "identity")
    try:
        with httpx.Client(timeout=timeout, verify=tls, follow_redirects=False, trust_env=False) as client:
            with client.stream(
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
    except GLPIError:
        raise
    except httpx.HTTPError as exc:
        raise GLPIError(gettext("Network failure when consulting GLPI.")) from exc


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

    def delete(self, item_type: str, external_id: str) -> Any:
        raise NotImplementedError

    def test_connection(self) -> None:
        for item_type in COMPATIBILITY_ITEM_TYPES:
            self.list(item_type, start=0, limit=1)

    def close(self) -> None:
        return None


class LegacyGLPIClient(BaseGLPIClient):
    """GLPI legacy API client used by GLPI 10 and as GLPI 11's compatibility bridge."""

    TRASHABLE_TYPES = {
        "Computer",
        "NetworkEquipment",
        "Appliance",
        "Software",
        "Supplier",
        "Contract",
        "Ticket",
        "Change",
        "Problem",
    }

    def __init__(self, connection: GLPIConnection):
        super().__init__(connection)
        self._token: str | None = None
        self._contract_suppliers: dict[str, list[dict]] | None = None
        self._contract_costs: dict[str, list[dict]] | None = None
        self._item_lists: dict[str, list[dict]] = {}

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
        )
        if response.is_error:
            raise GLPIError(
                gettext("GLPI's legacy API refused initsession with HTTP {value0}.").format(
                    value0=f"{response.status_code}"
                )
            )
        try:
            self._token = response.json()["session_token"]
        except (KeyError, TypeError, ValueError) as exc:
            raise GLPIError(gettext("GLPI did not return a valid session token.")) from exc
        return self._token

    def close(self) -> None:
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
            )
        finally:
            self._token = None

    def _send(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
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
            urljoin(self.api_root, path.lstrip("/")),
            headers=headers,
            timeout=self.timeout,
            verify=self.connection.verify_tls,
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
        return response.json() if response.content else None

    def _raw_list(
        self,
        item_type: str,
        *,
        start: int = 0,
        limit: int = 200,
        is_deleted: bool | None = None,
    ) -> list[dict]:
        params: dict[str, Any] = {"range": f"{start}-{start + limit - 1}"}
        if is_deleted is not None:
            params["is_deleted"] = int(is_deleted)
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

    def _all_raw(self, item_type: str, *, is_deleted: bool | None = None) -> list[dict]:
        result: list[dict] = []
        start = 0
        limit = 200
        seen_pages = set()
        for _page_number in range(settings.GLPI_SYNC_MAX_PAGES):
            page = self._raw_list(
                item_type,
                start=start,
                limit=limit,
                is_deleted=is_deleted,
            )
            fingerprint = tuple(str(item.get("id") or "") for item in page)
            if page and fingerprint in seen_pages:
                raise GLPIError(
                    gettext("The pagination of {value0} did not advance.").format(value0=f"{item_type}")
                )
            seen_pages.add(fingerprint)
            result.extend(page)
            if len(result) > settings.GLPI_SYNC_MAX_ITEMS:
                raise GLPIError(
                    gettext("The {value0} listing exceeded the item limit.").format(value0=f"{item_type}")
                )
            if len(page) < limit:
                return result
            start += len(page)
        raise GLPIError(
            gettext("The {value0} listing exceeded the page limit.").format(value0=f"{item_type}")
        )

    @staticmethod
    def _group_by_contract(rows: list[dict]) -> dict[str, list[dict]]:
        grouped: defaultdict[str, list[dict]] = defaultdict(list)
        for row in rows:
            contract_id = str(row.get("contracts_id") or "")
            if contract_id:
                grouped[contract_id].append(row)
        return dict(grouped)

    def _supplier_rows(self) -> dict[str, list[dict]]:
        if self._contract_suppliers is None:
            self._contract_suppliers = self._group_by_contract(self._all_raw("Contract_Supplier"))
        return self._contract_suppliers

    def _cost_rows(self) -> dict[str, list[dict]]:
        if self._contract_costs is None:
            self._contract_costs = self._group_by_contract(self._all_raw("ContractCost"))
        return self._contract_costs

    def _invalidate_contract_relations(self) -> None:
        self._contract_suppliers = None
        self._contract_costs = None

    def _invalidate_item_list(self, item_type: str) -> None:
        self._item_lists.pop(item_type, None)

    @staticmethod
    def _decimal(value: Any, *, context: str) -> Decimal:
        try:
            return Decimal(str(value))
        except (InvalidOperation, TypeError, ValueError) as exc:
            raise GLPIError(
                gettext("The GLPI returned an invalid monetary value in {value0}.").format(
                    value0=f"{context}"
                )
            ) from exc

    def _enrich_contract(self, item: dict) -> dict:
        item = dict(item)
        contract_id = str(item.get("id") or "")
        suppliers = self._supplier_rows().get(contract_id, [])
        if len(suppliers) > 1:
            raise GLPIError(
                gettext(
                    "The GLPI {value0} contract has {value1} suppliers; the GovTIC contract model accepts exactly one."
                ).format(value0=f"{contract_id}", value1=f"{len(suppliers)}")
            )
        item["suppliers_id"] = suppliers[0].get("suppliers_id") if suppliers else None

        costs = self._cost_rows().get(contract_id, [])
        item["cost"] = (
            str(
                sum(
                    (
                        self._decimal(row.get("cost"), context=f"ContractCost {row.get('id')}")
                        for row in costs
                    ),
                    Decimal("0"),
                )
            )
            if costs
            else None
        )
        return item

    def list(self, item_type: str, *, start: int = 0, limit: int = 200) -> list[dict]:
        if item_type in self.TRASHABLE_TYPES:
            if item_type not in self._item_lists:
                active = self._all_raw(item_type, is_deleted=False)
                deleted = self._all_raw(item_type, is_deleted=True)
                self._item_lists[item_type] = active + deleted
            items = self._item_lists[item_type][start : start + limit]
        else:
            items = self._raw_list(item_type, start=start, limit=limit)
        if item_type == "Contract":
            return [self._enrich_contract(item) for item in items]
        return items

    def get(self, item_type: str, external_id: str) -> dict:
        result = self.request("GET", f"{item_type}/{external_id}")
        if not isinstance(result, dict):
            raise GLPIError(gettext("The GLPI returned one {value0}  invalid.").format(value0=f"{item_type}"))
        if item_type == "Contract":
            return self._enrich_contract(result)
        return result

    @staticmethod
    def _supplier_payload(payload: dict) -> dict:
        translated = dict(payload)
        commercial_name = translated.pop("commercial_name", _MISSING)
        if commercial_name is not _MISSING and "comment" not in translated:
            translated["comment"] = commercial_name
        return translated

    @staticmethod
    def _created_id(result: Any, item_type: str) -> str:
        if isinstance(result, dict):
            value = result.get("id")
        elif isinstance(result, list) and result and isinstance(result[0], dict):
            value = result[0].get("id")
        else:
            value = None
        if not value:
            raise GLPIError(
                gettext("The GLPI did not return the created {value0} identifier.").format(
                    value0=f"{item_type}"
                )
            )
        return str(value)

    def _sync_contract_supplier(self, contract_id: str, desired: Any) -> None:
        if desired is _MISSING:
            return
        rows = self._supplier_rows().get(contract_id, [])
        if len(rows) > 1:
            raise GLPIError(
                gettext(
                    "The GLPI {value0} contract has multiple suppliers and cannot be overwritten by the unique GovTIC model."
                ).format(value0=f"{contract_id}")
            )
        desired_id = str(desired or "")
        current_id = str(rows[0].get("suppliers_id") or "") if rows else ""
        if desired_id == current_id:
            return

        if desired_id:
            self.request(
                "POST",
                "Contract_Supplier",
                json={
                    "input": {
                        "contracts_id": contract_id,
                        "suppliers_id": desired_id,
                    }
                },
            )
        if rows:
            self.delete("Contract_Supplier", str(rows[0]["id"]))
        self._contract_suppliers = None

    def _sync_contract_cost(self, contract_id: str, desired: Any) -> None:
        if desired is _MISSING:
            return
        rows = self._cost_rows().get(contract_id, [])
        managed = [row for row in rows if row.get("name") == GOVTIC_CONTRACT_COST_NAME]
        if len(managed) > 1:
            raise GLPIError(
                gettext("The GLPI {value0} contract has duplicate costs managed by GovTIC.").format(
                    value0=f"{contract_id}"
                )
            )

        other_rows = [row for row in rows if row not in managed]
        if len(rows) == 1 and not managed:
            managed = rows
            other_rows = []

        if desired in (None, ""):
            if other_rows:
                raise GLPIError(
                    gettext(
                        "The GLPI {value0} contract has external costs that prevent defining the current value as void."
                    ).format(value0=f"{contract_id}")
                )
            if managed:
                self.delete("ContractCost", str(managed[0]["id"]))
                self._contract_costs = None
            return

        target = self._decimal(desired, context=gettext("contract {value0}").format(value0=f"{contract_id}"))
        other_total = sum(
            (self._decimal(row.get("cost"), context=f"ContractCost {row.get('id')}") for row in other_rows),
            Decimal("0"),
        )
        managed_value = target - other_total
        if managed_value < 0:
            raise GLPIError(
                gettext(
                    "The amount requested for the GLPI {value0} contract is less than the sum of external costs not managed by GovTIC."
                ).format(value0=f"{contract_id}")
            )

        if managed:
            if managed_value == 0 and other_rows:
                self.delete("ContractCost", str(managed[0]["id"]))
            else:
                self.request(
                    "PUT",
                    f"ContractCost/{managed[0]['id']}",
                    json={"input": {"cost": str(managed_value)}},
                )
        elif managed_value != 0 or not other_rows:
            self.request(
                "POST",
                "ContractCost",
                json={
                    "input": {
                        "contracts_id": contract_id,
                        "name": GOVTIC_CONTRACT_COST_NAME,
                        "cost": str(managed_value),
                    }
                },
            )
        self._contract_costs = None

    @staticmethod
    def _contract_payload(payload: dict) -> tuple[dict, Any, Any]:
        core = dict(payload)
        supplier_id = core.pop("suppliers_id", _MISSING)
        cost = core.pop("cost", _MISSING)
        return core, supplier_id, cost

    def _write_contract(
        self,
        external_id: str | None,
        payload: dict,
    ) -> dict:
        core, supplier_id, cost = self._contract_payload(payload)
        if external_id is None:
            result = self.request("POST", "Contract", json={"input": core})
            external_id = self._created_id(result, "Contract")
        else:
            self.request("PUT", f"Contract/{external_id}", json={"input": core})
        self._invalidate_item_list("Contract")
        self._sync_contract_supplier(external_id, supplier_id)
        self._sync_contract_cost(external_id, cost)
        self._invalidate_contract_relations()
        return self.get("Contract", external_id)

    def update(self, item_type: str, external_id: str, payload: dict) -> Any:
        if item_type == "Contract":
            return self._write_contract(external_id, payload)
        if item_type == "Supplier":
            payload = self._supplier_payload(payload)
        result = self.request("PUT", f"{item_type}/{external_id}", json={"input": payload})
        self._invalidate_item_list(item_type)
        if item_type in {"ContractCost", "Contract_Supplier"}:
            self._invalidate_contract_relations()
        return result

    def create(self, item_type: str, payload: dict) -> Any:
        if item_type == "Contract":
            return self._write_contract(None, payload)
        if item_type == "Supplier":
            payload = self._supplier_payload(payload)
        result = self.request("POST", item_type, json={"input": payload})
        self._invalidate_item_list(item_type)
        if item_type in {"ContractCost", "Contract_Supplier"}:
            self._invalidate_contract_relations()
        return result

    def delete(self, item_type: str, external_id: str) -> Any:
        result = self.request(
            "DELETE",
            f"{item_type}/{external_id}",
            params={"force_purge": "true"},
        )
        self._invalidate_item_list(item_type)
        if item_type in {"ContractCost", "Contract_Supplier"}:
            self._invalidate_contract_relations()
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
    LEGACY_TYPES = {
        "Supplier",
        "Contract",
        "ContractCost",
        "Contract_Supplier",
        "Contract_Item",
    }

    def __init__(self, connection: GLPIConnection):
        super().__init__(connection)
        self.legacy = LegacyGLPIClient(connection)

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
        )
        if response.is_error:
            raise GLPIError(
                gettext("GLPI 11 OAuth2 returned HTTP {value0}.").format(value0=f"{response.status_code}")
            )
        try:
            data = response.json()
            self.connection.access_token = data["access_token"]
            expires_in = int(data.get("expires_in", 3600))
        except (KeyError, TypeError, ValueError) as exc:
            raise GLPIError(gettext("GLPI 11 did not return a valid OAuth2 token.")) from exc
        self.connection.refresh_token = data.get("refresh_token", "")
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
        headers = dict(kwargs.pop("headers", {}))
        headers.update(
            {
                "Authorization": f"Bearer {self._access_token()}",
                "Accept": "application/json",
            }
        )
        return _bounded_request(
            method,
            urljoin(self.api_root, path.lstrip("/")),
            headers=headers,
            timeout=self.timeout,
            verify=self.connection.verify_tls,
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
        return response.json() if response.content else None

    def _route(self, item_type: str) -> str:
        try:
            return self.ROUTES[item_type]
        except KeyError as exc:
            raise GLPIError(
                gettext("Type {value0} does not have a compatible route in the GLPI 11 API.").format(
                    value0=f"{item_type}"
                )
            ) from exc

    def list(self, item_type: str, *, start: int = 0, limit: int = 200) -> list[dict]:
        if item_type in self.LEGACY_TYPES:
            return self.legacy.list(item_type, start=start, limit=limit)
        result = self.request(
            "GET",
            self._route(item_type),
            params={"start": start, "limit": limit},
        )
        if isinstance(result, list):
            return [item for item in result if isinstance(item, dict)]
        if isinstance(result, dict) and isinstance(result.get("data"), list):
            return [item for item in result["data"] if isinstance(item, dict)]
        return []

    def get(self, item_type: str, external_id: str) -> dict:
        if item_type in self.LEGACY_TYPES:
            return self.legacy.get(item_type, external_id)
        result = self.request("GET", f"{self._route(item_type)}/{external_id}")
        if not isinstance(result, dict):
            raise GLPIError(gettext("GLPI 11 returned an invalid {value0}.").format(value0=f"{item_type}"))
        return result

    def update(self, item_type: str, external_id: str, payload: dict) -> Any:
        if item_type in self.LEGACY_TYPES:
            return self.legacy.update(item_type, external_id, payload)
        return self.request("PATCH", f"{self._route(item_type)}/{external_id}", json=payload)

    def create(self, item_type: str, payload: dict) -> Any:
        if item_type in self.LEGACY_TYPES:
            return self.legacy.create(item_type, payload)
        return self.request("POST", self._route(item_type), json=payload)

    def delete(self, item_type: str, external_id: str) -> Any:
        if item_type in self.LEGACY_TYPES:
            return self.legacy.delete(item_type, external_id)
        return self.request("DELETE", f"{self._route(item_type)}/{external_id}")

    def test_connection(self) -> None:
        for item_type in self.ROUTES:
            self.list(item_type, start=0, limit=1)
        for item_type in self.LEGACY_TYPES:
            self.legacy._raw_list(item_type, start=0, limit=1)

    def close(self) -> None:
        self.legacy.close()


def client_for(connection: GLPIConnection) -> BaseGLPIClient:
    if connection.version == GLPIVersion.V10:
        return LegacyGLPIClient(connection)
    return V11GLPIClient(connection)


def close_client(client: BaseGLPIClient) -> None:
    try:
        client.close()
    except Exception:
        logger.warning(gettext("Failed to close the GLPI client session."), exc_info=True)
