from datetime import timedelta

import pytest
from django.urls import reverse
from django.utils import timezone

from core.models import BackgroundJob, Role, RoleAssignment
from governance.models import ExportFormat, ExportRequest, ExportStatus
from governance.services.exports import generate_export
from tests.support.frontend import assert_references_resolve
from tests.support.work import grant_work_management
from work.forms import TaskForm
from work.models import Task, TaskStatus
from work.services import (
    add_checklist_item,
    create_task,
    set_checklist_item_not_applicable,
)
from work.task_workflow import completion_readiness


@pytest.mark.django_db
def test_expired_export_regenerates_original_filters_with_fresh_scope(client, unit, other_unit, user_factory):
    manager = user_factory(role=Role.CONTRACT_MANAGER, unit=unit)
    original = ExportRequest.objects.create(
        requested_by=manager,
        format=ExportFormat.CSV,
        status=ExportStatus.READY,
        filename="previous.csv",
        content=b"old",
        expires_at=timezone.now() - timedelta(days=1),
        parameters={
            "analysis_scope": {
                "unit_id": str(unit.pk),
                "mode": "own",
                "content": "local",
                "unit_ids": [str(other_unit.pk)],
            },
            "filters": {"q": "original", "status": ["ACTIVE", "ENDED"]},
            "exported_scope": {"contract_ids": [], "unit_ids": [str(other_unit.pk)]},
        },
    )
    before = (original.parameters, original.content, original.expires_at)
    client.force_login(manager)
    page = client.get(reverse("management:export-detail", args=[original.pk]))
    assert "Expired" in page.text and "File ready" not in page.text
    assert "Generate a new file" in page.text
    assert_references_resolve(page.text)
    api_expired = client.get(reverse("export-download", args=[original.pk]))
    assert (api_expired.status_code, api_expired.content.decode()) == (410, "Export expired.")
    assert client.get(reverse("management:export-regenerate", args=[original.pk])).status_code == 405
    response = client.post(
        reverse("management:export-regenerate", args=[original.pk]), {"q": "forged", "scope_unit": "all"}
    )
    assert response.status_code == 302
    regenerated = ExportRequest.objects.exclude(pk=original.pk).get()
    assert regenerated.parameters["filters"] == before[0]["filters"]
    assert regenerated.parameters["analysis_scope"]["unit_ids"] == [str(unit.pk)]
    assert "exported_scope" not in regenerated.parameters
    assert BackgroundJob.objects.get(payload__export_id=str(regenerated.pk)).status == "PENDING"
    original.refresh_from_db()
    assert (original.parameters, original.content, original.expires_at) == before
    generate_export(regenerated)
    assert regenerated.available


@pytest.mark.django_db
def test_regeneration_never_broadens_a_lost_unit_selection(client, unit, other_unit, user_factory):
    manager = user_factory(role=Role.CONTRACT_MANAGER, unit=unit)
    assignment = RoleAssignment.objects.create(user=manager, role_id=Role.CONTRACT_MANAGER, unit=other_unit)
    original = ExportRequest.objects.create(
        requested_by=manager,
        format=ExportFormat.CSV,
        parameters={"analysis_scope": {"unit_id": str(other_unit.pk), "mode": "own", "content": "local"}},
    )
    assignment.delete()
    client.force_login(manager)
    response = client.post(reverse("management:export-regenerate", args=[original.pk]), follow=True)
    assert response.status_code == 200
    assert "original scope is no longer available" in response.text
    assert ExportRequest.objects.count() == 1
    assert not BackgroundJob.objects.filter(job_type="export.generate").exists()
    client.force_login(user_factory(role=Role.CONTRACT_MANAGER, unit=unit))
    assert client.post(reverse("management:export-regenerate", args=[original.pk])).status_code == 403
    assert ExportRequest.objects.count() == 1


@pytest.mark.django_db
def test_completion_preview_uses_server_gates_and_does_not_mutate_task(client, unit, user_factory):
    executor = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    grant_work_management(executor, unit=unit)
    task = create_task(actor=executor, title="Check before completing", unit=unit, assignee=executor)
    item = add_checklist_item(actor=executor, task=task, title="Verify result")
    assert completion_readiness(executor, task)["allowed"] is False
    client.force_login(executor)
    page = client.get(reverse("management:task-detail", args=[task.pk]))
    assert page.context["checklist_pending"] == 1
    assert 'id="task-completion-gate"' in page.text
    assert f'href="#checklist-{item.pk}"' in page.text and "before finishing" in page.text
    assert_references_resolve(page.text)
    refused = client.post(reverse("management:task-transition", args=[task.pk, "done"]))
    assert refused.status_code == 302
    task.refresh_from_db()
    assert task.status == TaskStatus.TODO and task.closed_at is None
    set_checklist_item_not_applicable(
        actor=executor, item=item, not_applicable=True, reason="Not required for this delivery"
    )
    assert completion_readiness(executor, task)["allowed"] is True
    assert Task.objects.get(pk=task.pk).status == TaskStatus.TODO
    assert client.get(reverse("management:task-detail", args=[task.pk])).context["checklist_pending"] == 0


@pytest.mark.django_db
def test_assignment_dependencies_precede_assignee_and_refresh_keeps_valid_choice(
    client, unit, other_unit, user_factory
):
    manager = user_factory(role=Role.GOVERNANCE_MANAGER)
    grant_work_management(manager)
    colleague = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    elsewhere = user_factory(role=Role.GOVERNANCE_MANAGER, unit=other_unit)
    form = TaskForm(actor=manager)
    primary = form.layout_sections[0]["fields"]
    assert primary.index("unit") < primary.index("assignee")
    assert sum("unit" in section["fields"] for section in form.layout_sections) == 1
    client.force_login(manager)
    picker = reverse("management:task-assignee-options")
    response = client.get(picker, {"unit": str(unit.pk), "assignee": str(colleague.pk)})
    assert f'value="{colleague.pk}" selected' in response.text
    assert f'value="{elsewhere.pk}"' not in response.text
    response = client.get(picker, {"unit": str(other_unit.pk), "assignee": str(colleague.pk)})
    assert f'value="{colleague.pk}"' not in response.text
    assert f'value="{elsewhere.pk}"' in response.text


@pytest.mark.parametrize(
    ("item", "local_item", "journey"),
    [
        ("planning", "planning-cycles", "planning"),
        ("finance", "finance-appropriations", "finance"),
        ("processes", "process-instances", "processes"),
        ("compliance-assessments", "compliance-campaigns", "compliance"),
    ],
)
def test_contextual_guidance_survives_local_navigation_aliases(item, local_item, journey):
    from core.journeys import JOURNEYS, guidance

    result = guidance({"item": item, "local_item": local_item, "section": "management"})
    assert result["journey"] is JOURNEYS[journey]
    assert result["journey"].steps
