import io
from datetime import timedelta

import pytest
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse
from django.utils import timezone
from openpyxl import load_workbook

from core.models import AuditEvent
from governance.models import PlanningNeed, PlanningNeedCampaign, PlanningPersonnelAction, PlanningRisk
from governance.services.planning_spreadsheets import import_draft_needs
from tests.support.planning_workspace import planning_case as _planning_case

planning_case = _planning_case
pytestmark = pytest.mark.django_db


def _sheet(response):
    workbook = load_workbook(io.BytesIO(response.content), read_only=True)
    return [list(row) for row in workbook.worksheets[0].iter_rows(values_only=True)]


def test_plan_annexes_download_as_spreadsheets(client, planning_case):
    manager, _approver, _cycle, _foundation, need, revision, action = planning_case
    PlanningNeed.objects.filter(pk=need.pk).update(category="PERSONNEL")
    PlanningPersonnelAction.objects.get(plan_revision=revision, code="PES-001").needs.add(need)
    client.force_login(manager)

    def download(kind):
        return client.get(reverse("management:planning-revision-spreadsheet", args=[revision.pk, kind]))

    [row] = [row for row in _sheet(download("inventory"))[1:] if row[1] == need.code]
    objective = str(need.institutional_alignments.first().institutional_objective_version)
    assert objective in row[-2] and row[-1] is None
    actions = download("actions")
    # One row per need met by the action (goals and actions plan), with the estimated cost.
    [row] = [row for row in _sheet(actions)[1:] if row[3] == action.code]
    assert row[0] == str(need) and row[-3] == float(action.estimated_cost)
    assert row[-2] == "Operational"
    assert row[-1] == str(action.solution)
    [row] = [row for row in _sheet(download("personnel"))[1:] if row[0] == "PES-001"]
    assert row[-1] == need.code
    budget = revision.planningbudgetitems.get()
    [row] = _sheet(download("budget"))[1:]
    assert row[:3] == [budget.fiscal_year, action.code, budget.category]
    assert row[4] == budget.expense_nature and row[5] and row[6] == float(budget.planned_amount)
    risk = PlanningRisk.objects.filter(plan_revision=revision).first()
    PlanningRisk.objects.filter(pk=risk.pk).update(trigger="Supplier delay", contingency="Plan B")
    [row] = [row for row in _sheet(download("risks"))[1:] if row[0] == risk.code]
    assert row[5] == risk.score and row[7:10] == ["Supplier delay", risk.treatment, "Plan B"]
    assert AuditEvent.objects.filter(action="EXPORT", object_id=str(revision.pk)).count() == 5
    assert actions["Content-Disposition"].startswith("attachment; filename=")
    assert download("other").status_code == 404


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


@pytest.mark.parametrize("delimiter", [";", ","])
def test_need_import_rejects_normalized_duplicate_headers_before_creating_needs(
    planning_case, client, delimiter
):
    manager, _approver, _cycle, _foundation, need, _revision, _action = planning_case
    campaign = _open_campaign(need)
    content = (
        delimiter.join(
            [
                "code",
                "unit",
                "category",
                "title",
                "description",
                "justification",
                "expected_outcome",
                " TITLE ",
            ]
        )
        + "\n"
        + delimiter.join(
            ["DUP-1", need.unit.code, "SERVICE", "Original", "Desc", "Why", "Outcome", "Replacement"]
        )
    ).encode()
    before = set(PlanningNeed.objects.values_list("pk", flat=True))
    client.force_login(manager)
    response = client.post(
        reverse("management:planning-need-import", args=[campaign.pk]),
        {"file": SimpleUploadedFile("needs.csv", content, content_type="text/csv")},
    )
    assert response.status_code == 200
    assert "duplicate columns" in response.content.decode()
    assert set(PlanningNeed.objects.values_list("pk", flat=True)) == before
