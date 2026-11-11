"""Versioned, self-contained demonstration for the lightweight testbed only.

This is deliberately separate from the integration acceptance dataset. No real
spreadsheet, directory, external catalogue, or remote system is needed.
"""

from __future__ import annotations

import hashlib
import logging
import os
from collections import Counter
from contextlib import contextmanager
from datetime import UTC, datetime, time
from pathlib import Path
from zoneinfo import ZoneInfo

from django.apps import apps
from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.core.management.base import CommandError
from django.db import connection, transaction
from django.utils import timezone, translation

from compliance.models import CatalogImportStatus
from core.models import (
    AccessRole,
    AssignmentSource,
    AuditEvent,
    Capability,
    GovernanceSettings,
    JobPosition,
    OrganizationUnit,
    Position,
    Role,
    RoleAssignment,
    UserIdentity,
    UserIdentitySource,
)
from governance.models import (
    Contract,
    ImportBatch,
    ImportRowStatus,
    ImportStatus,
    PlanningCycle,
    RiskPolicy,
    RiskPolicyState,
)
from governance.services.imports import confirm_import, stage_csv
from tests.support.acceptance import _bootstrap_units_and_role_admin, require_acceptance_mode
from tests.support.legacy_scf import confirm_catalog_import, create_catalog_import, stage_catalog_import
from tests.support.testbed_data._shared import (
    DATASET_ACTION,
    DATASET_OBJECT_ID,
    DATASET_VERSION,
    SEED_OPERATOR_ROLE,
    SEED_OPERATOR_USERNAME,
    SyntheticContext,
)
from tests.support.testbed_data.compliance import _seed_compliance
from tests.support.testbed_data.contracts import _seed_contracts, _seed_operations
from tests.support.testbed_data.governance import (
    _finish_governance_execution,
    _seed_governance,
    _seed_publications,
)
from tests.support.testbed_data.planning import _seed_monitoring, _seed_planning
from tests.support.testbed_data.portfolio import _seed_portfolio, _seed_references
from tests.support.testbed_data.work import _seed_flows_and_pools, _seed_work
from work.reconciliation import reconcile_all_tasks

UNITS = (
    ("ORG", "Organização Pública de Demonstração", None),
    ("ADM", "Administração e Contratos", "ORG"),
    ("TIC", "Diretoria de Tecnologia da Informação e Comunicação", "ORG"),
    ("ASCOM", "Assessoria de Comunicação Institucional", "ORG"),
    ("DIRAU", "Diretoria de Auditoria", "ORG"),
    ("COINT", "Coordenação de Integração e Operações de TIC", "TIC"),
    ("DISEG", "Divisão de Segurança da Informação", "COINT"),
    ("DISID", "Divisão de Sistemas e Serviços Digitais", "COINT"),
)
# The ordered list is also the password configuration contract used by up.sh.
PERSONAS = (
    ("bruno.governanca", "Bruno", "Governança", ((Role.GOVERNANCE_MANAGER, None), (Role.VIEWER, None))),
    ("carla.conformidade", "Carla", "Conformidade", ((Role.COMPLIANCE_MANAGER, None), (Role.VIEWER, None))),
    (
        "diego.arquiteto",
        "Diego",
        "Arquiteto",
        ((Role.SERVICE_ARCHITECT, "TIC"), (Role.GOVERNANCE_MANAGER, None)),
    ),
    ("elena.contratos", "Elena", "Contratos", ((Role.CONTRACT_MANAGER, None),)),
    (
        "fabio.fiscal",
        "Fábio",
        "Fiscal",
        ((Role.CONTRACT_INSPECTOR, "ADM"), (Role.CONTRACT_INSPECTOR, "TIC"), (Role.VIEWER, "ADM")),
    ),
    ("gina.editorial", "Gina", "Editorial", ((Role.EDITOR, None),)),
    ("hugo.auditor", "Hugo", "Auditor", ((Role.AUDITOR, None),)),
    ("iris.leitora", "Íris", "Leitora", ((Role.VIEWER, None),)),
    (
        "marta.projetos",
        "Marta",
        "Projetos",
        ((Role.PROJECT_MANAGER, "TIC"), (Role.GOVERNANCE_MANAGER, None)),
    ),
    (
        "joao.multifuncao",
        "João",
        "Publicador",
        ((Role.SERVICE_ARCHITECT, "TIC"), (Role.CONTRACT_MANAGER, "TIC"), (Role.PUBLISHER, None)),
    ),
    (
        "katia.tic",
        "Kátia",
        "TIC",
        (
            (Role.SERVICE_ARCHITECT, "TIC"),
            (Role.CONTRACT_MANAGER, "TIC"),
            (Role.EDITOR, "TIC"),
            (Role.VIEWER, "TIC"),
        ),
    ),
    ("lucas.orcamento", "Lucas", "Orçamento", ((Role.BUDGET_MANAGER, None),)),
    ("rafael.execucao", "Rafael", "Execução", ((Role.VIEWER, "TIC"),)),
    # Separate people per the FINANCIAL_EXECUTOR × PAYMENT_OFFICER segregation rule.
    (
        "olivia.financeiro",
        "Olivia",
        "Financeiro",
        ((Role.FINANCIAL_EXECUTOR, "ADM"), (Role.FINANCIAL_EXECUTOR, "TIC")),
    ),
    (
        "paulo.pagamentos",
        "Paulo",
        "Pagamentos",
        ((Role.PAYMENT_OFFICER, "ADM"), (Role.PAYMENT_OFFICER, "TIC")),
    ),
)


def _marker():
    return (
        AuditEvent.objects.filter(
            action=DATASET_ACTION,
            object_type="testbed.dataset",
            object_id=DATASET_OBJECT_ID,
        )
        .order_by("-id")
        .first()
    )


def _require_testbed():
    require_acceptance_mode()
    if not getattr(settings, "TESTBED_MODE", False):
        raise CommandError(
            "The demo loader requires tests.settings.testbed; never run it on the acceptance database."
        )


def _passwords():
    values = [p.strip() for p in os.environ.get("TESTBED_PERSONA_PASSWORDS", "").split(",")]
    if len(values) != len(PERSONAS) or any(len(p) < 14 for p in values):
        raise CommandError(
            f"TESTBED_PERSONA_PASSWORDS requires {len(PERSONAS)} individual passwords of 14+ characters. Run deploy/testbed/up.sh."
        )
    if len(set(values)) != len(values):
        raise CommandError("Demo personas must have distinct passwords.")
    return values


def _seed_people():
    from tests.support.testbed import _ensure_testers

    try:
        count = int(os.environ.get("TESTBED_TESTERS", "5"))
    except ValueError as exc:
        raise CommandError("TESTBED_TESTERS must be between 1 and 5.") from exc
    if not 1 <= count <= 5:
        raise CommandError("TESTBED_TESTERS must be between 1 and 5.")
    passwords = _passwords()
    GovernanceSettings.objects.update_or_create(
        singleton=1,
        defaults={"default_language": "pt-br", "currency": "BRL", "time_zone": "America/Sao_Paulo"},
    )
    # Do not mutate the process environment while selecting the local admin password.
    from unittest.mock import patch

    with patch.dict(os.environ, {"ACCEPTANCE_ADMIN_PASSWORD": os.environ.get("TESTBED_PASSWORD", "")}):
        units, admin = _bootstrap_units_and_role_admin()
    for code, name, parent in UNITS:
        unit, _ = OrganizationUnit.objects.update_or_create(
            code=code,
            defaults={"name": name, "parent": units.get(parent), "active": True},
        )
        unit.full_clean()
        units[code] = unit
    admin.first_name, admin.last_name = "Administrador", "Local"
    admin.save(update_fields=["first_name", "last_name"])
    testers = _ensure_testers(count)
    users = {u.username: u for u in testers}
    for (username, first, last, assignments), password in zip(PERSONAS, passwords, strict=True):
        user = get_user_model().objects.create_user(
            username=username,
            first_name=first,
            last_name=last,
            email=f"{username}@example.invalid",
            password=password,
        )
        UserIdentity.objects.update_or_create(user=user, defaults={"source": UserIdentitySource.REFERENCE})
        for role, unit in assignments:
            RoleAssignment.objects.create(
                user=user, role_id=role, unit=units.get(unit), source=AssignmentSource.LOCAL
            )
        users[username] = user
    execution_role = AccessRole.objects.create(code="TESTBED_EXECUTOR", name="Executor de tarefas da TIC")
    execution_role.capabilities.set(
        Capability.objects.filter(code__in=["management.tasks.read", "management.tasks.execute"])
    )
    RoleAssignment.objects.create(
        user=users["rafael.execucao"], role=execution_role, unit=units["TIC"], source=AssignmentSource.LOCAL
    )
    operator = get_user_model().objects.create_user(
        username=SEED_OPERATOR_USERNAME,
        first_name="Operador",
        last_name="Carga da demonstração",
    )
    operator.set_unusable_password()
    operator.save(update_fields=["password"])
    UserIdentity.objects.update_or_create(
        user=operator, defaults={"source": UserIdentitySource.REFERENCE, "technical_account": True}
    )
    role = AccessRole.objects.create(code=SEED_OPERATOR_ROLE, name="Operador técnico da demonstração")
    role.capabilities.set(Capability.objects.exclude(category="SETTINGS"))
    RoleAssignment.objects.create(user=operator, role=role, source=AssignmentSource.LOCAL)
    users[operator.username] = operator
    career, _ = JobPosition.objects.get_or_create(
        code="DEMO-ANALISTA", defaults={"name": "Analista de Gestão Pública — Fictício", "kind": "CAREER"}
    )
    heads = dict(
        zip(
            (u[0] for u in UNITS),
            (
                "bruno.governanca",
                "elena.contratos",
                "marta.projetos",
                "gina.editorial",
                "hugo.auditor",
                "diego.arquiteto",
                "carla.conformidade",
                "katia.tic",
            ),
            strict=True,
        )
    )
    for code, username in heads.items():
        position = Position(
            unit=units[code], career_position=career, leadership="HEAD", occupant=users[username]
        )
        position.full_clean()
        position.save()
    return units, users


def import_demo_contracts(content: bytes, filename: str, operator):
    """Only a completed import of the same bytes is reusable; failed names are not markers."""
    digest = hashlib.sha256(content).hexdigest()
    existing = ImportBatch.objects.filter(source_hash=digest, status=ImportStatus.COMPLETED).first()
    if existing:
        return existing
    batch = stage_csv(content, filename, operator)
    unexpected = batch.rows.filter(status__in=[ImportRowStatus.INVALID, ImportRowStatus.WARNING])
    if unexpected.exists():
        details = list(unexpected.values("row_number", "messages"))
        raise CommandError(f"Demo contract import has unexpected issues: {details}")
    return confirm_import(batch)


def _catalog(operator):
    path = Path(__file__).with_name("controls-demo.csv")
    batch = stage_catalog_import(
        create_catalog_import(path.read_bytes(), "DEMO-FICTICIA-nao-oficial.csv", operator)
    )
    if batch.status != CatalogImportStatus.VALIDATED or batch.warnings:
        raise CommandError(f"Fictional catalogue validation failed: {batch.error} {batch.warnings}")
    return confirm_catalog_import(batch)


def _domain_models():
    return [
        m
        for m in apps.get_models()
        if m._meta.app_label in {"governance", "compliance", "work"} and not m._meta.proxy
    ]


def _identities():
    return {
        m._meta.label: {str(pk) for pk in m.objects.values_list("pk", flat=True)} for m in _domain_models()
    }


def _files():
    root = Path(settings.MEDIA_ROOT)
    return {p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file()}


# The pinned PDF renderer reports its own optional note selectors and a supported
# fontTools fallback. These messages do not describe missing demo content.
def _expected_warning(record):
    message = record.getMessage()
    return record.name == "weasyprint" and (
        message
        in {
            "Invalid or unsupported selector, '::note-call '",
            "Invalid or unsupported selector, '::note-marker '",
            "Invalid or unsupported selector, '::note-callback '",
        }
        or message.startswith('Using fontTools instead of HarfBuzz-Subset for font "')
    )


@contextmanager
def _check_load_warnings():
    unexpected = []

    class LoadWarnings(logging.Handler):
        def emit(self, record):
            if not _expected_warning(record):
                unexpected.append(f"{record.name}: {record.getMessage()}")

    handler = LoadWarnings(level=logging.WARNING)
    root = logging.getLogger()
    root.addHandler(handler)
    try:
        yield
        if unexpected:
            raise CommandError("Unexpected warnings during demo load: " + "; ".join(unexpected))
    finally:
        root.removeHandler(handler)


@contextmanager
def _cleanup_failed_files():
    before = _files()
    root = Path(settings.MEDIA_ROOT)
    previous_directories = {p for p in root.rglob("*") if p.is_dir()}
    try:
        yield before
    except BaseException:
        for name in _files() - before:
            (root / name).unlink(missing_ok=True)
        for directory in sorted(
            (p for p in root.rglob("*") if p.is_dir() and p not in previous_directories),
            key=lambda p: len(p.parts),
            reverse=True,
        ):
            if not any(directory.iterdir()):
                directory.rmdir()
        raise


def _verify_process_projection(execution):
    from governance.services.process_execution import BY_PROCESS, EXECUTABLE, replay

    events = list(execution.events.all())
    fields = ("activity", "attempt", "entered_at", "exited_at")
    if execution.process_key.startswith(EXECUTABLE):
        # The BPMN engine keeps its occurrences and records each entry/exit;
        # it does not use the catalog workflow's replay function.
        expected = {}
        for event in events:
            if event.code == "ENTERED":
                key = (event.attributes.get("activity"), event.attributes.get("attempt"))
                if not all(key) or key in expected:
                    raise CommandError(f"Invalid demo process projection: {execution.pk}")
                expected[key] = dict(zip(fields, (*key, event.occurred_at, None), strict=True))
        for event in events:
            if event.code == "LEFT":
                key = (event.attributes.get("activity"), event.attributes.get("attempt"))
                if key not in expected or expected[key]["exited_at"] is not None:
                    raise CommandError(f"Invalid demo process projection: {execution.pk}")
                expected[key]["exited_at"] = event.occurred_at
        expected = list(expected.values())
    elif execution.process_key in BY_PROCESS:
        expected = replay(events, BY_PROCESS[execution.process_key].steps)["occurrences"]
        fields += ("responsible_id",)
    else:
        raise CommandError(f"Unsupported demo process projection: {execution.process_key}")
    expected_rows = Counter(tuple(row[field] for field in fields) for row in expected)
    actual_rows = Counter(
        tuple(getattr(row, field) for field in fields) for row in execution.occurrences.all()
    )
    if execution.needs_rebuild or expected_rows != actual_rows:
        raise CommandError(f"Invalid demo process projection: {execution.pk}")


def verify_demo(*, manifest=None):
    _require_testbed()
    initial_load = manifest is not None
    marker = _marker()
    if manifest is None:
        if not marker or marker.metadata.get("dataset_version") != DATASET_VERSION:
            raise CommandError(
                "The testbed demonstration is absent or has a different version. Back up and rebuild only the testbed data."
            )
        manifest = marker.metadata
    units = {u.code: u for u in OrganizationUnit.objects.select_related("parent")}
    if {code for code, u in units.items() if u.parent_id is None} != {"ORG"}:
        raise CommandError("ORG must be the only organization root.")
    for code, _name, parent in UNITS:
        if code not in units or (units[code].parent.code if units[code].parent_id else None) != parent:
            raise CommandError(f"Incorrect demo hierarchy: {code} must belong to {parent}.")
    for unit in units.values():
        unit.full_clean()
    for label, ids in manifest.get("objects", {}).items():
        # Catalog replay replaces occurrence identities. Both catalog and engine
        # projections are checked against their durable events below instead.
        if label == "governance.ActivityOccurrence" and not initial_load:
            continue
        model = apps.get_model(label)
        missing = set(ids) - {str(pk) for pk in model.objects.filter(pk__in=ids).values_list("pk", flat=True)}
        if missing:
            raise CommandError(f"Demo objects missing in {label}: {sorted(missing)[:5]}")
    if not initial_load:
        from governance.models import ProcessExecution

        execution_ids = manifest.get("objects", {}).get("governance.ProcessExecution", [])
        executions = ProcessExecution.objects.filter(pk__in=execution_ids).prefetch_related(
            "events", "occurrences"
        )
        for execution in executions:
            _verify_process_projection(execution)
    for username in manifest.get("users", []):
        if not get_user_model().objects.filter(username=username).exists():
            raise CommandError(f"Demo user missing: {username}")
    if get_user_model().objects.filter(username__regex=r"^(planner-|chair-obj-)").exists():
        raise CommandError("Test factory users must not appear in the demo.")
    operator = get_user_model().objects.get(username=SEED_OPERATOR_USERNAME)
    if operator.has_usable_password() or operator.is_superuser or operator.is_staff:
        raise CommandError("The seed operator must remain a technical account without interactive login.")
    from governance.services.pdca import require_project
    from work.models import Project, Task

    for project in Project.objects.filter(code__in=["DEMO-PRJ-01", "DEMO-PRJ-02", "GOVTIC-DEV"]):
        project.full_clean()
        if initial_load:
            require_project(project)
        elif not project.planning_action_links.filter(action__plan_revision__state="APPROVED").exists():
            raise CommandError(f"Project has no approved planning link: {project.code}")
        # A tester may legitimately change a scope and await its reconfirmation.
        # Restarting the demo must preserve that workflow rather than reapprove it.
    for label in ("work.ProjectMember", "governance.ContractAssignment", "compliance.ControlResponsibility"):
        model = apps.get_model(label)
        for responsibility in model.objects.filter(pk__in=manifest.get("objects", {}).get(label, [])):
            if not responsibility.user.is_active:
                raise CommandError(f"Inactive person in demo responsibility: {label} {responsibility.pk}")
            try:
                responsibility.full_clean()
            except ValidationError as exc:
                raise CommandError(f"Invalid demo responsibility: {label}: {exc}") from exc
    if Task.objects.filter(status__in=["DONE", "CANCELLED"], closed_at__isnull=True).exists():
        raise CommandError("Terminal tasks need a closure timestamp.")
    for filename in manifest.get("files", []):
        path = Path(settings.MEDIA_ROOT) / filename
        if not path.is_file() or not path.stat().st_size:
            raise CommandError(f"Demo artifact missing or empty: {filename}")
        expected_hash = manifest.get("file_hashes", {}).get(filename)
        if expected_hash and hashlib.sha256(path.read_bytes()).hexdigest() != expected_hash:
            raise CommandError(f"Demo artifact checksum mismatch: {filename}")
    from core.management.commands.verify_audit import verify_chain

    verify_chain()
    return {m._meta.label: m.objects.count() for m in _domain_models() if m.objects.exists()}


def load_demo(*, contracts_path=None):
    _require_testbed()
    if contracts_path:
        raise CommandError(
            "The fictional testbed no longer accepts a private contract panel. Use the application import workflow for additional test data."
        )
    with (
        _cleanup_failed_files() as before_files,
        transaction.atomic(),
        translation.override("pt-br"),
        timezone.override(ZoneInfo("America/Sao_Paulo")),
        _check_load_warnings(),
    ):
        if connection.vendor == "postgresql":
            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_advisory_xact_lock(%s)", [98406721])
        if _marker():
            return {"created": False, "counts": verify_demo()}
        if (
            Contract.objects.exists()
            or PlanningCycle.objects.exists()
            or get_user_model().objects.filter(username__in=[p[0] for p in PERSONAS]).exists()
            or RiskPolicy.objects.exclude(
                version=1,
                state=RiskPolicyState.APPROVED,
                created_by__isnull=True,
                approved_by__isnull=True,
            ).exists()
        ):
            raise CommandError(
                "Existing data has no demo completion marker. Back up and rebuild only the testbed database and media; never delete the acceptance volumes or certificates."
            )
        before = _identities()
        units, users = _seed_people()
        today = timezone.localdate()
        now = timezone.make_aware(datetime.combine(today, time(12))).astimezone(UTC)
        context = SyntheticContext(
            today=today,
            now=now,
            units=units,
            users=users,
            release=_catalog(users[SEED_OPERATOR_USERNAME]),
            references=_seed_references(),
            services={},
            processes={},
            suppliers={},
            contracts={},
        )
        for seed in (
            _seed_portfolio,
            _seed_contracts,
            _seed_governance,
            _seed_planning,
            _seed_compliance,
            _finish_governance_execution,
            _seed_work,
            _seed_flows_and_pools,
            _seed_monitoring,
            _seed_publications,
            _seed_operations,
        ):
            seed(context)
        from tests.support.testbed_data.operations import seed_operations

        seed_operations(context)
        from tests.support.testbed_data.execution_examples import seed_execution_examples

        seed_execution_examples(context)
        reconciliation = reconcile_all_tasks()
        if reconciliation["failures"]:
            raise CommandError(f"Demo reconciliation failed: {reconciliation}")
        after = _identities()
        manifest = {
            "dataset_version": DATASET_VERSION,
            "reference_date": today.isoformat(),
            "objects": {k: sorted(ids - before[k]) for k, ids in after.items() if ids - before[k]},
            "users": sorted(users),
            "files": sorted(_files() - before_files),
        }
        from core.management.commands.verify_audit import verify_chain

        verify_chain()
        manifest["file_hashes"] = {
            name: hashlib.sha256((Path(settings.MEDIA_ROOT) / name).read_bytes()).hexdigest()
            for name in manifest["files"]
        }
        counts = verify_demo(manifest=manifest)
        AuditEvent.append(
            action=DATASET_ACTION,
            object_type="testbed.dataset",
            object_id=DATASET_OBJECT_ID,
            actor=users[SEED_OPERATOR_USERNAME],
            source="SYSTEM",
            metadata=manifest,
        )
        return {
            "created": True,
            "reference_date": today.isoformat(),
            "counts": counts,
            "work": reconciliation,
        }
