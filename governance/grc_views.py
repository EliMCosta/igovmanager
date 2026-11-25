from datetime import timedelta

from django.contrib import messages
from django.contrib.auth import get_user_model
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Q
from django.http import FileResponse, Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.utils.translation import gettext, gettext_lazy, ngettext
from django.views.decorators.http import require_POST

from compliance.models import AssessmentState
from core.fields import MoneyFormField
from core.holders import held_by_q, holds
from core.list_filters import PAGE_SIZE, filter_values
from core.models import AuditEvent, CapabilityCode
from core.navigation import navigation_read_required
from core.permissions import has_action_capability
from governance.grc_forms import (
    ActionReviewForm,
    ContingencyPlanForm,
    CorrespondenceForm,
    GRCReportForm,
    GRCReportProfileForm,
    ReferralForm,
    ReturnForm,
    SharedTreatmentActionForm,
    TreatmentTaskForm,
)
from governance.models import (
    GovernanceRisk,
    GRCReport,
    GRCReportCorrespondence,
    GRCReportProfile,
    RiskActionReview,
    RiskManagementProgram,
    RiskTreatmentAction,
    RiskTreatmentReferral,
)
from governance.services import grc_reports as reports
from governance.services import institutional_risks as risks
from governance.services.risks import can_manage_risk

# ponytail: fixed cap on the report preview suggestions; page them if installations need more.
SUGGESTION_LIMIT = 50


def _risk(user, pk):
    return get_object_or_404(risks.visible_risks(user), pk=pk)


def _report(user, pk, *, read=False):
    item = get_object_or_404(GRCReport, pk=pk)
    # Reading a validated report reaches its readers; every other use stays with who prepares it.
    (reports.ensure_report_read if read else reports.ensure_report_access)(user, item)
    return item


@navigation_read_required("risk-program")
def institutional_program(request):
    program = get_object_or_404(RiskManagementProgram, code="RISCOS-TI")
    rows = risks.visible_risks(request.user).filter(program=program).select_related("unit", "owner")
    query = request.GET.get("q", "").strip()
    if query:
        rows = rows.filter(
            Q(title__icontains=query) | Q(institutional_id__icontains=query) | Q(code__icontains=query)
        )
    tier = request.GET.get("tier", "").strip()
    enterprise_count = rows.filter(enterprise_matrix=True).count()
    if tier == "enterprise":
        rows = rows.filter(enterprise_matrix=True)

    triage = (
        risks.visible_risks(request.user)
        .filter(program__isnull=True, compliance_findings__assessment__state=AssessmentState.APPROVED)
        .filter(
            ~Q(compliance_findings__assessment__snapshot__has_key="classification")
            | Q(compliance_findings__assessment__snapshot__classification=None)
        )
        .distinct()
        if risks.central_manager(request.user)
        else []
    )
    return render(
        request,
        "grc/program.html",
        {
            "program": program,
            "page": Paginator(rows.order_by("code", "institutional_id"), PAGE_SIZE).get_page(
                request.GET.get("page")
            ),
            "query": query,
            "tier": tier,
            "enterprise_count": enterprise_count,
            "central": risks.central_manager(request.user),
            "triage": triage,
        },
    )


@login_required
@require_POST
def risk_admit(request, pk):
    risk = _risk(request.user, pk)
    risks.institutionalize(risk, request.user)
    messages.success(request, gettext("Risk included in the sectoral IT risk matrix (RISCOS-TI)."))
    return redirect("management:risk-detail", pk=pk)


@login_required
@require_POST
def risk_enterprise_matrix(request, pk):
    risk = _risk(request.user, pk)
    action = request.POST.get("action", "").strip().lower()
    if action not in {"include", "remove"}:
        raise ValidationError(gettext("Select whether to include or remove the risk."))
    include = action == "include"
    reason = request.POST.get("reason", "").strip()
    risks.set_enterprise_matrix(risk, request.user, include=include, reason=reason)
    messages.success(
        request,
        gettext("Risk marked for the enterprise risk matrix (COSO ERM).")
        if include
        else gettext("Risk removed from the enterprise risk matrix (COSO ERM)."),
    )
    return redirect("management:risk-detail", pk=pk)


@login_required
def risk_treatment(request, pk):
    risk = risks.visible_risks(request.user).filter(pk=pk).first()
    # Whoever works one of its mitigation actions reads the treatment: no forms, referrals or documents.
    assignee_view = risk is None
    if assignee_view:
        assigned_risks = RiskTreatmentAction.objects.active().filter(
            Q(task__assignee=request.user) | held_by_q(request.user, "owner", "finding_action__")
        )
        risk = get_object_or_404(
            GovernanceRisk.objects.filter(pk__in=assigned_risks.values("risk_id")),
            pk=pk,
        )
        if request.method == "POST":
            raise PermissionDenied
    action = request.POST.get("action", "")
    referral_form = ReferralForm(
        request.POST if action == "send" else None, request.FILES if action == "send" else None
    )
    task_form = TreatmentTaskForm(request.POST if action == "task" else None, risk=risk)
    shared_form = SharedTreatmentActionForm(
        request.POST if action == "share" else None, risk=risk, actor=request.user
    )
    return_form = ReturnForm(
        request.POST if action == "return" else None, request.FILES if action == "return" else None
    )
    contingency_form = ContingencyPlanForm(
        request.POST if action == "contingency" else None, risk=risk, prefix="contingency"
    )
    if request.method == "POST":
        from governance.services.risks import _ensure_risk_manager

        _ensure_risk_manager(request.user, risk)
        try:
            if action == "send" and referral_form.is_valid():
                risks.send_treatment(risk, request.user, **referral_form.cleaned_data)
                done = gettext("Sent for external decision.")
            elif action == "task" and task_form.is_valid():
                risks.add_treatment_task(risk, request.user, **task_form.cleaned_data)
                done = gettext("Mitigation action added.")
            elif action == "share" and shared_form.is_valid():
                risks.link_finding_treatment(risk, request.user, **shared_form.cleaned_data)
                done = gettext("Corrective action linked to risk treatment.")
            elif action == "review-action":
                item = get_object_or_404(risk.treatment_actions.active(), pk=request.POST.get("item"))
                review_form = ActionReviewForm(request.POST, request.FILES, prefix=f"review-{item.pk}")
                if not review_form.is_valid():
                    raise ValidationError(
                        [
                            f"{review_form[name].label}: {' '.join(errors)}"
                            if name in review_form.fields
                            else " ".join(errors)
                            for name, errors in review_form.errors.items()
                        ]
                    )
                risks.review_treatment_action(item, request.user, **review_form.cleaned_data)
                done = gettext("Treatment action review recorded.")
            elif action == "contingency" and contingency_form.is_valid():
                risks.save_contingency_plan(risk, request.user, contingency_form.save(commit=False))
                done = gettext("Contingency plan saved.")
            elif action in {"contingency-activate", "contingency-close"}:
                plan = get_object_or_404(risk.contingency_plans, pk=request.POST.get("plan"))
                if action == "contingency-activate":
                    risks.activate_contingency(plan, request.user, notes=request.POST.get("notes", ""))
                    done = gettext("Contingency plan activated.")
                else:
                    used = MoneyFormField(required=False, localize=True, min_value=0).clean(
                        request.POST.get("used_amount", "")
                    )
                    risks.close_contingency(plan, request.user, used_amount=used)
                    done = gettext("Contingency plan closed.")
            elif action == "return" and return_form.is_valid():
                referral = get_object_or_404(risk.referrals, pk=request.POST.get("referral"))
                risks.return_treatment(referral, request.user, **return_form.cleaned_data)
                if return_form.cleaned_data["outcome"] == "RETURNED":
                    messages.warning(request, gettext("Treatment returned for adjustments."))
                    return redirect("management:risk-treatment", pk=pk)
                done = gettext("External decision recorded.")
            elif action == "cancel-task":
                item = get_object_or_404(risk.treatment_actions, pk=request.POST.get("item"))
                risks.cancel_treatment_task(
                    risk, request.user, action=item, reason=request.POST.get("reason", "")
                )
                done = (
                    gettext("Corrective action removed from treatment.")
                    if item.finding_action_id
                    else gettext("Mitigation action cancelled.")
                )
            else:
                raise ValidationError(gettext("Check the required fields of the selected action."))
        except ValidationError as exc:
            messages.error(request, " ".join(exc.messages))
        else:
            messages.success(request, done)
            return redirect("management:risk-treatment", pk=pk)
    can_read_documents = not assignee_view and can_manage_risk(request.user, risk)
    can_edit = can_read_documents and holds(request.user, risk, "owner")
    treatment_rows = risk.treatment_actions.select_related(
        "task__assignee", "finding_action__owner", "addresses"
    ).prefetch_related("reviews")
    actions = risks.treatment_action_rows(treatment_rows.active(), request.user)
    detached_actions = (
        risks.treatment_action_rows(treatment_rows.filter(detached_at__isnull=False), request.user)
        if can_read_documents
        else []
    )
    # The second line reviews each action at the end of the quarter (Metodologia 6.4.10).
    can_review_actions = not assignee_view and risks.central_manager(request.user)
    period_end = risks.quarter_bounds(timezone.localdate())[1]
    for item in actions:
        reviews = list(item.reviews.all())
        item.last_review = reviews[0] if reviews else None
        if can_review_actions and item.status != "CANCELLED":
            item.review_form = ActionReviewForm(
                prefix=f"review-{item.pk}",
                initial={"period_end": period_end, "outcome": risks.suggested_review_outcome(item)},
            )
    referrals = list(risk.referrals.all())
    latest = referrals[0] if referrals else None
    # Who records a pending return, named once for the gate and for the sender's hint.
    pending = next((item for item in referrals if item.outcome == "PENDING"), None)
    recorders = (
        risks.who_records_return(risk, pending.recorded_by_id) if pending and can_read_documents else ""
    )
    # A closed risk is not sent for decision: the gate no longer asks for it.
    issues = (
        []
        if risk.status == "CLOSED"
        else risks.treatment_issues(risk, show_reference=can_read_documents, recorders=recorders)
    )
    if not can_read_documents and issues:
        # Executors and readers can neither send nor record the decision: say what the work waits for.
        issues = [risks.awaiting_decision(risk)]
    # Reuse the execution gate, without exposing titles or reasons from planning records that the
    # reader cannot open. A task-only assignee receives no cross-module coverage information.
    planning_status = "unknown"
    if not assignee_view and risk.status != "CLOSED":
        from governance.services import pdca

        if risk.response == "ACCEPT":
            planning_status = "not_applicable"
        elif not pdca.planning_enforced():
            planning_status = "not_required"
        else:
            try:
                pdca.require_risk(risk, explain=False)
            except ValidationError:
                planning_status = "pending"
            else:
                planning_status = "authorized"
    return render(
        request,
        "grc/treatment.html",
        {
            "risk": risk,
            "issues": issues,
            "treatment_planning_status": planning_status,
            "treatment_decision_required": risks.requires_external_decision(risk),
            # Open the send form when sending is what the treatment is missing.
            "send_open": any(issue.anchor == "treatment-send" for issue in issues),
            # Readers see that each referral exists and how it ended; protocol and documents stay restricted.
            "referrals": referrals,
            "latest_referral": latest,
            "referral_pending": any(referral.outcome == "PENDING" for referral in referrals),
            # Sending is refused while this very treatment awaits its return (send_treatment).
            "awaiting_return": any(
                referral.outcome == "PENDING" and referral.treatment_hash == risks.treatment_hash(risk)
                for referral in referrals
            ),
            # A refused return reopens the form of the referral it was for.
            "return_open": request.POST.get("referral", "") if action == "return" else "",
            "actions": actions,
            "detached_actions": detached_actions,
            "referral_form": referral_form,
            "return_form": return_form,
            "task_form": task_form,
            "contingency_form": contingency_form,
            "contingency_plans": risk.contingency_plans.select_related("continuity_plan", "owner"),
            "risk_costs": risks.risk_costs(risk),
            "shared_form": shared_form
            if can_edit and (shared_form.is_bound or shared_form.fields["finding_action"].queryset.exists())
            else None,
            "can_edit": can_edit,
            "can_record": can_read_documents,
            "can_export_evidence": can_read_documents and _can_export_risk_documents(request.user, risk),
            # The sender of the pending referral reads who records its return instead of the form.
            "return_recorders": recorders,
            "assignee_view": assignee_view,
        },
    )


def _can_export_risk_documents(user, risk):
    return has_action_capability(
        user, CapabilityCode.GOVERNANCE_MANAGE, "export", unit_id=str(risk.unit_id or "")
    )


@login_required
def action_review_evidence(request, pk):
    review = get_object_or_404(RiskActionReview.objects.select_related("action__risk"), pk=pk)
    _risk(request.user, review.action.risk_id)
    if not can_manage_risk(request.user, review.action.risk) or not _can_export_risk_documents(
        request.user, review.action.risk
    ):
        raise PermissionDenied
    if not review.evidence:
        raise Http404
    AuditEvent.append(
        action="DOWNLOAD", object_type=review._meta.label_lower, object_id=str(review.pk), actor=request.user
    )
    response = FileResponse(
        review.evidence.open("rb"),
        as_attachment=True,
        filename=review.evidence_name or "evidence.pdf",
        content_type="application/pdf",
    )
    response["X-Content-Type-Options"] = "nosniff"
    response["Cache-Control"] = "private, no-store"
    return response


@login_required
def referral_download(request, pk):
    item = get_object_or_404(RiskTreatmentReferral, pk=pk)
    _risk(request.user, item.risk_id)
    # Shared risk summaries do not grant access to another unit's documents.
    if not can_manage_risk(request.user, item.risk) or not _can_export_risk_documents(
        request.user, item.risk
    ):
        raise PermissionDenied
    sent = request.GET.get("direction") == "SENT"
    document = item.sent_document if sent else item.document
    filename = item.sent_document_name if sent else item.document_name
    if not document:
        raise Http404
    AuditEvent.append(
        action="DOWNLOAD",
        object_type="governance.risktreatmentreferral",
        object_id=str(item.pk),
        actor=request.user,
    )
    response = FileResponse(
        document.open("rb"), as_attachment=True, filename=filename, content_type="application/pdf"
    )
    response["X-Content-Type-Options"] = "nosniff"
    response["Cache-Control"] = "private, no-store"
    return response


@navigation_read_required("risk-reports")
def report_list(request):
    query, state = request.GET.get("q", "").strip(), request.GET.get("state", "")
    queryset = GRCReport.objects.select_related("unit", "program", "created_by")
    if query:
        queryset = queryset.filter(
            Q(recipients__icontains=query)
            | Q(unit__name__icontains=query)
            | Q(program__name__icontains=query)
        )
    if state in {"DRAFT", "REVIEW", "RETURNED", "VALIDATED"}:
        queryset = queryset.filter(
            state__in=filter_values(
                request.GET, "state", allowed=("DRAFT", "REVIEW", "RETURNED", "VALIDATED")
            )
        )
    else:
        state = ""
    items = reports.accessible_reports(request.user, queryset).order_by("-period_end", "-created_at", "pk")
    profiles = [
        p
        for p in GRCReportProfile.objects.all()
        if reports.can_report(request.user, kind=p.kind, unit_id=p.unit_id)
    ]
    page = Paginator(items, PAGE_SIZE).get_page(request.GET.get("page"))
    return render(
        request,
        "grc/report_list.html",
        {
            "reports": page,
            "page": page,
            "profiles": profiles,
            "can_prepare": has_action_capability(request.user, CapabilityCode.GOVERNANCE_MANAGE, "export"),
            "query": query,
            "state": state,
            "states": GRCReport._meta.get_field("state").choices,
        },
    )


@login_required
def report_edit(request, pk=None):
    # Every report kind needs governance export somewhere; keeps the owner/unit lists closed.
    if not pk and not has_action_capability(request.user, CapabilityCode.GOVERNANCE_MANAGE, "export"):
        raise PermissionDenied
    item = _report(request.user, pk) if pk else GRCReport(created_by=request.user)
    if pk and (item.created_by_id != request.user.pk or item.state not in {"DRAFT", "RETURNED"}):
        raise PermissionDenied
    today = timezone.localdate()
    start, end = reports.previous_period(today, "QUARTERLY")
    initial = {
        "period_start": start,
        "period_end": end,
        "as_of": today,
        "due_date": today + timedelta(days=15),
        "kind": "RISKS" if risks.central_manager(request.user) else "PERFORMANCE",
    }
    if request.GET.get("profile") and not pk:
        try:
            profile = get_object_or_404(GRCReportProfile, pk=request.GET["profile"])
        except (ValidationError, ValueError) as exc:
            raise Http404 from exc
        reports.ensure_report_access(request.user, profile)
        initial.update({f: getattr(profile, f) for f in ("kind", "cadence", "recipients", "columns", "unit")})
        item.profile = profile
        item.filters = profile.filters
    form = GRCReportForm(
        request.POST or None, instance=item, initial=initial if not pk else None, actor=request.user
    )
    if request.method == "POST" and form.is_valid():
        with transaction.atomic():
            item = form.save()
            if form.cleaned_data["save_profile"]:
                profile = GRCReportProfile.objects.create(
                    program=item.program,
                    unit=item.unit,
                    kind=item.kind,
                    cadence=item.cadence,
                    name=form.cleaned_data["save_profile"],
                    recipients=item.recipients,
                    columns=item.columns,
                    filters=item.filters,
                    owner=request.user,
                )
                item.profile = profile
                item.save(update_fields=["profile"])
        return redirect("management:grc-report-detail", pk=item.pk)
    return render(
        request,
        "grc/report_form.html",
        {
            "form": form,
            "risk_columns": list(reports.RISK_COLUMNS.items()),
            "performance_columns": list(reports.PERFORMANCE_COLUMNS.items()),
            "defaults": reports.DEFAULT_COLUMNS,
            "restricted_columns": sorted(reports.RESTRICTED_COLUMNS),
        },
    )


@login_required
def report_detail(request, pk):
    item = _report(request.user, pk, read=True)
    can_prepare = reports.can_report(request.user, kind=item.kind, unit_id=item.unit_id)
    reviewers = (
        [
            u
            for u in get_user_model()
            .objects.filter(is_active=True, is_superuser=False)
            .exclude(pk=item.created_by_id)
            if reports.can_report(u, kind=item.kind, unit_id=item.unit_id)
        ]
        if can_prepare
        else []
    )
    try:
        preview = item.snapshot if item.state in {"REVIEW", "VALIDATED"} else reports.build_snapshot(item)
    except ValidationError as exc:
        preview = {}
        messages.error(request, " ".join(exc.messages))
    # Risks an external audit points at, offered to who may include them while the preview is live.
    suggested = (
        list(risks.inclusion_suggestions(request.user)[: SUGGESTION_LIMIT + 1])
        if item.kind == "RISKS"
        and item.state in {"DRAFT", "RETURNED"}
        and risks.central_manager(request.user)
        else []
    )
    checked = {}
    for risk in suggested:
        risk.blocker = risks.inclusion_blocker(risk, checked)
    if preview:
        preview = reports.rendered(preview)
        preview = {
            **preview,
            "table_rows": reports.presentation_rows(preview),
            "cards": [list(zip(preview["headers"], r, strict=True)) for r in preview["rows"]],
        }
    return render(
        request,
        "grc/report_detail.html",
        {
            "report": item,
            "preview": preview,
            "reviewers": reviewers,
            "can_prepare": can_prepare,
            # Who reads it here prepares or reviews it; say why others cannot (can_read_report).
            "restricted": can_prepare and bool(reports.RESTRICTED_COLUMNS.intersection(item.columns)),
            "can_reassign": reports.can_reassign_report(request.user, item),
            "correspondence_form": CorrespondenceForm(actor=request.user),
            "suggested_risks": suggested[:SUGGESTION_LIMIT],
            "suggestions_cut": len(suggested) > SUGGESTION_LIMIT,
            "next_action": reports.report_next_action(item, request.user),
            "workflow_steps": reports.REPORT_STEPS,
        },
    )


def _posted_reviewer(request):
    """The posted reviewer, or None for a missing, unknown or malformed id: the service then names the fix."""
    value = request.POST.get("reviewer", "")
    return get_user_model().objects.filter(pk=value).first() if value.isdecimal() else None


@login_required
@require_POST
def report_action(request, pk, action):
    item = _report(request.user, pk)
    try:
        if action == "submit":
            reports.submit_report(item, request.user, _posted_reviewer(request))
        elif action == "reassign":
            reports.reassign_report(
                item, request.user, _posted_reviewer(request), reason=request.POST.get("reason", "")
            )
        elif action in {"approve", "return"}:
            reports.review_report(
                item, request.user, approve=action == "approve", notes=request.POST.get("notes", "")
            )
        elif action == "include":
            # The same check as including one risk from its page (institutionalize).
            if not risks.central_manager(request.user):
                raise PermissionDenied
            if item.kind != "RISKS" or item.state not in {"DRAFT", "RETURNED"}:
                raise ValidationError(gettext("Only a risk report being prepared takes new risks."))
            selected = list(
                risks.inclusion_suggestions(request.user).filter(pk__in=request.POST.getlist("risks"))
            )
            if not selected:
                raise ValidationError(gettext("Select at least one suggested risk."))
            # Each risk enters on its own: one that cannot is named with its fix, the rest go in.
            checked = {}
            blockers = {risk.pk: risks.inclusion_blocker(risk, checked) for risk in selected}
            # No transaction spans the loop: institutionalize commits per risk, so a failure keeps the rest.
            included, failures = [], []
            for risk in selected:
                if blockers[risk.pk]:
                    continue
                try:
                    included.append(risks.institutionalize(risk, request.user, notify_managers=False))
                except ValidationError as exc:
                    failures.append(" ".join(exc.messages))
            if included:
                risks.announce_inclusions(request.user, included)
            if included:
                messages.success(
                    request,
                    ngettext(
                        "{value0} risk included in the organizational program.",
                        "{value0} risks included in the organizational program.",
                        len(included),
                    ).format(value0=len(included)),
                )
            for reason in [*filter(None, blockers.values()), *failures]:
                messages.error(request, reason)
        elif action == "revise":
            new = reports.revise_report(item, request.user)
            return redirect("management:grc-report-edit", pk=new.pk)
        elif action == "correspondence":
            form = CorrespondenceForm(request.POST, request.FILES, actor=request.user)
            if not form.is_valid():
                raise ValidationError(
                    [
                        f"{form[name].label}: {' '.join(errors)}"
                        if name in form.fields
                        else " ".join(errors)
                        for name, errors in form.errors.items()
                    ]
                )
            reports.record_correspondence(item, request.user, **form.cleaned_data)
        elif action == "homologate":
            correspondence = get_object_or_404(item.correspondence, pk=request.POST.get("correspondence"))
            reports.homologate_report(item, request.user, correspondence)
            messages.success(request, gettext("Homologation recorded."))
        else:
            raise Http404
    except ValidationError as exc:
        messages.error(request, " ".join(exc.messages))
    return redirect("management:grc-report-detail", pk=pk)


@login_required
def report_download(request, pk, format):
    item = _report(request.user, pk, read=True)
    if format not in {"PDF", "CSV"} or item.state != "VALIDATED" or item.generation_state != "READY":
        raise Http404
    field = item.pdf_file if format == "PDF" else item.csv_file
    if not field:
        raise Http404
    AuditEvent.append(
        action="DOWNLOAD",
        object_type="governance.grcreport",
        object_id=str(item.pk),
        actor=request.user,
        metadata={"format": format, "sha256": item.file_hashes.get(format)},
    )
    response = FileResponse(
        field.open("rb"),
        as_attachment=True,
        filename=f"report-v{item.version}.{format.lower()}",
        content_type="application/pdf" if format == "PDF" else "text/csv; charset=utf-8",
    )
    response["X-Content-Type-Options"] = "nosniff"
    response["Cache-Control"] = "private, no-store"
    return response


@login_required
def correspondence_download(request, pk):
    item = get_object_or_404(GRCReportCorrespondence, pk=pk)
    reports.ensure_report_access(request.user, item.report)
    if not has_action_capability(
        request.user,
        CapabilityCode.GOVERNANCE_MANAGE,
        "export",
        unit_id=str(item.report.unit_id or ""),
    ):
        raise PermissionDenied
    if not item.document:
        raise Http404
    AuditEvent.append(
        action="DOWNLOAD",
        object_type="governance.grcreportcorrespondence",
        object_id=str(item.pk),
        actor=request.user,
    )
    response = FileResponse(
        item.document.open("rb"), as_attachment=True, filename="document.pdf", content_type="application/pdf"
    )
    response["X-Content-Type-Options"] = "nosniff"
    response["Cache-Control"] = "private, no-store"
    return response


@login_required
def profile_edit(request, pk):
    from core.review import record_transition

    profile = get_object_or_404(GRCReportProfile, pk=pk)
    reports.ensure_report_access(request.user, profile)
    if profile.owner_id != request.user.pk:
        raise PermissionDenied(gettext("Only the person responsible can configure the model."))
    form = GRCReportProfileForm(request.POST or None, instance=profile, actor=request.user)
    if request.method == "POST" and form.is_valid():
        with transaction.atomic():
            record_transition(form.save(), request.user, "REPORT_PROFILE_UPDATE")
        messages.success(request, gettext("Model updated for the next preparations."))
        return redirect("management:grc-report-list")
    return render(
        request,
        "grc/report_form.html",
        {
            "form": form,
            "title": gettext_lazy("Configure report template"),
            "button_label": gettext("Save template"),
            "risk_columns": list(reports.RISK_COLUMNS.items()),
            "performance_columns": list(reports.PERFORMANCE_COLUMNS.items()),
            "defaults": reports.DEFAULT_COLUMNS,
            "restricted_columns": sorted(reports.RESTRICTED_COLUMNS),
        },
    )
