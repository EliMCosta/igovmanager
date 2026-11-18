from datetime import timedelta
from uuid import uuid4

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse
from django.utils import timezone

from compliance.models import AssessmentState, ComplianceProgram, ComplianceReport, SCFCatalogRelease
from compliance.services.dashboard import compliance_posture
from compliance.services.evidence import create_evidence
from compliance.services.programs import activate_baseline
from compliance.services.workflow import add_assessment_test, start_campaign
from core.models import Role
from tests.support.compliance import configured_baseline, evidence_file
from tests.support.compliance_assessment_tests import create_test
from tests.support.planning_helpers import plan_execution

pytestmark = pytest.mark.django_db
API = "/api/v1/management/compliance"


@pytest.fixture
def scf_assessment(user_factory):
    release = SCFCatalogRelease.objects.get(is_builtin=True, version="2026.3")
    control = release.controls.get(code="GOV-01")
    executor = user_factory(role=Role.GOVERNANCE_MANAGER)
    reviewer = user_factory(role=Role.COMPLIANCE_MANAGER)
    program = ComplianceProgram.objects.create(code="AO", name="SCF assessment objectives")
    baseline, _ = configured_baseline(program, release, control, executor)
    plan_execution(baseline=baseline)
    activate_baseline(baseline, executor)
    today = timezone.localdate()
    campaign = start_campaign(
        program=program,
        name="SCF objectives",
        starts_on=today,
        due_date=today + timedelta(days=7),
        actor=executor,
        reviewer=reviewer,
    )
    return campaign.assessments.get(), executor, reviewer


def test_objectives_label_each_test_and_preserve_independent_selections(client, scf_assessment):
    assessment, executor, _ = scf_assessment
    runs = [
        assessment.test_runs.create(test_snapshot={"name": name})
        for name in ("Check privileges", "Check authorizations")
    ]
    first, second = (str(run.pk) for run in runs)
    objectives = assessment.snapshot["assessment_objectives"]
    assessment.objective_results = [
        {"code": objectives[0]["code"], "methods": ["EXAMINE"], "test_executions": [first, second]},
        {"code": objectives[1]["code"], "methods": [], "test_executions": [second]},
    ]
    assessment.save(update_fields=["objective_results"])
    client.force_login(executor)
    page = client.get(reverse("compliance:assessment-execute", args=[assessment.pk]))
    fields = [form["sources"] for form in page.context["objective_forms"]]
    for field in fields:
        choices = dict(field.field.choices)
        assert choices[first] == "Test: Check privileges"
        assert choices[second] == "Test: Check authorizations"
        assert choices["EXAMINE"] == "Examination"
        assert choices["INTERVIEW"] == "Interview"
    assert fields[0].value() == ["EXAMINE", first, second]
    assert fields[1].value() == [second]
    assert fields[2].value() == []


def test_web_exam_and_interview_assessment_without_tests_can_be_returned_and_approved(client, scf_assessment):
    assessment, executor, reviewer = scf_assessment
    objectives = assessment.snapshot["assessment_objectives"]
    assert [objective["code"] for objective in objectives] == [f"GOV-01_A0{i}" for i in range(1, 6)]
    client.force_login(executor)
    execute = reverse("compliance:assessment-execute", args=[assessment.pk])
    detail = reverse("compliance:assessment-detail", args=[assessment.pk])
    page = client.get(execute)
    assert "Examination record" in page.text and "Interview record" in page.text
    assert objectives[0]["code"] in page.text
    assert not assessment.test_runs.exists()
    data = {
        "examination_notes": "Examined the published policy and revision history.",
        "interview_notes": "The control owner explained the distribution process on 9 November.",
        "result": "CONFORMS",
        "actual_maturity": 3,
        "tests-TOTAL_FORMS": 0,
        "tests-INITIAL_FORMS": 0,
        "evidence-title": "Published policy and review history",
        "evidence-file": SimpleUploadedFile("policy.txt", b"Published policy", content_type="text/plain"),
        "intent": "submit",
    }
    assert client.post(execute, data).status_code == 302
    assessment.refresh_from_db()
    assert assessment.state == AssessmentState.IN_PROGRESS
    assert assessment.evidence.count() == 1
    assert "Record and justify the result for these SCF objectives" in client.get(execute).text

    data = {key: value for key, value in data.items() if not key.startswith("evidence-")}
    for index, objective in enumerate(objectives):
        prefix = f"objective-{objective['code']}"
        data[f"{prefix}-result"] = "MET"
        data[f"{prefix}-notes"] = f"Observed support for {objective['code']}."
        data[f"{prefix}-sources"] = "INTERVIEW" if index == 2 else "EXAMINE"
    assert client.post(execute, data).status_code == 302
    assessment.refresh_from_db()
    assert assessment.state == AssessmentState.SUBMITTED
    assert len(assessment.objective_results) == len(objectives)
    assert not assessment.test_runs.exists()

    client.force_login(reviewer)
    page = client.get(detail)
    assert data["examination_notes"] in page.text and data["interview_notes"] in page.text
    assert "Observed support for GOV-01_A03." in page.text
    returned = reverse("compliance:assessment-review", args=[assessment.pk, "return"])
    assert (
        client.post(
            returned, {"section": "objectives", "notes": "Identify the edition reviewed."}
        ).status_code
        == 302
    )
    client.force_login(executor)
    assert "#assessment-objectives" in client.get(execute).text
    data["objective-GOV-01_A01-notes"] = "Examined the 2026 edition."
    data["intent"] = "save"
    assert client.post(execute, data).status_code == 302
    sections = client.get(execute).context["return_context"]["sections"]
    assert [section["key"] for section in sections if section["changed"]] == ["objectives"]
    data["intent"] = "submit"
    assert client.post(execute, data).status_code == 302
    client.force_login(reviewer)
    approved = reverse("compliance:assessment-review", args=[assessment.pk, "approve"])
    assert client.post(approved).status_code == 302
    assessment.refresh_from_db()
    assert assessment.state == AssessmentState.APPROVED
    assert assessment.snapshot["assessment_objectives"] == objectives
    client.force_login(executor)
    assert client.post(execute, data).status_code == 403
    client.force_login(reviewer)
    report = client.post(f"{API}/assessments/{assessment.pk}/rta/")
    assert report.status_code == 201
    rows = ComplianceReport.objects.get(pk=report.json()["report"]).snapshot["rows"]
    assert ["Examination", data["examination_notes"], "", ""] in rows
    assert any(row[0] == "GOV-01_A01" and row[2] == "Met" and "2026 edition" in row[3] for row in rows)


@pytest.mark.parametrize("planned_test", [False, True])
def test_api_justified_not_applicable_assessment_needs_no_tests_or_objective_grading(
    client, scf_assessment, planned_test
):
    assessment, executor, reviewer = scf_assessment
    client.force_login(executor)
    url = f"{API}/assessments/{assessment.pk}/"
    assert client.patch(url, {"result": "NOT_APPLICABLE"}, content_type="application/json").status_code == 200
    assert client.post(f"{url}submit/").status_code == 400
    reason = {"justification": "The control is outside the defined assessment boundary."}
    assert client.patch(url, reason, content_type="application/json").status_code == 200
    if planned_test:
        run = add_assessment_test(assessment, executor, create_test(assessment).pk)
        assert run.reference_label == "Verify access"
        assert client.post(f"{url}submit/").status_code == 400
        assert (
            client.patch(
                f"{API}/test-executions/{run.pk}/",
                {"skip_reason": reason["justification"]},
                content_type="application/json",
            ).status_code
            == 200
        )
    assert client.post(f"{url}submit/").status_code == 200
    client.force_login(reviewer)
    response = client.post(f"{url}approve/")
    assert response.status_code == 200
    assert response.json()["state"] == "APPROVED"
    assert response.json()["actual_maturity"] is None
    assert response.json()["objective_results"] == []
    assert [item["skip_reason"] for item in response.json()["tests"]] == (
        [reason["justification"]] if planned_test else []
    )
    posture = compliance_posture([assessment.campaign.program])
    assert posture["evaluated_count"] == 1
    assert posture["maturity"] == {"current": None, "target": None}


def test_api_validates_objective_scope_test_support_and_conclusion(client, scf_assessment):
    assessment, executor, reviewer = scf_assessment
    test = create_test(assessment)
    run = add_assessment_test(assessment, executor, test.pk)
    other_run = add_assessment_test(assessment, executor, create_test(assessment).pk)
    run_label = f"{test.name} · {str(run.pk)[:8]}"
    other_label = f"{test.name} · {str(other_run.pk)[:8]}"
    create_evidence(
        actor=executor,
        program=assessment.campaign.program,
        assessment=assessment,
        title="Test record",
        upload=evidence_file("https://example.org/run"),
    )
    client.force_login(executor)
    execute = reverse("compliance:assessment-execute", args=[assessment.pk])
    page = client.get(execute)
    assert "Expected result" in page.text
    assert run.test_snapshot["expected_result"] in page.text
    sources = dict(page.context["objective_forms"][0].fields["sources"].choices)
    assert sources[str(run.pk)] == f"Test: {run_label}"
    assert sources[str(other_run.pk)] == f"Test: {other_label}"
    url = f"{API}/assessments/{assessment.pk}/"
    test_url = f"{API}/test-executions/{run.pk}/"
    for rows in (
        [{"result": "MET"}],
        [{"code": "GOV-02_A01", "result": "MET"}],
        [{"code": "GOV-01_A01", "test_executions": [str(uuid4())]}],
        [{"code": "GOV-01_A01"}, {"code": "GOV-01_A01"}],
    ):
        response = client.patch(url, {"objective_results": rows}, content_type="application/json")
        assert response.status_code == 400
    response = client.patch(
        test_url, {"result": "PASS", "skip_reason": "Out of scope."}, content_type="application/json"
    )
    assert response.status_code == 400
    assert (
        client.patch(
            test_url, {"skip_reason": "Sample unavailable."}, content_type="application/json"
        ).status_code
        == 200
    )
    assert (
        client.patch(
            f"{API}/test-executions/{other_run.pk}/",
            {"skip_reason": "Covered by the other sample."},
            content_type="application/json",
        ).status_code
        == 200
    )
    outcomes = [
        {
            "code": objective["code"],
            "result": "MET",
            "notes": "Observed evidence for the criterion.",
            "test_executions": [str(run.pk)],
        }
        for objective in assessment.snapshot["assessment_objectives"]
    ]
    data = {"result": "CONFORMS", "actual_maturity": 3, "objective_results": outcomes}
    response = client.patch(url, data, content_type="application/json")
    assert response.status_code == 200
    assert response.json()["objective_results"][0]["test_executions"] == [str(run.pk)]
    assert client.post(f"{url}submit/").status_code == 400
    assert (
        client.patch(
            test_url, {"result": "PASS", "skip_reason": ""}, content_type="application/json"
        ).status_code
        == 200
    )
    outcomes[0]["result"] = "NOT_MET"
    assert client.patch(url, data, content_type="application/json").status_code == 200
    response = client.post(f"{url}submit/")
    assert response.status_code == 400
    assert "Reconcile the overall conclusion" in response.text
    outcomes[0]["result"] = "MET"
    assert client.patch(url, data, content_type="application/json").status_code == 200
    assert client.post(f"{url}submit/").status_code == 200
    assert client.patch(test_url, {"result": "FAIL"}, content_type="application/json").status_code == 403
    client.force_login(reviewer)
    page = client.get(reverse("compliance:assessment-detail", args=[assessment.pk]))
    assert run_label in page.text and other_label in page.text
    assert page.context["objective_rows"][0]["sources"] == [run_label]
    assert client.post(f"{url}approve/").status_code == 200
    report = client.post(f"{url}rta/")
    assert report.status_code == 201
    rows = {row[0]: row for row in ComplianceReport.objects.get(pk=report.json()["report"]).snapshot["rows"]}
    assert rows[run_label][2] == "Pass"
    assert rows[other_label][2] == "Not run"
    assert rows[outcomes[0]["code"]][3] == f"{outcomes[0]['notes']}\n{run_label}"
