from datetime import timedelta

import pytest
from django.core.exceptions import ValidationError
from django.db import transaction
from django.urls import reverse
from django.utils import timezone

from compliance.models import (
    AssessmentState,
    CampaignStatus,
    ComplianceProgram,
    ConformityResult,
    ControlTest,
    RiskDisposition,
)
from compliance.services.programs import activate_baseline
from compliance.services.workflow import (
    add_assessment_test,
    approve_assessment,
    start_campaign,
    submit_assessment,
    withdraw_assessment,
)
from core.models import AuditEvent, Role
from tests.support import compliance as compliance_cases
from tests.support.client import institutional_url, without_analysis, without_analysis_html
from tests.support.compliance import configured_baseline as configured_baseline
from tests.support.compliance import evidence_file
from tests.support.compliance_assessment_tests import assessment_setup as _fixture_assessment_setup
from tests.support.compliance_assessment_tests import create_test as create_test
from tests.support.frontend import has_control
from tests.support.planning_helpers import plan_execution as plan_execution
from tests.support.procedure_helpers import approve_test as approve_test
from tests.support.procedure_helpers import prepare_procedures as prepare_procedures
from tests.support.risk_governance import create_risk as create_risk

assessment_setup = _fixture_assessment_setup

catalog_factory = compliance_cases.catalog_factory
pytestmark = pytest.mark.django_db


@pytest.mark.parametrize("api", [False, True])
def test_complete_flow_and_submission_guard(client, assessment_setup, unit, api):
    assessment, manager, reviewer = assessment_setup
    risk = create_risk(unit, manager, code="FLOW-RISK")
    assessment.risks.add(risk)
    client.force_login(manager)
    detail = reverse("compliance:assessment-detail", args=[assessment.pk])
    base = f"/api/v1/management/compliance/assessments/{assessment.pk}/"
    submit_url = base + "submit/" if api else reverse("compliance:assessment-submit", args=[assessment.pk])
    response = client.get(detail)
    assert b'disabled aria-describedby="submission-blocked"' in response.content
    assert b"Document an examination, an interview or a completed test" in response.content
    response = client.post(submit_url)
    assert response.status_code == (400 if api else 302)
    assessment.refresh_from_db()
    assert assessment.state == AssessmentState.DRAFT
    # Register after the campaign starts, then explicitly add to this assessment.
    create_url = reverse("compliance:control-test-create", args=[assessment.program_control_id])
    response = client.post(
        create_url + f"?assessment={assessment.pk}",
        {
            "name": "New test",
            "objective": "Objective",
            "procedure": "Procedure",
            "expected_result": "Expected",
            "active": "on",
            "sort_order": 0,
        },
    )
    assert response.status_code == 302
    test = assessment.program_control.tests.get(active=True)
    assert without_analysis(response.url) == reverse("compliance:test-revisions", args=[test.pk])
    assert not assessment.test_runs.exists()
    revision = test.revisions.get(state="DRAFT")
    from compliance.services.procedures import review_revision, submit_revision

    submit_revision(revision, manager, reviewer)
    review_revision(revision, reviewer, approve=True)
    add_url = base + "add-test/" if api else reverse("compliance:assessment-add-test", args=[assessment.pk])
    response = client.post(add_url, {"test": str(test.pk)})
    assert response.status_code == (201 if api else 302)
    run = assessment.test_runs.get()
    assert run.result == ""
    assert client.post(submit_url).status_code == (400 if api else 302)
    assessment.refresh_from_db()
    assert assessment.state == AssessmentState.DRAFT
    if api:
        response = client.patch(
            f"/api/v1/management/compliance/test-executions/{run.pk}/",
            {"result": "PASS"},
            content_type="application/json",
        )
        assert response.status_code == 200
    else:
        response = client.post(
            reverse("compliance:assessment-execute", args=[assessment.pk]),
            {
                "result": assessment.result,
                "actual_maturity": 0,
                "justification": assessment.justification,
                "risks": [str(risk.pk)],
                "tests-TOTAL_FORMS": 1,
                "tests-INITIAL_FORMS": 1,
                "tests-MAX_NUM_FORMS": 1000,
                "tests-0-id": str(run.pk),
                "tests-0-result": "PASS",
                "tests-0-notes": "Verified",
            },
        )
        assert response.status_code == 302
    assert client.post(submit_url).status_code == (200 if api else 302)
    assessment.refresh_from_db()
    assert assessment.state == AssessmentState.SUBMITTED
    client.force_login(reviewer)
    approve_url = (
        base + "approve/" if api else reverse("compliance:assessment-review", args=[assessment.pk, "approve"])
    )
    assert client.post(approve_url).status_code == (200 if api else 302)
    assessment.refresh_from_db()
    assert assessment.state == AssessmentState.APPROVED


@pytest.mark.parametrize("api", [False, True])
def test_old_submission_without_supporting_work_must_be_returned(client, assessment_setup, api):
    assessment, _, reviewer = assessment_setup
    assessment.snapshot.pop("assessment_objectives", None)
    assessment.state = AssessmentState.SUBMITTED
    assessment.save()
    client.force_login(reviewer)
    url = (
        f"/api/v1/management/compliance/assessments/{assessment.pk}/approve/"
        if api
        else reverse("compliance:assessment-review", args=[assessment.pk, "approve"])
    )
    response = client.post(url)
    assert response.status_code == (400 if api else 200)
    if not api:
        assert "Document an examination, an interview or a completed test" in without_analysis_html(
            response.text
        )
    assessment.refresh_from_db()
    assert assessment.state == AssessmentState.SUBMITTED
    assert assessment.approved_at is None


def test_detail_page_says_who_acts_next_and_why_it_was_returned(client, assessment_setup):
    assessment, manager, reviewer = assessment_setup
    client.force_login(manager)
    detail = reverse("compliance:assessment-detail", args=[assessment.pk])
    assessment.state = AssessmentState.SUBMITTED
    assessment.save()
    page = without_analysis_html(client.get(detail).content.decode())
    waiting = page.split('id="assessment-waiting"', 1)[1].split("</section>", 1)[0]
    assert "Awaiting second-line review" in waiting and reviewer.get_username() in waiting
    assert 'href="#assessment-review"' not in waiting
    client.force_login(reviewer)
    assert 'href="#assessment-review"' in client.get(detail).text
    client.force_login(manager)
    assessment.state = AssessmentState.RETURNED
    assessment.review_notes = "Detail the sampled versions."
    assessment.save()
    page = without_analysis_html(client.get(detail).content.decode())
    assert "Address the return and submit the evaluation again" in page
    assert "Detail the sampled versions." in page
    assert "Document an examination, an interview or a completed test" in page


def test_add_preserves_snapshot_and_rejects_duplicates_and_invalid_tests(assessment_setup, catalog_factory):
    assessment, manager, _ = assessment_setup
    test = create_test(assessment)
    run = add_assessment_test(assessment, manager, test.pk)
    original = run.test_snapshot.copy()
    test.procedure = "New procedure"
    test.active = False
    test.save()
    run.refresh_from_db()
    assert run.test_snapshot == original
    with pytest.raises(ValidationError, match="active test"):
        add_assessment_test(assessment, manager, test.pk)
    test.active = True
    test.save()
    with pytest.raises(ValidationError, match="already been added"):
        add_assessment_test(assessment, manager, test.pk)
    release, control, _ = catalog_factory()
    other = ComplianceProgram.objects.create(code="OTHER", name="Other")
    _, item = configured_baseline(other, release, control, manager)
    test.program_control = item
    test.save()
    with pytest.raises(ValidationError, match="control"):
        add_assessment_test(assessment, manager, test.pk)


@pytest.mark.parametrize("state", [AssessmentState.SUBMITTED, AssessmentState.APPROVED])
def test_cannot_add_after_submission(assessment_setup, state):
    assessment, manager, _ = assessment_setup
    test = create_test(assessment)
    type(assessment).objects.filter(pk=assessment.pk).update(state=state)
    with pytest.raises(ValidationError, match="no longer be added"):
        add_assessment_test(assessment, manager, test.pk)


@pytest.mark.parametrize("status", [CampaignStatus.CANCELLED, CampaignStatus.COMPLETED])
def test_cannot_add_to_closed_campaign(assessment_setup, status):
    assessment, manager, _ = assessment_setup
    test = create_test(assessment)
    assessment.campaign.status = status
    assessment.campaign.save()
    with pytest.raises(ValidationError, match="no longer be added"):
        add_assessment_test(assessment, manager, test.pk)


@pytest.mark.parametrize(
    "state", [AssessmentState.DRAFT, AssessmentState.IN_PROGRESS, AssessmentState.RETURNED]
)
def test_executor_and_manager_can_add_but_reviewer_cannot(client, assessment_setup, user_factory, state):
    assessment, manager, reviewer = assessment_setup
    executor = user_factory(role=Role.GOVERNANCE_MANAGER)
    type(assessment).objects.filter(pk=assessment.pk).update(executor=executor, state=state)
    test = create_test(assessment)
    url = f"/api/v1/management/compliance/assessments/{assessment.pk}/add-test/"
    client.force_login(reviewer)
    assert client.post(url, {"test": str(test.pk)}).status_code == 400
    assert not assessment.test_runs.exists()
    client.force_login(executor)
    assert client.post(url, {"test": str(test.pk)}).status_code == 201
    client.force_login(manager)
    another = create_test(assessment)
    assert client.post(url, {"test": str(another.pk)}).status_code == 201
    assert client.post(url, {"test": str(another.pk)}).status_code == 400
    assert client.post(url, {"test": "invalid"}).status_code == 400
    assert client.post(url, {}).status_code == 400


def test_conformity_still_requires_passing_tests(assessment_setup):
    assessment, manager, _ = assessment_setup
    run = add_assessment_test(assessment, manager, create_test(assessment).pk)
    run.result = "FAIL"
    run.save()
    assessment.result = ConformityResult.CONFORMS
    assessment.save()
    from compliance.services.evidence import create_evidence

    create_evidence(
        actor=manager,
        program=assessment.campaign.program,
        assessment=assessment,
        title="Evidence",
        upload=evidence_file("https://example.org/evidence"),
    )
    with pytest.raises(ValidationError, match="passed"):
        submit_assessment(assessment, manager)


def test_test_choices_and_creation_permissions(client, assessment_setup, user_factory, catalog_factory):
    from compliance.forms import AssessmentTestForm

    assessment, manager, _ = assessment_setup
    executor = user_factory(role=Role.VIEWER)
    type(assessment).objects.filter(pk=assessment.pk).update(executor=executor)
    active = create_test(assessment)
    create_test(assessment, active=False)
    linked = create_test(assessment)
    add_assessment_test(assessment, manager, linked.pk)
    release, control, _ = catalog_factory()
    other = ComplianceProgram.objects.create(code="OTHER", name="Other program")
    _, item = configured_baseline(other, release, control, manager)
    foreign = ControlTest.objects.create(
        program_control=item,
        name="Other",
        objective="Objective",
        procedure="Procedure",
        expected_result="Expected",
    )
    assert list(AssessmentTestForm(assessment=assessment).fields["test"].queryset) == [active]
    client.force_login(executor)
    detail = client.get(reverse("compliance:assessment-detail", args=[assessment.pk]))
    # Tests are fixed at campaign start; the executor neither adds nor creates them.
    assert not detail.context["can_add_test"]
    assert not detail.context["can_create_test"]
    with pytest.raises(ValidationError, match="program manager"):
        add_assessment_test(assessment, executor, active.pk)
    draft = ControlTest.objects.create(
        program_control=assessment.program_control,
        name="Draft",
        objective="Objective",
        procedure="Procedure",
        expected_result="Expected",
    )
    with pytest.raises(ValidationError, match="approved procedure"):
        add_assessment_test(assessment, manager, draft.pk)
    create_url = reverse("compliance:control-test-create", args=[assessment.program_control_id])
    assert client.get(create_url).status_code == 403
    for api in [False, True]:
        url = (
            f"/api/v1/management/compliance/assessments/{assessment.pk}/add-test/"
            if api
            else reverse("compliance:assessment-add-test", args=[assessment.pk])
        )
        assert client.post(url, {"test": str(foreign.pk)}).status_code == (400 if api else 302)
    assert assessment.test_runs.count() == 1


@pytest.mark.parametrize("api", [False, True])
def test_failure_requires_risks_and_assigns_owner(client, assessment_setup, user_factory, unit, api):
    from compliance.services.workflow import approve_assessment
    from core.models import Notification
    from tests.support.risk_governance import create_risk

    assessment, owner, reviewer = assessment_setup
    executor = user_factory(role=Role.GOVERNANCE_MANAGER)
    assessment.executor = executor
    assessment.result = ConformityResult.NONCONFORMING
    assessment.save()
    for result in ["PASS", "FAIL"]:
        run = add_assessment_test(assessment, executor, create_test(assessment).pk)
        run.result = result
        run.save()
    client.force_login(executor)
    submit_url = (
        f"/api/v1/management/compliance/assessments/{assessment.pk}/submit/"
        if api
        else reverse("compliance:assessment-submit", args=[assessment.pk])
    )
    assert client.post(submit_url).status_code == (400 if api else 302)
    assessment.refresh_from_db()
    assert assessment.state == AssessmentState.DRAFT
    risks = [create_risk(unit, owner, code=f"FAIL-{index}") for index in range(2)]
    data = {
        "result": assessment.result,
        "actual_maturity": 0,
        "justification": "Failure identified in testing.",
        "risks": [str(r.pk) for r in risks],
    }
    if api:
        response = client.patch(
            f"/api/v1/management/compliance/assessments/{assessment.pk}/",
            data,
            content_type="application/json",
        )
        assert response.status_code == 200
    else:
        runs = list(assessment.test_runs.all())
        data.update({"tests-TOTAL_FORMS": 2, "tests-INITIAL_FORMS": 2})
        for index, run in enumerate(runs):
            data.update({f"tests-{index}-id": str(run.pk), f"tests-{index}-result": run.result})
        response = client.post(reverse("compliance:assessment-execute", args=[assessment.pk]), data)
        assert response.status_code == 302
    assert client.post(submit_url).status_code == (200 if api else 302)
    approve_assessment(assessment, reviewer)
    finding = assessment.findings.get()
    assert finding.owner == owner
    assert set(finding.risks.all()) == set(risks)
    assert finding.risk_disposition == "LINKED"
    assert Notification.objects.filter(
        recipient=owner, dedup_key=f"compliance-finding-assigned:{finding.pk}:{owner.pk}"
    ).exists()


def test_inline_risk_creation_links_to_the_failed_assessment_and_unblocks_submission(
    client, assessment_setup, unit
):
    from governance.models import GovernanceRisk
    from tests.support.risk_governance import risk_payload

    assessment, manager, _reviewer = assessment_setup
    assessment.result = ConformityResult.NONCONFORMING
    assessment.save()
    for result in ["PASS", "FAIL"]:
        run = add_assessment_test(assessment, manager, create_test(assessment).pk)
        run.result = result
        run.save()
    control_code = assessment.program_control.control.code

    client.force_login(manager)
    submit_url = reverse("compliance:assessment-submit", args=[assessment.pk])
    assert client.post(submit_url).status_code == 302
    assessment.refresh_from_db()
    assert assessment.state == AssessmentState.DRAFT

    create_url = f"{reverse('management:risk-create')}?assessment={assessment.pk}"
    get_response = client.get(create_url)
    assert get_response.status_code == 200
    assert control_code in get_response.context["form"].initial["title"]

    post_response = client.post(create_url, risk_payload(unit=unit.pk, owner=manager.pk))
    assert post_response.status_code == 302
    assert post_response.url.split("?")[0] == reverse("compliance:assessment-execute", args=[assessment.pk])
    risk = GovernanceRisk.objects.get(code="R-WEB")
    assert risk in assessment.risks.all()

    assert client.post(submit_url).status_code == 302
    assessment.refresh_from_db()
    assert assessment.state == AssessmentState.SUBMITTED


@pytest.mark.parametrize("result", [ConformityResult.PARTIAL, ConformityResult.NONCONFORMING])
def test_partial_and_nonconforming_results_require_a_deficiency_justification(assessment_setup, result):
    from django.utils.translation import gettext

    from compliance.services.workflow import assessment_submission_issues

    expected_issue = gettext(
        "Report the deficiency observed, or the justification for a not applicable result."
    )
    assessment, manager, _reviewer = assessment_setup
    run = add_assessment_test(assessment, manager, create_test(assessment).pk)
    run.result = "PASS"
    run.save()
    assessment.result = result
    assessment.justification = ""
    assessment.save()
    assert expected_issue in assessment_submission_issues(assessment)

    assessment.justification = "Failure identified in testing."
    assessment.save()
    assert expected_issue not in assessment_submission_issues(assessment)


def test_execute_page_renders_maturity_radio_buttons_with_criteria_text_and_target(client, assessment_setup):
    assessment, manager, _reviewer = assessment_setup
    client.force_login(manager)
    response = client.get(reverse("compliance:assessment-execute", args=[assessment.pk]))
    assert response.status_code == 200
    content = response.content.decode()
    # Radios carry the level only; the long criteria texts wait behind one disclosure.
    criteria = content.split('<details class="field-guidance" data-maturity-criteria>', 1)[1].split(
        "</details>"
    )[0]
    assert "View criteria" in criteria and "Level 3" in criteria
    assert "Level 3" not in content.replace(criteria, "")
    assert str(assessment.snapshot["target_maturity"]) in content
    assert 'type="radio"' in content
    # The validity sits beside the file, outside the collapsed "Related information".
    evidence = content.split('data-field-name="file"', 1)[1]
    assert evidence.index('data-field-name="valid_until"') < evidence.index("Related information")


def test_only_binary_test_results_are_accepted(client, assessment_setup):
    from compliance.forms import TestExecutionForm

    assessment, manager, _ = assessment_setup
    run = add_assessment_test(assessment, manager, create_test(assessment).pk)
    choices = dict(TestExecutionForm(instance=run).fields["result"].choices)
    assert choices == {"": "Select…", "PASS": "Pass", "FAIL": "Fail"}
    client.force_login(manager)
    response = client.patch(
        f"/api/v1/management/compliance/test-executions/{run.pk}/",
        {"result": "INCONCLUSIVE"},
        content_type="application/json",
    )
    assert response.status_code == 400
    run.result = "INCONCLUSIVE"
    with pytest.raises(ValidationError, match="pass or fail"):
        run.save()


def test_legacy_failure_without_risks_cannot_be_approved(assessment_setup):
    from compliance.services.workflow import approve_assessment

    assessment, manager, reviewer = assessment_setup
    run = add_assessment_test(assessment, manager, create_test(assessment).pk)
    run.result = "FAIL"
    run.save()
    assessment.state = AssessmentState.SUBMITTED
    assessment.save()
    with pytest.raises(ValidationError, match="Link at least one risk"):
        approve_assessment(assessment, reviewer)
    assert not assessment.findings.exists()


def test_assessment_risks_respect_scope_and_submission_lock(client, assessment_setup, unit, other_unit):
    from compliance.forms import AssessmentForm
    from tests.support.risk_governance import create_risk

    assessment, manager, _ = assessment_setup
    program = assessment.campaign.program
    program.unit = unit
    program.save()
    risk = create_risk(unit, manager)
    foreign = create_risk(other_unit, manager)
    from core.models import RoleAssignment

    RoleAssignment.objects.filter(user=manager).update(unit=unit)
    form = AssessmentForm(instance=assessment, user=manager)
    assert list(form.fields["risks"].queryset) == [risk]
    client.force_login(manager)
    url = f"/api/v1/management/compliance/assessments/{assessment.pk}/"
    assert client.patch(url, {"risks": [str(foreign.pk)]}, content_type="application/json").status_code == 400
    assert not assessment.risks.exists()
    assessment.risks.add(risk)
    run = add_assessment_test(assessment, manager, create_test(assessment).pk)
    run.result = "FAIL"
    run.save()
    submit_assessment(assessment, manager)
    assert client.patch(url, {"risks": []}, content_type="application/json").status_code == 403
    with pytest.raises(ValidationError, match="closed campaign cannot change"), transaction.atomic():
        assessment.risks.clear()
    with pytest.raises(ValidationError, match="closed campaign cannot change"), transaction.atomic():
        risk.control_assessments.remove(assessment)


def test_list_offers_test_execution_for_editable_assessments(client, assessment_setup):
    assessment, executor, _ = assessment_setup
    client.force_login(executor)
    execute_url = reverse("compliance:assessment-execute", args=[assessment.pk])
    detail_url = reverse("compliance:assessment-detail", args=[assessment.pk])
    for state in (AssessmentState.DRAFT, AssessmentState.IN_PROGRESS, AssessmentState.RETURNED):
        type(assessment).objects.filter(pk=assessment.pk).update(state=state, result="")
        response = client.get(institutional_url(reverse("compliance:assessment-list")))
        assert response.status_code == 200
        assert f'href="{execute_url}"' in without_analysis_html(response.text)
        assert "Perform assessment" in without_analysis_html(response.text)
        assert f'href="{detail_url}"' in without_analysis_html(response.text)
        execution = client.get(institutional_url(execute_url))
        assert execution.status_code == 200
        assert f'href="{detail_url}#assessment-tests"' not in without_analysis_html(execution.text)


def test_list_does_not_offer_execution_for_other_executor(client, assessment_setup):
    assessment, _, reviewer = assessment_setup
    client.force_login(reviewer)
    execute_url = reverse("compliance:assessment-execute", args=[assessment.pk])
    response = client.get(institutional_url(reverse("compliance:assessment-list")))
    assert response.status_code == 200
    assert f'href="{execute_url}"' not in without_analysis_html(response.text)
    assert (
        without_analysis_html(response.text).count(
            f'href="{reverse("compliance:assessment-detail", args=[assessment.pk])}"'
        )
        == 1
    )
    assert client.get(institutional_url(execute_url)).status_code == 403


def test_list_does_not_offer_execution_for_locked_assessments(client, assessment_setup):
    assessment, executor, _ = assessment_setup
    client.force_login(executor)
    execute_url = reverse("compliance:assessment-execute", args=[assessment.pk])
    cases = [
        (CampaignStatus.ACTIVE, AssessmentState.SUBMITTED),
        (CampaignStatus.ACTIVE, AssessmentState.APPROVED),
        (CampaignStatus.DRAFT, AssessmentState.DRAFT),
        (CampaignStatus.COMPLETED, AssessmentState.DRAFT),
        (CampaignStatus.CANCELLED, AssessmentState.DRAFT),
    ]
    for campaign_status, state in cases:
        type(assessment).objects.filter(pk=assessment.pk).update(state=state)
        type(assessment.campaign).objects.filter(pk=assessment.campaign_id).update(status=campaign_status)
        response = client.get(
            institutional_url(reverse("compliance:assessment-list")), {"assessments": "all"}
        )
        assert response.status_code == 200
        assert f'href="{execute_url}"' not in without_analysis_html(response.text)
        assert (
            without_analysis_html(response.text).count(
                f'href="{reverse("compliance:assessment-detail", args=[assessment.pk])}"'
            )
            == 1
        )
        assert client.get(institutional_url(execute_url)).status_code == 403


def test_campaign_ui_can_start_without_tests_and_freezes_approved_procedures(client, assessment_setup):
    assessment, manager, reviewer = assessment_setup
    program = assessment.campaign.program
    client.force_login(manager)
    url = reverse("compliance:campaign-create", args=[program.pk])
    search_url = reverse("compliance:program-control-search", args=[program.pk])
    create_test_url = reverse("compliance:control-test-create", args=[assessment.program_control_id])
    initial_count = program.campaigns.count()
    data = {
        "name": "Campaign with prepared tests",
        "starts_on": timezone.localdate().isoformat(),
        "due_date": (timezone.localdate() + timedelta(days=5)).isoformat(),
        "controls": [str(assessment.program_control_id)],
        "reviewer": str(reviewer.pk),
    }
    response = client.get(url)
    assert response.status_code == 200
    assert "Prepare the campaign" in without_analysis_html(response.text)
    assert has_control(without_analysis_html(response.text), "Create campaign", tag="button")
    response = client.get(search_url)
    assert "No approved test to link" in without_analysis_html(response.text)
    assert f'href="{create_test_url}"' in without_analysis_html(response.text)
    response = client.post(url, data)
    assert response.status_code == 200
    assert "are already open in another active campaign" in without_analysis_html(response.text)
    assert program.campaigns.count() == initial_count
    type(assessment.campaign).objects.filter(pk=assessment.campaign_id).update(status="CANCELLED")
    response = client.post(url, data)
    assert response.status_code == 302
    without_tests = program.campaigns.exclude(pk=assessment.campaign_id).get()
    assert not without_tests.assessments.get().test_runs.exists()
    test = create_test(assessment)
    response = client.get(search_url)
    assert "1 approved test" in without_analysis_html(response.text)
    assert "No approved test to link" not in without_analysis_html(response.text)
    type(without_tests).objects.filter(pk=without_tests.pk).update(status="CANCELLED")
    data["name"] = "Campaign with an approved procedure"
    response = client.post(url, data)
    assert response.status_code == 302
    campaign = program.campaigns.get(name=data["name"])
    run = campaign.assessments.get().test_runs.get()
    assert run.test_id == test.pk
    assert run.test_snapshot["procedure"] == test.procedure
    assert run.result == ""


def test_withdraw_assessment_returns_it_to_the_executor_and_notifies_the_reviewer(assessment_setup, unit):
    from django.utils.translation import gettext

    assessment, manager, reviewer = assessment_setup
    assessment.risks.add(create_risk(unit, manager, code="WDR-RISK"))
    run = add_assessment_test(assessment, manager, create_test(assessment).pk)
    run.result = "PASS"
    run.save()
    submit_assessment(assessment, manager)
    assessment.refresh_from_db()
    assert assessment.state == AssessmentState.SUBMITTED

    with pytest.raises(ValidationError) as exc_info:
        withdraw_assessment(assessment, reviewer, reason="I am not the executor")
    assert gettext("Only the assigned assessor may withdraw the assessment.") in exc_info.value.messages

    with pytest.raises(ValidationError) as exc_info:
        withdraw_assessment(assessment, manager, reason="   ")
    assert gettext("Give the reason for the withdrawal.") in exc_info.value.messages

    withdraw_assessment(assessment, manager, reason="I need to review a piece of evidence")
    assessment.refresh_from_db()
    assert assessment.state == AssessmentState.RETURNED
    assert assessment.review_notes == ""
    assert AuditEvent.objects.filter(
        action="WORKFLOW_ASSESSMENT_WITHDRAW",
        object_id=str(assessment.pk),
        metadata__reason="I need to review a piece of evidence",
    ).exists()
    assert reviewer.notifications.filter(dedup_key__startswith="compliance-withdrawn").exists()

    with pytest.raises(ValidationError) as exc_info:
        withdraw_assessment(assessment, manager, reason="No longer submitted")
    assert gettext("Only submitted assessments can be withdrawn.") in exc_info.value.messages


def test_start_campaign_assigns_the_test_default_executor_when_eligible(catalog_factory, user_factory):
    release, control, _ = catalog_factory()
    owner = user_factory(role=Role.GOVERNANCE_MANAGER)
    designated = user_factory(role=Role.GOVERNANCE_MANAGER, username="designated.executor")
    program = ComplianceProgram.objects.create(code="DEFEXEC", name="Default executor")
    baseline, item = configured_baseline(program, release, control, owner)
    plan_execution(baseline=baseline)
    activate_baseline(baseline, owner)
    test = ControlTest.objects.create(
        program_control=item,
        name="Verify control",
        objective="Verify implementation",
        procedure="Inspect evidence",
        expected_result="Control implemented",
        default_executor=designated,
    )
    approve_test(test)
    campaign = start_campaign(
        program=program,
        name="Campaign with default executor",
        starts_on=timezone.localdate(),
        due_date=timezone.localdate() + timedelta(days=5),
        actor=owner,
    )
    assessment = campaign.assessments.get()
    assert assessment.executor == designated
    assert designated.notifications.filter(dedup_key=f"compliance-assigned:{assessment.pk}").exists()
    assert not owner.notifications.filter(dedup_key=f"compliance-assigned:{assessment.pk}").exists()


def test_start_campaign_falls_back_to_the_owner_when_the_default_executor_is_inactive(
    catalog_factory, user_factory
):
    release, control, _ = catalog_factory()
    owner = user_factory(role=Role.GOVERNANCE_MANAGER)
    designated = user_factory(role=Role.GOVERNANCE_MANAGER, username="inactive.executor")
    designated.is_active = False
    designated.save()
    program = ComplianceProgram.objects.create(code="DEFEXEC2", name="Inactive default executor")
    baseline, item = configured_baseline(program, release, control, owner)
    plan_execution(baseline=baseline)
    activate_baseline(baseline, owner)
    test = ControlTest.objects.create(
        program_control=item,
        name="Verify control",
        objective="Verify implementation",
        procedure="Inspect evidence",
        expected_result="Control implemented",
        default_executor=designated,
    )
    approve_test(test)
    campaign = start_campaign(
        program=program,
        name="Campaign with inactive default executor",
        starts_on=timezone.localdate(),
        due_date=timezone.localdate() + timedelta(days=5),
        actor=owner,
    )
    assessment = campaign.assessments.get()
    assert assessment.executor == owner


def test_assessment_withdraw_view_requires_reason_and_only_the_executor(client, assessment_setup, unit):
    assessment, manager, reviewer = assessment_setup
    assessment.risks.add(create_risk(unit, manager, code="WDRV-RISK"))
    run = add_assessment_test(assessment, manager, create_test(assessment).pk)
    run.result = "PASS"
    run.save()
    submit_assessment(assessment, manager)
    url = reverse("compliance:assessment-withdraw", args=[assessment.pk])
    detail_url = reverse("compliance:assessment-detail", args=[assessment.pk])

    client.force_login(reviewer)
    response = client.post(url, {"reason": "Improper attempt"})
    assert response.status_code == 302
    assessment.refresh_from_db()
    assert assessment.state == AssessmentState.SUBMITTED

    client.force_login(manager)
    response = client.get(detail_url)
    assert response.status_code == 200
    assert f'action="{url}"'.encode() in response.content or url.encode() in response.content

    response = client.post(url, {"reason": ""})
    assert response.status_code == 302
    assessment.refresh_from_db()
    assert assessment.state == AssessmentState.SUBMITTED

    response = client.post(url, {"reason": "I need to adjust the attached evidence"})
    assert response.status_code == 302
    assert without_analysis(response.url) == detail_url
    assessment.refresh_from_db()
    assert assessment.state == AssessmentState.RETURNED
    assert assessment.review_notes == ""

    response = client.get(detail_url)
    assert response.status_code == 200
    assert url.encode() not in response.content  # no longer SUBMITTED: button is gone


@pytest.mark.parametrize("api", [False, True])
def test_malformed_reviewer_id_on_procedure_submission_is_a_client_error(
    client, catalog_factory, user_factory, api
):
    from compliance.services.procedures import draft_revision

    release, control, _ = catalog_factory()
    manager = user_factory(role=Role.GOVERNANCE_MANAGER)
    program = ComplianceProgram.objects.create(code="REVIEWER", name="Reviewer lookup")
    _baseline, item = configured_baseline(program, release, control, manager)
    test = ControlTest.objects.create(
        program_control=item,
        name="Test",
        objective="Objective",
        procedure="Procedure",
        expected_result="Expected",
    )
    revision = draft_revision(test, manager)
    client.force_login(manager)
    client.raise_request_exception = False
    if api:
        response = client.post(
            f"/api/v1/management/compliance/procedure-revisions/{revision.pk}/submit/",
            {"reviewer": "abc"},
            content_type="application/json",
        )
        assert response.status_code == 400
        assert response.json()["error"]["detail"] == {"reviewer": "Select the reviewer."}
    else:
        response = client.post(
            reverse("compliance:test-revisions", args=[test.pk]),
            {"action": "submit", "revision": str(revision.pk), "reviewer": "abc"},
        )
        assert response.status_code == 200
        assert "Select the reviewer." in [str(message) for message in response.context["messages"]]
    revision.refresh_from_db()
    assert revision.state == "DRAFT"


@pytest.mark.parametrize("result", [ConformityResult.PARTIAL, ConformityResult.NONCONFORMING])
def test_deficient_assessment_without_failed_tests_requires_linked_risk(assessment_setup, unit, result):
    from compliance.services.evidence import create_evidence
    from compliance.services.workflow import assessment_submission_issues

    assessment, manager, _reviewer = assessment_setup
    run = add_assessment_test(assessment, manager, create_test(assessment).pk)
    run.result = "PASS"
    run.save()
    create_evidence(
        actor=manager,
        program=assessment.campaign.program,
        assessment=assessment,
        title="Evidence",
        upload=evidence_file("https://example.org/ev"),
    )
    assessment.result = result
    assessment.actual_maturity = 2 if result == ConformityResult.PARTIAL else 0
    assessment.justification = "Deficiency without failed test"
    assessment.save()

    issues = assessment_submission_issues(assessment)
    assert any("request risk triage" in str(issue) for issue in issues)
    with pytest.raises(ValidationError, match="request risk triage"):
        submit_assessment(assessment, manager)

    assessment.risks.add(create_risk(unit, manager, code=f"DEF-{result}"))
    submit_assessment(assessment, manager)
    assessment.refresh_from_db()
    assert assessment.state == AssessmentState.SUBMITTED


@pytest.mark.parametrize("test_result", ["PASS", "FAIL"])
def test_pending_reviews_keep_the_prior_risk_requirement(assessment_setup, test_result):
    assessment, manager, reviewer = assessment_setup
    run = add_assessment_test(assessment, manager, create_test(assessment).pk)
    run.result = test_result
    run.save()
    assessment.result = ConformityResult.NONCONFORMING
    assessment.actual_maturity = 0
    assessment.justification = "Deficiency submitted before the risk requirement changed"
    assessment.state = AssessmentState.SUBMITTED
    assessment.submitted_by = manager
    assessment.submitted_at = timezone.now()
    assessment.save()

    if test_result == "FAIL":
        with pytest.raises(ValidationError, match="Link at least one risk"):
            approve_assessment(assessment, reviewer)
    else:
        assessment = approve_assessment(assessment, reviewer)
        assert assessment.state == AssessmentState.APPROVED
        finding = assessment.findings.get()
        assert finding.risk_disposition == RiskDisposition.PENDING
        assert not finding.risks.exists()
