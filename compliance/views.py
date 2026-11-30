from __future__ import annotations

from collections import Counter
from datetime import timedelta
from types import SimpleNamespace
from urllib.parse import urlencode
from uuid import UUID

from django.contrib import messages
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Case, Count, Exists, OuterRef, Prefetch, Q, Subquery, Value, When
from django.http import Http404, HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.text import format_lazy
from django.utils.translation import gettext, gettext_lazy, ngettext, pgettext
from django.views.decorators.http import require_POST

from compliance.forms import (
    AssessmentForm,
    AssessmentObjectiveForm,
    AssessmentReassignForm,
    AssessmentReturnForm,
    AssessmentReviewForm,
    AssessmentTestForm,
    BaselineCreateForm,
    BaselineDefaultsForm,
    BaselineRequirementForm,
    BaselineScheduleForm,
    CampaignForm,
    CampaignVisibilityForm,
    ControlResponsibilityForm,
    ControlTestForm,
    CorrectionProposalForm,
    DirectControlForm,
    EvidenceForm,
    ExceptionForm,
    ExternalAuditDiligenceArtifactForm,
    ExternalAuditDiligenceExtensionForm,
    ExternalAuditDiligenceForm,
    ExternalAuditEngagementForm,
    ExternalAuditReportForm,
    ExternalFindingForm,
    FindingActionCompletionForm,
    FindingActionEvidenceForm,
    FindingActionForm,
    FindingDeadlineExtensionForm,
    FindingForm,
    FindingResponseForm,
    FindingResponseReviewForm,
    FindingResponseSendForm,
    FindingRetestForm,
    ProgramControlForm,
    ProgramForm,
    ReportRequestForm,
    RiskLinkForm,
    TestExecutionFormSet,
)
from compliance.lifecycle import archive_filter, archive_filter_control, archive_impact, archived, operational
from compliance.models import (
    ASSESSMENT_EXECUTOR_STATES,
    CLOSED_ASSESSMENT_STATES,
    LEGACY_ASSESSMENT_STATES,
    LEGACY_CONFORMITY_RESULTS,
    AssessmentCampaign,
    AssessmentMethod,
    AssessmentState,
    BaselineDirectControl,
    BaselineRequirementSnapshot,
    BaselineRevision,
    BaselineState,
    CampaignStatus,
    ComplianceProgram,
    ComplianceReport,
    ConformityResult,
    ControlAssessment,
    ControlCadence,
    ControlException,
    ControlResponsibility,
    ControlTest,
    DiligenceResponseStatus,
    EvidenceArtifact,
    EvidenceKind,
    ExceptionStatus,
    ExecutionMode,
    ExternalAuditDiligenceArtifact,
    ExternalAuditDiligenceExtension,
    ExternalAuditDiligenceResponse,
    ExternalAuditDiligenceStatus,
    ExternalAuditEngagement,
    ExternalAuditEngagementStatus,
    ExternalAuditReport,
    FindingAction,
    FindingActionStatus,
    FindingDeadlineExtension,
    FindingDisposition,
    FindingResponse,
    FindingResponseStatus,
    FindingSeverity,
    ProgramControl,
    ProgramStatus,
    ReportFormat,
    ReportStatus,
    RequirementClass,
    ResponsibilityKind,
    SCFControl,
    TestResult,
)
from compliance.permissions import (
    authorized_campaigns,
    authorized_programs,
    can_coordinate_findings,
    can_create_finding_action,
    can_edit_finding,
    can_execute_assessment,
    can_execute_program,
    can_export_evidence,
    can_export_program,
    can_handle_diligence,
    can_handle_finding_action,
    can_manage_external_audit,
    can_manage_program,
    can_prepare_diligence_response,
    can_register_external_report,
    can_review_program,
    can_view_program,
    downloadable_evidence,
    ensure_program_access,
    hidden_campaigns,
    review_queue_assessments,
    scoped_assessments,
    scoped_evidence,
    scoped_external_audit_diligences,
    scoped_external_audit_engagements,
    scoped_findings,
    scoped_programs,
)
from compliance.services.assessment_objectives import objective_review_rows
from compliance.services.dashboard import (
    build_compliance_dashboard,
    compliance_posture,
    decision_sources,
    diligence_next_action,
    external_audit_followups,
    included_in_maturity_averages,
    pending_finding_followups,
    program_summary,
    tracking_sort_key,
)
from compliance.services.diligences import (
    close_diligence,
    close_external_audit_engagement,
    create_diligence_artifact,
    create_external_audit_diligence,
    create_external_audit_engagement,
    decide_diligence_extension,
    external_audit_closure_issues,
    request_diligence_extension,
    review_diligence_response,
    send_diligence_response,
    submit_diligence_response,
)
from compliance.services.dispositions import refresh_pending
from compliance.services.evidence import (
    create_action_evidence,
    create_evidence,
    delete_evidence,
    reusable_evidence,
    reuse_evidence,
)
from compliance.services.findings import (
    FINDING_STEPS,
    VERIFIED,
    announce_finding_owner,
    cancel_finding_action,
    create_external_audit_report,
    create_external_finding,
    create_finding_action,
    decide_deadline_extension,
    edit_finding_action,
    finding_control_choices,
    finding_search_q,
    finding_settled,
    finding_verifications,
    link_finding_controls,
    request_deadline_extension,
    review_finding_response,
    send_finding_response,
    set_finding_risks,
    submit_finding_response,
    transition_finding_action,
)
from compliance.services.followup import finding_followup, with_followup
from compliance.services.journey import program_journey
from compliance.services.programs import (
    activate_baseline,
    add_normative_requirement,
    apply_baseline_defaults,
    archive_program,
    baseline_default_changes,
    baseline_diff,
    create_next_baseline,
    discard_baseline,
    rebuild_baseline_controls,
    schedulable_controls,
    schedule_baseline_controls,
)
from compliance.services.workflow import (
    ASSESSMENT_STEPS,
    EXCEPTION_RENEWAL_WINDOW_DAYS,
    add_assessment_test,
    approve_assessment,
    assessment_return_context,
    assessment_submission_issues,
    campaign_next_action,
    cancel_campaign,
    close_campaign_with_open_items,
    decide_exception,
    exception_request_state,
    inherited_result,
    link_renewals,
    reassign_assessment_executor,
    reassign_assessment_reviewer,
    remove_assessment,
    request_exception,
    return_assessment,
    revoke_exception,
    start_campaign,
    submit_assessment,
    withdraw_assessment,
)
from compliance.templatetags.compliance_lifecycle import followup_summary
from core.forms import person_label
from core.holder_forms import VISIBILITY_FIELDS
from core.holders import assignee_ref, held_by_q, holder_label, holds, unassigned
from core.list_filters import (
    PAGE_SIZE,
    apply_sort,
    choice_filter,
    filter_field,
    filter_options,
    filter_values,
    list_filter_context,
    search_filter,
)
from core.localization import localized_date
from core.models import AuditEvent, BackgroundJob, CapabilityCode, Holder
from core.module_access import require_modules
from core.permissions import (
    CapabilityGrants,
    apply_active_unit_scope,
    authorized_queryset,
    has_action_capability,
)
from core.visibility import visibility_payload
from governance.services import export_registry
from governance.services.institutional_risks import visible_risks

from .view_helpers import _error_message, _page, compliance_access, login_required


def _valid_uuids(values) -> list[str]:
    valid = []
    for value in values:
        try:
            valid.append(str(UUID(str(value).strip())))
        except (TypeError, ValueError, AttributeError):
            continue
    return valid


def _canonical_filter_params(params, name, aliases):
    """Keep links saved before the English codes usable, including repeated values."""
    from core.list_filters import query_params

    params = query_params(params).copy()
    if name in params:
        params.setlist(name, [aliases.get(value, value) for value in params.getlist(name)])
    return params


def _filtered_url(route_name: str, **filters) -> str:
    query = urlencode({key: value for key, value in filters.items() if value not in {None, ""}})
    url = reverse(route_name)
    return f"{url}?{query}" if query else url


def _program_action_options(programs, route_name: str, *, show_baseline: bool = False) -> list[dict]:
    options = []
    for program in programs:
        scope = program.unit.code if program.unit_id else gettext("Organizational")
        details = [scope]
        if show_baseline and program.current_baseline_id:
            details.append(
                gettext("baseline r{value0}").format(value0=f"{program.current_baseline.revision}")
            )
        options.append(
            {
                "label": f"{program.code} — {program.name}",
                "description": " · ".join(details),
                "url": reverse(route_name, args=[program.pk]),
            }
        )
    return options


def _program_for_user(
    request,
    pk,
    *,
    manage=False,
    review=False,
    action: str | None = None,
):
    program = get_object_or_404(
        ComplianceProgram.objects.select_related(
            "unit", "parent", "current_baseline", "current_baseline__release"
        ),
        pk=pk,
    )
    ensure_program_access(
        request.user,
        program,
        manage=manage,
        review=review,
        action=action,
    )
    return program


def _assessment_for_user(request, pk):
    return get_object_or_404(
        scoped_assessments(request.user)
        .select_related(
            "program_control__owner_holder",
            "finding_retest__finding",
            "finding_retest__evidence",
        )
        .prefetch_related("evidence__collectedexecutionevidence_set__execution"),
        pk=pk,
    )


def _finding_for_user(request, pk):
    from compliance.services.followup import with_followup

    finding = get_object_or_404(
        with_followup(scoped_findings(request.user))
        .select_related(
            "program",
            "assessment__campaign",
            "assessment__program_control__control",
            "external_report__engagement",
            "owner",
        )
        .prefetch_related(
            "risks",
            "actions__owner",
            "actions__evidence__collectedexecutionevidence_set__execution",
            "responses__prepared_by",
            "responses__reviewed_by",
            "responses__sent_by",
            "deadline_extensions__requested_by",
            "deadline_extensions__decided_by",
            "related_controls",
        ),
        pk=pk,
    )
    request.finding_navigation_source = (
        "compliance-external-reports" if finding.external_report_id else "compliance-assessments"
    )
    return finding


def _external_audit_engagement_for_user(request, pk):
    visible_findings = scoped_findings(request.user).prefetch_related(
        "responses",
        "risks",
        "actions__owner",
        "deadline_extensions",
    )
    visible_reports = (
        ExternalAuditReport.objects.filter(
            Q(program__in=scoped_programs(request.user)) | Q(findings__in=visible_findings)
        )
        .prefetch_related(Prefetch("findings", queryset=visible_findings))
        .distinct()
    )
    return get_object_or_404(
        scoped_external_audit_engagements(request.user).prefetch_related(
            Prefetch(
                "diligences",
                queryset=scoped_external_audit_diligences(request.user)
                .select_related("owner")
                .prefetch_related(
                    "responses",
                    "deadline_extensions",
                ),
            ),
            Prefetch("reports", queryset=visible_reports),
        ),
        pk=pk,
    )


def _external_audit_diligence_for_user(request, pk):
    return get_object_or_404(
        scoped_external_audit_diligences(request.user).prefetch_related(
            "artifacts__uploaded_by",
            "responses__prepared_by",
            "responses__reviewed_by",
            "responses__sent_by",
            "deadline_extensions__requested_by",
            "deadline_extensions__decided_by",
        ),
        pk=pk,
    )


def filter_effective_controls(user, params) -> tuple:
    """The effective controls filtered as their page filters them; invalid values are dropped, not refused.

    Returns the rows (with their result label), the posture they come from and the cleaned values. The page
    and the API share it so they list the same controls.
    """
    params = _canonical_filter_params(params, "result", LEGACY_CONFORMITY_RESULTS)
    posture = compliance_posture(archive_filter(scoped_programs(user), params))
    rows = posture["rows"]
    query = params.get("q", "").strip()
    evaluation = params.get("evaluation", "").strip()
    result = params.get("result", "").strip()
    classification = params.get("classification", "").strip()
    source = params.get("source", "").strip()
    issue = params.get("issue", "").strip()
    maturity = params.get("maturity", "").strip()

    if evaluation not in {"", "evaluated", "pending"}:
        evaluation = ""
    result = LEGACY_CONFORMITY_RESULTS.get(result, result)  # links saved before the English codes
    if result not in {"", *ConformityResult.values, "attention"}:
        result = ""
    if classification not in {"", *RequirementClass.values}:
        classification = ""
    available_sources = sorted({value for row in rows for value in row["sources"]})
    if source not in {"", *available_sources}:
        source = ""
    if issue not in {"", "no-test", "no-approved-test", "rasci-gap", "exception", "retest-due"}:
        issue = ""
    allowed_maturity = {
        "",
        "included-in-average",
        "measured",
        "target-defined",
        "below-target",
        *map(str, range(6)),
    }
    if maturity not in allowed_maturity:
        maturity = ""

    if query:
        normalized_query = query.casefold()
        rows = [
            row
            for row in rows
            if normalized_query
            in " ".join(
                [
                    row["program"].code,
                    row["program"].name,
                    row["control"].code,
                    row["control"].title,
                    row["program_control"].local_title,
                    *row["sources"],
                ]
            ).casefold()
        ]

    def _filter_evaluation(rows, evaluation):
        if evaluation == "evaluated":
            rows = [row for row in rows if row["assessment"]]
        elif evaluation == "pending":
            rows = [row for row in rows if not row["assessment"]]
        return rows

    rows = filter_options(
        rows, params, "evaluation", evaluation, _filter_evaluation, allowed=("evaluated", "pending")
    )

    def _filter_result(rows, result):
        if result == "attention":
            rows = [
                row
                for row in rows
                if row["result"] in {ConformityResult.PARTIAL, ConformityResult.NONCONFORMING}
            ]
        elif result:
            rows = [row for row in rows if row["result"] == result]
        return rows

    rows = filter_options(
        rows, params, "result", result, _filter_result, allowed=(*ConformityResult.values, "attention")
    )

    def _filter_classification(rows, classification):
        if classification:
            rows = [row for row in rows if row["classification"] == classification]
        return rows

    rows = filter_options(
        rows,
        params,
        "classification",
        classification,
        _filter_classification,
        allowed=RequirementClass.values,
    )

    def _filter_source(rows, source):
        if source:
            rows = [row for row in rows if source in row["sources"]]
        return rows

    rows = filter_options(rows, params, "source", source, _filter_source, allowed=available_sources)

    def _filter_issue(rows, issue):
        if issue == "no-approved-test":
            rows = [row for row in rows if row["approved_test_count"] == 0]
        if issue == "no-test":
            rows = [row for row in rows if row["test_count"] == 0]
        elif issue == "rasci-gap":
            rows = [row for row in rows if row["rasci_gap"]]
        elif issue == "exception":
            rows = [row for row in rows if row["exception"]]
        elif issue == "retest-due":
            rows = [row for row in rows if row["retest_due"]]
        return rows

    rows = filter_options(
        rows,
        params,
        "issue",
        issue,
        _filter_issue,
        allowed=("no-test", "no-approved-test", "rasci-gap", "exception", "retest-due"),
    )

    def _filter_maturity(rows, maturity):
        if maturity == "included-in-average":
            rows = [row for row in rows if included_in_maturity_averages(row)]
        elif maturity == "measured":
            rows = [row for row in rows if row["actual_maturity"] is not None]
        elif maturity == "target-defined":
            rows = [row for row in rows if row["assessment"] and row["target_maturity"] is not None]
        elif maturity == "below-target":
            rows = [
                row
                for row in rows
                if row["actual_maturity"] is not None
                and row["target_maturity"] is not None
                and row["actual_maturity"] < row["target_maturity"]
            ]
        elif maturity:
            rows = [row for row in rows if row["actual_maturity"] == int(maturity)]
        return rows

    rows = filter_options(rows, params, "maturity", maturity, _filter_maturity, allowed=allowed_maturity)

    result_labels = dict(ConformityResult.choices)
    for row in rows:
        row["result_label"] = result_labels.get(row["result"], gettext("Not evaluated"))
    cleaned = SimpleNamespace(
        query=query,
        evaluation=evaluation,
        result=result,
        classification=classification,
        source=source,
        issue=issue,
        maturity=maturity,
        available_sources=available_sources,
    )
    return rows, posture, cleaned


@compliance_access
def effective_control_list(request: HttpRequest) -> HttpResponse:
    request.GET = _canonical_filter_params(request.GET, "result", LEGACY_CONFORMITY_RESULTS)
    from core.unit_scope import remember_collection

    controls = ProgramControl.objects.filter(
        baseline__current_for_programs__in=authorized_programs(request.user)
    )
    remember_collection(controls, "baseline__program__unit_id", "unit")
    rows, posture, cleaned = filter_effective_controls(request.user, request.GET)
    query, evaluation, result = cleaned.query, cleaned.evaluation, cleaned.result
    classification, source, issue, maturity = (
        cleaned.classification,
        cleaned.source,
        cleaned.issue,
        cleaned.maturity,
    )
    available_sources = cleaned.available_sources
    result_labels = dict(ConformityResult.choices)
    from compliance.services.scf_translations import attach_control_translations

    page = _page(request, rows)
    attach_control_translations([row["control"] for row in page.object_list], include_domains=False)
    applied_filters = [
        label
        for label in [
            {"evaluated": gettext("evaluated"), "pending": gettext("not evaluated")}.get(evaluation),
            gettext("results in attention") if result == "attention" else result_labels.get(result),
            dict(RequirementClass.choices).get(classification),
            gettext("source: {value0}").format(value0=source) if source else None,
            {
                "no-test": gettext("no registered test"),
                "no-approved-test": gettext("without approved procedure"),
                "rasci-gap": gettext("RASCI gap"),
                "exception": gettext("with effective exception"),
                "retest-due": gettext("retest due"),
            }.get(issue),
            {
                "included-in-average": gettext("Included in maturity averages"),
                "measured": gettext("measured maturity"),
                "target-defined": gettext("defined maturity target"),
                "below-target": gettext("maturity below target"),
            }.get(maturity, gettext("maturity {value0}").format(value0=f"{maturity}") if maturity else None),
            gettext("search: “{value0}”").format(value0=f"{query}") if query else None,
        ]
        if label
    ]
    program_permissions = {
        program.pk: can_manage_program(request.user, program) for program in {row["program"] for row in page}
    }
    for row in page:
        row["can_start_campaign"] = (
            program_permissions[row["program"].pk]
            and row["program"].status == ProgramStatus.ACTIVE
            and not row["exception"]
            and (
                row["program"].unit_id is None or row["program_control"].execution_mode == ExecutionMode.LOCAL
            )
        )
    return render(
        request,
        "compliance/effective_control_list.html",
        {
            "page": page,
            "total": len(rows),
            "query": query,
            "evaluation": evaluation,
            "result": result,
            "classification": classification,
            "source": source,
            "issue": issue,
            "maturity": maturity,
            "evaluation_choices": [
                ("evaluated", gettext("Evaluated")),
                ("pending", gettext("Not evaluated")),
            ],
            "result_choices": [
                ("attention", gettext("Partial or not compliant")),
                *ConformityResult.choices,
            ],
            "classification_choices": RequirementClass.choices,
            "source_choices": available_sources,
            "issue_choices": [
                ("no-test", gettext("No test registered")),
                ("no-approved-test", gettext("No approved procedure")),
                ("rasci-gap", gettext("RASCI gap")),
                ("exception", gettext("Effective exception")),
                ("retest-due", gettext("Expired / retest due")),
            ],
            "maturity_choices": [
                ("included-in-average", gettext("Included in maturity averages")),
                ("measured", gettext("With measured maturity")),
                ("target-defined", gettext("With defined target")),
                ("below-target", gettext("Beneath the goal")),
                *[(str(value), gettext("Maturity {value0}").format(value0=f"{value}")) for value in range(6)],
            ],
            "program_archived": request.GET.get("program_archived", "false"),
            "applied_filters": applied_filters,
            "posture": posture,
        },
    )


@compliance_access
def tracking_list(request: HttpRequest, decisions: bool = False) -> HttpResponse:
    """Open findings and diligences; with ``decisions``, the decisions waiting for the user instead."""
    if not decisions and request.GET.get("focus", "").strip() == "decision":
        # The decisions have their own page under the dashboard; older links keep working.
        params = request.GET.copy()
        params.pop("focus")
        return redirect(
            reverse("compliance:awaiting-decision-list") + (f"?{params.urlencode()}" if params else "")
        )
    rows, cleaned = filter_tracking_rows(request.user, request.GET, decisions=decisions)
    request.analysis_count_sources = cleaned.count_sources
    query, tracking_type, deadline, focus = (
        cleaned.query,
        cleaned.tracking_type,
        cleaned.deadline,
        cleaned.focus,
    )
    type_labels = {
        "finding": gettext("findings"),
        "internal-finding": gettext("internal findings"),
        "external-finding": gettext("external findings"),
        "external-diligence": gettext("external audit requests"),
    }
    deadline_labels = {
        "response-overdue": gettext("responses to overdue findings"),
        "remediation-overdue": gettext("Actions for overdue findings"),
        "diligence-overdue": gettext("overdue audit requests"),
    }
    applied_filters = [
        gettext("open"),
        *[
            label
            for label in [
                gettext("awaiting my decision") if focus else None,
                type_labels.get(tracking_type),
                deadline_labels.get(deadline),
                gettext("search: “{value0}”").format(value0=f"{query}") if query else None,
            ]
            if label
        ],
    ]
    page = _page(request, rows)
    if decisions:
        from work.decision_links import attach_decision_tasks

        attach_decision_tasks(request.user, page.object_list, [])
    return render(
        request,
        "compliance/tracking_list.html",
        {
            "page": page,
            "total": len(rows),
            "query": query,
            "tracking_type": tracking_type,
            "deadline": deadline,
            "focus": focus,
            "type_choices": [
                ("finding", gettext("All findings")),
                ("internal-finding", gettext("Internal finding")),
                ("external-finding", gettext("External finding")),
                ("external-diligence", gettext("External audit request")),
            ],
            "deadline_choices": [
                ("response-overdue", gettext("Overdue finding responses")),
                ("remediation-overdue", gettext("Overdue finding actions")),
                ("diligence-overdue", gettext("Overdue audit requests")),
            ],
            "program_archived": request.GET.get("program_archived", "false"),
            "applied_filters": applied_filters,
        },
    )


def filter_tracking_rows(user, params, *, decisions: bool = False) -> tuple:
    """The pending items as their page lists them: open findings and diligences, or with ``decisions`` the
    decisions waiting for the user; invalid filter values are dropped, not refused.

    Returns the sorted rows and the cleaned values (query, type, deadline, focus and the authorized
    sources the analysis counts). The page and the API share it so they list the same items.
    """
    today = timezone.localdate()
    tracking_type = params.get("type", "").strip()
    deadline = params.get("deadline", "").strip()
    query = params.get("q", "").strip()
    focus = "decision" if decisions else ""
    allowed_types = {"", "finding", "internal-finding", "external-finding", "external-diligence"}
    allowed_deadlines = {"", "response-overdue", "remediation-overdue", "diligence-overdue"}
    if tracking_type not in allowed_types:
        tracking_type = ""
    if deadline not in allowed_deadlines:
        deadline = ""
    if focus:
        # The decision list has its own rows; the finding and diligence filters do not apply.
        tracking_type = deadline = ""

    from core.unit_scope import authorization_only

    with authorization_only(user):
        authorized_findings = pending_finding_followups(operational(scoped_findings(user)))
        authorized_diligences = operational(scoped_external_audit_diligences(user))
    findings = (
        apply_active_unit_scope(authorized_findings, user, "program__unit_id")
        .select_related("assessment__program_control")
        .prefetch_related("responses", "risks", "related_controls", "actions")
    )
    authorized_diligences = authorized_diligences.filter(
        status__in={
            ExternalAuditDiligenceStatus.RECEIVED,
            ExternalAuditDiligenceStatus.IN_PROGRESS,
            ExternalAuditDiligenceStatus.UNDER_REVIEW,
        }
    )
    count_sources = [
        (authorized_findings, "program__unit_id"),
        (authorized_diligences, "engagement__program__unit_id"),
    ]
    diligences = apply_active_unit_scope(authorized_diligences, user, "engagement__program__unit_id")
    if query:
        finding_query = (
            Q(reference__icontains=query) | Q(title__icontains=query) | Q(program__code__icontains=query)
        )
        diligence_query = (
            Q(reference__icontains=query)
            | Q(title__icontains=query)
            | Q(engagement__program__code__icontains=query)
        )
        findings = findings.filter(finding_query)
        diligences = diligences.filter(diligence_query)

    def _filter_tracking_type(records, tracking_type):
        findings, diligences = records
        if tracking_type == "internal-finding":
            findings = findings.filter(assessment__isnull=False)
            diligences = diligences.none()
        elif tracking_type == "external-finding":
            findings = findings.filter(external_report__isnull=False)
            diligences = diligences.none()
        elif tracking_type == "finding":
            diligences = diligences.none()
        elif tracking_type == "external-diligence":
            findings = findings.none()
        return findings, diligences

    findings, diligences = filter_options(
        (findings, diligences),
        {} if decisions else params,
        "type",
        tracking_type,
        _filter_tracking_type,
        allowed=allowed_types,
    )

    def _filter_deadline(records, deadline):
        findings, diligences = records
        if deadline == "response-overdue":
            findings = (
                findings.filter(
                    external_report__isnull=False,
                    response_due_date__lt=today,
                )
                .exclude(responses__status=FindingResponseStatus.SENT)
                .distinct()
            )
            diligences = diligences.none()
        elif deadline == "remediation-overdue":
            findings = findings.filter(remediation_due_date__lt=today)
            diligences = diligences.none()
        elif deadline == "diligence-overdue":
            findings = findings.none()
            diligences = diligences.filter(response_due_date__lt=today)
        return findings, diligences

    findings, diligences = filter_options(
        (findings, diligences),
        {} if decisions else params,
        "deadline",
        deadline,
        _filter_deadline,
        allowed=allowed_deadlines,
    )
    if focus:
        findings, diligences = findings.none(), diligences.none()

    rows = []
    findings = list(findings)
    verifications = finding_verifications(findings)
    for item in findings:
        has_sent_response = any(
            response.status == FindingResponseStatus.SENT for response in item.responses.all()
        )
        rows.append(
            {
                "type": gettext("Internal finding") if item.assessment_id else gettext("External finding"),
                "title": item.title,
                "reference": item.source_label,
                "program": item.program,
                "owner": item.owner,
                "owner_label": holder_label(item, "owner"),
                "response_due_date": item.response_due_date,
                "remediation_due_date": item.remediation_due_date,
                "response_overdue": bool(
                    item.response_due_date and item.response_due_date < today and not has_sent_response
                ),
                "remediation_overdue": item.overdue,
                "status": gettext("Verified")
                if verifications[item.pk]["state"] == VERIFIED
                else item.risk_link_label,
                "url": reverse("compliance:finding-detail", args=[item.pk]),
                "sort_date": min(
                    [
                        value
                        for value in [
                            item.response_due_date if not has_sent_response else None,
                            item.remediation_due_date,
                        ]
                        if value
                    ],
                    default=None,
                ),
            }
        )
    reviewers = {}
    for item in diligences.select_related("engagement__program", "owner").prefetch_related(
        "responses", "deadline_extensions"
    ):
        next_step = diligence_next_action(item, reviewers=reviewers)
        rows.append(
            {
                "type": gettext("External audit request"),
                "title": item.title,
                "reference": f"{item.engagement.reference} · {item.reference}",
                "program": item.engagement.program,
                "owner": item.owner,
                "owner_label": holder_label(item, "owner"),
                "response_due_date": item.response_due_date,
                "remediation_due_date": None,
                "response_overdue": item.overdue,
                "remediation_overdue": False,
                # The step that is open, when the status alone does not say it (an approved reply awaits dispatch).
                "status": next_step["action"] if next_step["step"] == 4 else item.get_status_display(),
                "url": reverse("compliance:external-audit-diligence-detail", args=[item.pk]),
                "sort_date": item.response_due_date,
            }
        )
    if focus:
        sources = decision_sources(user)
        count_sources = [(queryset, field) for queryset, field, _ in sources]
        rows = [
            row
            for queryset, field, build in sources
            for row in map(build, apply_active_unit_scope(queryset, user, field))
            if query.casefold() in f"{row['reference']} {row['title']} {row['program'].code}".casefold()
        ]
    rows.sort(key=tracking_sort_key)
    cleaned = SimpleNamespace(
        query=query, tracking_type=tracking_type, deadline=deadline, focus=focus, count_sources=count_sources
    )
    return rows, cleaned


@compliance_access
def dashboard(request: HttpRequest) -> HttpResponse:
    from governance.services.grc_work import decision_count

    # Only who takes some of these decisions gets the card (see decision_sources); like the Tasks
    # page, it counts them in every unit and opens the list showing all of them.
    sources = decision_sources(request.user)
    count, url = decision_count(
        [(queryset, field) for queryset, field, _row in sources], "compliance:awaiting-decision-list"
    )
    return render(
        request,
        "compliance/dashboard.html",
        {
            # The overview's analysis scope, so the same posture; institutional programs on their tab.
            "compliance_dashboard": build_compliance_dashboard(request.user),
            "decision_count": count if sources else None,
            "decision_url": url,
            # At zero the figure joins the strip's "Nothing pending in" line.
            "decision_clear": [{"label": gettext("Awaiting my decision"), "url": url}]
            if sources and not count
            else [],
        },
    )


@compliance_access
def exception_list(request: HttpRequest) -> HttpResponse:
    today = timezone.localdate()
    focuses = {
        "decision": Q(status=ExceptionStatus.REQUESTED),
        # The renewal of an approved exception can be requested inside this window; an approved
        # renewal already takes over.
        "expiring": Q(
            status=ExceptionStatus.APPROVED,
            valid_until__gte=today,
            valid_until__lte=today + timedelta(days=EXCEPTION_RENEWAL_WINDOW_DAYS),
        )
        & ~Q(
            Exists(
                ControlException.objects.filter(
                    program_control_id=OuterRef("program_control_id"),
                    status=ExceptionStatus.APPROVED,
                    valid_until__gt=OuterRef("valid_until"),
                )
            )
        ),
        # Approved ones past their date count before the daily job marks them expired.
        "expired": Q(status=ExceptionStatus.EXPIRED)
        | Q(status=ExceptionStatus.APPROVED, valid_until__lt=today),
    }
    focus_choices = [
        ("decision", gettext("Awaiting decision")),
        ("expiring", gettext("Expiring")),
        ("expired", pgettext("exceptions", "Expired")),
    ]
    query = request.GET.get("q", "").strip()
    focus = request.GET.get("focus", "").strip()
    if focus not in focuses:
        focus = ""
    exceptions = ControlException.objects.filter(
        program_control__baseline__program__in=scoped_programs(request.user)
    ).select_related(
        "program_control__control", "program_control__baseline__program", "requested_by", "decided_by"
    )
    exceptions = archive_filter(exceptions, request.GET)
    if query:
        exceptions = exceptions.filter(
            Q(program_control__control__code__icontains=query)
            | Q(program_control__control__title__icontains=query)
            | Q(program_control__baseline__program__code__icontains=query)
        )

    def _filter_focus(exceptions, focus):
        if focus:
            exceptions = exceptions.filter(focuses[focus])
        return exceptions

    exceptions = filter_options(exceptions, request.GET, "focus", focus, _filter_focus, allowed=focuses)
    from compliance.services.scf_translations import attach_control_translations

    page = _page(request, exceptions.order_by("valid_until", "program_control__control__code"))
    page.object_list = link_renewals(page.object_list)
    attach_control_translations(
        [item.program_control.control for item in page.object_list], include_domains=False
    )
    filters = list_filter_context(
        clear_url=reverse("compliance:exception-list"),
        total=page.paginator.count,
        filter_id="exception-filters",
        controls=[
            archive_filter_control(request.GET),
            search_filter("q", gettext("Search"), query, placeholder=gettext("Control or program")),
            choice_filter("focus", gettext("Focus"), focus, focus_choices, empty_label=gettext("All")),
        ],
        active_labels=[
            gettext("search: “{value0}”").format(value0=f"{query}") if query else None,
            dict(focus_choices).get(focus),
        ],
    )
    return render(
        request,
        "compliance/exception_list.html",
        {
            "page": page,
            "can_decide": has_action_capability(
                request.user, CapabilityCode.COMPLIANCE_PROGRAMS_REVIEW, "approve", unit_id=""
            ),
            **filters,
        },
    )


PROGRAM_SORT_FIELDS = {"code": "code", "name": "name", "status": "status"}


@compliance_access
def program_list(request: HttpRequest) -> HttpResponse:
    programs = scoped_programs(request.user)
    programs = archive_filter(programs, request.GET)
    query = request.GET.get("q", "").strip()
    focus = request.GET.get("focus", "").strip()
    status = request.GET.get("status", "").strip()
    if focus not in {"", "scope", "active"}:
        focus = ""
    if status not in {"", *ProgramStatus.values}:
        status = ""
    if query:
        programs = programs.filter(
            Q(code__icontains=query)
            | Q(name__icontains=query)
            | Q(unit__code__icontains=query)
            | Q(unit__name__icontains=query)
        )

    programs = filter_field(
        programs, request.GET, "status", "status", default=status, allowed={"", *ProgramStatus.values}
    )

    def _filter_focus(programs, focus):
        if focus == "active":
            programs = programs.exclude(status=ProgramStatus.ARCHIVED)
        return programs

    programs = filter_options(
        programs, request.GET, "focus", focus, _filter_focus, allowed={"", "scope", "active"}
    )
    programs = apply_sort(programs, request, PROGRAM_SORT_FIELDS)
    page = _page(request, programs)
    # Both actions create records in the program's own unit; reading it is not enough.
    manageable_program_ids = set(
        ComplianceProgram.objects.filter(
            CapabilityGrants(request.user).scope_q(CapabilityCode.COMPLIANCE_PROGRAMS_MANAGE, "create"),
            pk__in=[program.pk for program in page.object_list],
        ).values_list("pk", flat=True)
    )
    for program in page.object_list:
        program.user_can_manage = (
            program.pk in manageable_program_ids and program.status != ProgramStatus.ARCHIVED
        )
        program.user_can_start_campaign = bool(
            program.user_can_manage
            and program.current_baseline_id
            and program.current_baseline.state == BaselineState.ACTIVE
        )
    focus_labels = {
        "scope": gettext("programs in the scope"),
        "active": gettext("programs not archived"),
    }
    filters = list_filter_context(
        clear_url=reverse("compliance:program-list"),
        total=page.paginator.count,
        filter_id="program-filters",
        controls=[
            archive_filter_control(request.GET),
            search_filter(
                "q",
                gettext("Search"),
                query,
                placeholder=gettext("Code, program or unit"),
            ),
            choice_filter(
                "focus",
                gettext("Focus"),
                focus,
                [("scope", gettext("In my scope")), ("active", gettext("Not archived"))],
                empty_label=gettext("Full history"),
            ),
            choice_filter(
                "status",
                gettext("Status"),
                status,
                ProgramStatus.choices,
                empty_label=gettext("All statuses"),
            ),
        ],
        active_labels=[
            gettext("search: “{value0}”").format(value0=f"{query}") if query else None,
            focus_labels.get(focus),
            dict(ProgramStatus.choices).get(status),
        ],
    )
    return render(
        request,
        "compliance/program_list.html",
        {
            "programs": page,
            "page": page,
            "can_manage": has_action_capability(
                request.user, CapabilityCode.COMPLIANCE_PROGRAMS_MANAGE, "update"
            ),
            "query": query,
            "focus": focus,
            "status": status,
            **filters,
        },
    )


@login_required
def program_edit(request: HttpRequest, pk=None) -> HttpResponse:
    instance = get_object_or_404(ComplianceProgram, pk=pk) if pk else None
    if instance:
        ensure_program_access(request.user, instance, manage=True)
    elif not has_action_capability(request.user, CapabilityCode.COMPLIANCE_PROGRAMS_MANAGE, "create"):
        raise PermissionDenied
    form = ProgramForm(request.POST or None, instance=instance)
    if request.method == "POST" and form.is_valid():
        candidate = form.save(commit=False)
        unit_id = "" if candidate.unit_id is None else str(candidate.unit_id)
        if not has_action_capability(
            request.user,
            CapabilityCode.COMPLIANCE_PROGRAMS_MANAGE,
            "create" if instance is None else "update",
            unit_id=unit_id,
        ):
            raise PermissionDenied
        candidate.full_clean()
        candidate.save()
        messages.success(request, gettext("Program saved."))
        return redirect("compliance:program-detail", pk=candidate.pk)
    return render(
        request,
        "compliance/form.html",
        {
            "form": form,
            "title": gettext_lazy("Conformity program"),
            "cancel_url": (
                reverse("compliance:program-detail", args=[instance.pk])
                if instance
                else reverse("compliance:program-list")
            ),
            "program": instance,
        },
    )


@compliance_access
def program_detail(request: HttpRequest, pk) -> HttpResponse:
    program = _program_for_user(request, pk)
    baselines = program.baselines.select_related("release", "parent_revision").all()
    # Requests waiting for a decision first, then the history.
    exceptions = link_renewals(
        ControlException.objects.filter(program_control__baseline__program=program)
        .select_related("program_control__control", "program_control__baseline__program", "requested_by")
        .order_by(
            Case(When(status=ExceptionStatus.REQUESTED, then=Value(0)), default=Value(1)),
            "status",
            "valid_until",
        )
    )
    draft = baselines.filter(state=BaselineState.DRAFT).first()
    active_campaign_count = program.campaigns.filter(status=CampaignStatus.ACTIVE).count()
    can_create = can_manage_program(request.user, program, action="create")
    can_decide_exceptions = has_action_capability(
        request.user, CapabilityCode.COMPLIANCE_PROGRAMS_REVIEW, "approve", unit_id=""
    )
    from compliance.services.scf_loader import active_scf_release

    active_release = active_scf_release()
    newer_catalog_release = None
    if (
        active_release is not None
        and program.status != ProgramStatus.ARCHIVED
        and not program.parent_id
        and program.current_baseline_id
        and (
            program.current_baseline.release.version_year,
            program.current_baseline.release.version_minor,
        )
        < (active_release.version_year, active_release.version_minor)
    ):
        newer_catalog_release = active_release
    return render(
        request,
        "compliance/program_detail.html",
        {
            "program": program,
            "journey": program_journey(program, request.user),
            "baselines": baselines,
            "can_manage": can_manage_program(request.user, program),
            "can_create": can_create,
            "can_export": can_export_program(request.user, program),
            "can_register_external_report": can_register_external_report(
                request.user,
                program,
                action="create",
            ),
            "can_decide_exceptions": can_decide_exceptions and program.status != ProgramStatus.ARCHIVED,
            "exceptions": exceptions,
            "draft": draft,
            "newer_catalog_release": newer_catalog_release,
            "active_campaign_count": active_campaign_count,
            "archive_impact": archive_impact(program) if program.status != ProgramStatus.ARCHIVED else [],
            "can_archive": can_manage_program(request.user, program, action="delete"),
            "summary": program_summary(program),
        },
    )


@login_required
def baseline_create(request: HttpRequest, program_pk) -> HttpResponse:
    program = _program_for_user(request, program_pk, manage=True, action="create")
    form = BaselineCreateForm(request.POST or None, program=program)
    if request.method == "POST" and form.is_valid():
        try:
            baseline, warnings = create_next_baseline(
                program,
                form.cleaned_data["release"],
                request.user,
                parent_revision=form.cleaned_data.get("parent_revision"),
                notes=form.cleaned_data["notes"],
            )
        except ValidationError as exc:
            form.add_error(None, _error_message(exc))
        else:
            for warning in warnings:
                messages.warning(request, warning)
            messages.success(
                request, gettext("Review created in draft for explicit configuration and adoption.")
            )
            return redirect("compliance:baseline-detail", pk=baseline.pk)
    return render(
        request,
        "compliance/form.html",
        {
            "form": form,
            "title": gettext_lazy("New revision of baseline"),
            "preflight": [
                gettext(
                    "Program manager: select controls and approved sources, define the owner, responsibilities, target maturity and cadence."
                ),
                gettext(
                    "A unit baseline adopts an active organizational revision. Decide pending exceptions before activation; approved exceptions take effect only on the active baseline and expire on their stated date."
                ),
                gettext(
                    "Planning coordinator: provide compatible, authorized coverage for this revision. After activation, approve test procedures and assign eligible executors before scheduling assessments."
                ),
            ],
            "description": gettext(
                "Activation requires planning coverage (a management commitment in an approved plan) "
                "or an urgent authorization."
            ),
            "cancel_url": reverse("compliance:program-detail", args=[program.pk]),
            "program": program,
        },
    )


@compliance_access
def baseline_detail(
    request: HttpRequest, pk, *, requirement_form=None, direct_form=None, defaults_form=None
) -> HttpResponse:
    from governance.services.pdca import authorization_reason

    baseline = get_object_or_404(
        BaselineRevision.objects.select_related("program__unit", "release", "parent_revision"), pk=pk
    )
    ensure_program_access(request.user, baseline.program)
    controls = baseline.controls.select_related(
        "control", "owner", "default_reviewer", "baseline__program"
    ).prefetch_related(
        Prefetch("tests", queryset=ControlTest.objects.select_related("approved_revision")),
        "responsibilities__user",
        Prefetch(
            "exceptions",
            queryset=ControlException.objects.filter(
                Q(status=ExceptionStatus.REQUESTED)
                | Q(status=ExceptionStatus.APPROVED, valid_until__gte=timezone.localdate())
            ),
            to_attr="open_exceptions",
        ),
    )
    query = request.GET.get("q", "").strip()
    if query:
        controls = controls.filter(Q(control__code__icontains=query) | Q(control__title__icontains=query))
    page = Paginator(controls, PAGE_SIZE).get_page(request.GET.get("page"))
    from django.db.models import prefetch_related_objects

    from compliance.services.procedures import approved_procedure, preload_procedure_origin_revisions
    from compliance.services.scf_translations import attach_control_translations

    attach_control_translations([item.control for item in page.object_list], include_domains=False)

    reused = [
        item
        for item in page.object_list
        if any(
            test.approved_revision_id and test.approved_revision.test_id != test.pk
            for test in item.tests.all()
        )
    ]
    if reused:
        prefetch_related_objects(
            reused,
            "tests__reuses",
            "services",
            "processes",
            "contracts",
            "products",
            "applications",
            "configuration_items",
        )
        preload_procedure_origin_revisions(
            [
                *reused,
                *(
                    test.approved_revision.test.program_control
                    for item in reused
                    for test in item.tests.all()
                    if test.approved_revision_id and test.approved_revision.test_id != test.pk
                ),
            ]
        )
    for item in page.object_list:
        for test in item.tests.all():
            test.procedure_compatible = bool(approved_procedure(test))
        # Why "Exception" cannot be requested now (pending request, renewal window not open yet).
        item.exception_refusal = exception_request_state(item, item.open_exceptions)[1]
        item.active_exception = next((exc for exc in item.open_exceptions if exc.effective), None)
        item.central_result = None if item.active_exception else inherited_result(item)
        item.shared_evidence = (
            item.central_result.evidence.filter(shared_with_descendants=True) if item.central_result else []
        )
    from compliance.services.journey import baseline_preparation_step
    from governance.services.risk_planning import (
        baseline_planning,
        can_request_coverage,
        coverage_requests,
        reachable_url,
    )

    readiness, references, planning_item, paths = baseline_planning(request.user, baseline)
    planning_requests, requested = coverage_requests(request.user, baseline=baseline)
    planning_request_url = (
        reverse("compliance:baseline-planning-request", args=[baseline.pk])
        if not requested and can_request_coverage(request.user, paths, baseline=baseline)
        else ""
    )
    if planning_item and not planning_item["ready"]:
        # Why each commitment this user may see cannot authorize the activation today.
        for item in references:
            item.reason = authorization_reason(item.action)
        reasons = [str(item.reason) for item in references if item.reason]
        if reasons:
            planning_item["guidance"] = " ".join(reasons)
        planning_item["url"] = reachable_url(
            request.user,
            next((item.reason.url for item in references if item.reason and item.reason.url), None),
        ) or next((path.url for path in paths if path.url), None)
    can_manage = can_manage_program(request.user, baseline.program)
    schedule_counts = {}
    if can_manage and baseline.state == BaselineState.ACTIVE:
        schedule_counts = {
            str(row["control__domain_id"]): [row["total"], row["unscheduled"]]
            for row in schedulable_controls(baseline)
            .order_by()
            .values("control__domain_id")
            .annotate(total=Count("pk"), unscheduled=Count("pk", filter=Q(next_due__isnull=True)))
        }
    from compliance.services.programs import prior_active_exceptions_for_draft

    prior_exceptions = (
        prior_active_exceptions_for_draft(baseline) if baseline.state == BaselineState.DRAFT else []
    )
    return render(
        request,
        "compliance/baseline_detail.html",
        {
            "baseline": baseline,
            "prior_exceptions": prior_exceptions,
            "planning_references": references,
            "planning_paths": paths,
            "planning_request_url": planning_request_url,
            "planning_requests": planning_requests,
            "page": page,
            "downloadable_evidence": downloadable_evidence(
                request.user, (evidence for item in page.object_list for evidence in item.shared_evidence)
            ),
            "query": query,
            "diff": baseline_diff(baseline),
            "can_manage": can_manage,
            "can_activate": can_manage_program(request.user, baseline.program, action="execute"),
            "can_discard": can_manage_program(request.user, baseline.program, action="delete"),
            "requirement_form": requirement_form
            or BaselineRequirementForm(baseline=baseline, auto_id="requirement-%s"),
            "direct_form": direct_form or DirectControlForm(baseline=baseline, auto_id="direct-%s"),
            "defaults_form": defaults_form or BaselineDefaultsForm(baseline=baseline),
            "schedule_form": BaselineScheduleForm(
                baseline=baseline, initial={"first_due": timezone.localdate() + timedelta(days=7)}
            ),
            "schedule_counts": schedule_counts,
            "unscheduled_count": sum(count[1] for count in schedule_counts.values()),
            "readiness": readiness,
            "preparation_step": baseline_preparation_step(
                baseline, readiness, request.user, planning_url=(planning_item or {}).get("url") or ""
            )
            if readiness and not archived(baseline)
            else None,
            "baseline_ready": bool(readiness) and all(item["ready"] for item in readiness),
        },
    )


def _draft_baseline(request, pk, *, action: str):
    baseline = get_object_or_404(BaselineRevision.objects.select_related("program", "release"), pk=pk)
    ensure_program_access(request.user, baseline.program, manage=True, action=action)
    if baseline.state != BaselineState.DRAFT:
        raise PermissionDenied(gettext("The active baseline is unchangeable."))
    return baseline


@login_required
@require_POST
def baseline_add_requirement(request: HttpRequest, pk) -> HttpResponse:
    baseline = _draft_baseline(request, pk, action="create")
    form = BaselineRequirementForm(request.POST, baseline=baseline, auto_id="requirement-%s")
    if form.is_valid():
        try:
            add_normative_requirement(
                baseline,
                form.cleaned_data["source_revision"],
                classification=form.cleaned_data["classification"],
                rationale=form.cleaned_data["rationale"],
            )
        except ValidationError as exc:
            form.add_error(None, _error_message(exc))
        else:
            messages.success(request, gettext("Added norm and recalculated controls."))
    if form.errors:
        return baseline_detail(request, pk, requirement_form=form)
    return redirect("compliance:baseline-detail", pk=baseline.pk)


@login_required
@require_POST
def baseline_add_direct(request: HttpRequest, pk) -> HttpResponse:
    baseline = _draft_baseline(request, pk, action="create")
    form = DirectControlForm(request.POST, baseline=baseline, auto_id="direct-%s")
    if form.is_valid() and baseline.direct_controls.filter(control=form.cleaned_data["control"]).exists():
        form.add_error(
            "control",
            gettext("Control %(code)s is already a direct control of this baseline.")
            % {"code": form.cleaned_data["control"].code},
        )
    if form.is_valid():
        try:
            with transaction.atomic():
                item = form.save(commit=False)
                item.baseline = baseline
                item.full_clean()
                item.save()
                rebuild_baseline_controls(baseline)
        except ValidationError as exc:
            form.add_error(None, _error_message(exc))
        else:
            messages.success(request, gettext("DSR control added."))
    if form.errors:
        return baseline_detail(request, pk, direct_form=form)
    return redirect("compliance:baseline-detail", pk=baseline.pk)


@login_required
@require_POST
def baseline_remove_requirement(request: HttpRequest, pk) -> HttpResponse:
    item = get_object_or_404(BaselineRequirementSnapshot.objects.select_related("baseline__program"), pk=pk)
    baseline = _draft_baseline(request, item.baseline_id, action="delete")
    with transaction.atomic():
        item.delete()
        rebuild_baseline_controls(baseline)
    messages.success(request, gettext("Request removed and recalculated controls."))
    return redirect("compliance:baseline-detail", pk=baseline.pk)


@login_required
@require_POST
def baseline_remove_direct(request: HttpRequest, pk) -> HttpResponse:
    item = get_object_or_404(BaselineDirectControl.objects.select_related("baseline__program"), pk=pk)
    baseline = _draft_baseline(request, item.baseline_id, action="delete")
    with transaction.atomic():
        item.delete()
        rebuild_baseline_controls(baseline)
    messages.success(request, gettext("Removed DSR control and recalculated baseline."))
    return redirect("compliance:baseline-detail", pk=baseline.pk)


@login_required
@require_POST
def baseline_apply_defaults(request: HttpRequest, pk) -> HttpResponse:
    baseline = _draft_baseline(request, pk, action="update")
    form = BaselineDefaultsForm(request.POST, baseline=baseline)
    if not form.is_valid():
        return baseline_detail(request, pk, defaults_form=form)

    options = {
        "owner": form.cleaned_data["owner"],
        "target_maturity": form.cleaned_data["target_maturity"],
        "execution_mode": form.cleaned_data["execution_mode"] or None,
        "cadence": form.cleaned_data["cadence"] or None,
        "only_unset": form.cleaned_data["only_unset"],
        "domain_ids": [domain.pk for domain in form.cleaned_data["domains"]],
    }

    if not request.POST.get("confirm"):
        plan = baseline_default_changes(baseline, **options)
        display = {
            "owner": lambda value: (str(value) if isinstance(value, Holder) else person_label(value)) or "—",
            "target_maturity": lambda value: "—" if value is None else str(value),
            "execution_mode": lambda value: ExecutionMode(value).label,
            "cadence": lambda value: ControlCadence(value).label,
        }
        changes = [
            (
                item.control.code,
                str(ProgramControl._meta.get_field(field).verbose_name),
                holder_label(item, "owner") or "—"
                if field == "owner"
                else display[field](getattr(item, field)),
                display[field](value),
            )
            for item, new in plan
            for field, value in new.items()
        ]
        # Re-post the same choices with confirm=1 attached, so the second step
        # applies exactly what was previewed here (multi-value fields included).
        hidden_fields = [
            (name, value)
            for name, values in request.POST.lists()
            if name != "csrfmiddlewaretoken"
            for value in values
        ]
        return render(
            request,
            "compliance/_baseline_defaults_confirm.html",
            {
                "baseline": baseline,
                "affected": len(plan),
                "changes": changes,
                "hidden_fields": hidden_fields,
                "mode_ignored": bool(options["execution_mode"] and options["only_unset"]),
            },
        )

    try:
        with transaction.atomic():
            locked = BaselineRevision.objects.select_for_update().get(pk=baseline.pk)
            if locked.state != BaselineState.DRAFT:
                raise PermissionDenied(gettext("The active baseline is unchangeable."))
            changed = apply_baseline_defaults(locked, request.user, **options)
    except ValidationError as exc:
        messages.error(request, _error_message(exc))
    else:
        messages.success(
            request,
            gettext("Default configuration applied to %(count)s control(s).") % {"count": changed},
        )
    return redirect("compliance:baseline-detail", pk=baseline.pk)


@login_required
@require_POST
def baseline_schedule(request: HttpRequest, pk) -> HttpResponse:
    baseline = get_object_or_404(BaselineRevision.objects.select_related("program", "release"), pk=pk)
    ensure_program_access(request.user, baseline.program, manage=True, action="update")
    form = BaselineScheduleForm(request.POST, baseline=baseline)
    if not form.is_valid():
        messages.error(request, "; ".join(sum(form.errors.values(), [])))
        return redirect("compliance:baseline-detail", pk=baseline.pk)
    try:
        count = schedule_baseline_controls(
            baseline,
            request.user,
            first_due=form.cleaned_data["first_due"],
            spread_days=form.cleaned_data["spread_days"],
            domain_ids=[domain.pk for domain in form.cleaned_data["domains"]],
            only_unscheduled=form.cleaned_data["only_unscheduled"],
        )
    except ValidationError as exc:
        messages.error(request, _error_message(exc))
    else:
        messages.success(
            request,
            ngettext(
                "Assessment scheduled for %(count)s control.",
                "Assessments scheduled for %(count)s controls.",
                count,
            )
            % {"count": count},
        )
    return redirect("compliance:baseline-detail", pk=baseline.pk)


@login_required
@require_POST
def baseline_activate(request: HttpRequest, pk) -> HttpResponse:
    baseline = _draft_baseline(request, pk, action="execute")
    try:
        activate_baseline(baseline, request.user)
    except ValidationError as exc:
        messages.error(request, _error_message(exc))
    else:
        messages.success(request, gettext("Baseline activated. The review has become immutable."))
    return redirect("compliance:baseline-detail", pk=baseline.pk)


@login_required
@require_POST
def baseline_planning_request(request: HttpRequest, pk) -> HttpResponse:
    from governance.services.risk_planning import flash_coverage_request

    baseline = get_object_or_404(BaselineRevision.objects.select_related("program"), pk=pk)
    ensure_program_access(request.user, baseline.program)
    flash_coverage_request(request, baseline=baseline)
    return redirect("compliance:baseline-detail", pk=baseline.pk)


@login_required
@require_POST
def baseline_discard(request: HttpRequest, pk) -> HttpResponse:
    baseline = _draft_baseline(request, pk, action="delete")
    try:
        discard_baseline(baseline, request.user)
    except ValidationError as exc:
        messages.error(request, _error_message(exc))
        return redirect("compliance:baseline-detail", pk=baseline.pk)
    messages.success(request, gettext("Draft baseline discarded."))
    return redirect("compliance:program-detail", pk=baseline.program_id)


@login_required
def program_control_edit(request: HttpRequest, pk) -> HttpResponse:
    item = get_object_or_404(ProgramControl.objects.select_related("baseline__program", "control"), pk=pk)
    ensure_program_access(request.user, item.baseline.program, manage=True, action="update")
    if item.baseline.state != BaselineState.DRAFT:
        raise PermissionDenied(gettext("Active baseline controls are immutable."))
    form = ProgramControlForm(request.POST or None, instance=item)

    for field in ("products", "applications", "configuration_items"):
        form.fields[field].queryset = authorized_queryset(form.fields[field].queryset, request.user)
    for field, roles in (
        ("services", (CapabilityCode.SERVICES_MANAGE, CapabilityCode.COMPLIANCE_PROGRAMS_MANAGE)),
        ("processes", (CapabilityCode.PROCESSES_MANAGE, CapabilityCode.COMPLIANCE_PROGRAMS_MANAGE)),
        (
            "contracts",
            (
                CapabilityCode.CONTRACTS_MANAGE,
                CapabilityCode.CONTRACTS_INSPECT,
                CapabilityCode.COMPLIANCE_PROGRAMS_MANAGE,
            ),
        ),
    ):
        form.fields[field].queryset = authorized_queryset(
            form.fields[field].queryset, request.user, roles=roles
        )
    if request.method == "POST" and form.is_valid():
        form.save()
        messages.success(request, gettext("Local settings of the saved control."))
        return redirect("compliance:baseline-detail", pk=item.baseline_id)
    return render(
        request,
        "compliance/program_control_form.html",
        {
            "form": form,
            "title": format_lazy(gettext_lazy("Configure {value0}"), value0=f"{item.control.code}"),
            "cancel_url": reverse("compliance:baseline-detail", args=[item.baseline_id]),
            "item": item,
            "responsibility_form": ControlResponsibilityForm(program_control=item),
        },
    )


@login_required
@require_POST
def control_responsibility_add(request: HttpRequest, pk) -> HttpResponse:
    item = get_object_or_404(ProgramControl.objects.select_related("baseline__program", "control"), pk=pk)
    ensure_program_access(request.user, item.baseline.program, manage=True, action="assign")
    if item.baseline.state != BaselineState.DRAFT:
        raise PermissionDenied(gettext("The RASCI matrix of an active baseline is unchangeable."))
    form = ControlResponsibilityForm(request.POST, program_control=item)
    if form.is_valid():
        assignment = form.save(commit=False)
        assignment.program_control = item
        try:
            assignment.full_clean()
            assignment.save()
        except ValidationError as exc:
            messages.error(request, _error_message(exc))
        else:
            messages.success(request, gettext("Responsibility added to the RASCI matrix."))
    else:
        messages.error(request, "; ".join(sum(form.errors.values(), [])))
    return redirect("compliance:program-control-edit", pk=item.pk)


@login_required
@require_POST
def control_responsibility_remove(request: HttpRequest, pk) -> HttpResponse:
    assignment = get_object_or_404(
        ControlResponsibility.objects.select_related("program_control__baseline__program"),
        pk=pk,
    )
    item = assignment.program_control
    ensure_program_access(request.user, item.baseline.program, manage=True, action="assign")
    if item.baseline.state != BaselineState.DRAFT:
        raise PermissionDenied(gettext("The RASCI matrix of an active baseline is unchangeable."))
    if assignment.responsibility == ResponsibilityKind.RESPONSIBLE and assignment.user_id == item.owner_id:
        messages.error(request, gettext("The operational manager shall remain with role R."))
    else:
        assignment.delete()
        messages.success(request, gettext("Responsibility removed from the RASCI matrix."))
    return redirect("compliance:program-control-edit", pk=item.pk)


@login_required
def control_test_create(request: HttpRequest, pk) -> HttpResponse:
    item = get_object_or_404(ProgramControl.objects.select_related("baseline__program", "control"), pk=pk)
    ensure_program_access(request.user, item.baseline.program, manage=True, action="create")
    if item.baseline.state == BaselineState.SUPERSEDED:
        raise PermissionDenied(gettext("Superseded baselines are immutable."))
    assessment = None
    if request.GET.get("assessment"):
        try:
            assessment = get_object_or_404(
                scoped_assessments(request.user),
                pk=request.GET["assessment"],
                program_control=item,
            )
        except (ValidationError, ValueError):
            raise Http404 from None
    cancel_url = (
        reverse("compliance:assessment-detail", args=[assessment.pk])
        if assessment
        else reverse("compliance:baseline-detail", args=[item.baseline_id])
    )
    from compliance.services.procedures import scf_procedure_defaults

    # The form starts from the imported SCF question and maturity criteria, for the team to adapt.
    form = ControlTestForm(
        request.POST or None,
        program_control=item,
        initial=scf_procedure_defaults(item),
    )
    if request.method == "POST" and form.is_valid():
        test = form.save(commit=False)
        test.program_control = item
        try:
            test.full_clean()
        except ValidationError as exc:
            form.add_error(None, exc.messages)
        else:
            test.save()
            from compliance.services.procedures import draft_revision

            draft_revision(test, request.user)
            messages.success(
                request, gettext("Procedure created in draft. Submit it to revision before use.")
            )
            return redirect("compliance:test-revisions", pk=test.pk)
    return render(
        request,
        "compliance/form.html",
        {
            "form": form,
            "title": format_lazy(gettext_lazy("New test — {value0}"), value0=f"{item.control.code}"),
            "cancel_url": cancel_url,
        },
    )


@login_required
def exception_create(request: HttpRequest, pk) -> HttpResponse:
    item = get_object_or_404(ProgramControl.objects.select_related("baseline__program", "control"), pk=pk)
    ensure_program_access(request.user, item.baseline.program, manage=True, action="create")
    renewed, _ = exception_request_state(item)
    form = ExceptionForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        try:
            request_exception(
                item,
                request.user,
                justification=form.cleaned_data["justification"],
                compensating_controls=form.cleaned_data["compensating_controls"],
                valid_until=form.cleaned_data["valid_until"],
            )
        except ValidationError as exc:
            # A rule naming a field of this form (the renewal end) sits under that field.
            if hasattr(exc, "error_dict") and set(exc.error_dict) <= set(form.fields):
                form.add_error(None, exc)
            else:
                form.add_error(None, _error_message(exc))
        else:
            messages.success(request, gettext("Exception sent for second-line decision."))
            return redirect("compliance:program-detail", pk=item.baseline.program_id)
    return render(
        request,
        "compliance/form.html",
        {
            "form": form,
            "title": format_lazy(gettext_lazy("Request exception — {value0}"), value0=f"{item.control.code}"),
            "description": gettext(
                "This request renews the exception valid until {value0}: the renewal takes effect the day after."
            ).format(value0=localized_date(renewed.valid_until))
            if renewed
            else "",
            "cancel_url": reverse("compliance:program-detail", args=[item.baseline.program_id]),
        },
    )


@login_required
@require_POST
def exception_decide(request: HttpRequest, pk, decision: str) -> HttpResponse:
    exception = get_object_or_404(
        ControlException.objects.select_related("program_control__baseline__program"), pk=pk
    )
    if not has_action_capability(
        request.user,
        CapabilityCode.COMPLIANCE_PROGRAMS_REVIEW,
        "approve",
        unit_id="",
    ):
        raise PermissionDenied
    try:
        decide_exception(
            exception, request.user, approve=decision == "approve", notes=request.POST.get("notes", "")
        )
    except ValidationError as exc:
        messages.error(request, _error_message(exc))
    else:
        messages.success(request, gettext("It's a registered decision."))
    return redirect("compliance:program-detail", pk=exception.program_control.baseline.program_id)


@login_required
@require_POST
def exception_revoke(request: HttpRequest, pk) -> HttpResponse:
    exception = get_object_or_404(
        ControlException.objects.select_related("program_control__baseline__program"), pk=pk
    )
    try:
        revoke_exception(exception, request.user, reason=request.POST.get("reason", ""))
    except ValidationError as exc:
        messages.error(request, _error_message(exc))
    else:
        messages.success(request, gettext("Exception revoked."))
    return redirect("compliance:program-detail", pk=exception.program_control.baseline.program_id)


CAMPAIGN_SORT_FIELDS = {"name": "name", "program": "program__code", "due": "due_date", "status": "status"}


@compliance_access
def campaign_list(request: HttpRequest) -> HttpResponse:
    # The shortcuts change only status and reset pagination; search, scope and other filters remain intact.
    campaign_params = request.GET.copy()
    campaign_params.pop("page", None)
    campaign_params.pop("status", None)
    all_campaigns_url = request.path + (f"?{campaign_params.urlencode()}" if campaign_params else "")
    campaign_params["status"] = CampaignStatus.ACTIVE
    active_campaigns_url = f"{request.path}?{campaign_params.urlencode()}"
    campaigns = authorized_campaigns(request.user).select_related("program", "baseline")
    campaigns = archive_filter(campaigns, request.GET)
    campaigns = apply_active_unit_scope(campaigns, request.user, "program__unit_id")
    query = request.GET.get("q", "").strip()
    status = request.GET.get("status", "").strip()
    deadline = request.GET.get("deadline", "").strip()
    if status not in {"", *CampaignStatus.values}:
        status = ""
    if deadline not in {"", "overdue", "next-30"}:
        deadline = ""
    if query:
        campaigns = campaigns.filter(
            Q(name__icontains=query)
            | Q(program__code__icontains=query)
            | Q(program__name__icontains=query)
            | Q(baseline__release__version__icontains=query)
        )

    campaigns = filter_field(
        campaigns, request.GET, "status", "status", default=status, allowed={"", *CampaignStatus.values}
    )

    def _filter_deadline(campaigns, deadline):
        if deadline == "overdue":
            campaigns = campaigns.filter(due_date__lt=timezone.localdate())
        elif deadline == "next-30":
            campaigns = campaigns.filter(
                due_date__gte=timezone.localdate(),
                due_date__lte=timezone.localdate() + timedelta(days=30),
            )
        return campaigns

    campaigns = filter_options(
        campaigns, request.GET, "deadline", deadline, _filter_deadline, allowed={"", "overdue", "next-30"}
    )
    manageable_programs = list(
        scoped_programs(
            request.user,
            capability=CapabilityCode.COMPLIANCE_PROGRAMS_MANAGE,
        ).exclude(status=ProgramStatus.ARCHIVED)
    )
    manageable_programs = [
        program
        for program in manageable_programs
        if can_manage_program(request.user, program, action="create")
    ]
    eligible_programs = [
        program
        for program in manageable_programs
        if program.current_baseline_id and program.current_baseline.state == BaselineState.ACTIVE
    ]
    campaigns = apply_sort(campaigns, request, CAMPAIGN_SORT_FIELDS)
    page = _page(request, campaigns)
    deadline_labels = {
        "overdue": gettext("deadline expired"),
        "next-30": gettext("deadline within the next 30 days"),
    }
    filters = list_filter_context(
        clear_url=reverse("compliance:campaign-list"),
        total=page.paginator.count,
        filter_id="campaign-filters",
        controls=[
            archive_filter_control(request.GET),
            search_filter(
                "q",
                gettext("Search"),
                query,
                placeholder=gettext("Campaign, program or version of the baseline"),
            ),
            choice_filter(
                "status",
                gettext("Status"),
                status,
                CampaignStatus.choices,
                empty_label=gettext("All statuses"),
            ),
            choice_filter(
                "deadline",
                gettext("Deadline"),
                deadline,
                [("overdue", gettext("Overdue")), ("next-30", gettext("Next 30 days"))],
                empty_label=gettext("All deadlines"),
            ),
        ],
        active_labels=[
            gettext("search: “{value0}”").format(value0=f"{query}") if query else None,
            dict(CampaignStatus.choices).get(status),
            deadline_labels.get(deadline),
        ],
    )
    return render(
        request,
        "compliance/campaign_list.html",
        {
            "campaigns": page,
            "page": page,
            "query": query,
            "status": status,
            "deadline": deadline,
            "active_campaigns_url": active_campaigns_url,
            "all_campaigns_url": all_campaigns_url,
            "creation_options": _program_action_options(
                eligible_programs,
                "compliance:campaign-create",
                show_baseline=True,
            ),
            "has_manageable_programs": bool(manageable_programs),
            "can_create_program": has_action_capability(
                request.user,
                CapabilityCode.COMPLIANCE_PROGRAMS_MANAGE,
                "create",
            ),
            **filters,
        },
    )


@login_required
def campaign_create(request: HttpRequest, program_pk, *, finding=None) -> HttpResponse:
    program = _program_for_user(request, program_pk, manage=True, action="create")
    initial = {"starts_on": timezone.localdate()}
    if finding:
        from compliance.services.journey import reassessment_controls

        selected_controls = list(reassessment_controls(finding).select_related("control", "owner_holder"))
        if not selected_controls:
            raise Http404
        control = selected_controls[0]
        initial.update(
            {
                "name": gettext("Reassessment — {value0}").format(value0=f"{control.control.code}"),
                "controls": [item.pk for item in selected_controls],
            }
        )
        reviewer = finding.assessment.reviewer if finding.assessment_id else None
        if (
            reviewer
            and reviewer.is_active
            and not any(holds(reviewer, item, "owner") for item in selected_controls)
            and can_review_program(reviewer, program)
        ):
            initial["reviewer"] = reviewer.pk
    elif request.GET.get("control"):
        try:
            control = get_object_or_404(
                ProgramControl,
                pk=request.GET["control"],
                baseline_id=program.current_baseline_id,
            )
        except ValidationError as exc:
            raise Http404 from exc
        initial["controls"] = [control.pk]
    form = CampaignForm(request.POST or None, program=program, initial=initial)
    planning_url = None
    if request.method == "POST" and form.is_valid() and request.POST.get("intent") != "preview":
        try:
            campaign = start_campaign(
                program=program,
                name=form.cleaned_data["name"],
                starts_on=form.cleaned_data["starts_on"],
                due_date=form.cleaned_data["due_date"],
                actor=request.user,
                controls=form.selected_controls(),
                reviewer=form.cleaned_data["reviewer"],
                control_executors=form.cleaned_data.get("control_executors"),
                control_reviewers=form.cleaned_data.get("control_reviewers"),
                finding=finding,
                visibility={name: form.cleaned_data.get(name) for name in VISIBILITY_FIELDS},
            )
        except ValidationError as exc:
            form.add_error(None, _error_message(exc))
            from governance.services.risk_planning import reachable_url

            planning_url = reachable_url(
                request.user,
                next(
                    (
                        error.message.url
                        for error in getattr(exc, "error_list", ())
                        if getattr(error.message, "url", None)
                    ),
                    None,
                ),
            )
        else:
            messages.success(request, gettext("Campaign started and assessors notified."))
            if campaign.skipped_control_codes:
                messages.warning(
                    request,
                    gettext("Left out because already open in another active campaign: {value0}.").format(
                        value0=", ".join(campaign.skipped_control_codes)
                    ),
                )
            return redirect("compliance:campaign-detail", pk=campaign.pk)
    journey = program_journey(
        program, request.user, on_date=getattr(form, "cleaned_data", {}).get("starts_on")
    )
    selected = {str(pk) for pk in initial.get("controls", [])}
    if form.is_bound and all(field in form.cleaned_data for field in ("controls", "domains", "sources")):
        selected = {str(item.pk) for item in form.selected_controls()}
    preview = []
    campaign_executor_choices = []
    campaign_reviewer_choices = []
    if journey["operation"]:
        from compliance.permissions import can_execute_program
        from compliance.services.journey import control_readiness
        from core.forms import person_label

        campaign_executor_choices = [
            (str(u.pk), person_label(u)) for u in form.executor_queryset if can_execute_program(u, program)
        ]
        campaign_reviewer_choices = [(str(u.pk), person_label(u)) for u in form.fields["reviewer"].queryset]
        on_date = getattr(form, "cleaned_data", {}).get("starts_on")
        baseline_controls = {
            str(item.pk): item
            for item in program.current_baseline.controls.select_related(
                "control",
                "owner",
                "owner_holder__position__unit",
                "owner_holder__position__career_position",
                "owner_holder__position__function",
                "owner_holder__role",
                "owner_holder__unit",
                "default_reviewer",
                "default_reviewer_holder__position__unit",
                "default_reviewer_holder__position__career_position",
                "default_reviewer_holder__position__function",
                "default_reviewer_holder__role",
                "default_reviewer_holder__unit",
            ).prefetch_related(
                "exceptions",
                "tests__default_executor",
                "tests__default_executor_holder__position__unit",
                "tests__default_executor_holder__position__career_position",
                "tests__default_executor_holder__position__function",
                "tests__default_executor_holder__role",
                "tests__default_executor_holder__unit",
                "tests__approved_revision",
                "tests__reuses",
            )
        }

        def _readiness_assignee_label(person, holder) -> str:
            if person and holder:
                return f"{holder} ({person_label(person)})"
            if person:
                return person_label(person)
            if holder and holder.role_id:
                return str(holder)
            return ""

        preview = journey["operation"]["controls"]
        role_members_cache: dict = {}
        for row in preview:
            row["selected"] = row["id"] in selected
            item = baseline_controls.get(row["id"])
            check = (
                control_readiness(item, on_date=on_date, busy=False, role_members_cache=role_members_cache)
                if item
                else {}
            )
            row["default_executor_label"] = _readiness_assignee_label(
                check.get("executor"), check.get("executor_holder")
            ) or gettext("Not allocated")
            row["default_reviewer_label"] = _readiness_assignee_label(
                check.get("reviewer"), check.get("reviewer_holder")
            ) or gettext("Campaign default / review pool")
            row["selected_executor_id"] = form.raw_control_executors.get(row["id"], "")
            row["selected_reviewer_id"] = form.raw_control_reviewers.get(row["id"], "")
    return render(
        request,
        "compliance/form.html",
        {
            "form": form,
            "title": gettext("Reevaluate control") if finding else gettext("New assessment campaign"),
            "finding": finding,
            "campaign_preparation": True,
            "journey": journey,
            "campaign_preview": preview,
            "campaign_executor_choices": campaign_executor_choices,
            "campaign_reviewer_choices": campaign_reviewer_choices,
            "planning_url": planning_url,
            "cancel_url": reverse("compliance:program-detail", args=[program.pk]),
            "program": program,
        },
    )


@login_required
def finding_reassess(request: HttpRequest, pk) -> HttpResponse:
    finding = _finding_for_user(request, pk)
    return campaign_create(request, finding.program_id, finding=finding)


@login_required
def program_control_search(request: HttpRequest, program_pk) -> HttpResponse:
    program = _program_for_user(request, program_pk, manage=True, action="create")
    if not program.current_baseline_id:
        return render(
            request,
            "management/_control_search_results.html",
            {"missing_release": True},
        )
    query = request.GET.get("q", "").strip()
    domain_ids = _valid_uuids(request.GET.getlist("domains"))
    source_ids = _valid_uuids(request.GET.getlist("sources"))

    def narrow(items):
        if domain_ids:
            items = items.filter(control__domain_id__in=domain_ids)
        if source_ids:
            items = items.filter(control__reference_mappings__reference__source_id__in=source_ids)
        if query:
            items = items.filter(
                Q(control__code__icontains=query)
                | Q(control__title__icontains=query)
                | Q(control__domain__code__icontains=query)
                | Q(control__domain__name__icontains=query)
            )
        return items

    baseline_controls = program.current_baseline.controls
    controls = narrow(baseline_controls.select_related("control__domain", "owner"))
    if program.unit_id:
        controls = controls.filter(execution_mode="LOCAL")
    controls = controls.order_by("control__source_order", "control__code").distinct()
    total = controls.count()
    # A unit campaign assesses its local controls only: say so when the match is all organizational.
    central_codes = (
        list(
            narrow(baseline_controls.exclude(execution_mode="LOCAL"))
            .order_by("control__code")
            .values_list("control__code", flat=True)
            .distinct()[:5]
        )
        if program.unit_id and not total
        else []
    )
    search_url = reverse("compliance:program-control-search", args=[program.pk])
    if request.GET.get("add_all"):
        # Union the matches with the caller's current selection instead of the page
        # alone, so "Add all" never drops controls picked before the filter changed.
        selected_ids = set(_valid_uuids(request.GET.getlist("controls"))) | {
            str(pk) for pk in controls.values_list("pk", flat=True)
        }
        items = (
            program.current_baseline.controls.filter(pk__in=selected_ids)
            .select_related("control__domain", "owner")
            .order_by("control__source_order", "control__code")
        )
        return render(
            request,
            "management/_control_picker_chips.html",
            {
                "field_name": "controls",
                "items": [
                    {
                        "id": str(item.pk),
                        "code": item.control.code,
                        "title": item.control.title,
                        "domain": item.control.domain.name,
                        "owner": holder_label(item, "owner") or gettext("Not allocated"),
                    }
                    for item in items
                ],
            },
        )
    page = Paginator(controls, PAGE_SIZE).get_page(request.GET.get("page"))
    selected = set(request.GET.getlist("controls"))
    # As start_campaign counts them: a control open in an active campaign is left out of a new one.
    busy = dict(
        ControlAssessment.objects.filter(
            campaign__program=program,
            campaign__status=CampaignStatus.ACTIVE,
            program_control__control__code__in=[item.control.code for item in page.object_list],
        )
        .exclude(state__in=CLOSED_ASSESSMENT_STATES)
        .values_list("program_control__control__code", "campaign__name")
    )
    for item in page.object_list:
        item.selected = str(item.pk) in selected
        item.code = item.control.code
        item.title = item.control.title
        item.domain = str(item.control.domain)
        item.in_campaign = busy.get(item.control.code, "")
        from compliance.services.procedures import approved_tests

        item.approved_test_count = len(approved_tests(item))
    add_all_params = {"add_all": "1"}
    if query:
        add_all_params["q"] = query
    if domain_ids:
        add_all_params["domains"] = domain_ids
    if source_ids:
        add_all_params["sources"] = source_ids
    return render(
        request,
        "management/_control_search_results.html",
        {
            "page": page,
            "query": query,
            "search_url": search_url,
            "release_id": "",
            "campaign_preparation": True,
            "total": total,
            "central_codes": central_codes,
            # This view only backs CampaignForm's "controls" field, so the target id
            # of its selected-controls chip container can be hardcoded here.
            "add_all_url": f"{search_url}?{urlencode(add_all_params, doseq=True)}",
            "add_all_target": "id_controls_selected",
        },
    )


@login_required
@require_POST
def campaign_cancel(request: HttpRequest, pk) -> HttpResponse:
    campaign = get_object_or_404(
        AssessmentCampaign.objects.select_related("program"),
        pk=pk,
    )
    ensure_program_access(request.user, campaign.program, manage=True, action="delete")
    try:
        cancel_campaign(
            campaign,
            request.user,
            reason=request.POST.get("reason", ""),
        )
    except ValidationError as exc:
        messages.error(request, _error_message(exc))
    else:
        messages.success(request, gettext("Campaign cancelled with preserved history."))
    return redirect("compliance:campaign-detail", pk=pk)


@login_required
@require_POST
def program_archive(request: HttpRequest, pk) -> HttpResponse:
    program = _program_for_user(request, pk, manage=True, action="delete")
    try:
        archive_program(
            program,
            request.user,
            reason=request.POST.get("reason", ""),
        )
    except ValidationError as exc:
        messages.error(request, _error_message(exc))
    else:
        messages.success(request, gettext("Program archived."))
    return redirect("compliance:program-detail", pk=pk)


@login_required
@require_POST
def campaign_close(request: HttpRequest, pk) -> HttpResponse:
    campaign = get_object_or_404(AssessmentCampaign.objects.select_related("program"), pk=pk)
    ensure_program_access(request.user, campaign.program, manage=True, action="update")
    try:
        close_campaign_with_open_items(campaign, request.user, reason=request.POST.get("reason", ""))
    except ValidationError as exc:
        messages.error(request, _error_message(exc))
    else:
        messages.success(request, gettext("Campaign closed; open assessments were removed with the reason."))
    return redirect("compliance:campaign-detail", pk=pk)


@login_required
@require_POST
def assessment_remove(request: HttpRequest, pk) -> HttpResponse:
    assessment = get_object_or_404(
        scoped_assessments(request.user).select_related("campaign__program"), pk=pk
    )
    ensure_program_access(request.user, assessment.campaign.program, manage=True, action="delete")
    try:
        remove_assessment(assessment, request.user, reason=request.POST.get("reason", ""))
    except ValidationError as exc:
        messages.error(request, _error_message(exc))
    else:
        messages.success(request, gettext("Assessment removed from the campaign."))
    return redirect("compliance:campaign-detail", pk=assessment.campaign_id)


@login_required
def campaign_visibility(request: HttpRequest, pk) -> HttpResponse:
    """Who sees the campaign; its program's managers change it."""
    campaign = get_object_or_404(authorized_campaigns(request.user).select_related("program"), pk=pk)
    ensure_program_access(request.user, campaign.program, manage=True, action="update")
    form = CampaignVisibilityForm(request.POST or None, instance=campaign)
    if request.method == "POST" and form.is_valid():
        before = visibility_payload(campaign)
        with transaction.atomic():
            form.save()
            AuditEvent.append(
                action="COMPLIANCE_CAMPAIGN_VISIBILITY_CHANGED",
                object_type="compliance.assessmentcampaign",
                object_id=str(campaign.pk),
                actor=request.user,
                before=before,
                after=visibility_payload(campaign),
            )
        messages.success(request, gettext("Campaign visibility saved."))
        return redirect("compliance:campaign-detail", pk=campaign.pk)
    return render(
        request,
        "compliance/form.html",
        {
            "form": form,
            "title": gettext("Campaign visibility"),
            "cancel_url": reverse("compliance:campaign-detail", args=[campaign.pk]),
            "program": campaign.program,
        },
    )


@compliance_access
def campaign_detail(request: HttpRequest, pk) -> HttpResponse:
    campaign = get_object_or_404(
        authorized_campaigns(request.user).select_related("program", "baseline"), pk=pk
    )  # its visibility (core.visibility) may show it outside the program's unit
    assessments = list(
        campaign.assessments.select_related("program_control__control", "executor", "reviewer", "removed_by")
    )
    labels = dict(AssessmentState.choices)
    counts = Counter(item.state for item in assessments)
    in_scope = len(assessments) - counts[AssessmentState.REMOVED]
    # Reuse the detail page's action gates, including independent review and archival.
    from compliance.services.journey import assessment_guidance, assessment_roles

    pending = [item for item in assessments if item.state not in CLOSED_ASSESSMENT_STATES]
    scope_roles = {}
    for item in assessments:
        item.guidance = assessment_guidance(item, request.user, include_pending=False)
        item.user_roles = assessment_roles(
            item, request.user, guidance=item.guidance, scope_roles=scope_roles
        )
    pending.sort(
        key=lambda item: (not item.guidance["can_act"], item.due_date, item.program_control.control.code)
    )
    default_selection = (
        "pending"
        if campaign.status == CampaignStatus.ACTIVE and campaign.program.status != ProgramStatus.ARCHIVED
        else "all"
    )
    selection = request.GET.get("assessments", default_selection)
    if selection not in {"pending", "all"}:
        selection = default_selection
    visible_assessments = {"pending": pending, "all": assessments}[selection]
    if pending and default_selection == "pending":
        # The pending table already puts this reader's actionable assessments first.
        next_action = pending[0].guidance.copy()
        next_action["control_code"] = pending[0].program_control.control.code
        if not next_action["can_act"]:
            next_action["action"] = gettext("Pending control assessments")
        next_action["action_label"] = gettext("View campaign assessments")
        next_action["action_url"] = (
            "#campaign-assessments" if selection == "pending" else "?assessments=pending#campaign-assessments"
        )
    else:
        next_action = {**campaign_next_action(campaign, assessments), "can_act": False}
    progress = {
        "total": in_scope,
        "approved": counts[AssessmentState.APPROVED],
        "percent": round(100 * counts[AssessmentState.APPROVED] / in_scope) if in_scope else 0,
        "states": [
            (labels[state], counts[state])
            for state in (
                AssessmentState.DRAFT,
                AssessmentState.IN_PROGRESS,
                AssessmentState.SUBMITTED,
                AssessmentState.RETURNED,
                AssessmentState.APPROVED,
                AssessmentState.REMOVED,
            )
            if counts[state]
        ],
    }
    from compliance.services.scf_translations import attach_control_translations

    attach_control_translations(
        [item.program_control.control for item in visible_assessments], include_domains=False
    )
    return render(
        request,
        "compliance/campaign_detail.html",
        {
            "campaign": campaign,
            "assessments": assessments,
            "visible_assessments": visible_assessments,
            "assessment_selection": selection,
            "assessment_filters": [
                ("pending", gettext("Pending control assessments"), len(pending)),
                ("all", gettext("All assessments and history"), len(assessments)),
            ],
            "progress": progress,
            "open_count": in_scope - counts[AssessmentState.APPROVED],
            "next_action": next_action,
            "workflow_steps": ASSESSMENT_STEPS,
            "can_manage": can_manage_program(request.user, campaign.program),
            "can_reassign": can_manage_program(request.user, campaign.program, action="reassign"),
            "can_export": can_export_program(request.user, campaign.program),
        },
    )


ASSESSMENT_SORT_FIELDS = {
    "control": "program_control__control__code",
    "executor": ("executor__first_name", "executor__last_name", "executor__username"),
    "due": "due_date",
    "status": "state",
}


@compliance_access
def assessment_list(request: HttpRequest) -> HttpResponse:
    request.GET = _canonical_filter_params(request.GET, "state", LEGACY_ASSESSMENT_STATES)
    queryset = scoped_assessments(request.user)
    queryset = archive_filter(queryset, request.GET)
    query = request.GET.get("q", "").strip()
    state = request.GET.get("state", "").strip()
    focus = request.GET.get("focus", "").strip()
    campaign_id = request.GET.get("campaign", "").strip()
    state = LEGACY_ASSESSMENT_STATES.get(state, state)  # links saved before the English codes
    if state not in {"", *AssessmentState.values}:
        state = ""
    if focus not in {"", "open", "overdue", "latest-approved", "mine", "review"}:
        focus = ""
    visible_campaigns = list(
        AssessmentCampaign.objects.filter(
            pk__in=scoped_assessments(request.user).values("campaign_id")
        ).select_related("program")
    )
    allowed_campaigns = {"", *[str(campaign.pk) for campaign in visible_campaigns]}
    if campaign_id not in allowed_campaigns:
        campaign_id = ""
    if query:
        queryset = queryset.filter(
            Q(program_control__control__code__icontains=query)
            | Q(program_control__control__title__icontains=query)
            | Q(campaign__name__icontains=query)
            | Q(campaign__program__code__icontains=query)
            | Q(campaign__program__name__icontains=query)
            | Q(executor__first_name__icontains=query)
            | Q(executor__last_name__icontains=query)
            | Q(executor__username__icontains=query)
        )

    queryset = filter_field(
        queryset, request.GET, "state", "state", default=state, allowed={"", *AssessmentState.values}
    )

    queryset = filter_field(
        queryset, request.GET, "campaign", "campaign_id", default=campaign_id, allowed=allowed_campaigns
    )

    def _filter_focus(queryset, focus):
        if focus in {"open", "overdue"}:
            queryset = queryset.filter(campaign__status=CampaignStatus.ACTIVE).exclude(
                state__in=CLOSED_ASSESSMENT_STATES
            )
            if focus == "overdue":
                queryset = queryset.filter(due_date__lt=timezone.localdate())
        elif focus == "latest-approved":
            # Keyed by program and SCF control code, so catalog upgrades and baseline revisions keep continuity.
            latest_approved = ControlAssessment.objects.filter(
                program_control__baseline__program_id=OuterRef("program_control__baseline__program_id"),
                program_control__control__code=OuterRef("program_control__control__code"),
                state=AssessmentState.APPROVED,
            ).order_by("-approved_at", "-pk")
            queryset = queryset.filter(
                state=AssessmentState.APPROVED,
                pk=Subquery(latest_approved.values("pk")[:1]),
            )
        elif focus == "mine":
            queryset = queryset.filter(
                held_by_q(request.user, "executor"),
                campaign__status=CampaignStatus.ACTIVE,
            ).exclude(state__in=CLOSED_ASSESSMENT_STATES)
        elif focus == "review":
            queryset = queryset.filter(pk__in=review_queue_assessments(request.user).values("pk"))
        return queryset

    queryset = filter_options(
        queryset,
        request.GET,
        "focus",
        focus,
        _filter_focus,
        allowed={"", "open", "overdue", "latest-approved", "mine", "review"},
    )
    eligible_programs = [
        program
        for program in scoped_programs(
            request.user,
            capability=CapabilityCode.COMPLIANCE_PROGRAMS_MANAGE,
        )
        if can_manage_program(request.user, program, action="create")
        and program.current_baseline_id
        and program.status != ProgramStatus.ARCHIVED
        and program.current_baseline.state == BaselineState.ACTIVE
    ]
    from compliance.services.journey import assessment_guidance, assessment_roles

    # Keep actionable membership in SQL; project guidance only for the rendered page.
    pending = (
        queryset.filter(campaign__status=CampaignStatus.ACTIVE)
        .exclude(campaign__program__status=ProgramStatus.ARCHIVED)
        .exclude(state__in=CLOSED_ASSESSMENT_STATES)
    )
    executable_programs = [
        program.pk
        for program in ComplianceProgram.objects.filter(pk__in=pending.values("campaign__program_id"))
        if can_execute_program(request.user, program)
    ]
    mine = pending.filter(
        Q(
            held_by_q(request.user, "executor"),
            state__in=ASSESSMENT_EXECUTOR_STATES,
            campaign__program_id__in=executable_programs,
        )
        | Q(pk__in=review_queue_assessments(request.user).values("pk"))
    )
    first = mine.order_by("due_date", "program_control__control__code", "pk").first()
    guidance = {}
    next_action = None
    if first:
        guidance[first.pk] = assessment_guidance(first, request.user, include_pending=False)
        next_action = {
            **guidance[first.pk],
            "action": f"{first.campaign.program.code} / {first.program_control.control.code} · {guidance[first.pk]['action']}",
        }
    selected_campaign = next((item for item in visible_campaigns if str(item.pk) == campaign_id), None)
    default_selection = (
        "all"
        if focus
        or state
        or request.GET.get("program_archived") == "true"
        or request.GET.get("status") == "ARCHIVED"
        or (selected_campaign and selected_campaign.status != CampaignStatus.ACTIVE)
        else "pending"
    )
    history_filter = (
        state in CLOSED_ASSESSMENT_STATES
        or focus == "latest-approved"
        or request.GET.get("program_archived") == "true"
        or (selected_campaign and selected_campaign.status != CampaignStatus.ACTIVE)
    )
    # A submitted filter form carries its source inbox separately from an explicit tab.
    # Choosing a historical criterion opens history even when submitted from Pending.
    selection = request.GET.get("assessments")
    if selection is None:
        selection = "all" if history_filter else request.GET.get("assessment_inbox", default_selection)
    if selection not in {"pending", "all"}:
        selection = default_selection
    selected = {"pending": pending, "all": queryset}[selection]
    selected = apply_sort(selected, request, ASSESSMENT_SORT_FIELDS)
    if selection != "all" and request.GET.get("sort", "").removeprefix("-") not in ASSESSMENT_SORT_FIELDS:
        selected = selected.order_by(
            Case(When(pk__in=mine.values("pk"), then=Value(0)), default=Value(1)),
            "due_date",
            "program_control__control__code",
            "pk",
        )
    from compliance.services.scf_translations import attach_control_translations

    page = _page(request, selected)
    attach_control_translations(
        [item.program_control.control for item in page.object_list], include_domains=False
    )
    focus_labels = {
        "open": gettext("open assessments in running campaigns"),
        "overdue": gettext("Overdue assessments in running campaigns"),
        "latest-approved": gettext("last approved assessment per control"),
        "mine": gettext("my open assessments"),
        "review": gettext("awaiting my review"),
    }
    scope_roles = {}
    for assessment in page:
        assessment.can_execute = can_execute_assessment(request.user, assessment)
        assessment.guidance = guidance.get(assessment.pk) or assessment_guidance(
            assessment, request.user, include_pending=False
        )
        assessment.user_roles = assessment_roles(
            assessment, request.user, guidance=assessment.guidance, scope_roles=scope_roles
        )
    filters = list_filter_context(
        clear_url=f"{reverse('compliance:assessment-list')}?assessments={selection}",
        total=page.paginator.count,
        filter_id="assessment-filters",
        hidden={"assessment_inbox": selection},
        controls=[
            archive_filter_control(request.GET),
            search_filter(
                "q",
                gettext("Search"),
                query,
                placeholder=gettext("Control, campaign, program or assessor"),
            ),
            choice_filter(
                "focus",
                gettext("Focus"),
                focus,
                [
                    ("mine", gettext("My open assessments")),
                    ("review", gettext("Awaiting my review")),
                    ("open", gettext("Open in running campaigns")),
                    ("overdue", gettext("Overdue in running campaigns")),
                    ("latest-approved", gettext("Last approved by control")),
                ],
                empty_label=gettext("All"),
            ),
            choice_filter(
                "state",
                gettext("Status"),
                state,
                AssessmentState.choices,
                empty_label=gettext("All statuses"),
            ),
            choice_filter(
                "campaign",
                gettext("Campaign"),
                campaign_id,
                [
                    (campaign.pk, f"{campaign.program.code} · {campaign.name}")
                    for campaign in visible_campaigns
                ],
                empty_label=gettext("All campaigns"),
            ),
        ],
        active_labels=[
            gettext("search: “{value0}”").format(value0=f"{query}") if query else None,
            focus_labels.get(focus),
            dict(AssessmentState.choices).get(state),
            next(
                (
                    f"{campaign.program.code} · {campaign.name}"
                    for campaign in visible_campaigns
                    if str(campaign.pk) == campaign_id
                ),
                None,
            ),
        ],
    )
    return render(
        request,
        "compliance/assessment_list.html",
        {
            "assessments": page,
            "assessment_selection": selection,
            "assessment_filters": [
                ("pending", gettext("Pending control assessments"), pending.count()),
                ("all", gettext("All assessments and history"), queryset.count()),
            ],
            "next_action": next_action,
            "workflow_steps": ASSESSMENT_STEPS,
            "page": page,
            "query": query,
            "state": state,
            "focus": focus,
            "campaign": campaign_id,
            "total": page.paginator.count,
            "creation_options": _program_action_options(
                eligible_programs,
                "compliance:campaign-create",
                show_baseline=True,
            ),
            **filters,
        },
    )


EVIDENCE_SORT_FIELDS = {"title": "title", "program": "program__code", "kind": "kind", "erl": "erl_code"}


@compliance_access
def evidence_list(request: HttpRequest) -> HttpResponse:
    evidence = scoped_evidence(request.user)
    evidence = archive_filter(evidence, request.GET)
    query = request.GET.get("q", "").strip()
    kind = request.GET.get("kind", "").strip()
    sharing = request.GET.get("sharing", "").strip()
    if kind not in {"", *EvidenceKind.values}:
        kind = ""
    if sharing not in {"", "shared", "restricted"}:
        sharing = ""
    if query:
        evidence = evidence.filter(
            Q(title__icontains=query)
            | Q(description__icontains=query)
            | Q(original_name__icontains=query)
            | Q(url__icontains=query)
            | Q(erl_code__icontains=query)
            | Q(program__code__icontains=query)
            | Q(program__name__icontains=query)
            | Q(assessment__program_control__control__code__icontains=query)
        )

    evidence = filter_field(
        evidence, request.GET, "kind", "kind", default=kind, allowed={"", *EvidenceKind.values}
    )

    evidence = filter_field(
        evidence,
        request.GET,
        "sharing",
        "shared_with_descendants",
        default=sharing,
        allowed={"", "shared", "restricted"},
        true_value="shared",
    )
    editable_assessments = scoped_assessments(request.user).filter(
        held_by_q(request.user, "executor"),
        campaign__status=CampaignStatus.ACTIVE,
        state__in={
            AssessmentState.DRAFT,
            AssessmentState.IN_PROGRESS,
            AssessmentState.RETURNED,
        },
    )
    creation_options = [
        {
            "label": (
                f"{assessment.program_control.control.code} — {assessment.program_control.control.title}"
            ),
            "description": (f"{assessment.campaign.program.code} · {assessment.campaign.name}"),
            "url": reverse("compliance:assessment-detail", args=[assessment.pk]),
        }
        for assessment in editable_assessments
    ]
    evidence = apply_sort(evidence, request, EVIDENCE_SORT_FIELDS)
    page = _page(request, evidence)
    filters = list_filter_context(
        clear_url=reverse("compliance:evidence-list"),
        total=page.paginator.count,
        filter_id="evidence-filters",
        controls=[
            archive_filter_control(request.GET),
            search_filter(
                "q",
                gettext("Search"),
                query,
                placeholder=gettext("Evidence, file, ERL, program or control"),
            ),
            choice_filter(
                "kind",
                gettext("Type"),
                kind,
                EvidenceKind.choices,
                empty_label=gettext("All types"),
            ),
            choice_filter(
                "sharing",
                gettext("Visibility"),
                sharing,
                [("shared", gettext("Shareable")), ("restricted", gettext("Restricted"))],
                empty_label=gettext("All"),
            ),
        ],
        active_labels=[
            gettext("search: “{value0}”").format(value0=f"{query}") if query else None,
            dict(EvidenceKind.choices).get(kind),
            {"shared": gettext("shareable evidence"), "restricted": gettext("restricted evidence")}.get(
                sharing
            ),
        ],
    )
    return render(
        request,
        "compliance/evidence_list.html",
        {
            "evidence": page,
            "page": page,
            "downloadable_evidence": downloadable_evidence(request.user, page),
            "creation_options": creation_options,
            "query": query,
            "kind": kind,
            "sharing": sharing,
            **filters,
        },
    )


@compliance_access
def assessment_detail(request: HttpRequest, pk, *, review_form=None, return_form=None) -> HttpResponse:
    assessment = _assessment_for_user(request, pk)
    central = inherited_result(assessment.program_control)
    editable = assessment.campaign.status == CampaignStatus.ACTIVE and assessment.state in {
        AssessmentState.DRAFT,
        AssessmentState.IN_PROGRESS,
        AssessmentState.RETURNED,
    }
    can_manage = can_manage_program(request.user, assessment.campaign.program)
    can_execute = can_execute_assessment(request.user, assessment)
    # Tests are fixed at campaign start; only the program manager adds an approved test afterwards.
    can_add_test = editable and can_manage_program(request.user, assessment.campaign.program, action="create")
    from compliance.services.journey import assessment_guidance

    next_action = assessment_guidance(assessment, request.user)
    runs = list(assessment.test_runs.all())
    reviewer_turn = (
        assessment.state == AssessmentState.SUBMITTED
        and assessment.campaign.status == CampaignStatus.ACTIVE
        and request.user.pk != assessment.submitted_by_id
        and not holds(request.user, assessment, "executor")
        and (unassigned(assessment, "reviewer") or holds(request.user, assessment, "reviewer"))
    )
    from compliance.services.scf_translations import (
        attach_control_translations,
        attach_snapshot_objective_translations,
    )

    attach_control_translations([assessment.program_control.control], include_domains=False)
    objective_rows = objective_review_rows(assessment, runs)
    localized_snapshot_objectives = attach_snapshot_objective_translations(
        [row["objective"] for row in objective_rows]
    )
    for row, localized_obj in zip(objective_rows, localized_snapshot_objectives, strict=False):
        row["objective"] = localized_obj
    return render(
        request,
        "compliance/assessment_detail.html",
        {
            "assessment": assessment,
            "return_context": assessment_return_context(assessment) if editable else None,
            "central_result": central,
            "next_action": next_action,
            "workflow_steps": ASSESSMENT_STEPS,
            "submission_blocked": bool(next_action.get("pending")),
            "can_add_test": can_add_test,
            "can_create_test": editable and can_manage,
            "test_form": AssessmentTestForm(assessment=assessment) if can_add_test else None,
            "runs": runs,
            "objective_rows": objective_rows,
            "can_execute": can_execute,
            "can_reassign": assessment.campaign.status == CampaignStatus.ACTIVE
            and assessment.state not in CLOSED_ASSESSMENT_STATES
            and can_manage_program(request.user, assessment.campaign.program, action="reassign"),
            "can_export": can_export_program(request.user, assessment.campaign.program),
            # Submissions, returns and approvals with their notes; review_notes keeps only the last.
            "review_history": AuditEvent.objects.filter(
                object_type=assessment._meta.label_lower,
                object_id=str(assessment.pk),
                action__startswith="WORKFLOW_",
            )
            .select_related("actor")
            .order_by("id"),
            "downloadable_evidence": downloadable_evidence(request.user, assessment.evidence.all()),
            "can_review": reviewer_turn and can_review_program(request.user, assessment.campaign.program),
            "can_validate": reviewer_turn
            and can_review_program(request.user, assessment.campaign.program, action="approve"),
            "can_withdraw": holds(request.user, assessment, "executor")
            and assessment.state == AssessmentState.SUBMITTED
            and assessment.campaign.status == CampaignStatus.ACTIVE
            and can_execute_program(request.user, assessment.campaign.program),
            "evidence_form": EvidenceForm(assessment=assessment, user=request.user),
            "return_form": return_form or AssessmentReturnForm(prefix="return"),
            "review_form": review_form
            or AssessmentReviewForm(
                program=assessment.campaign.program,
                can_coordinate=can_coordinate_findings(request.user, assessment.campaign.program)
                and (
                    assessment.result in {ConformityResult.PARTIAL, ConformityResult.NONCONFORMING}
                    or assessment.test_runs.filter(result=TestResult.FAIL).exists()
                ),
                owner=assessment.program_control.owner_holder or assessment.program_control.owner_id,
            ),
        },
    )


@login_required
@require_POST
def assessment_add_test(request: HttpRequest, pk) -> HttpResponse:
    assessment = _assessment_for_user(request, pk)
    form = AssessmentTestForm(request.POST, assessment=assessment)
    if form.is_valid():
        try:
            add_assessment_test(assessment, request.user, form.cleaned_data["test"].pk)
        except ValidationError as exc:
            messages.error(request, _error_message(exc))
        else:
            messages.success(
                request, gettext("Test added to the assessment. Record the result before submitting.")
            )
    else:
        messages.error(request, "; ".join(sum(form.errors.values(), [])))
    return redirect("compliance:assessment-detail", pk=assessment.pk)


@login_required
@transaction.atomic
def assessment_execute(request: HttpRequest, pk) -> HttpResponse:
    assessment = _assessment_for_user(request, pk)
    if request.method == "POST":
        from work.project_services import lock_graph

        lock_graph()
        assessment = (
            ControlAssessment.objects.select_for_update(of=("self", "campaign"))
            .select_related("campaign", "program_control__control", "finding_retest__finding")
            .prefetch_related("evidence__collectedexecutionevidence_set__execution")
            .get(pk=assessment.pk)
        )
    if not can_execute_assessment(request.user, assessment):
        raise PermissionDenied
    data = request.POST if request.method == "POST" else None
    form = AssessmentForm(data, instance=assessment, user=request.user)
    proposal_form = CorrectionProposalForm(data, assessment=assessment)
    update_proposal = request.method == "POST" and "proposal-present" in request.POST
    retest = getattr(assessment, "finding_retest", None)
    retest_form = FindingRetestForm(data, instance=retest, prefix="retest") if retest else None
    tests = assessment.test_runs.all()
    formset = TestExecutionFormSet(
        data,
        queryset=tests,
        prefix="tests",
    )
    source_choices = [
        *AssessmentMethod.choices,
        *((str(run.pk), gettext("Test: %(name)s") % {"name": run.reference_label}) for run in tests),
    ]
    from compliance.services.scf_translations import (
        attach_control_translations,
        attach_snapshot_objective_translations,
    )

    attach_control_translations([assessment.program_control.control], include_domains=False)
    localized_objectives = attach_snapshot_objective_translations(
        assessment.snapshot.get("assessment_objectives", [])
    )
    existing_outcomes = {row["code"]: row for row in assessment.objective_results}
    objective_forms = [
        AssessmentObjectiveForm(
            data,
            objective=objective,
            outcome=existing_outcomes.get(objective["code"], {}),
            source_choices=source_choices,
        )
        for objective in localized_objectives
    ]
    evidence_form = EvidenceForm(
        data,
        request.FILES or None,
        assessment=assessment,
        user=request.user,
        prefix="evidence",
        empty_permitted=True,
        use_required_attribute=False,
    )
    reuse_ids = request.POST.getlist("reuse_evidence")
    if request.method == "POST":
        valid = all(
            [
                form.is_valid(),
                not update_proposal or proposal_form.is_valid(),
                formset.is_valid(),
                evidence_form.is_valid(),
                retest_form is None or retest_form.is_valid(),
                *[row.is_valid() for row in objective_forms],
            ]
        )
        if valid:
            if evidence_form.has_changed() or reuse_ids:
                require_modules(request, "compliance-evidence")
            try:
                with transaction.atomic():
                    item = form.save(commit=False)
                    item.state = AssessmentState.IN_PROGRESS
                    previous_proposal = item.correction_proposal
                    if update_proposal:
                        proposal = proposal_form.proposal(request.user)
                        # A save with unchanged values retains the original proposer.
                        fields = ("title", "description", "owner", "due_date")
                        if any(proposal.get(key) != previous_proposal.get(key) for key in fields):
                            item.correction_proposal = proposal
                    item.objective_results = [
                        outcome for row in objective_forms if (outcome := row.outcome())
                    ]
                    item.save()
                    if item.correction_proposal != previous_proposal:
                        from core.review import record_transition

                        record_transition(
                            item,
                            request.user,
                            "CORRECTION_PROPOSAL",
                            metadata={
                                "previous": previous_proposal,
                                "proposal": item.correction_proposal,
                            },
                        )
                    form.save_m2m()
                    formset.save()
                    added_evidence = None
                    if evidence_form.has_changed():
                        data = evidence_form.cleaned_data
                        added_evidence = create_evidence(
                            actor=request.user,
                            program=assessment.campaign.program,
                            assessment=assessment,
                            title=data["title"],
                            description=data["description"],
                            upload=data["file"],
                            erl_code=data["erl_code"],
                            shared=data["shared_with_descendants"],
                            supersedes=data["supersedes"],
                            valid_until=data["valid_until"],
                        )
                    if retest_form is not None:
                        retest = retest_form.save(commit=False)
                        retest.evidence = retest.evidence or added_evidence
                        retest.save()
                    # Ticked earlier evidence is attached in the same save, so typed fields survive.
                    for source in EvidenceArtifact.objects.filter(
                        program_id=assessment.campaign.program_id, pk__in=reuse_ids
                    ):
                        reuse_evidence(actor=request.user, assessment=assessment, source=source)
            except ValidationError as exc:
                form.add_error(None, _error_message(exc))
            else:
                if request.POST.get("intent") == "submit":
                    try:
                        submit_assessment(assessment, request.user)
                    except ValidationError as exc:
                        prerequisites = set(map(str, assessment_submission_issues(assessment)))
                        unexpected = [message for message in exc.messages if message not in prerequisites]
                        if prerequisites and not unexpected:
                            # The execution page lists each actionable issue once, with its destination.
                            messages.warning(
                                request, gettext("Draft saved. Resolve the pending items before submitting.")
                            )
                        else:
                            # Keep state, permission or campaign errors that are not field prerequisites.
                            messages.warning(request, "; ".join(unexpected) or _error_message(exc))
                        return redirect("compliance:assessment-execute", pk=assessment.pk)
                    messages.success(
                        request, gettext("Assessment submitted for conformity review of the 2nd line.")
                    )
                elif request.POST.get("intent") == "save":
                    messages.success(
                        request, gettext("Draft and evidence saved. You can continue on this screen.")
                    )
                    return redirect(
                        reverse(
                            "compliance:assessment-execute",
                            args=[assessment.pk],
                            fragment="assessment-evidence"
                            if evidence_form.has_changed() or reuse_ids
                            else None,
                        )
                    )
                else:
                    messages.success(request, gettext("Execution saved in draft."))
                return redirect("compliance:assessment-detail", pk=assessment.pk)
    return render(
        request,
        "compliance/assessment_execute.html",
        {
            "assessment": assessment,
            "return_context": assessment_return_context(assessment),
            "form": form,
            "proposal_form": proposal_form,
            "formset": formset,
            # An approved test not yet in the assessment (approved after the campaign started).
            "late_approved_tests": AssessmentTestForm(assessment=assessment).fields["test"].queryset.exists(),
            "objective_forms": objective_forms,
            "retest_form": retest_form,
            "evidence_form": evidence_form,
            "downloadable_evidence": downloadable_evidence(request.user, assessment.evidence.all()),
            "reusable_evidence": reusable_evidence(assessment, user=request.user),
            "reuse_selected": reuse_ids,
            "submission_issues": assessment_submission_issues(assessment) if request.method == "GET" else [],
        },
    )


@login_required
@require_POST
def assessment_submit(request: HttpRequest, pk) -> HttpResponse:
    assessment = _assessment_for_user(request, pk)
    try:
        submit_assessment(assessment, request.user)
    except ValidationError as exc:
        messages.error(request, _error_message(exc))
    else:
        messages.success(request, gettext("Assessment submitted for conformity review of the 2nd line."))
    return redirect("compliance:assessment-detail", pk=assessment.pk)


@login_required
@require_POST
def assessment_review(request: HttpRequest, pk, decision: str) -> HttpResponse:
    assessment = _assessment_for_user(request, pk)
    if not can_review_program(
        request.user,
        assessment.campaign.program,
        action="approve" if decision == "approve" else "review",
    ):
        raise PermissionDenied
    returning = decision == "return"
    return_prefix = "return" if "return-notes" in request.POST or "return-section" in request.POST else None
    form = (
        AssessmentReturnForm(request.POST, prefix=return_prefix)
        if returning
        else AssessmentReviewForm(
            request.POST,
            program=assessment.campaign.program,
            can_coordinate=decision == "approve"
            and can_coordinate_findings(
                request.user,
                assessment.campaign.program,
                action="create",
            )
            and (
                assessment.result in {ConformityResult.PARTIAL, ConformityResult.NONCONFORMING}
                or assessment.test_runs.filter(result=TestResult.FAIL).exists()
            ),
            owner=assessment.program_control.owner_holder or assessment.program_control.owner_id,
        )
    )
    if form.is_valid():
        try:
            if decision == "approve":
                data = form.cleaned_data
                finding_details = {
                    key: data[key] for key in ("severity", "remediation_due_date") if data.get(key)
                }
                action_details = None
                if data.get("create_action"):
                    action_details = {
                        key: data[f"action_{key}"] for key in ("title", "description", "owner", "due_date")
                    }
                approve_assessment(
                    assessment,
                    request.user,
                    data["notes"],
                    finding_details=finding_details,
                    action_details=action_details,
                )
                if finding_details or action_details:
                    messages.success(
                        request, gettext("Approved review and referral of the registered correction.")
                    )
                    return redirect("compliance:finding-detail", pk=assessment.findings.get().pk)
            else:
                return_assessment(
                    assessment, request.user, form.cleaned_data["notes"], section=form.cleaned_data["section"]
                )
        except ValidationError as exc:
            form.add_error(None, _error_message(exc))
        else:
            messages.success(
                request,
                gettext("Assessment approved.")
                if decision == "approve"
                else gettext("Assessment returned to its executor."),
            )
            if decision == "approve" and request.POST.get("next"):
                next_assessment = review_queue_assessments(request.user).exclude(pk=assessment.pk).first()
                if next_assessment:
                    return redirect("compliance:assessment-detail", pk=next_assessment.pk)
                messages.info(request, gettext("No more assessments awaiting your review."))
                return redirect(f"{reverse('compliance:assessment-list')}?focus=review")
            return redirect("compliance:assessment-detail", pk=assessment.pk)
    return assessment_detail(
        request, pk, return_form=form if returning else None, review_form=None if returning else form
    )


@login_required
def assessment_reassign(request: HttpRequest, pk) -> HttpResponse:
    assessment = _assessment_for_user(request, pk)
    if not can_manage_program(request.user, assessment.campaign.program, action="reassign"):
        raise PermissionDenied
    posted = request.POST.get("field") if request.method == "POST" else None
    forms = {
        field: AssessmentReassignForm(
            request.POST if field == posted else None, assessment=assessment, field=field
        )
        for field in ("executor", "reviewer")
    }
    if posted in forms and forms[posted].is_valid():
        service = reassign_assessment_executor if posted == "executor" else reassign_assessment_reviewer
        data = forms[posted].cleaned_data
        try:
            service(assessment, request.user, data["person"], reason=data["reason"])
        except ValidationError as exc:
            forms[posted].add_error(None, _error_message(exc))
        else:
            messages.success(request, gettext("Responsible reassigned"))
            return redirect("compliance:assessment-detail", pk=assessment.pk)
    return render(request, "compliance/assessment_reassign.html", {"assessment": assessment, "forms": forms})


@login_required
@require_POST
def assessment_withdraw(request: HttpRequest, pk) -> HttpResponse:
    assessment = _assessment_for_user(request, pk)
    try:
        withdraw_assessment(assessment, request.user, reason=request.POST.get("reason", ""))
    except ValidationError as exc:
        messages.error(request, _error_message(exc))
    else:
        messages.success(request, gettext("Assessment withdrawn to draft for adjustments."))
    return redirect("compliance:assessment-detail", pk=assessment.pk)


@login_required
@require_POST
def evidence_upload(request: HttpRequest, pk) -> HttpResponse:
    assessment = _assessment_for_user(request, pk)
    if (
        assessment.campaign.status != CampaignStatus.ACTIVE
        or not holds(request.user, assessment, "executor")
        or assessment.state
        not in {
            AssessmentState.DRAFT,
            AssessmentState.IN_PROGRESS,
            AssessmentState.RETURNED,
        }
    ):
        raise PermissionDenied
    form = EvidenceForm(request.POST, request.FILES, assessment=assessment, user=request.user)
    if form.is_valid():
        try:
            create_evidence(
                actor=request.user,
                program=assessment.campaign.program,
                assessment=assessment,
                title=form.cleaned_data["title"],
                description=form.cleaned_data["description"],
                upload=form.cleaned_data["file"],
                erl_code=form.cleaned_data["erl_code"],
                shared=form.cleaned_data["shared_with_descendants"],
                supersedes=form.cleaned_data["supersedes"],
                valid_until=form.cleaned_data["valid_until"],
            )
        except ValidationError as exc:
            messages.error(request, _error_message(exc))
        else:
            messages.success(request, gettext("Evidence recorded with hash SHA-256."))
    else:
        messages.error(request, "; ".join(sum(form.errors.values(), [])))
    return redirect(
        reverse("compliance:assessment-detail", args=[assessment.pk], fragment="assessment-evidence")
    )


@login_required
@require_POST
def evidence_remove(request: HttpRequest, pk) -> HttpResponse:
    evidence = get_object_or_404(EvidenceArtifact.objects.select_related("assessment__executor"), pk=pk)
    if not evidence.assessment_id or not holds(request.user, evidence.assessment, "executor"):
        raise PermissionDenied
    assessment_id = evidence.assessment_id
    try:
        delete_evidence(actor=request.user, evidence=evidence)
    except ValidationError as exc:
        messages.error(request, _error_message(exc))
    else:
        messages.success(request, gettext("Draft evidence deleted."))
    return redirect("compliance:assessment-detail", pk=assessment_id)


# Readers see the record but not its files: say so instead of pretending it does not exist.
EXPORT_REFUSAL = gettext_lazy(
    "You can see this record, but downloading its files requires permission to export compliance records in its unit."
)


@login_required
def evidence_download(request: HttpRequest, pk) -> HttpResponse:
    evidence = get_object_or_404(scoped_evidence(request.user), pk=pk)
    if not evidence.file:
        raise Http404
    if not can_export_evidence(request.user, evidence):
        raise PermissionDenied(EXPORT_REFUSAL)
    AuditEvent.append(
        action="DOWNLOAD",
        object_type="compliance.evidenceartifact",
        object_id=str(evidence.pk),
        actor=request.user,
        source="WEB",
        metadata={"filename": evidence.original_name, "sha256": evidence.sha256},
    )
    from core.media_response import serve_private_file

    return serve_private_file(
        request,
        evidence.file,
        filename=evidence.original_name,
        content_type=evidence.mime_type or "application/octet-stream",
    )


ENGAGEMENT_SORT_FIELDS = {
    "reference": "reference",
    "company": "audit_firm",
    "start": "starts_on",
    "status": "status",
}


@compliance_access
def external_audit_engagement_list(request: HttpRequest) -> HttpResponse:
    visible_findings = scoped_findings(request.user)
    visible_reports = ExternalAuditReport.objects.filter(
        Q(program__in=scoped_programs(request.user)) | Q(findings__in=visible_findings)
    ).distinct()
    engagements = scoped_external_audit_engagements(request.user).prefetch_related(
        Prefetch(
            "diligences",
            queryset=scoped_external_audit_diligences(request.user),
        ),
        Prefetch("reports", queryset=visible_reports),
    )
    engagements = archive_filter(engagements, request.GET)
    query = request.GET.get("q", "").strip()
    status = request.GET.get("status", "").strip()
    if status not in {"", *ExternalAuditEngagementStatus.values}:
        status = ""
    if query:
        engagements = engagements.filter(
            Q(reference__icontains=query)
            | Q(title__icontains=query)
            | Q(audit_firm__icontains=query)
            | Q(scope__icontains=query)
            | Q(program__code__icontains=query)
            | Q(program__name__icontains=query)
        )

    engagements = filter_field(
        engagements,
        request.GET,
        "status",
        "status",
        default=status,
        allowed={"", *ExternalAuditEngagementStatus.values},
    )
    eligible_programs = scoped_programs(
        request.user,
        capability=CapabilityCode.COMPLIANCE_EXTERNAL_AUDIT_MANAGE,
    )
    eligible_programs = [
        program
        for program in eligible_programs
        if can_manage_external_audit(request.user, program, action="create")
    ]
    engagements = apply_sort(engagements, request, ENGAGEMENT_SORT_FIELDS)
    page = _page(request, engagements)
    filters = list_filter_context(
        clear_url=reverse("compliance:external-audit-engagement-list"),
        total=page.paginator.count,
        filter_id="external-audit-engagement-filters",
        controls=[
            archive_filter_control(request.GET),
            search_filter(
                "q",
                gettext("Search"),
                query,
                placeholder=gettext("Reference, audit, company, scope or program"),
            ),
            choice_filter(
                "status",
                gettext("Status"),
                status,
                ExternalAuditEngagementStatus.choices,
                empty_label=gettext("All statuses"),
            ),
        ],
        active_labels=[
            gettext("search: “{value0}”").format(value0=f"{query}") if query else None,
            dict(ExternalAuditEngagementStatus.choices).get(status),
        ],
    )
    return render(
        request,
        "compliance/external_audit_engagement_list.html",
        {
            "engagements": page,
            "page": page,
            "query": query,
            "status": status,
            "creation_options": _program_action_options(
                eligible_programs,
                "compliance:external-audit-engagement-create",
            ),
            **filters,
        },
    )


@login_required
def external_audit_engagement_create(request: HttpRequest, program_pk) -> HttpResponse:
    program = get_object_or_404(
        scoped_programs(
            request.user,
            capability=CapabilityCode.COMPLIANCE_EXTERNAL_AUDIT_MANAGE,
        ),
        pk=program_pk,
    )
    if not can_manage_external_audit(request.user, program, action="create"):
        raise PermissionDenied
    form = ExternalAuditEngagementForm(request.POST or None, program=program)
    if request.method == "POST" and form.is_valid():
        try:
            engagement = create_external_audit_engagement(
                program=program,
                actor=request.user,
                reference=form.cleaned_data["reference"],
                title=form.cleaned_data["title"],
                audit_firm=form.cleaned_data["audit_firm"],
                scope=form.cleaned_data["scope"],
                starts_on=form.cleaned_data["starts_on"],
                expected_report_on=form.cleaned_data["expected_report_on"],
                notes=form.cleaned_data["notes"],
            )
        except ValidationError as exc:
            form.add_error(None, _error_message(exc))
        else:
            messages.success(request, gettext("External audit recorded."))
            return redirect("compliance:external-audit-engagement-detail", pk=engagement.pk)
    return render(
        request,
        "compliance/form.html",
        {
            "form": form,
            "title": gettext_lazy("Register audit or external campaign"),
            "cancel_url": reverse("compliance:program-detail", args=[program.pk]),
            "program": program,
        },
    )


@compliance_access
def external_audit_engagement_detail(request: HttpRequest, pk) -> HttpResponse:
    engagement = _external_audit_engagement_for_user(request, pk)
    can_manage = can_manage_external_audit(request.user, engagement.program)
    closure_issues = (
        external_audit_closure_issues(engagement)
        if can_manage and engagement.status != ExternalAuditEngagementStatus.CLOSED
        else []
    )
    return render(
        request,
        "compliance/external_audit_engagement_detail.html",
        {
            "engagement": engagement,
            "can_manage": can_manage,
            "followups": external_audit_followups(engagement),
            "closure_issues": closure_issues,
            "closure_event": AuditEvent.objects.filter(
                object_type=engagement._meta.label_lower,
                object_id=str(engagement.pk),
                action="WORKFLOW_CLOSE",
            )
            .select_related("actor")
            .order_by("-id")
            .first()
            if engagement.status == ExternalAuditEngagementStatus.CLOSED
            else None,
        },
    )


@login_required
@require_POST
def external_audit_engagement_close(request: HttpRequest, pk) -> HttpResponse:
    engagement = _external_audit_engagement_for_user(request, pk)
    try:
        close_external_audit_engagement(
            engagement, request.user, justification=request.POST.get("justification", "")
        )
    except ValidationError as exc:
        messages.error(request, _error_message(exc))
    else:
        messages.success(request, gettext("External audit complete."))
    return redirect("compliance:external-audit-engagement-detail", pk=engagement.pk)


@login_required
def external_audit_diligence_create(request: HttpRequest, engagement_pk) -> HttpResponse:
    engagement = _external_audit_engagement_for_user(request, engagement_pk)
    if not can_manage_external_audit(request.user, engagement.program, action="create"):
        raise PermissionDenied
    form = ExternalAuditDiligenceForm(request.POST or None, engagement=engagement)
    if request.method == "POST" and form.is_valid():
        try:
            diligence = create_external_audit_diligence(
                engagement=engagement,
                actor=request.user,
                reference=form.cleaned_data["reference"],
                title=form.cleaned_data["title"],
                request_text=form.cleaned_data["request_text"],
                received_on=form.cleaned_data["received_on"],
                response_due_date=form.cleaned_data["response_due_date"],
                owner=form.cleaned_data["owner"],
            )
        except ValidationError as exc:
            form.add_error(None, _error_message(exc))
        else:
            messages.success(request, gettext("Audit request recorded and the person responsible notified."))
            return redirect("compliance:external-audit-diligence-detail", pk=diligence.pk)
    return render(
        request,
        "compliance/form.html",
        {
            "form": form,
            "title": format_lazy(
                gettext_lazy("New audit request · {value0}"), value0=f"{engagement.reference}"
            ),
            "cancel_url": reverse("compliance:external-audit-engagement-detail", args=[engagement.pk]),
            "engagement": engagement,
        },
    )


@compliance_access
def external_audit_diligence_detail(request: HttpRequest, pk, *, response_form=None) -> HttpResponse:
    diligence = _external_audit_diligence_for_user(request, pk)
    program = diligence.engagement.program
    can_manage = can_manage_external_audit(request.user, program)
    can_respond = can_prepare_diligence_response(request.user, diligence)
    can_review = can_review_program(request.user, program)
    can_approve = can_review_program(request.user, program, action="approve")
    can_close = can_review_program(request.user, program, action="execute")
    # The decisions the reader takes, as the review forms below offer them: never on their own request.
    extensions = [item for item in diligence.deadline_extensions.all() if item.status == "REQUESTED"]
    can_dispatch = not extensions and can_review_program(request.user, program, action="publish")
    decides = set()
    if can_review or can_approve:
        if any(
            item.status == DiligenceResponseStatus.SUBMITTED and item.prepared_by_id != request.user.pk
            for item in diligence.responses.all()
        ):
            decides.add("review")
        if any(item.requested_by_id != request.user.pk for item in extensions):
            decides.add("extension")
    if can_dispatch:
        decides.add("dispatch")
    next_action = diligence_next_action(diligence, decides=decides, viewer=request.user)
    response_url = reverse("compliance:external-audit-diligence-detail", args=[diligence.pk])
    if next_action.get("viewer_decides"):
        pass
    elif diligence.status in {"RECEIVED", "IN_PROGRESS"} and can_respond:
        next_action["action_url"] = response_url + "#diligence-response"
        next_action["action_label"] = gettext("Prepare response")
    elif diligence.status == "RESPONDED" and can_close:
        next_action["action_url"] = response_url + "#closure-notes"
        next_action["action_label"] = gettext("Close audit request")
    elif "extension" in decides:
        next_action["action_url"] = response_url + "#diligence-extensions"
        next_action["action_label"] = gettext("Decide the pending extension")
    next_action["can_act"] = bool(next_action.get("action_url") or next_action.get("viewer_decides"))
    if next_action.get("responsible"):
        next_action["deadline"] = diligence.response_due_date
    return render(
        request,
        "compliance/external_audit_diligence_detail.html",
        {
            "diligence": diligence,
            "can_handle": can_handle_diligence(request.user, diligence),
            "can_respond": can_respond,
            "can_manage": can_manage,
            "can_download": can_export_program(request.user, diligence.engagement.program),
            "can_review": can_review,
            "can_approve": can_approve,
            "can_dispatch": can_dispatch,
            "can_close": can_close,
            "artifact_form": ExternalAuditDiligenceArtifactForm(diligence=diligence, can_manage=can_manage),
            "response_form": response_form if response_form is not None else FindingResponseForm(),
            "response_review_form": FindingResponseReviewForm(),
            "response_send_form": FindingResponseSendForm(),
            "next_action": next_action,
            "workflow_steps": [
                gettext("Receive"),
                gettext("Prepare response"),
                gettext("Review"),
                gettext("Send"),
                gettext("Close"),
            ],
        },
    )


@login_required
@require_POST
def external_audit_diligence_artifact_upload(request: HttpRequest, pk) -> HttpResponse:
    diligence = _external_audit_diligence_for_user(request, pk)
    if not can_handle_diligence(request.user, diligence, action="create"):
        raise PermissionDenied
    form = ExternalAuditDiligenceArtifactForm(
        request.POST,
        request.FILES,
        diligence=diligence,
        can_manage=can_manage_external_audit(
            request.user,
            diligence.engagement.program,
            action="create",
        ),
    )
    if form.is_valid():
        try:
            create_diligence_artifact(
                diligence=diligence,
                actor=request.user,
                direction=form.cleaned_data["direction"],
                title=form.cleaned_data["title"],
                description=form.cleaned_data["description"],
                upload=form.cleaned_data["file"],
                url=form.cleaned_data["url"],
            )
        except ValidationError as exc:
            messages.error(request, _error_message(exc))
        else:
            messages.success(request, gettext("Document of the recorded audit request."))
    else:
        messages.error(request, gettext("Please provide exactly a valid file or link."))
    return redirect("compliance:external-audit-diligence-detail", pk=diligence.pk)


@login_required
def external_audit_diligence_artifact_download(request: HttpRequest, pk) -> HttpResponse:
    artifact = get_object_or_404(
        ExternalAuditDiligenceArtifact.objects.select_related("diligence"),
        pk=pk,
        diligence__in=scoped_external_audit_diligences(request.user),
    )
    program = artifact.diligence.engagement.program
    if not artifact.file or not can_view_program(request.user, program):
        raise Http404
    if not can_export_program(request.user, program):
        raise PermissionDenied(EXPORT_REFUSAL)
    AuditEvent.append(
        action="DOWNLOAD",
        object_type="compliance.externalauditdiligenceartifact",
        object_id=str(artifact.pk),
        actor=request.user,
        source="WEB",
        metadata={"filename": artifact.original_name, "sha256": artifact.sha256},
    )
    from core.media_response import serve_private_file

    return serve_private_file(
        request,
        artifact.file,
        filename=artifact.original_name,
        content_type=artifact.mime_type or "application/octet-stream",
    )


@login_required
@require_POST
def external_audit_diligence_response_submit(request: HttpRequest, pk) -> HttpResponse:
    diligence = _external_audit_diligence_for_user(request, pk)
    if not can_prepare_diligence_response(request.user, diligence, action="update"):
        raise PermissionDenied
    form = FindingResponseForm(request.POST)
    if form.is_valid():
        try:
            submit_diligence_response(
                diligence,
                request.user,
                response_text=form.cleaned_data["response_text"],
            )
        except ValidationError as exc:
            form.add_error(None, _error_message(exc))
        else:
            messages.success(request, gettext("Response submitted to revision of the 2nd line."))
    if form.errors:
        return external_audit_diligence_detail(request, diligence.pk, response_form=form)
    return redirect("compliance:external-audit-diligence-detail", pk=diligence.pk)


@login_required
@require_POST
def external_audit_diligence_response_review(request: HttpRequest, pk, decision: str) -> HttpResponse:
    response = get_object_or_404(
        ExternalAuditDiligenceResponse.objects.select_related("diligence__engagement__program"),
        pk=pk,
        diligence__in=scoped_external_audit_diligences(request.user),
    )
    form = FindingResponseReviewForm(request.POST, required=decision == "return")
    if form.is_valid():
        try:
            review_diligence_response(
                response,
                request.user,
                approve=decision == "approve",
                notes=form.cleaned_data["notes"],
            )
        except ValidationError as exc:
            messages.error(request, _error_message(exc))
        else:
            messages.success(
                request,
                gettext("Response approved.")
                if decision == "approve"
                else gettext("Response returned to its preparer."),
            )
    else:
        messages.error(request, gettext("Provide a reason for returning this item."))
    return redirect("compliance:external-audit-diligence-detail", pk=response.diligence_id)


@login_required
@require_POST
def external_audit_diligence_response_send(request: HttpRequest, pk) -> HttpResponse:
    response = get_object_or_404(
        ExternalAuditDiligenceResponse.objects.select_related("diligence__engagement__program"),
        pk=pk,
        diligence__in=scoped_external_audit_diligences(request.user),
    )
    form = FindingResponseSendForm(request.POST)
    if form.is_valid():
        try:
            send_diligence_response(
                response,
                request.user,
                delivery_reference=form.cleaned_data["delivery_reference"],
            )
        except ValidationError as exc:
            messages.error(request, _error_message(exc))
        else:
            messages.success(
                request,
                gettext("External delivery registered. The application did not transmit this response."),
            )
    else:
        messages.error(request, gettext("Provide the delivery reference."))
    return redirect("compliance:external-audit-diligence-detail", pk=response.diligence_id)


@login_required
def external_audit_diligence_extension_request(request: HttpRequest, pk) -> HttpResponse:
    diligence = _external_audit_diligence_for_user(request, pk)
    if not can_handle_diligence(request.user, diligence, action="create"):
        raise PermissionDenied
    form = ExternalAuditDiligenceExtensionForm(
        request.POST or None,
        diligence=diligence,
    )
    if request.method == "POST" and form.is_valid():
        try:
            request_diligence_extension(
                diligence,
                request.user,
                requested_due_date=form.cleaned_data["requested_due_date"],
                justification=form.cleaned_data["justification"],
            )
        except ValidationError as exc:
            form.add_error(None, _error_message(exc))
        else:
            messages.success(request, gettext("Request for an extension registered."))
            return redirect("compliance:external-audit-diligence-detail", pk=diligence.pk)
    return render(
        request,
        "compliance/form.html",
        {
            "form": form,
            "title": gettext_lazy("Request a deadline extension"),
            "cancel_url": reverse("compliance:external-audit-diligence-detail", args=[diligence.pk]),
            "diligence": diligence,
        },
    )


@login_required
@require_POST
def external_audit_diligence_extension_decide(request: HttpRequest, pk, decision: str) -> HttpResponse:
    extension = get_object_or_404(
        ExternalAuditDiligenceExtension.objects.select_related("diligence__engagement__program"),
        pk=pk,
        diligence__in=scoped_external_audit_diligences(request.user),
    )
    try:
        decide_diligence_extension(
            extension,
            request.user,
            approve=decision == "approve",
            notes=request.POST.get("notes", ""),
        )
    except ValidationError as exc:
        messages.error(request, _error_message(exc))
    else:
        messages.success(request, gettext("Decision on the extension recorded."))
    return redirect("compliance:external-audit-diligence-detail", pk=extension.diligence_id)


@login_required
@require_POST
def external_audit_diligence_close(request: HttpRequest, pk) -> HttpResponse:
    diligence = _external_audit_diligence_for_user(request, pk)
    try:
        close_diligence(diligence, request.user, notes=request.POST.get("notes", ""))
    except ValidationError as exc:
        messages.error(request, _error_message(exc))
    else:
        messages.success(request, gettext("Audit request closed."))
    return redirect("compliance:external-audit-diligence-detail", pk=diligence.pk)


@compliance_access
def external_report_list(request: HttpRequest) -> HttpResponse:
    from core.unit_scope import authorization_only

    with authorization_only(request.user):
        visible_findings = scoped_findings(request.user)
    reports = (
        ExternalAuditReport.objects.filter(
            Q(program__in=authorized_programs(request.user)) | Q(findings__in=visible_findings)
        )
        .select_related("engagement", "program", "registered_by")
        .prefetch_related(Prefetch("findings", queryset=visible_findings))
        .distinct()
    )
    reports = archive_filter(reports, request.GET)
    reports = apply_active_unit_scope(reports, request.user, "program__unit_id")
    query = request.GET.get("q", "").strip()
    deadline = request.GET.get("deadline", "").strip()
    if deadline not in {"", "overdue", "next-30"}:
        deadline = ""
    if query:
        reports = reports.filter(
            Q(reference__icontains=query)
            | Q(title__icontains=query)
            | Q(issuer__icontains=query)
            | Q(engagement__reference__icontains=query)
            | Q(engagement__title__icontains=query)
            | Q(program__code__icontains=query)
            | Q(program__name__icontains=query)
        )

    def _filter_deadline(reports, deadline):
        if deadline == "overdue":
            reports = reports.filter(response_due_date__lt=timezone.localdate())
        elif deadline == "next-30":
            reports = reports.filter(
                response_due_date__gte=timezone.localdate(),
                response_due_date__lte=timezone.localdate() + timedelta(days=30),
            )
        return reports

    reports = filter_options(
        reports, request.GET, "deadline", deadline, _filter_deadline, allowed={"", "overdue", "next-30"}
    )
    eligible_engagements = (
        ExternalAuditEngagement.objects.filter(
            program__in=scoped_programs(
                request.user,
                capability=CapabilityCode.COMPLIANCE_EXTERNAL_AUDIT_MANAGE,
            )
        )
        .exclude(status=ExternalAuditEngagementStatus.CLOSED)
        .select_related("program")
    )
    eligible_engagements = [
        engagement
        for engagement in eligible_engagements
        if can_register_external_report(request.user, engagement.program, action="create")
    ]
    creation_options = [
        {
            "label": f"{engagement.reference} — {engagement.title}",
            "description": f"{engagement.program.code} · {engagement.audit_firm}",
            "url": reverse("compliance:external-report-create", args=[engagement.pk]),
        }
        for engagement in eligible_engagements
    ]
    page = _page(request, reports)
    deadline_labels = {
        "overdue": gettext("deadline of response expired"),
        "next-30": gettext("response time within the next 30 days"),
    }
    filters = list_filter_context(
        clear_url=reverse("compliance:external-report-list"),
        total=page.paginator.count,
        filter_id="external-report-filters",
        controls=[
            archive_filter_control(request.GET),
            search_filter(
                "q",
                gettext("Search"),
                query,
                placeholder=gettext("Reference, report, audit, undertaking or program"),
            ),
            choice_filter(
                "deadline",
                gettext("Reply deadline"),
                deadline,
                [("overdue", gettext("Overdue")), ("next-30", gettext("Next 30 days"))],
                empty_label=gettext("All deadlines"),
            ),
        ],
        active_labels=[
            gettext("search: “{value0}”").format(value0=f"{query}") if query else None,
            deadline_labels.get(deadline),
        ],
    )
    return render(
        request,
        "compliance/external_report_list.html",
        {
            "reports": page,
            "page": page,
            "creation_options": creation_options,
            "query": query,
            "deadline": deadline,
            **filters,
        },
    )


@login_required
def external_report_create(request: HttpRequest, engagement_pk) -> HttpResponse:
    engagement = _external_audit_engagement_for_user(request, engagement_pk)
    if not can_register_external_report(request.user, engagement.program, action="create"):
        raise PermissionDenied
    form = ExternalAuditReportForm(
        request.POST or None,
        request.FILES or None,
        engagement=engagement,
    )
    if request.method == "POST" and form.is_valid():
        try:
            report = create_external_audit_report(
                engagement=engagement,
                actor=request.user,
                reference=form.cleaned_data["reference"],
                title=form.cleaned_data["title"],
                issued_on=form.cleaned_data["issued_on"],
                received_on=form.cleaned_data["received_on"],
                response_due_date=form.cleaned_data["response_due_date"],
                upload=form.cleaned_data["file"],
                notes=form.cleaned_data["notes"],
            )
        except ValidationError as exc:
            form.add_error(None, _error_message(exc))
        else:
            messages.success(request, gettext("External report recorded with integrity hash."))
            return redirect("compliance:external-report-detail", pk=report.pk)
    return render(
        request,
        "compliance/form.html",
        {
            "form": form,
            "title": gettext_lazy("Register independent audit report"),
            "cancel_url": reverse("compliance:external-audit-engagement-detail", args=[engagement.pk]),
            "engagement": engagement,
        },
    )


def _external_report_for_user(request, pk):
    visible_findings = scoped_findings(request.user).select_related("owner")
    return get_object_or_404(
        ExternalAuditReport.objects.filter(
            Q(program__in=scoped_programs(request.user)) | Q(findings__in=visible_findings)
        )
        .select_related("engagement", "program", "registered_by")
        .prefetch_related(Prefetch("findings", queryset=visible_findings))
        .distinct(),
        pk=pk,
    )


@compliance_access
def external_report_detail(request: HttpRequest, pk) -> HttpResponse:
    report = _external_report_for_user(request, pk)
    return render(
        request,
        "compliance/external_report_detail.html",
        {
            "report": report,
            "can_register": can_register_external_report(
                request.user,
                report.program,
                action="create",
            )
            and report.engagement.status != ExternalAuditEngagementStatus.CLOSED,
            "can_download": can_export_program(request.user, report.program),
        },
    )


@login_required
def external_report_download(request: HttpRequest, pk) -> HttpResponse:
    report = _external_report_for_user(request, pk)
    if not can_export_program(request.user, report.program):
        raise PermissionDenied
    if not report.file:
        raise Http404
    AuditEvent.append(
        action="DOWNLOAD",
        object_type="compliance.externalauditreport",
        object_id=str(report.pk),
        actor=request.user,
        source="WEB",
        metadata={"filename": report.original_name, "sha256": report.sha256},
    )
    from core.media_response import serve_private_file

    return serve_private_file(
        request,
        report.file,
        filename=report.original_name,
        content_type=report.mime_type or "application/octet-stream",
    )


@login_required
def external_finding_create(request: HttpRequest, report_pk) -> HttpResponse:
    report = _external_report_for_user(request, report_pk)
    if not can_register_external_report(request.user, report.program, action="create"):
        raise PermissionDenied
    form = ExternalFindingForm(request.POST or None, report=report)
    if request.method == "POST" and form.is_valid():
        try:
            finding = create_external_finding(
                report=report,
                actor=request.user,
                reference=form.cleaned_data["reference"],
                title=form.cleaned_data["title"],
                description=form.cleaned_data["description"],
                recommendation=form.cleaned_data["recommendation"],
                severity=form.cleaned_data["severity"],
                owner=form.cleaned_data["owner"],
                response_due_date=form.cleaned_data["response_due_date"],
                remediation_due_date=form.cleaned_data["remediation_due_date"],
                related_controls=list(form.cleaned_data["related_controls"]),
            )
        except ValidationError as exc:
            form.add_error(None, _error_message(exc))
        else:
            messages.success(
                request,
                gettext("External finding recorded and assigned.")
                if not unassigned(finding, "owner")
                else gettext("External finding recorded without a person responsible: assign one next."),
            )
            return redirect("compliance:finding-detail", pk=finding.pk)
    return render(
        request,
        "compliance/form.html",
        {
            "form": form,
            "title": format_lazy(gettext_lazy("New finding · {value0}"), value0=f"{report.reference}"),
            "cancel_url": reverse("compliance:external-report-detail", args=[report.pk]),
            "report": report,
        },
    )


FINDING_SORT_FIELDS = {"response_due": "response_due_date", "severity": "severity"}


@compliance_access
def finding_list(request: HttpRequest) -> HttpResponse:
    eligible_reports = (
        ExternalAuditReport.objects.filter(
            program__in=scoped_programs(
                request.user,
                capability=CapabilityCode.COMPLIANCE_EXTERNAL_AUDIT_MANAGE,
            ),
        )
        .exclude(
            engagement__status=ExternalAuditEngagementStatus.CLOSED,
        )
        .select_related("engagement", "program")
    )
    eligible_reports = [
        report
        for report in eligible_reports
        if can_register_external_report(request.user, report.program, action="create")
    ]
    creation_options = [
        {
            "label": f"{report.reference} — {report.title}",
            "description": f"{report.program.code} · {report.issuer}",
            "url": reverse("compliance:external-finding-create", args=[report.pk]),
        }
        for report in eligible_reports
    ]
    findings = scoped_findings(request.user).prefetch_related("responses")
    findings = with_followup(archive_filter(findings, request.GET))
    query = request.GET.get("q", "").strip()
    origin = request.GET.get("origin", "").strip()
    severity = request.GET.get("severity", "").strip()
    origins = filter_values(request.GET, "origin", allowed=("internal", "external"))
    origin = origins[0] if len(origins) == 1 else ""
    if severity not in {"", *FindingSeverity.values}:
        severity = ""
    if query:
        findings = findings.filter(finding_search_q(query))

    findings = filter_field(
        findings, request.GET, "severity", "severity", default=severity, allowed={"", *FindingSeverity.values}
    )
    internal_queryset = findings.filter(assessment__isnull=False)
    external_queryset = findings.filter(external_report__isnull=False)
    if origin == "internal":
        external_queryset = external_queryset.none()
    elif origin == "external":
        internal_queryset = internal_queryset.none()
    # Include pk so equal timestamps and severities stay deterministic across pages.
    finding_default_order = ("-created_at", "-severity", "pk")
    internal_queryset = apply_sort(internal_queryset, request, FINDING_SORT_FIELDS, finding_default_order)
    external_queryset = apply_sort(external_queryset, request, FINDING_SORT_FIELDS, finding_default_order)
    internal_findings = _page(
        request,
        internal_queryset,
        parameter="internal_page",
    )
    external_findings = _page(
        request,
        external_queryset,
        parameter="external_page",
    )
    # Verification comes from later approved assessments of the finding's controls.
    for page in (internal_findings, external_findings):
        page.object_list = list(
            page.object_list.select_related("assessment__program_control").prefetch_related(
                "related_controls", "actions"
            )
        )
        verifications = finding_verifications(page.object_list)
        for item in page.object_list:
            verification = verifications[item.pk]
            item.verification = verification["state"]
            # These actions are already prefetched for verification. SQL aggregation
            # would group by the correlated follow-up projections before pagination.
            item.actions_done = verification["actions_done"]
            item.actions_total = verification["actions_total"]
            item.followup = finding_followup(item)
    total = internal_findings.paginator.count + external_findings.paginator.count
    filters = list_filter_context(
        clear_url=reverse("compliance:finding-list"),
        total=total,
        filter_id="finding-filters",
        controls=[
            archive_filter_control(request.GET),
            search_filter(
                "q",
                gettext("Search"),
                query,
                placeholder=gettext("Reference, finding, program, control or person responsible"),
            ),
            choice_filter(
                "origin",
                gettext("Origin"),
                origin,
                [
                    ("internal", pgettext("finding origin", "Internal")),
                    ("external", pgettext("finding origin", "External")),
                ],
                empty_label=gettext("All origins"),
            ),
            choice_filter(
                "severity",
                gettext("Severity"),
                severity,
                FindingSeverity.choices,
                empty_label=gettext("All severity"),
            ),
        ],
        active_labels=[
            gettext("search: “{value0}”").format(value0=f"{query}") if query else None,
            {"internal": gettext("internal findings"), "external": gettext("external findings")}.get(origin),
            dict(FindingSeverity.choices).get(severity),
        ],
    )
    return render(
        request,
        "compliance/finding_list.html",
        {
            "can_export": export_registry.can_export(request.user, "FINDINGS"),
            "internal_findings": internal_findings,
            "external_findings": external_findings,
            "creation_options": creation_options,
            "query": query,
            "origin": origin,
            "severity": severity,
            **filters,
        },
    )


@compliance_access
def finding_detail(
    request: HttpRequest,
    pk,
    *,
    response_form=None,
    completion_forms=None,
    disposition_form=None,
    confirmation_form=None,
) -> HttpResponse:
    from compliance.confirmation_views import ConfirmationForm
    from compliance.review_views import DispositionForm
    from compliance.services.journey import finding_guidance

    finding = _finding_for_user(request, pk)
    for action in finding.actions.all():
        action.user_can_handle = can_handle_finding_action(request.user, action)
        action.user_can_complete = can_handle_finding_action(
            request.user, action, permission_action="execute"
        )
        # A refused completion keeps what was typed; the evidence file cannot be restored.
        action.completion_form = (completion_forms or {}).get(action.pk)
        action.evidence_form = FindingActionEvidenceForm(auto_id=f"action-{action.pk}-%s")
    can_respond = can_coordinate_findings(
        request.user,
        finding.program,
        action="update",
    )
    response_statuses = {response.status for response in finding.responses.all()}
    has_open_or_sent_response = bool(
        response_statuses
        & {
            FindingResponseStatus.SUBMITTED,
            FindingResponseStatus.APPROVED,
            FindingResponseStatus.SENT,
        }
    )
    verification = finding_verifications([finding])[finding.pk]
    # Verification freezes the remediation deadline; administrative obligations remain actionable.
    settled = finding_settled(finding, verification)
    deadline_extension_form = FindingDeadlineExtensionForm(finding=finding, settled=settled)
    can_edit = can_edit_finding(request.user, finding)
    can_triage = can_edit
    evidence = [item for action in finding.actions.all() for item in action.evidence.all()]
    can_add_action = can_create_finding_action(request.user, finding)
    from compliance.services.confirmation import can_confirm_correction, correction_returned

    can_confirm = (
        verification["state"] != "verified"
        and can_confirm_correction(request.user, finding)
        and not correction_returned(finding)
        and finding.actions.exclude(status="CANCELLED").exists()
        and not finding.actions.exclude(status__in=["COMPLETED", "CANCELLED"]).exists()
    )
    from compliance.services.scf_translations import attach_control_translations

    control_choices = (
        list(finding_control_choices(finding))
        if can_coordinate_findings(request.user, finding.program, action="update")
        else None
    )
    if control_choices:
        attach_control_translations(control_choices, include_domains=False)
    followup = finding_followup(finding)
    return render(
        request,
        "compliance/finding_detail.html",
        {
            "finding": finding,
            "disposition_form": disposition_form
            if disposition_form is not None
            else DispositionForm(actor=request.user, finding=finding),
            "confirmation_form": confirmation_form if confirmation_form is not None else ConfirmationForm(),
            "can_coordinate": can_coordinate_findings(request.user, finding.program),
            "can_edit": can_edit,
            "can_confirm": can_confirm,
            "can_add_action": can_add_action,
            "can_analyze_adjustment": can_add_action
            and not FindingDisposition.objects.filter(finding=finding).exclude(decision="PENDING").exists(),
            "can_respond": can_respond,
            "can_submit_response": can_respond
            and finding.external_report_id is not None
            and not has_open_or_sent_response,
            "can_request_extension": can_coordinate_findings(request.user, finding.program, action="create")
            and bool(deadline_extension_form.fields["kind"].choices),
            "settled": settled,
            "can_triage": can_triage,
            "can_review": can_review_program(request.user, finding.program),
            "can_approve": can_review_program(request.user, finding.program, action="approve"),
            "can_dispatch": can_review_program(request.user, finding.program, action="publish")
            and not any(
                extension.kind == "RESPONSE" and extension.status == "REQUESTED"
                for extension in finding.deadline_extensions.all()
            ),
            "has_sent_response": FindingResponseStatus.SENT in response_statuses,
            "risk_form": RiskLinkForm(program=finding.program, finding=finding, user=request.user),
            "downloadable_evidence": downloadable_evidence(request.user, evidence),
            "action_evidence": evidence,
            "readable_risk_ids": set(
                visible_risks(request.user).filter(compliance_findings=finding).values_list("pk", flat=True)
            ),
            "response_form": response_form if response_form is not None else FindingResponseForm(),
            "response_review_form": FindingResponseReviewForm(),
            "response_send_form": FindingResponseSendForm(),
            "deadline_extension_form": deadline_extension_form,
            "next_action": finding_guidance(finding, request.user, verification=verification),
            "workflow_steps": FINDING_STEPS,
            "verification": verification,
            "followup": followup,
            "followup_summary": followup_summary(followup),
            "control_choices": control_choices,
            "linked_control_ids": {control.pk for control in finding.related_controls.all()},
        },
    )


@login_required
def finding_edit(request: HttpRequest, pk) -> HttpResponse:
    finding = _finding_for_user(request, pk)
    if not can_edit_finding(request.user, finding):
        raise PermissionDenied
    previous_owner_id = assignee_ref(finding.owner_holder or finding.owner)
    # A verified correction freezes its deadlines; owner and severity can still be set.
    form = FindingForm(
        request.POST or None, instance=finding, program=finding.program, settled=finding_settled(finding)
    )
    if request.method == "POST" and form.is_valid():
        from work.project_services import lock_graph

        with transaction.atomic():
            # Graph before the finding row, as the response and extension decisions take them.
            lock_graph()
            form.save()
            refresh_pending(form.instance)
            announce_finding_owner(
                form.instance,
                request.user,
                previous_owner_id,
                reason=gettext("Responsible and deadlines of the updated finding."),
            )
        messages.success(request, gettext("Responsible and deadlines of the updated finding."))
        return redirect("compliance:finding-detail", pk=finding.pk)
    return render(
        request,
        "compliance/form.html",
        {
            "form": form,
            "title": gettext_lazy("Triage the finding and set deadlines"),
            "cancel_url": reverse("compliance:finding-detail", args=[finding.pk]),
            "finding": finding,
        },
    )


@login_required
@require_POST
def finding_link_risks(request: HttpRequest, pk) -> HttpResponse:
    finding = _finding_for_user(request, pk)
    if not can_edit_finding(request.user, finding):
        raise PermissionDenied
    form = RiskLinkForm(request.POST, program=finding.program, finding=finding, user=request.user)
    if form.is_valid():
        try:
            set_finding_risks(finding, request.user, form.cleaned_data["risks"])
        except ValidationError as exc:
            messages.error(request, _error_message(exc))
        else:
            messages.success(request, gettext("Finding sent to the central risk register."))
    else:
        messages.error(request, _error_message(ValidationError(form.errors.as_text())))
    return redirect("compliance:finding-detail", pk=finding.pk)


@login_required
@require_POST
def finding_link_controls(request: HttpRequest, pk) -> HttpResponse:
    finding = _finding_for_user(request, pk)
    ids = request.POST.getlist("controls")
    try:
        controls = list(SCFControl.objects.filter(pk__in=ids))
        if len(controls) != len(set(ids)):
            raise ValidationError(gettext("Select controls of the program's current baseline."))
        link_finding_controls(finding, request.user, controls)
    except ValidationError as exc:
        messages.error(request, _error_message(exc))
    else:
        messages.success(request, gettext("Related controls saved."))
    return redirect("compliance:finding-detail", pk=finding.pk)


@login_required
def finding_action_create(request: HttpRequest, finding_pk) -> HttpResponse:
    finding = _finding_for_user(request, finding_pk)
    if not can_create_finding_action(request.user, finding):
        raise PermissionDenied
    form = FindingActionForm(
        request.POST or None,
        finding=finding,
        initial={"owner": finding.owner_holder or finding.owner_id, "due_date": finding.remediation_due_date},
    )
    if request.method == "POST" and form.is_valid():
        try:
            create_finding_action(
                finding=finding,
                actor=request.user,
                title=form.cleaned_data["title"],
                description=form.cleaned_data["description"],
                owner=form.cleaned_data["owner"],
                due_date=form.cleaned_data["due_date"],
            )
        except ValidationError as exc:
            form.add_error(None, _error_message(exc))
        else:
            messages.success(request, gettext("Action added to the finding."))
            return redirect("compliance:finding-detail", pk=finding.pk)
    return render(
        request,
        "compliance/form.html",
        {
            "form": form,
            "title": gettext_lazy("Add action"),
            "cancel_url": reverse("compliance:finding-detail", args=[finding.pk]),
            "finding": finding,
        },
    )


@login_required
@require_POST
def finding_action_move(request: HttpRequest, pk, target: str) -> HttpResponse:
    action = get_object_or_404(
        FindingAction.objects.select_related("finding__program", "finding__owner", "owner"), pk=pk
    )
    if not can_handle_finding_action(
        request.user,
        action,
        permission_action="execute",
    ):
        raise PermissionDenied
    form = FindingActionCompletionForm(request.POST) if target == FindingActionStatus.COMPLETED else None
    evidence_form = None
    if form is not None and (request.FILES or any(request.POST.get(key) for key in ("title", "description"))):
        require_modules(request, "compliance-evidence")
        evidence_form = FindingActionEvidenceForm(request.POST, request.FILES)
    valid = all([form is None or form.is_valid(), evidence_form is None or evidence_form.is_valid()])
    if not valid:
        errors = [
            f"{bound.fields[name].label}: {' '.join(texts)}" if name in bound.fields else " ".join(texts)
            for bound in (form, evidence_form)
            if bound is not None
            for name, texts in bound.errors.items()
        ]
        messages.error(request, " ".join(errors))
        if not action.is_closed:
            return finding_detail(request, action.finding_id, completion_forms={action.pk: form})
    else:
        try:
            proof = None
            if evidence_form is not None:
                data = evidence_form.cleaned_data
                proof = dict(title=data["title"], description=data["description"], upload=data["file"])
            transition_finding_action(
                action,
                request.user,
                target,
                completion_notes=form.cleaned_data["completion_notes"] if form else "",
                evidence=proof,
            )
        except ValidationError as exc:
            messages.error(request, _error_message(exc))
            if form is not None and not action.is_closed:
                return finding_detail(request, action.finding_id, completion_forms={action.pk: form})
        else:
            messages.success(
                request,
                gettext("Action completed; awaiting independent confirmation of its evidence.")
                if target == FindingActionStatus.COMPLETED
                else gettext("Status of the updated action."),
            )
    return redirect("compliance:finding-detail", pk=action.finding_id)


@login_required
def finding_action_edit(request: HttpRequest, pk) -> HttpResponse:
    action = get_object_or_404(
        FindingAction.objects.select_related("finding__program", "finding__owner", "owner"), pk=pk
    )
    if not can_handle_finding_action(request.user, action, permission_action="update"):
        raise PermissionDenied
    request.finding_navigation_source = (
        "compliance-external-reports" if action.finding.external_report_id else "compliance-assessments"
    )
    form = FindingActionForm(request.POST or None, instance=action, finding=action.finding)
    if request.method == "POST" and form.is_valid():
        try:
            edit_finding_action(
                action,
                request.user,
                title=form.cleaned_data["title"],
                description=form.cleaned_data["description"],
                owner=form.cleaned_data["owner"],
                due_date=form.cleaned_data["due_date"],
            )
        except ValidationError as exc:
            form.add_error(None, _error_message(exc))
        else:
            messages.success(request, gettext("Action updated."))
            return redirect("compliance:finding-detail", pk=action.finding_id)
    return render(
        request,
        "compliance/form.html",
        {
            "form": form,
            "title": gettext_lazy("Edit action"),
            "cancel_url": reverse("compliance:finding-detail", args=[action.finding_id]),
            "finding": action.finding,
        },
    )


@login_required
@require_POST
def finding_action_cancel(request: HttpRequest, pk) -> HttpResponse:
    action = get_object_or_404(
        FindingAction.objects.select_related("finding__program", "finding__owner", "owner"), pk=pk
    )
    if not can_handle_finding_action(request.user, action, permission_action="delete"):
        raise PermissionDenied
    try:
        cancel_finding_action(action, request.user, reason=request.POST.get("reason", ""))
    except ValidationError as exc:
        messages.error(request, _error_message(exc))
    else:
        messages.success(request, gettext("Action cancelled."))
    return redirect("compliance:finding-detail", pk=action.finding_id)


@login_required
@require_POST
def finding_action_evidence_upload(request: HttpRequest, pk) -> HttpResponse:
    action = get_object_or_404(
        FindingAction.objects.select_related("finding__program", "finding__owner", "owner"), pk=pk
    )
    if not can_handle_finding_action(
        request.user,
        action,
        permission_action="create",
    ):
        raise PermissionDenied
    form = FindingActionEvidenceForm(request.POST, request.FILES)
    if form.is_valid():
        try:
            create_action_evidence(
                actor=request.user,
                action=action,
                title=form.cleaned_data["title"],
                description=form.cleaned_data["description"],
                upload=form.cleaned_data["file"],
            )
        except ValidationError as exc:
            messages.error(request, _error_message(exc))
        else:
            messages.success(request, gettext("Evidence of action added."))
    else:
        messages.error(request, "; ".join(sum(form.errors.values(), [])))
    return redirect("compliance:finding-detail", pk=action.finding_id)


@login_required
@require_POST
def finding_action_evidence_remove(request: HttpRequest, pk) -> HttpResponse:
    evidence = get_object_or_404(EvidenceArtifact.objects.select_related("finding_action__finding"), pk=pk)
    if not evidence.finding_action_id:
        raise PermissionDenied
    finding_id = evidence.finding_action.finding_id
    try:
        delete_evidence(actor=request.user, evidence=evidence)
    except ValidationError as exc:
        messages.error(request, _error_message(exc))
    else:
        messages.success(request, gettext("Action evidence deleted."))
    return redirect("compliance:finding-detail", pk=finding_id)


@login_required
@require_POST
def finding_response_submit(request: HttpRequest, pk) -> HttpResponse:
    finding = _finding_for_user(request, pk)
    form = FindingResponseForm(request.POST)
    if form.is_valid():
        try:
            submitted = submit_finding_response(
                finding,
                request.user,
                response_text=form.cleaned_data["response_text"],
            )
        except ValidationError as exc:
            form.add_error(None, _error_message(exc))
        else:
            messages.success(
                request,
                gettext("New version of the response submitted to the 2nd line.")
                if submitted.revision > 1
                else gettext("Response submitted to the 2nd line."),
            )
    if form.errors:
        return finding_detail(request, finding.pk, response_form=form)
    return redirect("compliance:finding-detail", pk=finding.pk)


@login_required
@require_POST
def finding_response_review(request: HttpRequest, pk, decision: str) -> HttpResponse:
    response = get_object_or_404(FindingResponse.objects.select_related("finding__program"), pk=pk)
    if not can_review_program(
        request.user,
        response.finding.program,
        action="approve" if decision == "approve" else "review",
    ):
        raise PermissionDenied
    form = FindingResponseReviewForm(request.POST, required=decision == "return")
    if form.is_valid():
        try:
            review_finding_response(
                response,
                request.user,
                approve=decision == "approve",
                notes=form.cleaned_data["notes"],
            )
        except ValidationError as exc:
            messages.error(request, _error_message(exc))
        else:
            messages.success(
                request,
                gettext("Response approved.")
                if decision == "approve"
                else gettext("Response returned to its preparer."),
            )
    else:
        messages.error(request, gettext("Provide a reason for returning this item."))
    return redirect("compliance:finding-detail", pk=response.finding_id)


@login_required
@require_POST
def finding_response_send(request: HttpRequest, pk) -> HttpResponse:
    response = get_object_or_404(FindingResponse.objects.select_related("finding__program"), pk=pk)
    if not can_review_program(
        request.user,
        response.finding.program,
        action="publish",
    ):
        raise PermissionDenied
    form = FindingResponseSendForm(request.POST)
    if form.is_valid():
        try:
            send_finding_response(
                response,
                request.user,
                delivery_reference=form.cleaned_data["delivery_reference"],
            )
        except ValidationError as exc:
            messages.error(request, _error_message(exc))
        else:
            messages.success(
                request,
                gettext("External delivery registered. The application did not transmit this response."),
            )
    else:
        messages.error(request, gettext("Provide the delivery reference."))
    return redirect("compliance:finding-detail", pk=response.finding_id)


@login_required
def finding_deadline_extension_request(request: HttpRequest, finding_pk) -> HttpResponse:
    finding = _finding_for_user(request, finding_pk)
    if not can_coordinate_findings(request.user, finding.program, action="create"):
        raise PermissionDenied
    form = FindingDeadlineExtensionForm(request.POST or None, finding=finding)
    if request.method == "POST" and form.is_valid():
        try:
            request_deadline_extension(
                finding,
                request.user,
                kind=form.cleaned_data["kind"],
                requested_due_date=form.cleaned_data["requested_due_date"],
                justification=form.cleaned_data["justification"],
            )
        except ValidationError as exc:
            form.add_error(None, _error_message(exc))
        else:
            messages.success(request, gettext("Request for an extension registered."))
            return redirect("compliance:finding-detail", pk=finding.pk)
    return render(
        request,
        "compliance/form.html",
        {
            "form": form,
            "title": gettext_lazy("Request deadline extension"),
            "cancel_url": reverse("compliance:finding-detail", args=[finding.pk]),
            "finding": finding,
        },
    )


@login_required
@require_POST
def finding_deadline_extension_decide(request: HttpRequest, pk, decision: str) -> HttpResponse:
    extension = get_object_or_404(
        FindingDeadlineExtension.objects.filter(finding__in=scoped_findings(request.user)).select_related(
            "finding__program"
        ),
        pk=pk,
    )
    if not can_review_program(
        request.user,
        extension.finding.program,
        action="approve" if decision == "approve" else "review",
    ):
        raise PermissionDenied
    try:
        decide_deadline_extension(
            extension,
            request.user,
            approve=decision == "approve",
            notes=request.POST.get("notes", ""),
        )
    except ValidationError as exc:
        messages.error(request, _error_message(exc))
    else:
        messages.success(request, gettext("Decision on the extension recorded."))
    return redirect("compliance:finding-detail", pk=extension.finding_id)


REPORT_SORT_FIELDS = {"program": "program__code", "status": "status", "date": "created_at"}


@compliance_access
def report_list(request: HttpRequest) -> HttpResponse:
    programs = list(scoped_programs(request.user))
    campaign_program_ids = set(
        authorized_campaigns(request.user).filter(program__in=programs).values_list("program_id", flat=True)
    )
    export_program_ids = {program.pk for program in programs if can_export_program(request.user, program)}
    eligible_programs = [
        program
        for program in programs
        if program.pk in export_program_ids
        and (program.current_baseline_id or program.pk in campaign_program_ids)
    ]
    reports = (
        ComplianceReport.objects.filter(program__in=programs)
        .exclude(campaign__in=hidden_campaigns(request.user))
        .select_related("program", "campaign", "requested_by")
    )
    query = request.GET.get("q", "").strip()
    status = request.GET.get("status", "").strip()
    report_format = request.GET.get("format", "").strip()
    if status not in {"", *ReportStatus.values}:
        status = ""
    if report_format not in {"", *ReportFormat.values}:
        report_format = ""
    if query:
        reports = reports.filter(
            Q(program__code__icontains=query)
            | Q(program__name__icontains=query)
            | Q(campaign__name__icontains=query)
            | Q(filename__icontains=query)
            | Q(requested_by__username__icontains=query)
            | Q(requested_by__first_name__icontains=query)
            | Q(requested_by__last_name__icontains=query)
        )

    reports = filter_field(
        reports, request.GET, "status", "status", default=status, allowed={"", *ReportStatus.values}
    )

    reports = filter_field(
        reports, request.GET, "format", "format", default=report_format, allowed={"", *ReportFormat.values}
    )
    reports = apply_sort(reports, request, REPORT_SORT_FIELDS)
    page = _page(request, reports)
    has_pending_reports = any(item.status in {ReportStatus.PENDING, ReportStatus.PROCESSING} for item in page)
    poll_state = ",".join(f"{item.pk}:{item.status}" for item in page)
    if (
        request.headers.get("HX-Request") == "true"
        and request.GET.get("poll_state") is not None
        and request.GET.get("poll_state") == poll_state
    ):
        return HttpResponse(status=204)
    filters = list_filter_context(
        clear_url=reverse("compliance:report-list"),
        total=page.paginator.count,
        filter_id="compliance-report-filters",
        controls=[
            search_filter(
                "q",
                gettext("Search"),
                query,
                placeholder=gettext("Program, campaign, file or requester"),
            ),
            choice_filter(
                "status",
                gettext("Status"),
                status,
                ReportStatus.choices,
                empty_label=gettext("All statuses"),
            ),
            choice_filter(
                "format",
                gettext("Format"),
                report_format,
                ReportFormat.choices,
                empty_label=gettext("All formats"),
            ),
        ],
        active_labels=[
            gettext("search: “{value0}”").format(value0=f"{query}") if query else None,
            dict(ReportStatus.choices).get(status),
            dict(ReportFormat.choices).get(report_format),
        ],
    )
    poll_params = request.GET.copy()
    poll_params["poll_state"] = poll_state
    report_poll_url = f"{reverse('compliance:report-list')}?{poll_params.urlencode()}"
    return render(
        request,
        "compliance/report_list.html",
        {
            "reports": page,
            "has_pending_reports": has_pending_reports,
            "report_poll_state": poll_state,
            "report_poll_url": report_poll_url,
            "page": page,
            "query": query,
            "status": status,
            "report_format": report_format,
            "export_program_ids": export_program_ids,
            "creation_options": _program_action_options(
                eligible_programs,
                "compliance:report-request",
                show_baseline=True,
            ),
            **filters,
        },
    )


@login_required
def report_request(request: HttpRequest, program_pk) -> HttpResponse:
    program = _program_for_user(request, program_pk)
    if not can_export_program(request.user, program):
        raise PermissionDenied
    initial = {}
    if request.GET.get("campaign"):
        try:
            campaign = get_object_or_404(
                authorized_campaigns(request.user).filter(program=program), pk=request.GET["campaign"]
            )
        except ValidationError as exc:
            raise Http404 from exc
        initial["campaign"] = campaign.pk
    form = ReportRequestForm(request.POST or None, program=program, user=request.user, initial=initial)
    if request.method == "POST" and form.is_valid():
        from compliance.services.reports import report_quota_exceeded
        from core.models import lock_user

        formats = (
            ReportFormat.values if form.cleaned_data["format"] == "BOTH" else [form.cleaned_data["format"]]
        )
        with transaction.atomic():
            lock_user(request.user.pk)
            quota_exceeded = report_quota_exceeded(request.user, requested=len(formats))
            if not quota_exceeded:
                for report_format in formats:
                    report = ComplianceReport.objects.create(
                        program=program,
                        campaign=form.cleaned_data["campaign"],
                        format=report_format,
                        requested_by=request.user,
                    )
                    BackgroundJob.enqueue(
                        "compliance.report.generate",
                        {"report_id": str(report.pk)},
                        unique_key=f"compliance-report:{report.pk}",
                        priority=60,
                    )
        if quota_exceeded:
            form.add_error(
                None,
                gettext(
                    "Too many compliance reports are already queued or recently requested. Try again shortly."
                ),
            )
        else:
            messages.success(
                request, gettext("Export sent for processing. The list will be updated automatically.")
            )
            return redirect("compliance:report-list")
    return render(
        request,
        "compliance/form.html",
        {
            "form": form,
            "title": gettext_lazy("Export compliance results"),
            "submit_label": gettext_lazy("Generate report"),
            "cancel_url": reverse("compliance:report-list"),
            "program": program,
        },
    )


@login_required
def report_download(request: HttpRequest, pk) -> HttpResponse:
    report = get_object_or_404(
        ComplianceReport.objects.select_related("program").exclude(
            campaign__in=hidden_campaigns(request.user)
        ),
        pk=pk,
    )
    if not can_export_program(request.user, report.program):
        raise PermissionDenied
    if report.status != ReportStatus.READY or not report.file:
        raise Http404
    AuditEvent.append(
        action="DOWNLOAD",
        object_type="compliance.compliancereport",
        object_id=str(report.pk),
        actor=request.user,
        source="WEB",
        metadata={"filename": report.filename, "sha256": report.sha256},
    )
    from core.media_response import serve_private_file

    content_type = "application/pdf" if report.format == "PDF" else "text/csv; charset=utf-8"
    return serve_private_file(
        request,
        report.file,
        filename=report.filename,
        content_type=content_type,
    )
