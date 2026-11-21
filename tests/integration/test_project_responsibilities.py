from datetime import date

import pytest
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction

from tests.support.work import grant_work_management as grant_work_management
from work.forms import ProjectForm
from work.models import Project
from work.permissions import can_view_project_detail
from work.services import create_project, update_project

pytestmark = pytest.mark.django_db


@pytest.fixture
def project_values(user_factory):
    actor = user_factory(role="ADMIN")
    grant_work_management(actor)
    return {
        "actor": actor,
        "manager": actor,
        "code": "ROLES",
        "title": "Responsibilities by approach",
        "description": "Test project",
        "planned_start": date(2026, 1, 1),
        "planned_end": date(2026, 12, 31),
    }


@pytest.mark.parametrize(
    ("approach", "manager_role", "valid"),
    [
        ("TRADITIONAL", "PROJECT_MANAGER", True),
        ("SCRUM", "SCRUM_MASTER", True),
        ("SCRUM", "TECHNICAL_LEAD", True),
        ("SCRUM", "PROJECT_MANAGER", False),
        ("TRADITIONAL", "SCRUM_MASTER", False),
    ],
)
def test_project_roles_in_service_form_and_api(client, project_values, approach, manager_role, valid):
    values = {**project_values, "approach": approach, "manager_role": manager_role}
    payload = {key: value for key, value in values.items() if key != "actor"}
    payload["manager"] = values["manager"].pk
    payload["priority"] = "NORMAL"
    form = ProjectForm(data=payload)
    assert form.is_valid() is valid, form.errors
    client.force_login(values["actor"])
    response = client.post("/api/v1/portfolio/projects/", payload)
    assert response.status_code == (201 if valid else 400), response.content
    values["code"] = "SERVICE-ROLES"
    if valid:
        project = create_project(**values)
        assert project.manager_role == manager_role
        assert not project.product_managers.exists()
        assert project.memberships.filter(user=values["manager"]).exists()
    else:
        with pytest.raises(ValidationError, match="manager_role"):
            create_project(**values)


@pytest.mark.parametrize(
    "approach,manager_role",
    [
        ("TRADITIONAL", "PROJECT_MANAGER"),
        ("SCRUM", "SCRUM_MASTER"),
        ("SCRUM", "TECHNICAL_LEAD"),
    ],
)
def test_principal_is_always_required(project_values, approach, manager_role):
    with pytest.raises(ValidationError, match="manager"):
        create_project(
            **{**project_values, "manager": None, "approach": approach, "manager_role": manager_role}
        )


def test_product_manager_participation_follows_portfolio(project_values, user_factory):
    from tests.support.planning_helpers import link_project_product
    from tests.support.work import grant_work_management

    owner = user_factory(role="VIEWER")
    grant_work_management(owner)
    project = create_project(**project_values)
    product = link_project_product(project, owner)
    assert can_view_project_detail(owner, project)
    assert not project.memberships.filter(user=owner).exists()
    replacement = user_factory(role="VIEWER")
    grant_work_management(replacement)
    product.owner = replacement
    product.save()
    assert not can_view_project_detail(owner, project)
    assert can_view_project_detail(replacement, project)
    with pytest.raises(ValidationError, match="product_manager"):
        update_project(actor=project_values["actor"], project=project, product_manager=owner)


def test_changing_approach_requires_matching_role(client, project_values):
    project = create_project(**project_values)
    client.force_login(project_values["actor"])
    url = f"/api/v1/portfolio/projects/{project.pk}/"
    response = client.patch(url, {"approach": "SCRUM"}, content_type="application/json")
    assert response.status_code == 400
    project.refresh_from_db()
    assert project.approach == "TRADITIONAL"
    response = client.patch(
        url,
        {
            "approach": "SCRUM",
            "manager_role": "TECHNICAL_LEAD",
        },
        content_type="application/json",
    )
    assert response.status_code == 200, response.content
    assert response.json()["manager_role"] == "TECHNICAL_LEAD"
    with transaction.atomic(), pytest.raises(IntegrityError):
        Project.objects.filter(pk=project.pk).update(manager_role="PROJECT_MANAGER")


def test_project_management_is_limited_to_creator_or_principal(client, user_factory, unit):
    from django.core.exceptions import PermissionDenied
    from django.urls import reverse

    from core.access_control import granular_codes_for_capability
    from core.models import AccessRole, Capability, CapabilityCode
    from work.permissions import can_manage_project, can_view_task, task_queryset_for_user
    from work.project_services import create_baseline, save_resource
    from work.services import add_project_member, create_task

    role = AccessRole.objects.create(code="PROJECT_CREATOR", name="Project manager")
    role.capabilities.add(
        *Capability.objects.filter(
            code__in={
                *granular_codes_for_capability(CapabilityCode.PROJECTS_MANAGE),
                *granular_codes_for_capability(CapabilityCode.TASKS_MANAGE),
            }
        )
    )
    creator = user_factory(role=role, unit=unit)
    manager = user_factory(unit=unit)
    manager.role_assignments.create(role=role, unit=unit)
    outsider = user_factory(role=role, unit=unit)
    product_manager = user_factory(unit=unit)
    project = create_project(
        actor=creator,
        manager=manager,
        unit=unit,
        code="OWNER-ACCESS",
        title="Project with bounded management",
        description="Per-project permissions",
        planned_start=date(2026, 1, 1),
        planned_end=date(2026, 12, 31),
    )
    add_project_member(actor=creator, project=project, user=outsider, unit=unit)
    package = create_task(
        actor=creator,
        project=project,
        assignee=manager,
        title="Package",
        structure_type="PACKAGE",
    )
    assert not project.memberships.filter(user=creator).exists()
    cost_url = reverse("management:project-resource-create", args=[project.pk, "costs"])
    cost_values = {"delivery": str(package.pk), "description": "Support", "estimated": "100", "actual": "0"}
    from tests.support.planning_helpers import link_project_product

    link_project_product(project, product_manager)
    for user in (creator, manager):
        assert can_manage_project(user, project)
        assert can_view_task(user, package)
        assert task_queryset_for_user(user, managed_only=True).filter(pk=package.pk).exists()
        client.force_login(user)
        assert (
            client.patch(
                f"/api/v1/portfolio/projects/{project.pk}/",
                {"title": f"Updated by {user.pk}"},
                content_type="application/json",
            ).status_code
            == 200
        )
        assert client.post(cost_url, cost_values).status_code == 302
        assert client.get(reverse("management:project-edit", args=[project.pk])).status_code == 200
    for user in (outsider, product_manager):
        assert not can_manage_project(user, project)
        client.force_login(user)
        assert (
            client.patch(
                f"/api/v1/portfolio/projects/{project.pk}/",
                {"title": "Improper change"},
                content_type="application/json",
            ).status_code
            == 403
        )
        assert client.post(cost_url, cost_values).status_code == 403
        assert client.get(reverse("management:project-edit", args=[project.pk])).status_code == 403
        with pytest.raises(PermissionDenied):
            update_project(actor=user, project=project, title="Improper change")
        with pytest.raises(PermissionDenied):
            save_resource(
                actor=user, project=project, kind="costs", values={**cost_values, "delivery": package}
            )
        with pytest.raises(PermissionDenied):
            create_baseline(actor=user, project=project, title="Improper", justification="Test")
    assert project.costs.count() == 2
    project.refresh_from_db()
    assert project.title != "Improper change"


def test_reassigning_principal_revokes_old_manager_but_preserves_creator(project_values, user_factory):
    from work.permissions import can_manage_project

    creator = project_values["actor"]
    first = user_factory()
    second = user_factory()
    grant_work_management(first)
    grant_work_management(second)
    project = create_project(**{**project_values, "manager": first})
    # Responsibility does not replace an explicit project permission.
    creator.role_assignments.all().delete()
    assert not can_manage_project(creator, project)
    assert can_manage_project(first, project)
    project = update_project(actor=first, project=project, manager=second)
    assert not can_manage_project(first, project)
    assert can_view_project_detail(first, project)
    assert can_manage_project(second, project)
    assert not can_manage_project(creator, project)
    first.is_active = False
    creator.is_active = False
    second.is_active = False
    assert not any(can_manage_project(user, project) for user in (first, creator, second))


def test_project_management_requires_responsibility_even_with_permission(
    project_values, user_factory, unit, other_unit
):
    from work.permissions import can_manage_project

    project_values["manager"] = user_factory(unit=unit)
    grant_work_management(project_values["manager"], unit=unit)
    project = create_project(**project_values, unit=unit)
    local_admin = user_factory(role=None)
    other_admin = user_factory(role=None)
    global_admin = user_factory(role="ADMIN")
    superuser = user_factory(superuser=True)
    grant_work_management(local_admin, unit=unit)
    grant_work_management(other_admin, unit=other_unit)
    grant_work_management(global_admin)
    grant_work_management(superuser)
    assert not can_manage_project(local_admin, project)
    assert not can_manage_project(other_admin, project)
    assert not can_manage_project(global_admin, project)
    assert not can_manage_project(superuser, project)
    superuser.is_active = False
    assert not can_manage_project(superuser, project)


def test_project_manager_edits_and_executes_member_task(client, project_values, user_factory):
    from django.urls import reverse

    from tests.support.planning_helpers import plan_execution
    from work.permissions import can_execute_task
    from work.project_services import move_card
    from work.services import add_project_member, create_task, transition_project

    manager = project_values["actor"]
    member = user_factory(role="EDITOR")  # Task participation: the assignee works the task.
    project = create_project(**project_values, kanban_enabled=True)
    plan_execution(project=project)
    project = transition_project(actor=manager, project=project, target_status="ACTIVE")
    add_project_member(actor=manager, project=project, user=member, unit=project.unit)
    task = create_task(actor=manager, project=project, assignee=member, title="Member delivery")
    assert can_execute_task(manager, task)
    client.force_login(manager)
    detail = client.get(reverse("management:task-detail", args=[task.pk]))
    assert detail.context["can_edit_task"]
    assert detail.context["can_execute"]
    response = client.patch(
        f"/api/v1/tasks/{task.pk}/",
        {"title": "Delivery revised by the manager"},
        content_type="application/json",
    )
    assert response.status_code == 200, response.content
    task.refresh_from_db()
    assert task.title == "Delivery revised by the manager"
    move_card(actor=manager, task=task, version=task.updated_at.isoformat(), action="start")
    for action, status in [
        ("wait", "WAITING"),
        ("block", "BLOCKED"),
        ("start", "IN_PROGRESS"),
        ("done", "DONE"),
    ]:
        response = client.post(
            f"/api/v1/tasks/{task.pk}/{action}/", {"justification": "Update by the manager"}
        )
        assert response.status_code == 200, response.content
        task.refresh_from_db()
        assert task.status == status
        assert task.assignee_id == member.pk
        assert task.updated_by_id == manager.pk


def test_task_execution_does_not_extend_to_other_members_or_read_only_managers(project_values, user_factory):
    from django.core.exceptions import PermissionDenied

    from core.models import Capability
    from work.permissions import can_execute_task
    from work.services import add_project_member, create_task, transition_task

    manager = project_values["actor"]
    member = user_factory(role="EDITOR")
    outsider = user_factory()
    grant_work_management(outsider)
    project = create_project(**project_values)
    add_project_member(actor=manager, project=project, user=outsider, unit=project.unit)
    add_project_member(actor=manager, project=project, user=member, unit=project.unit)
    task = create_task(actor=manager, project=project, assignee=member, title="Restricted delivery")
    assert not can_execute_task(outsider, task)
    with pytest.raises(PermissionDenied):
        transition_task(actor=outsider, task=task, action="block", justification="Improper")
    role = manager.role_assignments.get(role_id="TEST_WORK_MANAGER").role
    role.capabilities.remove(Capability.objects.get(pk="management.tasks.execute"))
    assert not can_execute_task(manager, task)
    with pytest.raises(PermissionDenied):
        transition_task(actor=manager, task=task, action="block", justification="No permission")


def test_returned_plan_draft_is_the_cycle_owners_task(
    planning_case, user_factory, django_capture_on_commit_callbacks
):
    from datetime import timedelta

    from django.utils import timezone

    from core.models import Role, RoleAssignment
    from governance.models import ICTPlanRevisionState, PlanningDecisionOutcome, PlanningMonitoringPeriod
    from governance.services.planning import decide_plan_revision, submit_plan_revision
    from tests.support.planning import _decision
    from tests.support.planning_workspace import add_team_member
    from work.models import Task
    from work.source_adapters import ResponsibilitySourceAdapter

    manager, approver, cycle, _, _, revision, _ = planning_case
    member = user_factory(superuser=True)
    RoleAssignment.objects.create(user=member, role_id=Role.GOVERNANCE_MANAGER, unit=None)
    add_team_member(cycle, member)
    # The draft is a team member's: the cycle owner is no user of the revision record itself.
    type(revision).objects.filter(pk=revision.pk).update(created_by=member)

    def open_task(source):
        return (
            Task.objects.filter(source_type="governance", source_object_id=str(source.pk))
            .exclude(status__in=["DONE", "CANCELLED"])
            .get()
        )

    with django_capture_on_commit_callbacks(execute=True):
        submit_plan_revision(revision, member, approver)
    with django_capture_on_commit_callbacks(execute=True):
        decide_plan_revision(
            revision,
            approver,
            **{**_decision("RET-1"), "outcome": PlanningDecisionOutcome.RETURNED},
            expected_state="APPRAISAL",
        )

    # Right after the return, with no other sync: not a closed planning pool, the coordinator's task.
    task = open_task(revision)
    assert (task.assignee, task.required_capability_id) == (manager, None)
    assert task.source_snapshot["assignment_field"] == "cycle_owner"
    assert member.pk not in task.source_snapshot["participant_ids"]
    # "cycle_owner" names who holds it; the task is not handed on from the inbox.
    with pytest.raises(ValidationError):
        ResponsibilitySourceAdapter("governance").apply_assignment(task=task, assignee=member, actor=manager)
    # Its title says what to do, and its description reads in the reader's language (journey 4).
    from django.utils import translation

    with translation.override("en"):
        assert task.display_title == (
            f"Fix and resubmit the returned draft: {revision.plan.code} · revision {revision.revision}"
        )
        assert task.display_description == "Address the reason for the return, then submit the draft again."
    with translation.override("pt-br"):
        assert task.display_description.startswith("Trate o motivo da devolução")

    # A returned period is the coordinator's too, once saved.
    type(revision).objects.filter(pk=revision.pk).update(state=ICTPlanRevisionState.APPROVED)
    revision.refresh_from_db()
    today = timezone.localdate()
    period = PlanningMonitoringPeriod.objects.create(
        plan_revision=revision,
        period_start=today,
        period_end=today + timedelta(days=60),
        due_date=today + timedelta(days=75),
    )
    PlanningMonitoringPeriod.objects.filter(pk=period.pk).update(
        state="RETURNED", submitted_by=member, decision_recorder=approver
    )
    period.refresh_from_db()
    period.lessons_learned = "Track supplier lead times."
    with django_capture_on_commit_callbacks(execute=True):
        period.save()
    assert open_task(period).assignee == manager


def test_each_owner_with_missing_updates_gets_a_period_task(planning_case, user_factory):
    from datetime import timedelta

    from django.utils import timezone

    from core.models import Role, RoleAssignment
    from governance.models import (
        ICTPlanRevisionState,
        ICTStrategicObjectiveVersion,
        PerformanceIndicator,
        PlanningAction,
        PlanningMonitoringPeriod,
    )
    from work.adapters import SourceTaskSpec
    from work.models import Task
    from work.reconciliation import reconcile_responsibilities
    from work.services import upsert_source_task

    manager, _, _, _, _, revision, action = planning_case
    type(revision).objects.filter(pk=revision.pk).update(state=ICTPlanRevisionState.APPROVED)
    revision.refresh_from_db()
    objective_owner, indicator_owner, waived_owner = (user_factory(superuser=True) for _ in range(3))
    for user in (objective_owner, indicator_owner, waived_owner):
        RoleAssignment.objects.create(user=user, role_id=Role.GOVERNANCE_MANAGER, unit=None)
    today = timezone.localdate()
    period = PlanningMonitoringPeriod.objects.create(
        plan_revision=revision,
        period_start=today,
        period_end=today + timedelta(days=10),
        due_date=today + timedelta(days=25),
    )
    ICTStrategicObjectiveVersion.objects.filter(plan_revision=revision).update(owner=objective_owner)
    PerformanceIndicator.objects.filter(planning_commitments__plan_revision=revision).update(
        owner=indicator_owner
    )
    # An action starting after the period is waived: its owner owes no update.
    PlanningAction.objects.filter(pk=action.pk).update(
        owner=waived_owner, planned_start=period.period_end + timedelta(days=1)
    )
    # A task of the former shared key, which every item owner used to hold together.
    stale, _ = upsert_source_task(
        SourceTaskSpec(
            source_type="governance",
            source_object_id=str(period.pk),
            responsibility_key=f"planejamento:workflow:planning-period-owner:{period.pk}",
            title="Update your planning items",
            unit_id=None,
            assignee_id=waived_owner.pk,
            domain="planejamento",
            snapshot={"participant_ids": [waived_owner.pk], "domain_key": "planejamento"},
        )
    )

    assert reconcile_responsibilities()["failures"] == 0

    open_tasks = Task.objects.filter(source_object_id=str(period.pk)).exclude(
        status__in=["DONE", "CANCELLED"]
    )
    owner_tasks = open_tasks.filter(source_key__contains="planning-period-owner")
    assert sorted(task.assignee_id for task in owner_tasks) == sorted(
        [objective_owner.pk, indicator_owner.pk]
    )
    assert len({task.source_key for task in owner_tasks}) == 2
    # The cycle owner coordinates the period in their own task, not as an item owner.
    assert open_tasks.exclude(pk__in=owner_tasks).get().assignee == manager
    stale.refresh_from_db()
    assert stale.status == "DONE"


def test_period_owner_task_closes_with_their_last_update(
    planning_case, user_factory, django_capture_on_commit_callbacks
):
    from datetime import timedelta

    from django.utils import timezone

    from core.models import Role, RoleAssignment
    from governance.models import (
        ICTPlanRevisionState,
        PlanningAction,
        PlanningActionUpdate,
        PlanningMonitoringPeriod,
    )
    from work.models import Task
    from work.reconciliation import reconcile_responsibilities

    manager, _, _, _, _, revision, action = planning_case
    type(revision).objects.filter(pk=revision.pk).update(state=ICTPlanRevisionState.APPROVED)
    revision.refresh_from_db()
    owner = user_factory(superuser=True)
    RoleAssignment.objects.create(user=owner, role_id=Role.GOVERNANCE_MANAGER, unit=None)
    PlanningAction.objects.filter(pk=action.pk).update(owner=owner)
    today = timezone.localdate()
    period = PlanningMonitoringPeriod.objects.create(
        plan_revision=revision,
        period_start=today,
        period_end=today + timedelta(days=10),
        due_date=today + timedelta(days=25),
    )
    assert reconcile_responsibilities({owner.pk})["failures"] == 0
    tasks = Task.objects.filter(source_object_id=str(period.pk), assignee=owner)
    task = tasks.exclude(status__in=["DONE", "CANCELLED"]).get()

    with django_capture_on_commit_callbacks(execute=True):
        PlanningActionUpdate(
            period=period,
            action=action,
            status="ACTIVE",
            progress_percent=40,
            narrative="On schedule.",
            updated_by=owner,
        ).save()

    task.refresh_from_db()
    assert task.status == "DONE"


def test_new_cycle_owner_takes_the_coordination_task_on_save(
    client, planning_case, user_factory, django_capture_on_commit_callbacks
):
    from django.forms.models import model_to_dict
    from django.urls import reverse

    from core.models import Role
    from work.models import Task

    manager, _, cycle, _, _, revision, _ = planning_case
    successor = user_factory(role=Role.GOVERNANCE_MANAGER)

    def coordinator():
        task = (
            Task.objects.filter(source_type="governance", source_object_id=str(revision.pk))
            .exclude(status__in=["DONE", "CANCELLED"])
            .get()
        )
        return task.assignee

    assert coordinator() == manager
    client.force_login(manager)
    url = reverse("management:planning-cycle-edit", args=[cycle.pk])
    form = client.get(url).context["form"]
    data = {
        name: "" if value is None else value
        for name, value in model_to_dict(form.instance, fields=form._meta.fields).items()
    }
    with django_capture_on_commit_callbacks(execute=True):
        response = client.post(url, data | {"owner": successor.pk})
    assert response.status_code == 302, response.context["form"].errors

    assert coordinator() == successor


def test_new_cycle_owner_takes_the_coordination_task_through_the_api(
    client, planning_case, user_factory, django_capture_on_commit_callbacks
):
    from core.models import Role
    from work.models import Task

    manager, _, cycle, _, _, revision, _ = planning_case
    successor = user_factory(role=Role.GOVERNANCE_MANAGER)
    client.force_login(manager)
    with django_capture_on_commit_callbacks(execute=True):
        response = client.patch(
            f"/api/v1/management/planning/cycles/{cycle.pk}/",
            {"owner": successor.pk},
            content_type="application/json",
        )
    assert response.status_code == 200, response.content

    task = (
        Task.objects.filter(source_type="governance", source_object_id=str(revision.pk))
        .exclude(status__in=["DONE", "CANCELLED"])
        .get()
    )
    assert task.assignee == successor


def test_partial_reconciliation_reassigns_when_shared_holder_departs(unit, user_factory):
    from datetime import timedelta

    from django.utils import timezone

    from core.models import Holder, Role, RoleAssignment
    from governance.models import ReferenceValue, ReferenceValueKind
    from tests.support.risk_governance import create_risk
    from work.models import Task
    from work.reconciliation import reconcile_responsibilities

    first = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    role = first.role_assignments.get().role
    second = user_factory(role=role, unit=unit)
    holder = Holder.objects.create(role=role, unit=unit)
    category, _ = ReferenceValue.objects.get_or_create(
        kind=ReferenceValueKind.RISK_CATEGORY, code="CONTINUITY", defaults={"label": "Continuity"}
    )
    risk = create_risk(
        unit,
        None,
        code="RSK-PARTIAL",
        owner_holder=holder,
        category=category,
        next_review=timezone.localdate() - timedelta(days=1),
    )
    assert reconcile_responsibilities()["failures"] == 0
    task = Task.objects.filter(source_type="governance", source_object_id=str(risk.pk)).get()
    departed = first if task.assignee_id == first.pk else second
    remaining = second if departed == first else first

    RoleAssignment.objects.filter(user=departed, role=role, unit=unit).delete()
    assert reconcile_responsibilities({departed.pk})["failures"] == 0
    task.refresh_from_db()
    assert task.assignee_id == remaining.pk
    assert task.source_snapshot["participant_ids"] == [remaining.pk]
    assert task.source_snapshot["automatic_follower_ids"] == []


def test_partial_reconciliation_removes_deactivated_follower(unit, user_factory):
    from datetime import timedelta

    from django.contrib.auth import get_user_model
    from django.utils import timezone

    from core.models import Holder, Role
    from governance.models import ReferenceValue, ReferenceValueKind
    from tests.support.risk_governance import create_risk
    from work.models import Task, TaskFollower
    from work.reconciliation import reconcile_responsibilities

    first = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    role = first.role_assignments.get().role
    second = user_factory(role=role, unit=unit)
    holder = Holder.objects.create(role=role, unit=unit)
    category, _ = ReferenceValue.objects.get_or_create(
        kind=ReferenceValueKind.RISK_CATEGORY, code="CONTINUITY", defaults={"label": "Continuity"}
    )
    risk = create_risk(
        unit,
        None,
        code="RSK-DEACT-FOLLOW",
        owner_holder=holder,
        category=category,
        next_review=timezone.localdate() - timedelta(days=1),
    )
    assert reconcile_responsibilities()["failures"] == 0
    task = Task.objects.filter(source_type="governance", source_object_id=str(risk.pk)).get()
    lead = first if task.assignee_id == first.pk else second
    follower = second if lead == first else first
    assert follower.pk in task.source_snapshot["participant_ids"]
    assert follower.pk in task.source_snapshot["automatic_follower_ids"]
    assert TaskFollower.objects.filter(task=task, user=follower).exists()

    get_user_model().objects.filter(pk=follower.pk).update(is_active=False)
    assert reconcile_responsibilities({follower.pk})["failures"] == 0
    task.refresh_from_db()
    assert task.assignee_id == lead.pk
    assert task.source_snapshot["participant_ids"] == [lead.pk]
    assert task.source_snapshot["automatic_follower_ids"] == []
    assert not TaskFollower.objects.filter(task=task, user=follower).exists()


def test_partial_reconciliation_handles_deactivated_assignee_with_coholder_or_alone(unit, user_factory):
    from datetime import timedelta

    from django.contrib.auth import get_user_model
    from django.utils import timezone

    from core.models import Holder, Role
    from governance.models import ReferenceValue, ReferenceValueKind
    from tests.support.risk_governance import create_risk
    from work.models import Task, TaskStatus
    from work.reconciliation import reconcile_responsibilities

    User = get_user_model()
    first = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    role = first.role_assignments.get().role
    second = user_factory(role=role, unit=unit)
    holder = Holder.objects.create(role=role, unit=unit)
    category, _ = ReferenceValue.objects.get_or_create(
        kind=ReferenceValueKind.RISK_CATEGORY, code="CONTINUITY", defaults={"label": "Continuity"}
    )
    risk = create_risk(
        unit,
        None,
        code="RSK-DEACT-LEAD",
        owner_holder=holder,
        category=category,
        next_review=timezone.localdate() - timedelta(days=1),
    )
    assert reconcile_responsibilities()["failures"] == 0
    task = Task.objects.filter(source_type="governance", source_object_id=str(risk.pk)).get()
    departed = first if task.assignee_id == first.pk else second
    remaining = second if departed == first else first

    User.objects.filter(pk=departed.pk).update(is_active=False)
    assert reconcile_responsibilities({departed.pk})["failures"] == 0
    task.refresh_from_db()
    assert task.assignee_id == remaining.pk
    assert task.source_snapshot["participant_ids"] == [remaining.pk]

    User.objects.filter(pk=remaining.pk).update(is_active=False)
    assert reconcile_responsibilities({remaining.pk})["failures"] == 0
    task.refresh_from_db()
    assert task.status == TaskStatus.DONE


def test_partial_handover_only_reconciles_the_replacements_shared_task(unit, other_unit, user_factory):
    from datetime import timedelta

    from django.utils import timezone

    from core.models import Holder, Role, RoleAssignment
    from governance.models import ReferenceValue, ReferenceValueKind
    from tests.support.risk_governance import create_risk
    from work.models import Task
    from work.reconciliation import reconcile_responsibilities

    first = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    shared = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    last = user_factory(role=Role.GOVERNANCE_MANAGER, unit=other_unit)
    role = first.role_assignments.get().role
    second_assignment = RoleAssignment.objects.create(user=shared, role=role, unit=other_unit)
    category, _ = ReferenceValue.objects.get_or_create(
        kind=ReferenceValueKind.RISK_CATEGORY, code="CONTINUITY", defaults={"label": "Continuity"}
    )

    def shared_task(task_unit):
        risk = create_risk(
            task_unit,
            None,
            code=f"R-{task_unit.code}",
            category=category,
            owner_holder=Holder.objects.create(role=role, unit=task_unit),
            next_review=timezone.localdate() - timedelta(days=1),
        )
        return Task.objects.filter(source_type="governance", source_object_id=str(risk.pk))

    first_task, second_task = shared_task(unit), shared_task(other_unit)
    assert reconcile_responsibilities()["failures"] == 0
    assert first_task.get().assignee_id == first.pk
    before = second_task.get()
    assert before.assignee_id == shared.pk
    first.role_assignments.get().delete()
    second_assignment.delete()

    assert reconcile_responsibilities({first.pk})["failures"] == 0
    assert first_task.get().assignee_id == shared.pk
    untouched = second_task.get()
    assert (untouched.assignee_id, untouched.source_snapshot) == (before.assignee_id, before.source_snapshot)

    assert reconcile_responsibilities({shared.pk})["failures"] == 0
    transferred = second_task.get()
    assert transferred.assignee_id == last.pk
    assert transferred.source_snapshot["participant_ids"] == [last.pk]


def test_partial_reconciliation_with_cobatched_follower_assigns_remaining_lead(unit, user_factory):
    from datetime import timedelta
    from unittest.mock import patch

    from django.utils import timezone

    from core.models import Holder, Role, RoleAssignment
    from governance.models import ReferenceValue, ReferenceValueKind
    from governance.services.responsibilities import collect_open_responsibilities
    from tests.support.risk_governance import create_risk
    from work.models import Task
    from work.reconciliation import reconcile_responsibilities

    first = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    role = first.role_assignments.get().role
    second = user_factory(role=role, unit=unit)
    follower = user_factory(role=None, unit=unit)
    holder = Holder.objects.create(role=role, unit=unit)
    category, _ = ReferenceValue.objects.get_or_create(
        kind=ReferenceValueKind.RISK_CATEGORY, code="CONTINUITY", defaults={"label": "Continuity"}
    )
    risk = create_risk(
        unit,
        None,
        code="RSK-COBATCH-FOLLOW",
        owner_holder=holder,
        category=category,
        next_review=timezone.localdate() - timedelta(days=1),
    )
    real_template = next(
        item
        for item in collect_open_responsibilities(first, include_internal=True)["tasks"]
        if item["_source_object_id"] == str(risk.pk)
    )

    def collect_with_follower(user, **kwargs):
        result = collect_open_responsibilities(user, **kwargs)
        if user.pk == follower.pk:
            result = {
                **result,
                "tasks": [
                    *result["tasks"],
                    {**real_template, "group": "follow", "assignees": [follower.pk]},
                ],
            }
        return result

    with patch("work.reconciliation.collect_open_responsibilities", side_effect=collect_with_follower):
        assert reconcile_responsibilities()["failures"] == 0
        task = Task.objects.filter(source_type="governance", source_object_id=str(risk.pk)).get()
        departed = first if task.assignee_id == first.pk else second
        remaining = second if departed == first else first

        RoleAssignment.objects.filter(user=departed, role=role, unit=unit).delete()
        assert reconcile_responsibilities({departed.pk, follower.pk})["failures"] == 0

    task.refresh_from_db()
    assert task.assignee_id == remaining.pk
    assert set(task.source_snapshot["participant_ids"]) == {remaining.pk, follower.pk}


def test_partial_reconciliation_when_assignee_becomes_follower_reassigns_to_remaining_lead(
    unit, user_factory
):
    from datetime import timedelta

    from django.utils import timezone

    from core.models import Role
    from governance.models import (
        ContinuityPlan,
        ContinuityPlanStatus,
        ReferenceValue,
        ReferenceValueKind,
        Service,
        ServiceType,
    )
    from work.models import Task
    from work.reconciliation import reconcile_responsibilities

    first = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    second = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    if first.pk > second.pk:
        first, second = second, first
    service = Service.objects.create(
        name="Lead follower service",
        service_type=ServiceType.TECHNICAL,
        description="Service",
        unit=unit,
    )
    strategy, _ = ReferenceValue.objects.get_or_create(
        kind=ReferenceValueKind.CONTINUITY_STRATEGY,
        code="BACKUP",
        defaults={"label": "Backup"},
    )
    plan = ContinuityPlan.objects.create(
        code="BCP-LEAD-FOLLOW",
        title="Lead becomes follower",
        service=service,
        unit=unit,
        owner=second,
        submitted_by=first,
        reviewer=second,
        strategy=strategy,
        activation_criteria="Criteria",
        recovery_procedure="Procedure",
        communication_plan="Comms",
        status=ContinuityPlanStatus.DRAFT,
        next_review=timezone.localdate() + timedelta(days=30),
    )
    assert reconcile_responsibilities()["failures"] == 0
    task = Task.objects.filter(source_type="governance", source_object_id=str(plan.pk)).get()
    assert task.assignee_id == first.pk
    assert set(task.source_snapshot["participant_ids"]) == {first.pk, second.pk}

    ContinuityPlan.objects.filter(pk=plan.pk).update(status=ContinuityPlanStatus.REVIEW)
    assert reconcile_responsibilities({first.pk})["failures"] == 0
    task.refresh_from_db()
    assert task.assignee_id == second.pk
    assert task.source_snapshot["automatic_follower_ids"] == [first.pk]


def test_full_reconciliation_reassigns_deactivated_assignee_with_active_follower(unit, user_factory):
    from datetime import timedelta

    from django.contrib.auth import get_user_model
    from django.utils import timezone

    from core.models import Role
    from governance.models import (
        ContinuityPlan,
        ContinuityPlanStatus,
        ReferenceValue,
        ReferenceValueKind,
        Service,
        ServiceType,
    )
    from work.models import Task
    from work.reconciliation import reconcile_responsibilities

    reviewer = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    follower = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    service = Service.objects.create(
        name="Full deact service",
        service_type=ServiceType.TECHNICAL,
        description="Service",
        unit=unit,
    )
    strategy, _ = ReferenceValue.objects.get_or_create(
        kind=ReferenceValueKind.CONTINUITY_STRATEGY,
        code="BACKUP",
        defaults={"label": "Backup"},
    )
    plan = ContinuityPlan.objects.create(
        code="BCP-FULL-DEACT",
        title="Full reconciliation deactivated reviewer",
        service=service,
        unit=unit,
        owner=follower,
        submitted_by=follower,
        reviewer=reviewer,
        strategy=strategy,
        activation_criteria="Criteria",
        recovery_procedure="Procedure",
        communication_plan="Comms",
        status=ContinuityPlanStatus.REVIEW,
        next_review=timezone.localdate() + timedelta(days=30),
    )
    assert reconcile_responsibilities()["failures"] == 0
    task = Task.objects.filter(source_type="governance", source_object_id=str(plan.pk)).get()
    assert task.assignee_id == reviewer.pk

    get_user_model().objects.filter(pk=reviewer.pk).update(is_active=False)
    assert reconcile_responsibilities()["failures"] == 0
    task.refresh_from_db()
    assert task.assignee_id == follower.pk


def test_partial_reconciliation_normalizes_string_and_ignores_invalid_user_ids(unit, user_factory):
    from datetime import timedelta

    from django.utils import timezone

    from core.models import Holder, Role, RoleAssignment
    from governance.models import ReferenceValue, ReferenceValueKind
    from tests.support.risk_governance import create_risk
    from work.models import Task
    from work.reconciliation import reconcile_responsibilities

    first = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    role = first.role_assignments.get().role
    second = user_factory(role=role, unit=unit)
    holder = Holder.objects.create(role=role, unit=unit)
    category, _ = ReferenceValue.objects.get_or_create(
        kind=ReferenceValueKind.RISK_CATEGORY, code="CONTINUITY", defaults={"label": "Continuity"}
    )
    risk = create_risk(
        unit,
        None,
        code="RSK-NORMALIZE",
        owner_holder=holder,
        category=category,
        next_review=timezone.localdate() - timedelta(days=1),
    )
    assert reconcile_responsibilities()["failures"] == 0
    task = Task.objects.filter(source_type="governance", source_object_id=str(risk.pk)).get()
    departed = first if task.assignee_id == first.pk else second
    remaining = second if departed == first else first

    RoleAssignment.objects.filter(user=departed, role=role, unit=unit).delete()
    result = reconcile_responsibilities({str(departed.pk), "not-an-int", "9" * 5000, None, -1, 0, True})
    assert result["failures"] == 0
    task.refresh_from_db()
    assert task.assignee_id == remaining.pk
    assert task.source_snapshot["participant_ids"] == [remaining.pk]

    assert reconcile_responsibilities(set()) == {
        "created": 0,
        "updated": 0,
        "reopened": 0,
        "closed": 0,
        "failures": 0,
    }
