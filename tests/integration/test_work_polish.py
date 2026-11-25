from datetime import datetime, timedelta
from unittest.mock import patch
from uuid import uuid4

import pytest
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient

from core.models import AccessRole, Capability, Role, RoleAssignment
from tests.support.bpm import actors as _fixture_actors
from tests.support.bpm import another
from tests.support.bpm import process as _fixture_process
from tests.support.project_processes import available, begin, model
from tests.support.project_processes import step_task as task_at
from tests.support.project_processes import world as _fixture_world
from tests.support.project_workspace import project_setup as _project_setup
from tests.support.project_workspace import task_for
from tests.support.releases import release_actor as release_actor  # noqa: F401
from tests.support.releases import release_reviewer as release_reviewer  # noqa: F401
from tests.support.releases import release_setup as release_setup  # noqa: F401
from tests.support.scrum import act as scrum_act
from tests.support.scrum import item_for as scrum_item_for
from tests.support.scrum import scrum_setup as _scrum_setup
from tests.support.work import grant_work_management
from work.catalog_links import link_version
from work.custom_fields import clean_custom_values
from work.flows import RunView
from work.gantt_services import apply_gantt, editor_data, simulate_gantt
from work.models import Project, ProjectStatus, Task, TaskFieldDefinition, TaskStatus
from work.msproject import NAMESPACE, import_project
from work.permissions import pool_eligible_user_ids, user_meets_task_requirement
from work.release_services import ReleaseTaskAdapter
from work.services import (
    add_attachment,
    create_project,
    create_task,
    reassign_source_task,
    remove_attachment,
    transition_project,
)
from work.source_adapters import ProcessTokenAdapter, ResponsibilitySourceAdapter

actors = _fixture_actors
process = _fixture_process
world = _fixture_world
project_setup = _project_setup
scrum_setup = _scrum_setup
pytestmark = pytest.mark.django_db


def test_removed_attachment_does_not_satisfy_process_evidence_gate(world):  # noqa: F811
    w = world
    ev_process = another(w.process, "BPEV")
    available(
        (w.owner, w.operator),
        ev_process,
        model(w.template, govtic__evidenceRequired="true"),
    )
    instance = begin(w, process=ev_process)
    task = task_at(instance, "Prepare")
    adapter = ProcessTokenAdapter()
    assert adapter.transition_blocker(task=task, target=TaskStatus.DONE, actor=w.member) is not None

    upload = SimpleUploadedFile("evidence.txt", b"audit evidence", content_type="text/plain")
    attachment = add_attachment(actor=w.member, task=task, upload=upload)
    assert adapter.transition_blocker(task=task, target=TaskStatus.DONE, actor=w.member) is None

    remove_attachment(actor=w.manager, attachment=attachment)
    assert adapter.transition_blocker(task=task, target=TaskStatus.DONE, actor=w.member) is not None


def test_project_api_create_handles_wip_limits_and_ignores_read_only_schedule_flag(unit, user_factory):
    actor = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    grant_work_management(actor, unit=unit)
    api = APIClient()
    api.force_authenticate(actor)
    today = timezone.localdate()
    response = api.post(
        "/api/v1/portfolio/projects/",
        {
            "code": "API-POLISH-1",
            "title": "API polish project",
            "description": "Created via DRF",
            "unit": str(unit.pk),
            "manager": actor.pk,
            "planned_start": today.isoformat(),
            "planned_end": (today + timedelta(days=20)).isoformat(),
            "kanban_wip_limits": {"IN_PROGRESS": 3},
            "schedule_needs_recalculation": True,
        },
        format="json",
    )
    assert response.status_code == 201, response.data
    project = Project.objects.get(pk=response.data["id"])
    assert project.kanban_wip_limits == {"IN_PROGRESS": 3}
    assert project.schedule_needs_recalculation is False


def test_invalid_uuid_in_api_action_paths_returns_404_not_500(project_setup):  # noqa: F811
    actor, project = project_setup
    task = task_for(actor, project, "Action path test")
    api = APIClient()
    api.force_authenticate(actor)

    assert api.delete(f"/api/v1/portfolio/projects/{project.pk}/team/abc/").status_code == 404
    assert api.post(f"/api/v1/tasks/{task.pk}/checklist/abc/toggle/").status_code == 404
    assert api.patch(f"/api/v1/tasks/{task.pk}/checklist/abc/", {"title": "x"}, format="json").status_code == 404
    assert api.post(f"/api/v1/tasks/{task.pk}/checklist/abc/move/", {"direction": "up"}, format="json").status_code == 404
    assert (
        api.post(
            f"/api/v1/tasks/{task.pk}/checklist/abc/not-applicable/",
            {"not_applicable": True, "reason": "x"},
            format="json",
        ).status_code
        == 404
    )
    assert api.get(f"/api/v1/tasks/{task.pk}/attachments/abc/download/").status_code == 404
    assert api.delete(f"/api/v1/tasks/{task.pk}/attachments/abc/").status_code == 404
    assert api.delete(f"/api/v1/portfolio/projects/{project.pk}/dependencies/abc/").status_code == 404
    assert api.post(f"/api/v1/portfolio/projects/{project.pk}/changes/abc/decide/", {}, format="json").status_code == 404
    assert api.patch(f"/api/v1/portfolio/projects/{project.pk}/risks/abc/", {}, format="json").status_code == 404


def test_invalid_uuid_query_params_in_views_do_not_500(client, unit, user_factory, project_setup):  # noqa: F811
    # Non-PPM user querying project_list with invalid ?unit= returns 400 cleanly.
    reader = user_factory(role=None)
    role = AccessRole.objects.create(code="POLISH_PROJ_READ", name="Project reader")
    role.capabilities.add(Capability.objects.get(code="portfolio.projects.read"))
    RoleAssignment.objects.create(user=reader, role=role, unit=unit)
    client.force_login(reader)
    resp = client.get(reverse("management:project-list"), {"unit": "not-a-uuid"})
    assert resp.status_code == 400

    # Invalid ?parent= on task_create returns 404 cleanly.
    actor, project = project_setup
    client.force_login(actor)
    resp = client.get(
        reverse("management:project-task-create", args=[project.pk]),
        {"parent": "not-a-uuid"},
    )
    assert resp.status_code == 404


def test_flow_calendar_year_0000_does_not_crash(client, user_factory):
    admin = user_factory(role=Role.ADMIN)
    client.force_login(admin)
    resp = client.get(reverse("management:flow-calendar"), {"year": "0000"})
    assert resp.status_code == 200


def test_project_manager_without_task_update_can_edit_process_step_dates(world, client):  # noqa: F811
    w = world
    instance = begin(w)
    step = task_at(instance, "Prepare")
    # Strip tasks.update from the manager's roles, keeping tasks.read + projects.execute.
    mgr_role = AccessRole.objects.create(code="POLISH_PM_DATES", name="PM without task update")
    mgr_role.capabilities.add(
        *Capability.objects.filter(
            code__in=[
                "portfolio.projects.read",
                "portfolio.projects.update",
                "portfolio.projects.execute",
                "management.tasks.read",
            ]
        )
    )
    old_assignments = list(RoleAssignment.objects.filter(user=w.manager).values_list("pk", flat=True))
    RoleAssignment.objects.create(user=w.manager, role=mgr_role, unit=w.unit)
    RoleAssignment.objects.filter(pk__in=old_assignments).delete()

    client.force_login(w.manager)
    detail = client.get(reverse("management:task-detail", args=[step.pk]))
    assert detail.status_code == 200
    assert detail.context["can_edit_task"] is True

    edit_url = reverse("management:task-edit", args=[step.pk])
    assert client.get(edit_url).status_code == 200
    new_due = (step.due_date or timezone.localdate()) + timedelta(days=5)
    while new_due.weekday() >= 5:
        new_due += timedelta(days=1)
    post = client.post(
        edit_url,
        {
            "start_date": (step.start_date or timezone.localdate()).isoformat(),
            "due_date": new_due.isoformat(),
        },
    )
    assert post.status_code == 302
    step.refresh_from_db()
    assert step.due_date == new_due


def test_msproject_import_agile_milestone_under_root_activity_and_overflow_work(unit, user_factory):
    actor = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    grant_work_management(actor, unit=unit)
    today = timezone.localdate()
    project = create_project(
        actor=actor,
        code="AGILE-MSP",
        title="Agile MSP",
        description="Agile import",
        unit=unit,
        manager=actor,
        planned_start=today,
        planned_end=today + timedelta(days=30),
        approach="SCRUM",
        manager_role="SCRUM_MASTER",
        scrum_enabled=True,
    )
    # Level 1 non-summary activity with a level 2 milestone child in an agile project:
    # previously crashed with AttributeError because walking parent.parent hit None.
    d1 = today + timedelta(days=1)
    d2 = today + timedelta(days=2)
    d3 = today + timedelta(days=3)
    xml = f"""<?xml version="1.0" encoding="UTF-8"?>
    <Project xmlns="{NAMESPACE}">
      <Title>Agile plan</Title>
      <Tasks>
        <Task>
          <UID>1</UID><Name>Root Activity</Name><OutlineLevel>1</OutlineLevel>
          <Summary>0</Summary><Milestone>0</Milestone>
          <Start>{d1.isoformat()}T08:00:00</Start><Finish>{d2.isoformat()}T17:00:00</Finish>
        </Task>
        <Task>
          <UID>2</UID><Name>Nested Milestone</Name><OutlineLevel>2</OutlineLevel>
          <Summary>0</Summary><Milestone>1</Milestone>
          <Start>{d3.isoformat()}T08:00:00</Start><Finish>{d3.isoformat()}T08:00:00</Finish>
        </Task>
      </Tasks>
    </Project>""".encode()
    result = import_project(actor=actor, project=project, content=xml)
    assert result["tasks"] == 2
    milestone = project.tasks.get(title="Nested Milestone")
    assert milestone.structure_type == "MILESTONE"

    # Huge ISO duration overflows Decimal.quantize -> clean ValidationError, not 500 InvalidOperation.
    huge_xml = f"""<?xml version="1.0" encoding="UTF-8"?>
    <Project xmlns="{NAMESPACE}">
      <Title>Overflow</Title>
      <Tasks>
        <Task>
          <UID>1</UID><Name>Huge Work</Name><OutlineLevel>1</OutlineLevel>
          <Summary>0</Summary><Milestone>0</Milestone>
          <Work>PT999999999999999999999999999999H0M0S</Work>
        </Task>
      </Tasks>
    </Project>""".encode()
    with pytest.raises(ValidationError, match="Huge Work"):
        import_project(actor=actor, project=project, content=huge_xml)


def test_scrum_link_task_missing_task_raises_validation_error(scrum_setup):  # noqa: F811
    actor, project = scrum_setup
    item = scrum_item_for(actor, project)
    with pytest.raises(ValidationError, match="Select an executable"):
        scrum_act(actor, project, "link_task", item=item.pk)


def test_orphaned_source_adapters_raise_validation_error(unit, user_factory):
    actor = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    grant_work_management(actor, unit=unit)
    task = create_task(actor=actor, title="Orphan responsibility", unit=unit, assignee=actor)
    Task.objects.filter(pk=task.pk).update(
        source_managed=True,
        source_type="governance",
        source_object_id=str(uuid4()),
        source_snapshot={"model_label": "governance.indicatormeasurement", "assignment_field": "reviewer"},
    )
    task.refresh_from_db()
    with pytest.raises(ValidationError, match="existing record"):
        ResponsibilitySourceAdapter("governance").apply_assignment(task=task, assignee=actor, actor=actor)

    Task.objects.filter(pk=task.pk).update(
        source_type="release",
        source_object_id=str(uuid4()),
    )
    task.refresh_from_db()
    with pytest.raises(ValidationError, match="existing record"):
        ReleaseTaskAdapter().apply_assignment(task=task, assignee=actor, actor=actor)


def test_custom_field_date_accepts_datetime_as_iso_date(project_setup):  # noqa: F811
    _actor, project = project_setup
    TaskFieldDefinition.objects.create(
        project=project, key="review_date", label="Review date", field_type="DATE"
    )
    cleaned = clean_custom_values(project, {"review_date": datetime(2026, 7, 15, 14, 30, 0)})
    assert cleaned == {"review_date": "2026-07-15"}


def test_run_view_url_handles_unknown_flow_type():
    from types import SimpleNamespace

    source = SimpleNamespace(
        pk=uuid4(),
        subject_id=str(uuid4()),
        target_date=None,
        projected_end=None,
        schedule_status="",
        context="nonexistent-flow-code",
        state="RUNNING",
        business_key="TEST",
        started_on=timezone.localdate(),
        deployment=SimpleNamespace(graph={}),
    )
    view = RunView(source)
    with patch("governance.services.bpms_engine.context_subject", return_value=object()):
        assert view.url == ""


def test_link_version_rejects_closed_project(release_setup):  # noqa: F811
    s = release_setup
    today = timezone.localdate()
    project = create_project(
        actor=s["actor"],
        code="CLOSED-LINK",
        title="Closed project",
        description="Closed",
        unit=s["target"].unit,
        manager=s["actor"],
        planned_start=today,
        planned_end=today + timedelta(days=15),
    )
    transition_project(
        actor=s["actor"],
        project=project,
        target_status=ProjectStatus.CANCELLED,
        justification="No longer needed",
    )
    with pytest.raises(ValidationError):
        link_version(actor=s["actor"], project=project, version=s["new"])


def test_gantt_apply_forwards_assign_justification(project_setup, user_factory):  # noqa: F811
    actor, project = project_setup
    member = user_factory(role=Role.GOVERNANCE_MANAGER, unit=project.unit)
    grant_work_management(member, unit=project.unit)
    project.memberships.create(user=member, unit=project.unit, added_by=actor)
    task = task_for(actor, project, "Reassign via Gantt")

    version = editor_data(actor=actor, project=project)["version"]
    sim = simulate_gantt(
        actor=actor,
        project=project,
        version=version,
        operations=[
            {
                "type": "assign",
                "ref": str(task.pk),
                "assignee": member.pk,
                "justification": "Load balancing",
            }
        ],
    )
    apply_gantt(actor=actor, project=project, token=sim["token"])
    activity = task.activities.filter(event_type="ASSIGNED").latest("created_at")
    assert activity.metadata.get("reason") == "Load balancing"


def test_pool_eligible_user_ids_matches_has_action_capability(unit, user_factory):
    # Role.ADMIN must not count as eligible for business capability pools; users without .read must not count.
    admin_role = AccessRole.objects.get(pk=Role.ADMIN)
    update_cap = Capability.objects.get(code="management.tasks.update")
    read_cap = Capability.objects.get(code="management.tasks.read")
    # Simulate legacy DB rows linking Role.ADMIN to business capabilities.
    AccessRole.capabilities.through.objects.bulk_create(
        [
            AccessRole.capabilities.through(accessrole_id=admin_role.pk, capability_id=update_cap.pk),
            AccessRole.capabilities.through(accessrole_id=admin_role.pk, capability_id=read_cap.pk),
        ],
        ignore_conflicts=True,
    )

    admin_user = user_factory(role=Role.ADMIN)
    write_only_role = AccessRole.objects.create(code="POLISH_WRITE_ONLY", name="Write only")
    AccessRole.capabilities.through.objects.bulk_create(
        [AccessRole.capabilities.through(accessrole_id=write_only_role.pk, capability_id=update_cap.pk)],
        ignore_conflicts=True,
    )
    write_only_user = user_factory(role=None)
    RoleAssignment.objects.create(user=write_only_user, role=write_only_role, unit=unit)

    valid_role = AccessRole.objects.create(code="POLISH_VALID_POOL", name="Valid pool member")
    valid_role.capabilities.add(update_cap, read_cap)
    valid_user = user_factory(role=None)
    RoleAssignment.objects.create(user=valid_user, role=valid_role, unit=unit)

    manager = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    grant_work_management(manager, unit=unit)
    task = create_task(
        actor=manager,
        title="Capability pool task",
        unit=unit,
        required_capability=update_cap,
    )
    eligible = pool_eligible_user_ids(task)
    assert valid_user.pk in eligible
    assert admin_user.pk not in eligible
    assert write_only_user.pk not in eligible
    assert user_meets_task_requirement(valid_user, task) is True
    assert user_meets_task_requirement(admin_user, task) is False
    assert user_meets_task_requirement(write_only_user, task) is False


def test_reassign_source_task_clears_stale_assignee_holder(unit, user_factory):
    from core.models import Holder, JobPosition, Position

    actor = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    other = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    grant_work_management(actor, unit=unit)
    grant_work_management(other, unit=unit)
    jp = JobPosition.objects.create(code="JP-POLISH", name="Analyst")
    pos = Position.objects.create(unit=unit, career_position=jp)
    holder = Holder.objects.create(position=pos)
    task = create_task(actor=actor, title="Holder task", unit=unit, assignee=actor)
    oid = str(uuid4())
    Task.objects.filter(pk=task.pk).update(
        assignee_holder=holder,
        origin="OPERATION",
        source_managed=True,
        source_type="operation",
        source_object_id=oid,
        source_key=f"operation:{oid}:test",
    )
    task.refresh_from_db()
    with patch("work.services.apply_source_assignment"):
        reassign_source_task(task=task, actor=actor, assignee_id=other.pk)
    task.refresh_from_db()
    assert task.assignee_id == other.pk
    assert task.assignee_holder_id is None


def test_task_serializer_handles_missing_workspace_row_gracefully(project_setup):  # noqa: F811
    from rest_framework.test import APIRequestFactory

    from work.serializers import TaskSerializer

    actor, project = project_setup
    parent = project.tasks.filter(structure_type="PACKAGE").first()
    task_for(actor, project, "Child task", parent=parent)
    request = APIRequestFactory().get(f"/api/v1/tasks/{parent.pk}/")
    request.user = actor
    with patch("work.project_queries.workspace_data", return_value={"tasks": []}):
        data = TaskSerializer(parent, context={"request": request}).data
    assert data["id"] == str(parent.pk)
