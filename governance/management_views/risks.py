from __future__ import annotations

from uuid import UUID

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import (
    Case,
    F,
    Prefetch,
    Q,
    When,
)
from django.http import Http404, HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.translation import gettext, gettext_lazy
from django.views.decorators.http import require_POST

from compliance.models import (
    ComplianceFinding,
    ControlAssessment,
    ProgramControl,
)
from compliance.permissions import (
    can_edit_finding,
    can_execute_assessment,
    scoped_assessments,
    scoped_findings,
    scoped_programs,
)
from compliance.services.findings import set_finding_risks
from core.holders import holds
from core.list_filters import (
    apply_sort,
    choice_filter,
    filter_field,
    list_filter_context,
    search_filter,
)
from core.models import (
    CapabilityCode,
)
from core.navigation import navigation_read_required
from core.permissions import (
    has_action_capability,
    scope_queryset,
)
from governance.forms import (
    GovernanceRiskForm,
    RiskCategoryToleranceFormSet,
    RiskFactorFormSet,
    RiskPolicyForm,
    objective_choices,
)
from governance.management_views.common import (
    GOVERNANCE_WRITE_ROLES,
    _check_action_unit,
    _error_message,
    _limit_form_units,
    _limit_linked_choices,
    _page,
    capabilities_required,
    global_capabilities_required,
)
from governance.models import (
    Contract,
    GovernanceRisk,
    ITProcess,
    PlanningRiskUpdate,
    RiskAssessmentDecision,
    RiskFactorRole,
    RiskPolicy,
    RiskPolicyState,
    RiskStatus,
    Service,
    level_rank,
)
from governance.services.export_registry import can_export
from governance.services.risks import (
    RISK_STEPS,
    announce_risk_policy_draft,
    approve_risk_acceptance,
    approve_risk_policy,
    awaits_monitoring,
    can_approve_acceptance,
    can_manage_risk,
    ensure_risk_treatment_owner,
    record_risk_snapshot,
    return_risk_acceptance,
    risk_control_posture,
    risk_next_action,
    risk_policy_authors,
    risk_review_context,
    set_risk_controls,
    start_monitoring,
)
from governance.templatetags.igovmanager import same_page


def next_action_is_primary(request: HttpRequest, next_action: dict) -> bool:
    """Whether _workflow_next_action.html draws its button as primary (shown, reachable, off-page)."""
    url = next_action.get("action_url")
    if not (url and next_action.get("action_label")) or same_page(url, request.path):
        return False
    availability = getattr(request, "module_availability", None)
    return availability is None or availability.url_enabled(url)


def _limit_risk_controls(form, request: HttpRequest, risk=None) -> None:
    if "program_control_ids" not in form.fields:
        return
    queryset = scope_queryset(
        ProgramControl.objects.select_related("baseline__program", "control"),
        request.user,
        field="baseline__program__unit_id",
    ).filter(baseline__state="ACTIVE")
    from governance.services.institutional_risks import central_manager

    if risk is not None and not (risk.program_id and central_manager(request.user)):
        queryset = queryset.filter(baseline__program__unit_id=risk.unit_id)
    form.fields["program_control_ids"].queryset = queryset


RISK_SORT_FIELDS = {
    "priority": "_priority",
    "code": "code",
    "owner": ("owner__first_name", "owner__last_name", "owner__username"),
    "review": "next_review",
}


@navigation_read_required("risks")
def risk_list(request: HttpRequest) -> HttpResponse:
    from governance.services.institutional_risks import filter_risks, visible_risks

    queryset = visible_risks(request.user).select_related("unit", "owner", "category")
    queryset, applied = filter_risks(queryset, request.GET, request.user)
    management_scope, query, focus, status, probability, impact = (
        applied[name] for name in ("management_scope", "q", "focus", "status", "probability", "impact")
    )
    # Closed risks last; otherwise the model order (status, impact, probability, code).
    closed_last = Case(When(status=RiskStatus.CLOSED, then=1), default=0)
    # Metodologia 6.3: inherent severity × priority weight; unweighted risks sort last either way.
    queryset = queryset.annotate(_priority=F("probability") * F("impact") * F("priority_weight"))
    sort = request.GET.get("sort", "")
    if sort.lstrip("-") == "priority":
        priority = F("_priority")
        queryset = queryset.order_by(
            priority.asc(nulls_last=True) if sort == "priority" else priority.desc(nulls_last=True), "pk"
        )
    else:
        queryset = apply_sort(
            queryset,
            request,
            RISK_SORT_FIELDS,
            default=(closed_last, "status", "-impact", "-probability", "code"),
        )
    page = _page(request, queryset)
    risk_policy = RiskPolicy.current()
    for item in page:
        item.above_appetite = bool(
            risk_policy
            and level_rank(risk_policy.level_for(item.residual_probability, item.residual_impact))
            > level_rank(risk_policy.appetite_level)
        )
    labels = {
        "open": gettext("risks not closed"),
        "high": gettext("high or critical risks not closed"),
        "critical": gettext("critical risks not closed"),
        "overdue": gettext("risks not closed with an overdue review"),
        "treatment_overdue": gettext("Overdue treatment"),
        "acceptance_pending": gettext("Risk acceptances to approve"),
        "return_pending": gettext("External returns to record"),
    }
    dimensions = []
    if probability:
        dimensions.append(gettext("residual probability {value0}").format(value0=f"{probability}"))
    if impact:
        dimensions.append(gettext("residual impact {value0}").format(value0=f"{impact}"))
    filters = list_filter_context(
        clear_url=reverse("management:risk-list"),
        total=page.paginator.count,
        filter_id="risk-filters",
        controls=[
            choice_filter(
                "management_scope",
                gettext("Risk matrix tier"),
                management_scope,
                [
                    ("departmental", gettext("Departmental only")),
                    ("institutional", gettext("Sectoral IT risk matrix (RISCOS-TI)")),
                    ("enterprise", gettext("Enterprise risk matrix (COSO ERM)")),
                ],
                empty_label=gettext("All matrix tiers"),
            ),
            search_filter(
                "q",
                gettext("Search"),
                query,
                placeholder=gettext("Code, risk, category or unit"),
            ),
            choice_filter(
                "focus",
                gettext("Focus"),
                focus,
                # Every focus leaves closed risks out; "Open" would read as the status of that name.
                [
                    ("open", gettext("Not closed")),
                    ("high", gettext("High or critical, not closed")),
                    ("critical", gettext("Critical, not closed")),
                    ("overdue", gettext("Review overdue")),
                    ("treatment_overdue", gettext("Overdue treatment")),
                    ("acceptance_pending", labels["acceptance_pending"]),
                    ("return_pending", labels["return_pending"]),
                ],
                empty_label=gettext("All risks"),
            ),
            choice_filter(
                "status",
                gettext("Status"),
                status,
                RiskStatus.choices,
                empty_label=gettext("All statuses"),
            ),
            choice_filter(
                "probability",
                gettext("Residual probability"),
                probability,
                [(str(value), str(value)) for value in range(1, 6)],
                empty_label=gettext("All"),
            ),
            choice_filter(
                "impact",
                gettext("Residual impact"),
                impact,
                [(str(value), str(value)) for value in range(1, 6)],
                empty_label=gettext("All"),
            ),
        ],
        active_labels=[
            {
                "departmental": gettext("management exclusively departmental"),
                "institutional": gettext("organizational program"),
                "enterprise": gettext("Enterprise risk matrix (COSO ERM)"),
            }.get(management_scope),
            gettext("search: “{value0}”").format(value0=f"{query}") if query else None,
            labels.get(focus),
            dict(RiskStatus.choices).get(status),
            *dimensions,
        ],
    )
    return render(
        request,
        "management/risk_list.html",
        {
            "can_export": can_export(request.user, "RISKS"),
            "page": page,
            "query": query,
            "focus": focus,
            "status": status,
            "probability": probability,
            "impact": impact,
            "risk_policy": RiskPolicy.current(),
            **filters,
        },
    )


@capabilities_required(CapabilityCode.GOVERNANCE_MANAGE)
def risk_policy_list(request: HttpRequest) -> HttpResponse:
    query = request.GET.get("q", "").strip()
    state = request.GET.get("state", "").strip()
    policies = RiskPolicy.objects.select_related("created_by", "approved_by").order_by("-version")
    if query:
        condition = Q(notes__icontains=query) | Q(semver__icontains=query)
        if query.isascii() and query.isdigit():
            condition |= Q(version=int(query))
        policies = policies.filter(condition)

    policies = filter_field(
        policies,
        request.GET,
        "state",
        "state",
        default=state,
        allowed=(value for value, _label in RiskPolicyState.choices),
    )
    from core.semver import parse

    page = _page(request, sorted(policies, key=lambda policy: parse(policy.semver), reverse=True))
    for policy in page:
        policy.drafted_by_viewer = (
            policy.state == RiskPolicyState.DRAFT and request.user.pk in risk_policy_authors(policy)
        )
    filters = list_filter_context(
        clear_url=reverse("management:risk-policy-list"),
        total=page.paginator.count,
        filter_id="risk-policy-filters",
        controls=[
            search_filter("q", gettext("Search"), query, placeholder=gettext("Version or observations")),
            choice_filter(
                "state",
                gettext("Status"),
                state,
                RiskPolicyState.choices,
                empty_label=gettext("All statuses"),
            ),
        ],
        active_labels=[
            gettext("search: “{value0}”").format(value0=f"{query}") if query else None,
            dict(RiskPolicyState.choices).get(state),
        ],
    )
    return render(
        request,
        "management/risk_policy_list.html",
        {
            "policies": page,
            "current_policy": RiskPolicy.current(),
            **filters,
        },
    )


@login_required
def risk_policy_edit(request: HttpRequest, pk=None) -> HttpResponse:
    action = "update" if pk else "create"
    if not has_action_capability(
        request.user,
        CapabilityCode.GOVERNANCE_MANAGE,
        action,
        unit_id="",
    ):
        raise PermissionDenied
    policy = get_object_or_404(RiskPolicy, pk=pk) if pk else None
    if policy and policy.state != RiskPolicyState.DRAFT:
        raise PermissionDenied(gettext("Approved or replaced policies are immutable."))
    form = RiskPolicyForm(request.POST or None, instance=policy)
    if policy is not None:
        form.instance._defer_tolerance_check = True
    tolerance_formset = RiskCategoryToleranceFormSet(
        request.POST or None, instance=policy or RiskPolicy(), prefix="tolerances"
    )
    if request.method == "POST" and form.is_valid() and tolerance_formset.is_valid():
        try:
            with transaction.atomic():
                item = form.save(commit=False)
                created = item.created_by_id is None
                if created:
                    item.created_by = request.user
                item.save()
                tolerance_formset.instance = item
                tolerance_formset.save()
                item._defer_tolerance_check = False
                item.clean()
                if created:
                    announce_risk_policy_draft(item, request.user)
        except ValidationError as exc:
            form.add_error(None, _error_message(exc))
        else:
            messages.success(request, gettext("Risk policy saved as draft."))
            return redirect("management:risk-policy-list")
    return render(
        request,
        "management/form.html",
        {
            "form": form,
            "tolerance_formset": tolerance_formset,
            "title": gettext_lazy("Risk policy"),
            "cancel_url": reverse("management:risk-policy-list"),
        },
    )


@global_capabilities_required(CapabilityCode.GOVERNANCE_MANAGE, action="approve")
@require_POST
def risk_policy_approve(request: HttpRequest, pk) -> HttpResponse:
    policy = get_object_or_404(RiskPolicy, pk=pk)
    try:
        approve_risk_policy(policy, request.user)
    except ValidationError as exc:
        messages.error(request, _error_message(exc))
    else:
        messages.success(request, gettext("Approved risk policy and replaced previous version."))
    return redirect("management:risk-policy-list")


@capabilities_required(*GOVERNANCE_WRITE_ROLES)
def risk_edit(request: HttpRequest, pk=None) -> HttpResponse:
    from governance.services.grc_journey import start_journey
    from governance.services.institutional_risks import visible_risks
    from governance.services.risk_planning import coverage

    action = "update" if pk else "create"
    if not any(
        has_action_capability(request.user, capability, action) for capability in GOVERNANCE_WRITE_ROLES
    ):
        raise PermissionDenied
    risk = get_object_or_404(visible_risks(request.user), pk=pk) if pk else None
    # ModelForm validation mutates its instance, including on rejected submissions.
    # Guidance must describe the persisted record, never unsaved unit/owner changes.
    planning_risk = GovernanceRisk.objects.get(pk=risk.pk) if risk else None
    was_closed = planning_risk and planning_risk.status == RiskStatus.CLOSED
    finding = None
    if risk is None and request.GET.get("finding"):
        try:
            finding_pk = UUID(request.GET["finding"])
        except ValueError as exc:
            raise Http404 from exc
        finding = get_object_or_404(scoped_findings(request.user), pk=finding_pk)
        if not can_edit_finding(request.user, finding):
            raise PermissionDenied
    assessment = None
    if risk is None and finding is None and request.GET.get("assessment"):
        try:
            assessment_pk = UUID(request.GET["assessment"])
        except ValueError as exc:
            raise Http404 from exc
        assessment = get_object_or_404(scoped_assessments(request.user), pk=assessment_pk)
        if not can_execute_assessment(request.user, assessment):
            raise PermissionDenied
    if risk:
        _check_action_unit(
            request.user,
            risk.unit_id,
            "update",
            *GOVERNANCE_WRITE_ROLES,
        )
    initial = None
    if risk is None and request.method == "GET":
        source = request.GET.get("source", "").strip()
        initial = {
            "title": request.GET.get("title", "").strip(),
            "description": source,
            "unit": request.GET.get("unit") or None,
        }
        if finding:
            initial = {
                "title": finding.display_title,
                "description": gettext("Finding of conformity: {value0} {value1}").format(
                    value0=f"{finding.display_title}", value1=f"{finding.description}"
                ),
                "unit": finding.program.unit_id,
            }
        elif assessment:
            control = assessment.program_control.control
            initial = {
                "title": gettext("Failure of control {value0}").format(value0=control.code),
                "description": gettext(
                    "Risk arising from a failed test on control {value0} — {value1}."
                ).format(value0=control.code, value1=control.title),
                "unit": assessment.campaign.program.unit_id,
            }
    form = GovernanceRiskForm(request.POST or None, instance=risk, initial=initial, actor=request.user)
    _limit_form_units(
        form,
        request.user,
        *GOVERNANCE_WRITE_ROLES,
        action="update" if risk else "create",
    )
    _limit_linked_choices(form, request, *GOVERNANCE_WRITE_ROLES)
    _limit_risk_controls(form, request, risk)
    if finding and finding.program.unit_id:
        form.fields["unit"].queryset = form.fields["unit"].queryset.filter(pk=finding.program.unit_id)
    if assessment and assessment.campaign.program.unit_id:
        form.fields["unit"].queryset = form.fields["unit"].queryset.filter(
            pk=assessment.campaign.program.unit_id
        )
    # Causes and consequences ride along when the page posts them; other clients leave them as they are.
    factor_formset = RiskFactorFormSet(
        request.POST if "factors-TOTAL_FORMS" in request.POST else None,
        instance=risk or GovernanceRisk(),
        prefix="factors",
    )
    planning = None
    if (
        request.method == "POST"
        and form.is_valid()
        and (not factor_formset.is_bound or factor_formset.is_valid())
    ):
        from work.project_services import lock_graph

        try:
            with transaction.atomic():
                # Graph before risk, as transition_task does: saving the risk syncs its tasks.
                lock_graph()
                if risk is not None:
                    # The bound ModelForm already applied cleaned_data onto ``risk``
                    # during validation, so compare against the stored row, locked
                    # so a concurrent edit cannot slip in before the snapshot.
                    current = GovernanceRisk.objects.select_for_update().get(pk=risk.pk)
                    # Fields outside the form keep the locked row's values instead of the stale load.
                    for field in GovernanceRisk._meta.concrete_fields:
                        if not field.primary_key and field.name not in form.fields:
                            setattr(risk, field.attname, getattr(current, field.attname))
                    ensure_risk_treatment_owner(
                        request.user,
                        current,
                        {
                            field: form.cleaned_data[field]
                            for field in (
                                "residual_probability",
                                "residual_impact",
                                "response",
                                "treatment_plan",
                                "external_decision_required",
                                "requested_resources",
                                "due_date",
                                "next_review",
                                "status",
                            )
                            if field in form.cleaned_data
                        },
                    )
                item = form.save()
                if factor_formset.is_bound:
                    factor_formset.instance = item
                    factor_formset.save()
                set_risk_controls(
                    item,
                    request.user,
                    form.cleaned_data.get("program_control_ids", []),
                )
                if form.records_assessment:
                    record_risk_snapshot(
                        item,
                        request.user,
                        rationale=form.cleaned_data.get("rationale", ""),
                        accepted_until=form.cleaned_data.get("accepted_until"),
                    )
                if finding:
                    # Keep risk creation, its assessment and the origin link atomic.
                    locked_finding = ComplianceFinding.objects.select_for_update().get(pk=finding.pk)
                    set_finding_risks(locked_finding, request.user, [*locked_finding.risks.all(), item])
                if assessment:
                    # Keep risk creation and the evaluation link atomic.
                    locked_assessment = ControlAssessment.objects.select_for_update().get(pk=assessment.pk)
                    locked_assessment.risks.add(item)
                if risk is None and (finding or assessment):
                    from governance.services.institutional_risks import institutionalize

                    institutionalize(
                        item,
                        request.user,
                        finding=locked_finding if finding else None,
                        force_it_matrix=True,
                    )
        except ValidationError as exc:
            # A rule naming a field of this form (the closure justification) sits under that field.
            if any(error.code == "planning_coverage" for error in getattr(exc, "error_list", [])):
                # Name only the actions this user may see; the panel above links each to its fix.
                planning = coverage(planning_risk, request.user)
                reasons = (
                    [str(row["reason"]) for row in planning["rows"] if row["reason"]] if planning else []
                )
                form.add_error(
                    None,
                    reasons or gettext("Link this risk to an authorized planning action to start treatment."),
                )
            elif hasattr(exc, "error_dict") and set(exc.error_dict) <= set(form.fields):
                form.add_error(None, exc)
            else:
                form.add_error(None, _error_message(exc))
        else:
            if item.status == RiskStatus.CLOSED and not was_closed:
                messages.success(request, gettext("Risk closed and residual assessment recorded."))
            elif form.records_assessment:
                messages.success(request, gettext("Saved risk and recorded assessment."))
            else:
                messages.success(request, gettext("Risk saved."))
            if assessment:
                messages.success(request, gettext("Risk linked to the assessment."))
                return redirect("compliance:assessment-execute", pk=assessment.pk)
            return redirect("management:risk-detail", pk=item.pk)
    risk_planning = planning or coverage(planning_risk, request.user)
    from governance.services.institutional_risks import requires_external_decision

    start_journey(request, risk_planning)
    return render(
        request,
        "management/form.html",
        {
            "form": form,
            "factor_formset": factor_formset,
            "title": gettext_lazy("Edit institutional risk")
            if risk
            else gettext_lazy("New institutional risk"),
            "risk_planning": risk_planning,
            "risk_review": risk_review_context(planning_risk, request.user) if planning_risk else None,
            "treatment_decision_required": bool(planning_risk and requires_external_decision(planning_risk)),
            "description": (
                gettext(
                    "Risk originated from the finding: {value0}. When saving, the link will be registered. Describe the risk scenario and evaluate probability, impact and response in this process."
                ).format(value0=f"{finding.display_title}")
                if finding
                else gettext(
                    "Risk from a failed test. Saving links it to the assessment and takes you back to it."
                )
                if assessment
                else gettext("Record the risk assessment and treatment.")
            ),
            "cancel_url": (
                reverse("management:risk-detail", args=[risk.pk])
                if risk
                else reverse("compliance:assessment-execute", args=[assessment.pk])
                if assessment
                else reverse("management:risk-list")
            ),
        },
    )


@login_required
def risk_detail(request: HttpRequest, pk) -> HttpResponse:
    from governance.services.grc_journey import start_journey
    from governance.services.risk_planning import coverage

    visible_services = scope_queryset(Service.objects.all(), request.user)
    visible_processes = scope_queryset(ITProcess.objects.all(), request.user)
    visible_contracts = scope_queryset(Contract.objects.select_related("supplier"), request.user)
    from governance.services.institutional_risks import visible_risks

    risk = get_object_or_404(
        (
            GovernanceRisk.objects.select_related("unit", "owner", "category")
            .prefetch_related(
                Prefetch("services", queryset=visible_services),
                Prefetch("processes", queryset=visible_processes),
                Prefetch("contracts", queryset=visible_contracts),
                Prefetch(
                    "program_controls",
                    queryset=ProgramControl.objects.filter(
                        baseline__program__in=scoped_programs(request.user)
                    ).select_related("control", "baseline__program"),
                ),
                "assessments__policy",
                "assessments__assessed_by",
                "treatment_actions__task__assignee",
                "treatment_actions__finding_action__owner",
                "scf_risks__edition",
                "scf_threats__edition",
            )
            .filter(pk__in=visible_risks(request.user).values("pk"))
        ),
        pk=pk,
    )
    factors = list(risk.factors.select_related("factor_type"))
    from governance.services.institutional_risks import (
        central_manager,
        requires_external_decision,
        treatment_action_rows,
        treatment_issues,
    )
    from governance.services.planning_access import visible_demands
    from governance.services.planning_value import can_refer

    planning = coverage(risk, request.user)
    start_journey(request, planning)
    can_manage = can_manage_risk(request.user, risk)
    treatment_pending = treatment_issues(risk) if risk.status == RiskStatus.OPEN else []
    can_decide = can_approve_acceptance(request.user, risk)
    from compliance.services.findings import finding_verifications

    findings = list(
        scoped_findings(request.user).filter(risks=risk).prefetch_related("actions", "related_controls")
    )
    verifications = finding_verifications(findings)
    assessment_ids = {item.pk for row in verifications.values() for item in row["assessments"]}
    visible_assessment_ids = set(
        scoped_assessments(request.user).filter(pk__in=assessment_ids).values_list("pk", flat=True)
    )
    for finding in findings:
        verification = verifications[finding.pk]
        # A risk may be visible through a finding in another unit. Never summarize hidden assessments.
        finding.visible_assessments = [
            item for item in verification["assessments"] if item.pk in visible_assessment_ids
        ]
        finding.verification_state = (
            verification["state"]
            if all(item.pk in visible_assessment_ids for item in verification["assessments"])
            else None
        )
        finding.actions_done = verification["actions_done"]
        finding.actions_total = verification["actions_total"]
    next_action = risk_next_action(
        risk,
        planning,
        can_act=can_manage and holds(request.user, risk, "owner"),
        show_reference=can_manage,
        can_decide=can_decide,
        viewer=request.user,
    )
    return render(
        request,
        "management/risk_detail.html",
        {
            "risk": risk,
            "risk_planning": planning,
            "external_decision_required": risk.status == RiskStatus.OPEN and requires_external_decision(risk),
            "external_decision_pending": bool(treatment_pending),
            # Readers of the risk see its mitigation tasks; only those they may open are links.
            "treatment_actions": treatment_action_rows(
                [item for item in risk.treatment_actions.all() if item.detached_at is None], request.user
            ),
            "risk_policy": RiskPolicy.current(),
            "can_manage_risk": can_manage,
            "central_manager": central_manager(request.user),
            "risk_history": risk.assessments.all(),
            # The trail of the risk also tells its mitigation (actions and their tasks) and the
            # plan monitoring updates that cover it.
            "history_related": [
                *risk.treatment_actions.all(),
                *(
                    item.finding_action if item.finding_action_id else item.task
                    for item in risk.treatment_actions.all()
                ),
                *PlanningRiskUpdate.objects.filter(linked_risk=risk).only("pk"),
            ],
            # What the deciders are approving, and how the risk was closed: only where the page shows them.
            "acceptance_terms": risk.assessments.first() if can_decide else None,
            "risk_closure": risk.assessments.filter(decision=RiskAssessmentDecision.CLOSURE).first()
            if risk.status == RiskStatus.CLOSED
            else None,
            "risk_posture": risk_control_posture(risk, request.user),
            "risk_causes": [f for f in factors if f.role == RiskFactorRole.CAUSE],
            "risk_consequences": [f for f in factors if f.role == RiskFactorRole.CONSEQUENCE],
            "risk_objectives": objective_choices().filter(risks=risk),
            "risk_review": risk_review_context(risk, request.user),
            "source_findings": findings,
            "verified_finding_count": sum(finding.verification_state == "verified" for finding in findings),
            # One note explains the dash of every finding whose later approved assessments the reader cannot see.
            "findings_lack_assessment": any(not finding.visible_assessments for finding in findings),
            "can_propose_need": can_refer(request.user, risk, "source_risk"),
            "planning_demand": visible_demands(request.user).filter(source_risk=risk).first(),
            # Managers read the protocol; only the owner moves the treatment on (ensure_risk_treatment_owner).
            "next_action": next_action,
            # Only one primary button: "Follow treatment" yields when the workflow block shows its own.
            "next_action_is_primary": next_action_is_primary(request, next_action),
            "can_decide_acceptance": can_decide,
            # The owner moves an approved acceptance on to monitoring in one step.
            "can_start_monitoring": can_manage
            and holds(request.user, risk, "owner")
            and awaits_monitoring(risk)
            and not treatment_issues(risk),
            "workflow_steps": RISK_STEPS,
        },
    )


@login_required
@require_POST
def risk_acceptance_approve(request: HttpRequest, pk) -> HttpResponse:
    from governance.services.institutional_risks import visible_risks

    risk = get_object_or_404(visible_risks(request.user), pk=pk)
    try:
        approve_risk_acceptance(risk, request.user)
    except ValidationError as exc:
        messages.error(request, _error_message(exc))
    else:
        messages.success(request, gettext("Risk acceptance approved."))
    return redirect("management:risk-detail", pk=pk)


@login_required
@require_POST
def risk_acceptance_return(request: HttpRequest, pk) -> HttpResponse:
    from governance.services.institutional_risks import visible_risks

    risk = get_object_or_404(visible_risks(request.user), pk=pk)
    try:
        return_risk_acceptance(risk, request.user, reason=request.POST.get("reason", ""))
    except ValidationError as exc:
        messages.error(request, _error_message(exc))
    else:
        messages.success(request, gettext("Risk acceptance returned to the owner."))
    return redirect("management:risk-detail", pk=pk)


@login_required
@require_POST
def risk_start_monitoring(request: HttpRequest, pk) -> HttpResponse:
    from governance.services.institutional_risks import visible_risks

    risk = get_object_or_404(visible_risks(request.user), pk=pk)
    try:
        start_monitoring(risk, request.user)
    except ValidationError as exc:
        messages.error(request, _error_message(exc))
    else:
        messages.success(request, gettext("The risk is now in monitoring."))
    return redirect("management:risk-detail", pk=pk)


@login_required
@require_POST
def risk_planning_request(request: HttpRequest, pk) -> HttpResponse:
    from governance.services.institutional_risks import visible_risks
    from governance.services.risk_planning import flash_coverage_request

    risk = get_object_or_404(visible_risks(request.user), pk=pk)
    flash_coverage_request(request, risk=risk)
    return redirect("management:risk-detail", pk=risk.pk)
