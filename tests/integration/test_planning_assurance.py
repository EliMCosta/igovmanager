import pytest
from django.core.exceptions import ValidationError
from django.utils import timezone

from governance import models as m
from governance.services import planning
from governance.services import planning_assurance as assurance
from governance.services import planning_value as value
from tests.support.compliance import catalog_factory as _catalog_factory
from tests.support.planning import _decision as _decision
from tests.support.planning_value import demand as demand
from tests.support.planning_value import option as option
from tests.support.planning_workspace import planning_case as _planning_case

planning_case = _planning_case
catalog_factory = _catalog_factory

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def english_messages():
    from django.utils.translation import override

    with override("en"):
        yield


def prepared(case):
    manager, approver, cycle, foundation, need, revision, action = case
    cycle.appraisal_body = cycle.final_body
    cycle.save()
    assurance.configure_authority(manager, revision.plan, cycle.final_body)
    action.monitoring_method = "Owner reviews approved indicator monthly; evaluate after 90 days."
    action.handover_requirements = "Service owner accepts support, knowledge, monitoring and recovery."
    action.estimated_person_days = 2
    action.save()
    m.PlanningResourceEnvelope.objects.get_or_create(
        plan_revision=revision,
        unit=need.unit,
        fiscal_year=revision.start_date.year,
        defaults={
            "available_budget": 100000,
            "available_person_days": 100,
            "operating_person_days": 20,
            "assumptions": "Confirmed annual team capacity and funding",
        },
    )
    need.refresh_from_db()
    chosen = option(manager, need.inventory_item, approach="NO_CHANGE")
    value.select_option(
        manager, need.inventory_item, chosen, "All alternatives considered; retain for this cycle."
    )
    assessment = assurance.save_assessment(
        manager,
        revision.solution_assessments.get(demand=need.inventory_item),
        {
            "plan_revision": revision,
            "demand": need.inventory_item,
            "option": chosen,
            "requirements": "Existing turnaround and essential availability remain adequate.",
            "catalog_analysis": "Reuse and all transformation alternatives evaluated with the service owner.",
            "conclusion": "GAP",
            "dimensions": {
                key: {
                    "applicable": True,
                    "conclusion": "Evaluated",
                    "evidence": "Owner evidence and baseline",
                }
                for key in assurance.DIMENSIONS
            },
        },
    )
    assurance.complete_assessment(manager, assessment)
    revision.refresh_from_db()
    return revision, assessment


def test_negative_allocation_cannot_offset_authorized_spending(planning_case):
    revision, _ = prepared(planning_case)
    budget = revision.planningbudgetitems.first()
    with pytest.raises(ValidationError, match="greater than or equal to 0"):
        m.PlanningBudgetItem.objects.create(
            plan_revision=revision,
            action=budget.action,
            fiscal_year=budget.fiscal_year,
            category="Invalid offset",
            planned_amount=-budget.planned_amount,
        )


def test_committee_and_final_authority_are_separate_gates(planning_case):
    manager, approver, *_ = planning_case
    revision, assessment = prepared(planning_case)
    planning.submit_plan_revision(revision, manager, approver)
    revision.refresh_from_db()
    assert revision.state == "APPRAISAL"
    planning.decide_plan_revision(revision, approver, **_decision("DECISION"))
    revision.refresh_from_db()
    assert revision.state == "REVIEW"
    assert not revision.plan.current_revision_id
    planning.decide_plan_revision(revision, approver, **_decision("DECISION"))
    revision.refresh_from_db()
    assert revision.state == "APPROVED"
    assert set(revision.decisions.values_list("gate", flat=True)) == {"COMMITTEE_APPRAISAL", "FINAL_DRAFT"}
    assert set(revision.decisions.values_list("snapshot_hash", flat=True)) == {revision.content_hash}


def test_study_allowed_but_selection_requires_approved_scope(planning_case):
    manager, _, _, _, need, _, _ = planning_case
    procurement = value.save_record(
        manager,
        m.PlanningProcurement(),
        {
            "demand": need.inventory_item,
            "title": "Potential duplicate purchase",
            "fiscal_year": timezone.localdate().year,
            "pca_reference": "PCA-1",
            "dfd_url": "https://example.org/dfd",
            "external_url": "https://example.org/purchase",
        },
    )
    with pytest.raises(ValidationError):
        value.save_record(
            manager,
            procurement,
            {"state": "SELECTION", "etp_url": "https://example.org/etp", "tr_url": "https://example.org/tr"},
        )
    procurement.refresh_from_db()
    assert procurement.state == "PLANNED"


def test_changed_evidence_invalidates_assessment_without_mutating_snapshot(planning_case):
    revision, assessment = prepared(planning_case)
    assessment.refresh_from_db()
    original = assessment.snapshot.copy()
    need = assessment.demand
    value.save_record(planning_case[0], need, {"essential_requirements": "Additional continuity requirement"})
    assessment.refresh_from_db()
    assert assurance.assessment_issues(assessment, current=True)
    assert assessment.snapshot == original


def investment(case, *, approach="BUY", conclusion="GAP", complementary="", approve=True):
    from core.models import Role, RoleAssignment
    from governance.services import architecture as arch
    from tests.support.architecture import element

    manager, approver, _, _, need, _, action = case
    RoleAssignment.objects.get_or_create(user=manager, role_id=Role.SERVICE_ARCHITECT, unit=need.unit)
    revision, assessment = prepared(case)
    existing = arch.verify(manager, element(manager, need.unit), "Process verified")
    if conclusion in {"EXISTING", "ADAPT"}:
        service = m.Service.objects.create(
            service_type="BUSINESS",
            name="Reusable service",
            slug="reusable",
            unit=need.unit,
            owner=manager,
            description="Existing capacity",
        )
        existing = element(
            manager,
            need.unit,
            "RESOURCE",
            kind="RESOURCE",
            resource=m.TopologyNode.objects.get(service=service),
        )
    existing = arch.verify(manager, existing, "Verified current capacity")
    baseline = arch.capture(manager, need.unit, "Decision baseline")
    scenario = arch.save_record(
        manager,
        m.ArchitectureScenario(),
        {
            "unit": need.unit,
            "owner": manager,
            "title": "Transition scenario",
            "baseline": baseline,
            "plan_revision": revision,
            "target_description": "Better case handling",
            "gaps": "Turnaround",
            "transition_strategy": "Pilot, accept, then operate",
        },
    )
    transition = arch.save_record(
        manager,
        m.ArchitectureTransition(),
        {
            "unit": need.unit,
            "owner": manager,
            "title": "Process transition",
            "scenario": scenario,
            "element": existing,
            "action": action,
            "kind": "CHANGE",
            "target_definition": "Approved process improvement",
            "target_attributes": {"description": "Approved future process"},
        },
    )
    chosen = option(
        manager,
        need.inventory_item,
        approach=approach,
        **(
            {
                "partner": "Partner agency",
                "partnership_reference": "Agreement 1",
                "partnership_commitments": "Shared delivery",
            }
            if approach == "PARTNER"
            else {}
        ),
    )
    assessment = assurance.save_assessment(
        manager,
        assessment,
        {
            "option": chosen,
            "scenario": scenario,
            "elements": [existing],
            "conclusion": conclusion,
            "procurement_scope": "Approved implementation",
            "complementary_scope": complementary,
        },
    )
    assurance.complete_assessment(manager, assessment)
    if approve:
        planning.submit_plan_revision(revision, manager, approver)
        from tests.support.planning import _approve_plan

        _approve_plan(revision, approver, **_decision("INVESTMENT"))
    revision.refresh_from_db()
    assessment.refresh_from_db()
    return revision, assessment, transition, existing, baseline


def test_transition_form_changes_proposal_and_invalidates_assessment(planning_case, client):
    from django.urls import reverse

    _, assessment, transition, element, _ = investment(planning_case, approve=False)
    client.force_login(planning_case[0])
    url = reverse("management:architecture-edit", args=["transitions", transition.pk])
    response = client.get(url)
    assert response.status_code == 200
    form = response.context["form"]
    assert "target_attributes" not in form.fields
    values = {field.name: field.value() for field in form if field.value() not in (None, False, "")}
    values.update(change_description="on", future_description="Revised target process")
    response = client.post(url, values)
    assert response.status_code == 302, response.context["form"].errors
    transition.refresh_from_db()
    element.refresh_from_db()
    assessment.refresh_from_db()
    assert transition.target_attributes == {"description": "Revised target process"}
    assert element.description == "Institutional case handling"
    assert assurance.assessment_issues(assessment, current=True)
    values.update(change_title="on", future_title="")
    response = client.post(url, values)
    assert response.status_code == 200 and response.context["form"].errors
    transition.refresh_from_db()
    assert transition.target_attributes == {"description": "Revised target process"}


def procurement(case, assessment, *, amount=60000, scope="Approved implementation"):
    actor, _, _, _, need, _, action = case
    record = value.save_record(
        actor,
        m.PlanningProcurement(),
        {
            "demand": need.inventory_item,
            "title": "Authorized procurement",
            "fiscal_year": action.planned_start.year,
            "pca_reference": f"PCA-{m.PlanningProcurement.objects.count() + 1}",
            "dfd_url": "https://example.org/dfd",
            "external_url": "https://example.org/procurement",
            "etp_url": "https://example.org/etp",
            "tr_url": "https://example.org/tr",
        },
    )
    assurance.save_allocation(
        actor,
        m.PlanningProcurementAllocation(),
        {
            "procurement": record,
            "assessment": assessment,
            "action": action,
            "fiscal_year": record.fiscal_year,
            "amount": amount,
            "scope": scope,
        },
    )
    lot(actor, record)
    return record


def lot(actor, record, number=1):
    return value.save_record(
        actor, m.ProcurementLot(), {"procurement": record, "number": number, "title": f"Lot {number}"}
    )


def test_lots_gate_selection_and_follow_cancellation(planning_case, client, user_factory):
    manager = planning_case[0]
    _, assessment, *_ = investment(planning_case)
    record = procurement(planning_case, assessment)
    record.lots.all().delete()
    with pytest.raises(ValidationError, match="at least one lot"):
        value.save_record(manager, record, {"state": "SELECTION"})
    first, second = lot(manager, record), lot(manager, record, 2)
    client.force_login(manager)
    listed = client.get("/api/v1/management/planning/value/lots/")
    assert listed.status_code == 200 and listed.json()["count"] == 2
    client.force_login(user_factory(role=None))
    assert client.get("/api/v1/management/planning/value/lots/").json()["count"] == 0
    value.save_record(manager, record, {"state": "SELECTION"})
    with pytest.raises(ValidationError, match="before supplier selection"):
        value.save_record(manager, first, {"title": "Changed after publication"})
    m.ProcurementLot.objects.filter(pk=second.pk).update(state="DESERTED")
    value.save_record(manager, record, {"state": "CANCELLED"})
    assert dict(record.lots.values_list("number", "state")) == {1: "CANCELLED", 2: "DESERTED"}


def test_consolidated_procurement_requires_each_participating_need(planning_case):
    manager, _, _, _, need, _, action = planning_case
    _, assessment, *_ = investment(planning_case)
    other = demand(manager, need.unit, title="Shared equipment")
    lead = value.save_record(
        manager,
        m.PlanningProcurement(),
        {
            "demand": other,
            "title": "Consolidated procurement",
            "fiscal_year": action.planned_start.year,
            "pca_reference": "PCA-SHARED",
            "dfd_url": "https://example.org/dfd",
            "external_url": "https://example.org/procurement",
        },
    )
    allocation = {
        "procurement": lead,
        "assessment": assessment,
        "action": action,
        "fiscal_year": lead.fiscal_year,
        "amount": 1000,
        "scope": "Approved implementation",
    }
    with pytest.raises(ValidationError, match="must cover the procurement need"):
        assurance.save_allocation(manager, m.PlanningProcurementAllocation(), dict(allocation))
    value.save_record(manager, lead, {"participating_demands": [need.inventory_item]})
    assurance.save_allocation(manager, m.PlanningProcurementAllocation(), dict(allocation))
    assert "Every participating need requires an authorized allocation." in assurance.procurement_issues(lead)
    assert need.inventory_item.participating_procurements.get() == lead
    single = procurement(planning_case, assessment)
    value.save_record(manager, single, {"state": "SELECTION"})
    with pytest.raises(ValidationError, match="before supplier selection"):
        value.save_record(manager, single, {"participating_demands": [other]})


def test_split_procurements_share_one_annual_limit(planning_case):
    _, assessment, *_ = investment(planning_case)
    one = procurement(planning_case, assessment)
    two = procurement(planning_case, assessment)
    value.save_record(planning_case[0], one, {"state": "SELECTION"})
    with pytest.raises(ValidationError, match="annual authorization"):
        value.save_record(planning_case[0], two, {"state": "SELECTION"})
    two.refresh_from_db()
    assert two.state == "PLANNED"


@pytest.mark.parametrize("approach,conclusion", [("REUSE", "EXISTING"), ("IMPROVE", "ADAPT")])
def test_reuse_and_adaptation_allow_only_complementary_gap(planning_case, approach, conclusion):
    _, assessment, *_ = investment(
        planning_case, approach=approach, conclusion=conclusion, complementary="Additional storage only"
    )
    duplicate = procurement(planning_case, assessment)
    with pytest.raises(ValidationError, match="complementary scope"):
        value.save_record(planning_case[0], duplicate, {"state": "SELECTION"})
    gap = procurement(planning_case, assessment, scope="Additional storage only")
    gap = value.save_record(planning_case[0], gap, {"state": "SELECTION"})
    assert gap.state == "SELECTION"


@pytest.mark.parametrize("approach", ["BUILD", "PARTNER"])
def test_development_and_partnership_are_evaluated(planning_case, approach):
    _, assessment, *_ = investment(planning_case, approach=approach)
    assert not assurance.assessment_issues(assessment, current=True)


def test_scenario_becomes_current_only_after_execution_acceptance(planning_case):
    from governance.services import architecture as arch

    revision, _, transition, existing, baseline = investment(planning_case)
    existing.refresh_from_db()
    assert existing.description == "Institutional case handling"
    arch.realize(planning_case[0], transition, "TI validated the implemented institutional process")
    existing.refresh_from_db()
    baseline.refresh_from_db()
    assert existing.description == "Approved future process"
    assert baseline.content["elements"][0]["definition"]["description"] == "Institutional case handling"
    assert arch.is_current(existing)
    action = planning_case[-1]
    handover = assurance.save_handover(
        planning_case[0],
        m.PlanningOperationalHandover(),
        {
            "action": action,
            "owner": planning_case[0],
            "support": "Service owner",
            "knowledge": "Operating procedure",
            "service_levels": "Agreed turnaround",
            "monitoring": "Monthly approved measurement",
            "recovery": "Manual procedure",
            "acceptance": "Business owner accepted delivery",
        },
    )
    assurance.accept_handover(planning_case[0], handover)
    assert not assurance.delivery_issues(planning_case[4].inventory_item)


def test_save_handover_creates_owner_task_and_notification_then_accept_closes_it(planning_case):
    from core.models import Notification
    from governance.services import architecture as arch
    from work.models import Task

    manager, approver, *_ = planning_case
    _, _, transition, *_ = investment(planning_case)
    arch.realize(manager, transition, "TI validated the implemented institutional process")
    action = planning_case[-1]
    handover = assurance.save_handover(
        manager,
        m.PlanningOperationalHandover(),
        {
            "action": action,
            "owner": manager,
            "support": "Service owner",
            "knowledge": "Operating procedure",
            "service_levels": "Agreed turnaround",
            "monitoring": "Monthly approved measurement",
            "recovery": "Manual procedure",
            "acceptance": "Business owner accepted delivery",
        },
    )
    tasks = Task.objects.filter(
        source_type="governance.planningoperationalhandover", source_object_id=str(handover.pk)
    )
    task = tasks.get()
    assert task.assignee_id == manager.pk
    assert task.due_date is None
    assert not task.is_terminal
    assert Notification.objects.filter(
        dedup_key=f"planning-handover:{handover.pk}:{manager.pk}", recipient=manager
    ).exists()

    # Reassigning the owner upserts the same task instead of leaving an orphan.
    assurance.save_handover(manager, handover, {"owner": approver})
    task.refresh_from_db()
    assert tasks.count() == 1
    assert task.assignee_id == approver.pk
    assert Notification.objects.filter(
        dedup_key=f"planning-handover:{handover.pk}:{approver.pk}", recipient=approver
    ).exists()

    assurance.save_handover(manager, handover, {"owner": manager})
    assurance.accept_handover(manager, handover)
    task.refresh_from_db()
    assert task.is_terminal


@pytest.mark.postgres
@pytest.mark.django_db(transaction=True)
def test_concurrent_selection_cannot_spend_the_same_authorization(planning_case):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from django.db import close_old_connections, connection

    if connection.vendor != "postgresql":
        pytest.skip("PostgreSQL concurrency contract")
    _, assessment, *_ = investment(planning_case)
    records = [procurement(planning_case, assessment) for _ in range(2)]
    barrier = Barrier(2)

    def select(record):
        close_old_connections()
        try:
            barrier.wait(timeout=10)
            value.save_record(planning_case[0], record, {"state": "SELECTION"})
            return True
        except ValidationError:
            return False
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(select, records)) == [False, True]


def test_external_authorities_need_no_user_accounts(planning_case):
    import io

    from django.core.files.uploadedfile import SimpleUploadedFile
    from pypdf import PdfWriter

    actor, _, cycle, _, _, _, _ = planning_case
    revision, _ = prepared(planning_case)
    body = m.GovernanceBody.objects.create(
        code="PRESIDENT", name="Presidente", mandate="Aprovar o Plano Tático"
    )
    assurance.configure_authority(actor, revision.plan, body)
    cycle.external_decisions = True
    cycle.save()
    planning.submit_plan_revision(revision, actor, actor)
    for state in ("APPRAISAL", "REVIEW"):
        output = io.BytesIO()
        writer = PdfWriter()
        writer.add_blank_page(width=595, height=842)
        writer.write(output)
        decision = _decision("EXTERNAL-" + state)
        decision.pop("evidence_url")
        planning.decide_plan_revision(
            revision,
            actor,
            expected_state=state,
            upload=SimpleUploadedFile("decision.pdf", output.getvalue(), content_type="application/pdf"),
            **decision,
        )
    revision.refresh_from_db()
    assert revision.state == "APPROVED"
    assert revision.decisions.get(gate="FINAL_DRAFT").body_id == body.pk
    assert revision.decisions.get(gate="COMMITTEE_APPRAISAL").body_id == cycle.appraisal_body_id
    assert all(row.recorded_by_id == actor.pk and row.external for row in revision.decisions.all())
    from pathlib import Path

    from pypdf import PdfReader

    pdf = planning._render_plan_pdf(revision, public=False)
    Path("/tmp/govtic-architecture-plan.pdf").write_bytes(pdf)
    text = "\n".join(page.extract_text() for page in PdfReader(io.BytesIO(pdf)).pages)
    assert "Presidente" in text and "EXTERNAL-APPRAISAL" in text and "EXTERNAL-REVIEW" in text


def test_disabled_architecture_cannot_waive_procurement_analysis(planning_case):
    from core.models import ModuleConfiguration

    revision, assessment = prepared(planning_case)
    ModuleConfiguration.objects.update_or_create(pk=1, defaults={"disabled_keys": ["architecture"]})
    assert any("disabled" in issue for issue in assurance.assessment_issues(assessment, current=True))
    with pytest.raises(ValidationError):
        planning.submit_plan_revision(revision, planning_case[0], planning_case[1])


def test_routine_and_improvement_referrals_are_idempotent(planning_case):
    from core.models import AccessRole, CapabilityCode, Role, RoleAssignment
    from tests.support.planning import _grant_legacy_capability
    from tests.support.planning_value import demand

    actor, _, _, _, need, *_ = planning_case
    RoleAssignment.objects.get_or_create(user=actor, role_id=Role.SERVICE_ARCHITECT, unit=need.unit)
    tasks = AccessRole.objects.create(code="REFERRAL_TASKS", name="Referral tasks")
    _grant_legacy_capability(tasks, CapabilityCode.TASKS_MANAGE)
    RoleAssignment.objects.create(user=actor, role=tasks, unit=need.unit)
    service = m.Service.objects.create(
        name="Operational service",
        service_type="BUSINESS",
        unit=need.unit,
        owner=actor,
        description="Existing service",
    )
    for disposition in ("OPERATION", "IMPROVEMENT"):
        item = demand(actor, need.unit)
        first = assurance.triage(actor, item, disposition, "Use existing capacity", service=service)
        second = assurance.triage(actor, item, disposition, "Use existing capacity", service=service)
        assert first.triage_task_id == second.triage_task_id
        assert not item.plan_entries.exists()
        assert bool(second.triage_improvement_id) == (disposition == "IMPROVEMENT")


def test_tactical_plans_share_the_strategic_annual_authorization(unit, user_factory):
    from tests.support.planning import (
        _approve_plan,
        _approved_foundation,
        _cycle,
        _revision,
        _strategic_content,
        _tactical_content,
    )

    actor, approver = user_factory(superuser=True), user_factory(superuser=True)
    cycle = _cycle(mode="SEPARATE", manager=actor, approver=approver, unit=unit, suffix="SHARED")
    foundation, need = _approved_foundation(cycle, actor, approver, unit)
    strategic = _revision(cycle.plans.get(kind="PETI"), foundation, actor)
    objective, indicator = _strategic_content(strategic, actor)
    planning.submit_plan_revision(strategic, actor, approver)
    _approve_plan(strategic, approver, **_decision("STRATEGIC"))
    strategic.refresh_from_db()
    first = _revision(cycle.plans.get(kind="PDTI"), foundation, actor, strategic=strategic)
    second_plan = assurance.create_tactical_plan(
        actor, cycle, "SECOND", "Second tactical plan", cycle.final_body
    )
    second = _revision(second_plan, foundation, actor, strategic=strategic)
    for revision in (first, second):
        action, budget, _ = _tactical_content(revision, objective, indicator, need, actor)
        action.estimated_cost = budget.planned_amount = 60000
        action.save()
        budget.save()
        planning.submit_plan_revision(revision, actor, approver)
    _approve_plan(first, approver, **_decision("FIRST"))
    assert assurance.strategic_budget_issues(second)
    with pytest.raises(ValidationError):
        _approve_plan(second, approver, **_decision("SECOND"))
    second.refresh_from_db()
    assert second.state == "APPRAISAL"


@pytest.mark.parametrize("compliance_read", [True, False])
def test_assessment_controls_follow_scoped_compliance_programs(
    planning_case, user_factory, unit, other_unit, catalog_factory, compliance_read
):
    from compliance.models import ComplianceProgram
    from core.models import AccessRole, Capability, RoleAssignment
    from governance.planning_assurance_views import assessment_form
    from tests.support.compliance import configured_baseline

    manager, revision = planning_case[0], planning_case[5]
    controls = []
    for code, program_unit in (("IN", unit), ("OUT", other_unit)):
        release, control, _ = catalog_factory(code)
        program = ComplianceProgram.objects.create(code=code, name=code, unit=program_unit)
        controls.append(configured_baseline(program, release, control, manager)[1])
    actor = user_factory(role=None)
    role = AccessRole.objects.create(code="SCOPED_ASSESSMENT", name="Scoped assessment")
    codes = ["governance.planning.read", *(["compliance.read"] if compliance_read else [])]
    role.capabilities.set(Capability.objects.filter(code__in=codes))
    RoleAssignment.objects.create(user=actor, role=role, unit=unit)
    form = assessment_form(actor, instance=m.PlanningSolutionAssessment(plan_revision=revision))
    assert list(form.fields["controls"].queryset) == (controls[:1] if compliance_read else [])
    list(assurance.visible_assessments(actor))
