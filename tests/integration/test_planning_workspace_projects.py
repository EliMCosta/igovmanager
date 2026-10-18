import re

import pytest
from django.core.exceptions import PermissionDenied, ValidationError
from django.http import Http404
from django.urls import reverse
from rest_framework.test import APIClient

from core.access_control import granular_codes_for_capability
from core.models import AccessRole, Capability, CapabilityCode, RoleAssignment
from governance.models import PlanningNeed, PlanningNeedAlignment, PlanningPersonnelAction
from governance.services.planning import set_need_disposition, submit_plan_revision
from governance.services.planning_workspace import cycle_url
from tests.support.planning import _approve_plan as _approve_plan
from tests.support.planning import _approved_foundation as _approved_foundation
from tests.support.planning import _cycle as _cycle
from tests.support.planning import _decision as _decision
from tests.support.planning import _revision as _revision
from tests.support.planning import _strategic_content as _strategic_content
from tests.support.planning import _tactical_content as _tactical_content
from tests.support.planning import _tactical_plan as _tactical_plan
from tests.support.planning_workspace import _grant_planning_portfolio as _grant_planning_portfolio
from tests.support.planning_workspace import _grant_work_management as _grant_work_management
from tests.support.planning_workspace import planning_case as _fixture_planning_case
from work.models import PlanningActionProjectLink, PlanningActionRoutineLink, PlanningActionTaskLink, Project
from work.planning import create_linked_project, link_project, request_earlier_start

planning_case = _fixture_planning_case


@pytest.mark.django_db
def test_linked_projects_are_operational_idempotent_and_scope_checked(client, planning_case, user_factory):
    manager, approver, _, _, _, revision, action = planning_case
    submit_plan_revision(revision, manager, approver)
    _approve_plan(revision, approver, **_decision("ATA-LINK"))
    revision.refresh_from_db()
    snapshot = revision.snapshot
    project = create_linked_project(
        actor=manager,
        action=action,
        code="EXEC",
        title=action.title,
        description=action.description,
        manager=manager,
        planned_start=action.planned_start,
        planned_end=action.planned_end,
    )
    link_project(actor=manager, action=action, project=project)
    assert PlanningActionProjectLink.objects.filter(action=action, project=project).count() == 1
    revision.refresh_from_db()
    assert revision.snapshot == snapshot
    outsider = user_factory(role=None)
    with pytest.raises((PermissionDenied, Http404)):
        link_project(actor=outsider, action=action, project=project)
    client.force_login(manager)
    assert client.get(reverse("management:planning-action-projects", args=[action.pk])).status_code == 200
    assert (
        client.get(reverse("management:planning-action-project-create", args=[action.pk])).status_code == 200
    )
    assert (
        "Links with IT planning"
        in client.get(reverse("management:project-detail", args=[project.pk])).content.decode()
    )
    link_project(actor=manager, action=action, project=project, remove=True)
    assert not PlanningActionProjectLink.objects.filter(action=action).exists()


def _task_and_routine(manager, action, unit):
    from django.utils import timezone

    from work import routines
    from work.execution import link_execution
    from work.services import create_task

    task = create_task(actor=manager, title="Standalone", assignee=manager, unit=unit)
    link_execution(actor=manager, action=action, target=task, kind="tasks")
    today = timezone.localdate()
    routine = routines.save_routine(
        manager,
        {"title": "Inherited routine", "unit": unit, "owner": manager, "assignee": manager},
        schedule_values={"start_date": today, "effective_from": today, "frequency": "DAILY"},
    )
    link_execution(actor=manager, action=action, target=routine, kind="routines")
    return task, routine


@pytest.mark.django_db
def test_in_cycle_plan_revision_carries_project_links(client, planning_case, unit):
    from governance.models import PlanningAction
    from governance.services.planning import create_plan_revision
    from work.execution import link_execution
    from work.models import Task
    from work.services import create_task

    manager, approver, _, _, _, revision, action = planning_case
    submit_plan_revision(revision, manager, approver)
    _approve_plan(revision, approver, **_decision("ATA-INCYCLE"))
    revision.refresh_from_db()
    project = create_linked_project(
        actor=manager,
        action=action,
        code="INCYCLE",
        title=action.title,
        description=action.description,
        manager=manager,
        planned_start=action.planned_start,
        planned_end=action.planned_end,
    )
    link_project(actor=manager, action=action, project=project)
    finished = create_linked_project(
        actor=manager,
        action=action,
        code="INCYCLE-DONE",
        title="Finished project",
        description=action.description,
        manager=manager,
        planned_start=action.planned_start,
        planned_end=action.planned_end,
    )
    Project.objects.filter(pk=finished.pk).update(status="COMPLETED")
    task, routine = _task_and_routine(manager, action, unit)
    PlanningActionTaskLink.objects.filter(action=action, task=task).update(kind="CONTEXT")
    # A linked activity later moved into a project no longer fits a task link: skipped, not fatal.
    moved = create_task(actor=manager, title="Moved into a project", assignee=manager, unit=unit)
    link_execution(actor=manager, action=action, target=moved, kind="tasks")
    Task.objects.filter(pk=moved.pk).update(project=project)
    next_revision = create_plan_revision(revision.plan, manager)
    next_action = PlanningAction.objects.get(plan_revision=next_revision, predecessor_action=action)
    assert PlanningActionProjectLink.objects.filter(action=next_action, project=project).exists()
    assert not PlanningActionProjectLink.objects.filter(action=next_action, project=finished).exists()
    assert PlanningActionTaskLink.objects.get(action=next_action, task=task).kind == "CONTEXT"
    assert not PlanningActionTaskLink.objects.filter(action=next_action, task=moved).exists()
    assert PlanningActionRoutineLink.objects.filter(action=next_action, routine=routine).exists()
    # "Reuse link" offers only what the next action does not execute yet.
    client.force_login(manager)
    page = client.get(reverse("management:planning-action-projects", args=[next_action.pk]))
    assert [str(item) for item in page.context["predecessor_projects"]] == [str(finished)]
    assert not page.context["predecessor_execution"]["tasks"]
    assert not page.context["predecessor_execution"]["routines"]


@pytest.mark.django_db
def test_opening_or_discarding_a_plan_revision_keeps_linked_projects_startable(planning_case):
    from governance.models import PlanningAction
    from governance.services import pdca
    from governance.services.planning import create_plan_revision, discard_plan_revision

    manager, approver, _, _, _, revision, action = planning_case
    submit_plan_revision(revision, manager, approver)
    _approve_plan(revision, approver, **_decision("ATA-OPEN"))
    project = create_linked_project(
        actor=manager,
        action=action,
        code="OPENED",
        title=action.title,
        description=action.description,
        manager=manager,
        planned_start=action.planned_start,
        planned_end=action.planned_end,
    )
    link_project(actor=manager, action=action, project=project)
    assert pdca.require_project(project).pk == action.pk

    # The copied links carry the scope confirmed on the approved action.
    draft = create_plan_revision(revision.plan, manager)
    assert pdca.require_project(project).pk == action.pk

    # A scope changed in the draft and then dropped with it must not block the project.
    draft_action = PlanningAction.objects.get(plan_revision=draft, predecessor_action=action)
    draft_action.execution_scope = "A scope that was never approved"
    draft_action.save()
    from work.models import Task

    assert Task.objects.filter(
        source_type="governance", source_object_id=str(draft.pk), status="TODO"
    ).exists()
    discard_plan_revision(draft, manager)
    assert pdca.require_project(project).pk == action.pk
    # The coordinator's task for the dropped draft is cancelled, not done (R3-PLAN-10).
    statuses = Task.objects.filter(source_type="governance", source_object_id=str(draft.pk))
    assert set(statuses.values_list("status", flat=True)) == {"CANCELLED"}
    # The discarded draft keeps its number; the annual review takes the next one (R7-PLAN-01).
    from governance.services.planning import clone_annual_cycle

    _foundation, revisions = clone_annual_cycle(revision.plan.cycle, manager, coordinated=True)
    assert [item.revision for item in revisions] == [draft.revision + 1]


@pytest.mark.postgres
@pytest.mark.django_db(transaction=True)
def test_project_link_concurrency_is_idempotent(planning_case):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from django.contrib.auth import get_user_model
    from django.db import close_old_connections, connection

    if connection.vendor != "postgresql":
        pytest.skip("Concurrent locks require PostgreSQL.")
    manager, _, _, _, _, _, action = planning_case
    project = create_linked_project(
        actor=manager,
        action=action,
        code="RACE",
        title="Concurrent execution",
        description="Project",
        manager=manager,
        planned_start=action.planned_start,
        planned_end=action.planned_end,
    )
    link_project(actor=manager, action=action, project=project, remove=True)
    barrier = Barrier(2)

    def connect():
        close_old_connections()
        try:
            actor = get_user_model().objects.get(pk=manager.pk)
            barrier.wait(timeout=10)
            link_project(actor=actor, action=action, project=project)
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(connect) for _ in range(2)]
        for future in futures:
            future.result(timeout=20)
    assert PlanningActionProjectLink.objects.filter(action=action, project=project).count() == 1


@pytest.mark.django_db
def test_api_disposition_validation_and_project_links(planning_case):
    from rest_framework.test import APIClient

    from governance.models import PlanningNeedDisposition

    manager, _, _, _, need, revision, action = planning_case
    api = APIClient()
    api.force_authenticate(manager)
    disposition = PlanningNeedDisposition.objects.get(plan_revision=revision, need=need)
    endpoint = f"/api/v1/management/planning/dispositions/{disposition.pk}/"
    assert api.patch(endpoint, {"state": "DEFERRED", "reason": ""}, format="json").status_code == 400
    assert (
        api.patch(endpoint, {"state": "DEFERRED", "reason": "Wait for capacity"}, format="json").status_code
        == 200
    )
    creation = api.post(
        f"/api/v1/management/planning/actions/{action.pk}/create-project/",
        {
            "code": "API-EXEC",
            "title": action.title,
            "description": action.description,
            "manager": manager.pk,
            "planned_start": action.planned_start.isoformat(),
            "planned_end": action.planned_end.isoformat(),
        },
        format="json",
    )
    assert creation.status_code == 201, creation.data
    links = f"/api/v1/management/planning/actions/{action.pk}/projects/"
    assert len(api.get(links).data) == 1
    assert api.post(links, {"project": creation.data["id"]}, format="json").status_code == 200
    assert PlanningActionProjectLink.objects.filter(action=action).count() == 1


@pytest.mark.django_db
def test_annual_revision_carries_deferred_needs_and_explicit_project_reuse(client, planning_case):
    from governance.models import PlanningAction, PlanningNeedDisposition
    from governance.services.planning import clone_annual_cycle
    from governance.services.planning_workspace import cycle_url

    manager, approver, cycle, foundation, need, revision, action = planning_case
    # A second accepted need can stay in the portfolio without becoming an execution commitment.
    deferred = PlanningNeed.objects.create(
        campaign=need.campaign,
        unit=need.unit,
        requester=manager,
        code="NEXT",
        category=need.category,
        title="Next fiscal year",
        description="Valid need",
        justification="Future benefit",
        expected_outcome="Result",
    )
    PlanningNeedAlignment.objects.bulk_create(
        [
            PlanningNeedAlignment(
                need=deferred,
                institutional_objective_version=need.institutional_alignments.first().institutional_objective_version,
                rationale="Continuity",
            )
        ]
    )
    PlanningNeed.objects.filter(pk=deferred.pk).update(state="ACCEPTED")
    deferred.refresh_from_db()
    set_need_disposition(
        revision, deferred, manager, state="DEFERRED", reason="Reassess in the next fiscal year"
    )
    PlanningPersonnelAction.objects.filter(plan_revision=revision).delete()
    revision.no_personnel_reason = "Current team is sufficient"
    revision.save()
    project = create_linked_project(
        actor=manager,
        action=action,
        code="ANNUAL",
        title=action.title,
        description=action.description,
        manager=manager,
        planned_start=action.planned_start,
        planned_end=action.planned_end,
    )
    submit_plan_revision(revision, manager, approver)
    _approve_plan(revision, approver, **_decision("ANUAL"))
    revision.refresh_from_db()
    frozen_hash = revision.content_hash
    _, revisions = clone_annual_cycle(cycle, manager, coordinated=True)
    successor = revisions[0]
    decision = PlanningNeedDisposition.objects.get(plan_revision=successor, need__code="NEXT")
    assert decision.state == "DEFERRED"
    assert decision.reason == "Reassess in the next fiscal year"
    assert successor.no_personnel_reason == "Current team is sufficient"
    next_action = PlanningAction.objects.get(plan_revision=successor, predecessor_action=action)
    # Running work keeps executing the action's next revision; submission lists it as information.
    assert PlanningActionProjectLink.objects.filter(action=next_action, project=project).exists()
    client.force_login(manager)
    page = client.get(cycle_url(cycle, "plan", revision=successor, section="approvals"))
    assert [row["label"] for row in page.context["inherited_links"]] == [str(project)]
    assert reverse("management:planning-action-projects", args=[next_action.pk]) in page.content.decode()
    execution = client.get(reverse("management:planning-action-projects", args=[next_action.pk]))
    assert not execution.context["predecessor_projects"]
    link_project(actor=manager, action=next_action, project=project)
    assert PlanningActionProjectLink.objects.filter(project=project).count() == 2
    action.title = "Change with a stale object"
    with pytest.raises(ValidationError, match="cannot be changed"):
        action.save()
    revision.refresh_from_db()
    assert revision.content_hash == frozen_hash


@pytest.mark.django_db
def test_project_link_rejects_outside_cycle_units_and_restricted_action(unit, other_unit, user_factory):
    from core.models import Role
    from work.planning import action_for_user
    from work.services import create_project

    manager = user_factory(superuser=True)
    approver = user_factory(superuser=True)
    _grant_work_management(manager)
    cycle = _cycle(mode="CONSOLIDATED", manager=manager, approver=approver, unit=unit, suffix="X")
    foundation, need = _approved_foundation(cycle, manager, approver, unit)
    revision = _revision(cycle.plans.get(), foundation, manager)
    objective, indicator = _strategic_content(revision, manager)
    action, _, _ = _tactical_content(revision, objective, need, manager)
    outside = create_project(
        actor=manager,
        code="OUTSIDE",
        title="Other scope",
        description="Project",
        unit=other_unit,
        manager=manager,
        planned_start=action.planned_start,
        planned_end=action.planned_end,
    )
    with pytest.raises(PermissionDenied):
        link_project(actor=manager, action=action, project=outside)
    viewer = user_factory(role=Role.VIEWER, unit=need.unit)
    action.visibility = "RESTRICTED"
    action.save()
    with pytest.raises((PermissionDenied, Http404)):
        action_for_user(viewer, action.pk)


@pytest.mark.django_db
def test_tactical_portfolio_creation_is_reviewable_atomic_and_unique(client, planning_case):
    from work.models import ManagementPortfolio

    manager, _, cycle, _, _, revision, _ = planning_case
    _grant_planning_portfolio(manager)
    client.force_login(manager)
    plan = revision.plan
    url = reverse("management:ppm-create", args=["portfolio"]) + f"?plan={plan.pk}"
    form = client.get(url).context["form"]
    assert form["title"].value() == plan.title
    assert form["planned_start"].value() == revision.start_date
    assert form["planned_end"].value() == revision.end_date
    assert not ManagementPortfolio.objects.filter(planning_plan=plan).exists()
    values = {
        "code": "",
        "title": plan.title,
        "description": form["description"].value(),
        "objective": form["objective"].value(),
        "manager": manager.pk,
        "planned_start": str(revision.start_date),
        "planned_end": str(revision.end_date),
        "status": "PLANNED",
    }
    response = client.post(url, values)
    assert response.status_code == 302, response.content.decode()
    portfolio = ManagementPortfolio.objects.get(planning_plan=plan)
    assert portfolio.title == plan.title
    assert portfolio.unit_id is None
    assert client.post(url, values).status_code == 302
    assert ManagementPortfolio.objects.filter(planning_plan=plan).count() == 1
    overview = client.get(reverse("management:planning-cycle-detail", args=[cycle.pk]))
    assert reverse("management:ppm-detail", args=["portfolio", portfolio.pk]) in overview.content.decode()
    assert "Associated tactical IT plan" in client.get(response.url).content.decode()
    assert client.get(reverse("management:planning-portfolio", args=[plan.pk])).url == response.url


@pytest.mark.django_db
def test_tactical_portfolio_existing_link_and_projects_are_automatic(client, planning_case):
    from work.models import ManagementMembership
    from work.ppm_queries import ManagementData
    from work.ppm_services import associate, save_group
    from work.services import create_project

    manager, _, _, _, _, revision, action = planning_case
    _grant_planning_portfolio(manager)
    client.force_login(manager)
    values = dict(
        title=revision.plan.title,
        description="Execution",
        manager=manager,
        planned_start=revision.start_date,
        planned_end=revision.end_date,
    )
    portfolio = save_group(
        actor=manager, kind="portfolio", values={**values, "objective": "Execute the tactical plan"}
    )
    project = create_project(actor=manager, code="TACT-AUTO", **values)
    url = reverse("management:planning-portfolio", args=[revision.plan_id])
    response = client.get(url)
    assert str(response.context["form"]["portfolio"].value()) == str(portfolio.pk)
    assert not portfolio.planning_plan_id
    assert client.post(url, {"portfolio": portfolio.pk}).status_code == 302
    portfolio.refresh_from_db()
    link_project(actor=manager, action=action, project=project)
    assert ManagementData(manager).project_ids(portfolio) == {project.pk}
    from work.ppm_services import suggested_group_dates

    assert suggested_group_dates(manager, portfolio) == {
        "start": str(project.planned_start),
        "end": str(project.planned_end),
    }
    assert not ManagementMembership.objects.filter(portfolio=portfolio, project=project).exists()
    associate(actor=manager, parent=portfolio, child=project)
    assert ManagementData(manager).row(portfolio)["metrics"]["projects"] == 1
    # Removing the action link preserves an independently created association.
    link_project(actor=manager, action=action, project=project, remove=True)
    assert ManagementData(manager).project_ids(portfolio) == {project.pk}
    ManagementMembership.objects.filter(portfolio=portfolio).delete()
    assert ManagementData(manager).project_ids(portfolio) == set()


@pytest.mark.django_db
def test_tactical_portfolio_requires_both_permissions_and_rejects_conflicts(
    client, planning_case, user_factory, unit
):
    from work.models import ManagementPortfolio
    from work.planning import link_plan_portfolio
    from work.ppm_services import save_group

    manager, _, _, _, _, revision, _ = planning_case
    _grant_planning_portfolio(manager)
    values = dict(
        title=revision.plan.title,
        description="Execution",
        objective="Execute",
        manager=manager,
        planned_start=revision.start_date,
        planned_end=revision.end_date,
    )
    first = save_group(actor=manager, kind="portfolio", values=values)
    second = save_group(actor=manager, kind="portfolio", values=values)
    link_plan_portfolio(actor=manager, plan=revision.plan, portfolio=first)
    with pytest.raises(ValidationError, match="already has an association"):
        link_plan_portfolio(actor=manager, plan=revision.plan, portfolio=second)
    with pytest.raises(ValidationError):
        save_group(actor=manager, kind="portfolio", values=values, planning_plan=revision.plan)
    assert ManagementPortfolio.objects.count() == 2
    outsider = user_factory()
    client.force_login(outsider)
    assert client.get(reverse("management:planning-portfolio", args=[revision.plan_id])).status_code in {
        403,
        404,
    }
    with pytest.raises((PermissionDenied, Http404)):
        link_plan_portfolio(actor=outsider, plan=revision.plan, portfolio=second)


@pytest.mark.django_db
def test_planning_project_unit_is_selected_only_when_unambiguous(client, planning_case, unit, other_unit):
    from governance.models import PlanningCycle, Product

    manager, _, cycle, _, _, _, action = planning_case
    PlanningCycle.objects.filter(pk=cycle.pk).update(scope="SELECTED_UNITS")
    # Reconstruct the pre-existing scope without changing a live initialized cycle.
    membership = PlanningCycle.covered_units.through
    membership.objects.bulk_create(
        [
            membership(planningcycle=cycle, organizationunit=unit),
            membership(planningcycle=cycle, organizationunit=other_unit),
        ]
    )
    product = Product.objects.create(
        name="Plan product",
        unit=unit,
        owner=manager,
        description="Product",
        purpose="Execute the plan",
        expected_results="Deliveries",
    )
    role = AccessRole.objects.get(code="PLANNING_WORK_MANAGER_TEST")
    role.capabilities.add(
        *Capability.objects.filter(code__in=granular_codes_for_capability(CapabilityCode.PRODUCTS_MANAGE))
    )
    client.force_login(manager)
    url = reverse("management:planning-action-project-create", args=[action.pk])
    # An action with no product or service to preselect: the field says starting needs one (R10-PLAN-03).
    help_text = client.get(url).context["form"].fields["version_links"].help_text
    assert help_text.startswith("Required to start the project:")
    action.products.add(product)
    response = client.get(url)
    form = response.context["form"]
    assert form.fields["version_links"].help_text.startswith("Select at least one product or service")
    assert not form["unit"].value()
    assert [item["id"] for item in form.fields["version_links"].widget.items if item["item_only"]] == [
        str(product.pk)
    ]
    assert "Create and bind project" in response.content.decode()
    membership.objects.filter(planningcycle=cycle, organizationunit=other_unit).delete()
    assert str(client.get(url).context["form"]["unit"].value()) == str(unit.pk)
    posted = client.post(url, {"title": "My choice", "unit": "", "products": []})
    assert not posted.context["form"]["unit"].value()
    assert not any(item["item_only"] for item in posted.context["form"].fields["version_links"].widget.items)


@pytest.mark.django_db
def test_portfolio_binds_tactical_not_strategic_and_validates_scope(client, planning_case, unit):
    from work.planning import link_plan_portfolio
    from work.ppm_services import save_group

    manager, approver, _, _, _, revision, _ = planning_case
    _grant_planning_portfolio(manager)
    cycle = _cycle(mode="SEPARATE", manager=manager, approver=approver, unit=unit, suffix="PORTFOLIO")
    tactical_plan = _tactical_plan(cycle)
    strategic_plan = cycle.plans.get(kind="STRATEGIC")
    values = dict(
        title=tactical_plan.title,
        description="Execution",
        objective="Execute",
        manager=manager,
        planned_start=revision.start_date,
        planned_end=revision.end_date,
    )
    wrong_scope = save_group(actor=manager, kind="portfolio", values=values)
    portfolio = save_group(actor=manager, kind="portfolio", values={**values, "unit": unit})
    with pytest.raises(ValidationError, match="coverage must match"):
        link_plan_portfolio(actor=manager, plan=tactical_plan, portfolio=wrong_scope)
    with pytest.raises(Http404):
        link_plan_portfolio(actor=manager, plan=strategic_plan, portfolio=portfolio)
    link_plan_portfolio(actor=manager, plan=tactical_plan, portfolio=portfolio)
    portfolio.refresh_from_db()
    assert portfolio.planning_plan_id == tactical_plan.pk
    client.force_login(manager)
    assert (
        client.get(reverse("management:ppm-create", args=["portfolio"]) + "?plan=invalid").status_code == 404
    )


@pytest.mark.django_db
@pytest.mark.parametrize("mode", ["SEPARATE", "CONSOLIDATED"])
def test_portfolio_link_opens_its_tactical_plan(client, planning_case, mode):
    from tests.support.frontend import Elements
    from work.ppm_services import save_group

    manager, approver, cycle, _, _, revision, _ = planning_case
    _grant_planning_portfolio(manager)
    if mode == "SEPARATE":
        cycle = _cycle(mode=mode, manager=manager, approver=approver, suffix="PORTFOLIO-LINK")
    plan = _tactical_plan(cycle) if mode == "SEPARATE" else cycle.plans.get(kind="CONSOLIDATED")
    portfolio = save_group(
        actor=manager,
        kind="portfolio",
        values=dict(
            title="Portfolio navigation",
            description="Execution",
            objective="Deliver",
            manager=manager,
            planned_start=revision.start_date,
            planned_end=revision.end_date,
            unit=plan.unit,
        ),
        planning_plan=plan,
    )
    client.force_login(manager)
    response = client.get(reverse("management:ppm-detail", args=["portfolio", portfolio.pk]))
    assert response.status_code == 200
    html = response.content.decode().split("Associated tactical IT plan</h2>", 1)[1]
    href = next(attrs["href"] for tag, attrs in Elements(html).elements if tag == "a")
    opened = client.get(href, follow=True)
    assert opened.status_code == 200
    assert opened.context["focused_plan"].pk == plan.pk


@pytest.mark.django_db
def test_inherited_portfolio_projects_require_planning_visibility(planning_case, user_factory):
    from work.permissions import project_queryset_for_user
    from work.ppm_queries import ManagementData
    from work.ppm_services import save_group

    manager, _, _, _, _, revision, action = planning_case
    _grant_planning_portfolio(manager)
    values = dict(
        title="Execution",
        description="Project",
        manager=manager,
        planned_start=revision.start_date,
        planned_end=revision.end_date,
    )
    project = create_linked_project(actor=manager, action=action, code="PLAN-VISIBILITY", **values)
    portfolio = save_group(
        actor=manager,
        kind="portfolio",
        values={**values, "objective": "Execute"},
        planning_plan=revision.plan,
    )
    role = AccessRole.objects.create(code="PORTFOLIO_READER_ONLY", name="Operational reader")
    role.capabilities.add(
        *Capability.objects.filter(
            code__in=[
                code
                for cap in [CapabilityCode.PROJECTS_MANAGE, CapabilityCode.MANAGEMENT_PORTFOLIOS_MANAGE]
                for code in granular_codes_for_capability(cap)
                if code.endswith(".read")
            ]
        )
    )
    reader = user_factory(role=role)
    assert project_queryset_for_user(reader).filter(pk=project.pk).exists()
    assert ManagementData(reader).project_ids(portfolio) == set()
    assert ManagementData(manager).project_ids(portfolio) == {project.pk}


@pytest.mark.django_db
def test_portfolio_creation_does_not_offer_an_unavailable_institutional_scope(client, planning_case, unit):
    manager, _, _, _, _, revision, _ = planning_case
    role = AccessRole.objects.create(code="PORTFOLIO_UNIT_ONLY", name="Unit portfolios")
    role.capabilities.add(
        *Capability.objects.filter(
            code__in=granular_codes_for_capability(CapabilityCode.MANAGEMENT_PORTFOLIOS_MANAGE)
        )
    )
    RoleAssignment.objects.create(user=manager, role=role, unit=unit)
    client.force_login(manager)
    response = client.get(reverse("management:planning-portfolio", args=[revision.plan_id]))
    assert response.status_code == 200
    assert not response.context["can_create_portfolio"]
    assert "Create IT Tactical Plan Portfolio" not in response.content.decode()
    assert (
        client.get(
            reverse("management:ppm-create", args=["portfolio"]) + f"?plan={revision.plan_id}"
        ).status_code
        == 403
    )


@pytest.mark.django_db
@pytest.mark.locale("en")
def test_reader_of_action_execution_is_told_who_links_and_how_to_ask(client, planning_case):
    from core.forms import person_label

    manager, approver, _, _, _, revision, action = planning_case
    submit_plan_revision(revision, manager, approver)
    _approve_plan(revision, approver, **_decision("ATA-ASK"))
    url = reverse("management:planning-action-projects", args=[action.pk])

    client.force_login(manager)
    assert client.get(url).context["link_contacts"] is None
    client.force_login(approver)
    response = client.get(url)

    assert person_label(manager) in response.context["link_contacts"]
    assert "The cycle coordination links projects" in response.content.decode()


@pytest.mark.django_db
@pytest.mark.locale("en")
def test_a_waiting_project_asks_for_an_earlier_start_and_hears_when_it_can_start(
    client, planning_case, user_factory
):
    from datetime import timedelta

    from django.utils import timezone, translation

    from core.forms import person_label
    from core.localization import localized_date
    from core.models import Notification, NotificationSeverity
    from governance.models import PlanningAction
    from governance.services.planning import create_plan_revision
    from governance.services.planning_value import traceability

    manager, approver, _, _, need, revision, action = planning_case
    today = timezone.localdate()
    PlanningAction.objects.filter(pk=action.pk).update(planned_start=today + timedelta(days=3))
    submit_plan_revision(revision, manager, approver)
    _approve_plan(revision, approver, **_decision("ATA-LATER"))
    # The demand leads to the action's execution page, and says a project comes next (R10-PLAN-03).
    from governance.services.planning_value import demand_next_action

    demand = type(need.inventory_item).objects.get(pk=need.inventory_item_id)
    (row,) = traceability(manager, demand)
    assert row["url"] == reverse("management:planning-action-projects", args=[action.pk])
    step = demand_next_action(demand, [], actor=manager)
    assert step["action"] == f"Create or link a project for action {action.code}"
    # It leads to the action's execution page and names its owner (R11-PLAN-03).
    assert step["action_url"] == reverse("management:planning-action-projects", args=[action.pk])
    assert step["responsible"] == person_label(action.owner)
    project_manager = user_factory(superuser=True)
    project_manager.set_unusable_password()  # an SSO account: no local MFA enrollment
    project_manager.save(update_fields=["password"])
    _grant_work_management(project_manager)
    project = create_linked_project(
        actor=manager,
        action=action,
        code="WAITS",
        title=action.title,
        description=action.description,
        manager=project_manager,
        planned_start=today,
        planned_end=action.planned_end,
    )
    link_project(actor=manager, action=action, project=project)
    assert demand_next_action(demand, [])["action"] == "Deliver the plan actions; then verify the outcome"
    # Linked ahead of its window: the notice says when execution starts, not that it covers it (R4-PLAN-04).
    linked = Notification.objects.get(
        recipient=project_manager, dedup_key__startswith="planning-project-link:"
    )
    with translation.override("en"):
        assert linked.display_message == (
            f"Linked to plan action {action.code}; execution starts on "
            f"{localized_date(today + timedelta(days=3))}."
        )

    client.force_login(project_manager)
    page = client.get(reverse("management:project-detail", args=[project.pk])).content.decode()
    assert f"Request an earlier start of {action.code}" in page
    # Its authorizing strategic action starts later too (the action stands in for it): say so (R5-PLAN-03).
    PlanningAction.objects.filter(pk=action.pk).update(strategic_action=action)
    client.post(
        reverse("management:project-request-earlier-start", args=[project.pk, action.pk]),
        {"reason": "The supplier is ready.", "return_to": "detail"},
    )
    PlanningAction.objects.filter(pk=action.pk).update(strategic_action=None)
    request = Notification.objects.get(recipient=manager, about=f"governance.planningaction:{action.pk}")
    assert request.severity == NotificationSeverity.ACTION
    assert (
        f"Open drafts of the strategic plan ({action.code} starts on {localized_date(today + timedelta(days=3))}) "
        "and of the tactical plan, approve the strategic one first, then the tactical one, changing the planned "
        "starts. The supplier is ready."
    ) in request.message
    # The coordinator lands where a revision of the strategic action's plan opens (R4-PLAN-04, R6-PLAN-04).
    assert request.link == cycle_url(revision.plan.cycle, "overview", plan=action.plan_revision.plan)
    # Asked once: the project says so instead of offering the request again.
    page = client.get(reverse("management:project-detail", args=[project.pk])).content.decode()
    assert f"Request an earlier start of {action.code}" not in page
    assert f"Earlier start of {action.code} requested on" in page
    again = client.post(
        reverse("management:project-request-earlier-start", args=[project.pk, action.pk]),
        {"reason": "Again."},
        follow=True,
    ).content.decode()
    assert "Earlier start already requested on" in again

    # The coordination brings the start forward through a revision of the plan.
    draft = create_plan_revision(revision.plan, manager)
    moved = PlanningAction.objects.get(plan_revision=draft, predecessor_action=action)
    # Opened (read) or not, the draft reminds of the request beside the action and in the next actions until
    # it moves the start (R11-PLAN-03).
    Notification.objects.filter(pk=request.pk).update(read_at=timezone.now())
    client.force_login(manager)
    reminder = (
        f"Earlier start of {action.code} requested on {localized_date(today)} for project {project.code}: "
        "move its planned start."
    )
    edit = reverse("management:planning-content-edit", args=["action", draft.pk, moved.pk])
    overview = client.get(cycle_url(revision.plan.cycle, "overview", revision=draft)).content.decode()
    linked = re.compile(rf'<a href="{re.escape(edit)}[^"]*">{re.escape(reminder)}</a>')
    assert linked.search(overview)
    actions = cycle_url(revision.plan.cycle, "plan", revision=draft, section="actions")
    assert linked.search(client.get(actions).content.decode())
    PlanningAction.objects.filter(pk=moved.pk).update(planned_start=today)
    assert reminder not in client.get(actions).content.decode()
    # The demand shows the action once, with its open draft beside the version in force.
    (row,) = traceability(manager, need.inventory_item)
    assert (row["action"], row["draft"], row["history"]) == (action, moved, [])
    # The API keeps listing each revision's copy.
    api = APIClient()
    api.force_authenticate(manager)
    trace = api.get(f"/api/v1/management/planning/value/needs/{need.inventory_item_id}/trace/").json()
    assert sorted((item["action"], item["plan_revision"]) for item in trace["commitments"]) == sorted(
        [(str(action.pk), str(revision.pk)), (str(moved.pk), str(draft.pk))]
    )
    submit_plan_revision(draft, manager, approver)
    _approve_plan(draft, approver, **_decision("ATA-EARLIER"))

    notice = Notification.objects.get(
        recipient=project_manager, dedup_key__startswith="planning-action-window:"
    )
    assert notice.severity == NotificationSeverity.INFO
    with translation.override("en"):
        assert notice.display_title.endswith(f"— you can start {project.code}")
    request.refresh_from_db()
    assert request.read_at is not None
    (row,) = traceability(manager, need.inventory_item)
    assert (row["action"], row["draft"], row["history"]) == (moved, None, [action])

    # The start is due now: there is nothing left to ask for.
    url = reverse("management:project-request-earlier-start", args=[project.pk, moved.pk])
    assert client.post(url, {"reason": "Again."}).status_code == 403
    with pytest.raises(PermissionDenied, match="does not wait"):
        request_earlier_start(actor=project_manager, project=project, action=moved)


@pytest.mark.django_db
@pytest.mark.locale("en")
def test_the_earlier_start_reminder_names_the_project_only_to_who_may_see_it(planning_case, user_factory):
    from datetime import timedelta

    from django.utils import timezone

    from core.localization import localized_date
    from governance.models import PlanningAction
    from governance.services.planning import create_plan_revision
    from work.planning import earlier_start_notices

    manager, approver, cycle, _, _, revision, action = planning_case
    today = timezone.localdate()
    PlanningAction.objects.filter(pk=action.pk).update(planned_start=today + timedelta(days=3))
    submit_plan_revision(revision, manager, approver)
    _approve_plan(revision, approver, **_decision("ATA-HIDDEN"))
    project_manager = user_factory(superuser=True)
    _grant_work_management(project_manager)
    project = create_linked_project(
        actor=manager,
        action=action,
        code="HIDES",
        title=action.title,
        description=action.description,
        manager=project_manager,
        planned_start=today,
        planned_end=action.planned_end,
    )
    link_project(actor=manager, action=action, project=project)
    request_earlier_start(actor=project_manager, project=project, action=action, reason="Ready.")

    draft = create_plan_revision(revision.plan, manager)
    moved = PlanningAction.objects.get(plan_revision=draft, predecessor_action=action)
    # A plan editor without project access reads the reminder without the project's code (R12 review).
    role = AccessRole.objects.create(code="PLAN_EDITOR", name="Plan editor")
    role.capabilities.add(
        *Capability.objects.filter(code__in=granular_codes_for_capability(CapabilityCode.PLANNING_MANAGE))
    )
    editor = user_factory(role=role, unit=None)

    (notice,) = earlier_start_notices(draft, editor, cycle)
    assert str(notice) == (
        f"Earlier start of {moved.code} requested on {localized_date(today)}: move its planned start."
    )
    (visible_notice,) = earlier_start_notices(draft, manager, cycle)
    assert f"for project {project.code}" in str(visible_notice)


@pytest.mark.django_db
@pytest.mark.locale("en")
def test_a_waiting_task_shows_the_start_of_the_revision_in_force(planning_case, user_factory, client):
    from datetime import timedelta

    from django.utils import timezone

    from governance.models import PlanningAction
    from governance.services.planning import create_plan_revision
    from work.execution import mark_awaiting_project
    from work.models import Task
    from work.services import create_task

    manager, approver, _, _, _, revision, action = planning_case
    today = timezone.localdate()
    PlanningAction.objects.filter(pk=action.pk).update(planned_start=today + timedelta(days=10))
    submit_plan_revision(revision, manager, approver)
    _approve_plan(revision, approver, **_decision("ATA-WAIT"))
    project_manager = user_factory(superuser=True)
    project_manager.set_unusable_password()  # an SSO account: no local MFA enrollment
    project_manager.save(update_fields=["password"])
    _grant_work_management(project_manager)
    project = create_linked_project(
        actor=manager,
        action=action,
        code="WAITS-FROM",
        title=action.title,
        description=action.description,
        manager=project_manager,
        planned_start=today + timedelta(days=10),
        planned_end=action.planned_end,
    )
    root = project.tasks.get(structure_type="PACKAGE", parent__isnull=True)
    existing = create_task(
        actor=project_manager, project=project, assignee=project_manager, title="Survey the site", parent=root
    )
    # The coordination brings the start forward: the superseded revision's date no longer counts (R8-PLAN-03).
    draft = create_plan_revision(revision.plan, manager)
    PlanningAction.objects.filter(plan_revision=draft, predecessor_action=action).update(
        planned_start=today + timedelta(days=3)
    )
    submit_plan_revision(draft, manager, approver)
    _approve_plan(draft, approver, **_decision("ATA-WAIT-EARLIER"))
    new = create_task(
        actor=project_manager, project=project, assignee=project_manager, title="Map the route", parent=root
    )

    tasks = list(Task.objects.filter(pk__in=[existing.pk, new.pk]).select_related("project"))
    mark_awaiting_project(tasks)
    # The start gate's date, not the project's own later planned start (R9-PLAN-04).
    assert [task.awaiting_project for task in tasks] == [{"from": today + timedelta(days=3)}] * 2
    # The project page offers to bring its planned start to what the plan now allows, prefilled.
    client.force_login(project_manager)
    page = client.get(reverse("management:project-detail", args=[project.pk])).content.decode()
    allowed = today + timedelta(days=3)
    assert f"The plan now allows starting on {allowed:%m/%d/%Y}: adjust the planned start." in page
    edit = reverse("management:project-edit", args=[project.pk]) + f"?planned_start={allowed:%Y-%m-%d}"
    assert f'href="{edit}' in page
    assert f'value="{allowed:%Y-%m-%d}"' in client.get(edit).content.decode()
    # The window open, the gate passes: the tasks wait for the project's start with no date.
    PlanningAction.objects.filter(plan_revision=draft, predecessor_action=action).update(planned_start=today)
    mark_awaiting_project(tasks)
    assert [task.awaiting_project for task in tasks] == [{"from": None}] * 2
    # Not under a plan action, a planned project's tasks wait for its own planned start.
    from work.models import PlanningActionProjectLink

    PlanningActionProjectLink.objects.filter(project=project).delete()
    mark_awaiting_project(tasks)
    assert [task.awaiting_project for task in tasks] == [{"from": today + timedelta(days=10)}] * 2


@pytest.mark.django_db
@pytest.mark.locale("en")
def test_an_approved_revision_that_keeps_the_window_still_answers_the_earlier_start_request(
    planning_case, user_factory
):
    from datetime import timedelta

    from django.utils import timezone

    from core.models import Notification
    from governance.models import PlanningAction
    from governance.services.planning import create_plan_revision

    manager, approver, _, _, _, revision, action = planning_case
    today = timezone.localdate()
    PlanningAction.objects.filter(pk=action.pk).update(planned_start=today + timedelta(days=3))
    submit_plan_revision(revision, manager, approver)
    _approve_plan(revision, approver, **_decision("ATA-KEEP"))
    project_manager = user_factory(superuser=True)
    _grant_work_management(project_manager)
    project = create_linked_project(
        actor=manager,
        action=action,
        code="KEEPS",
        title=action.title,
        description=action.description,
        manager=project_manager,
        planned_start=today,
        planned_end=action.planned_end,
    )
    link_project(actor=manager, action=action, project=project)
    request_earlier_start(actor=project_manager, project=project, action=action, reason="Ready.")
    request = Notification.objects.get(recipient=manager, about=f"governance.planningaction:{action.pk}")

    # The coordination approves a revision that keeps the start: that is its answer (M2).
    draft = create_plan_revision(revision.plan, manager)
    # Unchanged, it reuses the approval of the revision it revises.
    assert submit_plan_revision(draft, manager, approver).state == "APPROVED"

    request.refresh_from_db()
    assert request.read_at is not None


@pytest.mark.django_db
@pytest.mark.locale("en")
def test_the_coordinator_of_the_cycle_is_sent_to_the_plan_instead_of_asking_themself(client, planning_case):
    from datetime import timedelta

    from django.utils import timezone

    from core.models import Notification
    from governance.models import PlanningAction

    manager, approver, _, _, _, revision, action = planning_case
    today = timezone.localdate()
    PlanningAction.objects.filter(pk=action.pk).update(planned_start=today + timedelta(days=3))
    submit_plan_revision(revision, manager, approver)
    _approve_plan(revision, approver, **_decision("ATA-OWNER"))
    _grant_work_management(manager)
    project = create_linked_project(
        actor=manager,
        action=action,
        code="OWNED",
        title=action.title,
        description=action.description,
        manager=manager,
        planned_start=today,
        planned_end=action.planned_end,
    )
    link_project(actor=manager, action=action, project=project)

    client.force_login(manager)
    page = client.get(reverse("management:project-detail", args=[project.pk])).content.decode()
    assert (
        f"You coordinate this cycle: bring the start of {action.code} forward in a revision of the plan."
        in page
    )
    plan = cycle_url(revision.plan.cycle, "overview", plan=revision.plan)
    assert f'<a href="{plan}&' in page.replace("&amp;", "&")
    assert f"Request an earlier start of {action.code}" not in page
    url = reverse("management:project-request-earlier-start", args=[project.pk, action.pk])
    refused = client.post(url, {"reason": "Mine."}, follow=True).content.decode()
    assert "You coordinate this cycle: bring the start forward in a revision of the plan." in refused
    assert not Notification.objects.filter(about=f"governance.planningaction:{action.pk}").exists()
