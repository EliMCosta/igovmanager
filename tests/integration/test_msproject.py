from datetime import timedelta

import pytest
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse
from django.utils import timezone

from tests.support.project_workspace import project_setup as _project_setup
from tests.support.project_workspace import task_for
from work.models import ProjectMember, Task, TaskDependency
from work.msproject import NAMESPACE, export_project, import_project
from work.services import create_task

project_setup = _project_setup
pytestmark = pytest.mark.django_db


def test_schedule_round_trips_through_ms_project_xml(project_setup, client):  # noqa: F811
    actor, project = project_setup
    monday = timezone.localdate() + timedelta(days=7 - timezone.localdate().weekday())
    design = task_for(actor, project, "Design", start_date=monday, due_date=monday + timedelta(days=1))
    build = task_for(
        actor, project, "Build", start_date=monday + timedelta(days=3), due_date=monday + timedelta(days=4)
    )
    task_for(actor, project, "Go-live", structure_type="MILESTONE", start_date=monday, due_date=monday)
    link = TaskDependency(predecessor=design, successor=build, dependency_type="FS", lag=1, created_by=actor)
    link.full_clean()
    link.save()
    client.force_login(actor)
    response = client.get(reverse("management:project-msproject-export", args=[project.pk]))
    assert response.status_code == 200
    content = response.content
    assert content == export_project(actor=actor, project=project)
    assert b"<PredecessorLink><PredecessorUID>" in content and b"<LinkLag>4800</LinkLag>" in content

    before = set(project.tasks.values_list("pk", flat=True))
    result = import_project(actor=actor, project=project, content=content)
    assert result == {"tasks": 4, "dependencies": 1, "progress_ignored": []}
    imported = {task.title: task for task in Task.objects.filter(project=project).exclude(pk__in=before)}
    assert imported["Main delivery"].structure_type == "PACKAGE" and imported["Main delivery"].parent is None
    assert imported["Build"].parent == imported["Main delivery"]
    assert (imported["Build"].start_date, imported["Build"].due_date) == (build.start_date, build.due_date)
    assert imported["Go-live"].structure_type == "MILESTONE"
    copy = TaskDependency.objects.get(successor=imported["Build"])
    assert (copy.predecessor, copy.dependency_type, copy.lag) == (imported["Design"], "FS", 1)


def test_import_rejects_entity_declarations(project_setup):  # noqa: F811
    actor, project = project_setup
    bomb = b'<?xml version="1.0"?><!DOCTYPE p [<!ENTITY a "aaaa">]><Project xmlns="http://schemas.microsoft.com/project">&a;</Project>'
    with pytest.raises(ValidationError, match="not a valid Microsoft Project XML"):
        import_project(actor=actor, project=project, content=bomb)


@pytest.mark.parametrize("hours", ["10.00", "100.00", "1000.00", "120.50", "0.10"])
def test_xml_work_preserves_decimal_estimates(project_setup, hours):  # noqa: F811
    from decimal import Decimal
    from xml.etree.ElementTree import fromstring

    from work.msproject import NAMESPACE

    actor, project = project_setup
    task_for(actor, project, "Estimated work", estimated_hours=Decimal(hours))
    content = export_project(actor=actor, project=project)
    work = fromstring(content).find(f".//{{{NAMESPACE}}}Work").text
    assert "E" not in work
    before = set(project.tasks.values_list("pk", flat=True))
    import_project(actor=actor, project=project, content=content)
    copy = project.tasks.exclude(pk__in=before).get(title="Estimated work")
    assert copy.estimated_hours == Decimal(hours)


def test_export_skips_cancelled_work_and_import_keeps_file_order(project_setup):  # noqa: F811
    from xml.etree.ElementTree import fromstring

    from work.msproject import NAMESPACE

    actor, project = project_setup
    names = ["Zeta survey", "Alpha build", "Mid review", "Beta rollout"]
    for name in names:
        task_for(actor, project, name)
    dropped = task_for(actor, project, "Dropped purchase")
    Task.objects.filter(pk=dropped.pk).update(status="CANCELLED")
    content = export_project(actor=actor, project=project)
    exported = [item.text for item in fromstring(content).iter(f"{{{NAMESPACE}}}Name")]
    assert "Dropped purchase" not in exported
    before = set(project.tasks.values_list("pk", flat=True))
    import_project(actor=actor, project=project, content=content)
    imported = project.tasks.exclude(pk__in=before).filter(title__in=names).order_by("position", "pk")
    assert [task.title for task in imported] == [name for name in exported if name in names]


def test_automatic_root_delivery_reads_in_the_viewer_language(project_setup):  # noqa: F811
    from django.utils import translation

    from work.models import _main_delivery_titles

    _actor, project = project_setup
    root = project.tasks.get(parent__isnull=True, structure_type="PACKAGE")
    with translation.override("pt-br"):
        Task.objects.filter(pk=root.pk).update(title=translation.gettext("Main delivery"))
    root.refresh_from_db()
    assert root.title in _main_delivery_titles()
    with translation.override("en"):
        assert root.display_title == "Main delivery"


def _xml(tasks, resources="", assignments=""):
    return (
        f'<Project xmlns="{NAMESPACE}"><Title>Imported schedule</Title><Tasks>{tasks}</Tasks>'
        f"<Resources>{resources}</Resources><Assignments>{assignments}</Assignments></Project>"
    ).encode()


@pytest.mark.parametrize("uid", ["1", " 1 ", "", None])
def test_xml_rejects_duplicate_or_missing_task_uids_without_changing_the_project(project_setup, client, uid):
    actor, project = project_setup
    task_for(actor, project, "Existing task")
    content = _xml(
        "<Task><UID>1</UID><Name>First task</Name></Task>"
        f"<Task>{'<UID>' + uid + '</UID>' if uid is not None else ''}<Name>Second task</Name></Task>"
        "<Task><UID>2</UID><Name>Dependent task</Name>"
        "<PredecessorLink><PredecessorUID>1</PredecessorUID><Type>1</Type></PredecessorLink></Task>"
    )
    before = set(project.tasks.values_list("pk", flat=True))
    client.force_login(actor)
    response = client.post(
        reverse("management:project-msproject-import", args=[project.pk]),
        {"file": SimpleUploadedFile("ambiguous.xml", content, content_type="application/xml")},
    )
    assert response.status_code == 200
    assert "missing or duplicate UID" in response.content.decode()
    assert set(project.tasks.values_list("pk", flat=True)) == before
    assert not TaskDependency.objects.filter(successor__project=project).exists()


@pytest.mark.parametrize("field", ["PercentComplete", "LinkLag"])
@pytest.mark.parametrize("value", ["INF", "-INF", "NaN", "1e309"])
def test_xml_nonfinite_numbers_are_form_errors_and_leave_tasks_unchanged(project_setup, client, field, value):
    actor, project = project_setup
    content = _xml(
        "<Task><UID>1</UID><Name>Predecessor</Name></Task>"
        "<Task><UID>2</UID><Name>Invalid numeric</Name>"
        + (f"<PercentComplete>{value}</PercentComplete>" if field == "PercentComplete" else "")
        + "<PredecessorLink><PredecessorUID>1</PredecessorUID><Type>1</Type>"
        + (f"<LinkLag>{value}</LinkLag>" if field == "LinkLag" else "")
        + "</PredecessorLink></Task>"
    )
    before = set(project.tasks.values_list("pk", flat=True))
    client.force_login(actor)
    response = client.post(
        reverse("management:project-msproject-import", args=[project.pk]),
        {"file": SimpleUploadedFile("invalid.xml", content, content_type="application/xml")},
    )
    assert response.status_code == 200
    assert "Invalid numeric has invalid values" in response.content.decode()
    assert set(project.tasks.values_list("pk", flat=True)) == before


@pytest.mark.parametrize("legacy", [False, True])
def test_xml_roundtrip_preserves_homonymous_assignees_or_rejects_ambiguous_legacy_names(
    project_setup, user_factory, legacy
):
    from xml.etree.ElementTree import fromstring, tostring

    actor, project = project_setup
    second = user_factory(role=actor.role_assignments.get().role)
    for person in (actor, second):
        person.first_name, person.last_name = "Common", "Name"
        person.save(update_fields=["first_name", "last_name"])
    ProjectMember.objects.create(project=project, user=second, added_by=actor)
    first = task_for(actor, project, "First person's work")
    other = create_task(
        actor=actor,
        project=project,
        title="Second person's work",
        assignee=second,
        parent=first.parent,
        start_date=first.start_date,
        due_date=first.due_date,
    )
    content = export_project(actor=actor, project=project)
    before = set(project.tasks.values_list("pk", flat=True))
    if legacy:
        root = fromstring(content)
        for resource in root.iter(f"{{{NAMESPACE}}}Resource"):
            code = resource.find(f"{{{NAMESPACE}}}Code")
            if code is not None:
                resource.remove(code)
        with pytest.raises(ValidationError, match="matches more than one project member"):
            import_project(actor=actor, project=project, content=tostring(root))
        assert set(project.tasks.values_list("pk", flat=True)) == before
    else:
        result = import_project(actor=actor, project=project, content=content)
        imported = project.tasks.exclude(pk__in=before)
        assert imported.get(title=first.title).assignee_id == actor.pk
        assert imported.get(title=other.title).assignee_id == second.pk
        assert result["tasks"] == imported.count()


def test_xml_resource_codes_cannot_assign_an_inactive_or_outside_project_user(project_setup, user_factory):
    actor, project = project_setup
    outsider = user_factory(role=actor.role_assignments.get().role)
    content = _xml(
        "<Task><UID>1</UID><Name>Outside assignment</Name></Task>",
        f"<Resource><UID>1</UID><Name>{actor.username}</Name><Code>govtic:{outsider.username}</Code></Resource>",
        "<Assignment><TaskUID>1</TaskUID><ResourceUID>1</ResourceUID></Assignment>",
    )
    before = set(project.tasks.values_list("pk", flat=True))
    for member in (False, True):
        if member:
            ProjectMember.objects.create(project=project, user=outsider, added_by=actor)
            outsider.is_active = False
            outsider.save(update_fields=["is_active"])
        with pytest.raises(ValidationError, match="not an active project member"):
            import_project(actor=actor, project=project, content=content)
        assert set(project.tasks.values_list("pk", flat=True)) == before


def test_external_xml_with_an_unrelated_resource_code_keeps_unique_name_matching(project_setup):
    actor, project = project_setup
    content = _xml(
        "<Task><UID>1</UID><Name>External task</Name></Task>",
        f"<Resource><UID>1</UID><Name>{actor.username}</Name><Code>EXT-001</Code></Resource>",
        "<Assignment><TaskUID>1</TaskUID><ResourceUID>1</ResourceUID></Assignment>",
    )
    result = import_project(actor=actor, project=project, content=content)
    assert project.tasks.get(title="External task").assignee_id == actor.pk
    assert result["tasks"] == 2


def test_unassigned_xml_tasks_fall_back_to_eligible_importer(project_setup, user_factory):
    from core.models import AccessRole, Capability
    from work.services import update_project

    actor, project = project_setup
    role = AccessRole.objects.create(code="MSP_LEAD_READ", name="Project lead with task read access")
    role.capabilities.set(
        Capability.objects.filter(code__in=["portfolio.projects.read", "management.tasks.read"])
    )
    lead = user_factory(role=role)
    project = update_project(actor=actor, project=project, manager=lead)
    content = _xml("<Task><UID>1</UID><Name>Unassigned task</Name></Task>")

    result = import_project(actor=actor, project=project, content=content)

    task = project.tasks.get(title="Unassigned task")
    assert result["tasks"] == 2
    assert task.assignee_id == actor.pk
    assert task.parent.assignee_id == lead.pk


def test_agile_import_marks_dirty_when_first_task_is_summary_or_manual_dateless(project_setup):
    from work.services import update_project

    actor, project = project_setup
    project = update_project(
        actor=actor, project=project, approach="SCRUM", manager_role="SCRUM_MASTER", scrum_enabled=True
    )
    start = project.planned_start.isoformat()
    end = (project.planned_start + timedelta(days=1)).isoformat()
    content = _xml(
        "<Task><UID>1</UID><Name>Phase</Name><Summary>1</Summary><OutlineLevel>1</OutlineLevel></Task>"
        f"<Task><UID>2</UID><Name>Step 1</Name><OutlineLevel>2</OutlineLevel>"
        f"<Start>{start}T09:00:00</Start><Finish>{end}T18:00:00</Finish></Task>"
    )
    import_project(actor=actor, project=project, content=content)
    project.refresh_from_db()
    assert project.schedule_needs_recalculation is True

    # Also when the first task is a manual dateless isolated task followed by a dated/auto task.
    project.schedule_needs_recalculation = False
    project.save(update_fields=["schedule_needs_recalculation"])
    manual_first = _xml(
        "<Task><UID>1</UID><Name>Backlog idea</Name><Manual>1</Manual><OutlineLevel>1</OutlineLevel></Task>"
        f"<Task><UID>2</UID><Name>Scheduled work</Name><OutlineLevel>1</OutlineLevel>"
        f"<Start>{start}T09:00:00</Start><Finish>{end}T18:00:00</Finish></Task>"
    )
    import_project(actor=actor, project=project, content=manual_first)
    project.refresh_from_db()
    assert project.schedule_needs_recalculation is True
