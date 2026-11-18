"""Keep guidance optional and saved-draft correction actionable without duplicate warnings."""

import pytest
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse

from tests.support.compliance_streamlined import assessment_setup as _assessment_setup
from tests.support.compliance_streamlined import catalog_factory as _catalog_factory
from tests.support.compliance_streamlined import execution as _execution
from tests.support.compliance_streamlined import execution_data
from tests.support.frontend import Elements

catalog_factory = _catalog_factory
assessment_setup = _assessment_setup
execution = _execution
pytestmark = [pytest.mark.django_db, pytest.mark.locale("en")]


def test_saved_draft_lists_each_prerequisite_once_and_links_to_its_section(client, execution):
    assessment, run, owner, _ = execution
    client.force_login(owner)
    response = client.post(
        reverse("compliance:assessment-execute", args=[assessment.pk]),
        execution_data(
            run,
            result="",
            actual_maturity="",
            justification="Keep the typed explanation",
            **{
                "tests-0-result": "",
                "evidence-title": "Retained evidence",
                "evidence-file": SimpleUploadedFile("sample.txt", b"Sample", content_type="text/plain"),
            },
        ),
        follow=True,
    )
    assert response.status_code == 200
    assessment.refresh_from_db()
    assert assessment.state == "IN_PROGRESS"
    assert assessment.justification == "Keep the typed explanation"
    assert assessment.evidence.count() == 1
    assert not response.context["form"].is_bound
    assert "Draft saved." in response.text
    assert len(response.context["submission_issues"]) == 2
    elements = Elements(response.text).elements
    ids = {attrs["id"] for _, attrs in elements if "id" in attrs}
    for issue in response.context["submission_issues"]:
        assert response.text.count(str(issue)) == 1
        assert issue.anchor in ids
        assert any(tag == "a" and attrs.get("href") == f"#{issue.anchor}" for tag, attrs in elements)


def test_missing_evidence_has_an_actionable_correction_destination(client, execution):
    assessment, run, owner, _ = execution
    client.force_login(owner)
    response = client.post(
        reverse("compliance:assessment-execute", args=[assessment.pk]),
        execution_data(run),
        follow=True,
    )
    assert response.status_code == 200
    assert assessment.evidence.count() == 0
    assert 'href="#assessment-evidence"' in response.text
    assert 'id="assessment-evidence"' in response.text
    assessment.refresh_from_db()
    assert assessment.state == "IN_PROGRESS"


def test_submission_state_error_remains_visible_alongside_prerequisites(client, execution, monkeypatch):
    assessment, run, owner, _ = execution
    client.force_login(owner)

    def campaign_closed(*args, **kwargs):
        raise ValidationError("The campaign is not running.")

    monkeypatch.setattr("compliance.views.submit_assessment", campaign_closed)
    response = client.post(
        reverse("compliance:assessment-execute", args=[assessment.pk]),
        execution_data(run, result="", actual_maturity=""),
        follow=True,
    )
    assert response.status_code == 200
    assert "The campaign is not running." in response.text
    assert 'href="#assessment-conclusion"' in response.text
    assert "Draft saved." not in response.text
    assessment.refresh_from_db()
    assert assessment.justification == "Sample verified"


def test_read_only_planning_keeps_navigation_and_optional_roadmap(client, planning_case):
    manager, _, _, _, _, revision, _ = planning_case
    type(revision).objects.filter(pk=revision.pk).update(state="APPROVED")
    type(revision.plan).objects.filter(pk=revision.plan_id).update(current_revision=revision)
    client.force_login(manager)
    response = client.get(
        reverse("management:planning-tactical-detail", args=[revision.plan_id]),
        {"revision": revision.pk, "tab": "overview"},
    )
    assert response.status_code == 200
    roadmap = next(
        attrs
        for tag, attrs in Elements(response.text).elements
        if tag == "details" and "planning-roadmap" in attrs.get("class", "").split()
    )
    assert "open" not in roadmap
    assert response.text.index('aria-label="Planning phases"') < response.text.index('id="planning-progress"')
    assert "Commitments and PDCA" in response.text
    assert response.context["revision"].pk == revision.pk
