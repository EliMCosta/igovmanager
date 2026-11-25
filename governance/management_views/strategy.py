from __future__ import annotations

from datetime import date

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import transaction
from django.db.models import (
    Q,
)
from django.http import Http404, HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext, gettext_lazy
from django.views.decorators.http import require_POST

from compliance.models import (
    ProgramControl,
)
from core.forms import person_label
from core.list_filters import (
    apply_sort,
    choice_filter,
    filter_field,
    filter_options,
    list_filter_context,
    search_filter,
)
from core.models import (
    CapabilityCode,
    OrganizationUnit,
)
from core.navigation import navigation_read_required
from core.permissions import (
    GOVERNANCE_READ_CAPABILITIES,
    authorized_queryset,
    globally_scoped,
    has_action_capability,
    permitted_unit_ids,
    scope_queryset,
)
from governance.forms import (
    GovernanceBodyForm,
    GovernanceDecisionForm,
    GovernanceProfileForm,
)
from governance.management_views.common import (
    GOVERNANCE_WRITE_ROLES,
    _check_action_unit,
    _error_message,
    _limit_form_units,
    _limit_linked_choices,
    _page,
    _posted_reason,
    _scoped,
    capabilities_required,
    global_capabilities_required,
    scoped_governance_records,
)
from governance.models import (
    DecisionStatus,
    GovernanceBody,
    GovernanceDecision,
    GovernanceSettings,
    ITProcess,
    ObjectiveStatus,
    PerformanceIndicator,
    PlanningIndicatorCommitment,
    PlanningTacticalObjective,
    Service,
)
from governance.services import planning_access, planning_workspace
from governance.services.objectives import objective_catalog, objective_for_user
from governance.services.oversight import (
    DECISION_STEPS,
    cancel_decision,
    decision_next_action,
    implement_decision,
)


@navigation_read_required("organization")
def organization(request: HttpRequest) -> HttpResponse:
    from compliance.permissions import scoped_programs

    unit_ids = permitted_unit_ids(request.user, GOVERNANCE_READ_CAPABILITIES)
    if globally_scoped(request.user, GOVERNANCE_READ_CAPABILITIES):
        units = OrganizationUnit.objects.select_related("parent")
    else:
        units = OrganizationUnit.objects.filter(pk__in=unit_ids).select_related("parent")
    from core.unit_scope import active_unit_scope

    scope = active_unit_scope(request.user)
    if scope and scope.unit_ids is not None:
        units = units.filter(pk__in=scope.unit_ids)
    unit_by_id = {str(unit.pk): unit for unit in units}
    children: dict[str | None, list[OrganizationUnit]] = {}
    for unit in units:
        parent_id = str(unit.parent_id) if unit.parent_id and str(unit.parent_id) in unit_by_id else None
        children.setdefault(parent_id, []).append(unit)
    ordered_units = []

    def append_branch(parent_id: str | None, depth: int) -> None:
        for unit in sorted(children.get(parent_id, []), key=lambda item: item.code):
            unit.tree_depth = depth
            unit.tree_prefix = "↳ " * depth
            unit.is_context_ancestor = bool(unit_ids and str(unit.pk) not in unit_ids)
            ordered_units.append(unit)
            append_branch(str(unit.pk), depth + 1)

    append_branch(None, 0)
    bodies = scoped_governance_records(
        GovernanceBody.objects.select_related("unit", "chair").prefetch_related("members"),
        request.user,
    )
    bodies = list(bodies)
    for body in bodies:
        body.can_edit = has_action_capability(
            request.user, CapabilityCode.GOVERNANCE_MANAGE, "update", unit_id=str(body.unit_id or "")
        )
    baseline_ids = scoped_programs(request.user).exclude(current_baseline=None).values("current_baseline_id")
    controls = (
        ProgramControl.objects.filter(baseline_id__in=baseline_ids)
        .select_related("baseline__program__unit", "control", "owner")
        .prefetch_related("responsibilities__user")
    )
    return render(
        request,
        "management/organization.html",
        {
            "profile": GovernanceSettings.load(),
            "units": ordered_units,
            "bodies": bodies,
            "controls": controls,
            "can_edit_profile": has_action_capability(
                request.user, CapabilityCode.SETTINGS_REFERENCE_DATA_MANAGE, "update", unit_id=""
            ),
            "can_administer_units": has_action_capability(
                request.user, CapabilityCode.SETTINGS_UNITS_MANAGE, "read", unit_id=""
            ),
        },
    )


@global_capabilities_required(
    CapabilityCode.SETTINGS_REFERENCE_DATA_MANAGE,
    action="update",
)
def governance_profile_edit(request: HttpRequest) -> HttpResponse:
    profile = GovernanceSettings.load()
    form = GovernanceProfileForm(request.POST or None, request.FILES or None, instance=profile)
    if request.method == "POST" and form.is_valid():
        # Only the profile's own columns: a stale form must not undo settings changed elsewhere (MCP access).
        form.save(commit=False).save(update_fields=[*form.Meta.fields, "updated_at"])
        messages.success(request, gettext("Organizational profile updated."))
        return redirect("management:organization")
    return render(
        request,
        "management/form.html",
        {
            "form": form,
            "title": gettext_lazy("Organizational profile"),
            "cancel_url": reverse("management:organization"),
        },
    )


@capabilities_required(CapabilityCode.GOVERNANCE_MANAGE)
def governance_body_edit(request: HttpRequest, pk=None) -> HttpResponse:
    action = "update" if pk else "create"
    if not has_action_capability(request.user, CapabilityCode.GOVERNANCE_MANAGE, action):
        raise PermissionDenied
    body = get_object_or_404(GovernanceBody, pk=pk) if pk else None
    if body and not has_action_capability(
        request.user,
        CapabilityCode.GOVERNANCE_MANAGE,
        "update",
        unit_id=str(body.unit_id or ""),
    ):
        raise PermissionDenied
    form = GovernanceBodyForm(request.POST or None, instance=body)
    _limit_form_units(
        form,
        request.user,
        CapabilityCode.GOVERNANCE_MANAGE,
        action="update" if body else "create",
    )
    if request.method == "POST" and form.is_valid():
        unit = form.cleaned_data["unit"]
        if not has_action_capability(
            request.user,
            CapabilityCode.GOVERNANCE_MANAGE,
            "create" if body is None else "update",
            unit_id=str(unit.pk) if unit else "",
        ):
            raise PermissionDenied
        item = form.save(commit=False)
        item.full_clean(exclude=["members"])
        item.save()
        form.save_m2m()
        messages.success(request, gettext("Governing body saved."))
        return redirect("management:organization")
    return render(
        request,
        "management/form.html",
        {
            "form": form,
            "title": gettext_lazy("Governance body"),
            "cancel_url": reverse("management:organization"),
        },
    )


# The catalog is resolved in Python (definitions per objective), so it sorts in memory.
OBJECTIVE_SORT_KEYS = {
    "code": lambda item: item.code,
    "title": lambda item: getattr(item.display_definition, "title", "").casefold(),
    "target": lambda item: getattr(item.display_definition, "target_date", None) or date.max,
    "status": lambda item: item.status,
}


@navigation_read_required("planning-objectives")
def objective_list(request: HttpRequest) -> HttpResponse:
    items = objective_catalog(request.user)
    query = request.GET.get("q", "").strip()
    focus = request.GET.get("focus", "").strip()
    status = request.GET.get("status", "").strip()
    if focus not in {"", "current", "open", "attention"}:
        focus = ""
    if status not in {"", *ObjectiveStatus.values}:
        status = ""
    if query:
        normalized_query = query.casefold()
        items = [
            item
            for item in items
            if normalized_query
            in " ".join(
                [
                    item.code,
                    item.display_definition.title if item.display_definition else "",
                    item.unit.code if item.unit_id else gettext("Organizational"),
                ]
            ).casefold()
        ]

    def _filter_focus(items, focus):
        if focus in {"current", "open", "attention"}:
            items = [item for item in items if item.definition_state == "CURRENT"]
        if focus in {"open", "attention"}:
            items = [
                item
                for item in items
                if item.status not in {ObjectiveStatus.ACHIEVED, ObjectiveStatus.CANCELLED}
            ]
        if focus == "attention":
            items = [item for item in items if item.status == ObjectiveStatus.AT_RISK or item.is_overdue]
        return items

    items = filter_options(
        items, request.GET, "focus", focus, _filter_focus, allowed={"", "current", "open", "attention"}
    )

    def _filter_status(items, status):
        if status:
            items = [item for item in items if item.status == status]
        return items

    items = filter_options(
        items, request.GET, "status", status, _filter_status, allowed={"", *ObjectiveStatus.values}
    )
    sort = request.GET.get("sort", "")
    if sort_key := OBJECTIVE_SORT_KEYS.get(sort.removeprefix("-")):
        items = sorted(items, key=sort_key, reverse=sort.startswith("-"))
    page = _page(request, items)
    labels = {
        "current": gettext("objectives with current definition"),
        "open": gettext("open objectives with current definition"),
        "attention": gettext("objectives in attention with current definition"),
    }
    filters = list_filter_context(
        clear_url=reverse("management:objective-list"),
        total=page.paginator.count,
        filter_id="objective-filters",
        controls=[
            search_filter(
                "q",
                gettext("Search"),
                query,
                placeholder=gettext("Code, objective or unit"),
            ),
            choice_filter(
                "focus",
                gettext("Focus"),
                focus,
                [
                    ("current", gettext("Existing definition")),
                    ("open", gettext("Open with current definition")),
                    ("attention", gettext("In attention with current definition")),
                ],
                empty_label=gettext("Full history"),
            ),
            choice_filter(
                "status",
                gettext("Status"),
                status,
                ObjectiveStatus.choices,
                empty_label=gettext("All statuses"),
            ),
        ],
        active_labels=[
            gettext("search: “{value0}”").format(value0=f"{query}") if query else None,
            labels.get(focus),
            dict(ObjectiveStatus.choices).get(status),
        ],
    )
    return render(
        request,
        "management/objective_list.html",
        {
            "page": page,
            "query": query,
            "focus": focus,
            "status": status,
            **filters,
        },
    )


@login_required
def objective_detail(request: HttpRequest, pk) -> HttpResponse:
    visible_services = scope_queryset(Service.objects.all(), request.user)
    visible_processes = scope_queryset(ITProcess.objects.all(), request.user)
    visible_decisions = scope_queryset(GovernanceDecision.objects.all(), request.user)
    visible_indicators = scope_queryset(
        PerformanceIndicator.objects.select_related("unit_of_measure"), request.user
    )
    objective = objective_for_user(request.user, pk)
    if objective is None:
        raise Http404
    definition = objective.resolved_definition
    services = (
        [item for item in definition.services.all() if visible_services.filter(pk=item.pk).exists()]
        if definition
        else []
    )
    processes = (
        [item for item in definition.processes.all() if visible_processes.filter(pk=item.pk).exists()]
        if definition
        else []
    )
    decisions = visible_decisions.filter(objective=objective).select_related("unit", "owner")
    indicators = visible_indicators.filter(objective=objective)
    key_results = []
    alignments = []
    tactical_objectives = []
    next_action = None
    workflow_steps = [
        gettext("Define strategic objective"),
        gettext("Commit key results"),
        gettext("Monitor and deliver"),
    ]
    if definition:
        cycle = definition.plan_revision.plan.cycle
        scoped_cycles = planning_access.scoped_planning_cycles(request.user)
        can_open_cycle = scoped_cycles.filter(pk=cycle.pk).exists()
        can_open_monitoring_period = bool(
            objective.last_monitoring_period_id
            and scoped_cycles.filter(pk=objective.last_monitoring_period.plan_revision.plan.cycle_id).exists()
        )
        key_results = list(
            planning_access.visible_indicator_commitments(
                PlanningIndicatorCommitment.objects.filter(objective=definition).select_related(
                    "indicator", "plan_revision__plan"
                ),
                request.user,
            )
        )
        for item in key_results:
            item.ui_key_result = item.key_result(user=request.user)
        alignments = list(
            planning_workspace.visible(
                definition.institutional_alignments.select_related(
                    "institutional_objective_version__objective",
                    "institutional_objective_version__document_revision__document",
                ),
                request.user,
                cycle,
            )
        )
        tactical_qs = PlanningTacticalObjective.objects.filter(
            strategic_objective=definition,
            plan_revision__state="APPROVED",
            plan_revision__plan__cycle__in=planning_access.scoped_planning_cycles(request.user),
        ).select_related("plan_revision__plan__cycle", "owner")
        tactical_objectives = [
            item
            for item in tactical_qs
            if item.visibility != "RESTRICTED"
            or planning_access.can_view_cycle(request.user, item.plan_revision.plan.cycle, restricted=True)
        ]
        if objective.status in {ObjectiveStatus.ACHIEVED, ObjectiveStatus.CANCELLED}:
            next_action = {"action": gettext("Objective closed"), "responsible": "", "step": 4}
        elif not key_results:
            next_action = {
                "action": gettext("Commit measurable indicator targets (key results) in planning"),
                "responsible": person_label(definition.owner),
                "step": 2,
                "can_act": can_open_cycle,
                **(
                    {
                        "action_label": gettext("Open plan strategy"),
                        "action_url": reverse("management:planning-cycle-detail", args=[cycle.pk])
                        + f"?tab=plan&section=strategy&revision={definition.plan_revision_id}",
                    }
                    if can_open_cycle
                    else {}
                ),
            }
        elif objective.last_monitoring_period_id:
            next_action = {
                "action": gettext("Follow indicator progress and tactical delivery in monitoring"),
                "responsible": person_label(definition.owner),
                "step": 3,
                "can_act": can_open_monitoring_period,
                **(
                    {
                        "action_label": gettext("Open last monitoring period"),
                        "action_url": reverse(
                            "management:planning-monitoring-detail",
                            args=[objective.last_monitoring_period_id],
                        ),
                    }
                    if can_open_monitoring_period
                    else {}
                ),
            }
        else:
            next_action = {
                "action": gettext("Monitor committed key results across planning periods"),
                "responsible": person_label(definition.owner),
                "step": 3,
                "can_act": False,
            }
    return render(
        request,
        "management/objective_detail.html",
        {
            "objective": objective,
            "definition": definition,
            "services": services,
            "processes": processes,
            "decisions": decisions,
            "indicators": indicators,
            "key_results": key_results,
            "alignments": alignments,
            "tactical_objectives": tactical_objectives,
            "next_action": next_action,
            "workflow_steps": workflow_steps,
        },
    )


DECISION_SORT_FIELDS = {
    "reference": "reference",
    "date": "decided_on",
    "owner": ("owner__first_name", "owner__last_name", "owner__username"),
    "due": "due_date",
    "status": "status",
}


@navigation_read_required("decisions")
def decision_list(request: HttpRequest) -> HttpResponse:
    queryset = _scoped(
        GovernanceDecision.objects.select_related("unit", "owner", "decision_body", "objective"),
        request,
    )
    query = request.GET.get("q", "").strip()
    focus = request.GET.get("focus", "").strip()
    status = request.GET.get("status", "").strip()
    if focus not in {"", "open", "overdue"}:
        focus = ""
    if status not in {"", *DecisionStatus.values}:
        status = ""
    if query:
        queryset = queryset.filter(
            Q(reference__icontains=query)
            | Q(title__icontains=query)
            | Q(decision__icontains=query)
            | Q(decision_body__name__icontains=query)
            | Q(owner__first_name__icontains=query)
            | Q(owner__last_name__icontains=query)
            | Q(owner__username__icontains=query)
        )

    queryset = filter_field(
        queryset, request.GET, "status", "status", default=status, allowed={"", *DecisionStatus.values}
    )

    def _filter_focus(queryset, focus):
        if focus in {"open", "overdue"}:
            queryset = queryset.exclude(status__in=[DecisionStatus.IMPLEMENTED, DecisionStatus.CANCELLED])
            if focus == "overdue":
                queryset = queryset.filter(due_date__lt=timezone.localdate())
        return queryset

    queryset = filter_options(
        queryset, request.GET, "focus", focus, _filter_focus, allowed={"", "open", "overdue"}
    )
    queryset = apply_sort(queryset, request, DECISION_SORT_FIELDS)
    page = _page(request, queryset)
    for item in page:
        item.can_edit = _can_edit_decision(request.user, item)
    labels = {"open": gettext("open decisions"), "overdue": gettext("Overdue open decisions")}
    filters = list_filter_context(
        clear_url=reverse("management:decision-list"),
        total=page.paginator.count,
        filter_id="decision-filters",
        controls=[
            search_filter(
                "q",
                gettext("Search"),
                query,
                placeholder=gettext("Reference, decision, body or person responsible"),
            ),
            choice_filter(
                "focus",
                gettext("Focus"),
                focus,
                [("open", gettext("Open")), ("overdue", gettext("Overdue open decisions"))],
                empty_label=gettext("Full history"),
            ),
            choice_filter(
                "status",
                gettext("Status"),
                status,
                DecisionStatus.choices,
                empty_label=gettext("All statuses"),
            ),
        ],
        active_labels=[
            gettext("search: “{value0}”").format(value0=f"{query}") if query else None,
            labels.get(focus),
            dict(DecisionStatus.choices).get(status),
        ],
    )
    return render(
        request,
        "management/decision_list.html",
        {
            "page": page,
            "query": query,
            "focus": focus,
            "status": status,
            **filters,
        },
    )


@login_required
def decision_detail(request: HttpRequest, pk) -> HttpResponse:
    decision = get_object_or_404(
        _scoped(
            GovernanceDecision.objects.select_related("unit", "owner", "decision_body", "objective"),
            request,
        ),
        pk=pk,
    )
    from governance.services import planning_value
    from governance.services.planning_value import can_refer_decision
    from work.models import RecordComment

    can_edit = _can_edit_decision(request.user, decision)
    # Each object keeps its own state: implementing the decision does not satisfy its demand.
    related_demands = (
        planning_value.visible_demands(request.user).filter(source_decision=decision).order_by("-created_at")
    )
    return render(
        request,
        "management/decision_detail.html",
        {
            "decision": decision,
            "followup_comment": RecordComment.objects.filter(kind="decision", record_id=decision.pk)
            .select_related("author")
            .order_by("-created_at", "-pk")
            .first(),
            "can_edit": can_edit,
            "related_demands": related_demands,
            "can_propose_need": can_refer_decision(request.user, decision),
            "next_action": decision_next_action(decision, can_act=can_edit),
            "workflow_steps": DECISION_STEPS,
        },
    )


DECISION_CLOSED_STATUSES = {DecisionStatus.IMPLEMENTED, DecisionStatus.CANCELLED}


def _can_edit_decision(user, decision):
    return decision.status not in DECISION_CLOSED_STATUSES and has_action_capability(
        user, CapabilityCode.GOVERNANCE_MANAGE, "update", unit_id=str(decision.unit_id)
    )


@capabilities_required(*GOVERNANCE_WRITE_ROLES)
def decision_edit(request: HttpRequest, pk=None) -> HttpResponse:
    action = "update" if pk else "create"
    if not any(
        has_action_capability(request.user, capability, action) for capability in GOVERNANCE_WRITE_ROLES
    ):
        raise PermissionDenied
    decision = (
        get_object_or_404(authorized_queryset(GovernanceDecision.objects.all(), request.user), pk=pk)
        if pk
        else None
    )
    if decision:
        _check_action_unit(
            request.user,
            decision.unit_id,
            "update",
            *GOVERNANCE_WRITE_ROLES,
        )
        if decision.status in DECISION_CLOSED_STATUSES:
            raise PermissionDenied(gettext("Implemented or cancelled decisions are closed records."))
    form = GovernanceDecisionForm(request.POST or None, instance=decision)
    _limit_form_units(
        form,
        request.user,
        *GOVERNANCE_WRITE_ROLES,
        action="update" if decision else "create",
    )
    _limit_linked_choices(form, request, *GOVERNANCE_WRITE_ROLES)
    if request.method == "POST" and form.is_valid():
        _check_action_unit(
            request.user,
            form.cleaned_data["unit"].pk,
            action,
            *GOVERNANCE_WRITE_ROLES,
        )
        try:
            with transaction.atomic():
                if decision is not None:
                    from work.project_services import lock_graph

                    lock_graph()
                    locked = GovernanceDecision.objects.select_for_update().get(pk=decision.pk)
                    if locked.status in DECISION_CLOSED_STATUSES:
                        raise PermissionDenied(
                            gettext("Implemented or cancelled decisions are closed records.")
                        )
                item = form.save()
        except DjangoValidationError as exc:
            form.add_error(None, "; ".join(exc.messages))
        else:
            messages.success(request, gettext("It's a registered decision."))
            return redirect("management:decision-detail", pk=item.pk)
    return render(
        request,
        "management/form.html",
        {
            "form": form,
            "review_form_progress": True,
            "title": gettext_lazy("Governance decision"),
            "cancel_url": (
                reverse("management:decision-detail", args=[decision.pk])
                if decision
                else reverse("management:decision-list")
            ),
        },
    )


@capabilities_required(*GOVERNANCE_WRITE_ROLES, action="update")
@require_POST
def decision_implement(request: HttpRequest, pk) -> HttpResponse:
    decision = get_object_or_404(authorized_queryset(GovernanceDecision.objects.all(), request.user), pk=pk)
    _check_action_unit(request.user, decision.unit_id, "update", *GOVERNANCE_WRITE_ROLES)
    try:
        implement_decision(decision, request.user, evidence_url=request.POST.get("evidence_url", ""))
        messages.success(request, gettext("Decision marked as implemented."))
    except DjangoValidationError as exc:
        messages.error(request, _error_message(exc))
    return redirect("management:decision-detail", pk=decision.pk)


@capabilities_required(*GOVERNANCE_WRITE_ROLES, action="update")
@require_POST
def decision_cancel(request: HttpRequest, pk) -> HttpResponse:
    decision = get_object_or_404(authorized_queryset(GovernanceDecision.objects.all(), request.user), pk=pk)
    _check_action_unit(request.user, decision.unit_id, "update", *GOVERNANCE_WRITE_ROLES)
    try:
        cancel_decision(decision, request.user, reason=_posted_reason(request))
        messages.success(request, gettext("Decision cancelled."))
    except DjangoValidationError as exc:
        messages.error(request, _error_message(exc))
    return redirect("management:decision-detail", pk=decision.pk)
