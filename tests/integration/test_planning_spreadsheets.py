import io
from datetime import timedelta

import pytest
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse
from django.utils import timezone
from openpyxl import load_workbook

from core.models import AuditEvent
from governance.models import PlanningNeed, PlanningNeedCampaign
from governance.services.planning_spreadsheets import import_draft_needs
from tests.support.planning_workspace import planning_case as _planning_case

planning_case = _planning_case
pytestmark = pytest.mark.django_db


def _sheet(response):
    workbook = load_workbook(io.BytesIO(response.content), read_only=True)
    return [list(row) for row in workbook.worksheets[0].iter_rows(values_only=True)]


def test_inventory_and_action_plan_download_as_spreadsheets(client, planning_case):
    manager, _approver, _cycle, _foundation, need, revision, action = planning_case
    client.force_login(manager)
    inventory = client.get(
        reverse("management:planning-revision-spreadsheet", args=[revision.pk, "inventory"])
    )
    assert inventory.status_code == 200
    rows = _sheet(inventory)
    assert need.code in [row[1] for row in rows[1:]]
    actions = client.get(reverse("management:planning-revision-spreadsheet", args=[revision.pk, "actions"]))
    rows = _sheet(actions)
    [row] = [row for row in rows[1:] if row[0] == action.code]
    # The needs column shows what the plan tab shows this user under the action.
    from governance.services.planning_workspace import related_items

    shown = sorted(
        related_items(action, "needs", manager, revision.plan.cycle).values_list("code", flat=True)
    )
    assert (row[-1] or "") == ", ".join(shown)
    assert AuditEvent.objects.filter(action="EXPORT", object_id=str(revision.pk)).count() == 2
    assert actions["Content-Disposition"].startswith("attachment; filename=")
    assert (
        client.get(
            reverse("management:planning-revision-spreadsheet", args=[revision.pk, "other"])
        ).status_code
        == 404
    )


def _open_campaign(need):
    today = timezone.localdate()
    PlanningNeedCampaign.objects.filter(pk=need.campaign_id).update(
        state="OPEN", starts_on=today - timedelta(days=1), ends_on=today + timedelta(days=5)
    )
    return PlanningNeedCampaign.objects.get(pk=need.campaign_id)


def _csv(*lines):
    header = "code;unit;category;title;description;justification;expected_outcome"
    return ("\n".join([header, *lines]) + "\n").encode()


def test_draft_needs_import_from_csv_all_or_nothing(client, planning_case):
    manager, _approver, _cycle, _foundation, need, _revision, _action = planning_case
    campaign = _open_campaign(need)
    unit = need.unit.code
    before = PlanningNeed.objects.count()
    with pytest.raises(ValidationError) as error:
        import_draft_needs(
            campaign,
            manager,
            _csv(f"IMP-1;{unit};SERVICE;Portal;Desc;Why;Outcome", "IMP-2;NOPE;;Other;Desc;Why;Outcome"),
        )
    assert "3" in " ".join(error.value.messages)
    assert PlanningNeed.objects.count() == before

    client.force_login(manager)
    url = reverse("management:planning-need-import", args=[campaign.pk])
    upload = SimpleUploadedFile(
        "needs.csv", _csv(f"IMP-1;{unit};SERVICE;Portal;Desc;Why;Outcome", f"imp-2;{unit};other;Other;D;W;O")
    )
    response = client.post(url, {"file": upload})
    assert response.status_code == 302
    created = PlanningNeed.objects.filter(campaign=campaign, code__startswith="IMP-").order_by("code")
    assert [(n.code, n.state, n.requester_id, n.category) for n in created] == [
        ("IMP-1", "DRAFT", manager.pk, "SERVICE"),
        ("IMP-2", "DRAFT", manager.pk, "OTHER"),
    ]


def test_import_requires_a_known_category(planning_case):
    manager, _approver, _cycle, _foundation, need, _revision, _action = planning_case
    campaign = _open_campaign(need)
    with pytest.raises(ValidationError):
        import_draft_needs(campaign, manager, _csv(f"IMP-9;{need.unit.code};;Portal;Desc;Why;Outcome"))
