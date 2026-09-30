from datetime import timedelta

import pytest
from django.core.exceptions import ValidationError
from django.urls import reverse
from django.utils import timezone

from tests.support.project_workspace import project_setup as project_setup
from tests.support.project_workspace import task_for
from work.models import Task, TaskDependency
from work.msproject import export_project, import_project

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
