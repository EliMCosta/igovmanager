from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

import pytest
from django.core.exceptions import ValidationError
from django.urls import reverse
from django.utils import timezone

from core.models import AuditEvent, Notification, Role, RoleAssignment
from governance.models import (
    ContinuityExercise,
    ContinuityPlan,
    Contract,
    EvaluationState,
    ExerciseOutcome,
    ReferenceValueKind,
    Service,
    ServiceType,
    Supplier,
    SupplierEvaluation,
)
from governance.services.oversight import (
    approve_continuity_plan,
    approve_supplier_evaluation,
    cancel_continuity_exercise,
    complete_continuity_exercise,
    complete_supplier_action,
    retire_continuity_plan,
    return_continuity_plan,
    submit_continuity_plan,
    submit_supplier_evaluation,
)
from governance.services.responsibilities import collect_open_responsibilities
from tests.support.governance_oversight import reference as reference
from tests.support.planning_helpers import plan_execution as plan_execution
from tests.support.portfolio import product as product


@pytest.mark.django_db
def test_returned_continuity_plan_remains_in_submitter_tasks(unit, user_factory):
    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    submitter = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    reviewer = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    service = Service.objects.create(
        name="Service with returned plan",
        service_type=ServiceType.TECHNICAL,
        description="Technical service",
        unit=unit,
    )
    plan = ContinuityPlan.objects.create(
        code="PC-RETURN",
        title="Plan returned to the submitter",
        service=service,
        unit=unit,
        owner=owner,
        strategy=reference(ReferenceValueKind.CONTINUITY_STRATEGY, "RESTORE"),
        activation_criteria="Critical interruption.",
        recovery_procedure="Restore and validate.",
        communication_plan="Notify managers.",
        next_review=timezone.localdate() + timedelta(days=180),
    )
    submit_continuity_plan(plan, submitter, reviewer)
    return_continuity_plan(plan, reviewer, reason="Detail the recovery procedure.")

    tasks = collect_open_responsibilities(submitter, raw_domain="continuidade")["tasks"]

    assert [(item["url"], item["state"]) for item in tasks] == [
        (reverse("management:continuity-detail", args=[plan.pk]), "Fix and resend")
    ]


@pytest.mark.django_db
def test_continuity_exercise_and_supplier_evaluation(client, unit, user_factory):
    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    approver = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    service = Service.objects.create(
        name="Authentication",
        service_type=ServiceType.TECHNICAL,
        description="Technical service",
        unit=unit,
        rto_hours=4,
        rpo_hours=2,
    )
    plan = ContinuityPlan.objects.create(
        code="PC-1",
        title="Authentication recovery",
        service=service,
        unit=unit,
        owner=owner,
        strategy=reference(ReferenceValueKind.CONTINUITY_STRATEGY, "RESTORE"),
        activation_criteria="Unavailability longer than 30 minutes.",
        recovery_procedure="Restore and validate.",
        communication_plan="Notify managers.",
        next_review=timezone.localdate() + timedelta(days=180),
    )
    submit_continuity_plan(plan, owner, approver)
    approve_continuity_plan(plan, approver)
    plan.refresh_from_db()
    assert plan.status == "APPROVED"
    plan_execution(continuity=plan)
    exercise = ContinuityExercise.objects.create(
        plan=plan,
        exercise_type=reference(ReferenceValueKind.EXERCISE_TYPE, "TECHNICAL"),
        scheduled_for=timezone.localdate(),
        occurred_on=timezone.localdate(),
        led_by=owner,
        outcome=ExerciseOutcome.SUCCESS,
        achieved_rto_hours=Decimal("3.50"),
        achieved_rpo_hours=Decimal("2.50"),
    )
    assert exercise.met_rto is True
    assert exercise.met_rpo is False
    plan.recovery_procedure = "Revised procedure."
    plan.save()
    plan.refresh_from_db()
    assert plan.status == "REVIEW_REQUIRED"
    assert plan.approved_by == approver  # the last approval, which the review compares with

    supplier = Supplier.objects.create(legal_name="Evaluated Supplier")
    Contract.objects.create(number="9", year=2026, object="Service", supplier=supplier, unit=unit)
    evaluation = SupplierEvaluation.objects.create(
        supplier=supplier,
        unit=unit,
        period_start=timezone.localdate() - timedelta(days=30),
        period_end=timezone.localdate(),
        evaluator=owner,
        quality_score=5,
        timeliness_score=4,
        support_score=3,
        compliance_score=4,
        findings="Adequate service.",
    )
    client.force_login(approver)
    rejected_delete = client.delete(f"/api/v1/management/suppliers/assessments/{evaluation.pk}/")
    assert rejected_delete.status_code == 403
    assert SupplierEvaluation.objects.filter(pk=evaluation.pk).exists()
    assert evaluation.overall_score == Decimal("4.00")
    submit_supplier_evaluation(evaluation, owner, approver)
    approve_supplier_evaluation(evaluation, approver)
    evaluation.refresh_from_db()
    assert evaluation.state == EvaluationState.APPROVED
    client.force_login(owner)
    assert client.get(reverse("management:continuity-detail", args=[plan.pk])).status_code == 200
    assert client.get(reverse("management:supplier-evaluation-list")).status_code == 200


@pytest.mark.django_db
def test_continuity_exercise_completion_hides_rto_rpo_for_product_plan(client, unit, user_factory):
    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    approver = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    prod = product(unit, owner)
    plan = ContinuityPlan.objects.create(
        code="PC-PROD",
        title="Product recovery",
        product=prod,
        unit=unit,
        owner=owner,
        strategy=reference(ReferenceValueKind.CONTINUITY_STRATEGY, "RESTORE"),
        activation_criteria="Unavailability longer than 30 minutes.",
        recovery_procedure="Restore and validate.",
        communication_plan="Notify managers.",
        next_review=timezone.localdate() + timedelta(days=180),
    )
    submit_continuity_plan(plan, owner, approver)
    approve_continuity_plan(plan, approver)
    plan_execution(continuity=plan)
    exercise = ContinuityExercise.objects.create(
        plan=plan,
        exercise_type=reference(ReferenceValueKind.EXERCISE_TYPE, "TECHNICAL"),
        scheduled_for=timezone.localdate(),
        led_by=owner,
    )
    client.force_login(owner)
    complete_url = reverse("management:continuity-exercise-complete", args=[exercise.pk])
    response = client.get(complete_url)
    assert response.status_code == 200
    assert "achieved_rto_hours" not in response.context["form"].fields
    assert "achieved_rpo_hours" not in response.context["form"].fields

    response = client.post(
        complete_url,
        {
            "outcome": "SUCCESS",
            "occurred_on": timezone.localdate().isoformat(),
            "findings": "",
            "corrective_actions": "",
        },
    )
    assert response.status_code == 302
    exercise.refresh_from_db()
    assert exercise.outcome == "SUCCESS"
    assert exercise.achieved_rto_hours is None
    assert exercise.achieved_rpo_hours is None

    detail = client.get(reverse("management:continuity-detail", args=[plan.pk])).content.decode()
    thead = detail.split("<thead>")[1].split("</thead>")[0]
    assert thead.count("</th>") == 4


@pytest.mark.django_db
def test_exercise_lead_gets_a_task_until_the_exercise_is_done(unit, user_factory):
    from work.models import Task

    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    approver = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    lead = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    plan = ContinuityPlan.objects.create(
        code="PC-LEAD",
        title="Product recovery led by another person",
        product=product(unit, owner),
        unit=unit,
        owner=owner,
        strategy=reference(ReferenceValueKind.CONTINUITY_STRATEGY, "RESTORE"),
        activation_criteria="Unavailability longer than 30 minutes.",
        recovery_procedure="Restore and validate.",
        communication_plan="Notify managers.",
        next_review=timezone.localdate() + timedelta(days=180),
    )
    submit_continuity_plan(plan, owner, approver)
    approve_continuity_plan(plan, approver)
    plan_execution(continuity=plan)
    scheduled_for = timezone.localdate() + timedelta(days=7)
    exercise = ContinuityExercise.objects.create(
        plan=plan,
        exercise_type=reference(ReferenceValueKind.EXERCISE_TYPE, "TECHNICAL"),
        scheduled_for=scheduled_for,
        led_by=lead,
    )

    task = Task.objects.get(source_object_id=str(exercise.pk))
    assert (task.assignee, task.status, task.due_date) == (lead, "TODO", scheduled_for)
    assert task.source_snapshot["assignment_field"] == "led_by"
    assert task.source_url == reverse("management:continuity-exercise-complete", args=[exercise.pk])

    ContinuityExercise.objects.filter(pk=exercise.pk).update(scheduled_for=timezone.localdate())
    plan_execution(continuity=plan)
    complete_continuity_exercise(
        exercise, lead, outcome=ExerciseOutcome.SUCCESS, occurred_on=timezone.localdate()
    )

    task.refresh_from_db()
    assert task.status == "DONE"


@pytest.mark.django_db
def test_continuity_exercise_rejects_negative_achieved_values(unit, user_factory):
    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    service = Service.objects.create(
        name="Authentication",
        service_type=ServiceType.TECHNICAL,
        description="Technical service",
        unit=unit,
        rto_hours=4,
        rpo_hours=2,
    )
    plan = ContinuityPlan.objects.create(
        code="PC-NEG",
        title="Authentication recovery",
        service=service,
        unit=unit,
        owner=owner,
        strategy=reference(ReferenceValueKind.CONTINUITY_STRATEGY, "RESTORE"),
        activation_criteria="Unavailability longer than 30 minutes.",
        recovery_procedure="Restore and validate.",
        communication_plan="Notify managers.",
        next_review=timezone.localdate() + timedelta(days=180),
    )
    exercise = ContinuityExercise(
        plan=plan,
        exercise_type=reference(ReferenceValueKind.EXERCISE_TYPE, "TECHNICAL"),
        scheduled_for=timezone.localdate(),
        occurred_on=timezone.localdate(),
        led_by=owner,
        outcome=ExerciseOutcome.SUCCESS,
        achieved_rto_hours=Decimal("-1"),
        achieved_rpo_hours=Decimal("0"),
    )
    with pytest.raises(ValidationError):
        exercise.full_clean()


@pytest.mark.django_db
@pytest.mark.parametrize("can_manage_tasks", [True, False])
def test_partial_exercise_sends_approved_plan_to_review_and_creates_improvement_task(
    unit, user_factory, can_manage_tasks
):
    from core.models import AccessRole, RoleAssignment
    from governance.service_management_models import ServiceImprovement
    from tests.support.work import grant_work_management

    reviewer = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    if can_manage_tasks:
        owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
        grant_work_management(owner, unit=unit)
    else:
        # Built-in governance managers take part in tasks; strip that to cover the no-task path.
        owner = user_factory(role=None)
        role = AccessRole.objects.create(code="GOV_NO_TASKS", name="Governance without tasks")
        role.capabilities.set(
            AccessRole.objects.get(code=Role.GOVERNANCE_MANAGER).capabilities.exclude(
                code__startswith="management.tasks."
            )
        )
        RoleAssignment.objects.create(user=owner, role=role, unit=unit)
    service = Service.objects.create(
        name="Service with partial exercise",
        service_type=ServiceType.TECHNICAL,
        description="Technical service",
        unit=unit,
        rto_hours=4,
        rpo_hours=2,
    )
    plan = ContinuityPlan.objects.create(
        code="PC-PARTIAL",
        title="Plan with partial exercise",
        service=service,
        unit=unit,
        owner=owner,
        strategy=reference(ReferenceValueKind.CONTINUITY_STRATEGY, "RESTORE"),
        activation_criteria="Critical interruption.",
        recovery_procedure="Restore and validate.",
        communication_plan="Notify managers.",
        next_review=timezone.localdate() + timedelta(days=180),
    )
    submit_continuity_plan(plan, owner, reviewer)
    approve_continuity_plan(plan, reviewer)
    plan.refresh_from_db()
    assert plan.status == "APPROVED"
    plan_execution(continuity=plan)
    exercise = ContinuityExercise.objects.create(
        plan=plan,
        exercise_type=reference(ReferenceValueKind.EXERCISE_TYPE, "TECHNICAL"),
        scheduled_for=timezone.localdate(),
        led_by=owner,
    )

    complete_continuity_exercise(
        exercise,
        owner,
        outcome=ExerciseOutcome.PARTIAL,
        occurred_on=timezone.localdate(),
        achieved_rto_hours=Decimal("6.00"),
        achieved_rpo_hours=Decimal("3.00"),
        findings="The restoration exceeded the objective.",
        corrective_actions="Review the failover procedure.",
        action_due=timezone.localdate() + timedelta(days=10),
    )

    plan.refresh_from_db()
    assert plan.status == "REVIEW_REQUIRED"
    assert Notification.objects.filter(
        recipient=owner, link=reverse("management:continuity-detail", args=[plan.pk])
    ).exists()
    improvement = ServiceImprovement.objects.get(continuity_exercise=exercise)
    # Without task-management capability the review still happens; the audit shows no task.
    assert (improvement.task_id is not None) is can_manage_tasks
    transition = AuditEvent.objects.get(
        object_type="governance.continuityplan", object_id=str(plan.pk), action="WORKFLOW_REVIEW_REQUIRED"
    )
    assert transition.metadata["improvement_task"] == (str(improvement.task_id) if can_manage_tasks else None)


@pytest.mark.django_db
def test_supplier_evaluation_rejects_ineligible_evaluator_and_manager_can_repair_legacy_draft(
    client,
    unit,
    user_factory,
):
    manager = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    RoleAssignment.objects.create(user=manager, role=Role.CONTRACT_MANAGER, unit=None)
    viewer = user_factory(role=Role.VIEWER, unit=unit)
    supplier = Supplier.objects.create(legal_name="Supplier with legacy evaluation")
    Contract.objects.create(number="10", year=2026, object="Service", supplier=supplier, unit=unit)
    payload = {
        "supplier": str(supplier.pk),
        "unit": str(unit.pk),
        "period_start": str(timezone.localdate() - timedelta(days=30)),
        "period_end": str(timezone.localdate()),
        "evaluator": viewer.pk,
        "quality_score": 4,
        "timeliness_score": 4,
        "support_score": 4,
        "compliance_score": 4,
        "findings": "Evaluation in preparation.",
    }

    client.force_login(manager)
    rejected = client.post(
        "/api/v1/management/suppliers/assessments/",
        payload,
        content_type="application/json",
    )

    assert rejected.status_code == 400
    assert "evaluator" in rejected.json()["error"]["detail"]

    legacy_draft = SupplierEvaluation.objects.create(
        supplier=supplier,
        unit=unit,
        period_start=timezone.localdate() - timedelta(days=30),
        period_end=timezone.localdate(),
        evaluator=viewer,
        quality_score=4,
        timeliness_score=4,
        support_score=4,
        compliance_score=4,
        findings="Draft prior to evaluator validation.",
    )
    client.force_login(manager)
    repaired = client.post(
        f"/api/v1/management/suppliers/assessments/{legacy_draft.pk}/reassign-evaluator/",
        {"evaluator": manager.pk, "reason": "The appraiser has no management role."},
        content_type="application/json",
    )

    assert repaired.status_code == 200, repaired.json()
    legacy_draft.refresh_from_db()
    assert legacy_draft.evaluator == manager


@pytest.mark.django_db
def test_continuity_closure_retirement_and_supplier_action_remove_pending_item(
    client, unit, other_unit, user_factory
):
    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    reviewer = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    service = Service.objects.create(
        name="Recovery service",
        service_type=ServiceType.TECHNICAL,
        description="Technical service",
        unit=unit,
        rto_hours=4,
        rpo_hours=2,
    )
    plan = ContinuityPlan.objects.create(
        code="PC-CICLO",
        title="Plan with closure",
        service=service,
        unit=unit,
        owner=owner,
        strategy=reference(ReferenceValueKind.CONTINUITY_STRATEGY, "RESTORE"),
        activation_criteria="Critical interruption.",
        recovery_procedure="Restore and validate.",
        communication_plan="Notify managers.",
        next_review=timezone.localdate() + timedelta(days=180),
    )
    submit_continuity_plan(plan, owner, reviewer)
    approve_continuity_plan(plan, reviewer)
    plan_execution(continuity=plan)
    completed_exercise = ContinuityExercise.objects.create(
        plan=plan,
        exercise_type=reference(ReferenceValueKind.EXERCISE_TYPE, "TECHNICAL"),
        scheduled_for=timezone.localdate(),
        led_by=owner,
    )
    plan_execution(continuity=plan)
    cancelled_exercise = ContinuityExercise.objects.create(
        plan=plan,
        exercise_type=reference(ReferenceValueKind.EXERCISE_TYPE, "TECHNICAL"),
        scheduled_for=timezone.localdate() + timedelta(days=1),
        led_by=owner,
    )

    client.force_login(owner)
    delete_response = client.delete(f"/api/v1/management/continuity/exercises/{completed_exercise.pk}/")
    assert delete_response.status_code == 403
    # The lead records the result: someone without execution in the plan's unit cannot lead.
    outsider = user_factory(role=Role.GOVERNANCE_MANAGER, unit=other_unit)
    moved_lead = client.patch(
        f"/api/v1/management/continuity/exercises/{cancelled_exercise.pk}/",
        {"led_by": outsider.pk},
        content_type="application/json",
    )
    assert moved_lead.status_code == 400
    assert "led_by" in moved_lead.json()["error"]["detail"]
    assert ContinuityExercise.objects.filter(pk=completed_exercise.pk).exists()

    with pytest.raises(ValidationError, match="future date"):
        plan_execution(continuity=completed_exercise.plan)
        complete_continuity_exercise(
            completed_exercise,
            owner,
            outcome=ExerciseOutcome.SUCCESS,
            occurred_on=timezone.localdate() + timedelta(days=1),
        )
    with pytest.raises(ValidationError, match="cannot precede the implementation"):
        plan_execution(continuity=completed_exercise.plan)
        complete_continuity_exercise(
            completed_exercise,
            owner,
            outcome=ExerciseOutcome.PARTIAL,
            occurred_on=timezone.localdate(),
            corrective_actions="Perform a complementary adjustment.",
            action_due=timezone.localdate() - timedelta(days=1),
        )
    completed_exercise.refresh_from_db()
    assert completed_exercise.outcome == ExerciseOutcome.PLANNED

    plan_execution(continuity=completed_exercise.plan)
    complete_continuity_exercise(
        completed_exercise,
        owner,
        outcome=ExerciseOutcome.PARTIAL,
        occurred_on=timezone.localdate(),
        achieved_rto_hours=Decimal("4.50"),
        achieved_rpo_hours=Decimal("2.25"),
        findings="The restoration exceeded the objectives.",
        corrective_actions="Adjust the procedure.",
        action_due=timezone.localdate() + timedelta(days=15),
    )
    completed_exercise.refresh_from_db()
    assert completed_exercise.closed_at == timezone.localdate()
    assert completed_exercise.outcome == ExerciseOutcome.PARTIAL
    with pytest.raises(ValidationError, match="planned exercises"):
        retire_continuity_plan(plan, owner, reason="Plan superseded.")
    with pytest.raises(ValidationError, match="reason"):
        cancel_continuity_exercise(cancelled_exercise, owner, reason="")
    cancel_continuity_exercise(
        cancelled_exercise,
        owner,
        reason="Exercise replaced by a joint simulation.",
    )
    cancelled_exercise.refresh_from_db()
    assert cancelled_exercise.closed_at == timezone.localdate()
    assert cancelled_exercise.cancellation_reason
    with pytest.raises(ValidationError, match="reason"):
        retire_continuity_plan(plan, owner, reason="")
    retire_continuity_plan(plan, owner, reason="Plan superseded by a new strategy.")
    plan.refresh_from_db()
    assert plan.status == "RETIRED"
    assert plan.retired_by == owner
    delete_plan_response = client.delete(f"/api/v1/management/continuity/{plan.pk}/")
    assert delete_plan_response.status_code == 403
    assert ContinuityPlan.objects.filter(pk=plan.pk).exists()
    assert plan.exercises.count() == 2

    supplier = Supplier.objects.create(legal_name="Supplier with corrective action")
    Contract.objects.create(
        number="31",
        year=2026,
        object="Managed service",
        supplier=supplier,
        unit=unit,
    )
    evaluation = SupplierEvaluation.objects.create(
        supplier=supplier,
        unit=unit,
        period_start=timezone.localdate() - timedelta(days=30),
        period_end=timezone.localdate(),
        evaluator=owner,
        quality_score=3,
        timeliness_score=2,
        support_score=3,
        compliance_score=4,
        findings="Inconsistent response time.",
        action_plan="Review support escalation.",
        action_due=timezone.localdate(),
    )
    submit_supplier_evaluation(evaluation, owner, reviewer)
    approve_supplier_evaluation(evaluation, reviewer)
    from tests.support.planning_helpers import plan_source_execution

    plan_source_execution(evaluation)
    before = collect_open_responsibilities(owner, raw_domain="fornecedores")["tasks"]
    assert any(item["title"].startswith("Action plan") for item in before)

    with pytest.raises(ValidationError, match="note and the evidence"):
        complete_supplier_action(
            evaluation,
            owner,
            responsible=owner,
            notes="",
            evidence_url="",
        )
    completed = client.post(
        reverse("management:supplier-evaluation-complete-action", args=[evaluation.pk]),
        {
            "action_responsible": str(owner.pk),
            "action_completion_notes": "Escalation flow updated and validated.",
            "action_evidence_url": "https://evidencias.example.gov.br/acao-31",
        },
    )
    assert completed.status_code == 302
    evaluation.refresh_from_db()
    assert evaluation.action_responsible == owner
    assert evaluation.action_completed_by == owner
    assert evaluation.action_completed_at is not None
    after = collect_open_responsibilities(owner, raw_domain="fornecedores")["tasks"]
    assert not any(item["title"].startswith("Action plan") for item in after)


@pytest.mark.django_db
def test_supplier_action_can_close_after_historical_evaluator_is_deactivated(
    unit,
    user_factory,
):
    evaluator = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    reviewer = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    supplier = Supplier.objects.create(legal_name="Supplier with historical evaluator")
    Contract.objects.create(
        number="32",
        year=2026,
        object="Continued service",
        supplier=supplier,
        unit=unit,
    )
    evaluation = SupplierEvaluation.objects.create(
        supplier=supplier,
        unit=unit,
        period_start=timezone.localdate() - timedelta(days=30),
        period_end=timezone.localdate(),
        evaluator=evaluator,
        quality_score=3,
        timeliness_score=3,
        support_score=3,
        compliance_score=3,
        findings="Follow-up required.",
        action_plan="Review the monthly follow-up.",
        action_due=timezone.localdate() + timedelta(days=10),
    )
    submit_supplier_evaluation(evaluation, evaluator, reviewer)
    approve_supplier_evaluation(evaluation, reviewer)
    from tests.support.planning_helpers import plan_source_execution

    plan_source_execution(evaluation)
    evaluator.is_active = False
    with pytest.raises(ValidationError, match="Reassign open tasks"):
        evaluator.save(update_fields=["is_active"])
    evaluator.is_active = True

    completed = complete_supplier_action(
        evaluation,
        reviewer,
        responsible=reviewer,
        notes="Follow-up reviewed.",
        evidence_url="https://evidencias.example.gov.br/acao-32",
    )

    assert completed.action_completed_by == reviewer
    assert completed.action_completed_at is not None
    evaluator.is_active = False
    evaluator.save(update_fields=["is_active"])


@pytest.mark.django_db
def test_supplier_evaluator_picker_offers_who_may_evaluate(client, unit, user_factory):
    manager = user_factory(role=Role.GOVERNANCE_MANAGER)
    reader = user_factory(role=Role.VIEWER)
    client.force_login(manager)
    form = client.get(reverse("management:supplier-evaluation-create")).context["form"]
    people = set(form.fields["evaluator"].queryset)
    assert manager in people and reader not in people


@pytest.mark.django_db
def test_failed_transition_rolls_back_the_plan_edit(client, unit, user_factory, monkeypatch):
    owner = user_factory(role=Role.SERVICE_ARCHITECT, unit=unit)
    approver = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    service = Service.objects.create(
        name="Authentication", service_type=ServiceType.TECHNICAL, description="Technical service", unit=unit
    )
    plan = ContinuityPlan.objects.create(
        code="PC-ATOMIC",
        title="Authentication recovery",
        service=service,
        unit=unit,
        owner=owner,
        strategy=reference(ReferenceValueKind.CONTINUITY_STRATEGY, "RESTORE"),
        activation_criteria="Unavailability longer than 30 minutes.",
        recovery_procedure="Restore and validate.",
        communication_plan="Notify managers.",
        next_review=timezone.localdate() + timedelta(days=180),
    )
    submit_continuity_plan(plan, owner, approver)
    approve_continuity_plan(plan, approver)
    client.force_login(owner)
    edit = reverse("management:continuity-edit", args=[plan.pk])
    form = client.get(edit).context["form"]
    data = {name: value for name, value in form.initial.items() if value is not None and name in form.fields}
    data |= {"recovery_procedure": "Restore from the secondary site.", "strategy": plan.strategy_id}
    data |= {"owner": owner.pk, "service": service.pk}

    def fail(*args, **kwargs):
        raise RuntimeError("transition failed")

    monkeypatch.setattr("governance.management_views.continuity.record_transition", fail)
    with pytest.raises(RuntimeError, match="transition failed"):
        client.post(edit, data)

    plan.refresh_from_db()
    assert (plan.status, plan.recovery_procedure) == ("APPROVED", "Restore and validate.")


@pytest.mark.postgres
@pytest.mark.django_db(transaction=True)
def test_exercise_services_lock_the_task_graph_first(unit, user_factory):
    from tests.support.lock_order import GRAPH_LOCK, advisory_lock_before_rows, graph_before_audit

    # An exercise is a task source: its save takes the graph lock, so the services take it before the row.
    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    approver = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    plan = ContinuityPlan.objects.create(
        code="PC-LOCK",
        title="Product recovery",
        product=product(unit, owner),
        unit=unit,
        owner=owner,
        strategy=reference(ReferenceValueKind.CONTINUITY_STRATEGY, "RESTORE"),
        activation_criteria="Unavailability longer than 30 minutes.",
        recovery_procedure="Restore and validate.",
        communication_plan="Notify managers.",
        next_review=timezone.localdate() + timedelta(days=180),
    )
    submit_continuity_plan(plan, owner, approver)
    approve_continuity_plan(plan, approver)
    plan_execution(continuity=plan)
    done, cancelled = (
        ContinuityExercise.objects.create(
            plan=plan,
            exercise_type=reference(ReferenceValueKind.EXERCISE_TYPE, "TECHNICAL"),
            scheduled_for=timezone.localdate() + timedelta(days=days),
            led_by=owner,
        )
        for days in (0, 1)
    )
    with advisory_lock_before_rows("governance_continuityexercise", GRAPH_LOCK), graph_before_audit():
        complete_continuity_exercise(
            done, owner, outcome=ExerciseOutcome.SUCCESS, occurred_on=timezone.localdate()
        )
        cancel_continuity_exercise(cancelled, owner, reason="Replaced by a joint simulation.")


@pytest.mark.postgres
@pytest.mark.django_db(transaction=True)
def test_continuity_plan_reviews_and_scheduling_lock_the_task_graph_before_the_plan(
    client, unit, user_factory
):
    from tests.support.lock_order import GRAPH_LOCK, advisory_lock_before_rows

    owner, reviewer = (user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit) for _ in range(2))
    plan = ContinuityPlan.objects.create(
        code="PC-REVIEW-LOCK",
        title="Product recovery",
        product=product(unit, owner),
        unit=unit,
        owner=owner,
        strategy=reference(ReferenceValueKind.CONTINUITY_STRATEGY, "RESTORE"),
        activation_criteria="Unavailability longer than 30 minutes.",
        recovery_procedure="Restore and validate.",
        communication_plan="Notify managers.",
        next_review=timezone.localdate() + timedelta(days=180),
    )
    # Editing a plan takes the graph lock in pre_save, then updates its row: the reviews keep that order.
    with advisory_lock_before_rows("governance_continuityplan", GRAPH_LOCK):
        submit_continuity_plan(plan, owner, reviewer)
        return_continuity_plan(plan, reviewer, reason="Detail the recovery procedure.")
        submit_continuity_plan(plan, owner, reviewer)
        plan = approve_continuity_plan(plan, reviewer)
    client.force_login(owner)
    with advisory_lock_before_rows("governance_continuityplan", GRAPH_LOCK):
        response = client.post(
            reverse("management:continuity-exercise-create", args=[plan.pk]),
            {
                "exercise_type": reference(ReferenceValueKind.EXERCISE_TYPE, "TECHNICAL").pk,
                "scheduled_for": timezone.localdate().isoformat(),
                "led_by": owner.pk,
                "plan_approval": plan.approved_at.isoformat(),
            },
        )
    assert response.status_code == 302
    assert plan.exercises.filter(outcome=ExerciseOutcome.PLANNED).exists()


@pytest.mark.django_db
def test_partial_result_names_its_improvement_and_the_review_request_settles(client, unit, user_factory):
    """R4-XCUT-03/04/07: the opened improvement is named and linked, the review notice is an action
    request answered by the approval, and the plan's reviewer comes preselected."""
    from html import unescape

    from core.forms import person_label
    from core.localization import format_date, format_time
    from core.models import NotificationSeverity
    from governance.service_management_models import ServiceImprovement
    from governance.services.audit_presentation import action_label
    from tests.support.work import grant_work_management

    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    grant_work_management(owner, unit=unit)
    reviewer = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    service = Service.objects.create(
        name="Portal", service_type=ServiceType.TECHNICAL, description="Portal", unit=unit, rto_hours=4
    )
    plan = ContinuityPlan.objects.create(
        code="PC-NAMED",
        title="Portal recovery",
        service=service,
        unit=unit,
        owner=owner,
        strategy=reference(ReferenceValueKind.CONTINUITY_STRATEGY, "RESTORE"),
        activation_criteria="Critical interruption.",
        recovery_procedure="Restore and validate.",
        communication_plan="Notify managers.",
        next_review=timezone.localdate() + timedelta(days=180),
    )
    submit_continuity_plan(plan, owner, reviewer)
    approve_continuity_plan(plan, reviewer)
    plan_execution(continuity=plan)
    exercise = ContinuityExercise.objects.create(
        plan=plan,
        exercise_type=reference(ReferenceValueKind.EXERCISE_TYPE, "TECHNICAL"),
        scheduled_for=timezone.localdate(),
        led_by=owner,
    )
    client.force_login(owner)
    today = timezone.localdate()
    response = client.post(
        reverse("management:continuity-exercise-complete", args=[exercise.pk]),
        {
            "outcome": ExerciseOutcome.PARTIAL,
            "occurred_on": today.isoformat(),
            "achieved_rto_hours": "6",
            "findings": "Restoration exceeded the objective.",
            "corrective_actions": "Review the failover procedure.",
            "action_due": (today + timedelta(days=10)).isoformat(),
        },
        follow=True,
    )
    improvement = ServiceImprovement.objects.get(continuity_exercise=exercise)
    exercise.refresh_from_db()
    recorded = format_time(exercise.updated_at)
    assert improvement.title == (
        f"Investigate continuity deviation — PC-NAMED, exercise {format_date(today)} · {recorded}"
    )
    url = reverse("management:service-management-detail", args=["improvements", improvement.pk])
    page = unescape(response.content.decode())
    assert f'Improvement <a href="{url}">{improvement.title}</a> opened for' in page
    assert f'Improvement: <a href="{url}?scope_unit=' in page  # on the exercise row
    assert str(action_label("WORKFLOW_CONTINUITY_DEVIATION")) == "Opened for a continuity exercise deviation"

    # A second improvement for the exercise: the form names the first and links it.
    form = client.get(
        reverse("management:service-management-create", args=["improvements"])
        + f"?continuity_exercise={exercise.pk}"
    )
    assert form.context["form_warning"] == f"This exercise already has improvement {improvement.title}."
    assert form.context["form_warning_link"]["url"] == url
    # The picker says the result, and the lead and time tell same-day exercises apart (R5-XCUT-02).
    assert f"· Partial · {person_label(owner)} · {recorded}" in unescape(form.content.decode())

    notice = Notification.objects.get(recipient=owner, dedup_key__startswith="continuity-review-required:")
    assert notice.severity == NotificationSeverity.ACTION and notice.read_at is None
    detail = client.get(reverse("management:continuity-detail", args=[plan.pk])).content.decode()
    assert f'<option value="{reviewer.pk}" selected>' in detail
    submit_continuity_plan(plan, owner, reviewer)
    approve_continuity_plan(plan, reviewer)
    notice.refresh_from_db()
    assert notice.read_at is not None


@pytest.mark.django_db
def test_approved_continuity_plan_cannot_be_moved_out_of_scope(client, unit, other_unit, user_factory):
    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    reviewer = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    service = Service.objects.create(name="A", service_type=ServiceType.TECHNICAL, description="d", unit=unit)
    other = Service.objects.create(
        name="B", service_type=ServiceType.TECHNICAL, description="d", unit=other_unit
    )
    plan = ContinuityPlan.objects.create(
        code="PC-SCOPE",
        title="Plan",
        service=service,
        unit=unit,
        owner=owner,
        strategy=reference(ReferenceValueKind.CONTINUITY_STRATEGY, "RESTORE"),
        activation_criteria="x",
        recovery_procedure="y",
        communication_plan="z",
        next_review=timezone.localdate() + timedelta(days=180),
    )
    submit_continuity_plan(plan, owner, reviewer)
    approve_continuity_plan(plan, reviewer)
    client.force_login(owner)
    response = client.patch(
        f"/api/v1/management/continuity/{plan.pk}/",
        {"unit": str(other_unit.pk), "service": str(other.pk)},
        content_type="application/json",
    )
    # The out-of-scope service is not selectable, so validation rejects the move before the unit check.
    assert response.status_code == 400
    assert "service" in response.json()["error"]["detail"]
    plan.refresh_from_db()
    assert (plan.unit_id, plan.status) == (unit.pk, "APPROVED")
