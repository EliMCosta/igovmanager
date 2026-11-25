"""Demands and outcomes workspace using the existing management form components."""

from django import forms
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ObjectDoesNotExist, PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.db import models
from django.db.models import Q
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import resolve, reverse
from django.utils import timezone
from django.utils.html import format_html
from django.utils.http import url_has_allowed_host_and_scheme
from django.utils.text import capfirst
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy
from django.views.decorators.http import require_POST

from core.list_filters import (
    PAGE_SIZE,
    choice_filter,
    filter_options,
    filter_values,
    list_filter_context,
    search_filter,
)
from core.localization import display_value
from core.models import CapabilityCode
from core.permissions import has_action_capability
from core.unit_scope import authorization_only
from governance import models as m
from governance.forms import StyledModelForm
from governance.management_views.common import _limit_form_units
from governance.services import planning_value as services
from governance.services.planning_access import awaiting_triage, scoped_planning_cycles
from governance.services.planning_solutions import COMPLETE_ANALYSIS_APPROACHES

FIELD_LABELS = {
    "unit": gettext_lazy("Unit"),
    "owner": gettext_lazy("Outcome owner"),
    "requester": gettext_lazy("Requester"),
    "category": gettext_lazy("Category"),
    "visibility": gettext_lazy("Visibility"),
    "value_stream": gettext_lazy("Value stream"),
    "institutional_objective": gettext_lazy("Organizational objective"),
    "service": gettext_lazy("Service"),
    "process": gettext_lazy("Process"),
    "processes": gettext_lazy("Processes"),
    "services": gettext_lazy("Services"),
    "capabilities": gettext_lazy("Enabling capabilities"),
    "state": gettext_lazy("Status"),
    "demand": gettext_lazy("Demand"),
    "approach": gettext_lazy("Approach"),
    "initial_cost": gettext_lazy("Initial cost"),
    "annual_running_cost": gettext_lazy("Annual running cost"),
    "fiscal_year": gettext_lazy("Fiscal year"),
    "contract": gettext_lazy("Contract"),
    "triage": gettext_lazy("Triage"),
    "triage_reason": gettext_lazy("Triage rationale"),
    "triage_task": gettext_lazy("Triage task"),
    "triage_improvement": gettext_lazy("Service improvement"),
    "triage_project": gettext_lazy("Existing initiative"),
    "triage_service": gettext_lazy("Responsible service"),
    "migration_cost": gettext_lazy("Migration cost"),
    "retirement_cost": gettext_lazy("Retirement cost"),
    # Solution relations without a verbose name would show their untranslated field names.
    "needs": gettext_lazy("Needs"),
    "goals": gettext_lazy("Goals"),
}


class CommandForm(forms.Form):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for field in self.fields.values():
            field.widget.attrs.setdefault(
                "class", "ui-select" if isinstance(field.widget, forms.Select) else "ui-input"
            )


def definition(kind):
    if kind not in services.RESOURCES:
        raise Http404
    return services.RESOURCES[kind]


def url(kind, pk=None):
    return (
        reverse("management:planning-value-detail", args=[kind, pk])
        if pk
        else reverse("management:planning-value-list", args=[kind])
    )


@login_required
def workspace(request, kind="needs"):
    model, title = definition(kind)
    if not any(
        has_action_capability(request.user, cap, "read")
        for cap in (CapabilityCode.PLANNING_MANAGE, CapabilityCode.PLANNING_CONTRIBUTE)
    ):
        raise PermissionDenied
    rows = services.visible(request.user, model)
    query = request.GET.get("q", "").strip()
    if query:
        rows = rows.filter(title__icontains=query)
    if kind == "needs":
        if request.GET.get("focus") == "restricted-triage":
            rows = services.restricted_triage_demands(request.user, rows)
        state = request.GET.get("state", "")
        if state:
            rows = rows.filter(
                state__in=filter_values(
                    request.GET,
                    "state",
                    allowed=m.PlanningDemand._meta.get_field("state").choices
                    and [value for value, _ in m.PlanningDemand._meta.get_field("state").choices],
                )
            )
        triage = request.GET.get("triage", "")

        def filter_triage(rows, value):
            if value == "PENDING":
                return awaiting_triage(rows)
            return rows.filter(triage=value) if value else rows

        rows = filter_options(
            rows,
            request.GET,
            "triage",
            triage,
            filter_triage,
            allowed=[value for value, _ in m.PlanningDemand._meta.get_field("triage").choices],
        )
        cycle = request.GET.get("cycle")
        if cycle:
            try:
                # The cycle is a filter value: authorize it, but don't drop institutional cycles
                # because the list's analysis scope shows local content.
                with authorization_only(request.user):
                    cycle = get_object_or_404(scoped_planning_cycles(request.user), pk=cycle)
            except ValidationError as exc:
                raise Http404 from exc
            rows = rows.filter(plan_entries__campaign__foundation__cycle=cycle).distinct()
        rows = rows.select_related("owner", "unit", "value_stream")
    elif kind in {"solutions", "streams"}:
        rows = rows.select_related("unit", "owner")
    elif kind in {"procurements", "options"}:
        rows = rows.select_related("demand__unit", "demand__owner")
    elif kind == "lots":
        rows = rows.select_related("procurement__demand__unit", "procurement__demand__owner")
    page = Paginator(rows, PAGE_SIZE).get_page(request.GET.get("page"))
    states = m.PlanningDemand._meta.get_field("state").choices
    selected_state = request.GET.get("state", "") if kind == "needs" else ""
    controls = [search_filter("q", _("Search"), query)]
    triages = m.PlanningDemand._meta.get_field("triage").choices
    selected_triage = request.GET.get("triage", "") if kind == "needs" else ""
    if kind == "needs":
        controls.append(choice_filter("state", _("Status"), selected_state, states))
        controls.append(choice_filter("triage", _("Triage"), selected_triage, triages))
        controls.append(
            choice_filter(
                "focus",
                _("Diagnosis"),
                request.GET.get("focus", ""),
                [
                    ("restricted-triage", _("Restricted demands awaiting access review")),
                ],
            )
        )
    return render(
        request,
        "management/planning_value_list.html",
        {
            "kind": kind,
            "title": title,
            "page_obj": page,
            **list_filter_context(
                clear_url=url(kind),
                total=page.paginator.count,
                filter_id="planning-value-filters",
                hidden={"cycle": request.GET.get("cycle", "")},
                controls=controls,
                active_labels=[
                    _("search: “{value0}”").format(value0=query) if query else None,
                    dict(states).get(selected_state, selected_state),
                    dict(triages).get(selected_triage, selected_triage),
                    _("Restricted demands awaiting access review")
                    if kind == "needs" and request.GET.get("focus") == "restricted-triage"
                    else None,
                ],
            ),
            "can_create": has_action_capability(request.user, CapabilityCode.PLANNING_MANAGE, "create")
            or (
                kind == "needs"
                and has_action_capability(request.user, CapabilityCode.PLANNING_CONTRIBUTE, "create")
            ),
        },
    )


@login_required
def edit(request, kind, pk=None):
    model, title = definition(kind)
    instance = get_object_or_404(services.visible(request.user, model), pk=pk) if pk else model()
    if pk:
        try:
            services.require(request.user, instance)
        except ValidationError as exc:
            messages.error(request, " ".join(exc.messages))
            if kind == "options" and instance.solution_id:
                return redirect(url("solutions", instance.solution_id))
            if kind == "lots":
                return redirect(url("procurements", instance.procurement_id))
            return redirect(url(kind, instance.pk))
    else:
        create_caps = (
            (CapabilityCode.PLANNING_MANAGE, CapabilityCode.PLANNING_CONTRIBUTE)
            if kind == "needs"
            else (CapabilityCode.PLANNING_MANAGE,)
        )
        if not any(has_action_capability(request.user, cap, "create") for cap in create_caps):
            raise PermissionDenied
    fields = [
        f.name
        for f in model._meta.fields
        if f.editable and not f.auto_created and f.name not in {"id", "created_at", "updated_at"}
    ] + [f.name for f in model._meta.many_to_many]
    if model is m.PlanningDemand:
        # What is asked first, who answers for it next, optional commitments last.
        order = [
            "title",
            "description",
            "justification",
            "expected_outcome",
            "category",
            "unit",
            "owner",
            "essential_requirements",
            "beneficiaries",
            "visibility",
        ]
        fields = order + [name for name in fields if name not in order]
    if model is m.PlanningSolutionOption:
        # The alternative is named first; transition costs sit with the other costs, partnership last.
        order = [
            "solution",
            "title",
            "approach",
            "description",
            "expected_benefit",
            "risks",
            "initial_cost",
            "annual_running_cost",
            "migration_cost",
            "retirement_cost",
            "person_days",
            "assumptions",
        ]
        fields = order + [name for name in fields if name not in order]
    widgets = {
        f.name: forms.DateInput(attrs={"type": "date"})
        for f in model._meta.fields
        if isinstance(f, models.DateField)
    }
    form_class = forms.modelform_factory(
        model, form=StyledModelForm, fields=fields, widgets=widgets, labels=FIELD_LABELS
    )
    initial = {}
    # A record created from its parent cancels back to that parent.
    parent_url = None
    try:
        if kind == "solutions":
            if not pk:  # initial overrides the instance: an edit keeps the accountable owner
                initial["owner"] = request.user.pk
                if request.GET.get("need"):  # "New solution" from a need without one (R8-PLAN-02)
                    initial["needs"] = [request.GET["need"]]
                    # Coordinated by the need's unit unless changed (R9-PLAN-05).
                    initial["unit"] = (
                        services.related(request.user, m.PlanningNeed)
                        .filter(pk=request.GET["need"])
                        .values_list("unit", flat=True)
                        .first()
                    )
            revision_id = (
                request.POST.get("plan_revision") or request.GET.get("revision") or instance.plan_revision_id
            )
            if revision_id:
                revision = get_object_or_404(
                    services.related(request.user, m.ICTPlanRevision), pk=revision_id
                )
                instance.plan_revision = revision
                initial["plan_revision"] = revision.pk
                if not pk:
                    from governance.services import planning_access
                    from governance.services.planning_workspace import cycle_url

                    parent_url = cycle_url(
                        revision.plan.cycle, "plan", revision=revision, section="solutions"
                    )
                    planning_access.team(request.user, revision, action="create")
                    try:
                        planning_access.editable(revision)
                    except ValidationError as exc:
                        messages.error(request, " ".join(exc.messages))
                        return redirect(parent_url)
        if kind == "options" and not pk:
            solution = get_object_or_404(
                services.visible(request.user, m.PlanningSolution), pk=request.GET.get("solution")
            )
            instance.solution = solution
            initial["solution"] = solution.pk
            parent_url = url("solutions", solution.pk)
            try:
                services.require(request.user, instance, "create")
            except ValidationError as exc:
                messages.error(request, " ".join(exc.messages))
                return redirect(parent_url)
    except ValidationError as exc:  # a malformed id in the query
        raise Http404 from exc
    if kind == "procurements" and not pk:
        try:
            demand = get_object_or_404(services.visible_demands(request.user), pk=request.GET.get("need"))
        except ValidationError as exc:
            raise Http404 from exc
        instance.demand = demand
        initial["demand"] = demand.pk
        parent_url = url("needs", demand.pk)
        services.require(request.user, instance, "create")
    if kind == "lots" and not pk:
        try:
            procurement = get_object_or_404(
                services.visible(request.user, m.PlanningProcurement), pk=request.GET.get("procurement")
            )
        except ValidationError as exc:
            raise Http404 from exc
        instance.procurement = procurement
        initial.update(procurement=procurement.pk, number=procurement.lots.count() + 1)
        parent_url = url("procurements", procurement.pk)
        services.require(request.user, instance, "create")
    form = form_class(request.POST or None, instance=instance, initial=initial)
    if kind == "needs":
        # Same wording as the demand detail page.
        for name in ("description", "justification"):
            form.fields[name].label = capfirst(model._meta.get_field(name).verbose_name)
    if kind == "needs" and not pk:
        form.instance.requester = request.user
        # model_to_dict already put owner=None in initial, so setdefault would not apply.
        form.initial["owner"] = request.user.pk
    for name, field in list(form.fields.items()):
        if name in FIELD_LABELS:
            field.label = FIELD_LABELS[name]
        if hasattr(field, "queryset"):
            model_field = model._meta.get_field(name)
            field.queryset = services.related(request.user, field.queryset.model).complex_filter(
                model_field.get_limit_choices_to()
            )
            previous_id = (
                getattr(instance, model_field.attname, None) if not model_field.many_to_many else None
            )
            if (
                pk
                and previous_id
                and name not in {"owner", "unit"}
                and not field.queryset.filter(pk=previous_id).exists()
            ):
                form.fields.pop(name)
    if "institutional_objective" in form.fields:
        # A bare code tells the requester nothing: show the title of the objective's latest version.
        titles = {}
        for objective_id, title in (
            m.InstitutionalObjectiveVersion.objects.filter(
                objective__in=form.fields["institutional_objective"].queryset
            )
            .order_by("-document_revision__created_at")
            .values_list("objective_id", "title")
        ):
            titles.setdefault(objective_id, title)
        form.fields["institutional_objective"].label_from_instance = lambda objective: (
            f"{objective.code} — {titles[objective.pk]}" if objective.pk in titles else objective.code
        )
    if "owner" in form.fields:
        from work.permissions import eligible_users

        # The accountable owner updates the record and verifies its outcome (planning contribution).
        form.fields["owner"].queryset = eligible_users(
            capability=CapabilityCode.PLANNING_CONTRIBUTE,
            action="create",
            include=[instance.owner_id],
        )
    if not pk:
        # The unit owns the new record, so offer only units where it may be created.
        writers = (CapabilityCode.PLANNING_MANAGE,)
        if model is m.PlanningDemand:
            writers += (CapabilityCode.PLANNING_CONTRIBUTE,)
        _limit_form_units(form, request.user, *writers, action="create")
        units = form.fields["unit"].queryset if "unit" in form.fields else None
        if units is not None and not form.initial.get("unit") and units.count() == 1:
            form.initial["unit"] = units.get().pk
    process_context = None
    if kind == "streams" and not pk and request.GET.get("process"):
        try:
            process_context = get_object_or_404(
                services.related(request.user, m.ITProcess), pk=request.GET["process"]
            )
        except ValidationError as exc:
            raise Http404 from exc
        if not has_action_capability(
            request.user, CapabilityCode.PLANNING_MANAGE, "create", unit_id=str(process_context.unit_id)
        ):
            raise PermissionDenied
        form.initial.update(
            processes=[process_context.pk], unit=process_context.unit_id, owner=request.user.pk
        )
        form.fields["processes"].disabled = True
    if kind == "procurements" and pk:
        # Contracting follows from the awarded lots, never from the form.
        allowed = {*m.PlanningProcurement.TRANSITIONS.get(instance.state, ())} - {"CONTRACTED"}
        form.fields["state"].choices = [
            choice for choice in form.fields["state"].choices if choice[0] in allowed | {instance.state}
        ]
    if kind == "procurements" and m.GovernanceSettings.load().require_procurement_documents:
        # Mark up front what Procurement.clean demands; ETP and TR become due at supplier selection.
        form.fields["dfd_url"].required = True
        for name in ("etp_url", "tr_url"):
            form.fields[name].required = form["state"].value() in {"SELECTION", "CONTRACTED"}
            form.fields[name].help_text = _("Required from supplier selection on.")
    for parent in ("demand", "procurement"):
        if parent in form.fields:
            form.fields[parent].disabled = True
    if pk and "unit" in form.fields:
        form.fields["unit"].disabled = True
    if kind == "solutions" and instance.plan_revision_id:
        form.fields["plan_revision"].disabled = True
        form.fields["needs"].queryset = form.fields["needs"].queryset.filter(
            campaign__foundation=instance.plan_revision.foundation, state="ACCEPTED"
        )
        form.fields["goals"].queryset = form.fields["goals"].queryset.filter(
            plan_revision__in=[instance.plan_revision_id, instance.plan_revision.strategic_plan_revision_id]
        )
    if kind == "options":
        # Each plan revision copies its solutions: the locked picker holds only this alternative's, and
        # names the revision of each copy (R4-PLAN-07).
        solution = form.fields["solution"]
        solution.queryset = solution.queryset.select_related("plan_revision__plan")
        if instance.solution_id:
            solution.disabled = True
            solution.queryset = solution.queryset.filter(pk=instance.solution_id)
        solution.label_from_instance = lambda item: f"{item} · {item.plan_revision}"
    if kind == "options":
        form.fields["approach"].help_text = _(
            "Building, procuring or partnering requires a complete analysis of the solution."
        )
    # New content goes into a revision still being drafted, never into an approved one.
    if "plan_revision" in form.fields and not form.fields["plan_revision"].disabled:
        form.fields["plan_revision"].queryset = form.fields["plan_revision"].queryset.filter(
            state__in=["DRAFT", "RETURNED"]
        )
    if kind == "solutions":
        # One help: the generic description speaks of an action.
        form.fields["needs"].description = _("Select the accepted needs this solution answers.")
        form.fields["needs"].help_text = ""
        form.fields["reconciliation"].help_text = _(
            "Required to submit the plan when the chosen alternative's estimate differs from its actions' budgets."
        )
        form.fields["analysis_level"].help_text = _(
            "Complete analysis is required when an alternative builds, procures or partners, and for "
            "significant architecture changes or high risk."
        )
    if (
        kind == "solutions"
        and request.method == "POST"
        and form.is_valid()
        and {"analysis_level", "high_risk", "significant_change"} & set(form.changed_data)
        and form.cleaned_data.get("analysis_level") != "COMPLETE"
        and (
            form.cleaned_data.get("high_risk")
            or form.cleaned_data.get("significant_change")
            # choice_issues judges the chosen alternative; before a choice, any that would need it.
            or (
                instance.selected_option.approach in COMPLETE_ANALYSIS_APPROACHES
                if instance.state == "SELECTED" and instance.selected_option_id
                else pk and instance.options.filter(approach__in=COMPLETE_ANALYSIS_APPROACHES).exists()
            )
        )
    ):
        # Say it while the depth is being chosen, not only when the alternative is selected.
        form.add_error(
            "analysis_level",
            _("New solutions, procurement, partnerships and significant changes require complete analysis."),
        )
    if request.method == "POST" and form.is_valid():
        was_selected = kind == "solutions" and instance.state == "SELECTED"
        try:
            record = services.save_record(request.user, instance, form.cleaned_data)
        except ValidationError as exc:
            form.add_error(None, "; ".join(exc.messages))
        else:
            messages.success(
                request,
                (_("Demand registered.") if not pk else _("Demand updated."))
                if kind == "needs"
                else _("Record saved."),
            )
            if (
                kind == "options"
                and record.approach in COMPLETE_ANALYSIS_APPROACHES
                and record.solution.analysis_level != "COMPLETE"
            ):
                messages.warning(
                    request,
                    _(
                        "This approach requires a complete analysis: set the solution's analysis depth to "
                        "Complete before assessing it."
                    ),
                )
            if was_selected and record.state != "SELECTED":
                messages.warning(
                    request,
                    _("The scope or analysis changed: select the alternative of this solution again."),
                )
            return redirect(
                url("solutions", record.solution_id)
                if kind == "options"
                else url("procurements", record.procurement_id)
                if kind == "lots"
                else url(kind, record.pk)
            )
    return render(
        request,
        "management/form.html",
        {
            "title": _("New procurement")
            if kind == "procurements" and not pk
            else (_("Edit demand") if pk else _("New demand"))
            if kind == "needs"
            else title,
            "form": form,
            "cancel_url": reverse("management:process-detail", args=[process_context.pk])
            if process_context
            else url(kind, pk)
            if pk
            else parent_url or url(kind),
        },
    )


@login_required
def detail(request, kind, pk):
    if kind == "solutions":
        from governance.solution_views import detail as solution_detail

        return solution_detail(request, pk)
    model, title = definition(kind)
    record = get_object_or_404(services.visible(request.user, model), pk=pk)
    if kind == "options" and record.solution_id:
        return redirect("management:planning-value-detail", kind="solutions", pk=record.solution_id)
    editable = True
    try:
        services.require(request.user, record)
    except (PermissionDenied, ValidationError):
        editable = False
    fields, narrative = [], []
    for field in model._meta.fields:
        if field.name in {
            "id",
            "created_at",
            "updated_at",
            "title",
            "decision_reason",
            "selected_option",
            "decided_by",
            "decided_at",
        } or field.name.startswith("source_"):
            continue
        value = getattr(record, field.name)
        if (
            field.is_relation
            and value
            and not services.related(request.user, type(value)).filter(pk=value.pk).exists()
        ):
            value = _("Restricted")
        else:
            value = display_value(field, value)
        if (
            kind == "needs"
            and field.name == "triage"
            and record.triage == "PENDING"
            and record.state == "PLANNED"
        ):
            value = _("Triage not recorded")
        if value is not None and value != "":
            # Long texts lead the main column; the short facts go to the summary rail.
            (narrative if isinstance(field, models.TextField) else fields).append(
                (FIELD_LABELS.get(field.name, field.verbose_name), value, isinstance(field, models.URLField))
            )
    context = {
        "kind": kind,
        "title": title,
        "record": record,
        "fields": fields,
        "narrative": narrative,
        "can_edit": editable,
        "back_url": url("needs", record.demand_id)
        if kind == "procurements"
        and services.visible_demands(request.user).filter(pk=record.demand_id).exists()
        else url("procurements", record.procurement_id)
        if kind == "lots"
        else url(kind),
    }
    if kind == "procurements":
        from governance.services import planning_assurance

        context["authorization_issues"] = planning_assurance.procurement_issues(record)
        context["allocations"] = record.allocations.filter(
            assessment__in=planning_assurance.visible_assessments(request.user)
        ).select_related("action", "assessment", "budget_item")
        # Allocations whose assessment the user may not read stay hidden, but not unmentioned.
        context["hidden_allocations"] = record.allocations.count() - len(context["allocations"])
        context["lots"] = list(record.lots.select_related("contract"))
        # Planning access does not grant access to the awarded contracts.
        contracts = set(
            services.related(request.user, m.Contract)
            .filter(pk__in=[lot.contract_id for lot in context["lots"] if lot.contract_id])
            .values_list("pk", flat=True)
        )
        awardable = set(
            services.awardable_lots(request.user).filter(procurement=record).values_list("pk", flat=True)
        )
        for lot in context["lots"]:
            lot.visible_contract = lot.contract if lot.contract_id in contracts else None
            lot.can_award = lot.pk in awardable
        context["can_edit"] = editable and record.state not in {"CONTRACTED", "CANCELLED"}
        context["can_organize_lots"] = editable and record.state in {"PLANNED", "PREPARATION"}
        states = {lot.state for lot in context["lots"]}
        context["lots_unawarded"] = (
            record.state == "SELECTION" and states and not states & {"OPEN", "AWARDED"}
        )
    if kind == "lots":
        procurement_state = record.procurement.state
        context["can_edit"] = (
            editable and record.state == "OPEN" and procurement_state in {"PLANNED", "PREPARATION"}
        )
        # The award page needs a contract to pick, or the right to create one from the lot.
        context["can_award"] = (
            editable
            and record.state == "OPEN"
            and procurement_state == "SELECTION"
            and (
                services.award_contracts(request.user, record).exists()
                or has_action_capability(request.user, CapabilityCode.CONTRACTS_MANAGE, "create")
            )
        )
        context["can_close"] = (
            editable and record.state == "OPEN" and procurement_state not in {"CONTRACTED", "CANCELLED"}
        )
    if kind == "needs":
        from governance.services import planning_assurance

        context.update(
            options=record.options.all(),
            procurements=services.visible(request.user, m.PlanningProcurement)
            .filter(Q(demand=record) | Q(participating_demands=record))
            .distinct(),
            trace=services.traceability(request.user, record),
            reviews=services.visible(request.user, m.PlanningResultReview).filter(demand=record),
            can_control=editable,
            can_triage=editable
            and record.state not in {"SATISFIED", "WITHDRAWN"}
            and planning_assurance.can_triage(request.user, record),
            # Proposing takes a cycle manager (adopt_demand), not the unit capability alone.
            can_appraise=record.state not in {"SATISFIED", "WITHDRAWN"}
            and services.proposed_need(record) is None
            and bool(services.adoption_cycles(request.user, record)),
            # Linking creates a procurement, which require() lets only planning managers do.
            can_link_procurement=record.state not in {"SATISFIED", "WITHDRAWN"}
            and all(
                has_action_capability(
                    request.user, CapabilityCode.PLANNING_MANAGE, action, unit_id=str(record.unit_id)
                )
                for action in ("create", "update")
            ),
            can_review=editable
            and record.owner_id == request.user.pk
            and record.state in {"VERIFY", "SATISFIED"},
        )
        from governance.services.service_management import visible as service_visible

        context["can_edit"] = editable and record.state not in {"SATISFIED", "WITHDRAWN"}
        context["sources"] = []
        for field, route, args in (
            ("source_improvement", "management:service-management-detail", ["improvements"]),
            ("source_risk", "management:risk-detail", []),
            ("source_decision", "management:decision-detail", []),
            ("source_contract", "management:contract-detail", []),
        ):
            source = getattr(record, field)
            if source and services.related(request.user, type(source)).filter(pk=source.pk).exists():
                label = (
                    _("Contract {value0}").format(value0=source.display_number)
                    if field == "source_contract"
                    else str(source)
                )
                context["sources"].append({"label": label, "url": reverse(route, args=[*args, source.pk])})
        plan_entries = record.plan_entries.select_related("campaign__foundation__cycle").filter(
            ~Q(visibility="RESTRICTED") | Q(requester=request.user)
        )
        context["plan_entries"] = plan_entries.order_by("-created_at")
        context["restricted_triage"] = services.restricted_triage_blocked(record)
        next_action = services.demand_next_action(
            record, context["plan_entries"], context["restricted_triage"], actor=request.user
        )
        if record.state == "VERIFY":
            if context["can_review"]:
                next_action = {
                    **next_action,
                    "action_url": reverse("management:planning-value-command", args=[record.pk, "review"]),
                }
            else:
                next_action = {**next_action, "can_act": False}
        elif record.triage == "EXISTING" and record.state == "OPEN":
            if services.existing_initiative_completed(record):
                if editable:
                    next_action = {
                        **next_action,
                        "action_url": reverse(
                            "management:planning-value-command", args=[record.pk, "transition"]
                        ),
                    }
                else:
                    next_action = {**next_action, "can_act": False}
            elif not editable and (
                not record.triage_project_id or record.triage_project.manager_id != request.user.pk
            ):
                next_action = {**next_action, "can_act": False}
        elif record.triage == "PENDING" and record.state == "OPEN" and not context["can_triage"]:
            next_action = {**next_action, "can_act": False}
        elif record.state in {"SATISFIED", "WITHDRAWN"}:
            next_action = {**next_action, "responsible": ""}
        context["next_action"] = next_action
        context["workflow_steps"] = services.DEMAND_STEPS
        context["benefits"] = (
            service_visible(request.user, m.ServiceBenefit)
            .filter(planning_action__needs__inventory_item=record)
            .distinct()
        )
    if kind == "options" and record.selected_solutions.exists():
        context["can_edit"] = False
    if kind == "needs":
        # Each solution once, as its actions: in force or drafted, older copies collapsed (R4-PLAN-05).
        context["solutions"] = [
            {"solution": solution, "draft": draft, "history": history}
            for solution, draft, history in services.revision_lineages(
                services.visible(request.user, m.PlanningSolution)
                .filter(needs__inventory_item=record)
                .distinct()
                .select_related("plan_revision__plan")
                .order_by("plan_revision__plan__code", "code")
            )
        ]
    if kind == "streams":
        context["demands"] = services.visible_demands(request.user).filter(value_stream=record)
        context["stream_processes"] = services.related(request.user, m.ITProcess).filter(value_streams=record)
        context["stream_services"] = services.related(request.user, m.Service).filter(value_streams=record)
        context["stream_capabilities"] = record.capabilities.all()
    return render(request, "management/planning_value_detail.html", context)


@login_required
def command(request, pk, operation):
    demand = get_object_or_404(services.visible_demands(request.user), pk=pk)
    services.require(request.user, demand)
    fields = {}
    description = ""
    heading_links = []
    guidance_only = False
    titles = {
        "triage": _("Triage and route the demand"),
        "adopt": _("Propose to a needs collection"),
        "queue": _("Wait for the next needs collection"),
        "transition": _("Update demand status"),
        "review": _("Verify the outcome"),
    }
    if operation not in titles:
        raise Http404
    if operation == "triage":
        from governance.services import planning_assurance
        from work.models import Project

        fields = {
            "disposition": forms.ChoiceField(
                label=_("Disposition"),
                choices=[
                    choice
                    for choice in m.PlanningDemand._meta.get_field("triage").choices
                    if choice[0] != "PENDING"
                ],
            ),
            "reason": forms.CharField(label=_("Rationale"), widget=forms.Textarea),
            "service": forms.ModelChoiceField(
                label=_("Responsible service"),
                queryset=services.related(request.user, m.Service),
                required=False,
            ),
            "project": forms.ModelChoiceField(
                label=_("Existing initiative"),
                queryset=planning_assurance.related(request.user, Project),
                required=False,
            ),
        }
    elif operation == "queue":
        # No collection can take the demand now: park it as deferred instead of a dead end.
        # Opening the next collection returns deferred demands to triage and notifies them
        # (planning_value.return_deferred_demands), so the wait needs no manual chasing.
        description = _(
            "The demand stays open and returns to triage automatically when a needs "
            "collection covering its unit opens."
        )
        fields = {
            "reason": forms.CharField(label=_("Rationale"), widget=forms.Textarea),
        }
    elif operation == "adopt":
        need = services.proposed_need(demand)
        if need is not None:
            # Already in a cycle's hands: name the need when the reader may see it (R17-PLAN-01).
            messages.info(request, services.proposed_need_message(request.user, need))
            return redirect(url("needs", demand.pk))
        cycles = services.adoption_cycles(request.user, demand)
        campaigns = m.PlanningNeedCampaign.objects.filter(foundation__cycle__in=cycles, state="OPEN")
        description, heading_links, _responsible = services.collection_guidance(request.user, demand)
        # No collection the reader may propose to: only the way forward, no form that cannot succeed.
        guidance_only = not campaigns.exists()
        if guidance_only:
            from governance.services import planning_assurance

            if planning_assurance.can_triage(request.user, demand):
                # Waiting is an explicit outcome, not a silent abandonment of the page.
                heading_links = [
                    *heading_links,
                    {
                        "url": reverse("management:planning-value-command", args=[demand.pk, "queue"]),
                        "label": _("Wait for the next needs collection"),
                        "text": _("Wait for the next needs collection"),
                    },
                ]
        # Suggest the unit's next free code; codes are unique per campaign and unit.
        taken = set(
            m.PlanningNeed.objects.filter(campaign__in=campaigns, unit=demand.unit).values_list(
                "code", flat=True
            )
        )
        number = len(taken) + 1
        while f"{demand.unit.code}-{number:03d}" in taken:
            number += 1
        fields = {
            "campaign": forms.ModelChoiceField(
                queryset=campaigns,
                label=_("Open campaign"),
                initial=campaigns.first() if len(campaigns) == 1 else None,
            ),
            "code": forms.CharField(
                max_length=60, label=_("Code in the campaign"), initial=f"{demand.unit.code}-{number:03d}"
            ),
        }
    elif operation == "transition":
        fields = {
            "state": forms.ChoiceField(
                label=_("Status"),
                choices=[
                    ("OPEN", _("Reopen")),
                    ("VERIFY", _("Ready to verify the outcome")),
                    ("WITHDRAWN", _("Withdraw")),
                ],
            ),
            "reason": forms.CharField(label=_("Reason"), widget=forms.Textarea),
        }
    else:
        fields = review_fields(request.user, demand)
    initial = None
    if operation == "review" and request.method != "POST":
        choices = list(fields["measurement"].queryset[:2])
        if len(choices) == 1:
            initial = {"measurement": choices[0].pk}
    form = type("DemandCommandForm", (CommandForm,), fields)(request.POST or None, initial=initial)
    if request.method == "POST" and form.is_valid():
        try:
            functions = {
                "adopt": services.adopt_demand,
                "transition": services.transition_demand,
            }
            if operation == "triage":
                planning_assurance.triage(request.user, demand, **form.cleaned_data)
            elif operation == "queue":
                from governance.services import planning_assurance

                planning_assurance.triage(request.user, demand, "DEFERRED", form.cleaned_data["reason"])
            elif operation == "review":
                services.review_result(request.user, demand, **form.cleaned_data)
            else:
                functions[operation](request.user, demand, **form.cleaned_data)
        except ValidationError as exc:
            form.add_error(None, "; ".join(exc.messages))
        else:
            messages.success(request, _("Decision recorded."))
            return redirect(url("needs", demand.pk))
    return render(
        request,
        "management/form.html",
        {
            "title": titles[operation],
            "form": form,
            "cancel_url": url("needs", demand.pk),
            "description": description,
            "heading_links": heading_links,
            "guidance_only": guidance_only,
        },
    )


@login_required
def lot_command(request, pk, operation):
    # The contracts area awards lots of its units without access to the procurement itself.
    awarding = operation == "award" and services.awardable_lots(request.user).filter(pk=pk).exists()
    lots = services.visible(request.user, m.ProcurementLot)
    if awarding:
        lots = (lots | services.awardable_lots(request.user)).distinct()
    lot = get_object_or_404(lots.select_related("procurement"), pk=pk)
    if not awarding:
        services.require(request.user, lot)
    planning_view = services.visible(request.user, m.ProcurementLot).filter(pk=lot.pk).exists()
    heading_links = []
    initial = {}
    submit_label = None
    if operation == "award":
        title = _("Award the lot")
        submit_label = _("Confirm lot award")
        # Awarding updates the contract: only contracts the user may update, in the award units.
        contracts = services.award_contracts(request.user, lot)
        fields = {
            "contract": forms.ModelChoiceField(
                label=_("Contract"),
                queryset=contracts,
                help_text=_("Select the contract that will receive this lot."),
            ),
            "awarded_on": forms.DateField(
                label=_("Award date"), required=False, widget=forms.DateInput(attrs={"type": "date"})
            ),
        }
        initial["awarded_on"] = timezone.localdate()
        try:
            if contracts.filter(pk=request.GET.get("contract") or None).exists():
                initial["contract"] = request.GET["contract"]
        except ValidationError:
            pass
        # Opened from a contract, the award targets it: creating another one would duplicate it.
        if "contract" not in initial and has_action_capability(
            request.user, CapabilityCode.CONTRACTS_MANAGE, "create"
        ):
            heading_links.append(
                {
                    "url": f"{reverse('management:contract-create')}?lot={lot.pk}",
                    "label": _("Create the contract from this lot"),
                }
            )
    elif operation == "close":
        title = _("Conclude the lot without an award")
        fields = {"state": forms.ChoiceField(label=_("Outcome"), choices=m.ProcurementLot.State.choices[2:])}
    else:
        raise Http404
    if not planning_view:
        # The contracts area awards without planning access: its trail leads back there.
        request.catalog_navigation_match = resolve(reverse("management:contract-list"))
        request.catalog_breadcrumbs = [
            {"label": _("Contracts"), "url": reverse("management:contract-list")},
            {"label": title, "current": True},
        ]
    fields["reason"] = forms.CharField(label=_("Rationale"), widget=forms.Textarea)
    form = type("LotCommandForm", (CommandForm,), fields)(request.POST or None, initial=initial)
    if request.method == "POST" and form.is_valid():
        try:
            if operation == "award":
                services.award_lot(request.user, lot, **form.cleaned_data)
            else:
                services.close_lot(request.user, lot, **form.cleaned_data)
        except ValidationError as exc:
            form.add_error(None, "; ".join(exc.messages))
        except PermissionDenied as exc:
            # Awarding copies the lot's classified items, which also needs acquisition catalog access.
            form.add_error(None, str(exc) or _("You do not have permission for this action in this unit."))
        else:
            if operation == "award":
                contract = form.cleaned_data["contract"]
                messages.success(
                    request,
                    format_html(
                        _("Lot {lot} awarded to contract {contract}."),
                        lot=lot.number,
                        contract=format_html(
                            '<a href="{}">{}</a>',
                            reverse("management:contract-detail", args=[contract.pk]),
                            contract,
                        ),
                    ),
                )
            else:
                messages.success(request, _("Decision recorded."))
            if planning_view:
                return redirect(url("procurements", lot.procurement_id))
            return redirect("management:contract-detail", pk=form.cleaned_data["contract"].pk)
    if operation == "award":
        context_line = _("Lot {value0} · {value1} · {value2}").format(
            value0=lot.number, value1=lot.title, value2=lot.procurement.title
        )
    else:
        context_line = ""
    return render(
        request,
        "management/form.html",
        {
            "title": title,
            "description": context_line,
            "form": form,
            "cancel_url": url("lots", lot.pk) if planning_view else reverse("management:contract-list"),
            "heading_links": heading_links,
            "submit_label": submit_label,
        },
    )


def review_fields(actor, subject=None):
    return {
        "measurement": forms.ModelChoiceField(
            queryset=services.eligible_review_measurements(actor, subject),
            label=_("Approved measurement"),
        ),
        "outcome": forms.ChoiceField(
            choices=m.PlanningResultReview._meta.get_field("outcome").choices, label=_("Verified outcome")
        ),
        "analysis": forms.CharField(
            label=_("Outcome, adoption and effectiveness evidence"), widget=forms.Textarea
        ),
        "next_review": forms.DateField(
            required=False, label=_("Next review"), widget=forms.DateInput(attrs={"type": "date"})
        ),
    }


@login_required
def benefit_review(request, pk):
    from governance.services.service_management import visible as service_visible

    benefit = get_object_or_404(service_visible(request.user, m.ServiceBenefit), pk=pk)
    fields = review_fields(request.user, benefit)
    initial = None
    if request.method != "POST":
        choices = list(fields["measurement"].queryset[:2])
        if len(choices) == 1:
            initial = {"measurement": choices[0].pk}
    form = type("BenefitReviewForm", (CommandForm,), fields)(request.POST or None, initial=initial)
    if request.method == "POST" and form.is_valid():
        try:
            services.review_result(request.user, benefit, **form.cleaned_data)
        except ValidationError as exc:
            form.add_error(None, "; ".join(exc.messages))
        else:
            return redirect("management:service-management-detail", kind="benefits", pk=benefit.pk)
    return render(
        request,
        "management/form.html",
        {
            "title": _("Review realized benefit"),
            "form": form,
            "cancel_url": reverse("management:service-management-detail", args=["benefits", pk]),
        },
    )


REFER_SOURCE_KINDS = {"improvement", "risk", "decision", "operation", "finding", "contract", "result"}


@login_required
@require_POST
def refer(request, kind, pk):
    if kind not in REFER_SOURCE_KINDS:
        raise Http404
    started = timezone.now()
    try:
        demand = services.refer_source(request.user, kind, pk)
    except ObjectDoesNotExist as exc:
        raise Http404 from exc
    except ValidationError as exc:
        messages.error(request, " ".join(exc.messages))
        referer = request.META.get("HTTP_REFERER", "")
        if referer and url_has_allowed_host_and_scheme(
            referer, allowed_hosts={request.get_host()}, require_https=request.is_secure()
        ):
            return redirect(referer)
        if kind == "improvement":
            return redirect("management:service-management-detail", kind="improvements", pk=pk)
        return redirect(url("needs"))
    if demand.created_at >= started:
        messages.success(request, _("Demand registered. Review it and complete what is missing."))
    return redirect(url("needs", demand.pk))


@login_required
def profile(request, pk):
    from governance.services.planning_workspace import planning_form_return_url

    if not any(
        has_action_capability(request.user, capability, "update", unit_id="")
        for capability in (
            CapabilityCode.SETTINGS_FLOWS_MANAGE,
            CapabilityCode.SETTINGS_REFERENCE_DATA_MANAGE,
            "settings.governance.manage",
        )
    ):
        raise PermissionDenied
    template = get_object_or_404(m.PlanningTemplate, pk=pk)
    return_url = planning_form_return_url(request, template=template)
    form_class = forms.modelform_factory(
        m.PlanningTemplate,
        form=StyledModelForm,
        fields=[
            "require_resource_envelopes",
            "minimum_strategic_months",
            "maximum_strategic_months",
            "minimum_tactical_months",
            "maximum_review_interval_months",
        ],
    )
    form = form_class(request.POST or None, instance=template)
    if request.method == "POST" and form.is_valid():
        from core.review import record_transition

        template = form.save()
        record_transition(template, request.user, "PLANNING_PROFILE_UPDATED")
        return redirect(return_url)
    return render(
        request,
        "management/form.html",
        {
            "title": _("Planning evidence requirements"),
            "form": form,
            "cancel_url": return_url,
        },
    )
