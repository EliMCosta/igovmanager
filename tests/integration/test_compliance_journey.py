"""Journey contracts and comparable local performance measurements."""

import json
import os
from pathlib import Path
from statistics import median
from time import perf_counter

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from tests.support import compliance as compliance_cases
from tests.support.compliance_campaigns import running_campaign

catalog_factory = compliance_cases.catalog_factory
pytestmark = pytest.mark.django_db


def test_journey_api_keeps_running_work_beside_draft(client, catalog_factory, user_factory, unit):
    from compliance.services.programs import create_next_baseline

    manager, campaign, _ = running_campaign(catalog_factory, user_factory, unit)
    draft, _ = create_next_baseline(campaign.program, campaign.baseline.release, manager)
    client.force_login(manager)
    response = client.get(f"/api/v1/compliance/programs/{campaign.program_id}/journey/")
    assert response.status_code == 200
    data = response.json()
    assert data["preparation"]["baseline"] == str(draft.pk)
    assert data["operation"]["campaign_count"] == 1
    assert data["operation"]["controls"][0]["reason"] == "busy"
    assert not data["operation"]["can_assess"]
    assert data["actions"][0]["code"] == "prepare"


def test_identical_procedure_reuse_preserves_original_approval(catalog_factory, user_factory, unit):
    from compliance.models import ProcedureReuse
    from compliance.services.procedures import approved_procedure
    from compliance.services.programs import create_next_baseline

    manager, campaign, _ = running_campaign(catalog_factory, user_factory, unit)
    original = campaign.baseline.controls.get().tests.get()
    original_approval = original.approved_revision
    draft, warnings = create_next_baseline(campaign.program, campaign.baseline.release, manager)
    copied = draft.controls.get().tests.get()
    assert not warnings
    assert approved_procedure(copied).pk == original_approval.pk
    assert copied.revisions.count() == 0
    reuse = ProcedureReuse.objects.get(test=copied)
    assert reuse.source_revision_id == original_approval.pk
    assert reuse.adopted_by == manager
    original_approval.refresh_from_db()
    assert original_approval.test_id == original.pk
    item = copied.program_control
    item.implementation_guidance = "A different application context"
    item.save()
    copied.refresh_from_db()
    assert approved_procedure(copied) is None


def test_followup_requires_risk_decision_and_verification(client, catalog_factory, user_factory, unit):
    from django.template.loader import render_to_string

    from compliance.models import ComplianceFinding, ComplianceReport, FindingDisposition
    from compliance.services.dashboard import pending_finding_followups, with_finding_status
    from compliance.services.followup import finding_followup
    from compliance.services.reports import _csv_content, build_report_snapshot
    from tests.support.compliance_campaigns import later_assessment as _later_assessment
    from tests.support.risk_governance import create_risk

    manager, campaign, first = running_campaign(catalog_factory, user_factory, unit)
    finding = ComplianceFinding.objects.create(
        program=campaign.program, assessment=first, title="Gap", owner=manager, severity="HIGH"
    )
    query = ComplianceFinding.objects.filter(pk=finding.pk)
    assert pending_finding_followups(query).exists()
    assert with_finding_status(query).get().finding_status == "OPEN"
    _later_assessment(manager, first, "CONFORMS", finding=finding)
    assert finding_followup(finding)["verification"] == "verified"
    assert pending_finding_followups(query).exists()
    report = ComplianceReport(program=campaign.program, format="CSV", requested_by=manager)
    before = build_report_snapshot(report)
    assert before["findings"][0]["followup"]["pending"]
    finding.risks.add(create_risk(unit, manager))
    FindingDisposition.objects.create(
        finding=finding, decision="KEEP", rationale="Existing control is adequate"
    )
    assert not finding_followup(finding)["pending"]
    assert not pending_finding_followups(query).exists()
    assert with_finding_status(query).get().finding_status == "CLOSED"
    snapshot = build_report_snapshot(report)
    client.force_login(manager)
    api = client.get(f"/api/v1/management/compliance/findings/{finding.pk}/").json()
    detail = client.get(reverse("compliance:finding-detail", args=[finding.pk]))
    assert api["followup"] == snapshot["findings"][0]["followup"] == detail.context["followup"]
    assert before["findings"][0]["followup"]["pending"]  # Previously captured report stays unchanged.
    assert ";verified;decided" in _csv_content(snapshot).decode("utf-8-sig")
    assert "Correction verified" in render_to_string(
        "exports/compliance_report_pdf.html", {"snapshot": snapshot}
    )


@pytest.mark.parametrize(
    "field,value",
    [
        ("local_title", "Changed title"),
        ("implementation_guidance", "Changed instructions"),
        ("target_maturity", 5),
        ("cadence", "MONTHLY"),
        ("classification", "MCR"),
        ("owner_id", None),
        ("execution_mode", "CENTRAL"),
    ],
)
def test_reuse_rejects_each_changed_control_context(catalog_factory, user_factory, unit, field, value):
    from compliance.models import ProgramControl
    from compliance.services.procedures import approved_procedure
    from compliance.services.programs import create_next_baseline

    manager, campaign, _ = running_campaign(catalog_factory, user_factory, unit)
    draft, _ = create_next_baseline(campaign.program, campaign.baseline.release, manager)
    test = draft.controls.get().tests.get()
    assert approved_procedure(test)
    ProgramControl.objects.filter(pk=test.program_control_id).update(**{field: value})
    test.refresh_from_db()
    assert approved_procedure(test) is None


def test_legacy_approval_remains_usable_but_cannot_be_reused(catalog_factory, user_factory, unit):
    from compliance.models import ControlTestRevision
    from compliance.services.procedures import approved_procedure
    from compliance.services.programs import create_next_baseline

    manager, campaign, _ = running_campaign(catalog_factory, user_factory, unit)
    test = campaign.baseline.controls.get().tests.get()
    ControlTestRevision.objects.filter(pk=test.approved_revision_id).update(approval_context={})
    test.refresh_from_db()
    assert approved_procedure(test)
    draft, warnings = create_next_baseline(campaign.program, campaign.baseline.release, manager)
    assert warnings
    assert not draft.controls.get().tests.get().approved_revision_id


def test_verification_work_is_idempotent_and_closes_only_after_retest(catalog_factory, user_factory, unit):
    from django.utils import timezone

    from compliance.models import ComplianceFinding, FindingDisposition
    from compliance.services.followup import reconcile_verification_tasks
    from tests.support.compliance_campaigns import later_assessment as _later_assessment
    from tests.support.risk_governance import create_risk
    from work.models import Task

    manager, campaign, first = running_campaign(catalog_factory, user_factory, unit)
    finding = ComplianceFinding.objects.create(
        program=campaign.program, assessment=first, title="Gap", owner=manager
    )
    finding.risks.add(create_risk(unit, manager))
    FindingDisposition.objects.create(finding=finding, decision="KEEP", rationale="Retest existing control")
    from core.models import Role

    reviewer = user_factory(role=Role.COMPLIANCE_MANAGER)
    reconcile_verification_tasks()
    reconcile_verification_tasks()
    tasks = Task.objects.filter(source_object_id=str(finding.pk), source_key__endswith=":verify-correction")
    assert tasks.count() == 1
    assert tasks.get().kind == "FOLLOW_UP"
    assert tasks.get().status == "TODO"
    from core.models import Notification

    notices = Notification.objects.filter(
        dedup_key__startswith=f"compliance-verification-work:{tasks.get().pk}:"
    )
    # The finding owner answers for the correction; only an independent reviewer is asked to confirm it.
    assert notices.filter(recipient=reviewer).count() == 1
    assert not notices.filter(recipient=manager).exists()
    assert notices.count() == notices.values("recipient_id").distinct().count()
    second = _later_assessment(manager, first, "CONFORMS", finding=finding)
    from compliance.models import ControlAssessment
    from compliance.services.followup import finding_followup

    ControlAssessment.objects.filter(pk=second.pk).update(state="IN_PROGRESS", approved_at=None)
    reconcile_verification_tasks()
    assert tasks.get().status == "DONE"
    assert finding_followup(finding)["verification_work"] == "in_progress"
    assert finding_followup(finding)["pending"]
    # A running reassessment for one control must not hide another control still needing work.
    from compliance.models import SCFControl
    from compliance.services.journey import finding_guidance

    other = SCFControl.objects.create(
        release=first.program_control.control.release,
        domain=first.program_control.control.domain,
        code="GOV-02",
        title="Second related control",
        weight=5,
    )
    finding.related_controls.add(other)
    reconcile_verification_tasks()
    assert tasks.get().status == "TODO"
    assert finding_followup(finding)["verification_work"] == "idle"
    assert finding_guidance(finding, reviewer)["can_act"]
    finding.related_controls.remove(other)
    ControlAssessment.objects.filter(pk=second.pk).update(state="APPROVED", approved_at=timezone.now())

    reconcile_verification_tasks()
    assert tasks.get().status == "DONE"


def test_journey_api_is_scoped_and_readonly_for_auditor(client, catalog_factory, user_factory, unit):
    from core.models import Role

    _, campaign, _ = running_campaign(catalog_factory, user_factory, unit)
    url = f"/api/v1/compliance/programs/{campaign.program_id}/journey/"
    client.force_login(user_factory(role=Role.AUDITOR))
    response = client.get(url)
    assert response.status_code == 200
    assert response.json()["actions"] == []
    client.force_login(user_factory(role=None))
    assert client.get(url).status_code in {403, 404}


def test_journey_measurement(client, catalog_factory, user_factory, unit):
    manager, campaign, assessment = running_campaign(catalog_factory, user_factory, unit)
    from compliance.models import ComplianceFinding

    finding = ComplianceFinding.objects.create(
        program=campaign.program, assessment=assessment, owner=manager, title="Measured finding"
    )
    client.force_login(manager)
    measurements = {}
    for name, url in {
        "program": reverse("compliance:program-detail", args=[campaign.program_id]),
        "dashboard": reverse("compliance:dashboard"),
        "assessment": reverse("compliance:assessment-detail", args=[assessment.pk]),
        "baseline": reverse("compliance:baseline-detail", args=[campaign.baseline_id]),
        "procedures": reverse("compliance:baseline-procedures", args=[campaign.baseline_id]),
        "finding": reverse("compliance:finding-detail", args=[finding.pk]),
        "campaign_form": reverse("compliance:campaign-create", args=[campaign.program_id]),
    }.items():
        assert client.get(url).status_code == 200
        durations, counts = [], []
        for _ in range(10):
            with CaptureQueriesContext(connection) as queries:
                start = perf_counter()
                response = client.get(url)
                durations.append((perf_counter() - start) * 1000)
            assert response.status_code == 200
            counts.append(len(queries))
        measurements[name] = {"median_ms": round(median(durations), 2), "queries": median(counts)}
    if destination := os.environ.get("COMPLIANCE_MEASUREMENT"):
        Path(destination).write_text(json.dumps(measurements, indent=2) + "\n")


@pytest.mark.parametrize(
    "component", ["content", "executor", "rasci", "sources", "resource", "program", "release", "control"]
)
def test_reuse_rechecks_identity_and_related_context(catalog_factory, user_factory, unit, component):
    from compliance.models import ComplianceProgram, ControlResponsibility
    from compliance.services.procedures import approved_procedure
    from compliance.services.programs import create_next_baseline
    from governance.models import Service, ServiceType

    manager, campaign, _ = running_campaign(catalog_factory, user_factory, unit)
    draft, _ = create_next_baseline(campaign.program, campaign.baseline.release, manager)
    test = draft.controls.get().tests.get()
    item = test.program_control
    assert approved_procedure(test)
    if component == "content":
        test.procedure = "Changed sampling instructions"
        test.save()
    elif component == "executor":
        test.default_executor = manager if test.default_executor_id != manager.pk else user_factory()
        test.save()
    elif component == "rasci":
        ControlResponsibility.objects.create(program_control=item, user=user_factory(), responsibility="C")
    elif component == "sources":
        item.origins = [*item.origins, {"type": "direct", "justification": "New source"}]
        item.save()
    elif component == "resource":
        item.services.add(
            Service.objects.create(name="Resource", service_type=ServiceType.TECHNICAL, unit=unit)
        )
    elif component == "program":
        other = ComplianceProgram.objects.create(code="OTHER", name="Other", unit=unit)
        other_baseline = type(draft).objects.create(
            program=other, release=draft.release, revision=1, created_by=manager
        )
        item.baseline = other_baseline
        item.save()
    elif component == "release":
        release, _, _ = catalog_factory(version="other")
        draft.release = release
        draft.save()
    else:
        _, control, _ = catalog_factory(version="other")
        # A changed SCF identity must fail closed even before configuration validation.
        type(item).objects.filter(pk=item.pk).update(control=control)
    test.refresh_from_db()
    assert approved_procedure(test) is None


def test_reuse_history_is_immutable(catalog_factory, user_factory, unit):
    from django.core.exceptions import ValidationError

    from compliance.models import ProcedureReuse
    from compliance.services.programs import create_next_baseline

    manager, campaign, _ = running_campaign(catalog_factory, user_factory, unit)
    create_next_baseline(campaign.program, campaign.baseline.release, manager)
    record = ProcedureReuse.objects.get()
    with pytest.raises(ValidationError):
        record.save()
    with pytest.raises(ValidationError):
        ProcedureReuse.objects.filter(pk=record.pk).update(context={})
    with pytest.raises(ValidationError):
        ProcedureReuse.objects.filter(pk=record.pk).delete()


@pytest.mark.postgres
@pytest.mark.django_db(transaction=True)
def test_reuse_waits_for_context_change_and_rejects_stale_source(catalog_factory, user_factory, unit):
    from concurrent.futures import ThreadPoolExecutor
    from queue import Queue

    from django.db import close_old_connections, transaction

    from compliance.services.procedures import approved_procedure, reuse_procedure
    from compliance.services.programs import create_next_baseline
    from tests.support.lock_order import wait_for_database_lock

    manager, campaign, _ = running_campaign(catalog_factory, user_factory, unit)
    original = campaign.baseline.controls.get().tests.get()
    draft, _ = create_next_baseline(campaign.program, campaign.baseline.release, manager)
    target = draft.controls.get().tests.get()
    backend_pid = Queue()

    def reuse_after_edit():
        close_old_connections()
        try:
            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_backend_pid()")
                backend_pid.put(cursor.fetchone()[0])
            return reuse_procedure(target, original, manager)
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=1) as pool:
        with transaction.atomic():
            item = target.program_control
            item.implementation_guidance = "Changed concurrently"
            item.save()
            future = pool.submit(reuse_after_edit)
            wait_for_database_lock(backend_pid.get(timeout=15), future)
        assert future.result(timeout=30) is False
    target.refresh_from_db()
    assert approved_procedure(target) is None
    assert target.reuses.count() == 1


def test_journey_rest_mcp_and_openapi_agree(client, catalog_factory, user_factory, unit):
    from drf_spectacular.generators import SchemaGenerator

    from tests.support.access_tokens import mcp_key, tool_request

    manager, campaign, _ = running_campaign(catalog_factory, user_factory, unit)
    client.force_login(manager)
    path = f"management/compliance/programs/{campaign.program_id}/journey/"
    rest = client.get(f"/api/v1/{path}")
    assert rest.status_code == 200
    _, raw = mcp_key(manager)
    status, payload = tool_request(client, raw, "GET", path)
    assert status == 200
    assert payload == rest.json()
    from compliance.journey_serializers import ProgramJourneySerializer

    contract = ProgramJourneySerializer(data=payload)
    assert contract.is_valid(), contract.errors
    schema = SchemaGenerator().get_schema(request=None, public=True)
    assert "/api/v1/management/compliance/programs/{id}/journey/" in schema["paths"]
    schemas = schema["components"]["schemas"]
    assert {"preparation", "operation", "actions"} <= schemas["ProgramJourney"]["properties"].keys()
    assert "deadline" in schemas["NextAction"]["properties"]
    assert {"verification", "risks", "response", "pending"} <= schemas["FindingFollowup"]["properties"].keys()


def test_campaign_preview_is_readonly_and_preserves_selection(client, catalog_factory, user_factory, unit):
    from django.utils import timezone

    from compliance.models import AssessmentCampaign

    manager, campaign, assessment = running_campaign(catalog_factory, user_factory, unit)
    client.force_login(manager)
    count = AssessmentCampaign.objects.count()
    response = client.post(
        reverse("compliance:campaign-create", args=[campaign.program_id]),
        {
            "intent": "preview",
            "name": "Preview only",
            "starts_on": timezone.localdate(),
            "due_date": campaign.due_date,
            "controls": [assessment.program_control_id],
        },
    )
    assert response.status_code == 200
    assert AssessmentCampaign.objects.count() == count
    row = response.context["campaign_preview"][0]
    assert row["selected"]
    assert row["reason"] == "busy"
    assert response.context["form"]["name"].value() == "Preview only"


def test_assessment_guidance_only_invites_the_designated_independent_reviewer(
    catalog_factory, user_factory, unit
):
    from compliance.services.journey import action_payload, assessment_guidance
    from core.models import Role

    manager, _, assessment = running_campaign(catalog_factory, user_factory, unit)
    reviewer = user_factory(role=Role.COMPLIANCE_MANAGER)
    other = user_factory(role=Role.COMPLIANCE_MANAGER)
    assessment.state = "SUBMITTED"
    assessment.submitted_by = manager
    assessment.reviewer = reviewer
    assessment.save()
    assert assessment_guidance(assessment, reviewer)["can_act"]
    assert (
        action_payload(assessment_guidance(assessment, reviewer))["deadline"]
        == assessment.due_date.isoformat()
    )
    assert not assessment_guidance(assessment, other)["can_act"]
    assert not assessment_guidance(assessment, manager)["can_act"]


@pytest.mark.postgres
@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("first", ["manual", "recurrence"])
def test_campaign_and_recurrence_serialize_without_duplicate_work(catalog_factory, user_factory, unit, first):
    from concurrent.futures import ThreadPoolExecutor
    from queue import Queue

    from django.core.exceptions import ValidationError
    from django.db import close_old_connections, transaction
    from django.utils import timezone

    from compliance.models import CLOSED_ASSESSMENT_STATES, ControlAssessment
    from compliance.services.workflow import cancel_campaign, schedule_compliance_work, start_campaign
    from tests.support.lock_order import wait_for_database_lock

    manager, campaign, assessment = running_campaign(catalog_factory, user_factory, unit)
    cancel_campaign(campaign, manager, reason="Prepare race test")
    item = assessment.program_control
    item.next_due = timezone.localdate()
    item.save()
    backend_pid = Queue()

    def run(kind):
        if kind == "recurrence":
            schedule_compliance_work()
            return "scheduled"
        try:
            start_campaign(
                program=campaign.program,
                name="Manual",
                starts_on=timezone.localdate(),
                due_date=campaign.due_date,
                actor=manager,
            )
            return "started"
        except ValidationError as exc:
            assert "already open" in str(exc)
            return "busy"

    def second():
        close_old_connections()
        try:
            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_backend_pid()")
                backend_pid.put(cursor.fetchone()[0])
            return run("recurrence" if first == "manual" else "manual")
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=1) as pool:
        with transaction.atomic():
            run(first)
            future = pool.submit(second)
            wait_for_database_lock(backend_pid.get(timeout=15), future)
        assert future.result(timeout=30) == ("scheduled" if first == "manual" else "busy")
    assert (
        ControlAssessment.objects.filter(campaign__program=campaign.program, campaign__status="ACTIVE")
        .exclude(state__in=CLOSED_ASSESSMENT_STATES)
        .count()
        == 1
    )


@pytest.mark.parametrize(
    "relation", ["services", "processes", "contracts", "products", "applications", "configuration_items"]
)
def test_every_resource_link_invalidates_reuse(catalog_factory, user_factory, unit, relation):
    from django.utils import timezone

    from compliance.services.procedures import approved_procedure
    from compliance.services.programs import create_next_baseline
    from governance.models import ReferenceValue, ReferenceValueKind, Supplier

    manager, campaign, _ = running_campaign(catalog_factory, user_factory, unit)
    draft, _ = create_next_baseline(campaign.program, campaign.baseline.release, manager)
    test = draft.controls.get().tests.get()
    links = getattr(test.program_control, relation)
    values = {"unit": unit}
    if relation == "contracts":
        values.update(
            object="Contract scope",
            supplier=Supplier.objects.create(
                legal_name="Context supplier", tax_id="11222333000181", tax_country="BR"
            ),
        )
    else:
        values.update(name="Linked resource", owner=manager)
        if relation == "services":
            values["service_type"] = "TECHNICAL"
        if relation == "processes":
            values["next_review"] = timezone.localdate()
            values["category"] = ReferenceValue.objects.create(
                kind=ReferenceValueKind.PROCESS_CATEGORY, code="CTX", label="Context"
            )
    resource = links.model.objects.create(**values)
    assert approved_procedure(test)
    links.add(resource)
    test.refresh_from_db()
    assert approved_procedure(test) is None


def test_operational_dates_do_not_invalidate_reuse(catalog_factory, user_factory, unit):
    from datetime import timedelta

    from django.utils import timezone

    from compliance.services.procedures import approved_procedure
    from compliance.services.programs import create_next_baseline

    manager, campaign, _ = running_campaign(catalog_factory, user_factory, unit)
    draft, _ = create_next_baseline(campaign.program, campaign.baseline.release, manager)
    test = draft.controls.get().tests.get()
    item = test.program_control
    item.next_due = timezone.localdate() + timedelta(days=14)
    item.save()
    test.refresh_from_db()
    assert approved_procedure(test)


def test_existing_action_decision_revalidates_cancellation(catalog_factory, user_factory, unit):
    from django.core.exceptions import ValidationError

    from compliance.models import ComplianceFinding, FindingAction, FindingDisposition
    from compliance.services.dispositions import decide_disposition

    manager, campaign, first = running_campaign(catalog_factory, user_factory, unit)
    finding = ComplianceFinding.objects.create(
        program=campaign.program, assessment=first, title="Gap", owner=manager
    )
    action = FindingAction.objects.create(
        finding=finding, title="Existing action", owner=manager, due_date=campaign.due_date
    )
    # The form saw the open action, but cancellation won before confirmation.
    FindingAction.objects.filter(pk=action.pk).update(status="CANCELLED")
    with pytest.raises(ValidationError, match="cancelled"):
        decide_disposition(finding, manager, decision="CORRECT", rationale="Existing action", action=action)
    assert not FindingDisposition.objects.filter(finding=finding).exists()
