from datetime import timedelta
from decimal import Decimal

import pytest
from django.core.exceptions import ValidationError
from django.utils import timezone

from governance import models as m
from governance.services import planning
from governance.services import planning_assurance as assurance
from governance.services import planning_value as value
from tests.support.compliance import catalog_factory as _catalog_factory
from tests.support.planning import _decision as _decision
from tests.support.planning import _tactical_plan as _tactical_plan
from tests.support.planning_value import demand as demand
from tests.support.planning_value import investment, lot, prepared, procurement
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


def test_assurance_page_offers_only_the_actions_the_user_may_take(planning_case, client, user_factory):
    from django.urls import reverse

    from core.models import Role

    manager, *_, revision, _ = planning_case
    url = reverse("management:planning-assurance", args=[revision.pk])
    authority = reverse("management:planning-authority", args=[revision.plan_id])
    client.force_login(manager)
    page = client.get(url)
    assert page.status_code == 200
    assert page.context["can_configure_authority"] and authority in page.content.decode()
    # A team member without planning permissions reads the assessment but may not act on it.
    member = user_factory(role=Role.AUDITOR, unit=None)
    # bulk_create: the team was formed during preparation, before this revision.
    m.PlanningTeamMember.objects.bulk_create(
        [m.PlanningTeamMember(cycle=revision.plan.cycle, user=member, role="COLLABORATOR")]
    )
    client.force_login(member)
    page = client.get(url)
    assert page.status_code == 200
    assert not page.context["editable"] and not page.context["can_consolidate"]
    assert authority not in page.content.decode()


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


def test_plan_issues_link_where_each_is_fixed_and_authority_returns_there(planning_case, client):
    from django.urls import reverse

    manager, *_, revision, action = planning_case
    m.ICTPlan.objects.filter(pk=revision.plan_id).update(approval_body=None)
    m.PlanningAction.objects.filter(pk=action.pk).update(monitoring_method="")
    revision.refresh_from_db()
    issues = assurance.plan_issues(revision)
    assert issues and all(issue.url for issue in issues)
    monitoring = next(issue for issue in issues if "monitoring and evaluation" in issue)
    assert monitoring.url == reverse(
        "management:planning-content-edit", args=["action", revision.pk, action.pk]
    )
    authority = next(issue for issue in issues if "external authority" in issue)
    client.force_login(manager)
    # Following the cycle's final-draft body is offered, and saving returns to the approvals section.
    form = client.get(authority.url).context["form"]
    assert form.initial["body"] is None
    assert str(revision.plan.cycle.final_body) in dict(form.fields["body"].choices)[""]
    response = client.post(authority.url, {"body": ""})
    assert response.status_code == 302 and "section=approvals" in response.url
    revision.plan.refresh_from_db()
    assert revision.plan.approval_body_id == revision.plan.cycle.final_body_id


def test_simplified_analysis_details_only_applicable_dimensions(planning_case):
    from governance.planning_assurance_views import assessment_form

    manager, *_, action = planning_case
    m.PlanningSolution.objects.filter(pk=action.solution_id).update(analysis_level="SIMPLIFIED")
    assessment = m.PlanningSolutionAssessment.objects.get(solution=action.solution_id)
    blank = m.PlanningSolutionAssessment(plan_revision=assessment.plan_revision, solution=assessment.solution)
    form = assessment_form(manager, instance=blank)
    assert form.initial["cost_applicable"] is False and not form.fields["cost_conclusion"].required
    dimensions = {
        key: {"applicable": False, "conclusion": "", "evidence": ""}
        for key in ("capacity", "cost", "risk", "outcomes")
    }
    m.PlanningSolutionAssessment.objects.filter(pk=assessment.pk).update(dimensions=dimensions)
    assessment = m.PlanningSolutionAssessment.objects.get(pk=assessment.pk)
    assert not any("applicability" in issue for issue in assurance.assessment_issues(assessment))
    dimensions["cost"]["applicable"] = True
    m.PlanningSolutionAssessment.objects.filter(pk=assessment.pk).update(dimensions=dimensions)
    assessment = m.PlanningSolutionAssessment.objects.get(pk=assessment.pk)
    assert any("Lifecycle costs" in issue for issue in assurance.assessment_issues(assessment))


def test_deliberation_task_names_the_gate_and_final_stage_notifies_the_recorder(planning_case):
    from core.models import Notification
    from governance.services.responsibilities import collect_open_responsibilities

    manager, approver, *_ = planning_case
    revision, _ = prepared(planning_case)
    planning.submit_plan_revision(revision, manager, approver)
    tasks = collect_open_responsibilities(approver, include_internal=True)["tasks"]
    task = next(item for item in tasks if item["_key"].endswith(f"planning-revision:{revision.pk}"))
    # The decider's task says what to do (R4-PLAN-06).
    assert (
        str(task["title"]) == f"Appraise the plan draft: {revision.plan.code} · revision {revision.revision}"
    )
    revision.refresh_from_db()
    submitted_on = timezone.localdate(revision.submitted_at)
    # The deliberation is due the cycle's days after submission, re-read on each reconciliation.
    from work.models import Task
    from work.reconciliation import reconcile_responsibilities

    reconcile_responsibilities({approver.pk})
    stored = Task.objects.get(source_snapshot__responsibility_key=task["_key"])
    assert stored.due_date == submitted_on + timedelta(days=15)
    m.PlanningCycle.objects.filter(pk=revision.plan.cycle_id).update(deliberation_due_days=5)
    reconcile_responsibilities({approver.pk})
    stored.refresh_from_db()
    assert stored.due_date == submitted_on + timedelta(days=5)
    m.ICTPlanRevision.objects.filter(pk=revision.pk).update(
        submitted_at=revision.submitted_at - timedelta(days=3)
    )
    planning.decide_plan_revision(revision, approver, **_decision("DECISION"))
    # The same recorder deliberates the final draft: it is still told of the new stage.
    assert Notification.objects.filter(
        recipient=approver, dedup_key__startswith=f"planning-plan-stage:{revision.pk}:REVIEW:"
    ).exists()
    # The final draft counts from the appraisal decision, not from the earlier submission.
    appraisal = revision.decisions.get(gate="COMMITTEE_APPRAISAL")
    reconcile_responsibilities({approver.pk})
    stored.refresh_from_db()
    assert stored.due_date == timezone.localdate(appraisal.created_at) + timedelta(days=5)
    assert stored.due_date != submitted_on - timedelta(days=3) + timedelta(days=5)
    # Work plan and needs inventory deliberations count from their own submission.
    foundation = revision.plan.cycle.current_foundation
    m.PlanningFoundationRevision.objects.filter(pk=foundation.pk).update(
        state="INVENTORY_REVIEW", submitted_at=revision.submitted_at, decision_recorder=approver
    )
    tasks = collect_open_responsibilities(approver, include_internal=True)["tasks"]
    task = next(item for item in tasks if item["_key"].endswith(f"planning-foundation:{foundation.pk}"))
    assert task["due_date"] == submitted_on + timedelta(days=5)
    # The base revision tells the rounds of one cycle apart (R6-PLAN-08).
    assert str(task["title"]) == (
        f"Deliberate on the inventory of needs: {foundation.cycle.code} · revision {foundation.revision}"
    )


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
    need = assessment.solution.needs.get().inventory_item
    value.save_record(planning_case[0], need, {"essential_requirements": "Additional continuity requirement"})
    assessment.refresh_from_db()
    assert assurance.assessment_issues(assessment, current=True)
    assert assessment.snapshot == original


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
        "budget_item": action.budget_items.get(fiscal_year=lead.fiscal_year),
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
    with pytest.raises(ValidationError, match="budget of action"):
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


def test_accepted_handover_names_who_accepted_it(planning_case, client):
    from django.urls import reverse

    from governance.services import architecture as arch

    manager = planning_case[0]
    manager.first_name, manager.last_name = "Marta", "Planner"
    manager.save()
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
    assurance.accept_handover(manager, handover)
    client.force_login(manager)
    page = client.get(reverse("management:planning-handover", args=[action.pk])).content.decode()
    assert " · Marta Planner</p>" in page and f" · {manager.username}</p>" not in page
    # The transition realized above shows who confirmed it by name, and nothing when nobody is recorded.
    url = reverse("management:architecture-detail", args=["transitions", transition.pk])
    realized = client.get(url).content.decode()
    assert " · Marta Planner</p>" in realized and f" · {manager.username}</p>" not in realized
    m.ArchitectureTransition.objects.filter(pk=transition.pk).update(realized_by=None)
    anonymous = client.get(url).content.decode()
    assert "None" not in anonymous.split("Realization evidence")[1].split("</section>")[0]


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


def test_external_authorities_need_no_user_accounts(planning_case, client):
    import io

    from django.core.files.uploadedfile import SimpleUploadedFile
    from pypdf import PdfWriter

    actor, recorder, cycle, _, _, _, _ = planning_case
    revision, _ = prepared(planning_case)
    body = m.GovernanceBody.objects.create(
        code="PRESIDENT", name="President", mandate="Approve the Tactical Plan"
    )
    # External acts need no member able to record them in the body (R4-PLAN-01).
    cycle.external_decisions = True
    cycle.save()
    assurance.configure_authority(actor, revision.plan, body)
    with pytest.raises(ValidationError, match="differ from the submitter"):
        planning.submit_plan_revision(revision, actor, actor)
    planning.submit_plan_revision(revision, actor, recorder)
    from django.urls import reverse

    client.force_login(actor)
    legacy = client.get(reverse("management:planning-plan-history-register", args=[revision.plan_id]))
    assert list(legacy.context["form"].fields["recorder"].queryset) == [recorder]
    assert "decision_evidence_url" not in legacy.context["form"].fields
    client.force_login(recorder)
    decide = client.get(reverse("management:planning-plan-decide", args=[revision.pk]))
    assert "evidence_url" not in decide.context["form"].fields
    for state in ("APPRAISAL", "REVIEW"):
        output = io.BytesIO()
        writer = PdfWriter()
        writer.add_blank_page(width=595, height=842)
        writer.write(output)
        decision = _decision("EXTERNAL-" + state)
        decision.pop("evidence_url")
        planning.decide_plan_revision(
            revision,
            recorder,
            expected_state=state,
            upload=SimpleUploadedFile("decision.pdf", output.getvalue(), content_type="application/pdf"),
            **decision,
        )
    revision.refresh_from_db()
    assert revision.state == "APPROVED"
    assert revision.decisions.get(gate="FINAL_DRAFT").body_id == body.pk
    assert revision.decisions.get(gate="COMMITTEE_APPRAISAL").body_id == cycle.appraisal_body_id
    assert all(row.recorded_by_id == recorder.pk and row.external for row in revision.decisions.all())
    from pathlib import Path

    from pypdf import PdfReader

    recorder.first_name, recorder.last_name = "Rita", "Recorder"
    recorder.save()
    pdf = planning._render_plan_pdf(revision, public=False)
    Path("/tmp/govtic-architecture-plan.pdf").write_bytes(pdf)
    text = "\n".join(page.extract_text() for page in PdfReader(io.BytesIO(pdf)).pages)
    assert "President" in text and "EXTERNAL-APPRAISAL" in text and "EXTERNAL-REVIEW" in text
    # The deliberation names who recorded it, not their login.
    assert "Recorded by: Rita Recorder" in text and recorder.username not in text


@pytest.mark.django_db
def test_new_cycles_record_internal_decisions_and_external_ones_need_the_pdf():
    from governance.forms import PlanningCycleForm, PlanningDecisionForm

    assert PlanningCycleForm().initial["external_decisions"] is False
    external = PlanningDecisionForm(external=True)
    assert "evidence_url" not in external.fields and external.fields["evidence"].required
    assert "evidence_url" in PlanningDecisionForm().fields


def test_deliberation_date_cannot_be_in_the_future(planning_case):
    from datetime import timedelta

    actor, recorder, *_ = planning_case
    revision, _ = prepared(planning_case)
    planning.submit_plan_revision(revision, actor, recorder)
    revision.refresh_from_db()
    decision = {**_decision("FUTURE"), "decided_on": timezone.localdate() + timedelta(days=1)}
    with pytest.raises(ValidationError) as error:
        planning.decide_plan_revision(revision, recorder, expected_state=revision.state, **decision)
    assert "decided_on" in error.value.message_dict


def test_disabled_architecture_cannot_waive_procurement_analysis(planning_case):
    from core.models import ModuleConfiguration

    revision, assessment = prepared(planning_case)
    assessment.solution.analysis_level = "COMPLETE"
    assessment.solution.save()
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
        # The referral's task stays with the service owner: no other destination takes it over (G14).
        with pytest.raises(ValidationError, match="Preserve the existing referral"):
            assurance.triage(actor, item, "PLANNING", "Actually plan it")
        item.refresh_from_db()
        assert (item.triage, item.triage_service) == (disposition, service)


def test_tactical_plans_share_the_strategic_annual_authorization(unit, other_unit, user_factory):
    from tests.support.planning import (
        _approve_plan,
        _approved_foundation,
        _cycle,
        _revision,
        _strategic_content,
        _tactical_content,
    )

    actor, approver = user_factory(superuser=True), user_factory(superuser=True)
    cycle = _cycle(mode="SEPARATE", manager=actor, approver=approver, suffix="SHARED")
    foundation, need = _approved_foundation(cycle, actor, approver, unit)
    strategic = _revision(cycle.plans.get(kind="STRATEGIC"), foundation, actor)
    objective, indicator = _strategic_content(strategic, actor)
    planning.submit_plan_revision(strategic, actor, approver)
    _approve_plan(strategic, approver, **_decision("STRATEGIC"))
    strategic.refresh_from_db()
    # Each unit's tactical plan may cover the same period.
    first = _revision(_tactical_plan(cycle, unit), foundation, actor, strategic=strategic)
    second_plan = assurance.create_tactical_plan(
        actor, cycle, "SECOND", "Second tactical plan", cycle.final_body, other_unit
    )
    second = _revision(second_plan, foundation, actor, strategic=strategic)
    for revision in (first, second):
        action, budget, _ = _tactical_content(revision, objective, need, actor)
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


def test_a_tactical_plan_counts_against_the_authorization_by_lineage(unit, other_unit, user_factory):
    from tests.support.planning import (
        _approve_plan,
        _approved_foundation,
        _cycle,
        _revision,
        _strategic_content,
        _tactical_content,
    )

    actor, approver = user_factory(superuser=True), user_factory(superuser=True)
    cycle = _cycle(mode="SEPARATE", manager=actor, approver=approver, suffix="LINEAGE")
    foundation, need = _approved_foundation(cycle, actor, approver, unit)
    strategic_plan = cycle.plans.get(kind="STRATEGIC")
    strategic_v1 = _revision(strategic_plan, foundation, actor)
    objective, _ = _strategic_content(strategic_v1, actor)
    planning.submit_plan_revision(strategic_v1, actor, approver)
    _approve_plan(strategic_v1, approver, **_decision("STRAT-V1"))
    strategic_v1.refresh_from_db()
    macro_v1 = strategic_v1.planningactions.get()
    first = _revision(_tactical_plan(cycle, unit), foundation, actor, strategic=strategic_v1)
    action, budget, _ = _tactical_content(first, objective, need, actor)
    action.estimated_cost = budget.planned_amount = 60000
    action.save()
    budget.save()
    planning.submit_plan_revision(first, actor, approver)
    _approve_plan(first, approver, **_decision("FIRST"))

    # A later revision supersedes the macro-action; the in-force detail still names its earlier version.
    strategic_v2 = _revision(strategic_plan, foundation, actor, predecessor=strategic_v1)
    objective_v2, _ = _strategic_content(strategic_v2, actor)
    macro_v2 = strategic_v2.planningactions.get()
    assert macro_v2.predecessor_action_id == macro_v1.pk
    m.ICTPlanRevision.objects.filter(pk=strategic_v1.pk).update(state="SUPERSEDED")
    m.ICTPlanRevision.objects.filter(pk=strategic_v2.pk).update(state="APPROVED")
    m.ICTPlan.objects.filter(pk=strategic_plan.pk).update(current_revision=strategic_v2)
    strategic_v2.refresh_from_db()

    second_plan = assurance.create_tactical_plan(
        actor, cycle, "SECOND", "Second tactical plan", cycle.final_body, other_unit
    )
    second = _revision(second_plan, foundation, actor, strategic=strategic_v2)
    action2, budget2, _ = _tactical_content(second, objective_v2, need, actor)
    action2.estimated_cost = budget2.planned_amount = 60000
    action2.save()
    budget2.save()

    # The other plan's 60000 counts through the earlier version: 120000 over the 100000 authorization.
    assert "Tactical allocations exceed the strategic authorization" in " ".join(
        str(issue) for issue in assurance.strategic_budget_issues(second)
    )
    with pytest.raises(ValidationError, match="exceed the strategic authorization"):
        planning.submit_plan_revision(second, actor, approver)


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


def test_handover_page_uses_shared_fields_and_confirms_the_save(planning_case, client):
    from django.contrib.messages import get_messages
    from django.urls import reverse

    from governance.services import architecture as arch

    manager, *_ = planning_case
    _, _, transition, *_ = investment(planning_case)
    arch.realize(manager, transition, "TI validated the implemented institutional process")
    action = planning_case[-1]
    client.force_login(manager)
    url = reverse("management:planning-handover", args=[action.pk])
    response = client.get(url)
    assert b"form-fields-block" in response.content
    assert f"/plans/{action.plan_revision.plan_id}/" in response.context["back_url"]
    assert response.context["back_url"].endswith(f"#item-{action.pk}")
    values = {
        field.name: field.value() for field in response.context["form"] if field.value() not in (None, "")
    }
    values.update(
        owner=manager.pk,
        support="Service owner",
        knowledge="Operating procedure",
        service_levels="Agreed turnaround",
        monitoring="Monthly approved measurement",
        recovery="Manual procedure",
        acceptance="Business owner accepted delivery",
    )
    response = client.post(url, values)
    assert response.status_code == 302, response.context["form"].errors
    assert [str(message) for message in get_messages(response.wsgi_request)] == ["Handover saved."]


def test_allocations_project_disbursement_on_each_budget_item(planning_case, client):
    manager, *_, action = planning_case
    _, assessment, *_ = investment(planning_case)
    services = action.budget_items.get()
    # The approved plan also funds equipment: the action totals more than the services item.
    [equipment] = m.PlanningBudgetItem.objects.bulk_create(
        [
            m.PlanningBudgetItem(
                plan_revision_id=action.plan_revision_id,
                action=action,
                fiscal_year=services.fiscal_year,
                category="Equipment",
                planned_amount=Decimal("40000"),
            )
        ]
    )
    over = procurement(planning_case, assessment, amount=services.planned_amount + 1, budget_item=services)
    assert (over.allocations.get().action, over.allocations.get().fiscal_year) == (
        action,
        services.fiscal_year,
    )
    assert any(
        f"{services.category} budget of action" in issue for issue in assurance.procurement_issues(over)
    )

    client.force_login(manager)
    response = client.post(
        "/api/v1/management/planning/procurement-allocations/",
        {
            "procurement": str(over.pk),
            "assessment": str(assessment.pk),
            "budget_item": str(equipment.pk),
            "fiscal_year": 1999,
            "amount": "1000",
            "scope": "Approved implementation",
        },
        content_type="application/json",
    )
    assert response.status_code == 201, response.content
    assert (response.json()["action"], response.json()["fiscal_year"]) == (
        str(action.pk),
        equipment.fiscal_year,
    )

    split = procurement(planning_case, assessment, amount=services.planned_amount, budget_item=services)
    assurance.save_allocation(
        manager,
        m.PlanningProcurementAllocation(),
        {
            "procurement": split,
            "assessment": assessment,
            "budget_item": equipment,
            "amount": 40000,
            "scope": "Approved implementation",
        },
    )
    assert not [issue for issue in assurance.procurement_issues(split) if "budget of action" in issue]

    # An allocation recorded per action and year waits for its distribution among the items.
    m.PlanningProcurementAllocation.objects.filter(procurement=split, budget_item=equipment).update(
        budget_item=None
    )
    assert any("Distribute the allocation" in issue for issue in assurance.procurement_issues(split))


def test_contracts_commit_within_their_procurement_projection(planning_case):
    manager, *_, need, revision, action = planning_case
    _, assessment, *_ = investment(planning_case)
    item = action.budget_items.get()
    record = procurement(planning_case, assessment, amount=60000)
    value.save_record(manager, record, {"state": "SELECTION"})
    supplier = m.Supplier.objects.create(legal_name="Awarded supplier")
    contract = m.Contract.objects.create(
        number="PROJ-1", year=2026, object="Service", supplier=supplier, unit=need.unit
    )
    m.ProcurementLot.objects.filter(procurement=record).update(state="AWARDED", contract=contract)

    def commit(amount, reference):
        return m.FinancialEntry.objects.create(
            contract=contract,
            entry_type="COMMITMENT",
            reference=reference,
            amount=Decimal(amount),
            occurred_on=timezone.localdate(),
            fiscal_year=item.fiscal_year,
            budget_item=item,
        )

    # The item allows 100000, but the procurement projected 60000 on it.
    with pytest.raises(ValidationError, match="procurement projected"):
        commit("60000.01", "NE-OVER")
    commit("60000", "NE-1")

    # A revision cannot cut the item below what procurements past supplier selection projected.
    revised = planning.create_plan_revision(revision.plan, manager)
    m.PlanningBudgetItem.objects.filter(plan_revision=revised).update(planned_amount=Decimal("59999"))
    issues = assurance.committed_budget_issues(revised)
    assert any("projected by procurements" in issue for issue in issues)
    assert any("already committed" in issue for issue in issues)

    # An allocation awaiting distribution leaves the item's amount as the only limit.
    m.PlanningProcurementAllocation.objects.filter(procurement=record).update(budget_item=None)
    commit("1000", "NE-2")


def test_procurement_in_selection_survives_a_new_plan_revision(planning_case):
    manager = planning_case[0]
    revision, assessment, *_ = investment(planning_case)
    record = procurement(planning_case, assessment)
    value.save_record(manager, record, {"state": "SELECTION"})
    authorized = "A current approved tactical or consolidated plan must authorize the acquisition."
    assert authorized not in assurance.procurement_issues(record)

    replacement = planning.create_plan_revision(revision.plan, manager)
    m.ICTPlanRevision.objects.filter(pk=revision.pk).update(state="SUPERSEDED")
    m.ICTPlanRevision.objects.filter(pk=replacement.pk).update(state="APPROVED")
    m.ICTPlan.objects.filter(pk=revision.plan_id).update(current_revision=replacement)
    assert authorized not in assurance.procurement_issues(record)

    # Dropping the action from the revision in force withdraws the authorization.
    m.PlanningAction.objects.filter(plan_revision=replacement).update(predecessor_action=None)
    assert authorized in assurance.procurement_issues(record)


def test_procurement_projections_and_other_commitments_share_the_item(planning_case):
    manager, *_, need, revision, action = planning_case
    _, assessment, *_ = investment(planning_case)
    item = action.budget_items.get()
    selected = procurement(planning_case, assessment, amount=60000)
    value.save_record(manager, selected, {"state": "SELECTION"})
    appropriation = m.BudgetAppropriation.objects.create(
        fiscal_year=item.fiscal_year,
        unit=need.unit,
        code="IT-RES",
        name="IT",
        initial_amount=Decimal("500000"),
    )
    m.PlanningBudgetItem.objects.filter(pk=item.pk).update(appropriation=appropriation)
    item.refresh_from_db()
    supplier = m.Supplier.objects.create(legal_name="Direct supplier")

    def direct(amount, reference):
        return m.FinancialEntry.objects.create(
            supplier=supplier,
            description="Licences",
            budget_item=item,
            entry_type="COMMITMENT",
            amount=Decimal(amount),
            reference=reference,
            occurred_on=timezone.localdate(),
            fiscal_year=item.fiscal_year,
        )

    # The item allows 100000; the procurement in supplier selection reserves 60000 of it.
    with pytest.raises(ValidationError, match="procurements in supplier selection"):
        direct("40000.01", "NE-OVER")
    direct("40000", "NE-1")

    # A new procurement finds the item used by the projection and the direct expense.
    other = procurement(planning_case, assessment, amount=1)
    assert any("budget of action" in issue for issue in assurance.procurement_issues(other))

    # A wrong allocation is removed while the procurement prepares, and kept after selection.
    assurance.delete_allocation(manager, other.allocations.get())
    assert not other.allocations.exists()
    with pytest.raises(ValidationError, match="after supplier selection"):
        assurance.delete_allocation(manager, selected.allocations.get())


@pytest.mark.locale("en")
def test_resources_name_the_budget_block_and_say_what_the_strategy_authorizes(client, unit, user_factory):
    from django.urls import reverse

    from core.localization import format_money
    from tests.support.planning import (
        _approve_plan,
        _approved_foundation,
        _cycle,
        _revision,
        _strategic_content,
        _tactical_content,
    )

    actor, approver = user_factory(superuser=True), user_factory(superuser=True)
    cycle = _cycle(mode="SEPARATE", manager=actor, approver=approver, suffix="LIMITS")
    foundation, need = _approved_foundation(cycle, actor, approver, unit)
    strategic = _revision(cycle.plans.get(kind="STRATEGIC"), foundation, actor)
    objective, _ = _strategic_content(strategic, actor)
    macro = strategic.planningactions.get()
    ceiling = macro.budget_items.get()
    ceiling.delete()
    actor.set_unusable_password()  # an SSO account: no local MFA enrollment
    actor.save(update_fields=["password"])
    client.force_login(actor)

    # The pending item names the Budget block and opens its form with the action chosen (R4-PLAN-02).
    (issue,) = [issue for issue in assurance.action_submission_issues(macro) if "budget item" in issue]
    assert (
        str(issue)
        == f"Add at least one budget item per year (zero allowed) for strategic action {macro.code}."
    )
    assert issue.url == (
        reverse("management:planning-content-create", args=["budget", strategic.pk]) + f"?action={macro.pk}"
    )
    response = client.get(issue.url)
    assert response.status_code == 200, (response.status_code, response.get("Location"))
    assert str(response.context["form"].initial["action"]) == str(macro.pk)

    ceiling = m.PlanningBudgetItem.objects.create(
        plan_revision=strategic,
        action=macro,
        fiscal_year=ceiling.fiscal_year,
        category=ceiling.category,
        planned_amount=ceiling.planned_amount,
    )
    planning.submit_plan_revision(strategic, actor, approver)
    _approve_plan(strategic, approver, **_decision("STRATEGIC"))
    strategic.refresh_from_db()
    tactical = _revision(_tactical_plan(cycle, unit), foundation, actor, strategic=strategic)
    action, _, _ = _tactical_content(tactical, objective, need, actor)

    # The tactical budget says what the strategic plan authorizes for its year before saving.
    url = reverse("management:planning-content-create", args=["budget", tactical.pk])
    form = client.get(f"{url}?action={action.pk}").context["form"]
    assert form.fields["planned_amount"].help_text == (
        f"Authorized in the strategic plan for {ceiling.fiscal_year}: {format_money(ceiling.planned_amount)}."
    )
    # With limits recorded, the person-days estimate is marked before the plan check asks for it.
    edit = reverse("management:planning-content-edit", args=["action", tactical.pk, action.pk])
    help_text = client.get(edit).context["form"].fields["estimated_person_days"].help_text
    assert "Required to submit the plan." in str(help_text)

    # "Overcommitted" says why, with the capacity other approved plans already take.
    m.PlanningAction.objects.filter(pk=action.pk).update(estimated_person_days=Decimal("500"))
    page = client.get(
        reverse("management:planning-tactical-detail", args=[tactical.plan_id]),
        {"tab": "plan", "revision": tactical.pk, "section": "resources"},
    ).content.decode()
    (row,) = value.resource_position(tactical)
    assert "Other approved plans" in page
    assert (
        f"Planned person-days ({row['allocated_days']}) plus other approved plans "
        f"({row['other_approved_days']}) exceed the {row['capacity']} available." in page
    )


@pytest.mark.locale("en")
def test_a_deliberation_form_marks_its_pdf_or_url_evidence_once(planning_case, client):
    from django.urls import reverse

    manager, approver, *_ = planning_case
    revision, _ = prepared(planning_case)
    planning.submit_plan_revision(revision, manager, approver)
    client.force_login(approver)

    page = client.get(reverse("management:planning-plan-decide", args=[revision.pk]))

    # Neither field is required alone, so the pair carries one help before the refusal (R4-PLAN-03).
    assert page.context["form"].fields["evidence"].help_text == (
        "Required: the minutes' PDF or URL (one of the two)."
    )
    assert page.content.decode().count("Required: the minutes&#x27; PDF or URL (one of the two).") == 1


@pytest.mark.locale("en")
def test_a_follower_sync_leaves_the_decider_task_and_its_history_alone(
    planning_case, django_capture_on_commit_callbacks
):
    from work.models import Task, TaskKind
    from work.reconciliation import reconcile_responsibilities

    manager, approver, *_ = planning_case
    revision, _ = prepared(planning_case)
    reconcile_responsibilities({manager.pk})
    with django_capture_on_commit_callbacks(execute=True):
        planning.submit_plan_revision(revision, manager, approver)

    # Each request syncs its own users: the coordinator only follows what the recorder decides.
    for users in ({approver.pk}, {manager.pk}, {approver.pk}, {manager.pk}):
        reconcile_responsibilities(users)
    task = Task.objects.get(source_snapshot__responsibility_key__endswith=f"planning-revision:{revision.pk}")
    assert (task.assignee, task.kind, str(task.title)) == (
        approver,
        TaskKind.REVIEW,
        f"Appraise the plan draft: {revision.plan.code} · revision {revision.revision}",
    )
    # One handover, logged once (R4-PLAN-06): not flipped to a follow-up and back on every sync.
    assert task.activities.filter(event_type="SOURCE_REASSIGNED").count() == 1
    assert {manager.pk, approver.pk} <= set(task.source_snapshot["participant_ids"])


def test_a_complete_analysis_with_one_alternative_asks_why_before_consolidating(planning_case):
    from django.urls import reverse

    from governance.services.planning_solutions import _solution_issues

    _, assessment, *_ = investment(planning_case, approve=False)
    solution = assessment.solution
    solution.options.exclude(pk=assessment.option_id).delete()
    assert not assurance.assessment_issues(assessment)
    # Asked of the assessment, linking the field, not only refused when choosing (R13-PLAN-01).
    m.PlanningSolution.objects.filter(pk=solution.pk).update(single_option_reason="")
    assessment.refresh_from_db()
    (issue,) = [
        issue for issue in assurance.assessment_issues(assessment) if "only one is viable" in str(issue)
    ]
    assert issue.url == (
        reverse("management:planning-value-edit", args=["solutions", solution.pk])
        + "#id_single_option_reason"
    )
    # A goal without an indicator target is named and leads to its form (R13-PLAN-03).
    goal = solution.goals.first()
    goal.indicator_commitments.clear()
    (issue,) = [issue for issue in _solution_issues(solution) if goal.code in str(issue)]
    assert str(issue) == f"Link an indicator, target value and deadline to goal {goal.code}."
    assert issue.url == reverse(
        "management:planning-content-edit", args=["goal", goal.plan_revision_id, goal.pk]
    )


def test_consolidation_refuses_a_single_unexplained_alternative_in_a_complete_analysis(planning_case):
    _, assessment, *_ = investment(planning_case, approve=False)
    solution = assessment.solution
    solution.options.exclude(pk=assessment.option_id).delete()
    m.PlanningSolution.objects.filter(pk=solution.pk).update(single_option_reason="")
    with pytest.raises(ValidationError, match="only one is viable"):
        assurance.complete_assessment(planning_case[0], assessment)


def test_an_assessment_offers_its_own_target_scenario_beside_other_solutions_ones(planning_case, client):
    from django.urls import reverse

    _, assessment, *_ = investment(planning_case, approve=False)
    solution, scenario = assessment.solution, assessment.scenario
    client.force_login(planning_case[0])
    # Another assessment of the revision sees the scenario named by the solution using it, and may still
    # create its own (R14-PLAN-01).
    create = reverse("management:planning-assessment-create", args=[assessment.plan_revision_id])
    response = client.get(create, {"solution": solution.pk})
    labels = dict(response.context["form"].fields["scenario"].choices)
    assert labels[scenario.pk] == f"{scenario} — {solution.code}"
    assert "Create the target scenario" in response.content.decode()
    # Its own assessment lists it plainly.
    edit = reverse("management:planning-assessment-edit", args=[assessment.plan_revision_id, assessment.pk])
    assert dict(client.get(edit).context["form"].fields["scenario"].choices)[scenario.pk] == str(scenario)
    # Without a scenario, the pendency leads to the form that creates it.
    m.PlanningSolutionAssessment.objects.filter(pk=assessment.pk).update(scenario=None)
    assessment.refresh_from_db()
    (issue,) = [issue for issue in assurance.assessment_issues(assessment) if "target architecture" in issue]
    assert issue.url == edit


def test_a_scenario_label_names_only_the_solutions_the_reader_may_see(planning_case, client, user_factory):
    from django.urls import reverse

    from core.access_control import granular_codes_for_capability
    from core.models import AccessRole, Capability, CapabilityCode
    from governance.services import planning_solutions as solutions
    from tests.support.planning_workspace import add_team_member

    manager, _, cycle, _, need, revision, _ = planning_case
    _, assessment, *_ = investment(planning_case, approve=False)
    scenario = assessment.scenario
    # The other assessment belongs to a solution of a restricted demand (R12 review).
    restricted_demand = m.PlanningDemand.objects.create(
        unit=need.unit,
        owner=manager,
        requester=manager,
        title="Confidential restructuring",
        category=need.category,
        description="Sensitive restructuring need.",
        justification="Confidential.",
        expected_outcome="Restructured service.",
        visibility="RESTRICTED",
    )
    restricted_need = m.PlanningNeed.objects.create(
        campaign=need.campaign,
        code="NEC-HIDDEN",
        unit=need.unit,
        requester=manager,
        category=need.category,
        title="Confidential restructuring",
        description="Sensitive restructuring need.",
        justification="Confidential.",
        expected_outcome="Restructured service.",
        alignment_rationale="Confidential.",
        inventory_item=restricted_demand,
        visibility="RESTRICTED",
        state="ACCEPTED",
    )
    hidden = solutions.save_solution(
        manager,
        m.PlanningSolution(),
        {
            "plan_revision": revision,
            "code": "SOL-HIDDEN",
            "title": "Restricted response",
            "description": "Restricted scope",
            "owner": manager,
            "unit": need.unit,
            "needs": [restricted_need],
            "analysis_reason": "Sensitive analysis",
            "visibility": "RESTRICTED",
        },
    )
    choice = m.PlanningSolutionOption.objects.create(
        solution=hidden,
        title="Only option",
        approach="NO_CHANGE",
        description="Keeps the current service.",
        expected_benefit="Continuity",
        risks="Managed",
        person_days=1,
        assumptions="Documented",
    )
    assurance.save_assessment(
        manager,
        m.PlanningSolutionAssessment(),
        {
            "plan_revision": revision,
            "solution": hidden,
            "option": choice,
            "scenario": scenario,
            "requirements": "Restructuring requirements",
            "catalog_analysis": "Alternatives assessed",
            "conclusion": "GAP",
            "dimensions": {
                key: {"applicable": True, "conclusion": "Done", "evidence": "Evidence"}
                for key in assurance.DIMENSIONS
            },
        },
    )

    role = AccessRole.objects.create(code="PLAN_TEAM", name="Plan team member")
    role.capabilities.add(
        *Capability.objects.filter(
            code__in={
                *granular_codes_for_capability(CapabilityCode.PLANNING_MANAGE),
                *granular_codes_for_capability(CapabilityCode.ARCHITECTURE_MANAGE),
            }
        )
    )
    edit = reverse("management:planning-assessment-edit", args=[revision.pk, assessment.pk])
    editor = user_factory(role=role, unit=None)
    add_team_member(cycle, editor)
    client.force_login(editor)
    labels = dict(client.get(edit).context["form"].fields["scenario"].choices)
    assert labels[scenario.pk] == str(scenario)

    # The restricted demand's requester sees the solution's code.
    requester = user_factory(role=role, unit=None)
    add_team_member(cycle, requester)
    m.PlanningDemand.objects.filter(pk=restricted_demand.pk).update(requester=requester)
    client.force_login(requester)
    labels = dict(client.get(edit).context["form"].fields["scenario"].choices)
    assert labels[scenario.pk] == f"{scenario} — {hidden.code}"


def test_an_allocation_checks_the_procurement_state_under_its_lock(planning_case):
    manager, *_, action = planning_case
    _, assessment, *_ = investment(planning_case)
    services = action.budget_items.get()
    [equipment] = m.PlanningBudgetItem.objects.bulk_create(
        [
            m.PlanningBudgetItem(
                plan_revision_id=action.plan_revision_id,
                action=action,
                fiscal_year=services.fiscal_year,
                category="Equipment",
                planned_amount=Decimal("40000"),
            )
        ]
    )
    record = procurement(planning_case, assessment, amount=60000, budget_item=services)
    stale = m.PlanningProcurement.objects.get(pk=record.pk)  # what the form or serializer loaded
    value.save_record(manager, record, {"state": "SELECTION"})  # committed while this one waited
    with pytest.raises(ValidationError, match="Preserve the authorized allocation"):
        assurance.save_allocation(
            manager,
            m.PlanningProcurementAllocation(),
            {
                "procurement": stale,
                "assessment": assessment,
                "budget_item": equipment,
                "amount": Decimal("1000"),
                "scope": "Approved implementation",
            },
        )
    assert record.allocations.count() == 1


def test_a_pending_allocation_is_distributed_before_supplier_selection(planning_case):
    manager, *_ = planning_case
    _, assessment, *_ = investment(planning_case)
    record = procurement(planning_case, assessment)
    # What the upgrade left behind: an allocation per action and year, not yet on a budget item.
    m.PlanningProcurementAllocation.objects.filter(procurement=record).update(budget_item=None)
    with pytest.raises(ValidationError, match="Distribute the allocation"):
        value.save_record(manager, record, {"state": "SELECTION"})
    record.refresh_from_db()
    assert record.state == "PLANNED"
    # Procurements already under supplier selection keep it as authorized.
    m.PlanningProcurement.objects.filter(pk=record.pk).update(state="SELECTION")
    record.refresh_from_db()
    assert not any("Distribute" in issue for issue in assurance.procurement_issues(record))


def test_the_plan_gate_ignores_appropriations_with_the_finance_module_off(planning_case, unit):
    from core.models import ModuleConfiguration

    *_, revision, _ = planning_case
    item = revision.planningbudgetitems.get()
    appropriation = m.BudgetAppropriation.objects.create(
        fiscal_year=item.fiscal_year,
        unit=unit,
        code="IT-01",
        name="IT services",
        initial_amount=item.planned_amount - 1,
    )
    m.PlanningBudgetItem.objects.filter(pk=item.pk).update(appropriation=appropriation)
    assert any("exceed appropriation" in str(issue) for issue in assurance.plan_issues(revision))
    ModuleConfiguration.objects.update_or_create(pk=1, defaults={"disabled_keys": ["finance"]})
    assert not any("exceed appropriation" in str(issue) for issue in assurance.plan_issues(revision))


def test_handover_prefills_single_service_enforces_rbac_and_shows_blockers(
    planning_case, client, user_factory
):
    from django.urls import reverse

    from core.access_control import granular_codes_for_capability
    from core.models import AccessRole, Capability, CapabilityCode, Role, RoleAssignment
    from governance.services import architecture as arch

    manager, _, _, _, _, revision, action = planning_case
    service = m.Service.objects.create(
        name="Portal Service",
        service_type=m.ServiceType.BUSINESS,
        description="Operational service",
        unit=action.execution_unit,
    )
    action.services.add(service)
    _, _, transition, *_ = investment(planning_case)
    operational_owner = user_factory(role=Role.VIEWER, unit=action.execution_unit)
    service_role = AccessRole.objects.create(code="HANDOVER_SERVICE_OWNER", name="Handover service owner")
    service_role.capabilities.set(
        Capability.objects.filter(code__in=granular_codes_for_capability(CapabilityCode.SERVICES_MANAGE))
    )
    RoleAssignment.objects.create(user=operational_owner, role=service_role, unit=action.execution_unit)

    url = reverse("management:planning-handover", args=[action.pk])
    client.force_login(manager)
    initial_page = client.get(url)
    assert initial_page.status_code == 200
    assert initial_page.context["form"].initial["service"] == service.pk
    assert initial_page.context["can_save"]
    assert not initial_page.context["handover_blockers"]

    m.ICTPlanRevision.objects.filter(pk=revision.pk).update(state="APPROVED")
    revision.refresh_from_db()
    handover = assurance.save_handover(
        manager,
        m.PlanningOperationalHandover(),
        {
            "action": action,
            "owner": operational_owner,
            "service": service,
            "support": "Service desk L2",
            "knowledge": "Runbook published",
            "service_levels": "SLA 99.9%",
            "monitoring": "Dashboard alerts",
            "recovery": "Restore drill verified",
            "acceptance": "Ops ready",
        },
    )

    client.force_login(operational_owner)
    blocked_page = client.get(url)
    blocked_html = blocked_page.content.decode()
    assert not blocked_page.context["can_save"]
    assert blocked_page.context["can_accept"]
    assert blocked_page.context["handover_blockers"]
    assert all(field.field.disabled for field in blocked_page.context["form"])
    assert 'aria-describedby="handover-accept-blockers"' in blocked_html

    arch.realize(manager, transition, "TI validated the implemented institutional process")
    ready_page = client.get(url)
    ready_html = ready_page.content.decode()
    assert not ready_page.context["handover_blockers"]
    assert 'name="accept" value="1"' in ready_html

    response = client.post(url, {"accept": "1"})
    assert response.status_code == 302
    handover.refresh_from_db()
    assert handover.accepted_by_id == operational_owner.pk
    assert handover.accepted_at is not None


def test_procurement_issues_detects_assessment_option_mismatch_without_mutating_solution(planning_case):
    from governance.services import planning as planning_service
    from governance.services import planning_solutions as solutions
    from tests.support.planning import _approve_plan, _decision

    manager, approver, *_ = planning_case
    revision, assessment, _transition, _existing, _baseline = investment(planning_case, approve=False)
    solution = assessment.solution
    opt1 = solution.selected_option
    opt2 = solutions.save_option(
        manager,
        m.PlanningSolutionOption(),
        {
            "solution": solution,
            "title": "Alternative two",
            "approach": "BUY",
            "description": "Acquire alternative",
            "expected_benefit": "Redundancy",
            "risks": "Delivery",
            "person_days": 5,
            "assumptions": "Vendor quote",
        },
    )
    assessment = assurance.save_assessment(
        manager,
        assessment,
        {
            "option": opt2,
            "scenario": assessment.scenario,
            "elements": list(assessment.elements.all()),
            "conclusion": "GAP",
            "procurement_scope": "Acquire alternative scope",
            "dimensions": assessment.dimensions,
        },
    )
    assurance.complete_assessment(manager, assessment)
    # assessment_definition must not mutate solution.selected_option in memory.
    assurance.assessment_definition(assessment)
    assert solution.selected_option_id == opt1.pk

    # Re-align assessment to opt1 so the plan approves cleanly, then introduce a selection mismatch.
    assessment = assurance.save_assessment(
        manager,
        assessment,
        {
            "option": opt1,
            "scenario": assessment.scenario,
            "elements": list(assessment.elements.all()),
            "conclusion": "GAP",
            "procurement_scope": "Acquire alternative scope",
            "dimensions": assessment.dimensions,
        },
    )
    assurance.complete_assessment(manager, assessment)
    planning_service.submit_plan_revision(revision, manager, approver)
    _approve_plan(revision, approver, **_decision("ATA-E2B1"))
    record = procurement(planning_case, assessment)
    m.PlanningSolution.objects.filter(pk=solution.pk).update(state="SELECTED", selected_option=opt2)
    issues = assurance.procurement_issues(record)
    assert "The chosen alternative needs its own consolidated assessment." in issues


def test_assessment_create_with_malformed_solution_id_returns_404(planning_case, client):
    from django.urls import reverse

    manager, *_, revision, _ = planning_case
    client.force_login(manager)
    url = reverse("management:planning-assessment-create", args=[revision.pk]) + "?solution=not-a-uuid"
    assert client.get(url).status_code == 404


def test_institutional_cycle_team_denies_unit_scoped_contributor(planning_case, unit, user_factory):
    from django.core.exceptions import PermissionDenied

    from core.access_control import granular_codes_for_capability
    from core.models import AccessRole, Capability, CapabilityCode, Role, RoleAssignment
    from governance.services import planning_access
    from tests.support.planning import _cycle, _revision
    from tests.support.planning_workspace import add_team_member

    manager, approver, *_ = planning_case
    inst_cycle = _cycle(mode="CONSOLIDATED", manager=manager, approver=approver, suffix="INST-B6")
    contrib = user_factory(role=Role.VIEWER, unit=unit)
    role = AccessRole.objects.create(code="UNIT_CONTRIB_B6", name="Unit contributor")
    role.capabilities.add(
        *Capability.objects.filter(code__in=granular_codes_for_capability(CapabilityCode.PLANNING_CONTRIBUTE))
    )
    RoleAssignment.objects.create(user=contrib, role=role, unit=unit)
    add_team_member(inst_cycle, contrib, role="COLLABORATOR")
    today = timezone.localdate()
    foundation = m.PlanningFoundationRevision.objects.create(
        cycle=inst_cycle,
        revision=1,
        methodology="Method",
        organizational_strategies="Strategy",
        work_plan="Work plan",
        work_start=today,
        work_end=today + timedelta(days=30),
        created_by=manager,
    )
    inst_rev = _revision(inst_cycle.plans.get(), foundation, manager)
    with pytest.raises(PermissionDenied):
        planning_access.team(contrib, inst_rev)
