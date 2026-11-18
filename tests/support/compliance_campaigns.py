"""A running one-control campaign for compliance workflow tests."""

from datetime import timedelta

from django.utils import timezone

from compliance.models import ComplianceProgram
from compliance.services.programs import activate_baseline
from compliance.services.workflow import start_campaign
from core.models import Role
from tests.support.compliance import configured_baseline, evidence_file
from tests.support.planning_helpers import plan_execution
from tests.support.procedure_helpers import prepare_procedures


def running_campaign(catalog_factory, user_factory, unit):
    release, control, _ = catalog_factory()
    manager = user_factory(role=Role.GOVERNANCE_MANAGER)
    program = ComplianceProgram.objects.create(code="CAMP", name="Campaigns", unit=unit)
    baseline, item = configured_baseline(program, release, control, manager)
    plan_execution(baseline=baseline)
    activate_baseline(baseline, manager)
    prepare_procedures(program)
    today = timezone.localdate()
    campaign = start_campaign(
        program=program, name="C1", starts_on=today, due_date=today + timedelta(days=5), actor=manager
    )
    return manager, campaign, campaign.assessments.get()


def later_assessment(manager, first, result, *, finding=None):
    from compliance.models import ControlAssessment

    ControlAssessment.objects.filter(pk=first.pk).update(
        state="APPROVED", result="NONCONFORMING", approved_at=timezone.now() - timedelta(days=1)
    )
    type(first.campaign).objects.filter(pk=first.campaign_id).update(status="COMPLETED")
    today = timezone.localdate()
    second = start_campaign(
        program=first.campaign.program,
        name="C2",
        starts_on=today,
        due_date=today + timedelta(days=5),
        actor=manager,
        finding=finding,
    ).assessments.get()
    if finding:
        record_retest(second, manager, result="PASS" if result == "CONFORMS" else "FAIL")
    ControlAssessment.objects.filter(pk=second.pk).update(
        state="APPROVED", result=result, approved_at=timezone.now() + timedelta(seconds=5)
    )
    return second


def record_retest(assessment, executor, *, result="PASS"):
    from compliance.services.evidence import create_evidence

    retest = assessment.finding_retest
    retest.corrected_at = retest.finding.created_at
    retest.tested_at = timezone.now()
    retest.notes = "Repeated the check for the specific deficiency after the correction."
    retest.result = result
    retest.evidence = create_evidence(
        actor=executor,
        program=assessment.campaign.program,
        assessment=assessment,
        title="Sample from the finding retest",
        upload=evidence_file(f"https://example.org/retests/{assessment.pk}"),
    )
    retest.save()
    return retest
