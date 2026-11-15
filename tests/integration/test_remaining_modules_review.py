from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal

import pytest
from django.core.exceptions import PermissionDenied, ValidationError
from django.urls import reverse
from django.utils import timezone

from core.access_control import granular_codes_for_capability
from core.audit import redact
from core.models import (
    AccessRole,
    AuditEvent,
    Capability,
    CapabilityCode,
    Role,
    RoleAssignment,
)
from governance.forms import ContinuityExerciseCompletionForm
from governance.models import (
    AcceptanceRecommendation,
    ContinuityExercise,
    ContinuityPlan,
    Contract,
    ContractAssignment,
    ContractAssignmentRole,
    ContractInstrument,
    ContractPerformanceReview,
    ContractRenewalDecision,
    GovernanceBody,
    GovernanceDecision,
    GovernanceSettings,
    GuidingDocument,
    GuidingDocumentKind,
    GuidingDocumentRevision,
    IndicatorDirection,
    IndicatorPeriodicity,
    InstitutionalPage,
    InstrumentType,
    PerformanceIndicator,
    Product,
    PublicationResource,
    ReferenceValueKind,
    Service,
    ServiceType,
    Supplier,
    SupplierEvaluation,
)
from governance.release_models import ReleaseStage
from governance.service_management_models import ServiceImprovement
from governance.services.contracts import addendum_variation_warning
from governance.services.guiding_documents import approve_revision, reassign_revision, submit_revision
from governance.services.oversight import (
    approve_supplier_evaluation,
    complete_supplier_action,
    implement_decision,
    submit_supplier_evaluation,
)
from governance.services.publication import approve as approve_publication
from governance.services.publication import prepare_draft, resource_payload, submit_for_review
from governance.services.releases import approve_release, start_execution
from governance.services.responsibilities import collect_open_responsibilities
from tests.support.bpm import actors as _bpm_actors
from tests.support.bpm import process as _bpm_process
from tests.support.governance_oversight import reference
from tests.support.grc_governance import _catalog, _draft_revision
from tests.support.planning_helpers import plan_execution, plan_source_execution
from tests.support.planning_workspace import _build_planning_case
from tests.support.project_processes import begin as begin_project_process
from tests.support.project_processes import world as _project_process_world
from tests.support.releases import (
    release_actor as _release_actor,
)
from tests.support.releases import (
    release_reviewer as _release_reviewer,
)
from tests.support.releases import (
    release_setup as _release_setup,
)
from tests.support.work import grant_work_management
from work import routines
from work.evm import earned_value
from work.models import ProjectCost, RoutinePause, TaskStructure, TaskTimeEntry
from work.ppm_services import save_group
from work.services import add_project_member, create_project, create_task, update_project

pytestmark = pytest.mark.django_db

actors = _bpm_actors
process = _bpm_process
world = _project_process_world
release_actor = _release_actor
release_reviewer = _release_reviewer
release_setup = _release_setup


def _role_with_codes(code: str, *capability_codes: str) -> AccessRole:
    role = AccessRole.objects.create(code=code, name=code)
    role.capabilities.add(*Capability.objects.filter(code__in=capability_codes))
    return role


# ---------------------------------------------------------------------------
# Cluster 1: Governance Core, Guiding Documents & Settings
# ---------------------------------------------------------------------------


def test_cluster1_decision_start_and_closed_immutability(client, unit, user_factory):
    manager = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    body = GovernanceBody.objects.create(
        code="CTI", name="ICT Committee", unit=unit, mandate="Approve ICT decisions"
    )
    decision = GovernanceDecision.objects.create(
        reference="DEC-2026-01",
        title="Adopt cloud cost observability",
        unit=unit,
        decision_body=body,
        decided_on=timezone.localdate(),
        decision="Approve FinOps instrumentation across all cloud accounts.",
        rationale="Reduce unallocated compute spend.",
        owner=manager,
        due_date=timezone.localdate() + timedelta(days=30),
    )

    client.force_login(manager)
    started = client.post(
        f"/api/v1/governance/decisions/{decision.pk}/start/",
        {"status_note": "Kickoff scheduled"},
        content_type="application/json",
    )
    assert started.status_code == 200, started.content
    decision.refresh_from_db()
    assert decision.status == "IN_PROGRESS"

    implement_decision(decision, manager, evidence_url="https://intranet.example.gov/decisions/dec-01")
    decision.refresh_from_db()
    assert decision.status == "IMPLEMENTED"

    # Closed decisions (IMPLEMENTED/CANCELLED) refuse both API updates (403) and model field mutation.
    patched = client.patch(
        f"/api/v1/governance/decisions/{decision.pk}/",
        {"title": "Retroactively rewritten title"},
        content_type="application/json",
    )
    assert patched.status_code == 403

    decision.title = "Mutated closed decision"
    with pytest.raises(ValidationError, match="closed records"):
        decision.full_clean()

    # Null status_note succeeds (200) and non-string status_note returns 400 rather than 500;
    # non-strategy governance readers cannot read decisions via API (matching Web UI & Global Search).
    decision2 = GovernanceDecision.objects.create(
        reference="DEC-2026-02",
        title="Standardize API gateways",
        unit=unit,
        decision_body=body,
        decided_on=timezone.localdate(),
        decision="Use central API gateway.",
        rationale="Reduce attack surface.",
        owner=manager,
    )
    bad_payload = client.post(
        f"/api/v1/governance/decisions/{decision2.pk}/start/",
        {"status_note": ["not-a-string"]},
        content_type="application/json",
    )
    assert bad_payload.status_code == 400
    null_note = client.post(
        f"/api/v1/governance/decisions/{decision2.pk}/start/",
        {"status_note": None},
        content_type="application/json",
    )
    assert null_note.status_code == 200, null_note.content
    decision2.refresh_from_db()
    assert decision2.status == "IN_PROGRESS"

    compliance_only_role = _role_with_codes("COMP_READ_ONLY", "compliance.programs.read")
    compliance_reader = user_factory(role=None)
    RoleAssignment.objects.create(user=compliance_reader, role=compliance_only_role, unit=unit)
    client.force_login(compliance_reader)
    dec_list = client.get("/api/v1/governance/decisions/")
    assert dec_list.status_code == 403 or dec_list.json()["results"] == []


def test_cluster1_guiding_document_labels_reassign_guard_and_settings_read_only_ui(
    client, unit, user_factory
):
    assert str(GuidingDocument._meta.get_field("kind").verbose_name) == "Kind"
    assert str(GuidingDocumentRevision._meta.get_field("file").verbose_name) == "PDF file"

    author = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    reviewer = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    intruder = user_factory(role=Role.VIEWER, unit=unit)
    release, control = _catalog(author, suffix="doc1")
    doc = GuidingDocument.objects.create(
        code="POL-01",
        kind=GuidingDocumentKind.POLICY,
        unit=unit,
        owner=author,
    )
    rev = _draft_revision(doc, release, control, author, title="Information Security Policy")
    submit_revision(rev, author, reviewer)

    with pytest.raises(PermissionDenied):
        reassign_revision(rev, intruder, reviewer, reason="Unauthorized")

    # Read-only unit/SoD viewers do not see mutation buttons; SoD matrix is progressively disclosed.
    ro_role = _role_with_codes("RO_SETTINGS", "settings.units.read", "settings.sod.read")
    ro_user = user_factory(role=None)
    RoleAssignment.objects.create(user=ro_user, role=ro_role)
    client.force_login(ro_user)

    positions_page = client.get(reverse("management:job-position-list"))
    assert positions_page.status_code == 200
    assert positions_page.context["can_create"] is False
    assert positions_page.context["can_update"] is False
    assert "New career position or function" not in positions_page.content.decode()

    sod_page = client.get(reverse("management:segregation-rule-list"))
    assert sod_page.status_code == 200
    assert sod_page.context["can_create"] is False
    assert sod_page.context["can_update"] is False
    assert sod_page.context["can_delete"] is False
    sod_html = sod_page.content.decode()
    assert "<details" in sod_html
    assert "New incompatibility" not in sod_html


def test_cluster1_architecture_realize_enforces_element_review_and_metadata_allowlist(
    unit, other_unit, user_factory
):
    from governance import models as m
    from governance.services import architecture as arch
    from tests.support.architecture import element

    actor, *_, revision, action = _build_planning_case(unit, lambda: user_factory(superuser=True))
    target_unit = action.execution_unit
    RoleAssignment.objects.get_or_create(user=actor, role_id=Role.SERVICE_ARCHITECT, unit=target_unit)
    el = element(actor, target_unit, "PROC-ARCH-REV")
    arch.verify(actor, el, "Initial baseline verification")
    baseline = arch.capture(actor, target_unit, "Baseline")
    scenario = m.ArchitectureScenario.objects.create(
        title="Target scenario",
        unit=target_unit,
        owner=actor,
        baseline=baseline,
        plan_revision=revision,
        target_description="Target",
        gaps="Gaps",
        transition_strategy="Incremental",
    )
    transition = m.ArchitectureTransition.objects.create(
        title="Update process metadata",
        unit=target_unit,
        owner=actor,
        scenario=scenario,
        action=action,
        element=el,
        kind="CHANGE",
        target_definition="Updated description",
        target_attributes={"description": "Approved updated capability description"},
    )
    m.ICTPlanRevision.objects.filter(pk=revision.pk).update(state="APPROVED")

    # Reviewer scoped only to `target_unit` cannot realize if the element belongs to `other_unit`.
    reviewer_role = _role_with_codes(
        "ARCH_REV_SCOPED",
        *granular_codes_for_capability(CapabilityCode.ARCHITECTURE_REVIEW),
        *granular_codes_for_capability(CapabilityCode.PLANNING_MONITOR),
    )
    scoped_reviewer = user_factory(role=None)
    RoleAssignment.objects.create(user=scoped_reviewer, role=reviewer_role, unit=target_unit)
    m.ArchitectureElement.objects.filter(pk=el.pk).update(unit=other_unit)
    with pytest.raises(PermissionDenied):
        arch.realize(scoped_reviewer, transition, "Attempt cross-unit realization")

    # Restore unit and ensure tampered target_attributes containing disallowed fields (e.g., `unit`) are refused.
    m.ArchitectureElement.objects.filter(pk=el.pk).update(unit=target_unit)
    m.ArchitectureTransition.objects.filter(pk=transition.pk).update(
        target_attributes={"unit": str(other_unit.pk)}
    )
    with pytest.raises(ValidationError, match="Target metadata"):
        arch.realize(scoped_reviewer, transition, "Attempt unit override")

    # Valid metadata attributes succeed for an ARCHITECTURE_REVIEW actor without ARCHITECTURE_MANAGE.
    m.ArchitectureTransition.objects.filter(pk=transition.pk).update(
        target_attributes={"description": "Approved updated capability description"}
    )
    realized = arch.realize(scoped_reviewer, transition, "Architecture board sign-off")
    el.refresh_from_db()
    assert realized.realized_at is not None
    assert el.description == "Approved updated capability description"


# ---------------------------------------------------------------------------
# Cluster 2: Suppliers, Contracts & Supplier Evaluations
# ---------------------------------------------------------------------------


def test_cluster2_contract_addenda_warning_renewal_inspectors_and_supplier_delete_guard(
    client, unit, user_factory
):
    manager = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    RoleAssignment.objects.create(user=manager, role_id=Role.CONTRACT_MANAGER, unit=None)
    requester = user_factory(role=Role.CONTRACT_MANAGER, unit=unit)
    supplier = Supplier.objects.create(
        legal_name="Vendor Alpha Ltda", tax_id="12345678000195", tax_country="BR"
    )
    contract = Contract.objects.create(
        number="10",
        year=2026,
        object="Managed SOC",
        supplier=supplier,
        unit=unit,
        renewal_decision=ContractRenewalDecision.WILL_NOT_RENEW,
    )
    # Non-renewal / undecided contracts do not require a renewal evaluation.
    contract.full_clean()

    # Marking RENEW requires an approved recent evaluation for that contract.
    contract.renewal_decision = ContractRenewalDecision.RENEW
    with pytest.raises(ValidationError):
        contract.full_clean()

    ContractInstrument.objects.create(
        contract=contract,
        instrument_type=InstrumentType.ORIGINAL,
        sequence=1,
        value=Decimal("100000.00"),
    )
    ContractInstrument.objects.create(
        contract=contract,
        instrument_type=InstrumentType.ADDENDUM,
        sequence=2,
        value=Decimal("120000.00"),
    )
    assert addendum_variation_warning(contract) is None

    ContractInstrument.objects.create(
        contract=contract,
        instrument_type=InstrumentType.ADDENDUM,
        sequence=3,
        value=Decimal("130000.00"),
    )
    warning = addendum_variation_warning(contract)
    assert warning is not None and "25%" in warning

    # Continuous-service 12-month renewal (Art. 107) and inflation apostilles do not fire false Art. 125 warnings.
    continuous = Contract.objects.create(
        number="11",
        year=2026,
        object="Continuous NOC monitoring",
        supplier=supplier,
        unit=unit,
    )
    ContractInstrument.objects.create(
        contract=continuous,
        instrument_type=InstrumentType.ORIGINAL,
        sequence=0,
        start_date=date(2026, 1, 1),
        end_date=date(2027, 1, 1),
        value=Decimal("100000.00"),
    )
    ContractInstrument.objects.create(
        contract=continuous,
        instrument_type=InstrumentType.ADDENDUM,
        sequence=1,
        start_date=date(2027, 1, 1),
        end_date=date(2028, 1, 1),
        value=Decimal("200000.00"),
    )
    assert addendum_variation_warning(continuous) is None

    indexed = Contract.objects.create(
        number="12",
        year=2026,
        object="Indexed cloud hosting",
        supplier=supplier,
        unit=unit,
    )
    ContractInstrument.objects.create(
        contract=indexed,
        instrument_type=InstrumentType.ORIGINAL,
        sequence=0,
        signed_at=date(2026, 1, 1),
        value=Decimal("100000.00"),
    )
    ContractInstrument.objects.create(
        contract=indexed,
        instrument_type=InstrumentType.APOSTILLE,
        sequence=1,
        signed_at=date(2026, 6, 1),
        value=Decimal("110000.00"),
    )
    ContractInstrument.objects.create(
        contract=indexed,
        instrument_type=InstrumentType.ADDENDUM,
        sequence=1,
        signed_at=date(2026, 9, 1),
        value=Decimal("137500.00"),
    )
    assert addendum_variation_warning(indexed) is None

    ContractAssignment.objects.create(
        contract=contract,
        role=ContractAssignmentRole.REQUESTER_INSPECTOR,
        name=requester.username,
        user=requester,
        active=True,
    )
    ContractAssignment.objects.create(
        contract=contract,
        role=ContractAssignmentRole.SECTORAL_INSPECTOR,
        name=manager.username,
        user=manager,
        active=True,
    )
    today = timezone.localdate()
    ContractPerformanceReview.objects.create(
        contract=contract,
        period_start=today - timedelta(days=65),
        period_end=today - timedelta(days=35),
        prepared_by=manager,
        summary="Prior monitoring period",
        gross_amount=Decimal("1000.00"),
        recommendation=AcceptanceRecommendation.ACCEPT,
    )
    tasks_req = collect_open_responsibilities(requester)["tasks"]
    tasks_sec = collect_open_responsibilities(manager)["tasks"]
    review_url = reverse("management:contract-review-create", args=[contract.pk])
    assert any(item["url"] == review_url for item in tasks_req)
    assert any(item["url"] == review_url for item in tasks_sec)

    # Supplier deletion through the API converts ProtectedError into a clean 409 conflict message.
    client.force_login(manager)
    resp = client.delete(f"/api/v1/portfolio/suppliers/{supplier.pk}/")
    assert resp.status_code == 409
    assert "linked records" in str(resp.json())


def test_cluster2_supplier_evaluation_action_responsible_fallback_and_next_action(client, unit, user_factory):
    evaluator = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    reviewer = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    responsible = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    supplier = Supplier.objects.create(legal_name="Cloud Beta SA")

    # Fallback to evaluator when action_responsible is unset.
    ev_fallback = SupplierEvaluation.objects.create(
        supplier=supplier,
        unit=unit,
        period_start=date(2026, 1, 1),
        period_end=date(2026, 6, 30),
        evaluator=evaluator,
        quality_score=2,
        timeliness_score=3,
        support_score=3,
        compliance_score=3,
        findings="Missed SLA targets",
        action_plan="Submit remediation plan",
        action_due=timezone.localdate() + timedelta(days=5),
    )
    submit_supplier_evaluation(ev_fallback, evaluator, reviewer)
    approve_supplier_evaluation(ev_fallback, reviewer)
    detail_url = reverse("management:supplier-evaluation-detail", args=[ev_fallback.pk])
    assert detail_url in {item["url"] for item in collect_open_responsibilities(evaluator)["tasks"]}

    client.force_login(evaluator)
    page = client.get(detail_url)
    assert page.status_code == 200
    assert page.context["next_action"]["step"] == 3
    assert page.context["next_action"]["responsible"] == (evaluator.get_full_name() or evaluator.username)

    complete_supplier_action(
        ev_fallback,
        reviewer,
        responsible=responsible,
        notes="Remediation verified",
        evidence_url="https://intranet.example.gov/ev/1",
    )
    assert detail_url not in {item["url"] for item in collect_open_responsibilities(evaluator)["tasks"]}
    completed_page = client.get(detail_url)
    assert completed_page.status_code == 200
    assert completed_page.context["next_action"]["step"] == 4


# ---------------------------------------------------------------------------
# Cluster 3: Releases, Product Continuity (RTO/RPO), API read_roles & Service Management
# ---------------------------------------------------------------------------


def test_cluster3_release_owner_reassignment_and_confirm_result_api(
    client, release_setup, user_factory, unit
):
    s = release_setup
    release = s["release"]
    stage = s["stage"]
    plan_source_execution(release)
    s["executor"].manual, s["executor"].endpoint, s["executor"].secret = True, "", ""
    s["executor"].save()
    approve_release(actor=s["actor"], release=release)

    new_owner = user_factory(role=None)
    RoleAssignment.objects.create(user=new_owner, role=release.owner.role_assignments.first().role, unit=unit)

    client.force_login(s["actor"])
    reassigned = client.post(
        f"/api/v1/management/releases/{release.pk}/reassign-owner/",
        {"assignee": str(new_owner.pk), "reason": "Shift handoff"},
        content_type="application/json",
    )
    assert reassigned.status_code == 200, reassigned.content
    release.refresh_from_db()
    assert release.owner_id == new_owner.pk

    # Re-assigning to the current owner is rejected (400), as is mutating owner via plain PATCH.
    same_owner = client.post(
        f"/api/v1/management/releases/{release.pk}/reassign-owner/",
        {"assignee": str(new_owner.pk), "reason": "No-op reassignment"},
        content_type="application/json",
    )
    assert same_owner.status_code == 400

    start_execution(actor=s["actor"], stage=stage, action="DEPLOY", notes="Deploy")
    stage.executions.update(dispatched_at=timezone.now() - timedelta(minutes=1))

    stage_item_confirm = client.post(
        f"/api/v1/management/releases/stages/{stage.pk}/confirm-result/",
        {
            "status": "SUCCEEDED",
            "performed_by": "CI Runner Bot",
            "performed_at": (timezone.now() - timedelta(seconds=5)).isoformat(),
            "notes": "All checks passed",
        },
        content_type="application/json",
    )
    assert stage_item_confirm.status_code == 200, stage_item_confirm.content
    stage.refresh_from_db()
    assert stage.state in {ReleaseStage.State.DEPLOYED, ReleaseStage.State.ACCEPTED}


def test_cluster3_product_optional_rto_rpo_and_continuity_exercise_form(unit, user_factory):
    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    strategy = reference(ReferenceValueKind.CONTINUITY_STRATEGY, "RESTORE")
    ex_type = reference(ReferenceValueKind.EXERCISE_TYPE, "TABLETOP")

    plain_product = Product.objects.create(
        name="Portal CMS",
        description="Institutional CMS",
        purpose="Publish portals",
        unit=unit,
        owner=owner,
        expected_results="Unified publishing",
    )
    assert plain_product.rto_hours is None and plain_product.rpo_hours is None

    plain_plan = ContinuityPlan.objects.create(
        code="PC-PROD-NONE",
        title="Plan without RTO/RPO",
        product=plain_product,
        unit=unit,
        owner=owner,
        strategy=strategy,
        activation_criteria="Outage",
        recovery_procedure="Restart",
        communication_plan="Email",
        next_review=timezone.localdate() + timedelta(days=90),
    )
    plain_ex = ContinuityExercise.objects.create(
        plan=plain_plan,
        exercise_type=ex_type,
        scheduled_for=timezone.localdate(),
        led_by=owner,
    )
    form_hidden = ContinuityExerciseCompletionForm(instance=plain_ex)
    assert "achieved_rto_hours" not in form_hidden.fields
    assert "achieved_rpo_hours" not in form_hidden.fields

    critical_product = Product.objects.create(
        name="Auth Broker",
        description="SSO gateway",
        purpose="Authenticate users",
        unit=unit,
        owner=owner,
        expected_results="Low-latency login",
        rto_hours=4,
        rpo_hours=1,
    )
    critical_plan = ContinuityPlan.objects.create(
        code="PC-PROD-CRIT",
        title="Plan with RTO/RPO",
        product=critical_product,
        unit=unit,
        owner=owner,
        strategy=strategy,
        activation_criteria="Failover",
        recovery_procedure="Switch region",
        communication_plan="Status page",
        next_review=timezone.localdate() + timedelta(days=90),
    )
    critical_ex = ContinuityExercise.objects.create(
        plan=critical_plan,
        exercise_type=ex_type,
        scheduled_for=timezone.localdate(),
        led_by=owner,
        achieved_rto_hours=3,
        achieved_rpo_hours=2,
    )
    form_shown = ContinuityExerciseCompletionForm(instance=critical_ex)
    assert "achieved_rto_hours" in form_shown.fields
    assert "achieved_rpo_hours" in form_shown.fields
    assert critical_ex.met_rto is True
    assert critical_ex.met_rpo is False

    # Existing products whose guardian was later deactivated can still be updated without reassigning owner,
    # whereas assigning an inactive guardian on creation or reassignment is rejected.
    inactive_owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    legacy_product = Product.objects.create(
        name="Legacy Directory",
        description="Directory product",
        purpose="Identity",
        unit=unit,
        owner=inactive_owner,
        expected_results="Directory sync",
    )
    inactive_owner.is_active = False
    inactive_owner.save(update_fields=["is_active"])
    legacy_product.refresh_from_db()
    legacy_product.rto_hours = 8
    legacy_product.full_clean()
    legacy_product.save()
    with pytest.raises(ValidationError):
        Product(
            name="Invalid New Product",
            description="Desc",
            purpose="Purpose",
            unit=unit,
            owner=inactive_owner,
            expected_results="Results",
        ).full_clean()

    # Non-critical Service plans without RTO/RPO also hide achieved RTO/RPO fields in the completion form.
    plain_service = Service.objects.create(
        name="Internal Bulletin",
        service_type=ServiceType.BUSINESS,
        description="Non-critical bulletin",
        unit=unit,
    )
    svc_plan = ContinuityPlan.objects.create(
        code="PC-SVC-NONE",
        title="Service plan without RTO/RPO",
        service=plain_service,
        unit=unit,
        owner=owner,
        strategy=strategy,
        activation_criteria="Outage",
        recovery_procedure="Restart",
        communication_plan="Email",
        next_review=timezone.localdate() + timedelta(days=90),
    )
    svc_ex = ContinuityExercise.objects.create(
        plan=svc_plan,
        exercise_type=ex_type,
        scheduled_for=timezone.localdate(),
        led_by=owner,
    )
    svc_form = ContinuityExerciseCompletionForm(instance=svc_ex)
    assert "achieved_rto_hours" not in svc_form.fields
    assert "achieved_rpo_hours" not in svc_form.fields


def test_cluster3_domain_exact_api_read_roles_and_service_improvement_actions(client, unit, user_factory):
    manager = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    service = Service.objects.create(
        name="Helpdesk",
        service_type=ServiceType.BUSINESS,
        description="Support desk",
        unit=unit,
    )
    PerformanceIndicator.objects.create(
        code="KPI-01",
        name="Resolution rate",
        description="First contact resolution",
        unit=unit,
        owner=manager,
        service=service,
        management_level="OPERATIONAL",
        nature="OUTPUT",
        unit_of_measure=reference(ReferenceValueKind.INDICATOR_UNIT, "PERCENT"),
        direction=IndicatorDirection.AT_LEAST,
        target_value=Decimal("85.00"),
        periodicity=IndicatorPeriodicity.MONTHLY,
        calculation_method="Tickets closed / total",
    )

    # A user with SERVICES read ONLY (and NO indicators/continuity/changes role) cannot read indicators/continuity/changes.
    svc_role = _role_with_codes("SVC_READ_ONLY", "portfolio.services.read")
    svc_reader = user_factory(role=None)
    RoleAssignment.objects.create(user=svc_reader, role=svc_role, unit=unit)
    client.force_login(svc_reader)
    for endpoint in (
        "/api/v1/management/indicators/",
        "/api/v1/management/continuity/",
        "/api/v1/management/changes/",
    ):
        resp = client.get(endpoint)
        assert resp.status_code == 403 or resp.json()["results"] == []

    # A user with INDICATORS read ONLY can read indicators without broad governance read.
    ind_role = _role_with_codes("IND_READ_ONLY", "governance.indicators.read")
    ind_reader = user_factory(role=None)
    RoleAssignment.objects.create(user=ind_reader, role=ind_role, unit=unit)
    client.force_login(ind_reader)
    ok = client.get("/api/v1/management/indicators/")
    assert ok.status_code == 200
    assert len(ok.json()["results"]) == 1

    # ServiceImprovement start & record-action API endpoints:
    sm_role = _role_with_codes(
        "SM_API_TEST",
        *granular_codes_for_capability(CapabilityCode.SERVICES_MANAGE),
    )
    sm_user = user_factory(role=None)
    RoleAssignment.objects.create(user=sm_user, role=sm_role, unit=unit)
    improvement = ServiceImprovement.objects.create(
        title="Automate ticket triage",
        owner=sm_user,
        unit=unit,
        source_key="api-test",
        expected_result="Faster SLA",
        due_date=timezone.localdate() + timedelta(days=10),
    )
    client.force_login(sm_user)
    started = client.post(f"/api/v1/management/service-management/improvements/{improvement.pk}/start/")
    assert started.status_code == 200, started.content
    recorded = client.post(
        f"/api/v1/management/service-management/improvements/{improvement.pk}/record-action/",
        {"notes": "Deployed rule engine"},
        content_type="application/json",
    )
    assert recorded.status_code == 200, recorded.content
    improvement.refresh_from_db()
    assert "Deployed rule engine" in improvement.action_taken


# ---------------------------------------------------------------------------
# Cluster 4: Portfolio, Projects, EVM, Routines, Tasks & BPMS
# ---------------------------------------------------------------------------


def test_cluster4_evm_cent_precision_and_unrounded_cpi_in_eac(unit, user_factory):
    manager = user_factory(role=Role.PROJECT_MANAGER, unit=unit)
    grant_work_management(manager, unit=unit)
    today = timezone.localdate()
    project = create_project(
        actor=manager,
        code="EVM-1",
        title="EVM Precision Project",
        description="Precision test",
        manager=manager,
        unit=unit,
        planned_start=today - timedelta(days=10),
        planned_end=today + timedelta(days=10),
    )
    plan_execution(project=project)
    delivery = create_task(
        actor=manager,
        title="Core module",
        project=project,
        unit=unit,
        assignee=manager,
        structure_type=TaskStructure.PACKAGE,
    )
    ProjectCost.objects.create(
        project=project,
        delivery=delivery,
        description="Engineering",
        estimated=Decimal("100.00"),
        actual=Decimal("70.00"),
    )

    rows = [
        {
            "id": str(delivery.pk),
            "parent": None,
            "start": (today - timedelta(days=10)).isoformat(),
            "end": (today + timedelta(days=10)).isoformat(),
            "progress": 30,
            "type": TaskStructure.PACKAGE,
            "status": "IN_PROGRESS",
            "estimated_hours": 10,
        }
    ]
    report = earned_value(project, manager, rows, status_date=today)
    assert report is not None
    # Rounded CPI is 0.43 (30/70 = 0.428571...), while EAC uses unrounded 100 * 70 / 30 = 233.33 (NOT 100 / 0.43 = 232.56).
    assert report["cpi"] == Decimal("0.43")
    assert report["estimate_at_completion"] == Decimal("233.33")
    assert report["variance_at_completion"] == Decimal("-133.33")


def test_cluster4_bpms_project_member_reads_redacted_and_cannot_cancel(world, client):
    w = world
    instance = begin_project_process(w)
    type(instance).objects.filter(pk=instance.pk).update(
        variables={"api_secret": "super-secret-value", "public_note": "visible-value"}
    )

    # Regular project member reads the instance summary (variables omitted) and cannot cancel.
    client.force_login(w.member)
    member_detail = client.get(f"/api/v1/portfolio/processes/instances/{instance.pk}/")
    assert member_detail.status_code == 200, member_detail.content
    assert member_detail.json()["variables"] is None

    denied = client.post(
        f"/api/v1/portfolio/processes/instances/{instance.pk}/cancel/",
        {"reason": "Member attempt without operator/manager role"},
        content_type="application/json",
    )
    assert denied.status_code == 403

    # Project manager without process-operator role reads variables with sensitive keys redacted.
    client.force_login(w.manager)
    detail = client.get(f"/api/v1/portfolio/processes/instances/{instance.pk}/")
    assert detail.status_code == 200, detail.content
    variables = detail.json()["variables"]
    assert variables["api_secret"] == "<protected: omitted>"
    assert variables["public_note"] == "visible-value"


def test_cluster4_ppm_group_transition_routine_pause_and_project_task_effort_api(client, unit, user_factory):
    ppm_role = _role_with_codes(
        "PPM_REV_TEST",
        *{
            code
            for cap in (
                CapabilityCode.PROJECTS_MANAGE,
                CapabilityCode.TASKS_MANAGE,
                CapabilityCode.PROGRAMS_MANAGE,
            )
            for code in granular_codes_for_capability(cap)
        },
    )
    actor = user_factory(role=None)
    RoleAssignment.objects.create(user=actor, role=ppm_role, unit=unit)
    today = timezone.localdate()
    program = save_group(
        actor=actor,
        kind="program",
        values={
            "code": "PG-REV",
            "title": "Modernization Program",
            "description": "Program desc",
            "objective": "Modernize",
            "manager": actor,
            "planned_start": today,
            "planned_end": today + timedelta(days=60),
        },
    )

    client.force_login(actor)
    transitioned = client.post(
        f"/api/v1/portfolio/portfolio-management/program/{program.pk}/transition/",
        {"target_status": "ACTIVE", "justification": "Approved kickoff"},
        content_type="application/json",
    )
    assert transitioned.status_code == 200, transitioned.content
    assert transitioned.json()["status"] == "ACTIVE"

    # Routine generate action + RoutinePause guards:
    routine = routines.save_routine(
        actor,
        {"title": "Weekly check", "unit": unit, "owner": actor, "assignee": actor},
        schedule_values={
            "effective_from": today - timedelta(days=3),
            "start_date": today - timedelta(days=3),
            "frequency": "DAILY",
            "interval": 1,
            "due_after_days": 1,
        },
    )
    routines.change_state(actor, routine, "activate")
    gen = client.post(f"/api/v1/tasks/routines/{routine.pk}/generate/")
    assert gen.status_code == 200, gen.content
    assert gen.json()["generated"] >= 1

    past_pause = RoutinePause.objects.create(
        routine=routine,
        start_date=today - timedelta(days=5),
        end_date=today - timedelta(days=2),
        reason="Past freeze",
        created_by=actor,
    )
    with pytest.raises(ValidationError, match="Historical pause"):
        past_pause.delete()
    invalid_pause = RoutinePause(
        routine=routine,
        start_date=today + timedelta(days=5),
        end_date=today + timedelta(days=2),
        reason="Inverted",
        created_by=actor,
    )
    with pytest.raises(ValidationError):
        invalid_pause.full_clean()

    # Project allocation_percent, kanban_wip_limits, cancel(cancel_open_tasks=True), & Task logged_hours:
    project = create_project(
        actor=actor,
        code="PRJ-EFF",
        title="Effort & Kanban Project",
        description="Testing effort",
        manager=actor,
        unit=unit,
        planned_start=today,
        planned_end=today + timedelta(days=30),
        kanban_enabled=True,
    )
    update_project(actor=actor, project=project, kanban_wip_limits={"IN_PROGRESS": 4})
    plan_execution(project=project)
    member = user_factory(role=Role.VIEWER, unit=unit)
    membership = add_project_member(
        actor=actor, project=project, user=member, unit=unit, allocation_percent=50
    )
    assert membership.allocation_percent == 50

    proj_resp = client.get(f"/api/v1/portfolio/projects/{project.pk}/")
    assert proj_resp.status_code == 200
    assert proj_resp.json()["kanban_wip_limits"] == {"IN_PROGRESS": 4}
    assert any(entry["allocation_percent"] == 50 for entry in proj_resp.json()["team"])

    task = create_task(actor=actor, title="Write runbook", project=project, unit=unit, assignee=actor)
    log_resp = client.post(
        f"/api/v1/tasks/{task.pk}/time-entries/",
        {"spent_on": today.isoformat(), "hours": "2.50", "note": "Drafted runbook"},
        content_type="application/json",
    )
    assert log_resp.status_code == 201, log_resp.content
    entries_resp = client.get(f"/api/v1/tasks/{task.pk}/time-entries/")
    assert entries_resp.status_code == 200
    assert entries_resp.json()["count"] == 1
    assert len(entries_resp.json()["results"]) == 1
    task_resp = client.get(f"/api/v1/tasks/{task.pk}/")
    assert task_resp.status_code == 200
    assert task_resp.json()["logged_hours"] == "2.50"
    assert TaskTimeEntry.objects.filter(task=task).count() == 1

    cancelled = client.post(
        f"/api/v1/portfolio/projects/{project.pk}/cancel/",
        {"justification": "Superseded", "cancel_open_tasks": True},
        content_type="application/json",
    )
    assert cancelled.status_code == 200, cancelled.content
    task.refresh_from_db()
    assert task.status == "CANCELLED"


# ---------------------------------------------------------------------------
# Cluster 5: Transparency, Open Data, Audit, Access Tokens & Global Search
# ---------------------------------------------------------------------------


def test_cluster5_audit_redaction_user_type_mcp_audit_and_source_picker(client, user_factory, unit):
    redacted = redact({"hashed_secret": "digest-123", "access_token": "abc", "label": "Service key"})
    assert redacted == {
        "hashed_secret": "<protected: omitted>",
        "access_token": "<protected: omitted>",
        "label": "Service key",
    }

    admin = user_factory(role=Role.ADMIN)
    target = user_factory(role=Role.VIEWER, unit=unit)
    client.force_login(admin)

    user_resp = client.post(
        reverse("management:responsible-edit", args=[target.pk]),
        {
            "username": target.username,
            "first_name": "Updated",
            "last_name": "User",
            "email": "updated@example.gov.br",
            "is_active": True,
        },
    )
    assert user_resp.status_code == 302
    user_event = AuditEvent.objects.filter(action="settings.user.saved", object_id=str(target.pk)).latest(
        "occurred_at"
    )
    assert user_event.object_type == "auth.user"

    mcp_resp = client.post(reverse("management:mcp-access-toggle"), {"enabled": "1"})
    assert mcp_resp.status_code == 302
    mcp_event = AuditEvent.objects.filter(action="settings.mcp_access.toggled").latest("occurred_at")
    assert mcp_event.object_type == GovernanceSettings.load()._meta.label_lower
    assert mcp_event.after == {"mcp_enabled": True}

    editor = user_factory(role=Role.EDITOR, unit=unit)
    client.force_login(editor)
    picker = client.get(reverse("management:publication-source-list"))
    assert picker.status_code == 200
    assert PublicationResource.INDICATOR not in dict(picker.context["type_choices"])


def test_cluster5_lgpd_cpf_masking_etag_304_and_global_search(client, unit, user_factory):
    pf_supplier = Supplier.objects.create(
        legal_name="Joao Silva MEI",
        tax_id="123.456.789-01",
        tax_country="BR",
    )
    pj_supplier = Supplier.objects.create(
        legal_name="Empresa Tech LTDA",
        tax_id="12.345.678/0001-99",
        tax_country="BR",
    )
    foreign_supplier = Supplier.objects.create(
        legal_name="Global Corp",
        tax_id="12345678901",
        tax_country="US",
    )
    pf_contract = Contract.objects.create(
        number="55", year=2026, object="Individual consultancy", supplier=pf_supplier, unit=unit
    )

    assert resource_payload(pf_supplier)[2]["cnpj"] == "***.456.789-**"
    assert resource_payload(pf_contract)[2]["supplier_cnpj"] == "***.456.789-**"
    assert resource_payload(pj_supplier)[2]["cnpj"] == "12.345.678/0001-99"
    assert resource_payload(foreign_supplier)[2]["cnpj"] == "12345678901"

    editor = user_factory(role=Role.EDITOR)
    publisher = user_factory(role=Role.PUBLISHER)
    page = InstitutionalPage.objects.create(
        title="Privacy and Open Data Notice",
        slug="privacy-open-data",
        summary="Notice",
        body="Public notice content.",
        active=True,
    )
    pub = prepare_draft(page, editor)
    submit_for_review(pub, editor, publisher)
    approve_publication(pub, publisher)

    page_url = reverse("public:page-detail", args=[page.slug])
    first = client.get(page_url, HTTP_ACCEPT_LANGUAGE="en")
    assert first.status_code == 200
    etag = first["ETag"]
    cached = client.get(page_url, HTTP_ACCEPT_LANGUAGE="en", HTTP_IF_NONE_MATCH=etag)
    assert cached.status_code == 304
    assert cached["Cache-Control"].startswith("public")
    other_lang = client.get(page_url, HTTP_ACCEPT_LANGUAGE="es", HTTP_IF_NONE_MATCH=etag)
    assert other_lang.status_code == 200
    snapshot = pub.snapshots.get()
    raw_checksum = client.get(page_url, HTTP_IF_NONE_MATCH=f'"{snapshot.checksum}"')
    assert raw_checksum.status_code == 200
    client.force_login(editor)
    auth_page = client.get(page_url, HTTP_IF_NONE_MATCH=f'"{snapshot.checksum}"')
    assert auth_page["Cache-Control"] == "private, no-store"
    client.logout()

    # Global search finds GovernanceDecision, GuidingDocument, and Product records within scope.
    gov_mgr = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    RoleAssignment.objects.create(user=gov_mgr, role_id=Role.SERVICE_ARCHITECT, unit=unit)
    doc_reviewer = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    body = GovernanceBody.objects.create(code="CEG", name="Executive Board", unit=unit, mandate="Oversight")
    dec = GovernanceDecision.objects.create(
        reference="DEC-SRCH-9",
        title="Phoenix Architecture Standard",
        unit=unit,
        decision_body=body,
        decided_on=timezone.localdate(),
        decision="Approve Phoenix standard.",
        rationale="Interoperability",
        owner=gov_mgr,
    )
    release, control = _catalog(gov_mgr, suffix="srch")
    doc = GuidingDocument.objects.create(
        code="DOC-SRCH-9",
        kind=GuidingDocumentKind.POLICY,
        unit=unit,
        owner=gov_mgr,
    )
    rev = _draft_revision(doc, release, control, gov_mgr, title="Phoenix Data Policy")
    submit_revision(rev, gov_mgr, doc_reviewer)
    approve_revision(rev, doc_reviewer)
    prod = Product.objects.create(
        name="Phoenix Identity Gateway",
        description="IAM product",
        purpose="SSO",
        unit=unit,
        owner=gov_mgr,
        expected_results="Unified login",
    )

    client.force_login(gov_mgr)
    search_resp = client.get(reverse("management:global-search"), {"q": "Phoenix"})
    assert search_resp.status_code == 200
    urls = {row["url"] for row in search_resp.json()["results"]}
    assert reverse("management:decision-detail", args=[dec.pk]) in urls
    assert reverse("management:guiding-document-detail", args=[doc.pk]) in urls
    assert reverse("management:product-detail", args=[prod.pk]) in urls


def test_review_regressions_redaction_alphanumeric_cnpj_leap_addenda_and_immutability(
    client, unit, user_factory
):
    from governance.models import DecisionStatus
    from governance.services.oversight import implement_decision

    # 1. Hyphenated headers and api_key variants are redacted.
    assert redact(
        {
            "X-API-Key": "k-1",
            "apikey": "k-2",
            "Authorization-Token": "t-1",
            "client-secret": "s-1",
            "safe-header": "visible",
        }
    ) == {
        "X-API-Key": "<protected: omitted>",
        "apikey": "<protected: omitted>",
        "Authorization-Token": "<protected: omitted>",
        "client-secret": "<protected: omitted>",
        "safe-header": "visible",
    }

    # 2. Alphanumeric CNPJ is never masked as an 11-digit CPF, and whitespace around tax_country=" br " still masks CPF.
    alpha_cnpj_supplier = Supplier.objects.create(
        legal_name="Novo Cadastro Alfa SA",
        tax_id="12.ABC.345/01DE-35",
        tax_country=" br ",
    )
    padded_cpf_supplier = Supplier.objects.create(
        legal_name="Maria MEI",
        tax_id="987.654.321-00",
        tax_country=" br ",
    )
    assert resource_payload(alpha_cnpj_supplier)[2]["cnpj"] == "12.ABC.345/01DE-35"
    assert resource_payload(padded_cpf_supplier)[2]["cnpj"] == "***.654.321-**"

    # 3. Unvalued term extension advances current_end and leap-year anniversary renewal is recognized as Art. 107.
    supplier = Supplier.objects.create(
        legal_name="Continuity Ops SA", tax_id="11222333000181", tax_country="BR"
    )
    leap_contract = Contract.objects.create(
        number="99", year=2024, object="24x7 Operations", supplier=supplier, unit=unit
    )
    ContractInstrument.objects.create(
        contract=leap_contract,
        instrument_type=InstrumentType.ORIGINAL,
        sequence=0,
        start_date=date(2024, 1, 1),
        end_date=date(2024, 6, 30),
        value=Decimal("100000.00"),
    )
    # Unvalued term extension to end of 2024 advances current_end to 2024-12-31.
    ContractInstrument.objects.create(
        contract=leap_contract,
        instrument_type=InstrumentType.ADDENDUM,
        sequence=1,
        start_date=date(2024, 7, 1),
        end_date=date(2024, 12, 31),
        value=None,
    )
    # Exact 1-year anniversary renewal (2025-01-01 .. 2025-12-31) does not trigger Art. 125 warning.
    ContractInstrument.objects.create(
        contract=leap_contract,
        instrument_type=InstrumentType.ADDENDUM,
        sequence=2,
        start_date=date(2025, 1, 1),
        end_date=date(2025, 12, 31),
        value=Decimal("200000.00"),
    )
    assert addendum_variation_warning(leap_contract) is None

    # 4. SupplierEvaluation with explicit action_responsible assigns the personal task to action_responsible, not evaluator.
    evaluator = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    reviewer = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    action_owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    ev = SupplierEvaluation.objects.create(
        supplier=supplier,
        unit=unit,
        period_start=date(2026, 1, 1),
        period_end=date(2026, 3, 31),
        evaluator=evaluator,
        quality_score=2,
        timeliness_score=3,
        support_score=3,
        compliance_score=3,
        findings="Delayed reports",
        action_plan="Automate reporting",
        action_due=timezone.localdate() + timedelta(days=7),
    )
    submit_supplier_evaluation(ev, evaluator, reviewer)
    approve_supplier_evaluation(ev, reviewer)
    SupplierEvaluation.objects.filter(pk=ev.pk).update(action_responsible=action_owner)
    ev_url = reverse("management:supplier-evaluation-detail", args=[ev.pk])
    assert ev_url in {item["url"] for item in collect_open_responsibilities(action_owner)["tasks"]}
    assert ev_url not in {item["url"] for item in collect_open_responsibilities(evaluator)["tasks"]}

    # 5. Closed GovernanceDecision cannot be mutated via .save() directly, and active/bulk RoutinePause delete is blocked.
    body = GovernanceBody.objects.create(code="CB-IMM", name="Board", unit=unit, mandate="Oversight")
    decision = GovernanceDecision.objects.create(
        reference="DEC-IMM-1",
        title="Immutable Decision",
        unit=unit,
        decision_body=body,
        decided_on=timezone.localdate(),
        decision="Adopt control.",
        rationale="Security",
        owner=evaluator,
    )
    implement_decision(decision, evaluator, evidence_url="https://intranet.example.gov/dec/1")
    decision.refresh_from_db()
    assert decision.status == DecisionStatus.IMPLEMENTED
    decision.title = "Tampered after closure"
    with pytest.raises(ValidationError):
        decision.save()

    today = timezone.localdate()
    routine = routines.save_routine(
        evaluator,
        {"title": "Daily check", "unit": unit, "owner": evaluator, "assignee": evaluator},
        schedule_values={
            "effective_from": today,
            "start_date": today,
            "frequency": "DAILY",
            "interval": 1,
            "due_after_days": 1,
        },
    )
    active_pause = RoutinePause.objects.create(
        routine=routine,
        start_date=today,
        end_date=today + timedelta(days=3),
        reason="Active window",
        created_by=evaluator,
    )
    with pytest.raises(ValidationError, match="Historical pause"):
        active_pause.delete()
    with pytest.raises(ValidationError, match="Historical pause"):
        RoutinePause.objects.filter(pk=active_pause.pk).delete()
