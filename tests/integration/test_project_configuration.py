import re
from datetime import date

import pytest
from django.core.exceptions import PermissionDenied, ValidationError
from django.urls import reverse

from core.models import ModuleConfiguration, Role, RoleAssignment
from governance.models import Service
from tests.support.client import without_analysis, without_analysis_html
from tests.support.frontend import has_control
from tests.support.planning_helpers import link_project_product as link_project_product
from tests.support.planning_helpers import plan_execution as plan_execution
from tests.support.work import grant_work_management as grant_work_management
from work.forms import ProjectForm
from work.models import ProjectMember
from work.permissions import can_manage_project, can_view_project_detail, project_queryset_for_user
from work.project_configuration import planning_issues, portfolio_issues
from work.services import create_project, transition_project, update_project

pytestmark = pytest.mark.django_db


@pytest.fixture
def setup_project(unit, user_factory):
    actor = user_factory(unit=unit)
    grant_work_management(actor, unit=unit)
    from tests.support.portfolio import grant

    grant(actor, unit, "portfolio.products", "portfolio.services")
    project = create_project(
        actor=actor,
        code="CONFIG",
        title="Settings",
        description="Project",
        manager=actor,
        unit=unit,
        planned_start=date(2026, 1, 1),
        planned_end=date(2027, 12, 31),
    )
    return actor, project


def service_for(project, owner=None, unit=None):
    return Service.objects.create(
        name="Linked service",
        description="Service",
        service_type="BUSINESS",
        unit=unit or project.unit,
        owner=owner,
    )


def test_defaults_api_and_settings_navigation(setup_project, client):
    actor, project = setup_project
    assert project.approach == "TRADITIONAL" and not project.scrum_enabled
    client.force_login(actor)
    url = f"/api/v1/portfolio/projects/{project.pk}/"
    assert client.patch(url, {"approach": "HYBRID"}, content_type="application/json").status_code == 400
    assert (
        client.patch(url, {"product_manager": actor.pk}, content_type="application/json").status_code == 400
    )
    response = client.get(reverse("management:project-edit", args=[project.pk]))
    assert response.status_code == 200
    body = without_analysis_html(response.content.decode())
    assert 'name="product_manager"' not in body
    assert 'name="services"' not in body and 'name="scrum_enabled"' in body
    assert "data-project-catalog-links" in body
    assert "data-project-tabs" in body and 'aria-current="page"' in body
    navigation = body.split("data-project-tabs", 1)[1].split("</nav>", 1)[0]
    assert re.findall(r'href="([^"]+)"', navigation)[-2:] == [
        reverse("management:project-edit", args=[project.pk]),
        reverse("management:project-workspace", args=[project.pk, "history"]),
    ]


def test_portfolio_owners_are_dynamic_deduplicated_and_read_only(setup_project, user_factory, client):
    actor, project = setup_project
    owner = user_factory(unit=project.unit)
    replacement = user_factory(unit=project.unit)
    for person in (owner, replacement):
        grant_work_management(person, unit=project.unit)
    product = link_project_product(project, owner)
    service = service_for(project, owner)
    project = update_project(actor=actor, project=project, services=[service])
    assert list(project.product_managers) == [owner]
    assert not ProjectMember.objects.filter(project=project, user=owner).exists()
    assert can_view_project_detail(owner, project)
    assert project_queryset_for_user(owner, detail=True).filter(pk=project.pk).exists()
    assert not can_manage_project(owner, project)
    client.force_login(owner)
    assert client.get(reverse("management:project-edit", args=[project.pk])).status_code == 403
    assert (
        client.patch(
            f"/api/v1/portfolio/projects/{project.pk}/", {"title": "No"}, content_type="application/json"
        ).status_code
        == 403
    )
    product.owner = replacement
    product.save()
    assert can_view_project_detail(owner, project)  # Still owns the service.
    update_project(actor=actor, project=project, services=[])
    assert not can_view_project_detail(owner, project)
    assert can_view_project_detail(replacement, project)
    ProjectMember.objects.create(project=project, user=owner, unit=project.unit, added_by=actor)
    assert can_view_project_detail(owner, project)
    client.force_login(actor)
    data = client.get(f"/api/v1/portfolio/projects/{project.pk}/").json()
    assert data["product_managers"] == [{"id": replacement.pk, "name": replacement.username}]
    assert "product_manager" not in data


def test_activation_and_active_link_changes_require_portfolio(setup_project):
    actor, project = setup_project
    plan_execution(project=project)
    project.products.clear()
    with pytest.raises(ValidationError, match="product"):
        transition_project(actor=actor, project=project, target_status="ACTIVE")
    # The pending item leads to the settings' product section (R10-PLAN-03).
    (issue,) = portfolio_issues(project, actor)
    assert issue.url == reverse("management:project-edit", args=[project.pk]) + "#id_version_links_group"
    service = service_for(project)
    project = update_project(actor=actor, project=project, services=[service])
    with pytest.raises(ValidationError, match=service.name):
        transition_project(actor=actor, project=project, target_status="ACTIVE")
    service.owner = actor
    service.save()
    project = transition_project(actor=actor, project=project, target_status="ACTIVE")
    with pytest.raises(ValidationError):
        update_project(actor=actor, project=project, services=[])
    assert project.services.filter(pk=service.pk).exists()
    service.owner = None
    service.save()
    assert portfolio_issues(project, actor)
    project.refresh_from_db()
    assert project.status == "ACTIVE"
    # Existing execution can still edit unrelated settings.
    update_project(actor=actor, project=project, title="Operational", services=[service])
    project = transition_project(actor=actor, project=project, target_status="PAUSED", justification="Pause")
    with pytest.raises(ValidationError):
        transition_project(actor=actor, project=project, target_status="ACTIVE")


def test_hidden_links_preserved_and_not_exposed(setup_project, other_unit, user_factory, client):
    actor, project = setup_project
    other = user_factory(unit=other_unit)
    hidden = service_for(project, other, unit=other_unit)
    project.services.add(hidden)
    with pytest.raises(PermissionDenied):
        update_project(actor=actor, project=project, services=[hidden])
    update_project(actor=actor, project=project, services=[])
    assert project.services.filter(pk=hidden.pk).exists()
    client.force_login(actor)
    data = client.get(f"/api/v1/portfolio/projects/{project.pk}/").json()
    assert data["services"] == [] and data["product_managers"] == []
    assert hidden.pk not in ProjectForm(instance=project, actor=actor).catalog_item_fields[
        "services"
    ].queryset.values_list("pk", flat=True)
    assert not can_view_project_detail(other, project)


def test_inactive_portfolio_owner_blocks_api_activation(setup_project, user_factory, client):
    actor, project = setup_project
    plan_execution(project=project)
    owner = user_factory(unit=project.unit)
    service = service_for(project, owner)
    update_project(actor=actor, project=project, services=[service])
    owner.is_active = False
    owner.save()
    assert owner not in project.product_managers
    client.force_login(actor)
    response = client.post(
        f"/api/v1/portfolio/projects/{project.pk}/activate/", {}, content_type="application/json"
    )
    assert response.status_code == 400 and service.name in str(response.json())
    project.refresh_from_db()
    assert project.status == "PLANNED"


def test_derived_participation_does_not_grant_operational_capabilities(setup_project, user_factory):
    from core.models import AccessRole, Capability, RoleAssignment
    from work.permissions import (
        can_claim_task,
        can_execute_task,
        can_manage_task,
        can_view_task,
        task_queryset_for_user,
    )
    from work.services import create_task

    actor, project = setup_project
    owner = user_factory(role=None)
    role = AccessRole.objects.create(code="PORTFOLIO-READER", name="Read")
    role.capabilities.add(
        *Capability.objects.filter(code__in=["portfolio.projects.read", "management.tasks.read"])
    )
    RoleAssignment.objects.create(user=owner, role=role, unit=project.unit)
    link_project_product(project, owner)
    task = create_task(
        actor=actor,
        project=project,
        assignee=actor,
        title="Delivery",
        description="Lookup",
        structure_type="PACKAGE",
    )
    assert can_view_task(owner, task)
    assert task_queryset_for_user(owner).filter(pk=task.pk).exists()
    assert not can_manage_project(owner, project)
    assert not can_manage_task(owner, task)
    assert not can_execute_task(owner, task)
    assert not can_claim_task(owner, task)
    assert not project.memberships.filter(user=owner).exists()


def test_settings_post_and_audit(setup_project, client):
    actor, project = setup_project
    service = service_for(project, actor)
    client.force_login(actor)
    values = {
        "code": project.code,
        "title": "Saved settings",
        "description": project.description,
        "unit": project.unit_id,
        "manager": actor.pk,
        "manager_role": "PROJECT_MANAGER",
        "approach": "TRADITIONAL",
        "priority": "NORMAL",
        "planned_start": "2026-01-01",
        "planned_end": "2027-12-31",
        "version_links_present": "1",
        "version_links_services": [str(service.pk)],
    }
    response = client.post(reverse("management:project-edit", args=[project.pk]), values)
    assert response.status_code == 302
    project.refresh_from_db()
    assert project.title == values["title"]
    assert list(project.services.all()) == [service]
    event = project.activities.filter(event_type="UPDATED").latest("created_at")
    assert event.actor_id == actor.pk and event.metadata["before"]["services"] == []
    assert event.metadata["after"]["services"] == [str(service.pk)]


def test_settings_say_a_rescheduling_save_waits_for_confirmation(setup_project, client):
    from work.services import create_task

    actor, project = setup_project
    create_task(actor=actor, project=project, title="Anchored", assignee=actor, working_duration=2)
    client.force_login(actor)
    values = {
        "code": project.code,
        "title": project.title,
        "description": project.description,
        "unit": project.unit_id,
        "manager": actor.pk,
        "manager_role": project.manager_role,
        "approach": project.approach,
        "priority": project.priority,
        "planned_start": "2026-03-02",
        "planned_end": "2027-12-31",
    }
    url = reverse("management:project-edit", args=[project.pk])
    # Opened from "adjust the planned start", the form posts back to the same page and lands on the preview
    # (R11-PLAN-02).
    response = client.post(f"{url}?planned_start=2026-03-02", values)
    html = response.content.decode()
    preview = response.context["form"].schedule_preview
    assert f'action="{url}?planned_start=2026-03-02#schedule-preview"' in html
    # A warning on top and beside the submit leads to the preview, which follows the dates, and the submit
    # confirms (R10-PLAN-02).
    warning = '<a href="#schedule-preview">Review the schedule changes below, then confirm to save.</a>'
    assert html.count(warning) == 1
    # Beside the sticky submit the preview may sit above: no direction (R12-PLAN-03).
    assert '<a href="#schedule-preview">Review the schedule changes, then confirm to save.</a>' in html
    # Its dates are localized.
    section = html.split('id="schedule-preview"')[1].split("</section>")[0]
    assert "03/02/2026" in section and "2026-03-02" not in section
    assert (
        html.index('name="planned_end"')
        < html.index('id="schedule-preview"')
        < html.index("Calendar exceptions")
    )
    assert has_control(html, "Confirm schedule changes", tag="button") and "Save settings" not in html
    # The heading still shows the stored dates.
    heading = html.split('<div class="page-header-main">')[1].split("</header>")[0]
    assert "01/01/2026 – 12/31/2027" in heading
    assert client.post(url, {**values, "preview_token": preview["token"]}).status_code == 302
    project.refresh_from_db()
    assert project.planned_start == date(2026, 3, 2)


def test_add_person_form_is_only_in_settings(setup_project, client):
    actor, project = setup_project
    client.force_login(actor)
    add_url = reverse("management:project-member-add", args=[project.pk])
    overview = client.get(reverse("management:project-detail", args=[project.pk]))
    assert overview.status_code == 200
    assert f'action="{add_url}"' not in without_analysis_html(overview.content.decode())
    assert "member_form" not in overview.context
    settings = client.get(reverse("management:project-edit", args=[project.pk]))
    assert settings.status_code == 200
    assert f'action="{add_url}"' in without_analysis_html(settings.content.decode())
    assert settings.context["can_assign_members"]
    assert (
        settings.context["member_form"]["unit"].id_for_label != settings.context["form"]["unit"].id_for_label
    )


def test_team_shows_each_member_unit(setup_project, client, user_factory):
    actor, project = setup_project
    member = user_factory(unit=project.unit)
    ProjectMember.objects.create(project=project, user=member, unit=project.unit, added_by=actor)
    client.force_login(actor)
    page = client.get(reverse("management:project-detail", args=[project.pk])).content.decode()
    name = member.get_full_name() or member.username
    row = next(part for part in page.split("<tr")[1:] if name in part)
    assert project.unit.code in row
    assert "No unit" not in row


def test_settings_hides_add_person_without_assign_permission(setup_project, client):
    from core.models import AccessRole

    actor, project = setup_project
    role = AccessRole.objects.get(code="TEST_WORK_MANAGER")
    role.capabilities.remove(*role.capabilities.filter(code__endswith=".assign"))
    client.force_login(actor)
    response = client.get(reverse("management:project-edit", args=[project.pk]))
    assert response.status_code == 200
    assert not response.context["can_assign_members"]
    add_url = reverse("management:project-member-add", args=[project.pk])
    assert f'action="{add_url}"' not in without_analysis_html(response.content.decode())


@pytest.mark.parametrize("valid", [True, False])
def test_add_person_returns_to_settings(setup_project, client, user_factory, valid):
    from django.contrib.messages import get_messages
    from django.utils.translation import gettext

    actor, project = setup_project
    # Team members work project tasks.
    person = user_factory(role=Role.PROJECT_MANAGER, unit=project.unit)
    client.force_login(actor)
    response = client.post(
        reverse("management:project-member-add", args=[project.pk]),
        {"user": person.pk, "unit": project.unit_id} if valid else {"user": "", "unit": ""},
    )
    assert response.status_code == 302
    assert without_analysis(response.url) == reverse("management:project-edit", args=[project.pk])
    assert project.memberships.filter(user=person).exists() == valid
    expected = gettext("Participant added.") if valid else gettext("Review the participant's data.")
    assert expected in [str(message) for message in get_messages(response.wsgi_request)]


@pytest.mark.parametrize(
    "status,actions",
    [
        ("PLANNED", ["activate", "cancel"]),
        ("ACTIVE", ["pause", "complete", "cancel"]),
        ("PAUSED", ["activate", "cancel"]),
        ("COMPLETED", ["activate"]),
        ("CANCELLED", []),
    ],
)
def test_overview_is_read_only_and_settings_has_actions(setup_project, client, user_factory, status, actions):
    actor, project = setup_project
    plan_execution(project=project)
    project.status = status
    project.save(update_fields=["status"])
    person = user_factory(unit=project.unit)
    member = ProjectMember.objects.create(project=project, user=person, unit=project.unit, added_by=actor)
    client.force_login(actor)
    overview = without_analysis_html(
        client.get(reverse("management:project-detail", args=[project.pk])).content.decode()
    )
    settings = without_analysis_html(
        client.get(reverse("management:project-edit", args=[project.pk])).content.decode()
    )
    remove_url = reverse("management:project-member-remove", args=[project.pk, member.pk])
    task_url = reverse("management:project-task-create", args=[project.pk])
    assert remove_url not in overview and task_url not in overview
    assert 'class="panel project-transitions"' not in overview
    assert person.username in overview
    assert remove_url in settings
    assert (task_url in settings) == (status not in {"COMPLETED", "CANCELLED"})
    for action in ["activate", "pause", "complete", "cancel"]:
        url = reverse("management:project-transition", args=[project.pk, action])
        # The overview offers only the start, next to its conditions; the other transitions stay in settings.
        assert (url in overview) == (action == "activate" and status in {"PLANNED", "PAUSED"})
        assert (url in settings) == (action in actions)


@pytest.mark.parametrize("action", ["assign", "execute"])
def test_settings_preserves_action_only_access(setup_project, client, action):
    actor, project = setup_project
    actor.role_assignments.filter(role__code="TEST_WORK_MANAGER").get().role.capabilities.set(
        ["portfolio.projects.read", f"portfolio.projects.{action}"]
    )
    client.force_login(actor)
    url = reverse("management:project-edit", args=[project.pk])
    response = client.get(url)
    assert response.status_code == 200
    assert not response.context["can_manage"]
    assert response.context["can_assign_members"] == (action == "assign")
    assert response.context["can_execute_project"] == (action == "execute")
    assert "data-track-unsaved" not in without_analysis_html(response.content.decode())
    assert client.post(url, {"title": "Unauthorized"}).status_code == 403
    project.refresh_from_db()
    assert project.title == "Settings"


@pytest.mark.parametrize("valid", [True, False])
def test_transition_returns_to_settings(setup_project, client, valid):
    actor, project = setup_project
    client.force_login(actor)
    response = client.post(
        reverse("management:project-transition", args=[project.pk, "cancel"]),
        {"justification": "Finished"} if valid else {},
    )
    assert response.status_code == 302
    assert without_analysis(response.url) == reverse("management:project-edit", args=[project.pk])
    project.refresh_from_db()
    assert project.status == ("CANCELLED" if valid else "PLANNED")


def test_remove_person_returns_to_settings(setup_project, client, user_factory):
    actor, project = setup_project
    member = ProjectMember.objects.create(
        project=project, user=user_factory(unit=project.unit), unit=project.unit, added_by=actor
    )
    client.force_login(actor)
    response = client.post(reverse("management:project-member-remove", args=[project.pk, member.pk]))
    assert response.status_code == 302
    assert without_analysis(response.url) == reverse("management:project-edit", args=[project.pk])
    assert not ProjectMember.objects.filter(pk=member.pk).exists()


def test_planning_gate_applies_only_while_planning_module_is_enabled(setup_project, client):
    actor, project = setup_project
    project = update_project(actor=actor, project=project, services=[service_for(project, owner=actor)])
    assert portfolio_issues(project, actor) == []
    issues = planning_issues(project)
    assert issues
    assert all(issue.url == reverse("management:planning-list") for issue in issues)
    assert "A planning manager can link this project" in str(issues[0])
    client.force_login(actor)
    body = without_analysis_html(
        client.get(reverse("management:project-edit", args=[project.pk])).content.decode()
    )
    assert 'id="project-activation-issues"' in body
    assert 'disabled aria-describedby="project-activation-issues"' in body
    # The overview lists the same start conditions and offers the start there too.
    overview = client.get(reverse("management:project-detail", args=[project.pk]))
    assert [str(issue) for issue in overview.context["planning_issues"]] == [str(issue) for issue in issues]
    assert 'disabled aria-describedby="project-activation-issues"' in overview.content.decode()
    with pytest.raises(ValidationError):
        transition_project(actor=actor, project=project, target_status="ACTIVE")

    ModuleConfiguration.objects.create(disabled_keys=["planning"])
    assert planning_issues(project) == []
    body = without_analysis_html(
        client.get(reverse("management:project-edit", args=[project.pk])).content.decode()
    )
    assert 'id="project-activation-issues"' not in body
    project = transition_project(actor=actor, project=project, target_status="ACTIVE")
    assert project.status == "ACTIVE"


def test_planning_gate_shows_a_link_for_each_specific_reason(setup_project, client):
    # PL3: a linked-but-unauthorized action gets a precise, per-cause hint with a
    # link to where it is fixed, instead of the same fixed "Link the project…" text.
    from governance.models import ICTPlanRevision, PlanningAction, PlanningTeamMember

    actor, project = setup_project
    project = update_project(actor=actor, project=project, services=[service_for(project, owner=actor)])
    plan_execution(project=project)
    action = PlanningAction.objects.get(project_links__project=project)
    ICTPlanRevision.objects.filter(pk=action.plan_revision_id).update(state="DRAFT")

    issues = planning_issues(project)
    assert issues
    assert all(issue.url for issue in issues)

    # The project manager cannot fix planning: the page names who can instead of linking to a 403.
    client.force_login(actor)
    body = without_analysis_html(
        client.get(reverse("management:project-edit", args=[project.pk])).content.decode()
    )
    assert body.count('id="project-activation-issues"') == 1
    assert "Fix" not in body and body.count("Ask: ") == len(issues)
    # The capability alone does not link: the fix takes a manager of the action's cycle (PLAN-06).
    RoleAssignment.objects.create(user=actor, role=Role.GOVERNANCE_MANAGER, unit=None)
    body = without_analysis_html(
        client.get(reverse("management:project-edit", args=[project.pk])).content.decode()
    )
    assert "Fix" not in body
    PlanningTeamMember.objects.bulk_create(
        [PlanningTeamMember(cycle=action.plan_revision.plan.cycle, user=actor, role="MEMBER")]
    )
    body = without_analysis_html(
        client.get(reverse("management:project-edit", args=[project.pk])).content.decode()
    )
    assert body.count("Fix") == len(issues)


def test_unlinked_project_names_the_planning_managers_to_whoever_cannot_link_it(setup_project, user_factory):
    actor, project = setup_project
    project = update_project(actor=actor, project=project, services=[service_for(project, owner=actor)])
    planner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=project.unit)
    planner.first_name, planner.last_name = "Paula", "Prado"
    planner.save()

    [issue] = planning_issues(project, actor)
    assert issue.url is None
    assert "Ask: Paula Prado." in issue
    [issue] = planning_issues(project, planner)
    assert issue.url == reverse("management:planning-list")


def test_project_task_assignee_picker_lists_the_team_who_can_work_tasks(setup_project, user_factory):
    from work.forms import TaskForm

    actor, project = setup_project
    worker, reader, outside_team = (
        user_factory(role=role, unit=project.unit) for role in (Role.EDITOR, Role.VIEWER, Role.EDITOR)
    )
    for member in (worker, reader):
        ProjectMember.objects.create(project=project, user=member, unit=project.unit, added_by=actor)

    users = TaskForm(actor=actor, project=project).fields["assignee"].queryset
    assert actor in users and worker in users
    # Task.clean() requires the team, and a read-only member could not start the task.
    assert reader not in users and outside_team not in users


def test_portfolio_requirement_follows_enabled_catalog_modules(setup_project):
    actor, project = setup_project
    project.products.clear()
    assert portfolio_issues(project, actor)
    ModuleConfiguration.objects.create(disabled_keys=["products", "services"])
    assert portfolio_issues(project, actor) == []


def test_planning_gate_scope_change_does_not_ask_to_link_again(setup_project):
    actor, project = setup_project
    project = update_project(actor=actor, project=project, services=[service_for(project, owner=actor)])
    plan_execution(project=project)
    project.planning_action_links.update(scope_snapshot={})

    issues = planning_issues(project)
    assert any("The work scope changed" in str(issue) for issue in issues)
    assert not any("A planning manager can link this project" in str(issue) for issue in issues)
