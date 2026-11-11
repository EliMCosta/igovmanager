"""The manual demo must load through real domain workflows without external services."""

import hashlib
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from core.models import AuditEvent, OrganizationUnit
from governance.models import Contract, ImportBatch, ImportStatus
from tests.support import testbed_data as demo
from work.models import Project

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture
def demo_environment(monkeypatch, settings, tmp_path):
    monkeypatch.setenv("ACCEPTANCE_MODE", "true")
    monkeypatch.setenv("TESTBED_PASSWORD", "AdminDemo!2026-unique")
    monkeypatch.setenv("ACCEPTANCE_ADMIN_PASSWORD", "AdminDemo!2026-unique")
    monkeypatch.setenv("TESTBED_PASSWORDS", ",".join(f"Tester{i}!2026-unique" for i in range(5)))
    monkeypatch.setenv(
        "TESTBED_PERSONA_PASSWORDS", ",".join(f"Persona{i}!2026-unique" for i in range(len(demo.PERSONAS)))
    )
    monkeypatch.delenv("TESTBED_CONTRACTS_PATH", raising=False)
    settings.MEDIA_ROOT = tmp_path
    settings.TESTBED_MODE = True
    settings.RELEASE_ALLOWED_ORIGINS = {"https://executor.example.invalid"}
    settings.IMPORT_MAX_SECONDS = 120
    return tmp_path


@pytest.mark.parametrize("count", [1, 2, 3, 4, 5])
def test_full_demo_load_is_idempotent_and_verify_only_is_read_only(demo_environment, monkeypatch, count):
    monkeypatch.setenv("TESTBED_TESTERS", str(count))
    result = demo.load_demo()
    from core.management.commands.verify_audit import verify_chain

    assert verify_chain()["status"] == "ok"
    assert result["created"] is True
    assert result["work"]["failures"] == 0
    assert list(OrganizationUnit.objects.filter(parent=None).values_list("code", flat=True)) == ["ORG"]
    assert get_user_model().objects.filter(username__startswith="tester").count() == count
    assert Project.objects.count() == 3
    assert Project.objects.get(code="GOVTIC-DEV").sprints.filter(state="CLOSED").exists()
    assert Project.objects.get(code="DEMO-PRJ-02").kanban_enabled
    from governance.models import ProcessCycle, ProcessInstance
    from work.models import ManagementPortfolio, Program, Routine

    assert ManagementPortfolio.objects.count() == 1
    assert Program.objects.count() == 1
    assert Routine.objects.get().occurrences.count() == 2
    assert ProcessInstance.objects.filter(context="contract-renewal").count() == 1  # the renewal flow
    assert ProcessCycle.objects.get(process__flow_type="").revisions.filter(state="APPROVED").exists()
    assert Contract.objects.count() == 6
    from governance.models import ExportRequest

    export = ExportRequest.objects.get()
    assert bytes(export.content).decode("utf-8-sig").startswith("Contrato;")
    assert export.parameters["locale"]["language"] == "pt-br"
    assert ImportBatch.objects.filter(status=ImportStatus.COMPLETED).count() == 1
    assert not get_user_model().objects.filter(username__regex=r"^(planner-|chair-obj-)").exists()
    from core.models import CapabilityCode
    from core.permissions import has_action_capability
    from work.models import Task
    from work.permissions import can_execute_task

    users = {u.username: u for u in get_user_model().objects.all()}
    adm = OrganizationUnit.objects.get(code="ADM")
    assert not has_action_capability(
        users["admin.local"], CapabilityCode.CONTRACTS_MANAGE, "read", unit_id=adm.pk
    )
    assert not has_action_capability(
        users["katia.tic"], CapabilityCode.CONTRACTS_MANAGE, "read", unit_id=adm.pk
    )
    assert not has_action_capability(
        users["iris.leitora"], CapabilityCode.CONTRACTS_MANAGE, "update", unit_id=adm.pk
    )
    executor_task = Task.objects.get(title="Validar o atendimento por teclado")
    assert can_execute_task(users["rafael.execucao"], executor_task)
    from governance.models import BudgetAppropriation

    assert BudgetAppropriation.objects.filter(fiscal_year=timezone.localdate().year).exists()
    for username, capability in (
        ("olivia.financeiro", CapabilityCode.FINANCIAL_EXECUTE),
        ("paulo.pagamentos", CapabilityCode.FINANCIAL_PAY),
    ):
        assert has_action_capability(users[username], capability, "create", unit_id=adm.pk)
    get_user_model().objects.filter(username="elena.contratos").update(is_active=False)
    with pytest.raises(CommandError, match="Inactive person in demo responsibility"):
        demo.verify_demo()
    get_user_model().objects.filter(username="elena.contratos").update(is_active=True)
    marker = demo._marker()
    assert marker.metadata["files"]
    assert all((demo_environment / filename).is_file() for filename in marker.metadata["files"])
    project = Project.objects.get(code="GOVTIC-DEV")
    project.title = "Título ajustado pelo tester"
    project.save(update_fields=["title", "updated_at"])
    counts = demo.verify_demo()
    events = AuditEvent.objects.count()
    passwords = dict(get_user_model().objects.values_list("username", "password"))
    assert demo.load_demo()["created"] is False
    assert demo.verify_demo() == counts
    assert AuditEvent.objects.count() == events
    assert dict(get_user_model().objects.values_list("username", "password")) == passwords
    project.refresh_from_db()
    assert project.title == "Título ajustado pelo tester"
    with CaptureQueriesContext(connection) as queries:
        call_command("load_testbed_data", verify_only=True, verbosity=0)
    assert not any(q["sql"].lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE")) for q in queries)
    # Generated artifacts must match their independently audited checksums.
    artifact = demo_environment / marker.metadata["files"][0]
    original = artifact.read_bytes()
    artifact.write_bytes(b"corrupted")
    with pytest.raises(CommandError, match="checksum mismatch"):
        demo.verify_demo()
    artifact.write_bytes(original)
    # Existing unrelated files survive failed attempts and verification.
    artifact.unlink()
    with pytest.raises(CommandError, match="artifact missing"):
        demo.verify_demo()


def test_failure_rolls_back_data_and_new_files_then_retry_succeeds(demo_environment, monkeypatch):
    monkeypatch.setenv("TESTBED_TESTERS", "5")
    existing = demo_environment / "preservar.txt"
    existing.write_text("arquivo anterior")
    seed = demo._seed_work

    def fail(context):
        (demo_environment / "incompleto.pdf").write_bytes(b"aborted")
        raise CommandError("injected failure")

    monkeypatch.setattr(demo, "_seed_work", fail)
    with pytest.raises(CommandError, match="injected failure"):
        demo.load_demo()
    assert not demo._marker()
    assert not get_user_model().objects.filter(username="testbed.seed").exists()
    assert not Contract.objects.exists()
    assert list(demo_environment.iterdir()) == [existing]
    monkeypatch.setattr(demo, "_seed_work", seed)
    assert demo.load_demo()["created"]
    assert existing.read_text() == "arquivo anterior"


def test_demo_has_its_own_effective_policy_when_bootstrap_date_is_tomorrow(demo_environment, monkeypatch):
    from governance.models import RiskPolicy, RiskPolicyState

    # A UTC migration can seed tomorrow's date while the demo organization is still in yesterday.
    instant = datetime(2026, 10, 31, 1, 30, tzinfo=UTC)
    monkeypatch.setattr(timezone, "now", lambda: instant)
    initial = RiskPolicy.objects.get(version=1)
    RiskPolicy.objects.filter(pk=initial.pk).update(
        effective_from=instant.date(), next_review=instant.date() + timedelta(days=365)
    )
    with timezone.override(ZoneInfo("America/Sao_Paulo")):
        assert RiskPolicy.current() is None

    assert demo.load_demo()["created"]
    with timezone.override(ZoneInfo("America/Sao_Paulo")):
        policy = RiskPolicy.current()
    assert policy.pk != initial.pk
    assert policy.effective_from == date(2026, 10, 30)
    assert policy.state == RiskPolicyState.APPROVED
    assert policy.created_by.username == "bruno.governanca"
    assert policy.approved_by.username == "diego.arquiteto"
    initial.refresh_from_db()
    assert initial.effective_from == instant.date()
    assert initial.next_review == instant.date() + timedelta(days=365)
    assert initial.state == RiskPolicyState.SUPERSEDED
    assert demo.verify_demo()


def test_replayed_occurrences_are_verified_by_content_not_original_ids(demo_environment, monkeypatch):
    from governance.models import ProcessExecution
    from governance.services.process_execution import BY_PROCESS, EXECUTABLE, rebuild

    monkeypatch.setenv("TESTBED_TESTERS", "1")
    demo.load_demo()
    manifest = demo._marker().metadata
    executions = ProcessExecution.objects.filter(pk__in=manifest["objects"]["governance.ProcessExecution"])
    execution = next(
        item
        for item in executions
        if item.process_key in BY_PROCESS
        and not item.process_key.startswith(EXECUTABLE)
        and item.occurrences.exists()
    )
    old_ids = set(execution.occurrences.values_list("pk", flat=True))
    rebuild(execution)
    assert old_ids.isdisjoint(execution.occurrences.values_list("pk", flat=True))
    assert demo.verify_demo()
    assert demo.load_demo()["created"] is False
    with pytest.raises(CommandError, match="Demo objects missing in governance.ActivityOccurrence"):
        demo.verify_demo(manifest=manifest)

    execution.occurrences.first().delete()
    with pytest.raises(CommandError, match="Invalid demo process projection"):
        demo.verify_demo()
    rebuild(execution)
    from tests.support.bpms import run_jobs

    run_jobs()
    executable = executions.filter(process_key__startswith=EXECUTABLE).get()
    assert executable.occurrences.exists()
    assert demo.verify_demo()
    executable.occurrences.first().delete()
    with pytest.raises(CommandError, match="Invalid demo process projection"):
        demo.verify_demo()


def test_contract_deduplication_requires_same_content_and_completed_state(demo_environment):
    from tests.support.acceptance import _bootstrap_units_and_role_admin

    _, actor = _bootstrap_units_and_role_admin()
    template = (
        "number;year;supplier_name;object;unit;status;phase;manager;start_date;end_date;value\n"
        "DEMO-IMPORT;2026;Fornecedor fictício;{subject};TIC;NORMAL;EXECUTION;Gestor fictício;2026-01-01;2027-01-01;1000.00\n"
    )
    content = template.format(subject="Objeto A").encode()
    # A previous attempt with the same filename must not suppress a valid load.
    ImportBatch.objects.create(
        original_name="same.csv",
        source_hash=hashlib.sha256(b"failed").hexdigest(),
        uploaded_by=actor,
        status=ImportStatus.FAILED,
    )
    first = demo.import_demo_contracts(content, "same.csv", actor)
    assert demo.import_demo_contracts(content, "renamed.csv", actor).pk == first.pk
    second = demo.import_demo_contracts(template.format(subject="Objeto B").encode(), "same.csv", actor)
    assert second.pk != first.pk
    assert Contract.objects.get(number="DEMO-IMPORT").object == "Objeto B"


def test_refuses_existing_private_dataset(demo_environment):
    from tests.support.acceptance import _bootstrap_units_and_role_admin

    _bootstrap_units_and_role_admin()
    get_user_model().objects.create_user(username=demo.PERSONAS[0][0])
    with pytest.raises(CommandError, match="Existing data"):
        demo.load_demo()


def test_demo_does_not_replace_an_existing_authored_policy(demo_environment, user_factory):
    from core.models import Role
    from governance.models import RiskPolicy

    RiskPolicy.objects.create(version=2, created_by=user_factory(role=Role.GOVERNANCE_MANAGER))
    before = list(RiskPolicy.objects.order_by("version").values())
    with pytest.raises(CommandError, match="Existing data"):
        demo.load_demo()
    assert list(RiskPolicy.objects.order_by("version").values()) == before
    assert not get_user_model().objects.filter(username__in=[p[0] for p in demo.PERSONAS]).exists()
    assert not demo._marker()


def test_unexpected_warning_aborts_load():
    import logging

    with pytest.raises(CommandError, match="Unexpected warnings"):
        with demo._check_load_warnings():
            logging.getLogger("governance.imports").warning("Unexpected missing responsibility")
    with demo._check_load_warnings():
        logging.getLogger("weasyprint").warning(
            'Using fontTools instead of HarfBuzz-Subset for font "DejaVu Sans".'
        )


def test_demo_catalog_notice_is_explicit_and_scoped_to_testbed(demo_environment, settings, user_factory):
    from copy import deepcopy
    from pathlib import Path

    from django.template.loader import render_to_string
    from django.test import override_settings

    from compliance.models import BaselineRevision, ComplianceProgram, ComplianceReport, SCFCatalogRelease
    from compliance.services.reports import build_report_snapshot
    from tests.settings import testbed

    templates = deepcopy(settings.TEMPLATES)
    templates[0]["DIRS"].insert(0, str(Path(demo.__file__).parent.parent / "testbed_templates"))
    assert templates[0]["DIRS"][0] == testbed.TEMPLATES[0]["DIRS"][0]

    actor = user_factory()
    fictional = demo._catalog(actor)
    builtin = SCFCatalogRelease.objects.get(is_builtin=True, version="2026.3")
    imported = SCFCatalogRelease.objects.create(
        version=builtin.version, source_hash="a" * 64, source_name="scf.csv", imported_by=actor
    )
    program = ComplianceProgram.objects.create(code="SCF-NOTICE", name="Catalog attribution")
    notice_template = "compliance/_attribution.html"
    report_template = "exports/compliance_report_pdf.html"
    demo_notice = "Catálogo fictício de demonstração — não oficial."

    with override_settings(TEMPLATES=templates):
        for revision, release in enumerate((fictional, builtin, imported), start=1):
            program.current_baseline = BaselineRevision.objects.create(
                program=program, release=release, revision=revision, created_by=actor
            )
            snapshot = build_report_snapshot(ComplianceReport(program=program, requested_by=actor))
            pages = [
                render_to_string(notice_template, {"release": release}),
                render_to_string(report_template, {"snapshot": snapshot}),
            ]
            if control := release.controls.first():
                pages.append(render_to_string(notice_template, {"control": control}))
            for page in pages:
                assert (demo_notice in page) == (release == fictional)
                assert ("CC BY-ND 4.0" in page) == (release != fictional)
        legacy_demo = render_to_string(report_template, {"snapshot": {"catalog_version": fictional.version}})
        assert demo_notice in legacy_demo and "CC BY-ND" not in legacy_demo

    standard = render_to_string(notice_template, {"release": fictional})
    assert demo_notice not in standard and "CC BY-ND 4.0" in standard
