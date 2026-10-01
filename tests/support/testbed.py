"""Seed for the lightweight tester stack (compose.testbed.yml).

Loads a contract spreadsheet through the application's own CSV importer and a Scrum
project about developing GovTIC itself, so testers exercise the projects and
contracts modules against realistic data.
"""

from __future__ import annotations

import csv
import io
import os
from datetime import date, timedelta
from pathlib import Path

from django.contrib.auth import get_user_model
from django.core.management.base import CommandError
from django.db import transaction
from django.utils import timezone

from core.models import (
    AssignmentSource,
    ModuleConfiguration,
    Role,
    RoleAssignment,
    UserIdentity,
    UserIdentitySource,
)
from core.module_access import MODULES, ModuleAvailability
from governance.models import ContractPhase, ContractStatus, ImportBatch, ImportRowStatus, Lifecycle, Product
from governance.services.imports import TEMPLATE_HEADERS, confirm_import, stage_csv
from tests.support.acceptance import _bootstrap_units_and_role_admin, require_acceptance_mode
from tests.support.synthetic_data import _ensure_seed_operator
from work.models import Project
from work.reconciliation import reconcile_all_tasks
from work.scrum_services import save_scrum, scrum_action
from work.services import add_project_member, create_project, create_task, transition_project

PROJECT_CODE = "GOVTIC-DEV"
TESTER_ROLES = (Role.PROJECT_MANAGER, Role.CONTRACT_MANAGER, Role.VIEWER)
# Testing covers projects and contracts for now. Turning Planning off also lifts its
# execution gate, so the seeded project can start. Admins can re-enable modules in settings.
OUT_OF_SCOPE_MODULES = (
    "guiding_documents",
    "architecture",
    "decisions",
    "planning",
    "tactical-planning",
    "service-management",
    "releases",
    "compliance",
    "risks",
    "indicators",
    "changes",
    "continuity",
    "topology",
    "applications",
    "configuration-items",
    "processes",
    "acquisition-items",
    "acquisition-catalogs",
    "publications",
    "pages",
)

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
    **{
        f"{prefix} {n}ºA": f"amendment_{n}_{suffix}"
        for n in range(1, 3)
        for prefix, suffix in (("INICIAL", "start_date"), ("FINAL", "end_date"), ("VALOR", "value"))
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
    return date(int(year), int(month), int(day)).isoformat()


def _panel_money(value: str) -> str:
    return value.replace("R$", "").replace(".", "").replace(",", ".").strip()


def panel_to_import_csv(content: bytes) -> bytes:
    """Convert the contract panel export (cp1252, `;`, preamble rows) to the importer template."""
    rows = list(csv.reader(io.StringIO(content.decode("cp1252"), newline=""), delimiter=";"))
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


def _import_contracts(path: Path, operator) -> dict:
    content = panel_to_import_csv(path.read_bytes())
    if ImportBatch.objects.filter(original_name=path.name).exists():
        return {"contracts": "already imported"}
    batch = stage_csv(content, path.name, operator)
    invalid = batch.rows.filter(status=ImportRowStatus.INVALID)
    if invalid.exists():
        details = "; ".join(f"line {row.row_number}: {row.messages}" for row in invalid)
        raise CommandError(f"Contract spreadsheet has invalid rows: {details}")
    return confirm_import(batch).summary


def _seed_project(operator, testers, unit) -> None:
    if Project.objects.filter(code=PROJECT_CODE).exists():
        return
    availability = ModuleAvailability(OUT_OF_SCOPE_MODULES)
    ModuleConfiguration.objects.update_or_create(
        pk=1, defaults={"disabled_keys": sorted(key for key in MODULES if not availability.enabled(key))}
    )
    today = timezone.localdate()
    lead, *team = testers
    # Starting a project requires a portfolio item with an active owner.
    product = Product(
        name="GovTIC",
        description="IT governance, projects, contracts, and compliance platform.",
        purpose="Give public-sector IT teams one place to plan, execute, and oversee their work.",
        expected_results="Projects and contracts managed with traceable, auditable workflows.",
        unit=unit,
        owner=lead,
        lifecycle=Lifecycle.ACTIVE,
    )
    product.full_clean()
    product.save()
    project = create_project(
        actor=operator,
        code=PROJECT_CODE,
        title="GovTIC development",
        description="Evolve GovTIC itself: project workspace, contract management, and the tester stack.",
        manager=lead,
        manager_role="SCRUM_MASTER",
        products=[product],
        approach="SCRUM",
        scrum_enabled=True,
        unit=unit,
        priority="HIGH",
        planned_start=today - timedelta(days=14),
        planned_end=today + timedelta(days=70),
    )
    for user in team:
        add_project_member(actor=operator, project=project, user=user, unit=unit)
    project = transition_project(actor=operator, project=project, target_status="ACTIVE")
    sprints = [
        save_scrum(
            actor=operator,
            project=project,
            kind="sprints",
            values={
                "title": title,
                "goal": goal,
                "start_date": today + timedelta(days=start),
                "end_date": today + timedelta(days=start + 13),
            },
        )
        for title, goal, start in (
            ("Sprint 1 — Tester stack", "Testers reach a seeded GovTIC instance.", -3),
            ("Sprint 2 — Contracts", "Contract import and renewal tracking validated with real data.", 11),
            ("Sprint 3 — Project workspace", "Schedule, EVM, and agile metrics validated by testers.", 25),
        )
    ]
    stories = (
        (
            "Lightweight tester stack",
            "Five testers log in to one VM seeded with projects and contracts.",
            3,
            0,
        ),
        ("Contract spreadsheet import", "Every contract row imports with instruments and managers.", 5, 0),
        ("Contract renewal tracking", "Contracts near their end date surface in renewal views.", 5, 1),
        ("Contract team assignments", "Managers and technical reviewers are linked to contracts.", 3, 1),
        ("Kanban task moves", "Tasks move across board columns respecting the flow order.", 3, 2),
        ("Earned value metrics", "Project EVM indicators match planned and actual cost.", 8, 2),
        ("MS Project exchange", "Schedules round-trip through MS Project XML.", 8, None),
    )
    for index, (title, criteria, points, sprint_index) in enumerate(stories):
        item = save_scrum(
            actor=operator,
            project=project,
            kind="backlog",
            values={
                "title": title,
                "description": f"GovTIC increment: {title.lower()}.",
                "acceptance_criteria": criteria,
                "story_points": points,
            },
        )
        sprint = sprints[sprint_index] if sprint_index is not None else None
        for position, prefix in enumerate(("Implement", "Test")):
            create_task(
                actor=operator,
                project=project,
                parent=item.delivery,
                position=position,
                title=f"{prefix}: {title.lower()}",
                description=criteria,
                acceptance_criteria=criteria,
                assignee=testers[(index + position) % len(testers)],
                start_date=sprint.start_date if sprint else today + timedelta(days=39),
                due_date=sprint.end_date if sprint else today + timedelta(days=52),
            )
        if sprint:
            scrum_action(
                actor=operator, project=project, operation="allocate", item=item.pk, sprint=sprint.pk
            )
    scrum_action(actor=operator, project=project, operation="start", sprint=sprints[0].pk)


def load_testbed_data(contracts_path: str | Path) -> dict:
    require_acceptance_mode()
    count = int(os.getenv("TESTBED_TESTERS", "5"))
    if not 1 <= count <= 5:
        raise CommandError("TESTBED_TESTERS must be between 1 and 5.")
    os.environ.setdefault("ACCEPTANCE_ADMIN_PASSWORD", os.getenv("TESTBED_PASSWORD", ""))
    with transaction.atomic():
        units, _ = _bootstrap_units_and_role_admin()
        # The local Administrator is configuration-only; business data needs the seed operator.
        operator = _ensure_seed_operator()
        testers = _ensure_testers(count)
        contracts = _import_contracts(Path(contracts_path), operator)
        _seed_project(operator, testers, units["TIC"])
    return {"testers": [t.username for t in testers], "contracts": contracts, "work": reconcile_all_tasks()}
