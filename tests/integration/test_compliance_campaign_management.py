from datetime import timedelta

import pytest
from django.core.exceptions import ValidationError
from django.urls import reverse
from django.utils import timezone

from compliance.models import ControlException, ProgramControl
from compliance.services.workflow import (
    close_campaign_with_open_items,
    decide_exception,
    remove_assessment,
)
from core.models import Role
from tests.support import compliance as compliance_cases
from tests.support.compliance_campaigns import running_campaign

catalog_factory = compliance_cases.catalog_factory
pytestmark = pytest.mark.django_db


def test_removing_every_assessment_cancels_the_campaign(client, catalog_factory, user_factory, unit):
    manager, campaign, assessment = running_campaign(catalog_factory, user_factory, unit)
    with pytest.raises(ValidationError):
        close_campaign_with_open_items(campaign, manager, reason="Budget")
    with pytest.raises(ValidationError):
        remove_assessment(assessment, manager, reason=" ")
    client.force_login(manager)
    page = client.get(reverse("compliance:campaign-detail", args=[campaign.pk]))
    assert page.context["progress"]["total"] == 1
    client.post(reverse("compliance:assessment-remove", args=[assessment.pk]), {"reason": "Out of scope"})
    assessment.refresh_from_db()
    campaign.refresh_from_db()
    assert (assessment.state, assessment.removal_reason) == ("REMOVED", "Out of scope")
    assert campaign.status == "CANCELLED" and campaign.cancellation_reason
    from compliance.services.workflow import reassign_assessment_executor

    with pytest.raises(ValidationError):
        reassign_assessment_executor(assessment, manager, manager, reason="Cover")


def test_approved_exception_takes_the_control_out_of_running_campaigns(catalog_factory, user_factory, unit):
    manager, campaign, assessment = running_campaign(catalog_factory, user_factory, unit)
    ProgramControl.objects.filter(pk=assessment.program_control_id).update(classification="MCS")
    decider = user_factory(role=Role.COMPLIANCE_MANAGER)
    exception = ControlException.objects.create(
        program_control=assessment.program_control,
        requested_by=manager,
        justification="Legacy system retired",
        compensating_controls="Manual review",
        valid_until=timezone.localdate() + timedelta(days=90),
    )
    decide_exception(exception, decider, approve=True, notes="Ok")
    assessment.refresh_from_db()
    assert assessment.state == "REMOVED"
    assert assessment.removal_reason


def test_submitter_cannot_review_after_the_executor_is_reassigned(catalog_factory, user_factory, unit):
    from compliance.services.workflow import (
        approve_assessment,
        reassign_assessment_executor,
        reassign_assessment_reviewer,
        return_assessment,
        submit_assessment,
    )
    from tests.support.risk_governance import create_risk

    manager, campaign, assessment = running_campaign(catalog_factory, user_factory, unit)
    assessment.result, assessment.actual_maturity, assessment.justification = "NONCONFORMING", 0, "Gap"
    assessment.save()
    assessment.risks.add(create_risk(unit, manager, code="SOD-REASSIGN"))
    assessment.test_runs.update(result="PASS")
    submit_assessment(assessment, manager)
    reassign_assessment_executor(
        assessment, manager, user_factory(role=Role.GOVERNANCE_MANAGER), reason="Leave"
    )
    with pytest.raises(ValidationError):
        approve_assessment(assessment, manager)
    with pytest.raises(ValidationError):
        return_assessment(assessment, manager, "Redo")
    with pytest.raises(ValidationError):
        reassign_assessment_reviewer(assessment, manager, manager, reason="Review it")


def test_manual_campaign_overdue_alert_does_not_depend_on_the_schedule(
    catalog_factory, user_factory, unit, monkeypatch
):
    from compliance.services.workflow import schedule_compliance_work
    from core.models import Notification

    manager, campaign, assessment = running_campaign(catalog_factory, user_factory, unit)
    assert assessment.program_control.next_due is None
    today = timezone.localdate()
    monkeypatch.setattr(timezone, "localdate", lambda *args: today + timedelta(days=6))
    schedule_compliance_work()
    assert Notification.objects.filter(
        recipient=manager, dedup_key__startswith=f"compliance-overdue:{assessment.pk}:"
    ).exists()


def test_exception_requests_are_not_duplicated_and_cancel_closes_tasks(catalog_factory, user_factory, unit):
    from compliance.services.workflow import cancel_campaign, request_exception
    from work.models import TERMINAL_TASK_STATUSES, Task

    manager, campaign, assessment = running_campaign(catalog_factory, user_factory, unit)
    ProgramControl.objects.filter(pk=assessment.program_control_id).update(classification="MCS")
    fields = {
        "justification": "Legacy",
        "compensating_controls": "Manual review",
        "valid_until": timezone.localdate() + timedelta(days=30),
    }
    ControlException.objects.create(
        program_control=assessment.program_control, requested_by=manager, **fields
    )
    with pytest.raises(ValidationError, match="already has a pending or approved exception"):
        request_exception(assessment.program_control, manager, **fields)
    cancel_campaign(campaign, manager, reason="Replanned")
    assert not (
        Task.objects.exclude(status__in=TERMINAL_TASK_STATUSES)
        .filter(source_type="compliance", source_object_id=str(assessment.pk))
        .exists()
    )


def test_exception_on_a_draft_row_takes_effect_when_the_baseline_is_activated(
    catalog_factory, user_factory, unit
):
    from compliance.services.programs import activate_baseline, create_next_baseline
    from tests.support.planning_helpers import plan_execution

    manager, campaign, assessment = running_campaign(catalog_factory, user_factory, unit)
    draft, warnings = create_next_baseline(
        campaign.program, assessment.program_control.baseline.release, manager
    )
    # Unchanged procedures retain their original approval through an explicit reuse record.
    assert not warnings
    assert draft.controls.get().tests.get().approved_revision_id is not None
    assert draft.controls.get().tests.exclude(approved_revision=None).exists()
    exception = ControlException.objects.create(
        program_control=draft.controls.get(),
        requested_by=manager,
        justification="Legacy system retired",
        compensating_controls="Manual review",
        valid_until=timezone.localdate() + timedelta(days=90),
    )
    decide_exception(exception, user_factory(role=Role.COMPLIANCE_MANAGER), approve=True, notes="Ok")
    assessment.refresh_from_db()
    assert assessment.state != "REMOVED"
    plan_execution(baseline=draft)
    activate_baseline(draft, manager)
    assessment.refresh_from_db()
    assert assessment.state == "REMOVED"


def test_superseding_a_baseline_returns_its_procedures_in_review(catalog_factory, user_factory, unit):
    from compliance.services.procedures import draft_revision, submit_revision
    from compliance.services.programs import activate_baseline, create_next_baseline
    from tests.support.planning_helpers import plan_execution
    from work.models import TERMINAL_TASK_STATUSES, Task

    manager, campaign, assessment = running_campaign(catalog_factory, user_factory, unit)
    reviewer = user_factory(role=Role.COMPLIANCE_MANAGER, unit=unit)
    revision = draft_revision(assessment.program_control.tests.get(), manager, objective="Updated objective")
    submit_revision(revision, manager, reviewer)
    draft, _ = create_next_baseline(campaign.program, assessment.program_control.baseline.release, manager)
    plan_execution(baseline=draft)
    activate_baseline(draft, manager)
    revision.refresh_from_db()
    assert revision.state == "RETURNED"
    task = Task.objects.get(source_key=f"compliance.controltestrevision:{revision.pk}:grc-pending")
    assert task.status in TERMINAL_TASK_STATUSES


def test_reassign_page_offers_only_eligible_people_and_reassigns_the_executor(
    client, catalog_factory, user_factory, unit
):
    manager, campaign, assessment = running_campaign(catalog_factory, user_factory, unit)
    colleague = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    reviewer = user_factory(role=Role.COMPLIANCE_MANAGER, unit=unit)
    reader = user_factory(role=Role.VIEWER, unit=unit)
    client.force_login(manager)
    url = reverse("compliance:assessment-reassign", args=[assessment.pk])
    for page in ("compliance:campaign-detail", "compliance:assessment-detail"):
        pk = campaign.pk if page == "compliance:campaign-detail" else assessment.pk
        assert url in client.get(reverse(page, args=[pk])).content.decode()

    forms = client.get(url).context["forms"]
    executors = set(forms["executor"].fields["person"].queryset)
    reviewers = set(forms["reviewer"].fields["person"].queryset)
    assert colleague in executors and reader not in executors
    assert manager not in executors  # already the executor
    assert reviewer in reviewers and reader not in reviewers and manager not in reviewers

    response = client.post(
        url, {"field": "executor", "executor-person": str(colleague.pk), "executor-reason": "Leave"}
    )

    assert response.status_code == 302
    assessment.refresh_from_db()
    assert assessment.executor == colleague


def test_campaign_form_says_where_recurrence_is_configured(client, catalog_factory, user_factory, unit):
    manager, campaign, _assessment = running_campaign(catalog_factory, user_factory, unit)
    client.force_login(manager)
    page = client.get(reverse("compliance:campaign-create", args=[campaign.program_id]))
    assert "Schedule assessments" in page.content.decode()


def test_campaign_administration_menu_is_only_for_program_managers(
    client, catalog_factory, user_factory, unit
):
    manager, campaign, _ = running_campaign(catalog_factory, user_factory, unit)
    url = reverse("compliance:campaign-detail", args=[campaign.pk])
    export = reverse("compliance:report-request", args=[campaign.program_id])
    client.force_login(manager)
    assert 'class="sensitive-action"' in client.get(url).content.decode()
    client.force_login(user_factory(role=Role.COMPLIANCE_MANAGER, unit=unit))
    page = client.get(url)
    html = page.content.decode()
    assert not page.context["can_manage"] and page.context["can_export"]
    assert 'class="sensitive-action"' not in html and export in html


def test_compliance_executor_runs_assessments_without_administering_the_campaign(
    client, catalog_factory, user_factory, unit
):
    from compliance.permissions import can_execute_assessment, can_manage_program
    from compliance.services.workflow import reassign_assessment_executor

    manager, campaign, assessment = running_campaign(catalog_factory, user_factory, unit)
    executor = user_factory(role=Role.COMPLIANCE_EXECUTOR, unit=unit)
    reassign_assessment_executor(assessment, manager, executor, reason="First line")
    assessment.refresh_from_db()
    assert can_execute_assessment(executor, assessment)
    assert not can_manage_program(executor, campaign.program)
    assert not can_manage_program(executor, campaign.program, action="reassign")
    client.force_login(executor)
    html = client.get(reverse("compliance:campaign-detail", args=[campaign.pk])).content.decode()
    assert 'class="sensitive-action"' not in html
    assert reverse("compliance:campaign-visibility", args=[campaign.pk]) not in html
    for route in ("campaign-visibility", "campaign-close", "campaign-cancel"):
        url = reverse(f"compliance:{route}", args=[campaign.pk])
        assert client.post(url, {"reason": "x"}).status_code == 403
    assert client.get(reverse("compliance:campaign-visibility", args=[campaign.pk])).status_code == 403
    campaign.refresh_from_db()
    assert campaign.status == "ACTIVE"
