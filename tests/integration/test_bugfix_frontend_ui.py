from __future__ import annotations

import pytest
from django.urls import reverse

from core.models import Role
from governance.models import (
    ITProcess,
    PublishedSnapshot,
    ReferenceValue,
    ReferenceValueKind,
    Service,
    ServiceType,
)
from governance.services.publication import approve, prepare_draft, submit_for_review
from tests.support.it_processes import make_process
from tests.support.project_workspace import project_setup as project_setup
from tests.support.project_workspace import task_for
from work.project_services import save_resource

pytestmark = pytest.mark.django_db


def test_task_detail_displays_zero_numeric_custom_field(project_setup, client):  # noqa: F811
    actor, project = project_setup
    save_resource(
        actor=actor,
        project=project,
        kind="fields",
        values={"key": "points", "label": "Story points", "field_type": "NUMBER"},
    )
    save_resource(
        actor=actor,
        project=project,
        kind="fields",
        values={"key": "effort", "label": "Effort hours", "field_type": "NUMBER"},
    )
    task = task_for(actor, project, "Zero points task", custom_values={"points": "0", "effort": "0.5"})
    assert task.custom_values["points"] == 0
    assert task.custom_values["effort"] == 0.5

    client.force_login(actor)
    response = client.get(reverse("management:task-detail", args=[task.pk]))
    assert response.status_code == 200
    html = response.content.decode()
    assert "<dt>Story points</dt>\n          <dd>0</dd>" in html
    assert "<dt>Effort hours</dt>\n          <dd>0.5</dd>" in html


def test_publication_views_display_zero_rto_rpo_and_diff_and_null_availability(unit, user_factory, client):
    editor = user_factory(role=Role.EDITOR, unit=unit)
    publisher = user_factory(role=Role.PUBLISHER, unit=unit)
    service = Service.objects.create(
        name="Zero RTO Service",
        service_type=ServiceType.TECHNICAL,
        description="Active-active service",
        unit=unit,
        availability_target=None,
        rto_hours=4,
        rpo_hours=2,
    )
    publication = prepare_draft(service, editor)
    submit_for_review(publication, editor, publisher)
    approve(publication, publisher)

    # Update RTO/RPO to 0 and prepare a new draft so both preview and diff show 0.
    service.rto_hours = 0
    service.rpo_hours = 0
    service.save(update_fields=["rto_hours", "rpo_hours"])
    publication = prepare_draft(service, editor)

    client.force_login(editor)
    detail_html = client.get(reverse("management:publication-detail", args=[publication.pk])).content.decode()
    assert "—%" not in detail_html
    assert "<dd>0 h/ 0 h</dd>" in detail_html
    assert "<td>4</td>\n        <td>0</td>" in detail_html
    assert "<td>2</td>\n        <td>0</td>" in detail_html

    submit_for_review(publication, editor, publisher)
    snapshot = approve(publication, publisher)
    public_html = client.get(snapshot.get_absolute_url()).content.decode()
    assert "<dd>0 h/ 0 h</dd>" in public_html

    # Numeric 0 availability_target on public service detail renders "0%", not "Not provided".
    PublishedSnapshot.objects.filter(pk=snapshot.pk).update(
        payload={**snapshot.payload, "availability_target": 0}
    )
    zero_avail_html = client.get(snapshot.get_absolute_url()).content.decode()
    assert "0%" in zero_avail_html

    # Process publication with RTO/RPO = 0 on public detail page.
    ReferenceValue.objects.get_or_create(
        kind=ReferenceValueKind.PROCESS_CATEGORY,
        code="OPERATION",
        defaults={"label": "Operation", "active": True},
    )
    process = make_process(unit, user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit))
    process.rto_hours = 0
    process.rpo_hours = 0
    process.save(update_fields=["rto_hours", "rpo_hours"])
    proc_pub = prepare_draft(process, editor)
    submit_for_review(proc_pub, editor, publisher)
    proc_snapshot = approve(proc_pub, publisher)
    assert ITProcess.objects.filter(pk=process.pk, rto_hours=0, rpo_hours=0).exists()
    proc_public_html = client.get(proc_snapshot.get_absolute_url()).content.decode()
    assert "<dd>0 h/ 0 h</dd>" in proc_public_html


def test_module_settings_and_review_form_place_dialog_after_primary_submit(unit, user_factory, client):
    admin = user_factory(role=Role.ADMIN)
    client.force_login(admin)

    modules_html = client.get(reverse("management:module-settings")).content.decode()
    save_idx = modules_html.index('class="ui-button ui-button-primary"')
    dialog_idx = modules_html.index('id="module-changes-dialog"')
    assert save_idx < dialog_idx

    manager = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    client.force_login(manager)
    decision_response = client.get(reverse("management:decision-create"))
    assert decision_response.status_code == 200
    decision_html = decision_response.content.decode()
    actions_idx = decision_html.index('class="form-actions-sticky"')
    review_dialog_idx = decision_html.index('id="form-review-dialog"')
    assert actions_idx < review_dialog_idx
