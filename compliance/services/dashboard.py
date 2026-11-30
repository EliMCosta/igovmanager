from __future__ import annotations

from collections import Counter, defaultdict
from datetime import date
from urllib.parse import urlencode

from django.db import models
from django.db.models import Case, Count, Exists, F, OuterRef, Q, Value, When, prefetch_related_objects
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext, pgettext_lazy

from compliance.lifecycle import archived, operational
from compliance.models import (
    CLOSED_ACTION_STATUSES,
    CLOSED_ASSESSMENT_STATES,
    AssessmentState,
    CampaignStatus,
    ComplianceFinding,
    ComplianceProgram,
    ConformityResult,
    ControlAssessment,
    ControlException,
    ControlTest,
    DeadlineExtensionStatus,
    DiligenceExtensionStatus,
    DiligenceResponseStatus,
    ExceptionStatus,
    ExecutionMode,
    ExternalAuditDiligenceExtension,
    ExternalAuditDiligenceResponse,
    ExternalAuditDiligenceStatus,
    FindingAction,
    FindingDeadlineExtension,
    FindingResponse,
    FindingResponseStatus,
    ProgramControl,
    ProgramStatus,
    ResponsibilityKind,
)
from compliance.permissions import (
    authorized_programs,
    can_coordinate_findings,
    can_review_program,
    review_queue_assessments,
    scoped_assessments,
    scoped_external_audit_diligences,
    scoped_findings,
    scoped_programs,
)
from core.forms import person_label
from core.holders import held_by_q, holder_label, unassigned_q
from core.localization import localized_date
from core.models import CapabilityCode, RoleAssignment
from core.permissions import has_action_capability


def latest_approved_assessments(controls, queryset=None) -> dict:
    """Map each effective control to (latest approved assessment, inherited, earlier revision).

    Activating a baseline revision creates new ProgramControl rows, but a result approved
    under an earlier revision of the same program and SCF control still stands until the
    control is retested. The newest approval under the control's own revision or an
    earlier one wins, so this agrees with the "latest approved" list and never reaches a
    newer parent revision a unit has not adopted. Central controls read the parent
    program the same way. The third item is the revision number the result was approved
    under when it is not the one the control reads, so pages can say "assessed under rN".
    """
    controls = list(controls)
    if not controls:
        return {}
    queryset = queryset if queryset is not None else ControlAssessment.objects.all()

    def source_revision(item):
        central = item.execution_mode == ExecutionMode.CENTRAL and item.baseline.parent_revision_id
        return item.baseline.parent_revision if central else item.baseline

    from compliance.services.scf_equivalence import equivalent_control_ancestors

    ancestors = equivalent_control_ancestors([item.control for item in controls])
    ancestor_ids = set().union(*ancestors.values())
    targets = {item.pk: source_revision(item) for item in controls}
    from django.db import connection

    candidates = queryset.filter(
        Q(program_control__control__code__in={item.control.code for item in controls})
        | Q(program_control__control_id__in=ancestor_ids),
        state=AssessmentState.APPROVED,
        program_control__baseline__program_id__in={revision.program_id for revision in targets.values()},
    ).select_related("campaign__program", "program_control__baseline", "program_control__control")
    if connection.vendor == "postgresql":
        # Keep only the newest approved assessment per (program, control, baseline revision) in SQL.
        candidates = candidates.order_by(
            "program_control__baseline__program_id",
            "program_control__control_id",
            "program_control__baseline__revision",
            F("approved_at").desc(nulls_last=True),
            "-pk",
        ).distinct(
            "program_control__baseline__program_id",
            "program_control__control_id",
            "program_control__baseline__revision",
        )
    else:
        candidates = candidates.order_by("-approved_at", "-pk")
    by_code = defaultdict(list)
    by_control = defaultdict(list)
    for assessment in candidates:
        assessed = assessment.program_control
        by_code[(assessed.baseline.program_id, assessed.control.code)].append(assessment)
        by_control[(assessed.baseline.program_id, assessed.control_id)].append(assessment)
    result = {}
    for item in controls:
        revision = targets[item.pk]
        results = by_code[(revision.program_id, item.control.code)].copy()
        for control_id in ancestors[item.control_id] - {item.control_id}:
            results.extend(by_control[(revision.program_id, control_id)])
        assessment = max(
            (
                candidate
                for candidate in results
                if candidate.program_control.baseline.revision <= revision.revision
            ),
            key=lambda candidate: (candidate.approved_at, candidate.pk),
            default=None,
        )
        if assessment is None:
            continue
        assessed = assessment.program_control.baseline
        result[item.pk] = (
            assessment,
            revision is not item.baseline,
            assessed.revision if assessed.pk != revision.pk else None,
        )
    return result


def effective_control_rows(programs) -> list[dict]:
    """Return effective controls and the exact approved result used by dashboards."""

    controls = list(
        ProgramControl.objects.filter(baseline__current_for_programs__in=programs)
        .select_related("baseline__program__unit", "baseline__parent_revision", "control")
        .prefetch_related("exceptions", "responsibilities__user")
        .annotate(
            has_reused_procedure=Exists(
                ControlTest.objects.filter(
                    program_control_id=OuterRef("pk"), active=True, approved_revision__isnull=False
                ).exclude(approved_revision__test_id=F("pk"))
            ),
            test_count=Count("tests", distinct=True),
            approved_test_count=Count(
                "tests",
                filter=Q(tests__active=True, tests__approved_revision__state="APPROVED"),
                distinct=True,
            ),
            active_test_count=Count("tests", filter=Q(tests__active=True), distinct=True),
        )
    )
    from compliance.services.procedures import approved_tests

    reused = [item for item in controls if item.has_reused_procedure]
    if reused:
        prefetch_related_objects(
            reused,
            "tests__approved_revision__test__program_control",
            "tests__reuses",
            "services",
            "processes",
            "contracts",
            "products",
            "applications",
            "configuration_items",
        )
    for item in reused:
        item.approved_test_count = len(approved_tests(item))
    latest = latest_approved_assessments(controls)
    # A unit doesn't schedule its CENTRAL controls: the parent row it adopted carries their cycle,
    # read here so a copy left behind when the parent retested isn't reported as due.
    central_due = {
        (baseline_id, control_id): next_due
        for baseline_id, control_id, next_due in ProgramControl.objects.filter(
            baseline_id__in={item.baseline.parent_revision_id for item in controls},
            control_id__in={
                item.control_id for item in controls if item.execution_mode == ExecutionMode.CENTRAL
            },
        ).values_list("baseline_id", "control_id", "next_due")
    }

    responsibility_users = {
        responsibility.user_id
        for control in controls
        for responsibility in control.responsibilities.all()
        if responsibility.user.is_active
    }
    valid_assignment_scopes = defaultdict(set)
    for user_id, unit_id in RoleAssignment.objects.filter(
        user_id__in=responsibility_users,
        role__active=True,
    ).values_list("user_id", "unit_id"):
        valid_assignment_scopes[user_id].add(str(unit_id) if unit_id else "")

    today = timezone.localdate()
    rows = []
    for item in controls:
        source_names = sorted({origin.get("source") for origin in item.origins if origin.get("source")})
        origin_labels = []
        for origin in item.origins:
            label = origin.get("source") or origin.get("reference")
            if not label and origin.get("type") == "DIRECT":
                label = gettext("Direct inclusion")
            elif not label and origin.get("type") == "INHERITED":
                label = gettext("Inherited organizational baseline")
            if label and label not in origin_labels:
                origin_labels.append(label)
        effective_exception = next(
            (exception for exception in item.exceptions.all() if exception.effective),
            None,
        )
        assessment, inherited_assessment, assessed_revision = latest.get(item.pk, (None, False, None))

        valid_kinds = set()
        unit_scope = str(item.baseline.program.unit_id) if item.baseline.program.unit_id else ""
        for responsibility in item.responsibilities.all():
            user = responsibility.user
            if not user.is_active:
                continue
            scopes = valid_assignment_scopes[user.pk]
            if "" in scopes or unit_scope in scopes:
                valid_kinds.add(responsibility.responsibility)

        effective_assessment = None if effective_exception else assessment
        next_due = item.next_due
        if item.execution_mode == ExecutionMode.CENTRAL and item.baseline.parent_revision_id:
            next_due = central_due.get((item.baseline.parent_revision_id, item.control_id), next_due)
        rows.append(
            {
                "program_control": item,
                "program": item.baseline.program,
                "control": item.control,
                "classification": item.classification,
                "sources": source_names,
                "origins": origin_labels,
                "assessment": effective_assessment,
                "latest_assessment": assessment,
                "inherited_assessment": inherited_assessment,
                "assessed_revision": assessed_revision,
                "result": effective_assessment.result if effective_assessment else "",
                "actual_maturity": (effective_assessment.actual_maturity if effective_assessment else None),
                "target_maturity": item.target_maturity,
                "exception": effective_exception,
                "test_count": item.test_count,
                "approved_test_count": item.approved_test_count,
                "active_test_count": item.active_test_count,
                "retest_due": bool(next_due and next_due < today),
                "rasci_gap": not {
                    ResponsibilityKind.RESPONSIBLE,
                    ResponsibilityKind.ACCOUNTABLE,
                }.issubset(valid_kinds),
            }
        )
    return rows


def included_in_maturity_averages(row) -> bool:
    return (
        row["assessment"] is not None
        and not row["retest_due"]
        and row["result"] != ConformityResult.NOT_APPLICABLE
        and row["actual_maturity"] is not None
        and row["target_maturity"] is not None
    )


def compliance_posture(programs) -> dict:
    rows = effective_control_rows(programs)
    classification = defaultdict(lambda: {"total": 0, "evaluated": 0, "results": defaultdict(int)})
    source_results = defaultdict(lambda: {"total": 0, "evaluated": 0, "results": defaultdict(int)})
    maturity_current = []
    maturity_target = []
    for row in rows:
        classification[row["classification"]]["total"] += 1
        for source in row["sources"]:
            source_results[source]["total"] += 1
        # A control whose retest is due still shows its last approved result on the row,
        # but it does not count as "current" here: it is excluded from evaluated/coverage
        # and tallied separately in retest_due_count instead, so totals still add up
        # (evaluated + retest_due + pending == control_count).
        if not row["assessment"] or row["retest_due"]:
            continue
        classification[row["classification"]]["evaluated"] += 1
        classification[row["classification"]]["results"][row["result"]] += 1
        for source in row["sources"]:
            source_results[source]["evaluated"] += 1
            source_results[source]["results"][row["result"]] += 1
        if included_in_maturity_averages(row):
            maturity_current.append(row["actual_maturity"])
            maturity_target.append(row["target_maturity"])

    evaluated = sum(1 for row in rows if row["assessment"] and not row["retest_due"])
    retest_due_count = sum(1 for row in rows if row["assessment"] and row["retest_due"])
    return {
        "rows": rows,
        "control_count": len(rows),
        "evaluated_count": evaluated,
        "retest_due_count": retest_due_count,
        "coverage": round(evaluated * 100 / len(rows)) if rows else 0,
        "classification_rows": [
            {"name": name, **values, "results": dict(values["results"])}
            for name, values in sorted(classification.items())
        ],
        "source_rows": [
            {"name": name, **values, "results": dict(values["results"])}
            for name, values in sorted(source_results.items())
        ],
        "maturity": {
            "current": sum(maturity_current) / len(maturity_current) if maturity_current else None,
            "target": sum(maturity_target) / len(maturity_target) if maturity_target else None,
        },
        "controls_without_tests": sum(1 for row in rows if row["test_count"] == 0),
        "rasci_gap_count": sum(1 for row in rows if row["rasci_gap"]),
    }


def _filtered_url(route_name: str, **filters) -> str:
    query = urlencode({key: value for key, value in filters.items() if value not in {None, ""}})
    url = reverse(route_name)
    return f"{url}?{query}" if query else url


def program_summary(program) -> list[dict]:
    """A few figures of the program, each opening the existing list that explains it."""
    if archived(program):
        search = {"q": program.code, "program_archived": "true"}
        return [
            {
                "label": gettext("Campaigns"),
                "value": program.campaigns.count(),
                "url": _filtered_url("compliance:campaign-list", **search),
            },
            {
                "label": gettext("External audits"),
                "value": program.external_audit_engagements.count(),
                "url": _filtered_url("compliance:external-audit-engagement-list", **search),
            },
            {
                "label": gettext("Findings"),
                "value": ComplianceFinding.objects.filter(program=program).count(),
                "url": _filtered_url("compliance:finding-list", **search),
            },
        ]
    posture = compliance_posture(ComplianceProgram.objects.filter(pk=program.pk))
    # ponytail: the lists filter by a code search, so a code contained in another program's also matches it.
    search = {"q": program.code}
    overdue = (
        ControlAssessment.objects.filter(
            campaign__program=program,
            campaign__status=CampaignStatus.ACTIVE,
            due_date__lt=timezone.localdate(),
        )
        .exclude(state__in=CLOSED_ASSESSMENT_STATES)
        .count()
    )
    return [
        {
            "label": gettext("Running campaigns"),
            "value": program.campaigns.filter(status=CampaignStatus.ACTIVE).count(),
            "url": _filtered_url("compliance:campaign-list", status=CampaignStatus.ACTIVE, **search),
        },
        {
            "label": gettext("Approved coverage"),
            "value": f"{posture['coverage']}%",
            "url": _filtered_url("compliance:effective-control-list", evaluation="evaluated", **search),
            "is_coverage": True,
            "evaluated": posture["evaluated_count"],
            "total": posture["control_count"],
        },
        {
            "label": gettext("Overdue assessments"),
            "value": overdue,
            "url": _filtered_url("compliance:assessment-list", focus="overdue", **search),
        },
        {
            "label": gettext("Open findings"),
            "value": pending_finding_followups(ComplianceFinding.objects.filter(program=program)).count(),
            "url": _filtered_url("compliance:tracking-list", type="finding", **search),
        },
        {
            "label": gettext("Exceptions awaiting decision"),
            "value": ControlException.objects.filter(
                program_control__baseline__program=program, status=ExceptionStatus.REQUESTED
            ).count(),
            "url": "#program-exceptions",
        },
    ]


def program_next_action(
    program, *, draft, active_campaigns: int, can_act: bool, exceptions_to_decide=()
) -> dict | None:
    """The program's next step: its baseline revision, then campaigns that assess it.

    ``exceptions_to_decide`` are the requests the reader decides: they are linked to their card.
    """
    from core.issues import Issue

    if program.status == ProgramStatus.ARCHIVED:
        return None
    page = reverse("compliance:program-detail", args=[program.pk])
    decisions = []
    for item in exceptions_to_decide:
        issue = Issue(
            gettext("Decide exception request: %(code)s") % {"code": item.program_control.control.code},
            url=f"{page}#exception-{item.pk}",
        )
        issue.linked = True
        decisions.append(issue)
    result = {"responsible": gettext("Program managers"), "can_act": can_act, "step": 1, "pending": decisions}
    if draft:
        result["action"] = gettext("Complete and activate the draft revision")
        url = reverse("compliance:baseline-detail", args=[draft.pk])
        result["pending"] += [Issue(gettext("Open the draft revision"), url=url)] if can_act else []
    elif not program.current_baseline_id:
        result["action"] = gettext("Create the first revision of the baseline")
    elif active_campaigns:
        result.update(action=gettext("Follow the running campaigns"), step=2)
    else:
        result.update(action=gettext("Open a campaign to assess the controls"), step=2)
    return result


def compliance_chart(posture, *, state=None) -> dict:
    results = Counter()
    for row in posture["classification_rows"]:
        results.update(row["results"])
    evaluated = posture["evaluated_count"]
    segments = [
        {
            "key": key,
            "label": label,
            "count": results[key],
            "tone": tone,
            "percent": round(results[key] * 100 / evaluated, 1) if evaluated else 0,
            "url": _filtered_url("compliance:effective-control-list", result=key),
        }
        for key, label, tone in [
            (ConformityResult.CONFORMS, gettext("Compliant"), "success"),
            (ConformityResult.PARTIAL, gettext("Partially compliant"), "warning"),
            (ConformityResult.NONCONFORMING, gettext("Not conforming"), "danger"),
            (ConformityResult.NOT_APPLICABLE, gettext("Not applicable"), "neutral"),
        ]
    ]
    return {
        "state": state or ("ready" if posture["control_count"] else "empty"),
        "coverage": posture["coverage"],
        "evaluated": evaluated,
        "total": posture["control_count"],
        "segments": segments,
        "coverage_style": f"--chart-value: {posture['coverage']}%",
        "coverage_url": _filtered_url("compliance:effective-control-list", evaluation="evaluated"),
        "total_url": reverse("compliance:effective-control-list"),
    }


class FindingStatus(models.TextChoices):
    """A finding's follow-up status, derived and never stored, by the tracking page's rules."""

    OPEN = "OPEN", pgettext_lazy("finding status", "Open")
    AWAITING_RESPONSE = "AWAITING_RESPONSE", pgettext_lazy("finding status", "Awaiting response")
    OVERDUE = "OVERDUE", pgettext_lazy("finding status", "Overdue")
    CLOSED = "CLOSED", pgettext_lazy("finding status", "Closed")


def _finding_reply_sent():
    return Exists(FindingResponse.objects.filter(finding=OuterRef("pk"), status=FindingResponseStatus.SENT))


def _finding_open_actions():
    return Exists(
        FindingAction.objects.filter(finding=OuterRef("pk")).exclude(status__in=CLOSED_ACTION_STATUSES)
    )


def _finding_pending_q():
    from compliance.services.followup import pending_followup_q

    return pending_followup_q()


def pending_finding_followups(queryset):
    from compliance.services.followup import with_followup

    return with_followup(queryset, select=False).filter(_finding_pending_q()).distinct()


def with_finding_status(queryset, today=None):
    """Annotate ``finding_status`` (FindingStatus): closed when no longer followed up (the tracking page
    lists the others); overdue when its reply or remediation is late, as the tracking rows flag it;
    awaiting response while an external finding's reply is not sent; open otherwise."""
    today = today or timezone.localdate()
    sent = Q(_finding_reply_sent())
    overdue = (Q(response_due_date__lt=today) & ~sent) | (
        Q(remediation_due_date__lt=today) & Q(_finding_open_actions())
    )
    from compliance.services.followup import with_followup

    return with_followup(queryset, select=False).annotate(
        finding_status=Case(
            When(~_finding_pending_q(), then=Value(FindingStatus.CLOSED)),
            When(overdue, then=Value(FindingStatus.OVERDUE)),
            When(Q(external_report__isnull=False) & ~sent, then=Value(FindingStatus.AWAITING_RESPONSE)),
            default=Value(FindingStatus.OPEN),
            output_field=models.CharField(),
        )
    )


def build_compliance_dashboard(user, *, posture: dict | None = None) -> dict:
    from core.unit_scope import authorization_only
    from governance.services.grc_work import decision_count

    with authorization_only(user):
        review_queue_count, review_queue_url = decision_count(
            [(review_queue_assessments(user), "campaign__program__unit_id")],
            "compliance:assessment-list",
            focus="review",
        )
    programs = operational(scoped_programs(user))
    assessments = operational(scoped_assessments(user))
    findings = operational(scoped_findings(user))
    diligences = operational(scoped_external_audit_diligences(user))
    open_diligence_statuses = {
        ExternalAuditDiligenceStatus.RECEIVED,
        ExternalAuditDiligenceStatus.IN_PROGRESS,
        ExternalAuditDiligenceStatus.UNDER_REVIEW,
    }
    posture = posture if posture is not None else compliance_posture(programs)
    today = timezone.localdate()
    operational_assessments = assessments.filter(campaign__status=CampaignStatus.ACTIVE).exclude(
        state__in=CLOSED_ASSESSMENT_STATES
    )
    pending_findings = pending_finding_followups(findings)
    open_diligences = diligences.filter(status__in=open_diligence_statuses)
    pending_finding_count = pending_findings.count()
    open_diligence_count = open_diligences.count()
    classification_rows = []
    for row in posture["classification_rows"]:
        classification_rows.append(
            {
                **row,
                "total_url": _filtered_url("compliance:effective-control-list", classification=row["name"]),
                "evaluated_url": _filtered_url(
                    "compliance:effective-control-list",
                    classification=row["name"],
                    evaluation="evaluated",
                ),
                "result_urls": {
                    result: _filtered_url(
                        "compliance:effective-control-list",
                        classification=row["name"],
                        result=result,
                    )
                    for result in ConformityResult.values
                },
            }
        )
    source_rows = []
    for row in posture["source_rows"]:
        source_rows.append(
            {
                **row,
                "total_url": _filtered_url("compliance:effective-control-list", source=row["name"]),
                "evaluated_url": _filtered_url(
                    "compliance:effective-control-list",
                    source=row["name"],
                    evaluation="evaluated",
                ),
                "result_urls": {
                    result: _filtered_url(
                        "compliance:effective-control-list",
                        source=row["name"],
                        result=result,
                    )
                    for result in ConformityResult.values
                },
            }
        )
    maturity_url = _filtered_url("compliance:effective-control-list", maturity="included-in-average")
    context = {
        "chart": compliance_chart(posture),
        "program_count": programs.count(),
        "control_count": posture["control_count"],
        "assessment_count": posture["control_count"],
        "approved_count": posture["evaluated_count"],
        "coverage": posture["coverage"],
        "overdue_count": operational_assessments.filter(due_date__lt=today).count(),
        "classification_rows": classification_rows,
        "source_rows": source_rows,
        "maturity": posture["maturity"],
        "controls_without_tests": posture["controls_without_tests"],
        "pending_findings": pending_finding_count,
        "open_diligences": open_diligence_count,
        "pending_tracking_count": pending_finding_count + open_diligence_count,
        "late_remediations": pending_findings.filter(remediation_due_date__lt=today).count(),
        "late_responses": findings.filter(
            external_report__isnull=False,
            response_due_date__lt=today,
        )
        .exclude(responses__status=FindingResponseStatus.SENT)
        .distinct()
        .count(),
        "late_diligences": open_diligences.filter(response_due_date__lt=today).count(),
        "my_assessments": operational_assessments.filter(held_by_q(user, "executor")).order_by(
            "-program_control__control__weight", "due_date"
        )[:8],
        # Every unit, as the decision list counts them.
        "review_queue_count": review_queue_count,
        "programs": programs[:8],
        "urls": {
            "programs": _filtered_url("compliance:program-list", focus="scope"),
            "controls": reverse("compliance:effective-control-list"),
            "coverage": _filtered_url("compliance:effective-control-list", evaluation="evaluated"),
            "overdue_assessments": _filtered_url("compliance:assessment-list", focus="overdue"),
            "review_queue": review_queue_url,
            "without_tests": _filtered_url("compliance:effective-control-list", issue="no-test"),
            "tracking": reverse("compliance:tracking-list"),
            "findings": _filtered_url("compliance:tracking-list", type="finding"),
            "diligences": _filtered_url("compliance:tracking-list", type="external-diligence"),
            "late_responses": _filtered_url("compliance:tracking-list", deadline="response-overdue"),
            "late_remediations": _filtered_url("compliance:tracking-list", deadline="remediation-overdue"),
            "late_diligences": _filtered_url("compliance:tracking-list", deadline="diligence-overdue"),
            "maturity_current": maturity_url,
            "maturity_target": maturity_url,
        },
    }
    return context


def second_line_reviewers(program, cache: dict | None = None) -> str:
    """The second-line reviewers who can act on the program, by name; the role when none is eligible.

    ``cache`` (unit id -> text) saves a lookup per row when a caller lists many records.
    """
    from compliance.services.diligences import _reviewers

    key = program.unit_id
    if cache is not None and key in cache:
        return cache[key]
    # One more than shown, to know whether the list goes on.
    reviewers = list(_reviewers(program)[:4])
    names = (
        ", ".join(person_label(user) for user in reviewers[:3]) + ("…" if len(reviewers) > 3 else "")
        if reviewers
        else gettext("Second-line compliance reviewers")
    )
    if cache is not None:
        cache[key] = names
    return names


def diligence_next_action(
    diligence, *, decides: frozenset = frozenset(), reviewers: dict | None = None, viewer=None
) -> dict:
    """What happens next to the diligence, for the workflow block on its page.

    ``decides`` lists what the reader decides ("review", "extension", "dispatch"): the step they take
    is offered as theirs and the waiting extensions are linked.
    """
    if archived(diligence):
        return {"action": gettext("Read only — program archived."), "responsible": "", "step": 0}
    from core.issues import Issue
    from core.localization import format_date

    if diligence.status == ExternalAuditDiligenceStatus.CLOSED:
        # Nothing is left to do and nobody is next.
        closed = (
            gettext("Audit request closed on {value0}").format(
                value0=localized_date(timezone.localtime(diligence.closed_at).date())
            )
            if diligence.closed_at
            else gettext("Audit request closed")
        )
        return {"action": closed, "responsible": "", "step": 6, "pending": []}
    # Only the review and closing steps wait for the second line.
    reviewer = (
        second_line_reviewers(diligence.engagement.program, reviewers)
        if diligence.status
        in {ExternalAuditDiligenceStatus.UNDER_REVIEW, ExternalAuditDiligenceStatus.RESPONDED}
        else ""
    )
    owner = holder_label(diligence, "owner")
    guidance = {
        ExternalAuditDiligenceStatus.RECEIVED: (
            gettext("Gather documents and prepare the answer"),
            owner,
            1,
        ),
        ExternalAuditDiligenceStatus.IN_PROGRESS: (
            gettext("Complement and submit the answer"),
            owner,
            2,
        ),
        ExternalAuditDiligenceStatus.UNDER_REVIEW: (gettext("Review the answer"), reviewer, 3),
        ExternalAuditDiligenceStatus.RESPONDED: (
            gettext("Confirm receipt and close the audit request"),
            reviewer,
            5,
        ),
    }
    action, responsible, step = guidance[diligence.status]
    page = reverse("compliance:external-audit-diligence-detail", args=[diligence.pk])
    pending = []
    decision = None
    if diligence.status == ExternalAuditDiligenceStatus.UNDER_REVIEW:
        if any(response.status == DiligenceResponseStatus.APPROVED for response in diligence.responses.all()):
            action, step = gettext("Register the external submission of the approved response"), 4
            decision = "dispatch"
        else:
            decision = "review"
            # The owner's task shows as done meanwhile (responsibilities): say why on the page.
            pending.append(
                gettext(
                    "While the second line reviews the response, the owner's task is closed and reopens if the response is returned."
                )
            )
    for extension in diligence.deadline_extensions.all():
        if extension.status == DiligenceExtensionStatus.REQUESTED:
            issue = Issue(
                gettext("Deadline extension requested until {value0}").format(
                    value0=format_date(extension.requested_due_date)
                ),
                url=page + "#diligence-extensions",
            )
            issue.linked = "extension" in decides and (
                viewer is None or extension.requested_by_id != viewer.pk
            )
            pending.append(issue)
            if decision == "dispatch":
                # Sending is refused until the extension is decided; its item leads there.
                decision = None
    result = {"action": action, "responsible": responsible, "step": step, "pending": pending}
    if decision in decides:
        result.update(viewer_decides=True, decide_url=page + "#diligence-response")
    return result


def external_audit_followups(engagement) -> list[dict]:
    """Use only the scoped relations loaded by the engagement view."""
    if archived(engagement):
        return []
    rows = []
    reviewers = {}
    reviewer = second_line_reviewers(engagement.program, reviewers)
    for diligence in engagement.diligences.all():
        url = reverse("compliance:external-audit-diligence-detail", args=[diligence.pk])
        if diligence.status != ExternalAuditDiligenceStatus.CLOSED:
            rows.append(
                {
                    "title": diligence.title,
                    "kind": gettext("Audit request"),
                    "url": url + "#diligence-response",
                    "due_date": diligence.response_due_date,
                    **diligence_next_action(diligence, reviewers=reviewers),
                }
            )
        for extension in diligence.deadline_extensions.all():
            if extension.status == "REQUESTED":
                rows.append(
                    {
                        "title": diligence.title,
                        "kind": gettext("Extension"),
                        "url": url + "#diligence-extensions",
                        "action": gettext("Decide the pending extension"),
                        "responsible": reviewer,
                        "due_date": diligence.response_due_date,
                    }
                )
    for report in engagement.reports.all():
        for finding in report.findings.all():
            url = reverse("compliance:finding-detail", args=[finding.pk])
            responses = list(finding.responses.all())
            statuses = {response.status for response in responses}
            if FindingResponseStatus.SENT not in statuses:
                action, responsible = (
                    gettext("Prepare and submit formal response"),
                    holder_label(finding, "owner"),
                )
                if FindingResponseStatus.APPROVED in statuses:
                    action = gettext("Register the external submission of the approved response")
                    responsible = reviewer
                elif FindingResponseStatus.SUBMITTED in statuses:
                    action, responsible = gettext("Review formal response"), reviewer
                rows.append(
                    {
                        "title": finding.display_title,
                        "kind": gettext("Response to the finding"),
                        "url": url + "#finding-response",
                        "action": action,
                        "responsible": responsible,
                        "due_date": finding.response_due_date,
                    }
                )
            if not finding.risks.all():
                rows.append(
                    {
                        "title": finding.display_title,
                        "kind": gettext("Risks"),
                        "url": url + "#finding-risks",
                        "action": gettext("Link risks"),
                        "responsible": reviewer,
                    }
                )
            actions = list(finding.actions.all())
            if not actions:
                rows.append(
                    {
                        "title": finding.display_title,
                        "kind": gettext("Finding actions"),
                        "url": url + "#finding-actions",
                        "action": gettext("Define the finding actions"),
                        "responsible": holder_label(finding, "owner"),
                        "due_date": finding.remediation_due_date,
                    }
                )
            for action in actions:
                if action.status not in CLOSED_ACTION_STATUSES:
                    rows.append(
                        {
                            "title": action.title,
                            "kind": gettext("Finding action"),
                            "url": url + "#finding-actions",
                            "action": gettext("Carry out and verify the finding action"),
                            "responsible": holder_label(action, "owner"),
                            "due_date": action.due_date,
                        }
                    )
            for extension in finding.deadline_extensions.all():
                if extension.status == "REQUESTED":
                    rows.append(
                        {
                            "title": finding.display_title,
                            "kind": gettext("Extension"),
                            "url": url + "#finding-extensions",
                            "action": gettext("Decide the pending extension"),
                            "responsible": reviewer,
                            "due_date": extension.previous_due_date,
                        }
                    )
    return rows


def tracking_sort_key(row) -> tuple:
    """Pending rows by due date, undated last, then type and title."""
    return (row["sort_date"] is None, row["sort_date"] or date.max, row["type"], row["title"])


def urgent_decisions(user, limit: int = 3) -> list[dict]:
    """The decisions the user takes that are due first, in every unit they decide: one query per source."""
    rows = [row for queryset, _field, build in decision_sources(user) for row in map(build, queryset)]
    return sorted(rows, key=tracking_sort_key)[:limit]


def decision_sources(user) -> list[tuple]:
    """Second-line and coordination decisions the user may take, as (queryset, unit field, row builder).

    Mirrors the deciding services: program review, publication and owner assignment in the
    record's unit, global approval for exceptions, and never who prepared or requested the item.
    Empty when the user takes none of them. The querysets are authorized only: callers narrow them
    to the analysis scope.
    """
    from core.unit_scope import authorization_only

    today = timezone.localdate()

    review, findings = CapabilityCode.COMPLIANCE_PROGRAMS_REVIEW, CapabilityCode.COMPLIANCE_FINDINGS_MANAGE
    # Readers who take none of these decisions load no program.
    review_programs = (
        list(authorized_programs(user, capability=review))
        if any(has_action_capability(user, review, action) for action in ("review", "publish"))
        else []
    )
    reviewable = [program.pk for program in review_programs if can_review_program(user, program)]
    publishable = [
        program.pk for program in review_programs if can_review_program(user, program, action="publish")
    ]
    coordinated = (
        [
            program.pk
            for program in authorized_programs(user, capability=findings)
            if can_coordinate_findings(user, program, action="reassign")
        ]
        if has_action_capability(user, findings, "reassign")
        else []
    )

    def row(item, *, reference, title, program, owner, due_date, url, status=None, owner_label: str = ""):
        return {
            "source_type": item._meta.label_lower,
            "source_object_id": str(item.pk),
            "source_state": getattr(item, "status", getattr(item, "state", "")),
            "type": str(item._meta.verbose_name),
            "title": title,
            "reference": reference,
            "program": program,
            "owner": owner,
            "owner_label": owner_label,
            "response_due_date": due_date,
            "remediation_due_date": None,
            "response_overdue": bool(due_date and due_date < today),
            "remediation_overdue": False,
            "status": status or item.get_status_display(),
            "url": url,
            "sort_date": due_date,
        }

    def finding_row(item, owner, due_date, finding=None, status=None):
        finding = finding or item.finding
        return row(
            item,
            reference=finding.source_label,
            title=finding.display_title,
            program=finding.program,
            owner=owner,
            due_date=due_date,
            url=reverse("compliance:finding-detail", args=[finding.pk]),
            status=status,
        )

    def diligence_row(item, owner, due_date, status=None):
        diligence = item.diligence
        return row(
            item,
            reference=f"{diligence.engagement.reference} · {diligence.reference}",
            title=diligence.title,
            program=diligence.engagement.program,
            owner=owner,
            due_date=due_date,
            url=reverse("compliance:external-audit-diligence-detail", args=[diligence.pk]),
            status=status,
        )

    def assessment_row(item):
        control = item.program_control.control
        return row(
            item,
            reference=control.code,
            title=control.title,
            program=item.campaign.program,
            owner=item.executor,
            owner_label=holder_label(item, "executor"),
            due_date=item.due_date,
            url=reverse("compliance:assessment-detail", args=[item.pk]),
            status=item.get_state_display(),
        )

    finding_related = (
        "finding__program",
        "finding__external_report",
        "finding__assessment__program_control__control",
        "finding__assessment__campaign",
    )
    diligence_related = ("diligence__engagement__program",)
    to_send = gettext("Register the external submission of the approved response")
    sources = []
    if reviewable:
        with authorization_only(user):
            assessments = review_queue_assessments(user).select_related(
                "program_control__control", "executor_holder"
            )
        sources += [
            (assessments, "campaign__program__unit_id", assessment_row),
            (
                FindingResponse.objects.filter(
                    status=FindingResponseStatus.SUBMITTED, finding__program_id__in=reviewable
                )
                .exclude(prepared_by=user)
                .select_related(*finding_related, "prepared_by"),
                "finding__program__unit_id",
                lambda item: finding_row(item, item.prepared_by, item.finding.response_due_date),
            ),
            (
                FindingDeadlineExtension.objects.filter(
                    status=DeadlineExtensionStatus.REQUESTED, finding__program_id__in=reviewable
                )
                .exclude(requested_by=user)
                .select_related(*finding_related, "requested_by"),
                "finding__program__unit_id",
                # Decided before the current deadline runs out.
                lambda item: finding_row(
                    item,
                    item.requested_by,
                    item.previous_due_date,
                    status=f"{item.get_status_display()} · {item.get_kind_display()}",
                ),
            ),
            (
                ExternalAuditDiligenceResponse.objects.filter(
                    status=DiligenceResponseStatus.SUBMITTED,
                    diligence__engagement__program_id__in=reviewable,
                )
                .exclude(prepared_by=user)
                .select_related(*diligence_related, "prepared_by"),
                "diligence__engagement__program__unit_id",
                lambda item: diligence_row(item, item.prepared_by, item.diligence.response_due_date),
            ),
            (
                ExternalAuditDiligenceExtension.objects.filter(
                    status=DiligenceExtensionStatus.REQUESTED,
                    diligence__engagement__program_id__in=reviewable,
                )
                .exclude(requested_by=user)
                .select_related(*diligence_related, "requested_by"),
                "diligence__engagement__program__unit_id",
                lambda item: diligence_row(item, item.requested_by, item.previous_due_date),
            ),
        ]
    if publishable:
        # Approved responses wait for the second line to record their external submission.
        sources += [
            (
                FindingResponse.objects.filter(
                    status=FindingResponseStatus.APPROVED, finding__program_id__in=publishable
                ).select_related(*finding_related, "prepared_by"),
                "finding__program__unit_id",
                lambda item: finding_row(
                    item, item.prepared_by, item.finding.response_due_date, status=to_send
                ),
            ),
            (
                ExternalAuditDiligenceResponse.objects.filter(
                    status=DiligenceResponseStatus.APPROVED,
                    diligence__engagement__program_id__in=publishable,
                ).select_related(*diligence_related, "prepared_by"),
                "diligence__engagement__program__unit_id",
                lambda item: diligence_row(
                    item, item.prepared_by, item.diligence.response_due_date, status=to_send
                ),
            ),
        ]
    if coordinated:
        # Without an owner nobody answers the finding: the coordination assigns one (reassign_finding).
        sources.append(
            (
                ComplianceFinding.objects.filter(unassigned_q("owner"), program_id__in=coordinated)
                .exclude(program__status=ProgramStatus.ARCHIVED)
                .select_related(
                    "program",
                    "external_report",
                    "assessment__program_control__control",
                    "assessment__campaign",
                ),
                "program__unit_id",
                lambda item: finding_row(
                    item, None, item.response_due_date, finding=item, status=gettext("Assign an owner")
                ),
            )
        )
    # Exceptions are decided globally, as exception_decide checks.
    if has_action_capability(user, CapabilityCode.COMPLIANCE_PROGRAMS_REVIEW, "approve", unit_id=""):
        sources.append(
            (
                operational(ControlException.objects.filter(status=ExceptionStatus.REQUESTED))
                .exclude(requested_by=user)
                .select_related(
                    "program_control__control", "program_control__baseline__program", "requested_by"
                ),
                "program_control__baseline__program__unit_id",
                lambda item: row(
                    item,
                    reference=item.program_control.control.code,
                    title=item.program_control.control.title,
                    program=item.program_control.baseline.program,
                    owner=item.requested_by,
                    due_date=None,
                    url=reverse("compliance:program-detail", args=[item.program_control.baseline.program_id])
                    + f"#exception-{item.pk}",
                ),
            )
        )
    return sources
