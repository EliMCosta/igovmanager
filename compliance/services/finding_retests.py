from django.db.models import Exists, F, OuterRef
from django.utils import timezone
from django.utils.translation import gettext

from compliance.models import (
    AssessmentState,
    ConformityResult,
    FindingAction,
    FindingActionStatus,
    FindingRetest,
    TestResult,
)
from core.issues import Issue


def approved_finding_retests():
    later_correction = FindingAction.objects.filter(
        finding_id=OuterRef("finding_id"),
        status=FindingActionStatus.COMPLETED,
        completed_at__gte=OuterRef("tested_at"),
    )
    return FindingRetest.objects.filter(
        ~Exists(later_correction),
        assessment__state=AssessmentState.APPROVED,
        assessment__approved_at__isnull=False,
        assessment__result__in=[
            ConformityResult.CONFORMS,
            ConformityResult.PARTIAL,
            ConformityResult.NONCONFORMING,
        ],
        assessment__campaign__program_id=F("finding__program_id"),
        tested_at__gt=F("corrected_at"),
        tested_at__lte=F("assessment__approved_at"),
        evidence__assessment_id=F("assessment_id"),
        evidence__reused_from__isnull=True,
        evidence__created_at__gte=F("tested_at"),
        result__in=TestResult.values,
    ).exclude(notes="")


def retest_evidence(assessment):
    return assessment.evidence.filter(reused_from__isnull=True)


def retest_submission_issues(assessment):
    from compliance.services.findings import finding_control_codes

    retest = getattr(assessment, "finding_retest", None)
    if retest is None:
        return []

    def issue(message):
        return Issue(message, anchor="assessment-retest")

    issues = []
    finding = retest.finding
    if assessment.program_control.control.code not in finding_control_codes(finding):
        issues.append(
            issue(
                gettext(
                    "This control no longer belongs to the finding. Remove this assessment and reopen the retest for the current controls."
                )
            )
        )
    actions = list(finding.actions.exclude(status=FindingActionStatus.CANCELLED))
    if any(action.status != FindingActionStatus.COMPLETED for action in actions):
        issues.append(
            issue(gettext("Complete the finding's corrective actions before recording the retest."))
        )
    cutoff = max((action.completed_at for action in actions if action.completed_at), default=None)
    now = timezone.now()
    if not retest.corrected_at or retest.corrected_at > now:
        issues.append(issue(gettext("Record when the correction was applied.")))
    if (
        not retest.tested_at
        or not retest.corrected_at
        or not retest.corrected_at < retest.tested_at <= now
        or (cutoff and retest.tested_at <= cutoff)
    ):
        issues.append(
            issue(
                gettext(
                    "The retest must take place after the correction and the recorded completion of its actions."
                )
            )
        )
    if retest.result not in TestResult.values or not retest.notes.strip():
        issues.append(
            issue(
                gettext(
                    "Record the procedure, sample, observed result and outcome of the test for this finding."
                )
            )
        )
    if assessment.result == ConformityResult.NOT_APPLICABLE or (
        assessment.result == ConformityResult.CONFORMS and retest.result == TestResult.FAIL
    ):
        issues.append(
            issue(
                gettext("The overall conclusion must be applicable and consistent with the finding retest.")
            )
        )
    evidence = retest.evidence
    if (
        not evidence
        or evidence.assessment_id != assessment.pk
        or evidence.reused_from_id
        or evidence.expired
        or (retest.tested_at and evidence.created_at < retest.tested_at)
    ):
        issues.append(
            issue(
                gettext(
                    "Link current evidence of this retest, recorded in this assessment after the test was performed."
                )
            )
        )
    return issues
