"""Regression tests for Governance & Compliance backend polish."""

from __future__ import annotations

import uuid
from datetime import date, timedelta
from decimal import Decimal

import pytest
from django.contrib.messages import get_messages
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import transaction
from django.forms import modelform_factory
from django.urls import reverse
from django.utils import timezone

from compliance.models import (
    BaselineDirectControl,
    BaselineRevision,
    BaselineState,
    ComplianceProgram,
    ControlTest,
    ControlTestRevision,
    ExternalAuditEngagement,
    ExternalAuditReport,
)
from compliance.services import procedures
from compliance.services.findings import create_external_audit_report, create_external_finding
from compliance.services.programs import (
    add_normative_requirement,
    rebuild_baseline_controls,
)
from core.models import Role, RoleAssignment
from governance import models as m
from governance.acquisition_models import (
    AcquisitionCatalog,
    AcquisitionItem,
    LimitState,
)
from governance.grc_models import GRCReport, RiskManagementProgram
from governance.release_models import Release
from governance.services import acquisitions as acq_service
from governance.services.guiding_documents import approve_revision, submit_revision
from tests.support import compliance as compliance_cases
from tests.support import planning_workspace as planning_cases
from tests.support.acquisitions import publish_rows, row
from tests.support.compliance import configured_baseline as configured_baseline
from tests.support.compliance import evidence_file
from tests.support.grc_governance import _draft_revision
from tests.support.pdca import approve as pdca_approve
from tests.support.pdca import commitment_case
from tests.support.planning_value import investment, procurement
from tests.support.procedure_helpers import prepare_procedures as prepare_procedures
from tests.support.risk_governance import create_risk

catalog_factory = compliance_cases.catalog_factory
planning_case = planning_cases.planning_case
pytestmark = pytest.mark.django_db


def test_contract_instrument_partial_model_form_clean():
    """Partial ModelForms on ContractInstrument must not trigger sequence validation on empty type."""
    form_class = modelform_factory(m.ContractInstrument, fields=["value"])
    form = form_class(data={"value": "1500.00"})
    assert form.is_valid(), form.errors

    invalid_addendum = m.ContractInstrument(
        instrument_type=m.InstrumentType.ADDENDUM,
        sequence=0,
    )
    with pytest.raises(ValidationError) as exc:
        invalid_addendum.clean()
    assert "sequence" in exc.value.message_dict


def test_compliance_baseline_reverse_m2m_protection(user_factory, unit, catalog_factory):
    """Reverse M2M mutations on active baselines raise ValidationError instead of AttributeError."""
    manager = user_factory(role=Role.GOVERNANCE_MANAGER)
    RoleAssignment.objects.create(user=manager, role=Role.COMPLIANCE_MANAGER, unit=None)
    reviewer = user_factory(role=Role.GOVERNANCE_MANAGER)
    RoleAssignment.objects.create(user=reviewer, role=Role.COMPLIANCE_MANAGER, unit=None)

    release, control, *_ = catalog_factory()
    program = ComplianceProgram.objects.create(code="REV-M2M", name="Reverse M2M program")
    baseline = BaselineRevision.objects.create(
        program=program, release=release, revision=1, created_by=manager
    )
    BaselineDirectControl.objects.create(baseline=baseline, control=control, rationale="Direct scope")
    document = m.GuidingDocument.objects.create(code="GD-REV", kind="LAW", owner=manager)
    doc_rev = _draft_revision(document, release, control, manager, title="Law req")
    submit_revision(doc_rev, manager, reviewer)
    approve_revision(doc_rev, reviewer)
    doc_rev.refresh_from_db()
    req_snapshot = add_normative_requirement(baseline, doc_rev, classification="MCR")
    rebuild_baseline_controls(baseline)
    pc = baseline.controls.get(control=control)

    service = m.Service.objects.create(
        name="Reverse M2M Service",
        service_type="BUSINESS",
        description="Reverse M2M Service description",
        unit=unit,
        owner=manager,
    )
    pc.services.add(service)

    # While baseline is DRAFT, reverse M2M remove/add works cleanly.
    service.compliance_controls.remove(pc)
    pc.services.add(service)

    BaselineRevision.objects.filter(pk=baseline.pk).update(state=BaselineState.ACTIVE)
    baseline.refresh_from_db()
    assert baseline.state == BaselineState.ACTIVE

    # Once ACTIVE, reverse M2M operations raise ValidationError (never AttributeError).
    with pytest.raises(ValidationError), transaction.atomic():
        service.compliance_controls.remove(pc)
    with pytest.raises(ValidationError), transaction.atomic():
        service.compliance_controls.clear()
    with pytest.raises(ValidationError), transaction.atomic():
        control.baseline_requirement_snapshots.remove(req_snapshot)
    with pytest.raises(ValidationError), transaction.atomic():
        control.baseline_requirement_snapshots.clear()


def test_guiding_document_revision_reverse_m2m_protection(user_factory, catalog_factory):
    """Reverse M2M changes on GuidingDocumentRevision.controls enforce state without DoesNotExist."""
    manager = user_factory(role=Role.GOVERNANCE_MANAGER)
    reviewer = user_factory(role=Role.GOVERNANCE_MANAGER)
    release, control, *_ = catalog_factory()
    document = m.GuidingDocument.objects.create(code="GD-M2M", kind="LAW", owner=manager)
    revision = _draft_revision(document, release, control, manager, title="Draft rev")

    # Draft revision allows reverse removal & re-addition.
    control.guiding_document_revisions.remove(revision)
    assert not revision.controls.filter(pk=control.pk).exists()
    control.guiding_document_revisions.add(revision)

    submit_revision(revision, manager, reviewer)
    approve_revision(revision, reviewer)

    with pytest.raises(ValidationError), transaction.atomic():
        control.guiding_document_revisions.remove(revision)
    with pytest.raises(ValidationError), transaction.atomic():
        control.guiding_document_revisions.clear()


def test_release_reverse_m2m_clear_only_checks_related_releases(user_factory, unit):
    """Clearing reverse M2M on an unrelated risk is not blocked by another approved Release."""
    manager = user_factory(role=Role.GOVERNANCE_MANAGER)
    m.ReferenceValue.objects.get_or_create(
        kind=m.ReferenceValueKind.RISK_CATEGORY,
        code="CONTINUITY",
        defaults={"label": "Continuity", "sort_order": 1},
    )
    linked_risk = create_risk(code="RSK-REL-1", owner=manager, unit=unit)
    unrelated_risk = create_risk(code="RSK-REL-2", owner=manager, unit=unit)

    approved_release = Release.objects.create(
        unit=unit,
        code="REL-LOCKED",
        title="Locked release",
        owner=manager,
        justification="Release linked to linked_risk",
        acceptance_criteria="Verified",
        communication="Notified",
        deployment_plan="Deploy step",
        rollback_plan="Rollback step",
    )
    approved_release.risks.add(linked_risk)
    Release.objects.filter(pk=approved_release.pk).update(state="APPROVED")

    # Unrelated risk can clear its (empty or draft-only) release links without error.
    unrelated_risk.release_set.clear()

    # Risk linked to the APPROVED release is still protected on both remove and clear.
    with pytest.raises(ValidationError), transaction.atomic():
        linked_risk.release_set.remove(approved_release)
    with pytest.raises(ValidationError), transaction.atomic():
        linked_risk.release_set.clear()


def test_grc_report_edit_malformed_profile_correspondence_errors_and_download_headers(client, user_factory, unit):
    """GRC report views handle malformed profile UUID, plain-text errors, missing file 404, and headers."""
    manager = user_factory(role=Role.GOVERNANCE_MANAGER)
    client.force_login(manager)

    # 1. Malformed ?profile= UUID returns 404 instead of 500.
    resp = client.get(reverse("management:grc-report-create"), {"profile": "not-a-uuid"})
    assert resp.status_code == 404

    today = timezone.localdate()
    report = GRCReport.objects.create(
        kind="RISKS",
        cadence="QUARTERLY",
        period_start=today - timedelta(days=90),
        period_end=today - timedelta(days=1),
        as_of=today,
        due_date=today + timedelta(days=15),
        recipients="Committee",
        columns=["code", "title"],
        created_by=manager,
        state="VALIDATED",
        generation_state="READY",
    )

    # 2. Invalid correspondence POST flashes clean text (no raw HTML <ul class="errorlist">).
    action_resp = client.post(
        reverse("management:grc-report-action", kwargs={"pk": report.pk, "action": "correspondence"}),
        data={},
    )
    assert action_resp.status_code == 302
    flashed = [str(msg) for msg in get_messages(action_resp.wsgi_request)]
    assert flashed
    assert all("<ul" not in msg and "<li" not in msg for msg in flashed)

    # 3. Missing generated file on READY/VALIDATED report returns 404 instead of ValueError 500.
    missing_dl = client.get(
        reverse("management:grc-report-download", kwargs={"pk": report.pk, "format": "PDF"})
    )
    assert missing_dl.status_code == 404

    # 4. Present generated file returns nosniff + private, no-store headers.
    report.pdf_file.save("report.pdf", SimpleUploadedFile("report.pdf", b"%PDF-1.4\n%%EOF\n"), save=False)
    GRCReport.objects.filter(pk=report.pk).update(pdf_file=report.pdf_file.name)
    ok_dl = client.get(
        reverse("management:grc-report-download", kwargs={"pk": report.pk, "format": "PDF"})
    )
    assert ok_dl.status_code == 200
    assert ok_dl["X-Content-Type-Options"] == "nosniff"
    assert ok_dl["Cache-Control"] == "private, no-store"
    ok_dl.close()


def test_grc_program_include_validates_uuid_and_checks_visibility_before_central_manager(
    client, user_factory, unit
):
    """RiskProgramViewSet.include validates risk UUID (400), hides foreign/unknown risks (404), and denies non-central managers on visible risks (403)."""
    unit_manager = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    program, _ = RiskManagementProgram.objects.get_or_create(
        code="PROG-INC",
        defaults={"name": "Institutional Program"},
    )
    m.ReferenceValue.objects.get_or_create(
        kind=m.ReferenceValueKind.RISK_CATEGORY,
        code="CONTINUITY",
        defaults={"label": "Continuity", "sort_order": 1},
    )
    own_risk = create_risk(code="RSK-PROG-OWN", owner=unit_manager, unit=unit)
    client.force_login(unit_manager)
    # Missing/null risk payload validates cleanly with 400 (run_validation).
    bad_resp = client.post(
        f"/api/v1/management/risks/program/{program.pk}/include/",
        data={},
        content_type="application/json",
    )
    assert bad_resp.status_code == 400
    # Non-visible/nonexistent risk returns 404 (no cross-unit oracle, G18B).
    unknown_resp = client.post(
        f"/api/v1/management/risks/program/{program.pk}/include/",
        data={"risk": str(uuid.uuid4())},
        content_type="application/json",
    )
    assert unknown_resp.status_code == 404
    # Own visible risk is denied with 403 for non-central managers.
    own_resp = client.post(
        f"/api/v1/management/risks/program/{program.pk}/include/",
        data={"risk": str(own_risk.pk)},
        content_type="application/json",
    )
    assert own_resp.status_code == 403


def test_pdca_copy_controls_distinct_and_review_immutability(client, planning_case, catalog_factory):
    """copy_controls renders cleanly and reviews cannot change action or period."""
    manager, approver, revision, action_a, baseline, _, _ = commitment_case(planning_case, catalog_factory)

    client.force_login(manager)
    copy_url = reverse(
        "management:planning-copy-controls",
        kwargs={"pk": revision.pk, "baseline_pk": baseline.pk},
    )
    resp = client.get(copy_url)
    assert resp.status_code == 200

    # Approve plan revision to get monitoring periods and test review immutability.
    pdca_approve(revision, manager, approver)
    periods = list(revision.monitoring_periods.order_by("period_start"))
    period_1 = periods[0]
    review = m.PlanningManagementReview.objects.create(
        period=period_1,
        action=action_a,
        analysis="Initial analysis",
        has_deviation=False,
        updated_by=manager,
    )

    # Model clean rejects switching period on an existing review.
    period_2 = (
        periods[1]
        if len(periods) > 1
        else m.PlanningMonitoringPeriod.objects.create(
            plan_revision=revision,
            period_start=period_1.period_end + timedelta(days=1),
            period_end=period_1.period_end + timedelta(days=90),
            due_date=period_1.period_end + timedelta(days=100),
            state="OPEN",
        )
    )
    review.period = period_2
    with pytest.raises(ValidationError, match="change action or period"):
        review.clean()
    review.refresh_from_db()

    # Edit view disables the action field when editing an existing review.
    edit_url = reverse(
        "management:planning-review-edit",
        kwargs={"pk": revision.pk, "period_pk": period_1.pk, "review_pk": review.pk},
    )
    edit_resp = client.get(edit_url)
    assert edit_resp.status_code == 200
    assert edit_resp.context["form"].fields["action"].disabled is True


def test_guiding_document_malformed_source_and_out_of_scope_revision_action_404(
    client, user_factory, unit, other_unit, catalog_factory
):
    """Malformed ?source= returns 400; out-of-scope user posting revision actions gets 404 without leak."""
    manager_u1 = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    manager_u2 = user_factory(role=Role.GOVERNANCE_MANAGER, unit=other_unit)
    release, control, *_ = catalog_factory()

    # Malformed ?source= UUID returns 400 (BadRequest), not 500.
    client.force_login(manager_u1)
    bad_source = client.get(reverse("management:guiding-document-create"), {"source": "not-a-uuid"})
    assert bad_source.status_code == 400

    # Create a unit-scoped guiding document and draft revision in `unit`.
    doc = m.GuidingDocument.objects.create(code="GD-U1", kind="POLICY", unit=unit, owner=manager_u1)
    rev = _draft_revision(doc, release, control, manager_u1, title="Unit 1 policy")

    # Out-of-scope user from `other_unit` gets 404 (not a 302 leaking doc.pk in Location).
    client.force_login(manager_u2)
    for route in (
        "management:guiding-document-revision-submit",
        "management:guiding-document-revision-return",
        "management:guiding-document-revision-approve",
        "management:guiding-document-revision-discard",
        "management:guiding-document-revision-revoke",
    ):
        resp = client.post(reverse(route, kwargs={"pk": rev.pk}))
        assert resp.status_code == 404, f"{route} returned {resp.status_code}"


def test_compliance_external_report_findings_context_and_download_guards(client, user_factory, unit):
    """ExternalAuditReportViewSet.findings includes next_action; downloads guard missing files & headers."""
    manager = user_factory(role=Role.GOVERNANCE_MANAGER)
    RoleAssignment.objects.create(user=manager, role=Role.COMPLIANCE_MANAGER, unit=None)
    program = ComplianceProgram.objects.create(code="EXT-POL", name="External Audit Polish")
    engagement = ExternalAuditEngagement.objects.create(
        program=program,
        reference="ENG-01",
        title="Annual audit",
        audit_firm="Audit Corp",
        starts_on=date(2026, 1, 10),
        registered_by=manager,
    )
    report = create_external_audit_report(
        engagement=engagement,
        reference="REP-01",
        title="Audit report",
        issued_on=date(2026, 2, 1),
        received_on=date(2026, 2, 2),
        response_due_date=date(2026, 3, 1),
        upload=evidence_file("report.pdf"),
        actor=manager,
    )
    create_external_finding(
        report=report,
        reference="FND-01",
        title="Gap found",
        description="Details",
        recommendation="Fix it",
        severity="HIGH",
        owner=manager,
        actor=manager,
    )

    client.force_login(manager)
    # 1. findings endpoint passes serializer context so next_action is populated (non-empty).
    list_resp = client.get(f"/api/v1/management/compliance/audit-reports/{report.pk}/findings/")
    assert list_resp.status_code == 200
    assert len(list_resp.json()) == 1
    assert list_resp.json()[0]["next_action"]

    # 2. Both API and Web download set nosniff and private, no-store headers.
    api_dl = client.get(f"/api/v1/management/compliance/audit-reports/{report.pk}/download/")
    assert api_dl.status_code == 200
    assert api_dl["X-Content-Type-Options"] == "nosniff"
    assert api_dl["Cache-Control"] == "private, no-store"
    api_dl.close()

    web_dl = client.get(reverse("compliance:external-report-download", kwargs={"pk": report.pk}))
    assert web_dl.status_code == 200
    assert web_dl["X-Content-Type-Options"] == "nosniff"
    assert web_dl["Cache-Control"] == "private, no-store"
    web_dl.close()

    # 3. Missing file returns 404 cleanly on both API and Web instead of crashing.
    ExternalAuditReport.objects.filter(pk=report.pk).update(file="")
    assert client.get(f"/api/v1/management/compliance/audit-reports/{report.pk}/download/").status_code == 404
    assert client.get(reverse("compliance:external-report-download", kwargs={"pk": report.pk})).status_code == 404


def test_compliance_test_revisions_missing_reviewer_and_null_author_review(
    client, user_factory, catalog_factory
):
    """Submitting a procedure revision without reviewer flashes ValidationError; null author reviews cleanly."""
    manager = user_factory(role=Role.GOVERNANCE_MANAGER)
    RoleAssignment.objects.create(user=manager, role=Role.COMPLIANCE_MANAGER, unit=None)
    reviewer = user_factory(role=Role.COMPLIANCE_MANAGER)

    release, control, *_ = catalog_factory()
    program = ComplianceProgram.objects.create(code="PROC-POL", name="Procedure polish")
    baseline = BaselineRevision.objects.create(
        program=program, release=release, revision=1, created_by=manager
    )
    BaselineDirectControl.objects.create(baseline=baseline, control=control, rationale="Scope")
    rebuild_baseline_controls(baseline)
    pc = baseline.controls.get(control=control)
    test = ControlTest.objects.create(
        program_control=pc,
        name="Backup check",
        objective="Verify backups",
        procedure="Inspect logs",
        expected_result="Daily success",
    )
    rev = procedures.draft_revision(
        test,
        manager,
        name="Backup check v2",
        objective="Verify backups",
        procedure="Inspect logs and restore",
        expected_result="Restore passes",
    )

    client.force_login(manager)
    # Submitting without a reviewer parameter flashes ValidationError (not 404).
    resp = client.post(
        reverse("compliance:test-revisions", kwargs={"pk": test.pk}),
        data={"action": "submit", "revision": str(rev.pk)},
    )
    assert resp.status_code == 200
    flashed = [str(msg) for msg in get_messages(resp.wsgi_request)]
    assert flashed

    # Valid submission followed by review when author is null must not crash in notify().
    procedures.submit_revision(rev, manager, reviewer)
    ControlTestRevision.objects.filter(pk=rev.pk).update(author=None)
    rev.refresh_from_db()
    reviewed = procedures.review_revision(rev, reviewer, approve=True, notes="Approved")
    assert reviewed.state == "APPROVED"


def test_acquisition_lot_item_edit_with_hidden_sources_allows_metadata_update(
    client, user_factory, planning_case
):
    """Editing a lot item with hidden sources allows description updates while preserving hidden sources."""
    from core.models import AccessRole, Capability

    manager, *_, action = planning_case
    cat = acq_service.save_catalog(
        manager,
        AcquisitionCatalog(),
        {"identifier": "pol-lots", "name": "Polish Lots", "nature": "GOODS"},
    )
    cat_item = publish_rows(manager, cat, [row()]).acquisitioncatalogitem_set.get()
    planned = acq_service.save_item(
        manager,
        AcquisitionItem(),
        {
            "action": action,
            "original_item": cat_item,
            "reference_date": date(2026, 2, 1),
            "unit": "unit",
            "minimum_state": LimitState.NONE,
            "maximum_state": LimitState.NONE,
        },
    )
    _, assessment, *_ = investment(planning_case)
    proc = procurement(planning_case, assessment)
    lot = proc.lots.get()
    lot_item = acq_service.save_item(
        manager,
        AcquisitionItem(),
        {
            "lot": lot,
            "original_item": cat_item,
            "description": "Initial lot description",
            "reference_date": date(2026, 2, 15),
            "unit": "unit",
            "sources": [(planned, Decimal("2.500000"))],
        },
    )
    m.PlanningAction.objects.filter(pk=action.pk).update(visibility="RESTRICTED")
    restricted_editor = user_factory(role=None)
    role = AccessRole.objects.create(code="ACQ_LOT_POLISH", name="Lot polish editor")
    role.capabilities.set(Capability.objects.all())
    RoleAssignment.objects.create(user=restricted_editor, role=role, unit=proc.demand.unit)

    client.force_login(restricted_editor)
    edit_url = reverse("management:acquisition-item-edit", kwargs={"pk": lot_item.pk})
    get_resp = client.get(edit_url)
    assert get_resp.status_code == 200
    assert get_resp.context["has_hidden_sources"] is True

    # Editing metadata without touching sources succeeds and preserves the hidden source.
    post_ok = client.post(
        edit_url,
        data={
            "description": "Updated lot description",
            "reference_date": "2026-02-20",
            "unit": "unit",
            "minimum_state": LimitState.NONE,
            "amount_state": LimitState.NONE,
        },
    )
    assert post_ok.status_code == 302, post_ok.context["form"].errors
    lot_item.refresh_from_db()
    assert lot_item.description == "Updated lot description"
    assert lot_item.sources.count() == 1


def test_risk_enterprise_chip_indicator_and_planning_malformed_target(
    client, user_factory, unit, planning_case
):
    """Enterprise matrix chip appears, indicator_detail renders cleanly, malformed ?target= doesn't 500."""
    manager = user_factory(role=Role.GOVERNANCE_MANAGER)
    client.force_login(manager)

    # 1. Risk list enterprise matrix filter shows active chip.
    risk_resp = client.get(reverse("management:risk-list"), {"management_scope": "enterprise"})
    assert risk_resp.status_code == 200
    assert "COSO ERM" in str(risk_resp.context["active_filter"])

    # 2. Indicator detail builds improvement_url cleanly with valid owner id.
    svc = m.Service.objects.create(
        name="Operational Service",
        service_type="BUSINESS",
        description="Operational Service description",
        unit=unit,
        owner=manager,
    )
    unit_of_measure, _ = m.ReferenceValue.objects.get_or_create(
        kind=m.ReferenceValueKind.INDICATOR_UNIT,
        code="PERCENT",
        defaults={"label": "%", "sort_order": 1},
    )
    indicator = m.PerformanceIndicator.objects.create(
        code="IND-NO-OWN",
        name="Operational indicator",
        description="Operational uptime",
        unit=unit,
        service=svc,
        owner=manager,
        unit_of_measure=unit_of_measure,
        management_level="OPERATIONAL",
        nature="OUTCOME",
        direction="AT_LEAST",
        target_value=Decimal("99.00"),
        warning_value=Decimal("95.00"),
        periodicity="MONTHLY",
        calculation_method="Measured uptime percentage",
    )
    plan_manager, plan_approver, *_, action = planning_case
    client.force_login(plan_manager)
    action.linked_indicators.add(indicator)
    pdca_approve(action.plan_revision, plan_manager, plan_approver)
    m.IndicatorMeasurement.objects.create(
        indicator=indicator,
        legacy_unplanned=True,
        period_start=date(2026, 1, 1),
        period_end=date(2026, 1, 31),
        actual_value=Decimal("80.00"),
        state=m.MeasurementState.APPROVED,
        measured_by=manager,
        approved_by=manager,
        approved_at=timezone.now(),
    )
    ind_resp = client.get(reverse("management:indicator-detail", kwargs={"pk": indicator.pk}))
    assert ind_resp.status_code == 200
    assert b"owner=None" not in ind_resp.content

    # 3. Planning monitoring update GET with malformed ?target= returns 200 instead of 500.
    period = action.plan_revision.monitoring_periods.order_by("period_start").first()
    mon_url = reverse(
        "management:planning-monitoring-update-create",
        kwargs={"period_pk": period.pk, "kind": "action"},
    )
    mon_resp = client.get(mon_url, {"target": "not-a-uuid"})
    assert mon_resp.status_code == 200
