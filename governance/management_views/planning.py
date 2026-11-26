from __future__ import annotations

from datetime import date, timedelta
from urllib.parse import urlencode
from uuid import UUID

from django import forms
from django.contrib import messages
from django.contrib.auth import get_user_model
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import (
    F,
    OuterRef,
    ProtectedError,
    Q,
    Subquery,
    Sum,
)
from django.forms import modelform_factory
from django.http import FileResponse, Http404, HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.html import format_html
from django.utils.http import content_disposition_header, url_has_allowed_host_and_scheme
from django.utils.text import format_lazy
from django.utils.translation import gettext, gettext_lazy, ngettext
from django.views.decorators.http import require_POST

from core.issues import Issue
from core.list_filters import choice_filter, filter_options, list_filter_context, search_filter
from core.localization import format_money, localized_date
from core.models import (
    AuditEvent,
    CapabilityCode,
    OrganizationUnit,
)
from core.navigation import navigation_read_required
from core.permissions import (
    action_capability_candidates,
    authorized_queryset,
    has_action_capability,
    scope_queryset,
)
from governance.forms import (
    ICTObjectiveAlignmentForm,
    ICTPlanRevisionForm,
    ICTStrategicObjectiveVersionForm,
    PlanningActionUpdateForm,
    PlanningCycleForm,
    PlanningDecisionForm,
    PlanningFoundationForm,
    PlanningGuidingDocumentForm,
    PlanningIndicatorMeasurementForm,
    PlanningLegacyPlanForm,
    PlanningNeedAlignmentForm,
    PlanningNeedCampaignForm,
    PlanningNeedForm,
    PlanningObjectiveUpdateForm,
    PlanningPersonnelUpdateForm,
    PlanningRecorderForm,
    PlanningRiskUpdateForm,
    PlanningSignedArtifactForm,
    PlanningTeamMemberForm,
    StyledModelForm,
)
from governance.management_views.common import (
    _error_message,
    _form_error_message,
    _page,
    _scoped,
    capabilities_required,
)
from governance.models import (
    Application,
    ConfigurationItem,
    Contract,
    GovernanceRisk,
    GuidingDocument,
    GuidingDocumentKind,
    GuidingDocumentRevision,
    GuidingDocumentRevisionState,
    ICTObjectiveAlignment,
    ICTPlan,
    ICTPlanKind,
    ICTPlanRevision,
    ICTPlanRevisionState,
    ICTStrategicObjective,
    ICTStrategicObjectiveVersion,
    IndicatorManagementLevel,
    IndicatorMeasurement,
    InstitutionalObjectiveVersion,
    ITProcess,
    MeasurementState,
    MonitoringCadence,
    PerformanceIndicator,
    PlanningAction,
    PlanningActionUpdate,
    PlanningAnnex,
    PlanningArtifact,
    PlanningArtifactKind,
    PlanningBudgetItem,
    PlanningCapabilityAssessment,
    PlanningCriticalSuccessFactor,
    PlanningCycle,
    PlanningDecision,
    PlanningFoundationRevision,
    PlanningFoundationSection,
    PlanningFoundationState,
    PlanningGoal,
    PlanningGuidingDocument,
    PlanningImprovementProposal,
    PlanningIndicatorCommitment,
    PlanningIndicatorMeasurement,
    PlanningManagementCommitment,
    PlanningMaturityAssessment,
    PlanningMilestone,
    PlanningMode,
    PlanningMonitoringPeriod,
    PlanningNeed,
    PlanningNeedAlignment,
    PlanningNeedCampaign,
    PlanningNeedCampaignState,
    PlanningNeedCategory,
    PlanningNeedDisposition,
    PlanningNeedState,
    PlanningObjectiveUpdate,
    PlanningOperationalObjective,
    PlanningPersonnelAction,
    PlanningPersonnelUpdate,
    PlanningPlanSection,
    PlanningPrinciple,
    PlanningPriorityCriterion,
    PlanningReferenceDocument,
    PlanningRisk,
    PlanningRiskUpdate,
    PlanningScope,
    PlanningStakeholder,
    PlanningStrategicTheme,
    PlanningSWOTItem,
    PlanningTacticalObjective,
    PlanningTeamMember,
    PlanningVisibility,
    Product,
    Service,
    ValueStream,
)
from governance.planning_value_models import PlanningResourceEnvelope, PlanningStrategicReference
from governance.services.objectives import objective_catalog
from governance.services.planning import (
    CYCLE_BODY_FIELDS,
    apply_cycle_edit,
    approved_measurements_for_commitments,
    cadence_months,
    carry_over_action_updates,
    clone_annual_cycle,
    close_need_campaign,
    configure_plan_organization,
    consolidate_need_campaign,
    create_next_tactical_plan,
    create_plan_revision,
    decide_inventory,
    decide_monitoring_period,
    decide_plan_revision,
    decide_work_plan,
    defer_needs_below_rank,
    discard_plan_revision,
    ensure_cycle_update_scope,
    ensure_monitor_contributor,
    ensure_need_alignment_editor,
    ensure_need_contributor,
    final_body_message,
    final_stage_recorder,
    initialize_cycle,
    lock_cycle_for_edit,
    measurement_window,
    need_contributor_units,
    next_revision_number,
    next_tactical_defaults,
    open_need_campaign,
    override_need_rank,
    plan_revision_defaults,
    plan_revision_source,
    register_legacy_plan,
    save_monitoring_lessons,
    score_need,
    set_need_disposition,
    set_planning_indicator_measurement,
    staffed_bodies_message,
    submit_inventory,
    submit_monitoring_period,
    submit_need,
    submit_plan_revision,
    submit_work_plan,
    sync_indicator_commitment,
    triage_need,
    unstaffed_cycle_bodies,
    upload_signed_artifact,
    withdraw_artifact,
    withdraw_plan_revision,
)
from governance.services.planning_access import (
    can_view_cycle,
    ensure_cycle_manager,
    ensure_need_campaign_collecting,
    scoped_planning_cycles,
    visible_indicator_measurements,
)


def _period_label(period):
    """mm/yyyy, or a range when the period spans several months."""
    start, end = f"{period.period_start:%m/%Y}", f"{period.period_end:%m/%Y}"
    return start if start == end else f"{start}–{end}"


def _planning_has_scope(
    user,
    cycle: PlanningCycle,
    capability: str,
    *,
    action: str | None = None,
) -> bool:
    action = action or {
        "manage": "update",
        "contribute": "create",
        "approve": "approve",
        "monitor": "read",
    }.get(capability.rsplit(".", 1)[-1], "read")
    if cycle.scope == PlanningScope.INSTITUTIONAL:
        return has_action_capability(user, capability, action, unit_id="")
    unit_ids = list(cycle.covered_units.values_list("pk", flat=True))
    return bool(unit_ids) and all(
        has_action_capability(user, capability, action, unit_id=str(unit_id)) for unit_id in unit_ids
    )


def _save_scoped_m2m(form, instance, *, creating: bool) -> None:
    if not creating:
        from governance.services.portfolio import preserve_hidden_portfolio_links

        querysets = {
            name: field.queryset
            for name, field in form.fields.items()
            if isinstance(field, forms.ModelMultipleChoiceField) and hasattr(instance, name)
        }
        preserve_hidden_portfolio_links(instance, form.cleaned_data, querysets)
    form.save_m2m()


def _monitoring_return_url(request, period):
    from governance.services.planning_workspace import monitoring_context

    context = monitoring_context(period, mine=request.GET.get("mine") == "1")
    return reverse("management:planning-monitoring-detail", args=[period.pk]) + "?" + urlencode(context)


def _planning_cycle_tab_url(request, cycle_pk, tab: str, revision=None, foundation=None, plan=None) -> str:
    from governance.services.planning_workspace import cycle_url

    if revision is None and request.GET.get("revision"):
        try:
            revision_pk = UUID(request.GET["revision"])
        except ValueError:
            raise Http404 from None
        revision = get_object_or_404(ICTPlanRevision, pk=revision_pk, plan__cycle_id=cycle_pk)
    if revision:
        plan = revision.plan
    elif plan is None and request.GET.get("plan"):
        try:
            plan_pk = UUID(request.GET["plan"])
        except ValueError:
            raise Http404 from None
        plan = get_object_or_404(ICTPlan, pk=plan_pk, cycle_id=cycle_pk)
    section = None
    if tab in {"strategy", "actions", "resources", "approvals"}:
        section, tab = tab, "plan"
    return cycle_url(
        cycle_pk,
        tab,
        revision=revision,
        section=section,
        foundation=foundation,
        plan=plan,
        filters=request.GET,
    )


@navigation_read_required("planning")
def planning_list(request: HttpRequest) -> HttpResponse:
    from core.unit_scope import active_unit_scope
    from governance.services.planning import planning_cycles_in_attention
    from governance.services.planning_workspace import cycle_url

    cycles = scoped_planning_cycles(request.user)
    # A discarded draft is history: the plan shows the revision it still stands on.
    latest = (
        ICTPlanRevision.objects.filter(plan_id=OuterRef("pk"))
        .exclude(state=ICTPlanRevisionState.DISCARDED)
        .order_by("-revision")
    )
    plans = ICTPlan.objects.annotate(
        display_state=Subquery(latest.values("state")[:1]),
        display_start=Subquery(latest.values("start_date")[:1]),
        display_end=Subquery(latest.values("end_date")[:1]),
        working_pk=Subquery(latest.values("pk")[:1]),
        working_number=Subquery(latest.values("revision")[:1]),
    )
    query = request.GET.get("q", "").strip()
    if query:
        cycles = cycles.filter(
            Q(code__icontains=query)
            | Q(title__icontains=query)
            | Q(plans__code__icontains=query)
            | Q(plans__title__icontains=query)
        )
    state = request.GET.get("state", "")

    def _filter_state(cycles, state):
        if state in ICTPlanRevisionState.values:
            # A plan answers for its version in force and for the one in preparation, as listed.
            cycles = cycles.filter(
                pk__in=plans.filter(Q(display_state=state) | Q(current_revision__state=state)).values(
                    "cycle_id"
                )
            )
        elif state == "UNAPPROVED":
            cycles = cycles.filter(plans__current_revision__isnull=True)
        else:
            state = ""
        return cycles

    cycles = filter_options(
        cycles,
        request.GET,
        "state",
        state,
        _filter_state,
        allowed=(*ICTPlanRevisionState.values, "UNAPPROVED"),
    )
    focus = request.GET.get("focus", "")
    if focus == "approved-plans":
        cycles = cycles.filter(plans__current_revision__isnull=False)
    elif focus == "attention-cycles":
        cycles = cycles.filter(pk__in=planning_cycles_in_attention(cycles).values("pk"))
    elif focus == "urgent-decisions":
        from governance.services.pdca import authorizations_to_deliberate

        cycles = cycles.filter(
            pk__in=[
                item.action.plan_revision.plan.cycle_id for item in authorizations_to_deliberate(request.user)
            ]
        )
    else:
        focus = ""
    year = request.GET.get("year", "")
    if year:
        try:
            year_number = int(year)
            if not 1 <= year_number <= 9999:
                raise ValueError
        except ValueError:
            raise Http404(gettext("Select a valid year.")) from None
        cycles = cycles.filter(
            pk__in=plans.filter(
                display_start__year__lte=year_number, display_end__year__gte=year_number
            ).values("cycle_id")
        )
    page = _page(request, cycles.distinct().order_by("-active", "-created_at", "code"))
    scope = active_unit_scope(request.user)
    rows = (
        plans.filter(cycle__in=list(page))
        .select_related("unit", "current_revision")
        .order_by("kind", "unit__name", "code")
    )
    if scope is not None and scope.unit_ids is not None:
        # Unit tactical plans follow the selected units; the cycle's strategy frames them all.
        rows = rows.exclude(Q(kind=ICTPlanKind.TACTICAL) & ~Q(unit_id__in=scope.unit_ids))
    by_cycle = {}
    for plan in rows:
        plan.display_state_label = (
            ICTPlanRevisionState(plan.display_state).label
            if plan.display_state
            else gettext("No revision yet")
        )
        by_cycle.setdefault(plan.cycle_id, []).append(plan)
    for cycle in page:
        cycle.workspace_url = cycle_url(cycle, filters=request.GET)
        cycle.plan_rows = by_cycle.get(cycle.pk, [])
        for plan in cycle.plan_rows:
            plan.workspace_url = cycle_url(cycle, plan=plan, filters=request.GET)
            if plan.current_revision_id:
                plan.current_url = cycle_url(
                    cycle, plan=plan, revision=plan.current_revision_id, filters=request.GET
                )
                if plan.working_pk != plan.current_revision_id:
                    plan.working_url = cycle_url(
                        cycle, plan=plan, revision=plan.working_pk, filters=request.GET
                    )
    focus_labels = {
        "approved-plans": gettext("cycles with an approved plan"),
        "attention-cycles": gettext("cycles needing attention"),
        "urgent-decisions": gettext("cycles with urgent starts to deliberate"),
    }
    state_choices = [
        *(c for c in ICTPlanRevisionState.choices if c[0] != ICTPlanRevisionState.DISCARDED),
        ("UNAPPROVED", gettext("No approved revision")),
    ]
    return render(
        request,
        "management/planning_list.html",
        {
            "cycles": page,
            "page": page,
            **list_filter_context(
                clear_url=reverse("management:planning-list"),
                total=page.paginator.count,
                filter_id="planning-filters",
                hidden={"focus": focus},
                controls=[
                    search_filter("q", gettext("Code or title"), query),
                    {**search_filter("year", gettext("Year"), year, wide=False), "type": "number"},
                    choice_filter(
                        "state", gettext("Status in force or in preparation"), state, state_choices
                    ),
                ],
                active_labels=[
                    gettext("search: “{value0}”").format(value0=query) if query else None,
                    year,
                    dict(state_choices).get(state),
                    focus_labels.get(focus),
                ],
            ),
            "can_create": _can_create_cycle(request.user),
            "has_filters": bool(query or state or year or focus),
        },
    )


def _planning_focused_detail(request, plan_pk, kinds):
    plan = get_object_or_404(
        ICTPlan.objects.select_related("cycle").filter(
            cycle__in=scoped_planning_cycles(request.user), kind__in=kinds
        ),
        pk=plan_pk,
    )
    request.planning_plan = plan
    return planning_cycle_detail(request, plan.cycle_id)


@login_required
def planning_strategy_detail(request, plan_pk):
    return _planning_focused_detail(request, plan_pk, ["STRATEGIC", "CONSOLIDATED"])


@login_required
def planning_tactical_detail(request, plan_pk):
    return _planning_focused_detail(request, plan_pk, ["TACTICAL", "CONSOLIDATED"])


def _can_create_cycle(user) -> bool:
    # As initialize_cycle(): a creator also runs the cycle, so creating takes create and update.
    return all(
        has_action_capability(user, CapabilityCode.PLANNING_MANAGE, action) for action in ("create", "update")
    )


@capabilities_required(CapabilityCode.PLANNING_MANAGE)
def planning_cycle_edit(request: HttpRequest, pk=None) -> HttpResponse:
    from governance.services.planning_workspace import cycle_url, planning_form_return_url

    cycle = get_object_or_404(PlanningCycle, pk=pk) if pk else None
    if cycle:
        ensure_cycle_manager(request.user, cycle, action="update")
    elif not _can_create_cycle(request.user):
        raise PermissionDenied
    return_url = planning_form_return_url(request, cycle=cycle)
    # Opened from a page that asked to change a body: save returns there.
    next_url = request.GET.get("next", "")
    if (
        cycle
        and next_url.startswith("/")
        and url_has_allowed_host_and_scheme(next_url, {request.get_host()}, require_https=request.is_secure())
    ):
        return_url = next_url
    previous_mode = cycle.mode if cycle else None
    form = PlanningCycleForm(request.POST or None, instance=cycle, user=request.user)
    refused_bodies = ""
    if request.method == "POST" and form.is_valid():
        try:
            with transaction.atomic():
                if cycle is not None:
                    locked_cycle = lock_cycle_for_edit(cycle.pk)
                    ensure_cycle_update_scope(
                        request.user,
                        locked_cycle,
                        requested_scope=form.cleaned_data["scope"],
                        requested_units=form.cleaned_data["covered_units"],
                        requested_owner=form.cleaned_data["owner"],
                    )
                item = form.save(commit=False)
                if cycle is not None:
                    configured = configure_plan_organization(
                        locked_cycle,
                        request.user,
                        form.cleaned_data.get("plan_organization") or locked_cycle.mode,
                    )
                    item.mode = configured.mode
                if item._state.adding:
                    item.created_by = request.user
                item.save()
                form.save_m2m()
                # A body in which no one can record its decision is a dead end found only at its gate.
                unstaffed = unstaffed_cycle_bodies(
                    item, [name for name in CYCLE_BODY_FIELDS if cycle is None or name in form.changed_data]
                )
                if unstaffed:
                    # The reason and the bodies that would do, once for every refused field (R4-PLAN-01).
                    refused_bodies = staffed_bodies_message(item, form.fields["final_body"].queryset)
                    raise ValidationError(unstaffed)
                if cycle is None:
                    initialize_cycle(item, request.user)
                else:
                    apply_cycle_edit(item, locked_cycle)
            messages.success(request, gettext("Planning cycle saved."))
            if cycle is None or (
                item.mode != previous_mode and (request.GET.get("plan") or request.GET.get("revision"))
            ):
                origin = request.planning_form_plan
                kind = "TACTICAL" if origin and origin.kind == ICTPlanKind.TACTICAL else "STRATEGIC"
                plans = item.plans.order_by("code")
                # Organization-wide cycles start without tactical plans; fall back to the strategy.
                plan = (
                    plans.filter(kind=kind).first() or plans.get(kind="STRATEGIC")
                    if item.mode == PlanningMode.SEPARATE
                    else plans.get(kind="CONSOLIDATED")
                )
                return_url = cycle_url(item, plan=plan, filters=request.GET)
            return redirect(return_url)
        except ValidationError as exc:
            fields = set(getattr(exc, "error_dict", {}))
            form.add_error(None, exc if fields and fields <= set(form.fields) else _error_message(exc))
            if refused_bodies:
                form.add_error(None, refused_bodies)
    return render(
        request,
        "management/form.html",
        {
            "form": form,
            "title": gettext("New planning cycle") if cycle is None else gettext("Cycle settings"),
            "preflight": [
                gettext(
                    "Coordinator: appoint eligible members to the preparation, inventory, appraisal and approval bodies; internal decisions require independence from the submitter."
                ),
                gettext(
                    "Approve the organizational objectives and guiding documents, then the preparation and inventory. The plan must explain how it addresses accepted needs."
                ),
                gettext(
                    "Before submission, review all pending items in the overview: tactical detail, resources, responsibilities, deliberations and execution dates. Strategic approval alone does not authorize tactical execution."
                ),
            ],
            "cancel_url": return_url,
            "navigation_cycle": cycle,
        },
    )


@login_required
def planning_cycle_detail(request: HttpRequest, pk) -> HttpResponse:
    from governance.services.planning_workspace import workspace

    cycle = get_object_or_404(scoped_planning_cycles(request.user), pk=pk)
    return render(request, "management/planning_cycle_detail.html", workspace(request, cycle))


@capabilities_required(CapabilityCode.PLANNING_MANAGE)
def planning_team_member_edit(request: HttpRequest, cycle_pk, pk=None) -> HttpResponse:
    cycle = get_object_or_404(PlanningCycle, pk=cycle_pk)
    ensure_cycle_manager(request.user, cycle, action="update" if pk else "create")
    # A new member knows its cycle before validation: clean() checks the unit against the cycle coverage.
    member = (
        get_object_or_404(PlanningTeamMember, pk=pk, cycle=cycle) if pk else PlanningTeamMember(cycle=cycle)
    )
    unit_queryset = (
        cycle.covered_units.filter(active=True)
        if cycle.scope != PlanningScope.INSTITUTIONAL
        else OrganizationUnit.objects.filter(active=True)
    )
    form = PlanningTeamMemberForm(
        request.POST or None,
        instance=member,
        user_queryset=get_user_model().objects.filter(is_active=True, is_superuser=False),
        unit_queryset=unit_queryset,
    )
    if request.method == "POST" and form.is_valid():
        item = form.save(commit=False)
        item.cycle = cycle
        try:
            item.save()
        except ValidationError as exc:
            form.add_error(None, _error_message(exc))
        else:
            messages.success(request, gettext("Participation in the saved planning team."))
            return redirect(_planning_cycle_tab_url(request, cycle.pk, "preparation"))
    return render(
        request,
        "management/form.html",
        {
            "form": form,
            "title": gettext_lazy("Member of the planning team"),
            "cancel_url": _planning_cycle_tab_url(request, cycle.pk, "preparation"),
            "navigation_cycle": cycle,
        },
    )


@capabilities_required(CapabilityCode.PLANNING_MANAGE)
def planning_foundation_edit(request: HttpRequest, cycle_pk, pk=None) -> HttpResponse:
    cycle = get_object_or_404(PlanningCycle, pk=cycle_pk)
    ensure_cycle_manager(request.user, cycle, action="update" if pk else "create")
    foundation = get_object_or_404(PlanningFoundationRevision, pk=pk, cycle=cycle) if pk else None
    if (
        foundation is None
        and cycle.foundation_revisions.exclude(state=PlanningFoundationState.READY).exists()
    ):
        raise PermissionDenied(gettext("The cycle already has a basis in elaboration."))
    diagnosis = request.GET.get("phase") == "diagnosis"
    destination = "needs" if diagnosis else "preparation"
    form = PlanningFoundationForm(
        request.POST or None, instance=foundation or PlanningFoundationRevision(cycle=cycle)
    )
    fields = (
        PlanningFoundationRevision.DIAGNOSIS_FIELDS
        if diagnosis
        else PlanningFoundationRevision.PREPARATION_FIELDS
    )
    for name in list(form.fields):
        if name not in fields and name != "semver":
            form.fields.pop(name)
    if foundation:
        allowed = (
            {"DIAGNOSIS_DRAFT", "INVENTORY_RETURNED"}
            if diagnosis
            else {"PREPARATION_DRAFT", "PREPARATION_RETURNED"}
        )
        if foundation.state not in allowed:
            raise PermissionDenied(gettext("This stage is not editable."))
    if request.method == "POST" and form.is_valid():
        try:
            with transaction.atomic():
                item = form.save(commit=False)
                if foundation is None:
                    item.cycle = cycle
                    item.revision = next_revision_number(cycle.foundation_revisions)
                    item.predecessor = cycle.current_foundation
                    item.created_by = request.user
                item.save()
            messages.success(request, gettext("Common base of saved planning."))
            return redirect(_planning_cycle_tab_url(request, cycle.pk, destination, foundation=foundation))
        except ValidationError as exc:
            form.add_error(None, _error_message(exc))
    return render(
        request,
        "management/form.html",
        {
            "form": form,
            "title": gettext("Diagnosis") if diagnosis else gettext("Preparation"),
            "cancel_url": _planning_cycle_tab_url(request, cycle.pk, destination, foundation=foundation),
            "navigation_cycle": cycle,
        },
    )


@capabilities_required(CapabilityCode.PLANNING_MANAGE)
def planning_campaign_edit(request: HttpRequest, foundation_pk) -> HttpResponse:
    foundation = get_object_or_404(
        PlanningFoundationRevision.objects.select_related("cycle"), pk=foundation_pk
    )
    campaign = getattr(foundation, "need_campaign", None)
    ensure_cycle_manager(
        request.user,
        foundation.cycle,
        action="update" if campaign else "create",
    )
    if campaign and campaign.state != PlanningNeedCampaignState.DRAFT:
        raise PermissionDenied(gettext("Only the draft campaign can be edited."))
    form = PlanningNeedCampaignForm(request.POST or None, instance=campaign)
    if request.method == "POST" and form.is_valid():
        item = form.save(commit=False)
        item.foundation = foundation
        if campaign is None:
            item.created_by = request.user
        try:
            item.save()
        except ValidationError as exc:
            form.add_error(None, _error_message(exc))
        else:
            messages.success(request, gettext("Need campaign saved."))
            return redirect(_planning_cycle_tab_url(request, foundation.cycle_id, "needs"))
    return render(
        request,
        "management/form.html",
        {
            "form": form,
            "title": gettext_lazy("Needs campaign"),
            "cancel_url": _planning_cycle_tab_url(request, foundation.cycle_id, "needs"),
            "navigation_cycle": foundation.cycle,
        },
    )


_PLANNING_CONTENT = {
    "resource-envelope": (
        PlanningResourceEnvelope,
        "plan_revision",
        gettext_lazy("Budget and capacity limits"),
    ),
    "strategic-reference": (
        PlanningStrategicReference,
        "plan_revision",
        gettext_lazy("Strategic instrument alignment"),
    ),
    "improvement-proposal": (
        PlanningImprovementProposal,
        "plan_revision",
        gettext_lazy("Proposal for an improvement"),
    ),
    "annex": (PlanningAnnex, "plan_revision", gettext_lazy("Thematic annex")),
    "commitment": (PlanningManagementCommitment, "plan_revision", gettext_lazy("Management commitment")),
    "guiding-document": (
        PlanningGuidingDocument,
        "foundation",
        gettext_lazy("Organizational guiding document"),
    ),
    "reference": (PlanningReferenceDocument, "foundation", gettext_lazy("Reference document")),
    "principle": (PlanningPrinciple, "foundation", gettext_lazy("Principle or guideline")),
    "stakeholder": (PlanningStakeholder, "foundation", gettext_lazy("Stakeholder")),
    "maturity": (PlanningMaturityAssessment, "foundation", gettext_lazy("Maturity assessment")),
    "capability": (PlanningCapabilityAssessment, "foundation", gettext_lazy("Technology capability")),
    "swot": (PlanningSWOTItem, "foundation", gettext_lazy("SWOT analysis item")),
    "foundation-section": (
        PlanningFoundationSection,
        "foundation",
        gettext_lazy("narration section of the base"),
    ),
    "criterion": (PlanningPriorityCriterion, "foundation", gettext_lazy("Prioritization criteria")),
    "theme": (PlanningStrategicTheme, "plan_revision", gettext_lazy("Strategic theme")),
    "objective": (
        ICTStrategicObjectiveVersion,
        "plan_revision",
        gettext_lazy("Strategic IT objective"),
    ),
    "indicator": (
        PlanningIndicatorCommitment,
        "plan_revision",
        gettext_lazy("Indicator commitment"),
    ),
    "disposition": (PlanningNeedDisposition, "plan_revision", gettext_lazy("Destination of need")),
    "tactical-objective": (PlanningTacticalObjective, "plan_revision", gettext_lazy("Tactical objective")),
    "operational-objective": (
        PlanningOperationalObjective,
        "plan_revision",
        gettext_lazy("Operational objective"),
    ),
    "goal": (PlanningGoal, "plan_revision", gettext_lazy("Plan goal")),
    "action": (PlanningAction, "plan_revision", gettext_lazy("Plan action")),
    "milestone": (PlanningMilestone, "plan_revision", gettext_lazy("Action milestone")),
    "personnel": (PlanningPersonnelAction, "plan_revision", gettext_lazy("Staff action")),
    "budget": (PlanningBudgetItem, "plan_revision", gettext_lazy("Budget item")),
    "critical-factor": (
        PlanningCriticalSuccessFactor,
        "plan_revision",
        gettext_lazy("Critical success factor"),
    ),
    "risk": (PlanningRisk, "plan_revision", gettext_lazy("Risk of the plan")),
    "plan-section": (PlanningPlanSection, "plan_revision", gettext_lazy("The narrative section of the plan")),
}


_PLANNING_CONTENT_TABS = {
    "resource-envelope": "resources",
    "strategic-reference": "strategy",
    "improvement-proposal": "actions",
    "annex": "actions",
    "commitment": "actions",
    "guiding-document": "preparation",
    "reference": "preparation",
    "principle": "preparation",
    "stakeholder": "preparation",
    "maturity": "needs",
    "capability": "needs",
    "swot": "needs",
    "foundation-section": "preparation",
    "criterion": "needs",
    "theme": "strategy",
    "objective": "strategy",
    "indicator": "strategy",
    "plan-section": "strategy",
    "disposition": "actions",
    "tactical-objective": "actions",
    "operational-objective": "actions",
    "goal": "actions",
    "action": "actions",
    "milestone": "actions",
    "personnel": "resources",
    "budget": "resources",
    "critical-factor": "resources",
    "risk": "resources",
}


def _limit_planning_content_form(form, parent, parent_field: str, request) -> None:
    if parent_field == "foundation":
        if "document_revision" in form.fields:
            from governance.management_views.documents import _scoped_guiding_document_records

            today = timezone.localdate()
            documents = _scoped_guiding_document_records(
                GuidingDocument.objects.filter(
                    kind=GuidingDocumentKind.INSTITUTIONAL_PLAN,
                    current_revision__state=GuidingDocumentRevisionState.APPROVED,
                    current_revision__effective_from__isnull=False,
                ).filter(
                    Q(current_revision__effective_to__isnull=True)
                    | Q(current_revision__effective_to__gte=today)
                ),
                request.user,
            )
            if parent.cycle.scope == PlanningScope.SELECTED_UNITS:
                documents = documents.filter(
                    Q(unit__isnull=True) | Q(unit__in=parent.cycle.covered_units.all())
                )
            current_ids = documents.values("current_revision_id")
            form.fields["document_revision"].queryset = (
                GuidingDocumentRevision.objects.filter(pk__in=current_ids)
                .select_related("document")
                .order_by("document__code")
            )
        if "template_section" in form.fields:
            form.fields["template_section"].queryset = parent.cycle.template.optional_sections.filter(
                active=True,
                phase="DIAGNOSIS" if request.GET.get("phase") == "diagnosis" else "PREPARATION",
                applies_to__isnull=True,
            )
        if "compliance_program" in form.fields:
            from compliance.permissions import scoped_programs

            form.fields["compliance_program"].queryset = scoped_programs(request.user)
        if "value_streams" in form.fields:
            from governance.services.planning_value import visible as value_visible

            form.fields["value_streams"].queryset = value_visible(request.user, ValueStream)
        if "governance_risks" in form.fields:
            form.fields["governance_risks"].queryset = _scoped(GovernanceRisk.objects.all(), request)
        _limit_catalog_links(form, request)
        return
    from governance.pdca_views import limit_commitment_form

    limit_commitment_form(form, parent, request.user)
    if isinstance(form.instance, PlanningBudgetItem):
        form.fields["category"].label = gettext_lazy("Budget line detail")
        form.fields["category"].help_text = gettext_lazy(
            "Free description of the line; classify it economically through the expense nature."
        )
        if "appropriation" in form.fields:
            from core.module_access import current_availability

            if parent.plan.kind == ICTPlanKind.STRATEGIC or not current_availability().enabled("finance"):
                # Tactical items claim the credit; strategic limits only authorize them.
                del form.fields["appropriation"]
            else:
                from governance.services.finance import appropriations_for

                appropriations = appropriations_for(request.user).filter(
                    fiscal_year__range=(parent.start_date.year, parent.end_date.year)
                )
                if form.instance.appropriation_id:
                    appropriations = appropriations | type(form.instance.appropriation).objects.filter(
                        pk=form.instance.appropriation_id
                    )
                form.fields["appropriation"].queryset = appropriations.distinct().order_by(
                    "-fiscal_year", "code"
                )
    if "unit" in form.fields and isinstance(
        form.instance, (PlanningResourceEnvelope, PlanningPersonnelAction)
    ):
        units = OrganizationUnit.objects.filter(active=True)
        if parent.plan.cycle.scope != PlanningScope.INSTITUTIONAL:
            units = units.filter(pk__in=parent.plan.cycle.covered_units.values("pk"))
        form.fields["unit"].queryset = units
    if isinstance(form.instance, PlanningStrategicReference):
        from governance.management_views.documents import _scoped_guiding_document_records

        documents = _scoped_guiding_document_records(GuidingDocument.objects.all(), request.user)
        if parent.plan.kind == ICTPlanKind.TACTICAL and parent.plan.unit_id:
            documents = documents.filter(Q(unit__isnull=True) | Q(unit_id=parent.plan.unit_id))
        elif parent.plan.cycle.scope == PlanningScope.SELECTED_UNITS:
            documents = documents.filter(
                Q(unit__isnull=True) | Q(unit__in=parent.plan.cycle.covered_units.all())
            )
        revisions = GuidingDocumentRevision.objects.filter(
            state="APPROVED",
            document__in=documents,
        )
        if form.instance.document_revision_id:
            revisions = revisions | GuidingDocumentRevision.objects.filter(
                pk=form.instance.document_revision_id,
                document__in=documents,
            )
        form.fields["document_revision"].queryset = revisions.distinct()
    if "execution_unit" in form.fields:
        units = OrganizationUnit.objects.filter(active=True)
        if parent.plan.cycle.scope != PlanningScope.INSTITUTIONAL:
            units = units.filter(pk__in=parent.plan.cycle.covered_units.values("pk"))
        form.fields["execution_unit"].queryset = units
        form.fields["execution_unit"].required = True
        if not form.is_bound and not form.initial.get("execution_unit") and units.count() == 1:
            form.initial["execution_unit"] = units.first().pk
    strategic_revision = parent.strategic_plan_revision or parent
    if "strategic_action" in form.fields:
        form.fields["strategic_action"].queryset = (
            PlanningAction.objects.filter(plan_revision=parent.strategic_plan_revision)
            if parent.strategic_plan_revision_id
            else PlanningAction.objects.none()
        )
    needs = PlanningNeed.objects.filter(
        campaign__foundation=parent.foundation,
        state=PlanningNeedState.ACCEPTED,
    )
    if isinstance(form.instance, PlanningPersonnelAction):
        needs = needs.filter(category=PlanningNeedCategory.PERSONNEL)
    capabilities = PlanningCapabilityAssessment.objects.filter(foundation=parent.foundation)
    if not can_view_cycle(request.user, parent.plan.cycle, restricted=True):
        needs = needs.exclude(visibility=PlanningVisibility.RESTRICTED)
        capabilities = capabilities.exclude(visibility=PlanningVisibility.RESTRICTED)
    querysets = {
        "theme": PlanningStrategicTheme.objects.filter(plan_revision=parent),
        "objective": ICTStrategicObjectiveVersion.objects.filter(
            plan_revision=strategic_revision if isinstance(form.instance, PlanningAction) else parent
        ),
        "strategic_objective": ICTStrategicObjectiveVersion.objects.filter(
            plan_revision=strategic_revision
            if isinstance(form.instance, PlanningTacticalObjective)
            else parent
        ),
        "tactical_objective": PlanningTacticalObjective.objects.filter(plan_revision=parent),
        "operational_objective": PlanningOperationalObjective.objects.filter(plan_revision=parent),
        "goal": PlanningGoal.objects.filter(plan_revision=parent),
        "action": PlanningAction.objects.filter(plan_revision=parent),
        "capability": capabilities,
        "need": needs,
        "needs": needs,
        "indicator_commitments": PlanningIndicatorCommitment.objects.filter(plan_revision=parent),
        "template_section": parent.plan.cycle.template.optional_sections.filter(
            active=True, phase__in=["STRATEGY", "PLANNING"]
        ).filter(Q(applies_to=parent.plan.kind) | Q(applies_to__isnull=True)),
    }
    for field, queryset in querysets.items():
        if field in form.fields:
            form.fields[field].queryset = queryset
    if isinstance(form.instance, (PlanningTacticalObjective, PlanningOperationalObjective)):
        from work.ppm_services import visible as ppm_visible

        for field in ("programs", "program"):
            if field in form.fields:
                form.fields[field].queryset = ppm_visible(request.user, "program")
    if isinstance(form.instance, PlanningAction):
        querysets["goal"] = PlanningGoal.objects.filter(plan_revision__in=[parent, strategic_revision])
        if "goal" in form.fields:
            form.fields["goal"].queryset = querysets["goal"]
    if not can_view_cycle(request.user, parent.plan.cycle, restricted=True):
        for field in ("objective", "tactical_objective", "operational_objective", "goal", "strategic_action"):
            if field in form.fields:
                form.fields[field].queryset = form.fields[field].queryset.exclude(visibility="RESTRICTED")
    _fit_hierarchy_fields(form, parent.plan.kind)
    if hasattr(form, "configure_alignment"):
        form.configure_alignment()
    if "linked_risk" in form.fields:
        form.fields["linked_risk"].queryset = _scoped(GovernanceRisk.objects.all(), request)
    if "governance_risks" in form.fields:
        form.fields["governance_risks"].queryset = _scoped(GovernanceRisk.objects.all(), request)
    if "indicator" in form.fields:
        current_indicator_id = getattr(form.instance, "indicator_id", None)
        # An indicator measured at the plan's cadence or a multiple of it (an annual index in a
        # quarterly plan) is due only in some periods; the model enforces the same rule.
        cadence = cadence_months(parent.plan.cycle.monitoring_cadence)
        indicators = authorized_queryset(
            PerformanceIndicator.objects.filter(
                periodicity__in=[
                    value for value in MonitoringCadence.values if cadence_months(value) % cadence == 0
                ],
            ).filter(Q(active=True) | Q(pk=current_indicator_id)),
            request.user,
        )
        if parent.plan.kind == ICTPlanKind.STRATEGIC:
            indicators = indicators.filter(management_level=IndicatorManagementLevel.STRATEGIC)
        elif parent.plan.kind == ICTPlanKind.TACTICAL:
            indicators = indicators.filter(
                management_level__in=[
                    IndicatorManagementLevel.TACTICAL,
                    IndicatorManagementLevel.OPERATIONAL,
                ]
            )
        if parent.plan.cycle.scope != PlanningScope.INSTITUTIONAL:
            indicators = indicators.filter(
                Q(unit__isnull=True) | Q(unit__in=parent.plan.cycle.covered_units.all())
            )
        form.fields["indicator"].queryset = indicators.select_related("unit", "unit_of_measure")
        if not indicators.exists():
            unit = parent.plan.unit
            query = {"unit": unit.pk} if unit else {}
            if parent.plan.kind == ICTPlanKind.TACTICAL:
                query["management_level"] = IndicatorManagementLevel.TACTICAL
            elif parent.plan.kind == ICTPlanKind.STRATEGIC:
                query["management_level"] = IndicatorManagementLevel.STRATEGIC
            form.fields["indicator"].help_text = _empty_choice_help(
                gettext(
                    "No catalog indicator fits this plan: it offers active indicators of the plan's management "
                    "level and of the cycle's units, measured at its monitoring cadence or a multiple of it."
                ),
                f"{reverse('management:indicator-create')}?{urlencode(query)}",
                gettext("Create a tactical indicator for %(unit)s") % {"unit": unit.name}
                if unit and parent.plan.kind == ICTPlanKind.TACTICAL
                else gettext("New indicator"),
            )
    if (
        isinstance(form.instance, (PlanningGoal, PlanningIndicatorCommitment))
        and parent.plan.kind == ICTPlanKind.TACTICAL
    ):
        for name, explanation, label in (
            (
                "tactical_objective",
                gettext("Only tactical objectives of this revision are offered, and it has none yet."),
                gettext("Add tactical objective"),
            ),
            (
                "operational_objective",
                gettext("Only operational objectives of this revision are offered, and it has none yet."),
                gettext("Add operational objective"),
            ),
        ):
            if name in form.fields and not form.fields[name].queryset.exists():
                form.fields[name].help_text = _empty_choice_help(
                    explanation,
                    reverse("management:planning-content-create", args=[name.replace("_", "-"), parent.pk]),
                    label,
                )
    _limit_catalog_links(form, request)


def _empty_choice_help(explanation, url, label):
    """Help for a picker the plan filtered to nothing: why, and where to create what it lacks."""
    return format_html('{} <a href="{}">{}</a>', explanation, url, label)


def _fit_hierarchy_fields(form, plan_kind: str) -> None:
    """Offer only the objective levels a plan kind holds: strategic in the IT strategic plan, tactical and
    operational in the IT tactical plan, every level in the consolidated plan."""
    instance, fields = form.instance, form.fields
    if isinstance(instance, (PlanningGoal, PlanningIndicatorCommitment)):
        strategic = "strategic_objective" if isinstance(instance, PlanningGoal) else "objective"
        if plan_kind == "STRATEGIC":
            for name in ("tactical_objective", "operational_objective"):
                fields.pop(name, None)
            if strategic in fields:
                fields[strategic].required = True
        elif plan_kind == "TACTICAL":
            # Ambition (committed/aspirational) is OKR semantics: only strategic key results carry it.
            for name in (strategic, "ambition"):
                fields.pop(name, None)
    elif isinstance(instance, PlanningAction):
        if plan_kind == "STRATEGIC":
            for name in ("tactical_objective", "operational_objective", "strategic_action"):
                fields.pop(name, None)
        if plan_kind == "CONSOLIDATED":
            fields.pop("strategic_action", None)
        for name in ("objective", "tactical_objective", "operational_objective", "goal"):
            if name in fields:
                fields[name].required = False


def _limit_catalog_links(form, request) -> None:
    for field, model in (
        ("services", Service),
        ("products", Product),
        ("applications", Application),
        ("configuration_items", ConfigurationItem),
        ("processes", ITProcess),
        ("contracts", Contract),
    ):
        if field in form.fields:
            form.fields[field].queryset = _scoped(model.objects.all(), request)


def _prefill_visible(form, request, names) -> None:
    """Preselect querystring choices (a coverage path's subject) only when the user may pick them."""
    for name in names:
        value = request.GET.get(name)
        if not value or name not in form.fields:
            continue
        try:
            visible = form.fields[name].queryset.filter(pk=value).exists()
        except ValidationError:
            visible = False
        if visible:
            form.initial[name] = [value] if name == "governance_risks" else value


def _start_from_corporate_risk(form, item) -> None:
    """Fill a new plan risk from its corporate risk and flag actions that cannot run today."""
    if item is None and not form.is_bound and form.initial.get("linked_risk"):
        source = GovernanceRisk.objects.get(pk=form.initial["linked_risk"])
        # Only fields that mean the same on both records; querystring choices are kept.
        values = {
            "title": source.title,
            "description": source.description,
            "probability": source.probability,
            "impact": source.impact,
            "response": source.response,
            "treatment": source.treatment_plan,
            "due_date": source.due_date,
        }
        if form.fields["owner"].queryset.filter(pk=source.owner_id).exists():
            values["owner"] = source.owner_id
        for name, value in values.items():
            if value not in (None, ""):
                form.initial.setdefault(name, value)
    if form["linked_risk"].value():
        today = timezone.localdate()

        def label(action):
            if action.planned_start <= today <= action.planned_end:
                return str(action)
            return gettext("%(action)s (outside its execution window today: %(start)s–%(end)s)") % {
                "action": action,
                "start": localized_date(action.planned_start),
                "end": localized_date(action.planned_end),
            }

        form.fields["action"].label_from_instance = label


def _cover_risk(form, request, revision, item) -> str:
    """In a risk's planning journey, ask up front for what coverage and submission require of the action."""
    from governance.services.planning import resource_limits_apply

    journey = getattr(request, "grc_journey", None)
    code = journey["code"] if journey else None
    if not code and item is None and request.GET.get("governance_risks"):
        try:
            risk = form.fields["governance_risks"].queryset.filter(pk=request.GET["governance_risks"]).first()
        except ValidationError:
            risk = None
        code = risk.code if risk else None
    if not code:
        return ""
    names = ["execution_scope", "monitoring_method"]
    if revision.plan.kind != ICTPlanKind.STRATEGIC:
        names.append("handover_requirements")
    if resource_limits_apply(revision):
        names.append("estimated_person_days")
    for name in names:
        form.fields[name].required = True
    form.order_fields(["code", "title", "alignment_level", "alignment_objective", "goal", *names])
    return gettext(
        "To cover risk %(code)s, fill in the items marked required; then submit revision %(n)s for deliberation."
    ) % {"code": code, "n": revision.revision}


def _explain_empty_solutions(form, user, revision) -> None:
    """An action needs a chosen solution: say where one comes from when the revision has none (R3-PLAN-04)."""
    from governance.services.planning_workspace import cycle_url, derivable_solutions

    solutions_url = cycle_url(revision.plan.cycle, "plan", revision=revision, section="solutions")
    field = form.fields["solution"]
    explanation = (
        _empty_choice_help(
            gettext(
                "This revision has no solution yet: detail here one the strategic plan chose, "
                "or create one from the accepted needs."
            ),
            solutions_url,
            gettext("Solutions and goals"),
        )
        if derivable_solutions(user, revision)
        else _empty_choice_help(
            gettext(
                "This revision has no solution yet: create one from the accepted needs and choose its "
                "alternative, then link the action to it."
            ),
            reverse("management:planning-value-create", args=["solutions"]) + f"?revision={revision.pk}",
            gettext("New solution"),
        )
    )
    # Beside, not instead of, the "Required to submit the plan." mark.
    field.help_text = format_html("{} {}", field.help_text, explanation) if field.help_text else explanation


def _mark_material_risk(form) -> None:
    """Say before saving from which probability × impact the plan submission needs the corporate risk."""
    from governance.models import RiskPolicy

    policy = RiskPolicy.current()
    if policy is None:
        return
    from governance.models import LEVELS, level_rank

    floor = min(level_rank(policy.escalation_level), level_rank(policy.capacity_level) + 1)
    if floor >= 4:
        return
    level = LEVELS[floor].label
    form.fields["linked_risk"].help_text = gettext(
        "Required to submit the plan when the risk level reaches %(level)s."
    ) % {"level": level}
    form.fields["risk_register_justification"].help_text = gettext(
        "Required to submit the plan when no corporate risk is linked and the risk level stays below "
        "%(level)s."
    ) % {"level": level}


def _objective_requirements(revision, item) -> list:
    """What the plan submission asks of a strategic IT objective beyond its form, before it is saved."""
    aligned = bool(item and item.institutional_alignments.exists())
    measured = bool(
        item and PlanningIndicatorCommitment.objects.filter(plan_revision=revision, objective=item).exists()
    )
    issues = []
    if not aligned:
        issues.append(
            Issue(
                gettext(
                    "Required to submit the plan: derive the objective from at least one organizational "
                    "objective (Link organizational goal, once saved)."
                ),
                url=reverse("management:planning-ict-alignment-create", args=[item.pk]) if item else None,
            )
        )
    if not measured:
        issues.append(
            Issue(
                gettext(
                    "Required to submit the plan: commit at least one indicator to the objective "
                    "(New indicator in Strategy, once saved)."
                ),
                url=reverse("management:planning-content-create", args=["indicator", revision.pk])
                + f"?objective={item.pk}"
                if item
                else None,
            )
        )
    return issues


def _strategic_authorization(revision, action_id):
    """What the strategic plan authorizes per year for a tactical budget, before the plan check says it
    was exceeded (R4-PLAN-02): for the chosen action's strategic action, else for each one in use."""
    strategic = revision.strategic_plan_revision
    if strategic is None:
        return ""
    actions = PlanningAction.objects.filter(plan_revision=revision, strategic_action__isnull=False)
    if action_id:
        try:
            actions = actions.filter(pk=action_id)
            list(actions[:1])
        except (ValueError, ValidationError):
            return ""
    limits = (
        PlanningBudgetItem.objects.filter(
            plan_revision=strategic, action__in=actions.values("strategic_action")
        )
        .values("action_id", "action__code", "fiscal_year")
        .annotate(total=Sum("planned_amount"))
        .order_by("action__code", "fiscal_year")
    )
    # Other approved tactical plans draw on the same authorization, as strategic_budget_issues counts.
    from governance.models import revision_lineage_map

    lineage = revision_lineage_map(strategic)
    others = {}
    for row in (
        PlanningBudgetItem.objects.filter(
            plan_revision__state="APPROVED",
            plan_revision__plan__current_revision_id=F("plan_revision_id"),
            action__strategic_action__in=list(lineage),
        )
        .exclude(plan_revision__plan_id=revision.plan_id)
        .values("action__strategic_action_id", "fiscal_year")
        .annotate(total=Sum("planned_amount"))
    ):
        # Keyed by the macro-action in this strategy, whichever version a plan kept in force names.
        key = (lineage[row["action__strategic_action_id"]], row["fiscal_year"])
        others[key] = others.get(key, 0) + row["total"]
    lines = []
    for row in limits:
        values = {"year": row["fiscal_year"], "amount": format_money(row["total"])}
        other = others.get((row["action_id"], row["fiscal_year"]))
        line = (
            gettext(
                "Authorized in the strategic plan for %(year)s: %(amount)s, of which other approved tactical "
                "plans allocate %(other)s."
            )
            % {**values, "other": format_money(other)}
            if other
            else gettext("Authorized in the strategic plan for %(year)s: %(amount)s.") % values
        )
        lines.append(line if action_id else f"{row['action__code']} · {line}")
    return " ".join(lines)


def _mark_submission_fields(form, names) -> None:
    """Say up front which fields a draft may leave blank but the plan submission requires."""
    required = gettext_lazy("Required to submit the plan.")
    for name in names:
        if name in form.fields:
            field = form.fields[name]
            field.help_text = format_lazy("{} {}", field.help_text, required) if field.help_text else required


@capabilities_required(CapabilityCode.PLANNING_MANAGE)
def planning_content_edit(request: HttpRequest, kind: str, parent_pk, pk=None) -> HttpResponse:
    from governance.services.planning_workspace import planning_form_sections, suggest_content_defaults

    if kind not in _PLANNING_CONTENT:
        raise Http404
    model, parent_field, title = _PLANNING_CONTENT[kind]
    parent_model = PlanningFoundationRevision if parent_field == "foundation" else ICTPlanRevision
    parent = get_object_or_404(parent_model, pk=parent_pk)
    if kind in {"tactical-objective", "operational-objective"} and parent.plan.kind == ICTPlanKind.STRATEGIC:
        raise Http404
    cycle = parent.cycle if parent_field == "foundation" else parent.plan.cycle
    parent_url = _planning_cycle_tab_url(
        request,
        cycle.pk,
        "needs"
        if kind == "foundation-section" and request.GET.get("phase") == "diagnosis"
        else _PLANNING_CONTENT_TABS[kind],
        revision=parent if parent_field == "plan_revision" else None,
        foundation=parent if parent_field == "foundation" else None,
    )
    ensure_cycle_manager(request.user, cycle, action="update" if pk else "create")
    return_to_readiness = parent_field == "plan_revision" and request.GET.get("return") == "readiness"
    if return_to_readiness:
        parent_url = _planning_cycle_tab_url(request, cycle.pk, "approvals", revision=parent)
        parent_url += "#plan-readiness"
    elif parent_field == "plan_revision":
        parent_url += "#planning-section-content"
    item = get_object_or_404(model, pk=pk, **{parent_field: parent}) if pk else None
    exclude = [parent_field]
    if model is PlanningAction:
        exclude.append("predecessor_action")
    if model is PlanningImprovementProposal:
        if pk is None:
            raise Http404
        exclude.extend(["improvement", "description"])
    if model is PlanningAction:
        from governance.action_forms import PlanningActionForm

        form_class = PlanningActionForm
    elif model is ICTStrategicObjectiveVersion:
        form_class = ICTStrategicObjectiveVersionForm
    elif model is PlanningGuidingDocument:
        form_class = PlanningGuidingDocumentForm
    else:
        # The SWOT model calls its kind a "List"; on the form it is the quadrant.
        labels = {"kind": gettext_lazy("Quadrant")} if model is PlanningSWOTItem else None
        form_class = modelform_factory(model, form=StyledModelForm, exclude=exclude, labels=labels)
    initial = {}
    if model is ICTStrategicObjectiveVersion and item is None:
        initial = {"start_date": parent.start_date, "target_date": parent.end_date}
    if item is None:
        for field in (
            "objective",
            "strategic_objective",
            "tactical_objective",
            "operational_objective",
            "goal",
            "action",
            "solution",
            # A missing limit's unit and year (R5-PLAN-02).
            *(("unit", "fiscal_year") if model is PlanningResourceEnvelope else ()),
        ):
            if request.GET.get(field):
                initial[field] = request.GET[field]
    form = form_class(request.POST or None, instance=item, initial=initial)
    if model is ICTStrategicObjectiveVersion and item is None:
        mode = request.GET.get("mode")
        if mode == "new":
            form.fields.pop("existing_objective")
            form.fields["new_code"].required = True
        elif mode == "existing":
            form.fields.pop("new_code")
            form.fields.pop("new_unit")
            form.fields["existing_objective"].required = True
    setattr(form.instance, parent_field, parent)
    _limit_planning_content_form(form, parent, parent_field, request)
    if item is None and not form.is_bound:
        _prefill_visible(form, request, ("linked_risk", "governance_risks", "baseline"))
    if "owner" in form.fields:
        from governance.services.planning_access import cycle_unit_ids
        from work.permissions import eligible_users

        # Owners report on their items in monitoring, which takes planning contribution.
        form.fields["owner"].queryset = eligible_users(
            cycle_unit_ids(cycle),
            capability=CapabilityCode.PLANNING_CONTRIBUTE,
            action="create",
            include=[form.instance.owner_id],
        )
        form.fields["owner"].help_text = gettext_lazy(
            "Only people who contribute to planning in the units of this cycle can own it: the owner reports "
            "its progress in each monitoring period. Ask the access administrators to grant planning "
            "contribution to someone missing from the list."
        )
    if model is PlanningRisk:
        _start_from_corporate_risk(form, item)
    if model is PlanningGuidingDocument and item is None:
        selected_ids = PlanningGuidingDocument.objects.filter(foundation=parent).values_list(
            "document_revision_id", flat=True
        )
        form.fields["document_revision"].queryset = form.fields["document_revision"].queryset.exclude(
            pk__in=selected_ids
        )
        if has_action_capability(request.user, CapabilityCode.GUIDING_DOCUMENTS_MANAGE, "create"):
            # Only approved plans are offered: whoever registers them is shown where (R5-PLAN-04).
            form.fields["document_revision"].help_text = format_html(
                gettext("Not listed? Register and approve it in {link}."),
                link=format_html(
                    '<a href="{}">{}</a>',
                    reverse("management:guiding-document-create"),
                    gettext("Guiding documents"),
                ),
            )
    if model is PlanningAction:
        from governance.services import planning_solutions

        form.fields["solution"].queryset = planning_solutions.visible(request.user).filter(
            plan_revision=parent
        )
        form.fields["contributing_goals"].queryset = planning_solutions.related(
            request.user, PlanningGoal
        ).filter(plan_revision__in=[parent.pk, parent.strategic_plan_revision_id])
        solution_choices = form.solution_choices()
        selected_solution = (
            request.POST.get("solution")
            if form.is_bound
            else initial.get("solution") or (item.solution_id if item else None)
        )
        if selected_solution:
            try:
                solution = get_object_or_404(form.fields["solution"].queryset, pk=selected_solution)
            except (ValueError, ValidationError) as exc:
                raise Http404 from exc
            form.fields["needs"].queryset = form.fields["needs"].queryset.filter(solutions=solution)
            form.fields["goal"].queryset = form.fields["goal"].queryset.filter(solutions=solution)
            form.fields["contributing_goals"].queryset = form.fields["contributing_goals"].queryset.filter(
                solutions=solution
            )
            if not form.is_bound and item is None:
                form.initial.update(
                    needs=list(solution.needs.values_list("pk", flat=True)),
                    owner=solution.owner_id,
                    execution_unit=solution.unit_id,
                )
                # The detail of a strategic choice with a single macro-action is authorized by it (R7-PLAN-05).
                if "strategic_action" in form.fields:
                    macros = list(
                        form.fields["strategic_action"]
                        .queryset.filter(solution__code=solution.code)
                        .values_list("pk", flat=True)[:2]
                    )
                    if len(macros) == 1:
                        form.initial["strategic_action"] = macros[0]
                # The objective every goal of the solution belongs to, and its single goal (R9-PLAN-05).
                goals = list(form.fields["goal"].queryset)
                objectives = {
                    ("STRATEGIC", "objective", goal.strategic_objective_id)
                    if goal.strategic_objective_id
                    else ("TACTICAL", "tactical_objective", goal.tactical_objective_id)
                    if goal.tactical_objective_id
                    else ("OPERATIONAL", "operational_objective", goal.operational_objective_id)
                    for goal in goals
                }
                if len(objectives) == 1:
                    level, name, objective = objectives.pop()
                    choice = f"{level}:{objective}"
                    if choice in dict(form.fields["alignment_objective"].choices):
                        form.initial.update(
                            {name: objective, "alignment_level": level, "alignment_objective": choice}
                        )
                        if len(goals) == 1:
                            form.initial["goal"] = goals[0].pk
        for name, choices in solution_choices.items():
            form.fields[name].widget.choices = choices
    suggest_content_defaults(form, parent, request.user)
    if model in {PlanningAction, PlanningGoal}:
        from governance.services.planning import resource_limits_apply
        from governance.services.planning_assurance import SUBMISSION_FIELDS

        _mark_submission_fields(
            form,
            SUBMISSION_FIELDS[
                "goal"
                if model is PlanningGoal
                else "strategic action"
                if parent.plan.kind == ICTPlanKind.STRATEGIC
                else "action"
            ]
            + (
                ("estimated_person_days",)
                if model is PlanningAction and resource_limits_apply(parent)
                else ()
            ),
        )
    if model is PlanningAction and not form.fields["solution"].queryset.exists():
        _explain_empty_solutions(form, request.user, parent)
    if model is PlanningRisk:
        _mark_material_risk(form)
    if model is PlanningBudgetItem and parent.plan.kind != ICTPlanKind.STRATEGIC:
        _mark_submission_fields(form, ["expense_nature"])
        if authorized := _strategic_authorization(
            parent, request.POST.get("action") or initial.get("action") or (item.action_id if item else None)
        ):
            form.fields["planned_amount"].help_text = authorized
    note = _cover_risk(form, request, parent, item) if model is PlanningAction else ""
    if model is ICTStrategicObjectiveVersion and item is None:
        available = objective_catalog(request.user)
        covered_ids = set(parent.plan.cycle.covered_units.values_list("pk", flat=True))
        if parent.plan.cycle.scope != PlanningScope.INSTITUTIONAL:
            available = [
                objective
                for objective in available
                if objective.unit_id is None or objective.unit_id in covered_ids
            ]
            if "new_unit" in form.fields:
                form.fields["new_unit"].queryset = scope_queryset(
                    parent.plan.cycle.covered_units.filter(active=True),
                    request.user,
                    field="pk",
                    roles=action_capability_candidates(CapabilityCode.PLANNING_MANAGE, "create"),
                )
        elif "new_unit" in form.fields:
            form.fields["new_unit"].queryset = scope_queryset(
                OrganizationUnit.objects.filter(active=True),
                request.user,
                field="pk",
                roles=action_capability_candidates(CapabilityCode.PLANNING_MANAGE, "create"),
            )
        linked_ids = ICTStrategicObjectiveVersion.objects.filter(plan_revision=parent).values_list(
            "objective_id", flat=True
        )
        if "existing_objective" in form.fields:
            form.fields["existing_objective"].queryset = ICTStrategicObjective.objects.filter(
                pk__in=[objective.pk for objective in available]
            ).exclude(pk__in=linked_ids)
    context_solution = None
    if kind in {"goal", "action"} and request.GET.get("solution"):
        from governance.services import planning_solutions

        try:
            context_solution = get_object_or_404(
                planning_solutions.visible(request.user), pk=request.GET["solution"], plan_revision=parent
            )
        except (ValueError, ValidationError) as exc:
            raise Http404 from exc
        parent_url = reverse("management:planning-value-detail", args=["solutions", context_solution.pk])
    summary = None
    if model is PlanningImprovementProposal:
        from core.forms import person_label

        # The decider weighs the proposal itself, where it came from and by when it is due.
        improvement = item.improvement
        review = improvement.review
        form.fields["action"].label = gettext_lazy("Plan action that addresses the improvement")
        summary = {
            "title": gettext("What you are deciding"),
            "facts": [
                (model._meta.get_field("description").verbose_name, item.description),
                (gettext("Origin analysis"), f"{review.action} — {review.analysis}"),
                (
                    gettext("Monitoring period"),
                    gettext("%(start)s to %(end)s")
                    % {
                        "start": localized_date(review.period.period_start),
                        "end": localized_date(review.period.period_end),
                    },
                ),
                (gettext("Deadline"), localized_date(improvement.due_date)),
                (gettext("Owner"), person_label(improvement.owner)),
            ],
        }
        # The decision the previous revision took, carried into this one (R7-PLAN-03).
        earlier = (
            PlanningImprovementProposal.objects.filter(
                plan_revision_id=parent.predecessor_id, improvement=improvement
            )
            .exclude(disposition="PENDING")
            .select_related("action", "plan_revision")
            .first()
        )
        if earlier:
            summary["facts"].append(
                (
                    gettext("Decided in revision %(revision)s")
                    % {"revision": earlier.plan_revision.revision},
                    " · ".join(
                        str(value)
                        for value in (
                            earlier.get_disposition_display(),
                            earlier.action and earlier.action.code,
                        )
                        if value
                    ),
                )
            )
    if request.method == "POST" and form.is_valid():
        saved = form.save(commit=False)
        setattr(saved, parent_field, parent)
        try:
            with transaction.atomic():
                if model is ICTStrategicObjectiveVersion and item is None:
                    objective = form.cleaned_data.get("existing_objective")
                    if objective is None:
                        new_unit = form.cleaned_data.get("new_unit")
                        if not has_action_capability(
                            request.user,
                            CapabilityCode.PLANNING_MANAGE,
                            "create",
                            unit_id=str(new_unit.pk) if new_unit else "",
                        ):
                            raise PermissionDenied(gettext("The goal is beyond your planning scope."))
                        objective = ICTStrategicObjective.objects.create(
                            code=form.cleaned_data["new_code"],
                            unit=new_unit,
                        )
                    saved.objective = objective
                if model is PlanningAction:
                    from governance.services.planning_solutions import save_action

                    values = {
                        name: value
                        for name, value in form.cleaned_data.items()
                        if name in {field.name for field in model._meta.get_fields()}
                    }
                    values[parent_field] = parent
                    saved = save_action(request.user, saved, values)
                else:
                    saved.save()
                    _save_scoped_m2m(form, saved, creating=item is None)
                    if model is PlanningGoal and context_solution:
                        from governance.services import planning_solutions

                        visible_goals = list(
                            planning_solutions.related(request.user, PlanningGoal).filter(
                                pk__in=context_solution.goals.values("pk")
                            )
                        )
                        if saved not in visible_goals:
                            visible_goals.append(saved)
                        planning_solutions.save_solution(
                            request.user, context_solution, {"goals": visible_goals}
                        )
        except ValidationError as exc:
            form.add_error(None, _error_message(exc))
        else:
            messages.success(request, gettext("{value0} saved.").format(value0=title))
            if model is PlanningAction and not return_to_readiness:
                from governance.services.risk_planning import action_origin

                origin = request.GET.get("source_risk") or request.GET.get("governance_risks", "")
                params = {"focus_action": saved.pk}
                if origin and (risk := action_origin(request.user, saved, origin)):
                    params["source_risk"] = risk.pk
                path = parent_url.partition("#")[0]
                sep = "&" if "?" in path else "?"
                return redirect(f"{path}{sep}{urlencode(params)}#item-{saved.pk}")
            return redirect(parent_url)
    if model is PlanningAction and item is not None:
        from governance.services.pdca import action_pending

        # What the plan submission will still ask of this action, before the coordinator submits it.
        submission_issues = action_pending(item)
    elif model is PlanningAction and parent.plan.kind == ICTPlanKind.STRATEGIC:
        submission_issues = [
            gettext(
                "Required to submit the plan: once saved, add at least one budget item per year for the "
                "action (zero allowed) under Budget in Resources and risks."
            )
        ]
    elif model is ICTStrategicObjectiveVersion:
        submission_issues = _objective_requirements(parent, item)
    else:
        submission_issues = []
    return render(
        request,
        "management/form.html",
        {
            "form": form,
            "form_sections": planning_form_sections(form),
            "title": title,
            "description": note,
            "decision_summary": summary,
            "submission_issues": submission_issues,
            "cancel_url": parent_url,
            "navigation_cycle": cycle,
            "navigation_plan": None if parent_field == "foundation" else parent.plan,
        },
    )


@capabilities_required(CapabilityCode.PLANNING_MANAGE, action="delete")
@require_POST
def planning_content_delete(request: HttpRequest, kind: str, pk) -> HttpResponse:
    if kind not in _PLANNING_CONTENT:
        raise Http404
    model, parent_field, _title = _PLANNING_CONTENT[kind]
    item = get_object_or_404(model, pk=pk)
    parent = getattr(item, parent_field)
    cycle = parent.cycle if parent_field == "foundation" else parent.plan.cycle
    ensure_cycle_manager(request.user, cycle, action="delete")
    try:
        with transaction.atomic():
            item.delete()
        messages.success(request, gettext("Content removed."))
    except (ValidationError, ProtectedError) as exc:
        messages.error(
            request,
            _error_message(exc)
            if isinstance(exc, ValidationError)
            else gettext("First remove the dependent links of this item."),
        )
    return redirect(
        _planning_cycle_tab_url(
            request,
            cycle.pk,
            "needs"
            if kind == "foundation-section" and item.template_section.phase == "DIAGNOSIS"
            else _PLANNING_CONTENT_TABS[kind],
            revision=parent if parent_field == "plan_revision" else None,
            foundation=parent if parent_field == "foundation" else None,
        )
    )


@capabilities_required(CapabilityCode.PLANNING_MANAGE, action="execute")
@require_POST
def planning_indicator_commitment_sync(request: HttpRequest, pk) -> HttpResponse:
    commitment = get_object_or_404(
        PlanningIndicatorCommitment.objects.select_related("plan_revision__plan__cycle", "indicator"),
        pk=pk,
    )
    try:
        sync_indicator_commitment(commitment, request.user)
        messages.success(request, gettext("Current definition of the indicator accepted in the draft."))
    except ValidationError as exc:
        messages.error(request, _error_message(exc))
    return redirect(
        _planning_cycle_tab_url(
            request, commitment.plan_revision.plan.cycle_id, "strategy", revision=commitment.plan_revision
        )
    )


@capabilities_required(CapabilityCode.PLANNING_MANAGE)
def planning_ict_alignment_edit(
    request: HttpRequest,
    objective_pk,
    pk=None,
) -> HttpResponse:
    objective = get_object_or_404(
        ICTStrategicObjectiveVersion.objects.select_related("plan_revision__plan__cycle", "objective"),
        pk=objective_pk,
    )
    cycle = objective.plan_revision.plan.cycle
    ensure_cycle_manager(request.user, cycle, action="update" if pk else "create")
    item = (
        get_object_or_404(
            ICTObjectiveAlignment,
            pk=pk,
            ict_objective_version=objective,
        )
        if pk
        else None
    )
    form = ICTObjectiveAlignmentForm(request.POST or None, instance=item)
    form.instance.ict_objective_version = objective
    queryset = InstitutionalObjectiveVersion.objects.filter(
        document_revision__planning_sources__foundation=objective.plan_revision.foundation
    ).select_related("objective", "document_revision__document")
    if item is None:
        queryset = queryset.exclude(
            pk__in=objective.institutional_alignments.values_list(
                "institutional_objective_version_id", flat=True
            )
        )
    form.fields["institutional_objective_version"].queryset = queryset.order_by(
        "document_revision__document__code", "sort_order", "objective__code"
    )
    if request.method == "POST" and form.is_valid():
        saved = form.save(commit=False)
        saved.ict_objective_version = objective
        try:
            saved.save()
        except ValidationError as exc:
            form.add_error(None, _error_message(exc))
        else:
            messages.success(
                request, gettext("Organizational objective alignment → saved IT strategic goal.")
            )
            return redirect(
                _planning_cycle_tab_url(request, cycle.pk, "strategy", revision=objective.plan_revision)
            )
    return render(
        request,
        "management/form.html",
        {
            "form": form,
            "title": format_lazy(
                gettext_lazy("Organizational alignment of the IT strategic objective {value0}"),
                value0=f"{objective.code}",
            ),
            "cancel_url": _planning_cycle_tab_url(
                request, cycle.pk, "strategy", revision=objective.plan_revision
            ),
            "navigation_cycle": cycle,
        },
    )


@capabilities_required(CapabilityCode.PLANNING_MANAGE, action="delete")
@require_POST
def planning_ict_alignment_delete(request: HttpRequest, pk) -> HttpResponse:
    item = get_object_or_404(
        ICTObjectiveAlignment.objects.select_related("ict_objective_version__plan_revision__plan__cycle"),
        pk=pk,
    )
    cycle = item.ict_objective_version.plan_revision.plan.cycle
    ensure_cycle_manager(request.user, cycle, action="delete")
    try:
        item.delete()
    except ValidationError as exc:
        messages.error(request, _error_message(exc))
    else:
        messages.success(
            request, gettext("Organizational objective alignment → strategic IT objective removed.")
        )
    return redirect(
        _planning_cycle_tab_url(
            request, cycle.pk, "strategy", revision=item.ict_objective_version.plan_revision
        )
    )


@login_required
def planning_need_alignment_edit(
    request: HttpRequest,
    need_pk,
    pk=None,
) -> HttpResponse:
    need = get_object_or_404(
        PlanningNeed.objects.select_related("campaign__foundation__cycle", "unit", "requester"),
        pk=need_pk,
    )
    cycle = need.campaign.foundation.cycle
    ensure_need_alignment_editor(request.user, need)
    item = get_object_or_404(PlanningNeedAlignment, pk=pk, need=need) if pk else None
    form = PlanningNeedAlignmentForm(request.POST or None, instance=item)
    form.instance.need = need
    queryset = InstitutionalObjectiveVersion.objects.filter(
        document_revision__planning_sources__foundation=need.campaign.foundation
    ).select_related("objective", "document_revision__document")
    if item is None:
        queryset = queryset.exclude(
            pk__in=need.institutional_alignments.values_list("institutional_objective_version_id", flat=True)
        )
    form.fields["institutional_objective_version"].queryset = queryset.order_by(
        "document_revision__document__code", "sort_order", "objective__code"
    )
    if item is None and not form.is_bound and len(options := list(queryset[:2])) == 1:
        # The only objective offered comes chosen (R10-PLAN-03).
        form.initial["institutional_objective_version"] = options[0].pk
    if request.method == "POST" and form.is_valid():
        saved = form.save(commit=False)
        saved.need = need
        try:
            ensure_need_alignment_editor(request.user, need)
            saved.save()
        except (ValidationError, PermissionDenied) as exc:
            form.add_error(
                None,
                _error_message(exc) if isinstance(exc, ValidationError) else str(exc),
            )
        else:
            messages.success(request, gettext("Alignment of the need to the saved organizational objective."))
            return redirect(
                _planning_cycle_tab_url(request, cycle.pk, "needs", foundation=need.campaign.foundation)
            )
    return render(
        request,
        "management/form.html",
        {
            "form": form,
            "title": format_lazy(
                gettext_lazy("Organizational alignment of need {value0}"), value0=f"{need.code}"
            ),
            "cancel_url": _planning_cycle_tab_url(
                request, cycle.pk, "needs", foundation=need.campaign.foundation
            ),
            "navigation_cycle": cycle,
        },
    )


@login_required
@require_POST
def planning_need_alignment_delete(request: HttpRequest, pk) -> HttpResponse:
    item = get_object_or_404(
        PlanningNeedAlignment.objects.select_related(
            "need__campaign__foundation__cycle", "need__unit", "need__requester"
        ),
        pk=pk,
    )
    need = item.need
    cycle = need.campaign.foundation.cycle
    ensure_need_alignment_editor(request.user, need)
    try:
        item.delete()
    except ValidationError as exc:
        messages.error(request, _error_message(exc))
    else:
        messages.success(request, gettext("Alignment of need removed."))
    return redirect(_planning_cycle_tab_url(request, cycle.pk, "needs", foundation=need.campaign.foundation))


@login_required
def planning_need_edit(request: HttpRequest, campaign_pk, pk=None) -> HttpResponse:
    campaign = get_object_or_404(
        PlanningNeedCampaign.objects.select_related("foundation__cycle"), pk=campaign_pk
    )
    need = get_object_or_404(PlanningNeed, pk=pk, campaign=campaign) if pk else None
    if need:
        ensure_need_contributor(request.user, campaign, need.unit)
        if need.requester_id != request.user.pk or need.state not in {
            PlanningNeedState.DRAFT,
            PlanningNeedState.RETURNED,
        }:
            raise PermissionDenied(gettext("The need is not editable by you."))
    allowed_units = need_contributor_units(request.user, campaign)
    if not allowed_units.exists():
        raise PermissionDenied(gettext("You can't contribute to this campaign."))
    form = PlanningNeedForm(request.POST or None, instance=need)
    form.fields["unit"].queryset = allowed_units
    if need is None and not form.is_bound:
        from core.permissions import active_unit_scope_id

        selected_unit = (
            allowed_units.filter(pk=active_unit_scope_id(request.user)).first()
            if active_unit_scope_id(request.user)
            else None
        )
        candidates = list(allowed_units[:2])
        if selected_unit or len(candidates) == 1:
            form.initial["unit"] = (selected_unit or candidates[0]).pk
            form.fields["unit"].help_text = gettext("Unit filled from your context. Review before saving.")
    form.fields["services"].queryset = authorized_queryset(
        Service.objects.filter(unit__in=allowed_units), request.user
    )
    for field, model in (
        ("products", Product),
        ("applications", Application),
        ("configuration_items", ConfigurationItem),
    ):
        form.fields[field].queryset = _scoped(model.objects.filter(unit__in=allowed_units), request)
    form.fields["processes"].queryset = authorized_queryset(
        ITProcess.objects.filter(unit__in=allowed_units), request.user
    )
    from governance.services.portfolio import hide_retired_choices

    hide_retired_choices(form)
    form.fields["contracts"].queryset = authorized_queryset(
        Contract.objects.filter(unit__in=allowed_units), request.user
    )
    if request.method == "POST" and form.is_valid():
        item = form.save(commit=False)
        item.campaign = campaign
        if need is None:
            item.requester = request.user
        try:
            with transaction.atomic():
                from work.project_services import lock_graph

                lock_graph()
                locked_campaign = PlanningNeedCampaign.objects.select_for_update().get(pk=campaign.pk)
                locked_need = (
                    PlanningNeed.objects.select_for_update().get(pk=need.pk) if need is not None else None
                )
                ensure_need_campaign_collecting(locked_campaign, need=locked_need)
                ensure_need_contributor(request.user, locked_campaign, item.unit)
                if locked_need is not None:
                    if locked_need.state not in {
                        PlanningNeedState.DRAFT,
                        PlanningNeedState.RETURNED,
                    }:
                        raise PermissionDenied(gettext("The need is not editable by you."))
                    for field in (
                        "state",
                        "requester_id",
                        "submitted_at",
                        "decided_by_id",
                        "decided_at",
                        "decision_reason",
                        "merged_into_id",
                        "manual_rank",
                        "rank_override_reason",
                        "inventory_item_id",
                        "solution_snapshot",
                    ):
                        setattr(item, field, getattr(locked_need, field))
                item.save()
                _save_scoped_m2m(form, locked_need or item, creating=locked_need is None)
        except (ValidationError, PermissionDenied) as exc:
            form.add_error(None, _error_message(exc) if isinstance(exc, ValidationError) else str(exc))
        else:
            messages.success(request, gettext("Need saved as draft."))
            return redirect(
                _planning_cycle_tab_url(
                    request, campaign.foundation.cycle_id, "needs", foundation=campaign.foundation
                )
            )
    return render(
        request,
        "management/form.html",
        {
            "form": form,
            "title": gettext_lazy("Plan need"),
            "cancel_url": _planning_cycle_tab_url(
                request, campaign.foundation.cycle_id, "needs", foundation=campaign.foundation
            ),
            "navigation_cycle": campaign.foundation.cycle,
        },
    )


@login_required
@require_POST
def planning_need_action(request: HttpRequest, pk, action: str) -> HttpResponse:
    need = get_object_or_404(
        PlanningNeed.objects.select_related("campaign__foundation__cycle", "unit"), pk=pk
    )
    cycle = need.campaign.foundation.cycle
    try:
        if action == "submit":
            submit_need(need, request.user)
        elif action in {"return", "accept", "merge", "reject"}:
            states = {
                "return": PlanningNeedState.RETURNED,
                "accept": PlanningNeedState.ACCEPTED,
                "merge": PlanningNeedState.MERGED,
                "reject": PlanningNeedState.REJECTED,
            }
            if action == "merge":
                merge_candidates = PlanningNeed.objects.filter(campaign=need.campaign)
                if not can_view_cycle(request.user, cycle, restricted=True):
                    merge_candidates = merge_candidates.exclude(visibility=PlanningVisibility.RESTRICTED)
                merged_id = request.POST.get("merged_into")
                if not merged_id:
                    raise ValidationError(gettext("Enter the destination need for consolidation."))
                merged = get_object_or_404(merge_candidates, pk=merged_id)
            else:
                merged = None
            triage_need(
                need,
                request.user,
                outcome=states[action],
                reason=request.POST.get("reason", ""),
                merged_into=merged,
            )
        elif action == "score":
            values = {
                item.code: (
                    int(request.POST.get(f"score_{item.code}", -1)),
                    request.POST.get(f"rationale_{item.code}", ""),
                )
                for item in need.campaign.foundation.priority_criteria.all()
            }
            score_need(need, request.user, values)
        elif action == "rank":
            override_need_rank(
                need,
                request.user,
                rank=int(request.POST.get("rank", 0)),
                reason=request.POST.get("reason", ""),
            )
        else:
            raise Http404
        messages.success(request, gettext("Need updated."))
    except (ValidationError, ValueError) as exc:
        messages.error(request, _error_message(exc) if isinstance(exc, ValidationError) else str(exc))
    # Back to the need card, where the error is fixed (e.g. its alignment link).
    return redirect(
        _planning_cycle_tab_url(request, cycle.pk, "needs", foundation=need.campaign.foundation)
        + f"#need-{need.pk}"
    )


@capabilities_required(CapabilityCode.PLANNING_MANAGE)
@require_POST
def planning_foundation_action(request: HttpRequest, pk, action: str) -> HttpResponse:
    foundation = get_object_or_404(PlanningFoundationRevision.objects.select_related("cycle"), pk=pk)
    permission_action = "update" if action in {"submit-work", "submit-inventory"} else "execute"
    ensure_cycle_manager(request.user, foundation.cycle, action=permission_action)
    try:
        if action in {"submit-work", "submit-inventory"}:
            form = PlanningRecorderForm(
                request.POST,
                queryset=get_user_model().objects.filter(is_active=True),
            )
            if not form.is_valid():
                raise ValidationError(_form_error_message(form))
            service = submit_work_plan if action == "submit-work" else submit_inventory
            # An unchanged base reuses the previous approval and skips the deliberation.
            carried = service(foundation, request.user, form.cleaned_data["recorder"]).state in {
                PlanningFoundationState.DIAGNOSIS_DRAFT,
                PlanningFoundationState.READY,
            }
            success = {
                ("submit-work", False): gettext("Work plan sent for deliberation."),
                ("submit-work", True): gettext("Work plan unchanged: the previous deliberation was reused."),
                ("submit-inventory", False): gettext("Needs inventory sent for deliberation."),
                ("submit-inventory", True): gettext(
                    "Needs inventory unchanged: the previous deliberation was reused."
                ),
            }[action, carried]
        elif action in {"open-campaign", "close-campaign"}:
            from governance.services.planning import need_campaign_contributors

            opening = action == "open-campaign"
            if (
                opening
                and not any(
                    user.pk != request.user.pk
                    for user in need_campaign_contributors(foundation.need_campaign)
                )
                and request.POST.get("confirm_manager_only") != "1"
            ):
                raise ValidationError(
                    gettext(
                        "Review the planning team or explicitly confirm opening with the planning manager only."
                    )
                )
            (open_need_campaign if opening else close_need_campaign)(foundation.need_campaign, request.user)
            # Who was told: every contributor but the one acting (notify drops a notice to oneself).
            count = sum(
                1
                for user in need_campaign_contributors(foundation.need_campaign)
                if user.pk != request.user.pk
            )
            success = (
                ngettext(
                    "Needs collection opened. %(count)s contributor was notified.",
                    "Needs collection opened. %(count)s contributors were notified.",
                    count,
                )
                if opening
                else ngettext(
                    "Needs collection closed. %(count)s contributor was notified.",
                    "Needs collection closed. %(count)s contributors were notified.",
                    count,
                )
            ) % {"count": count}
            if not count:
                success = (
                    gettext(
                        "Needs collection opened. No one else in the planning team can submit needs, so no one "
                        "was notified."
                    )
                    if opening
                    else gettext("Needs collection closed. No contributor was notified.")
                )
        elif action == "extend-campaign":
            from governance.services.planning import extend_need_campaign

            try:
                ends_on = date.fromisoformat(request.POST.get("ends_on", ""))
            except ValueError:
                raise ValidationError(gettext("Enter the new end date.")) from None
            extend_need_campaign(
                foundation.need_campaign, request.user, ends_on=ends_on, reason=request.POST.get("reason", "")
            )
            success = gettext("Needs collection extended.")
        elif action == "consolidate-campaign":
            consolidate_need_campaign(foundation.need_campaign, request.user)
            success = gettext("Inventory and classification consolidated.")
        elif action == "default-criteria":
            from governance.services.planning import add_default_priority_criteria

            add_default_priority_criteria(foundation, request.user)
            success = gettext("GUT criteria added.")
        else:
            raise Http404
        messages.success(request, success)
    except (ValidationError, PlanningNeedCampaign.DoesNotExist) as exc:
        message = (
            _error_message(exc) if isinstance(exc, ValidationError) else gettext("Sign up for the campaign.")
        )
        messages.error(request, message)
    destination_tab = {
        "submit-work": "preparation",
        "submit-inventory": "needs",
        "open-campaign": "needs",
        "close-campaign": "needs",
        "extend-campaign": "needs",
        "consolidate-campaign": "needs",
        "default-criteria": "needs",
    }[action]
    return redirect(
        _planning_cycle_tab_url(request, foundation.cycle_id, destination_tab, foundation=foundation)
    )


@login_required
def planning_foundation_decide(request: HttpRequest, pk, gate: str) -> HttpResponse:
    foundation = get_object_or_404(PlanningFoundationRevision.objects.select_related("cycle"), pk=pk)
    if not _planning_has_scope(
        request.user,
        foundation.cycle,
        CapabilityCode.PLANNING_MANAGE
        if foundation.cycle.external_decisions
        else CapabilityCode.PLANNING_APPROVE,
    ):
        raise PermissionDenied
    if gate not in {"work", "inventory"}:
        raise Http404
    # The decider returns to the version decided, not to the cycle's current one.
    parent_url = _planning_cycle_tab_url(
        request,
        foundation.cycle_id,
        "preparation" if gate == "work" else "needs",
        foundation=foundation,
    )
    summary = {"links": [{"url": parent_url, "label": gettext("Open the revision under deliberation")}]}
    if gate == "inventory":
        from governance.services.planning_workspace import inventory_summary

        summary["facts"], summary["needs"] = inventory_summary(foundation, request.user)
        summary["needs_title"] = gettext("Accepted needs by position")
    else:
        from core.forms import person_label

        # The work plan's key facts beside the link, so the decider sees what is approved (PLAN2-04).
        field = PlanningFoundationRevision._meta.get_field
        team = foundation.cycle.team_memberships.filter(active=True).select_related("user")
        summary["facts"] = [
            (field("work_start").verbose_name, localized_date(foundation.work_start)),
            (field("work_end").verbose_name, localized_date(foundation.work_end)),
            (gettext("Planning team"), ", ".join(person_label(member.user) for member in team)),
            *(
                (model._meta.verbose_name_plural, str(model.objects.filter(foundation=foundation).count()))
                for model in (PlanningReferenceDocument, PlanningPrinciple, PlanningStakeholder)
            ),
        ]
    form = PlanningDecisionForm(
        request.POST or None, request.FILES or None, external=foundation.cycle.external_decisions
    )
    if request.method == "POST" and form.is_valid():
        service = decide_work_plan if gate == "work" else decide_inventory
        values = form.cleaned_data
        try:
            service(
                foundation,
                request.user,
                outcome=values["outcome"],
                reference=values["reference"],
                decided_on=values["decided_on"],
                opinion=values["opinion"],
                upload=values.get("evidence"),
                evidence_url=values.get("evidence_url", ""),
            )
        except ValidationError as exc:
            form.add_error(None, _error_message(exc))
        else:
            messages.success(request, gettext("Decision recorded."))
            return redirect(parent_url)
    return render(
        request,
        "management/form.html",
        {
            "form": form,
            "title": gettext_lazy("Register deliberation"),
            "description": (
                gettext("Revision %(revision)s of the work plan.")
                if gate == "work"
                else gettext("Revision %(revision)s of the needs inventory.")
            )
            % {"revision": foundation.revision},
            "decision_summary": summary,
            "cancel_url": parent_url,
            "navigation_cycle": foundation.cycle,
        },
    )


@capabilities_required(CapabilityCode.PLANNING_MANAGE)
def planning_plan_revision_edit(request: HttpRequest, plan_pk, pk=None) -> HttpResponse:
    plan = get_object_or_404(ICTPlan.objects.select_related("cycle__current_foundation"), pk=plan_pk)
    ensure_cycle_manager(request.user, plan.cycle, action="update" if pk else "create")
    section = (
        "approvals"
        if request.GET.get("return") == "readiness"
        else "actions"
        if plan.kind == ICTPlanKind.TACTICAL
        else "strategy"
    )
    fragment = "#plan-readiness" if section == "approvals" else "#planning-section-content"
    revision = get_object_or_404(ICTPlanRevision, pk=pk, plan=plan) if pk else None
    if revision and revision.state not in {
        ICTPlanRevisionState.DRAFT,
        ICTPlanRevisionState.RETURNED,
    }:
        raise PermissionDenied(gettext("The revision is not editable."))
    draft = revision or ICTPlanRevision(
        plan=plan,
        foundation=plan.cycle.current_foundation,
        predecessor=plan_revision_source(plan),
        revision=next_revision_number(plan.revisions),
        created_by=request.user,
    )
    form = ICTPlanRevisionForm(
        request.POST or None,
        instance=draft,
        initial=plan_revision_defaults(plan) if revision is None else None,
    )
    form.fields["strategic_plan_revision"].queryset = ICTPlanRevision.objects.filter(
        plan__cycle=plan.cycle,
        plan__kind="STRATEGIC",
        state=ICTPlanRevisionState.APPROVED,
    )
    if plan.kind != ICTPlanKind.TACTICAL:
        # Only a tactical plan details an approved strategic plan.
        form.fields["strategic_plan_revision"].widget = form.fields["strategic_plan_revision"].hidden_widget()
    if request.method == "POST" and form.is_valid():
        item = form.save(commit=False)
        try:
            if revision is None:
                item = create_plan_revision(plan, request.user, **form.cleaned_data)
            else:
                item.save()
        except ValidationError as exc:
            form.add_error(None, _error_message(exc))
        else:
            messages.success(
                request,
                gettext("Plan revision %(revision)s opened as a draft.") % {"revision": item.revision}
                if revision is None
                else gettext("Revision of the saved plan."),
            )
            return redirect(
                _planning_cycle_tab_url(request, plan.cycle_id, section, revision=item) + fragment
            )
    return render(
        request,
        "management/form.html",
        {
            "form": form,
            # The plan's first draft is no revision of anything: no copy, no other revision to block.
            "title": format_lazy(
                gettext_lazy("First draft of {value0}")
                if revision is None and draft.revision == 1
                else gettext_lazy("Revision of {value0}"),
                value0=f"{plan.code}",
            ),
            "cancel_url": _planning_cycle_tab_url(
                request, plan.cycle_id, section, revision=revision, plan=plan
            )
            + fragment,
            "navigation_cycle": plan.cycle,
            "navigation_plan": plan,
            **(
                {
                    "description": (
                        gettext(
                            "This opens a draft revision of the whole plan %(plan)s with a copy of all of its "
                            "content. While it is open no other revision of the plan can be started: approve "
                            "it, or discard it. Urgent starts authorized on it must be regularized by their dates."
                        )
                        if draft.predecessor_id
                        # Nothing approved to copy (PLAN-12): the copy claim would be false, the rest holds.
                        else gettext(
                            "This opens a draft of the plan %(plan)s. While it is open no other revision of the "
                            "plan can be started: approve it, or discard it. Urgent starts authorized on it must "
                            "be regularized by their dates."
                        )
                    )
                    % {"plan": plan.code},
                    "submit_confirmation": gettext("Open a new revision of %(plan)s?") % {"plan": plan.code},
                }
                if revision is None and draft.revision > 1
                else {}
            ),
        },
    )


@capabilities_required(CapabilityCode.PLANNING_MANAGE, action="delete")
@require_POST
def planning_plan_revision_discard(request: HttpRequest, plan_pk, pk) -> HttpResponse:
    from governance.services.planning_workspace import cycle_url

    revision = get_object_or_404(
        ICTPlanRevision.objects.select_related("plan__cycle"), pk=pk, plan_id=plan_pk
    )
    try:
        discard_plan_revision(revision, request.user)
    except ValidationError as exc:
        messages.error(request, _error_message(exc))
        return redirect(
            _planning_cycle_tab_url(request, revision.plan.cycle_id, "approvals", revision=revision)
        )
    from compliance.models import BaselineRevision

    names = ", ".join(
        sorted(
            str(baseline)
            for baseline in BaselineRevision.objects.filter(planning_commitments__plan_revision=revision)
            .select_related("program", "release")
            .distinct()
        )
    )
    messages.success(
        request,
        gettext("Draft revision discarded. Baselines that relied on it for planning coverage: %(names)s.")
        % {"names": names}
        if names
        else gettext("Draft revision discarded."),
    )
    return redirect(cycle_url(revision.plan.cycle, "plan", plan=revision.plan, filters=request.GET))


@capabilities_required(CapabilityCode.PLANNING_MANAGE, action="create")
def planning_next_tactical(request, plan_pk):
    plan = get_object_or_404(ICTPlan.objects.select_related("cycle", "current_revision"), pk=plan_pk)
    ensure_cycle_manager(request.user, plan.cycle, action="create")
    try:
        initial = next_tactical_defaults(plan)
    except ValidationError as exc:
        messages.error(request, _error_message(exc))
        return redirect("management:planning-list")

    class NextPeriodForm(forms.Form):
        code = forms.CharField(max_length=60, label=gettext("Code"))
        title = forms.CharField(max_length=255, label=gettext("Title"))
        start_date = forms.DateField(
            label=gettext("Start date"),
            widget=forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d"),
        )
        end_date = forms.DateField(
            label=gettext("End date"),
            widget=forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d"),
        )
        next_review = forms.DateField(
            label=gettext("Next revision"),
            widget=forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d"),
        )

    form = NextPeriodForm(request.POST or None, initial=initial)
    for field in form.fields.values():
        field.widget.attrs["class"] = "ui-input"
    if request.method == "POST" and form.is_valid():
        try:
            revision = create_next_tactical_plan(plan, request.user, **form.cleaned_data)
        except ValidationError as exc:
            form.add_error(None, _error_message(exc))
        else:
            return redirect(_planning_cycle_tab_url(request, plan.cycle_id, "actions", revision=revision))
    return render(
        request,
        "management/form.html",
        {
            "form": form,
            "title": gettext("Create next tactical plan"),
            "description": gettext(
                "Review the proposed dates against the approved strategy. Select the needs and actions for the new period after creating the draft."
            ),
            "cancel_url": _planning_cycle_tab_url(
                request, plan.cycle_id, "actions", revision=plan.current_revision
            ),
            "navigation_cycle": plan.cycle,
            "navigation_plan": plan,
        },
    )


@capabilities_required(CapabilityCode.PLANNING_MANAGE, action="publish")
@require_POST
def planning_plan_submit(request: HttpRequest, pk) -> HttpResponse:
    revision = get_object_or_404(ICTPlanRevision.objects.select_related("plan__cycle"), pk=pk)
    form = PlanningRecorderForm(
        request.POST,
        queryset=get_user_model().objects.filter(is_active=True),
    )
    try:
        if not form.is_valid():
            raise ValidationError(_form_error_message(form))
        submit_plan_revision(revision, request.user, form.cleaned_data["recorder"])
        messages.success(request, gettext("Draft sent for deliberation."))
    except ValidationError as exc:
        messages.error(request, _error_message(exc))
    return redirect(_planning_cycle_tab_url(request, revision.plan.cycle_id, "approvals", revision=revision))


@login_required
def planning_plan_decide(request: HttpRequest, pk) -> HttpResponse:
    from core.forms import person_label
    from governance.services.pdca import deliberation_stage
    from governance.services.planning_workspace import managers, tactical_supersession_notices

    revision = get_object_or_404(ICTPlanRevision.objects.select_related("plan__cycle"), pk=pk)
    if not _planning_has_scope(
        request.user,
        revision.plan.cycle,
        CapabilityCode.PLANNING_MANAGE
        if revision.plan.cycle.external_decisions
        else CapabilityCode.PLANNING_APPROVE,
    ):
        raise PermissionDenied
    if revision.state not in {ICTPlanRevisionState.APPRAISAL, ICTPlanRevisionState.REVIEW}:
        # Decided or returned already (an old tab, Back, an old notice), or not yet submitted: say so instead
        # of a form that cannot be recorded (R15-PLAN-03).
        messages.warning(
            request,
            gettext("Revision %(n)s of %(plan)s is not awaiting deliberation.")
            % {"n": revision.revision, "plan": revision.plan.code},
        )
        return redirect(
            _planning_cycle_tab_url(request, revision.plan.cycle_id, "approvals", revision=revision)
        )
    form = PlanningDecisionForm(
        request.POST or None, request.FILES or None, external=revision.plan.cycle.external_decisions
    )
    from governance.services.planning_workspace import inventory_summary, revision_differences

    counts, _accepted = (
        inventory_summary(revision.foundation, request.user) if revision.foundation_id else ([], [])
    )
    summary = {
        "facts": counts,
        # "In force" only while it is: a strategic approval can take it out of force (R11-PLAN-03).
        "changes_title": (
            gettext("Differences from revision %(revision)s in force")
            if revision.plan.current_revision_id == revision.predecessor_id
            else gettext("Differences from revision %(revision)s")
        )
        % {"revision": revision.predecessor.revision}
        if revision.predecessor_id
        else gettext("Content of the first revision"),
        "changes": revision_differences(revision, request.user),
        "no_changes": gettext("No action, solution or capacity changed."),
        "links": [
            {
                "url": _planning_cycle_tab_url(
                    request,
                    revision.plan.cycle_id,
                    "actions" if revision.plan.kind == ICTPlanKind.TACTICAL else "strategy",
                    revision=revision,
                ),
                "label": gettext("Open the draft"),
            }
        ],
    }
    form.fields["expected_state"] = forms.ChoiceField(
        choices=[("APPRAISAL", "APPRAISAL"), ("REVIEW", "REVIEW")],
        widget=forms.HiddenInput,
        initial=revision.state,
    )
    # Appraising passes the draft to the final approval: say before deciding when no one can record it.
    warning, warning_link = "", None
    if (
        revision.state == ICTPlanRevisionState.APPRAISAL
        and not revision.plan.cycle.external_decisions
        and final_stage_recorder(revision, revision.submitted_by, revision.decision_recorder) is None
    ):
        warning = final_body_message(revision.plan)
        if managers(request.user, revision.plan.cycle):
            warning_link = {
                "url": reverse("management:planning-authority", args=[revision.plan_id])
                + "?"
                + urlencode({"revision": revision.pk, "next": request.get_full_path()}),
                "label": gettext("Final approving authority"),
            }
        else:
            warning += " " + gettext(
                "Return the draft so that the coordination (%(owner)s) changes it before resubmitting."
            ) % {"owner": person_label(revision.plan.cycle.owner)}
    if request.method == "POST" and form.is_valid():
        values = form.cleaned_data
        try:
            decided_revision = decide_plan_revision(
                revision,
                request.user,
                outcome=values["outcome"],
                reference=values["reference"],
                decided_on=values["decided_on"],
                opinion=values["opinion"],
                upload=values.get("evidence"),
                evidence_url=values.get("evidence_url", ""),
                expected_state=values["expected_state"],
            )
        except ValidationError as exc:
            form.add_error(None, _error_message(exc))
        else:
            messages.success(
                request,
                gettext("Revision approved.")
                if decided_revision.state == ICTPlanRevisionState.APPROVED
                else gettext("Decision recorded."),
            )
            return redirect(
                _planning_cycle_tab_url(request, revision.plan.cycle_id, "approvals", revision=revision)
            )
    return render(
        request,
        "management/form.html",
        {
            "form": form,
            "title": gettext("Deliberation of %(plan)s — %(stage)s (%(step)s of 2)")
            % {
                "plan": revision.plan.code,
                "stage": deliberation_stage(revision),
                "step": 1 if revision.state == ICTPlanRevisionState.APPRAISAL else 2,
            },
            "cancel_url": _planning_cycle_tab_url(
                request, revision.plan.cycle_id, "approvals", revision=revision
            ),
            "navigation_cycle": revision.plan.cycle,
            "navigation_plan": revision.plan,
            "decision_summary": summary,
            "tactical_notices": tactical_supersession_notices(revision, request.user, revision.plan.cycle),
            "form_warning": warning,
            "form_warning_link": warning_link,
            "description": gettext(
                "Approving this strategy revision reassesses these tactical plans: {plans}"
            ).format(
                plans=", ".join(
                    revision.plan.cycle.plans.filter(
                        kind="TACTICAL",
                        # Any version of the strategy: a plan kept in force may follow an older one.
                        revisions__strategic_plan_revision__plan=revision.plan,
                        revisions__state__in=["DRAFT", "RETURNED", "APPRAISAL", "REVIEW", "APPROVED"],
                    )
                    .distinct()
                    .values_list("code", flat=True)
                )
            )
            if revision.plan.kind == ICTPlanKind.STRATEGIC and revision.predecessor_id
            else "",
        },
    )


@capabilities_required(CapabilityCode.PLANNING_MANAGE, action="publish")
@require_POST
def planning_plan_withdraw(request: HttpRequest, pk) -> HttpResponse:
    revision = get_object_or_404(ICTPlanRevision.objects.select_related("plan__cycle"), pk=pk)
    try:
        withdraw_plan_revision(revision, request.user, reason=request.POST.get("reason", ""))
        messages.success(
            request, gettext("Draft withdrawn from deliberation: {value0}").format(value0=revision.plan.code)
        )
    except ValidationError as exc:
        messages.error(request, _error_message(exc))
    return redirect(_planning_cycle_tab_url(request, revision.plan.cycle_id, "approvals", revision=revision))


@capabilities_required(CapabilityCode.PLANNING_MANAGE, action="create")
def planning_clone_annual(request: HttpRequest, pk) -> HttpResponse:
    cycle = get_object_or_404(PlanningCycle, pk=pk)
    ensure_cycle_manager(request.user, cycle)

    class AnnualForm(forms.Form):
        coordinated = forms.BooleanField(
            required=False,
            label=gettext("Review strategy and tactical plans together"),
            help_text=gettext(
                "Opens the tactical plans' drafts too, so they follow the new strategy. The tactical plans in "
                "force stay in force until their new revisions are approved, as long as the new strategy keeps "
                "what they detail; the approval warns beforehand about any it no longer covers."
            ),
        )
        starts_on = forms.DateField(
            label=gettext("Start of new collection"),
            widget=forms.DateInput(format="%Y-%m-%d", attrs={"type": "date", "class": "ui-input"}),
        )
        ends_on = forms.DateField(
            label=gettext("End of new collection"),
            widget=forms.DateInput(format="%Y-%m-%d", attrs={"type": "date", "class": "ui-input"}),
        )

    form = AnnualForm(
        request.POST or None,
        initial={
            "starts_on": timezone.localdate(),
            "ends_on": timezone.localdate() + timedelta(days=30),
            # An in-force tactical plan follows the new strategy only through its own draft (R9-PLAN-02).
            "coordinated": cycle.plans.filter(
                kind=ICTPlanKind.TACTICAL, current_revision__isnull=False
            ).exists(),
        },
    )
    from governance.services.planning import plan_revisions_in_progress, revision_in_progress_message
    from governance.services.planning_workspace import cycle_url

    # The review refuses to start over a plan revision in progress: say which, before Save (R9-PLAN-01).
    pending = [
        Issue(
            revision_in_progress_message(revision),
            url=cycle_url(cycle, "plan", revision=revision, section="approvals"),
        )
        for revision in plan_revisions_in_progress(cycle)
    ]
    if request.method == "POST" and pending:
        # Save is disabled meanwhile; a POST anyway is refused with the same message (R10-PLAN-03).
        form.add_error(None, " ".join(pending))
    elif request.method == "POST" and form.is_valid():
        try:
            foundation, revisions = clone_annual_cycle(
                cycle,
                request.user,
                campaign_starts_on=form.cleaned_data["starts_on"],
                campaign_ends_on=form.cleaned_data["ends_on"],
                coordinated=form.cleaned_data["coordinated"],
            )
        except ValidationError as exc:
            form.add_error(None, _error_message(exc))
        else:
            messages.success(request, gettext("Annual review initiated with preserved lineage."))
            strategic = next(
                (r for r in revisions if r.plan.kind in {ICTPlanKind.STRATEGIC, ICTPlanKind.CONSOLIDATED}),
                None,
            )
            return redirect(
                _planning_cycle_tab_url(
                    request, cycle.pk, "preparation", revision=strategic, foundation=foundation
                )
            )
    sources = "; ".join(
        gettext(
            "{value0}: revision {value1}, duration from {value2} to {value3}, planned revision from {value4}"
        ).format(
            value0=f"{p.code}",
            value1=f"{p.current_revision.revision}",
            value2=localized_date(p.current_revision.start_date),
            value3=localized_date(p.current_revision.end_date),
            value4=localized_date(p.current_revision.next_review),
        )
        for p in cycle.plans.select_related("current_revision")
        if p.current_revision
    )
    return render(
        request,
        "management/form.html",
        {
            "form": form,
            "title": gettext_lazy("Start annual review"),
            "description": gettext("Origin: {value0}.").format(value0=f"{sources}")
            + " "
            + gettext(
                "Changing the preparation repeats its three approvals; changing the diagnosis repeats "
                "the inventory and plan approvals. Unchanged content can reuse the previous decision."
            ),
            "cancel_url": _planning_cycle_tab_url(request, cycle.pk, "overview"),
            "navigation_cycle": cycle,
            "planning_gate": {
                "title": gettext("Plan revisions in progress"),
                "issues": pending,
                "contacts": None,
            }
            if pending
            else None,
            "submit_blocked": bool(pending),
        },
    )


@capabilities_required(CapabilityCode.PLANNING_MANAGE, action="import")
def planning_legacy_plan_register(request: HttpRequest, plan_pk) -> HttpResponse:
    from governance.services.planning_workspace import recorders

    plan = get_object_or_404(ICTPlan.objects.select_related("cycle__final_body"), pk=plan_pk)
    ensure_cycle_manager(request.user, plan.cycle)
    form = PlanningLegacyPlanForm(
        request.POST or None,
        request.FILES or None,
        recorder_queryset=get_user_model().objects.filter(
            pk__in=[user.pk for user in recorders(request.user, plan.cycle, plan.cycle.final_body)]
        ),
        external=plan.cycle.external_decisions,
        strategic_queryset=ICTPlanRevision.objects.filter(
            plan__cycle=plan.cycle,
            plan__kind="STRATEGIC",
            state=ICTPlanRevisionState.APPROVED,
        ),
    )
    if plan.kind != ICTPlanKind.TACTICAL:
        form.fields["strategic_plan_revision"].widget = form.fields["strategic_plan_revision"].hidden_widget()
    if request.method == "POST" and form.is_valid():
        values = form.cleaned_data
        try:
            revision = register_legacy_plan(
                plan,
                request.user,
                recorder=values["recorder"],
                start_date=values["start_date"],
                end_date=values["end_date"],
                next_review=values["next_review"],
                presentation=values["presentation"],
                introduction=values["introduction"],
                strategic_plan_revision=values.get("strategic_plan_revision"),
                reference=values["reference"],
                decided_on=values["decided_on"],
                opinion=values["opinion"],
                decision_upload=values.get("decision_evidence"),
                decision_evidence_url=values.get("decision_evidence_url", ""),
                signed_upload=values["signed_pdf"],
                public=values["public"],
            )
        except ValidationError as exc:
            form.add_error(None, _error_message(exc))
        else:
            messages.success(request, gettext("Recorded historical plan with unchangeable content."))
            return redirect(_planning_cycle_tab_url(request, plan.cycle_id, "versions", revision=revision))
    return render(
        request,
        "management/form.html",
        {
            "form": form,
            "title": format_lazy(gettext_lazy("Record history of {value0}"), value0=f"{plan.code}"),
            "cancel_url": _planning_cycle_tab_url(request, plan.cycle_id, "versions", plan=plan),
            "navigation_cycle": plan.cycle,
            "navigation_plan": plan,
        },
    )


@capabilities_required(CapabilityCode.PLANNING_MANAGE, action="import")
def planning_artifact_upload(request: HttpRequest, revision_pk) -> HttpResponse:
    revision = get_object_or_404(ICTPlanRevision.objects.select_related("plan__cycle"), pk=revision_pk)
    form = PlanningSignedArtifactForm(request.POST or None, request.FILES or None)
    if request.method == "POST" and form.is_valid():
        try:
            upload_signed_artifact(
                revision,
                request.user,
                kind=form.cleaned_data["kind"],
                upload=form.cleaned_data["file"],
            )
        except ValidationError as exc:
            form.add_error(None, _error_message(exc))
        else:
            messages.success(request, gettext("Signed counterpart attached."))
            return redirect(
                _planning_cycle_tab_url(request, revision.plan.cycle_id, "versions", revision=revision)
            )
    return render(
        request,
        "management/form.html",
        {
            "form": form,
            "title": gettext_lazy("Attach signed plan"),
            "cancel_url": _planning_cycle_tab_url(
                request, revision.plan.cycle_id, "versions", revision=revision
            ),
            "navigation_cycle": revision.plan.cycle,
            "navigation_plan": revision.plan,
        },
    )


@capabilities_required(CapabilityCode.PLANNING_MANAGE, action="publish")
@require_POST
def planning_artifact_withdraw(request: HttpRequest, pk) -> HttpResponse:
    artifact = get_object_or_404(PlanningArtifact.objects.select_related("plan_revision__plan__cycle"), pk=pk)
    try:
        withdraw_artifact(artifact, request.user, reason=request.POST.get("reason", ""))
        messages.success(request, gettext("Artifact removed; bytes and checksum were preserved."))
    except ValidationError as exc:
        messages.error(request, _error_message(exc))
    return redirect(
        _planning_cycle_tab_url(
            request, artifact.plan_revision.plan.cycle_id, "versions", revision=artifact.plan_revision
        )
    )


@login_required
def planning_artifact_download(request: HttpRequest, pk) -> HttpResponse:
    artifact = get_object_or_404(
        PlanningArtifact.objects.select_related("plan_revision__plan__cycle"),
        pk=pk,
        state="READY",
    )
    cycle = artifact.plan_revision.plan.cycle
    if not can_view_cycle(request.user, cycle):
        raise PermissionDenied
    unit_ids = (
        {""}
        if cycle.scope == PlanningScope.INSTITUTIONAL
        else {str(value) for value in cycle.covered_units.values_list("pk", flat=True)}
    )
    if not unit_ids or not all(
        has_action_capability(
            request.user,
            CapabilityCode.PLANNING_MANAGE,
            "export",
            unit_id=unit_id,
        )
        for unit_id in unit_ids
    ):
        raise PermissionDenied
    if artifact.kind in {
        PlanningArtifactKind.GENERATED_INTERNAL,
        PlanningArtifactKind.SIGNED_INTERNAL,
    } and not can_view_cycle(request.user, cycle, restricted=True):
        raise PermissionDenied(gettext("The full internal PDF contains restricted items."))
    if artifact.kind in {PlanningArtifactKind.GENERATED_INTERNAL, PlanningArtifactKind.SIGNED_INTERNAL}:
        from governance.services.planning_assurance import can_read_evidence
        from governance.services.planning_tactical import visible_renewal_snapshot

        renewals = artifact.plan_revision.snapshot.get("restricted", {}).get("renewals", [])
        if not can_read_evidence(request.user, artifact.plan_revision) or len(
            visible_renewal_snapshot(renewals, request.user)
        ) != len(renewals):
            raise PermissionDenied(gettext("The full internal PDF contains restricted items."))
    response = FileResponse(artifact.file.open("rb"), content_type="application/pdf")
    response["Content-Disposition"] = content_disposition_header(True, artifact.filename)
    response["X-Content-Type-Options"] = "nosniff"
    return response


@login_required
def planning_decision_evidence(request: HttpRequest, pk) -> HttpResponse:
    decision = get_object_or_404(PlanningDecision, pk=pk)
    cycle = (
        decision.foundation.cycle
        if decision.foundation_id
        else decision.plan_revision.plan.cycle
        if decision.plan_revision_id
        else decision.monitoring_period.plan_revision.plan.cycle
    )
    if not can_view_cycle(request.user, cycle, restricted=True):
        raise PermissionDenied(
            gettext("Full evidence requires access to the restricted content of the cycle.")
        )
    unit_ids = (
        {""}
        if cycle.scope == PlanningScope.INSTITUTIONAL
        else {str(value) for value in cycle.covered_units.values_list("pk", flat=True)}
    )
    if not unit_ids or not all(
        has_action_capability(
            request.user,
            CapabilityCode.PLANNING_MANAGE,
            "export",
            unit_id=unit_id,
        )
        for unit_id in unit_ids
    ):
        raise PermissionDenied
    if not decision.evidence:
        raise Http404(gettext("The decision has external evidence."))
    response = FileResponse(
        decision.evidence.open("rb"),
        as_attachment=True,
        filename=decision.evidence_name or "evidencia.pdf",
        content_type="application/pdf",
    )
    response["X-Content-Type-Options"] = "nosniff"
    response["Cache-Control"] = "private, no-store"
    return response


@login_required
def planning_monitoring_detail(request: HttpRequest, pk) -> HttpResponse:
    from governance.services.planning_workspace import monitoring_workspace

    period = get_object_or_404(
        PlanningMonitoringPeriod.objects.select_related("plan_revision__plan__cycle"),
        pk=pk,
        plan_revision__plan__cycle__in=scoped_planning_cycles(request.user),
    )
    return render(
        request,
        "management/planning_monitoring_detail.html",
        monitoring_workspace(period, request.user, mine=request.GET.get("mine") == "1"),
    )


_MONITORING_FORMS = {
    "objective": (
        PlanningObjectiveUpdate,
        PlanningObjectiveUpdateForm,
        "objective_version",
    ),
    "action": (PlanningActionUpdate, PlanningActionUpdateForm, "action"),
    "personnel": (PlanningPersonnelUpdate, PlanningPersonnelUpdateForm, "personnel_action"),
    "indicator": (
        PlanningIndicatorMeasurement,
        PlanningIndicatorMeasurementForm,
        "commitment",
    ),
    # Budget execution comes from the ledger; earlier manual reports remain as history.
    "risk": (PlanningRiskUpdate, PlanningRiskUpdateForm, "risk"),
}


@capabilities_required(
    CapabilityCode.PLANNING_MONITOR,
    CapabilityCode.PLANNING_CONTRIBUTE,
)
def planning_monitoring_update(request: HttpRequest, period_pk, kind: str, pk=None) -> HttpResponse:
    from governance.services.planning_workspace import monitoring_owner, monitoring_targets

    if kind not in _MONITORING_FORMS:
        raise Http404
    permission_action = "update" if pk else "create"
    if not any(
        has_action_capability(request.user, capability, permission_action)
        for capability in (
            CapabilityCode.PLANNING_MONITOR,
            CapabilityCode.PLANNING_CONTRIBUTE,
        )
    ):
        raise PermissionDenied
    period = get_object_or_404(
        PlanningMonitoringPeriod.objects.select_related("plan_revision__plan__cycle"),
        pk=period_pk,
        plan_revision__plan__cycle__in=scoped_planning_cycles(request.user),
    )
    model, form_class, target_field = _MONITORING_FORMS[kind]
    item = get_object_or_404(model, pk=pk, period=period) if pk else None
    return_url = _monitoring_return_url(request, period)
    revision = period.plan_revision
    if period.state not in {"OPEN", "RETURNED"}:
        raise PermissionDenied(gettext("This period is not open for updates."))
    if item is not None:
        target = getattr(item, target_field)
        if target.visibility == PlanningVisibility.RESTRICTED and not can_view_cycle(
            request.user, revision.plan.cycle, restricted=True
        ):
            raise PermissionDenied(gettext("The follow-up item is restricted."))
        owner_id = monitoring_owner(target, kind)
        ensure_monitor_contributor(
            request.user,
            revision.plan.cycle,
            owner_id=owner_id,
            action="update",
        )
    if kind == "indicator":
        commitments = monitoring_targets(
            period, kind, request.user, editable_only=True, action=permission_action
        ).select_related("indicator", "indicator__unit_of_measure")
        sees_restricted = can_view_cycle(request.user, revision.plan.cycle, restricted=True)
        if not sees_restricted:
            commitments = commitments.exclude(visibility=PlanningVisibility.RESTRICTED)
        existing_measurements = visible_indicator_measurements(
            approved_measurements_for_commitments(commitments, period),
            request.user,
        )
        if item is not None and item.measurement.state == MeasurementState.APPROVED:
            existing_measurements = IndicatorMeasurement.objects.filter(
                Q(pk__in=existing_measurements.values("pk")) | Q(pk=item.measurement_id)
            )
        initial = {"commitment": request.GET.get("target")} if request.GET.get("target") else None
        if initial and item is None and request.method == "GET":
            from governance.services.planning_tactical import suggested_measurement

            try:
                target = commitments.filter(pk=initial["commitment"]).first()
            except ValidationError:
                target = None
            if target:
                window_start, window_end = measurement_window(target, period)
                has_approved_measurement = existing_measurements.filter(
                    indicator_id=target.indicator_id,
                    period_start=window_start,
                    period_end=window_end,
                ).exists()
                if not has_approved_measurement:
                    suggestion = suggested_measurement(
                        target, period, user=request.user, restricted=sees_restricted
                    )
                    if suggestion:
                        initial.update(suggestion)
        if item is not None:
            initial = {
                "commitment": item.commitment,
                "narrative": item.narrative,
            }
            if item.measurement.state == MeasurementState.APPROVED:
                initial["existing_measurement"] = item.measurement
            else:
                initial.update(
                    {
                        "actual_value": item.measurement.actual_value,
                        "deduction_amount": item.measurement.deduction_amount,
                        "source_reference": item.measurement.source_reference,
                        "evidence_url": item.measurement.evidence_url,
                        "notes": item.measurement.notes,
                    }
                )
        form = form_class(request.POST if request.method == "POST" else None, initial=initial)
        form.fields["commitment"].queryset = commitments
        if item is not None:
            form.fields["commitment"].disabled = True
        form.fields["existing_measurement"].queryset = existing_measurements.select_related(
            "indicator", "indicator__unit_of_measure"
        )
        if request.method == "POST" and form.is_valid():
            values = form.cleaned_data
            try:
                set_planning_indicator_measurement(
                    period,
                    request.user,
                    commitment=values["commitment"],
                    existing_link=item,
                    existing_measurement=values.get("existing_measurement"),
                    actual_value=values.get("actual_value"),
                    deduction_amount=values.get("deduction_amount") or 0,
                    source_reference=values.get("source_reference", ""),
                    evidence_url=values.get("evidence_url", ""),
                    notes=values.get("notes", ""),
                    narrative=values.get("narrative", ""),
                )
            except (ValidationError, PermissionDenied) as exc:
                form.add_error(
                    None,
                    _error_message(exc) if isinstance(exc, ValidationError) else str(exc),
                )
            else:
                messages.success(request, gettext("Monitoring measurement recorded."))
                return redirect(return_url)
        return render(
            request,
            "management/form.html",
            {
                "form": form,
                "title": gettext_lazy("Indicator measurement"),
                "cancel_url": return_url,
                "navigation_cycle": revision.plan.cycle,
                "navigation_period": period,
                "navigation_period_label": _period_label(period),
            },
        )
    form = form_class(
        request.POST if request.method == "POST" else None,
        instance=item,
        initial={target_field: request.GET.get("target")}
        if item is None and request.GET.get("target")
        else None,
    )
    form.instance.period = period
    if kind == "action" and item is None and request.method == "GET" and request.GET.get("target"):
        from governance.services.planning_value import execution_evidence, linked_project_progress

        try:
            target = (
                monitoring_targets(period, kind, request.user, editable_only=True, action=permission_action)
                .filter(pk=request.GET["target"])
                .first()
            )
        except ValidationError:
            target = None
        if target:
            evidence = execution_evidence(request.user, target)
            from work.execution import has_nonproject_execution

            computed = None if has_nonproject_execution(target) else linked_project_progress(evidence)
            if computed is not None:
                form.initial["progress_percent"] = computed
                form.fields["progress_percent"].help_text = gettext(
                    "Calculated from the linked projects you can see, weighted by planned duration: "
                    "%(value)s%%. Confirm or explain the difference."
                ) % {"value": computed}
            if evidence:
                # The drafter's own editable text, so it is written in their language.
                form.initial["narrative"] = (
                    gettext("Delivery evidence for review:")
                    + "\n"
                    + "\n".join(
                        f"{row['project'].code}: {row['project'].get_status_display()} · {row['progress']}%"
                        for row in evidence
                    )
                )
    if "linked_risk" in form.fields:
        form.fields["linked_risk"].queryset = _scoped(GovernanceRisk.objects.all(), request)
        if not form.is_bound:
            _prefill_visible(form, request, ("linked_risk",))
            if item is not None and str(form.initial.get("linked_risk") or item.linked_risk_id) != str(
                item.linked_risk_id
            ):
                # The period report and evidence described the previous corporate risk.
                form.initial.update({"narrative": "", "evidence_url": ""})
    form.fields[target_field].queryset = monitoring_targets(
        period, kind, request.user, editable_only=True, action=permission_action
    )
    if kind == "risk" and item is None and not form.is_bound:
        # In a risk's planning journey (or with its corporate risk preselected), only plan risks
        # that correspond to it are offered: defaulting to an unrelated plan risk would record
        # the follow-up against the wrong object. With none, the field says where coverage is made.
        # Submitted choices are explicit: keep the authorized targets above when the posted
        # corporate risk differs from the context retained in the form's URL.
        journey = getattr(request, "grc_journey", None)
        source_id = (journey or {}).get("pk") or request.GET.get("linked_risk")
        try:
            source = form.fields["linked_risk"].queryset.filter(pk=source_id).first() if source_id else None
        except ValidationError:
            source = None
        if source is not None:
            corresponding = (
                form.fields[target_field]
                .queryset.filter(
                    Q(linked_risk=source)
                    | Q(action__governance_risks=source)
                    | Q(updates__linked_risk=source)
                )
                .distinct()
            )
            if request.GET.get("target"):
                # A coverage path chose this plan risk on purpose: do not silently present it as
                # corresponding when it is not; saving the update is what links the two risks.
                try:
                    chosen = form.fields[target_field].queryset.filter(pk=request.GET["target"]).first()
                except ValidationError:
                    chosen = None
                if chosen is not None and not corresponding.filter(pk=chosen.pk).exists():
                    form.fields[target_field].help_text = gettext(
                        "This plan risk is not linked to %(code)s yet. Saving this update links "
                        "them: only do so if %(plan)s really covers %(code)s."
                    ) % {"code": source.code, "plan": chosen}
            else:
                form.fields[target_field].queryset = corresponding
                if not corresponding.exists():
                    form.fields[target_field].help_text = gettext(
                        "No plan risk in this revision corresponds to %(code)s yet. "
                        "Add an action for it, or link it through a plan risk, from the risk's "
                        "planning coverage."
                    ) % {"code": source.code}
    if item is not None:
        form.fields[target_field].disabled = True
    if kind == "objective":
        form.configure_progress(period)
    if request.method == "POST" and form.is_valid():
        saved = form.save(commit=False)
        saved.period = period
        saved.updated_by = request.user
        target = form.cleaned_data[target_field]
        owner_id = monitoring_owner(target, kind)
        try:
            ensure_monitor_contributor(
                request.user,
                period.plan_revision.plan.cycle,
                owner_id=owner_id,
                action=permission_action,
            )
            saved.save()
            if kind == "risk":
                from governance.services.risk_planning import settle_after_update

                settle_after_update(saved)
        except (ValidationError, PermissionDenied) as exc:
            form.add_error(None, _error_message(exc) if isinstance(exc, ValidationError) else str(exc))
        else:
            messages.success(request, gettext("Provisional update recorded."))
            return redirect(return_url)
    return render(
        request,
        "management/form.html",
        {
            "form": form,
            "title": gettext_lazy("Monitoring update"),
            "cancel_url": return_url,
            "navigation_cycle": period.plan_revision.plan.cycle,
            "navigation_period": period,
            "navigation_period_label": _period_label(period),
        },
    )


@login_required
@require_POST
def planning_monitoring_carry_over(request: HttpRequest, pk) -> HttpResponse:
    from core.bulk import report_bulk
    from governance.services.planning_workspace import monitoring_targets

    period = get_object_or_404(
        PlanningMonitoringPeriod.objects.select_related("plan_revision__plan__cycle"), pk=pk
    )
    if not monitoring_targets(period, "action", request.user, editable_only=True, action="create").exists():
        raise PermissionDenied
    if period.state not in {"OPEN", "RETURNED"}:
        messages.error(request, gettext("The period does not accept updates."))
        return redirect(_monitoring_return_url(request, period))
    try:
        outcome = carry_over_action_updates(period, request.user)
    except ValidationError as exc:
        messages.error(request, _error_message(exc))
    else:
        if not outcome.succeeded and not outcome.failed:
            messages.info(request, gettext("No pending action has an approved update to carry over."))
        report_bulk(request, outcome, label=lambda action: action.code)
    return redirect(_monitoring_return_url(request, period))


@capabilities_required(CapabilityCode.PLANNING_MONITOR, action="publish")
@require_POST
def planning_monitoring_submit(request: HttpRequest, pk) -> HttpResponse:
    period = get_object_or_404(
        PlanningMonitoringPeriod.objects.select_related("plan_revision__plan__cycle"), pk=pk
    )
    form = PlanningRecorderForm(
        request.POST,
        queryset=get_user_model().objects.filter(is_active=True),
    )
    lessons_learned = request.POST.get("lessons_learned")
    try:
        if not form.is_valid():
            # There is no submission to freeze, but keep the typed draft.
            if lessons_learned is not None:
                save_monitoring_lessons(period, request.user, lessons_learned)
            raise ValidationError(_form_error_message(form))
        submit_monitoring_period(
            period, request.user, form.cleaned_data["recorder"], lessons_learned=lessons_learned
        )
        messages.success(request, gettext("Consolidated report sent to the committee."))
    except ValidationError as exc:
        messages.error(request, _error_message(exc))
    return redirect(_monitoring_return_url(request, period))


@login_required
def planning_monitoring_decide(request: HttpRequest, pk) -> HttpResponse:
    period = get_object_or_404(
        PlanningMonitoringPeriod.objects.select_related("plan_revision__plan__cycle"), pk=pk
    )
    if not _planning_has_scope(
        request.user,
        period.plan_revision.plan.cycle,
        CapabilityCode.PLANNING_MANAGE
        if period.plan_revision.plan.cycle.external_decisions
        else CapabilityCode.PLANNING_APPROVE,
    ):
        raise PermissionDenied
    form = PlanningDecisionForm(
        request.POST or None,
        request.FILES or None,
        external=period.plan_revision.plan.cycle.external_decisions,
    )
    if request.method == "POST" and form.is_valid():
        values = form.cleaned_data
        try:
            decide_monitoring_period(
                period,
                request.user,
                outcome=values["outcome"],
                reference=values["reference"],
                decided_on=values["decided_on"],
                opinion=values["opinion"],
                upload=values.get("evidence"),
                evidence_url=values.get("evidence_url", ""),
            )
        except ValidationError as exc:
            form.add_error(None, _error_message(exc))
        else:
            messages.success(request, gettext("Monitoring decision recorded."))
            return redirect(_monitoring_return_url(request, period))
    return render(
        request,
        "management/form.html",
        {
            "form": form,
            "title": gettext_lazy("Monitoring decision"),
            "cancel_url": _monitoring_return_url(request, period),
            "navigation_cycle": period.plan_revision.plan.cycle,
            "navigation_period": period,
            "navigation_period_label": _period_label(period),
        },
    )


@capabilities_required(CapabilityCode.PLANNING_MANAGE, action="update")
@require_POST
def planning_need_defer_below(request, revision_pk):
    from core.bulk import report_bulk
    from governance.services.planning_workspace import visible

    revision = get_object_or_404(
        ICTPlanRevision.objects.select_related("plan__cycle", "foundation"), pk=revision_pk
    )
    ensure_cycle_manager(request.user, revision.plan.cycle, action="update")
    campaign = getattr(revision.foundation, "need_campaign", None)
    try:
        rank = int(request.POST.get("rank", ""))
    except ValueError:
        messages.error(request, gettext("Enter the rank of the cut-off line."))
    else:
        needs = (
            visible(campaign.needs.prefetch_related("scores__criterion"), request.user, revision.plan.cycle)
            if campaign
            else []
        )
        try:
            outcome = defer_needs_below_rank(
                revision, request.user, rank=rank, reason=request.POST.get("reason", ""), needs=needs
            )
        except ValidationError as exc:
            messages.error(request, _error_message(exc))
        else:
            if not outcome.succeeded and not outcome.failed:
                messages.info(request, gettext("No undecided need is ranked below this position."))
            report_bulk(request, outcome, label=lambda need: need.code)
    return redirect(_planning_cycle_tab_url(request, revision.plan.cycle_id, "actions", revision=revision))


@capabilities_required(CapabilityCode.PLANNING_MANAGE, action="update")
@require_POST
def planning_need_disposition(request, revision_pk, need_pk):
    revision = get_object_or_404(ICTPlanRevision, pk=revision_pk)
    need = get_object_or_404(PlanningNeed, pk=need_pk)
    try:
        set_need_disposition(
            revision,
            need,
            request.user,
            state=request.POST.get("state", ""),
            reason=request.POST.get("reason", ""),
        )
        messages.success(request, gettext("Disposition recorded."))
    except ValidationError as exc:
        messages.error(request, _error_message(exc))
    return redirect(_planning_cycle_tab_url(request, revision.plan.cycle_id, "actions", revision=revision))


@login_required
def planning_revision_spreadsheet(request: HttpRequest, revision_pk, kind: str) -> HttpResponse:
    """XLSX of one of a plan revision's annexes: needs inventory, action, personnel, budget or risk plan."""
    from governance.services import planning_spreadsheets as sheets

    builders = {
        "inventory": sheets.inventory_workbook,
        "actions": sheets.action_plan_workbook,
        "personnel": sheets.personnel_plan_workbook,
        "budget": sheets.budget_plan_workbook,
        "risks": sheets.risk_plan_workbook,
    }
    if kind not in builders:
        raise Http404
    revision = get_object_or_404(
        ICTPlanRevision.objects.select_related("plan__cycle", "foundation"),
        pk=revision_pk,
        plan__cycle__in=scoped_planning_cycles(request.user),
    )
    if not sheets.can_export_planning(request.user, plan=revision.plan):
        raise PermissionDenied(gettext("You are not allowed to export planning spreadsheets."))
    content = builders[kind](revision, request.user)
    AuditEvent.append(
        action="EXPORT",
        object_type="governance.ictplanrevision",
        object_id=str(revision.pk),
        actor=request.user,
        metadata={"spreadsheet": kind},
    )
    response = HttpResponse(
        content, content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    )

    filename = f"govtic-{revision.plan.code}-r{revision.revision}-{kind}.xlsx"
    response["Content-Disposition"] = content_disposition_header(True, filename)
    return response


class PlanningNeedImportForm(forms.Form):
    file = forms.FileField(
        label=gettext_lazy("CSV file"),
        help_text=gettext_lazy(
            "UTF-8, separated by ; or ,. Columns: code, unit (unit code), category, title, description, "
            "justification, expected_outcome. Needs are created as your drafts; any invalid line rejects "
            "the whole file."
        ),
    )

    def clean_file(self):
        from governance.services.planning_spreadsheets import MAX_IMPORT_BYTES

        upload = self.cleaned_data["file"]
        if upload.size > MAX_IMPORT_BYTES:
            raise ValidationError(gettext("The file is too large. Split it into smaller files."))
        return upload


@login_required
def planning_need_import(request: HttpRequest, campaign_pk) -> HttpResponse:
    from governance.services.planning_spreadsheets import import_draft_needs

    campaign = get_object_or_404(
        PlanningNeedCampaign.objects.select_related("foundation__cycle"),
        pk=campaign_pk,
        foundation__cycle__in=scoped_planning_cycles(request.user),
    )
    if not need_contributor_units(request.user, campaign).exists():
        raise PermissionDenied(gettext("You can't contribute to this campaign."))
    cancel_url = _planning_cycle_tab_url(
        request, campaign.foundation.cycle_id, "needs", foundation=campaign.foundation
    )
    form = PlanningNeedImportForm(request.POST or None, request.FILES or None)
    if request.method == "POST" and form.is_valid():
        try:
            created = import_draft_needs(campaign, request.user, form.cleaned_data["file"].read())
        except (ValidationError, PermissionDenied) as exc:
            for message in exc.messages if isinstance(exc, ValidationError) else [str(exc)]:
                form.add_error(None, message)
        else:
            messages.success(
                request, gettext("{value0} needs imported as drafts.").format(value0=len(created))
            )
            return redirect(cancel_url)
    return render(
        request,
        "management/form.html",
        {
            "form": form,
            "title": gettext_lazy("Import needs"),
            "cancel_url": cancel_url,
            "navigation_cycle": campaign.foundation.cycle,
        },
    )


@login_required
def planning_need_scores(request: HttpRequest, campaign_pk) -> HttpResponse:
    """Score every accepted need against every criterion on one grid."""
    from core.bulk import report_bulk, run_bulk
    from governance.services.planning_workspace import visible

    campaign = get_object_or_404(
        PlanningNeedCampaign.objects.select_related("foundation__cycle"),
        pk=campaign_pk,
        foundation__cycle__in=scoped_planning_cycles(request.user),
    )
    cycle = campaign.foundation.cycle
    ensure_cycle_manager(request.user, cycle, action="execute")
    # Every criterion is a column: a need can only be scored on all of them (names aren't sensitive).
    criteria = list(campaign.foundation.priority_criteria.order_by("sort_order", "code"))
    accepted = campaign.needs.filter(state=PlanningNeedState.ACCEPTED)

    def load_needs():
        return list(
            visible(accepted.select_related("unit").prefetch_related("scores"), request.user, cycle).order_by(
                "code"
            )
        )

    needs = load_needs()
    posted = request.POST if request.method == "POST" else None
    if posted is not None:

        def values_for(need):
            return {
                criterion.code: (
                    int(posted.get(f"score_{need.pk}_{criterion.code}", "") or -1),
                    posted.get(f"rationale_{need.pk}_{criterion.code}", ""),
                )
                for criterion in criteria
            }

        def changed(need):
            # Only rows the user touched are saved, so untouched rows keep their author and history.
            saved = {score.criterion_id: score for score in need.scores.all()}
            for criterion in criteria:
                value = posted.get(f"score_{need.pk}_{criterion.code}", "").strip()
                rationale = posted.get(f"rationale_{need.pk}_{criterion.code}", "")
                score = saved.get(criterion.pk)
                if (value, rationale) != ((str(score.value), score.rationale) if score else ("", "")):
                    return True
            return False

        filled = [need for need in needs if changed(need)]

        def score(need):
            try:
                values = values_for(need)
            except ValueError:
                raise ValidationError(gettext("Scores must be whole numbers from 0 to 5.")) from None
            return score_need(need, request.user, values)

        outcome = run_bulk(filled, score)
        report_bulk(request, outcome, label=lambda need: need.code)
        if not outcome.failed:
            query = request.GET.urlencode()
            target = reverse("management:planning-need-scores", args=[campaign.pk])
            return redirect(f"{target}?{query}" if query else target)
        # Failed rows stay on screen with what was typed; saved rows show as saved.
        needs = load_needs()
    rows = []
    for need in needs:
        saved = {score.criterion_id: score for score in need.scores.all()}
        cells = []
        for criterion in criteria:
            score = saved.get(criterion.pk)
            value = posted.get(f"score_{need.pk}_{criterion.code}") if posted is not None else None
            rationale = posted.get(f"rationale_{need.pk}_{criterion.code}") if posted is not None else None
            cells.append(
                {
                    "criterion": criterion,
                    "value": value if value is not None else (score.value if score else ""),
                    "rationale": rationale if rationale is not None else (score.rationale if score else ""),
                }
            )
        rows.append({"need": need, "cells": cells, "complete": len(saved) == len(criteria)})
    return render(
        request,
        "management/planning_need_scores.html",
        {
            "campaign": campaign,
            "criteria": criteria,
            "rows": rows,
            "unscored": sum(1 for row in rows if not row["complete"]),
            "hidden_needs": accepted.count() - len(needs),
            "editable": campaign.state
            in {PlanningNeedCampaignState.CLOSED, PlanningNeedCampaignState.CONSOLIDATED}
            and campaign.foundation.state
            in {PlanningFoundationState.DIAGNOSIS_DRAFT, PlanningFoundationState.INVENTORY_RETURNED},
            "back_url": _planning_cycle_tab_url(request, cycle.pk, "needs", foundation=campaign.foundation),
            "navigation_cycle": cycle,
        },
    )


@login_required
def planning_coverage_request(request, kind, pk):
    from core.module_access import require_modules
    from core.permissions import authorized_queryset
    from governance.models import ContinuityPlan, PerformanceIndicator
    from governance.services.risk_planning import _coverage_subject, request_planning_coverage, subject_link
    from work.permissions import project_queryset_for_user

    target_spec = {
        "indicator": (
            "indicators",
            lambda: authorized_queryset(PerformanceIndicator.objects.all(), request.user),
        ),
        "project": ("projects", lambda: project_queryset_for_user(request.user, detail=True)),
        "continuity_plan": (
            "continuity",
            lambda: authorized_queryset(ContinuityPlan.objects.all(), request.user),
        ),
    }.get(kind)
    if target_spec is None:
        raise Http404
    module_key, queryset_factory = target_spec
    require_modules(request, module_key)
    subject = get_object_or_404(queryset_factory(), pk=pk)
    kwargs = {kind: subject}
    if not _coverage_subject(request.user, None, None, **kwargs)[1]:
        raise PermissionDenied
    form = forms.Form(request.POST or None)
    form.fields["reason"] = forms.CharField(
        label=gettext("Requested adjustment"),
        help_text=gettext(
            "Describe the link needed and its purpose. Planning will group it in a revision; formal deliberation remains required."
        ),
        widget=forms.Textarea(attrs={"class": "ui-input", "rows": 3}),
    )
    target = subject_link(**kwargs)
    if request.method == "POST" and form.is_valid():
        try:
            request_planning_coverage(request.user, **kwargs, reason=form.cleaned_data["reason"])
        except ValidationError as exc:
            form.add_error(None, "; ".join(exc.messages))
        else:
            messages.success(
                request,
                gettext(
                    "Adjustment requested. Follow its status on the source record; you will be notified when coverage is effective."
                ),
            )
            return redirect(target)
    return render(
        request,
        "management/form.html",
        {
            "form": form,
            "title": gettext("Request planning adjustment"),
            "eyebrow": str(subject),
            "cancel_url": target,
        },
    )
