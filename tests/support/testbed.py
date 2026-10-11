"""Compatibility helpers for the testbed command and legacy panel converter."""

from __future__ import annotations

import csv
import io
import os
from datetime import date

from django.contrib.auth import get_user_model
from django.core.management.base import CommandError

from core.models import (
    AssignmentSource,
    Role,
    RoleAssignment,
    UserIdentity,
    UserIdentitySource,
)
from governance.models import ContractPhase, ContractStatus
from governance.services.imports import TEMPLATE_HEADERS
from tests.support.acceptance import require_acceptance_mode

PROJECT_CODE = "GOVTIC-DEV"
TESTER_ROLES = (Role.PROJECT_MANAGER, Role.CONTRACT_MANAGER, Role.VIEWER)
# Headers and values of the source contract panel spreadsheet (a pt-BR export), mapped to
# the importer template columns. They describe input data, not UI text.
PANEL_COLUMNS = {
    "Nº CONTRATO": "number",
    "ANO": "year",
    "STATUS": "status",
    "FASE DO CONTRATO": "phase",
    "EMPRESA": "supplier_name",
    "CNPJ": "tax_id",
    "PROCESSO SEI CONTRATAÇÃO": "procurement_process",
    "PROCESSO SEI PAGAMENTO": "payment_process",
    "OBJETO": "object",
    "GESTOR": "manager",
    "ÁREA DO GESTOR": "unit",
    "MATRÍCULA GESTOR": "manager_registration",
    "FISCAL": "technical_reviewer",
    "MATRÍCULA DO FISCAL": "technical_reviewer_registration",
    "INICIAL": "start_date",
    "FINAL": "end_date",
    "VALOR ORIGINAL": "value",
    "INICIADO": "renewal_started",
    **{
        f"{prefix} {n}º": f"addendum_{n}_{suffix}"
        for n in range(1, 5)
        for prefix, suffix in (("INICIAL", "start_date"), ("FINAL", "end_date"), ("VALOR", "value"))
    },
    # Administrative changes have no end date, so the panel's "FINAL nºA" cells are not imported.
    **{
        f"{prefix} {n}ºA": f"amendment_{n}_{suffix}"
        for n in range(1, 3)
        for prefix, suffix in (("INICIAL", "start_date"), ("VALOR", "value"))
    },
}
PANEL_STATUS = {
    "ANDAMENTO NORMAL": ContractStatus.NORMAL,
    # Legacy import codes: the importer turns them into an active contract with a renewal decision.
    "EM RENOVAÇÃO": "RENEWING",
    "NOVA CONTRATAÇÃO": "NEW_PROCUREMENT",
    "NÃO IRÁ RENOVAR": "WILL_NOT_RENEW",
    "ENCERRADO": ContractStatus.CLOSED,
    "SUSPENSO": ContractStatus.SUSPENDED,
}
PANEL_PHASE = {
    "PLANEJAMENTO": ContractPhase.PLANNING,
    "CONTRATAÇÃO": ContractPhase.PROCUREMENT,
    "EXECUÇÃO": ContractPhase.EXECUTION,
    "CONCLUÍDO": ContractPhase.CLOSED,
}
PANEL_NO_MANAGER = {"S/INDICAÇÃO"}


def _panel_date(value: str) -> str:
    if not value:
        return ""
    day, month, year = value.split("/")
    # ponytail: the spreadsheet mixes unpadded US cells (m/d/yyyy) with padded dd/mm/yyyy;
    # an unpadded day/month is the only signal. Fix the source if a d/m cell loses padding.
    if len(day) == 1 or len(month) == 1:
        day, month = month, day
    # The panel also writes two-digit years (dd/mm/yy); they are all in this century.
    if len(year) == 2:
        year = f"20{year}"
    return date(int(year), int(month), int(day)).isoformat()


def _panel_money(value: str) -> str:
    return value.replace("R$", "").replace(".", "").replace(",", ".").strip()


def panel_to_import_csv(content: bytes) -> bytes:
    """Convert the contract panel export (UTF-8 or cp1252, `;`, preamble rows) to the importer template."""
    try:
        text = content.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = content.decode("cp1252")
    rows = list(csv.reader(io.StringIO(text, newline=""), delimiter=";"))
    header_index = next(i for i, row in enumerate(rows) if "EMPRESA" in row and "OBJETO" in row)
    headers = rows[header_index]
    fieldnames = [*TEMPLATE_HEADERS, *(c for c in PANEL_COLUMNS.values() if c not in TEMPLATE_HEADERS)]
    output = io.StringIO()
    writer = csv.DictWriter(output, fieldnames=fieldnames, delimiter=";")
    writer.writeheader()
    for values in rows[header_index + 1 :]:
        if not any(value.strip() for value in values):
            continue
        raw = {
            PANEL_COLUMNS[h]: v.strip() for h, v in zip(headers, values, strict=True) if h in PANEL_COLUMNS
        }
        for column, value in raw.items():
            if column.endswith("_date"):
                raw[column] = _panel_date(value)
            elif column.endswith("value"):
                raw[column] = _panel_money(value)
        raw["status"] = PANEL_STATUS.get(raw["status"].upper(), raw["status"])
        raw["phase"] = PANEL_PHASE.get(raw["phase"].upper(), raw["phase"])
        raw["renewal_started"] = "TRUE" if raw["renewal_started"].upper() == "SIM" else "FALSE"
        if raw["manager"].upper() in PANEL_NO_MANAGER:
            raw["manager"] = ""
        raw["tax_country"] = "BR" if raw["tax_id"] else ""
        writer.writerow(raw)
    return output.getvalue().encode("utf-8")


def _ensure_testers(count: int):
    # One password per tester, so a leaked password exposes one account only.
    passwords = [p.strip() for p in os.getenv("TESTBED_PASSWORDS", "").split(",")]
    if len(passwords) < count or any(len(p) < 14 for p in passwords[:count]):
        raise CommandError("TESTBED_PASSWORDS needs one password of 14+ characters per tester.")
    testers = []
    for index, password in enumerate(passwords[:count], start=1):
        user, _ = get_user_model().objects.get_or_create(username=f"tester{index}")
        user.first_name, user.last_name = "Tester", str(index)
        user.email = f"tester{index}@govtic.local"
        user.is_active = True
        user.set_password(password)
        user.save()
        UserIdentity.objects.update_or_create(user=user, defaults={"source": UserIdentitySource.REFERENCE})
        for role in TESTER_ROLES:
            RoleAssignment.objects.get_or_create(
                user=user, role_id=role, unit=None, defaults={"source": AssignmentSource.LOCAL}
            )
        testers.append(user)
    return testers


def load_testbed_data(contracts_path=None, *, verify_only=False):
    from tests.support.testbed_data import load_demo, verify_demo

    require_acceptance_mode()
    if verify_only:
        return {"verified": True, "counts": verify_demo()}
    return load_demo(contracts_path=contracts_path)
