from datetime import timedelta

import pytest
from django.core.exceptions import ValidationError
from django.utils import timezone

from compliance.models import AssessmentState, ComplianceProgram, EvidenceArtifact
from compliance.services.evidence import create_evidence, delete_evidence, reusable_evidence, reuse_evidence
from compliance.services.programs import activate_baseline
from compliance.services.workflow import start_campaign
from core.models import Role
from tests.support import compliance as compliance_cases
from tests.support.compliance import configured_baseline, evidence_file
from tests.support.planning_helpers import plan_execution
from tests.support.procedure_helpers import prepare_procedures

catalog_factory = compliance_cases.catalog_factory
pytestmark = pytest.mark.django_db


def _two_assessments(catalog_factory, user_factory, unit):
    release, control, _ = catalog_factory()
    manager = user_factory(role=Role.GOVERNANCE_MANAGER)
    program = ComplianceProgram.objects.create(code="REUSE", name="Reuse", unit=unit)
    baseline, _item = configured_baseline(program, release, control, manager)
    plan_execution(baseline=baseline)
    activate_baseline(baseline, manager)
    prepare_procedures(program)
    today = timezone.localdate()
    first = start_campaign(
        program=program, name="First", starts_on=today, due_date=today + timedelta(days=5), actor=manager
    ).assessments.get()
    evidence = create_evidence(
        actor=manager,
        program=program,
        assessment=first,
        title="Information security policy",
        upload=evidence_file("https://intranet.example/policy.pdf"),
        valid_until=today + timedelta(days=200),
    )
    type(first).objects.filter(pk=first.pk).update(
        state=AssessmentState.APPROVED, result="CONFORMS", approved_by=manager, approved_at=timezone.now()
    )
    type(first.campaign).objects.filter(pk=first.campaign_id).update(status="COMPLETED")
    second = start_campaign(
        program=program, name="Second", starts_on=today, due_date=today + timedelta(days=5), actor=manager
    ).assessments.get()
    return manager, evidence, second


def test_program_evidence_can_be_reused_without_uploading_again(catalog_factory, user_factory, unit):
    manager, evidence, second = _two_assessments(catalog_factory, user_factory, unit)
    assert list(reusable_evidence(second)) == [evidence]

    copy = reuse_evidence(actor=manager, assessment=second, source=evidence)
    assert (copy.sha256, copy.url, copy.reused_from_id) == (evidence.sha256, evidence.url, evidence.pk)
    assert list(reusable_evidence(second)) == []
    with pytest.raises(ValidationError):
        delete_evidence(actor=manager, evidence=evidence)
    delete_evidence(actor=manager, evidence=copy)
    assert EvidenceArtifact.objects.filter(pk=evidence.pk).exists()


def test_expired_evidence_is_not_offered_or_reused(catalog_factory, user_factory, unit):
    manager, evidence, second = _two_assessments(catalog_factory, user_factory, unit)
    EvidenceArtifact.objects.filter(pk=evidence.pk).update(
        valid_until=timezone.localdate() - timedelta(days=1)
    )
    evidence.refresh_from_db()
    assert evidence.expired
    assert list(reusable_evidence(second)) == []
    with pytest.raises(ValidationError):
        reuse_evidence(actor=manager, assessment=second, source=evidence)


def test_reuse_skips_superseded_and_unreviewed_evidence_and_duplicates(catalog_factory, user_factory, unit):
    manager, evidence, second = _two_assessments(catalog_factory, user_factory, unit)
    copy = reuse_evidence(actor=manager, assessment=second, source=evidence)
    with pytest.raises(ValidationError):
        reuse_evidence(actor=manager, assessment=second, source=evidence)
    # A copy never appears as a second offer, and reusing it links back to the original.
    type(second).objects.filter(pk=second.pk).update(state=AssessmentState.APPROVED)
    assert list(reusable_evidence(second)) == []
    assert EvidenceArtifact.objects.filter(reused_from=evidence).get() == copy

    # Written directly: the first campaign is closed, so save() would refuse new evidence.
    (newer,) = EvidenceArtifact.objects.bulk_create(
        [
            EvidenceArtifact(
                program=evidence.program,
                assessment=evidence.assessment,
                kind=evidence.kind,
                title="Policy v2",
                url="https://intranet.example/policy-v2.pdf",
                sha256="b" * 64,
                uploaded_by=manager,
                supersedes=evidence,
            )
        ]
    )
    type(second.campaign).objects.filter(pk=second.campaign_id).update(status="COMPLETED")
    today = timezone.localdate()
    third = start_campaign(
        program=evidence.program,
        name="Third",
        starts_on=today,
        due_date=today + timedelta(days=5),
        actor=manager,
    ).assessments.get()
    assert list(reusable_evidence(third)) == [newer]
    with pytest.raises(ValidationError):
        reuse_evidence(actor=manager, assessment=third, source=evidence)


def test_expired_evidence_does_not_support_a_conforming_result(catalog_factory, user_factory, unit):
    from compliance.services.workflow import assessment_submission_issues

    manager, evidence, second = _two_assessments(catalog_factory, user_factory, unit)
    copy = reuse_evidence(actor=manager, assessment=second, source=evidence)
    second.result = "CONFORMS"
    EvidenceArtifact.objects.filter(pk=copy.pk).update(valid_until=timezone.localdate() - timedelta(days=1))
    with_expired = assessment_submission_issues(second)
    EvidenceArtifact.objects.filter(pk=copy.pk).update(valid_until=None)
    assert len(with_expired) == len(assessment_submission_issues(second)) + 1


def test_reused_evidence_is_saved_with_the_unsaved_draft_in_one_submit(
    client, catalog_factory, user_factory, unit
):
    from django.urls import reverse

    from tests.support.compliance_streamlined import execution_data

    manager, evidence, second = _two_assessments(catalog_factory, user_factory, unit)
    client.force_login(manager)
    url = reverse("compliance:assessment-execute", args=[second.pk])
    assert f'name="reuse_evidence" value="{evidence.pk}"' in client.get(url).content.decode()

    response = client.post(
        url,
        execution_data(
            second.test_runs.get(),
            intent="save",
            justification="Typed before reusing",
            reuse_evidence=[str(evidence.pk)],
        ),
    )

    assert response.status_code == 302
    second.refresh_from_db()
    assert second.justification == "Typed before reusing"
    assert second.evidence.get().reused_from_id == evidence.pk
