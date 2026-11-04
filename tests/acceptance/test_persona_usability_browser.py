"""Persona hand-offs, queue output and responsive evidence on disposable data."""

import csv
import io
import json
import os
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest
from django.core.management import call_command
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from core.models import BackgroundJob, Role
from governance.models import (
    ContractAssignment,
    ContractPerformanceReview,
    ExportRequest,
    PublicationCorrectionRequest,
)
from governance.services.publication import approve, prepare_draft, submit_for_review
from tests.support.beginner_journey import beginner_campaign
from tests.support.compliance import catalog_factory as _fixture_catalog_factory
from tests.support.contract_integrity import contract_case as _fixture_contract_case
from tests.support.project_workspace import project_setup as _fixture_project_setup
from tests.support.publication_corrections import editorial_case as _fixture_editorial_case
from work.models import Task
from work.reconciliation import reconcile_responsibilities

catalog_factory = _fixture_catalog_factory
contract_case = _fixture_contract_case
project_setup = _fixture_project_setup
editorial_case = _fixture_editorial_case


@pytest.mark.browser
@pytest.mark.locale("pt-br")
@pytest.mark.django_db(transaction=True, serialized_rollback=True)
def test_persona_usability_journeys(
    settings,
    live_server,
    editorial_case,
    contract_case,
    project_setup,
    catalog_factory,
    user_factory,
    unit,
    tmp_path,
):
    settings.SESSION_COOKIE_SECURE = False
    settings.CSRF_COOKIE_SECURE = False
    settings.SECURE_SSL_REDIRECT = False
    editor, custodian, outsider, source, publication = editorial_case
    source.audience, source.service_hours = "Servidores e colaboradores", "Segunda a sexta, 9h às 17h"
    source.request_instructions, source.request_url = (
        "Abra uma solicitação na central de atendimento.",
        "https://atendimento.example.invalid/solicitar",
    )
    source.save()
    publication = prepare_draft(source, editor)
    publisher = user_factory(role=Role.PUBLISHER, unit=unit)
    submit_for_review(publication, editor, publisher)
    snapshot = approve(publication, publisher)
    publication = prepare_draft(source, editor)
    case = beginner_campaign(catalog_factory, user_factory, unit)
    reconcile_responsibilities(user_ids={case.reviewer.pk})
    finance, _, contract = contract_case
    inspector = user_factory(role=Role.CONTRACT_INSPECTOR, unit=unit)
    today = timezone.localdate()
    instrument = contract.instruments.get(sequence=0)
    instrument.end_date = today + timezone.timedelta(days=400)
    instrument.save()
    for assignment, person in (
        ("MANAGER", finance),
        ("INSPECTOR", inspector),
        ("ADMINISTRATIVE_INSPECTOR", inspector),
    ):
        ContractAssignment.objects.create(
            contract=contract, role=assignment, user=person, name=person.username
        )
    ContractPerformanceReview.objects.create(
        contract=contract,
        kind="MONTHLY",
        period_start=today.replace(day=1),
        period_end=today,
        summary="Acompanhamento mensal",
        gross_amount=100,
        recommendation="ACCEPT",
        prepared_by=inspector,
        state="RETURNED",
        return_reason="Incluir o aceite formal da área usuária",
    )
    ContractPerformanceReview.objects.create(
        contract=contract,
        kind="ON_DEMAND",
        period_start=today - timezone.timedelta(days=4),
        period_end=today - timezone.timedelta(days=2),
        summary="Período aprovado",
        gross_amount=100,
        recommendation="ACCEPT",
        prepared_by=inspector,
        state="APPROVED",
    )
    project_manager, project = project_setup
    sessions = {}
    for name, person in {
        "editor": editor,
        "custodian": custodian,
        "outsider": outsider,
        "assessor": case.manager,
        "reviewer": case.reviewer,
        "inspector": inspector,
        "finance": finance,
        "project_manager": project_manager,
    }.items():
        client = Client()
        client.force_login(person)
        sessions[name] = client.session.session_key
    output = Path(os.environ.get("PERSONA_USABILITY_ARTIFACTS", tmp_path / "persona-usability")).resolve()
    output.mkdir(parents=True, exist_ok=True)
    payload = {
        "base": live_server.url,
        "sessions": sessions,
        "artifacts": str(output),
        "publication": reverse("management:publication-detail", args=[publication.pk]),
        "publicService": snapshot.get_absolute_url(),
        "source": reverse("management:service-detail", args=[source.pk]),
        "editSource": reverse("management:service-edit", args=[source.pk]),
        "custodian": str(custodian.pk),
        "execute": reverse("compliance:assessment-execute", args=[case.draft.pk]),
        "assessment": reverse("compliance:assessment-detail", args=[case.draft.pk]),
        "returnAssessment": reverse("compliance:assessment-review", args=[case.draft.pk, "return"]),
        "approveAssessment": reverse("compliance:assessment-review", args=[case.draft.pk, "approve"]),
        "risk": str(case.first.pk),
        "tasks": reverse("management:task-list"),
        "projectCode": project.code,
        "contractSearch": contract.number,
        "contract": reverse("management:contract-detail", args=[contract.pk]),
        "contracts": reverse("management:contract-list"),
        "scope": str(unit.pk),
        "help": reverse("management:help"),
        "dashboard": reverse("compliance:dashboard"),
        "decisions": reverse("compliance:awaiting-decision-list"),
    }

    def run(phase):
        result = subprocess.run(
            ["node", "tests/acceptance/persona-usability.browser.cjs"],
            input=json.dumps({**payload, "phase": phase}),
            capture_output=True,
            text=True,
            timeout=240,
        )
        assert result.returncode == 0, result.stdout + result.stderr

    run("journeys")
    handoff = PublicationCorrectionRequest.objects.get(publication=publication)
    assert handoff.state == "CLOSED"
    assert list(
        Task.objects.filter(source_type=handoff._meta.label_lower).values_list("status", flat=True)
    ) == ["DONE", "DONE"]
    source.refresh_from_db()
    assert source.service_hours == "Segunda a sexta, 8h às 18h"
    case.draft.refresh_from_db()
    assert case.draft.state == "APPROVED"
    publication.refresh_from_db()
    assert publication.state == "DRAFT" and publication.draft_payload["service_hours"] == source.service_hours
    snapshot.refresh_from_db()
    assert snapshot.payload["service_hours"] == "Segunda a sexta, 9h às 17h"
    export = ExportRequest.objects.get(requested_by=finance)
    job = BackgroundJob.objects.get(job_type="export.generate", payload__export_id=str(export.pk))
    # Isolate the export in the real durable queue from unrelated fixture notifications.
    BackgroundJob.objects.exclude(pk=job.pk).filter(status="PENDING").update(
        run_at=timezone.now() + timezone.timedelta(days=1)
    )
    with patch("core.management.commands.runworker.schedule_periodic_jobs"):
        call_command("runworker", once=True)
    export.refresh_from_db()
    job.refresh_from_db()
    assert export.status == "READY" and job.status == "SUCCEEDED"
    rows = list(csv.reader(io.StringIO(bytes(export.content).decode("utf-8-sig")), delimiter=";"))
    assert len(rows) == 2 and rows[1][0] == contract.display_number
    assert export.parameters["result_summary"]["count"] == 1
    payload["export"] = reverse("management:export-detail", args=[export.pk])
    run("export")
    (output / "persisted-results.json").write_text(
        json.dumps(
            {
                "editorial": handoff.state,
                "assessment": case.draft.state,
                "publication": publication.state,
                "public_snapshot_preserved": True,
                "job": job.status,
                "export": export.status,
                "csv_rows": len(rows) - 1,
            },
            indent=2,
        )
    )
