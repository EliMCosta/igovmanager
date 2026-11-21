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


def test_can_export_planning_rejects_team_member_with_unrelated_unit_export_grant(
    planning_case, other_unit, user_factory
):
    from core.access_control import granular_codes_for_capability
    from core.models import AccessRole, Capability, CapabilityCode, Role, RoleAssignment
    from governance.services.planning_spreadsheets import can_export_planning
    from tests.support.planning_workspace import add_team_member

    _manager, _approver, cycle, *_rest = planning_case
    exporter = user_factory(role=Role.VIEWER, unit=other_unit)
    role = AccessRole.objects.create(code="OTHER_UNIT_EXP_B7", name="Other unit exporter")
    role.capabilities.add(
        *Capability.objects.filter(code__in=granular_codes_for_capability(CapabilityCode.PLANNING_MANAGE))
    )
    RoleAssignment.objects.create(user=exporter, role=role, unit=other_unit)
    add_team_member(cycle, exporter)
    assert can_export_planning(exporter, cycle) is False


def test_exports_cover_the_plan_and_its_annex_rows(client, unit, other_unit, user_factory):
    from core.models import AccessRole, Capability, CapabilityCode, Role
    from core.permissions import action_capability_candidates
    from governance.models import ICTPlanKind
    from governance.services.planning import submit_plan_revision
    from governance.services.planning_spreadsheets import can_export_planning
    from tests.support.planning import (
        _approve_plan,
        _approved_foundation,
        _cycle,
        _decision,
        _revision,
        _strategic_content,
        _tactical_content,
        _tactical_plan,
    )
    from tests.support.planning_workspace import add_team_member

    manager, approver = user_factory(superuser=True), user_factory(superuser=True)
    cycle = _cycle(
        mode="SEPARATE", manager=manager, approver=approver, units=[unit, other_unit], suffix="EXPORT"
    )
    foundation, need = _approved_foundation(cycle, manager, approver, unit)
    strategic = _revision(cycle.plans.get(kind=ICTPlanKind.STRATEGIC), foundation, manager)
    objective, _ = _strategic_content(strategic, manager)
    submit_plan_revision(strategic, manager, approver)
    _approve_plan(strategic, approver, **_decision("EXPORT-STRATEGY"))
    strategic.refresh_from_db()
    own = _revision(_tactical_plan(cycle, unit), foundation, manager, strategic=strategic)
    other = _revision(_tactical_plan(cycle, other_unit), foundation, manager, strategic=strategic)
    action, _, risk = _tactical_content(own, objective, need, manager)
    personnel = PlanningPersonnelAction.objects.get(plan_revision=own, code="PES-001")
    exporter = user_factory(role=Role.VIEWER, unit=unit)
    add_team_member(cycle, exporter)
    consolidated = _cycle(
        mode="CONSOLIDATED", manager=manager, approver=approver, units=[unit, other_unit], suffix="EXPORT-ALL"
    )
    add_team_member(consolidated, exporter)
    consolidated_plan = consolidated.plans.get()

    def grant(capability, to_unit):
        role = AccessRole.objects.create(code=f"EXPORT_{to_unit.code}", name=f"Export {to_unit.code}")
        role.capabilities.set(
            Capability.objects.filter(
                code__in=[
                    action_capability_candidates(capability, action)[0] for action in ("read", "export")
                ]
            )
        )
        exporter.role_assignments.create(role=role, unit=to_unit)

    def annex(revision, kind):
        return client.get(reverse("management:planning-revision-spreadsheet", args=[revision.pk, kind]))

    grant(CapabilityCode.PLANNING_MANAGE, unit)
    client.force_login(exporter)
    assert not can_export_planning(exporter, plan=consolidated_plan)
    assert annex(other, "actions").status_code == annex(strategic, "actions").status_code == 403
    assert (
        client.get(f"/api/v1/management/planning/revisions/{other.pk}/spreadsheets/actions.xlsx/").status_code
        == 403
    )
    assert any(row[1] == need.code for row in _sheet(annex(own, "inventory"))[1:])
    assert any(row[3] == action.code for row in _sheet(annex(own, "actions"))[1:])

    # Shared foundations and cross-unit assignments can bring another unit into an otherwise local plan.
    PlanningNeed.objects.filter(pk=need.pk).update(unit=other_unit)
    personnel.needs.add(need)
    assert all(row[1] != need.code for row in _sheet(annex(own, "inventory"))[1:])
    action_rows = [row for row in _sheet(annex(own, "actions"))[1:] if row[3] == action.code]
    assert action_rows and all(not row[0] for row in action_rows)
    PlanningPersonnelAction.objects.filter(pk=personnel.pk).update(unit=None, action=action)
    type(action).objects.filter(pk=action.pk).update(execution_unit=other_unit)
    assert all(row[3] != action.code for row in _sheet(annex(own, "actions"))[1:])
    assert all(row[0] != personnel.code for row in _sheet(annex(own, "personnel"))[1:])
    assert all(row[1] != action.code for row in _sheet(annex(own, "budget"))[1:])
    assert all(row[0] != risk.code for row in _sheet(annex(own, "risks"))[1:])

    grant(CapabilityCode.PLANNING_MONITOR, other_unit)
    assert can_export_planning(exporter, plan=consolidated_plan)
    assert annex(other, "actions").status_code == annex(strategic, "actions").status_code == 200
    assert any(row[1] == need.code for row in _sheet(annex(own, "inventory"))[1:])
    assert any(row[0] == personnel.code for row in _sheet(annex(own, "personnel"))[1:])
