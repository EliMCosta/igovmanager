import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse

from compliance.models import (
    AssessmentState,
    ConformityResult,
)
from compliance.services.workflow import add_assessment_test
from tests.support import compliance_assessment_tests as assessment_cases
from tests.support.frontend import assert_references_resolve as assert_references_resolve
from tests.support.paths import REPO_ROOT as REPO_ROOT
from tests.support.risk_governance import create_risk as create_risk

catalog_factory = assessment_cases.catalog_factory


assessment_setup = assessment_cases.assessment_setup


@pytest.fixture
def execution(assessment_setup):
    assessment, owner, reviewer = assessment_setup
    run = add_assessment_test(assessment, owner, assessment_cases.create_test(assessment).pk)
    return assessment, run, owner, reviewer


def execution_data(run, **overrides):
    data = {
        "intent": "submit",
        "result": ConformityResult.CONFORMS,
        "actual_maturity": 3,
        "justification": "Sample verified",
        "tests-TOTAL_FORMS": 1,
        "tests-INITIAL_FORMS": 1,
        "tests-MAX_NUM_FORMS": 1000,
        "tests-0-id": str(run.pk),
        "tests-0-result": "PASS",
        "tests-0-notes": "Ten accounts verified",
    }
    data.update(overrides)
    return data


def submit_deficiency(client, execution, unit):
    assessment, run, owner, _ = execution
    risk = create_risk(unit, owner)
    client.force_login(owner)
    response = client.post(
        reverse("compliance:assessment-execute", args=[assessment.pk]),
        execution_data(
            run,
            result=ConformityResult.PARTIAL,
            risks=[risk.pk],
            **{
                "tests-0-result": "FAIL",
                "evidence-title": "Sample",
                "evidence-file": SimpleUploadedFile("sample.txt", b"Sample", content_type="text/plain"),
            },
        ),
    )
    assert response.status_code == 302
    assessment.refresh_from_db()
    assert assessment.state == AssessmentState.SUBMITTED
    return risk
