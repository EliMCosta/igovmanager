"""Planning-team assessment forms and procurement authorization allocations."""

from urllib.parse import urlencode
from uuid import UUID

from django import forms
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.db.models import Prefetch, Q
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.html import format_html
from django.utils.http import url_has_allowed_host_and_scheme
from django.utils.translation import gettext as _
from django.views.decorators.http import require_POST

from core.forms import person_label
from core.localization import format_money
from core.models import CapabilityCode, OrganizationUnit
from core.permissions import has_action_capability
from governance import models as m
from governance.forms import StyledModelForm
from governance.planning_value_views import CommandForm
from governance.services import architecture as arch
from governance.services import planning_access
from governance.services import planning_assurance as service
from governance.services.planning_workspace import cycle_url
from work.models import TaskStatus


def assessment_form(actor, *args, **kwargs):
    fields = [name for name in arch.editable_fields(m.PlanningSolutionAssessment) if name != "dimensions"]
    base = forms.modelform_factory(m.PlanningSolutionAssessment, form=StyledModelForm, fields=fields)
    form_fields = {}
    selected = kwargs.get("instance")
    solution = selected.solution if selected and selected.solution_id else None
    # A simplified analysis only details the dimensions marked applicable.
    simplified = bool(solution and solution.analysis_level == "SIMPLIFIED")
    dimensions = (
        {k: service.DIMENSIONS[k] for k in ("capacity", "cost", "risk", "outcomes")}
        if simplified
        else service.DIMENSIONS
    )
    for key, label in dimensions.items():
        form_fields[f"{key}_applicable"] = forms.BooleanField(
            label=_("Applicable: %(dimension)s") % {"dimension": label}, required=False
        )
        form_fields[f"{key}_conclusion"] = forms.CharField(
            label=_("Conclusion: %(dimension)s") % {"dimension": label},
            widget=forms.Textarea(attrs={"rows": 2}),
            required=not simplified,
        )
        form_fields[f"{key}_evidence"] = forms.CharField(
            label=_("Evidence or justified non-applicability: %(dimension)s") % {"dimension": label},
            widget=forms.Textarea(attrs={"rows": 2}),
            required=not simplified,
        )
    form = type("IntegratedAssessmentForm", (base,), form_fields)(*args, **kwargs)
    for name, label in {
        "plan_revision": _("Plan revision"),
        "solution": _("Solution"),
        "option": _("Solution option"),
        "scenario": _("Target scenario"),
        "conclusion": _("Conclusion"),
        "comparison_years": _("Comparison horizon (years)"),
        "elements": _("Architecture elements"),
        "risks": _("Risks"),
        "controls": _("Controls"),
        "continuity_plans": _("Continuity plans"),
        "projects": _("Projects"),
    }.items():
        form.fields[name].label = label
    for name in ("contracts", "controls"):
        form.fields[name].description = ""
    form.layout_sections = [{"title": _("Demand, solution and linked evidence"), "fields": fields}] + [
        {
            "title": label,
            "fields": [f"{key}_{name}" for name in ("applicable", "conclusion", "evidence")],
            "secondary": True,
        }
        for key, label in dimensions.items()
    ]
    for field in form.fields.values():
        if hasattr(field, "queryset"):
            field.queryset = service.related(actor, field.queryset.model)
    if solution:
        form.fields["option"].queryset = solution.options.all()
        form.fields["solution"].disabled = True
        form.initial["solution"] = solution.pk
    for key in dimensions:
        previous = form.instance.dimensions.get(key, {})
        for name in ("applicable", "conclusion", "evidence"):
            form.initial[f"{key}_{name}"] = previous.get(name, not simplified if name == "applicable" else "")
    return form


def allowed(check, *args, **kwargs):
    try:
        check(*args, **kwargs)
    except PermissionDenied:
        return False
    return True


@login_required
def workspace(request, pk):
    revision = get_object_or_404(arch.related(request.user, m.ICTPlanRevision), pk=pk)
    arch.require_module("planning-cycles")
    assessments = service.visible_assessments(request.user).filter(plan_revision=revision)
    editable = revision.state in {"DRAFT", "RETURNED"} and allowed(service.team, request.user, revision)
    can_consolidate = allowed(service.team, request.user, revision, consolidate=True)
    rows = []
    has_consolidatable = False
    for item in assessments:
        raw_issues = service.assessment_issues(item, current=True)
        real_issues = [issue for issue in raw_issues if issue != service.unconsolidated()]
        can_consolidate_row = bool(
            editable and can_consolidate and not real_issues and service.unconsolidated() in raw_issues
        )
        primary_consolidate = can_consolidate_row and not has_consolidatable
        if primary_consolidate:
            has_consolidatable = True
        rows.append(
            {
                "item": item,
                "dimensions": [
                    (service.DIMENSIONS[key], value)
                    for key, value in item.dimensions.items()
                    if key in service.DIMENSIONS
                ],
                "issues": real_issues,
                "can_consolidate_row": can_consolidate_row,
                "primary_consolidate": primary_consolidate,
                "consolidated": not raw_issues,
            }
        )
    from governance.services.planning_solutions import visible as visible_solutions

    missing_assessments = (
        visible_solutions(request.user)
        .filter(plan_revision=revision)
        .exclude(pk__in=assessments.values("solution_id"))
        .count()
    )
    return render(
        request,
        "management/planning_assurance.html",
        {
            "metrics": {
                "pending": missing_assessments + sum(bool(row["issues"]) for row in rows),
                "blocked": sum(
                    bool(service.procurement_issues(record))
                    for record in service.related(request.user, m.PlanningProcurement)
                    .filter(demand__plan_entries__planning_actions__plan_revision=revision)
                    .exclude(state__in=["CONTRACTED", "CANCELLED"])
                    .distinct()
                ),
                "outdated": sum(
                    not arch.is_current(element)
                    for element in arch.visible(request.user, m.ArchitectureElement)
                    .filter(planningsolutionassessment__plan_revision=revision)
                    .distinct()
                ),
                "outcomes": service.related(request.user, m.PlanningDemand)
                .filter(plan_entries__planning_actions__plan_revision=revision)
                .exclude(state__in=["SATISFIED", "WITHDRAWN"])
                .distinct()
                .count(),
            },
            "title": _("Integrated solution assessment"),
            "revision": revision,
            "workspace_url": cycle_url(
                revision.plan.cycle, "plan", revision=revision, section="approvals", filters=request.GET
            ),
            "rows": rows,
            "has_consolidatable": has_consolidatable,
            "issues": service.plan_issues(revision),
            "editable": editable,
            "can_consolidate": can_consolidate,
            "can_configure_authority": allowed(
                planning_access.ensure_cycle_manager, request.user, revision.plan.cycle
            ),
            "navigation_cycle": revision.plan.cycle,
            "navigation_plan": revision.plan,
            "scenarios": arch.visible(request.user, m.ArchitectureScenario).filter(plan_revision=revision),
            "actions": service.related(request.user, m.PlanningAction).filter(plan_revision=revision),
        },
    )


@login_required
def handover(request, pk):
    action = get_object_or_404(
        service.related(request.user, m.PlanningAction).select_related("plan_revision__plan__cycle__owner"),
        pk=pk,
    )
    existing = m.PlanningOperationalHandover.objects.filter(action=action).first()
    instance = (
        get_object_or_404(
            service.related(request.user, m.PlanningOperationalHandover).select_related(
                "owner", "service", "task", "release_stage", "accepted_by"
            ),
            pk=existing.pk,
        )
        if existing
        else m.PlanningOperationalHandover(action=action, owner=request.user)
    )
    can_manage = allowed(planning_access.ensure_cycle_manager, request.user, action.plan_revision.plan.cycle)
    can_save = bool(can_manage and action.plan_revision.state == "APPROVED" and not instance.accepted_at)
    if instance._state.adding and request.method != "POST":
        action_services = list(action.services.filter(pk__in=service.related(request.user, m.Service))[:2])
        if len(action_services) == 1:
            instance.service = action_services[0]
            if action_services[0].owner_id and action_services[0].owner.is_active:
                instance.owner = action_services[0].owner
    form_class = forms.modelform_factory(
        m.PlanningOperationalHandover,
        form=StyledModelForm,
        fields=arch.editable_fields(m.PlanningOperationalHandover),
    )
    form = form_class(request.POST or None, instance=instance)
    for name, label in {
        "action": _("Plan action"),
        "task": _("Task"),
        "release_stage": _("Release stage"),
    }.items():
        form.fields[name].label = label
    for field in form.fields.values():
        if hasattr(field, "queryset"):
            field.queryset = service.related(request.user, field.queryset.model)
    form.fields["action"].disabled = True
    if not can_save:
        for field in form.fields.values():
            field.disabled = True
    handover_blockers = []
    if not instance._state.adding and not instance.accepted_at:
        if instance.task_id and instance.task.status != TaskStatus.DONE:
            handover_blockers.append(_("Complete the linked task before accepting delivery."))
        if instance.release_stage_id and instance.release_stage.state != "ACCEPTED":
            handover_blockers.append(_("Accept the release before operational handover."))
        if action.architecture_transitions.filter(realized_at__isnull=True).exists():
            handover_blockers.append(_("Confirm the architecture transitions before operational handover."))
    can_accept = False
    if not instance._state.adding and not instance.accepted_at and instance.owner_id == request.user.pk:
        if instance.service_id:
            can_accept = has_action_capability(
                request.user, CapabilityCode.SERVICES_MANAGE, "execute", unit_id=str(instance.service.unit_id)
            )
        else:
            can_accept = allowed(
                planning_access.ensure_cycle_manager,
                request.user,
                action.plan_revision.plan.cycle,
                action="execute",
            )
    if request.method == "POST":
        if request.POST.get("accept"):
            if instance._state.adding:
                form.add_error(None, _("Save the handover before the operational owner accepts it."))
            else:
                try:
                    service.accept_handover(request.user, instance)
                except ValidationError as exc:
                    form.add_error(None, exc)
                else:
                    messages.success(request, _("Handover accepted."))
                    return redirect("management:planning-handover", pk=action.pk)
        else:
            if not can_save:
                raise PermissionDenied
            if form.is_valid():
                try:
                    service.save_handover(request.user, instance, form.cleaned_data)
                except ValidationError as exc:
                    form.add_error(None, exc)
                else:
                    messages.success(request, _("Handover saved."))
                    return redirect("management:planning-handover", pk=action.pk)
    workflow_steps = [
        _("Prepare handover"),
        _("Verify delivery prerequisites"),
        _("Accept operational responsibility"),
    ]
    if instance.accepted_at:
        next_action = {
            "action": _("Operational responsibility accepted"),
            "responsible": "",
            "step": 4,
        }
    elif action.plan_revision.state != "APPROVED":
        next_action = {
            "action": _("Approve the plan revision before recording operational handover"),
            "responsible": person_label(action.plan_revision.plan.cycle.owner),
            "step": 1,
            "can_act": False,
        }
    elif instance._state.adding:
        next_action = {
            "action": _("Record support, monitoring, recovery and acceptance evidence"),
            "responsible": person_label(action.plan_revision.plan.cycle.owner),
            "step": 1,
            "can_act": can_save,
        }
    elif handover_blockers:
        next_action = {
            "action": _("Resolve delivery prerequisites before accepting handover"),
            "responsible": person_label(instance.owner),
            "step": 2,
            "can_act": False,
            "pending": handover_blockers,
        }
    else:
        next_action = {
            "action": _("Accept operational responsibility"),
            "responsible": person_label(instance.owner),
            "step": 3,
            "can_act": can_accept,
        }
    return render(
        request,
        "management/planning_handover.html",
        {
            "form": form,
            "record": instance,
            "saved": not instance._state.adding,
            "can_save": can_save,
            "can_accept": can_accept,
            "handover_blockers": handover_blockers,
            "next_action": next_action,
            "workflow_steps": workflow_steps,
            "title": _("Operational handover"),
            "action": action,
            "navigation_cycle": action.plan_revision.plan.cycle,
            "navigation_plan": action.plan_revision.plan,
            "back_url": cycle_url(
                action.plan_revision.plan.cycle, "plan", revision=action.plan_revision, section="actions"
            )
            + f"#item-{action.pk}",
        },
    )


def _scenario_link(request, item, next_url):
    """Where the reader creates the target scenario a complete analysis of the assessment needs."""
    query = {"plan_revision": item.plan_revision_id, "next": next_url}
    unit = str(item.solution.unit_id) if item.solution_id else None
    if unit:
        query["unit"] = unit
    if not has_action_capability(request.user, arch.CAP, "create", unit_id=unit):
        return None
    return {
        "url": f"{reverse('management:architecture-create', args=['scenarios'])}?{urlencode(query)}",
        "label": _("Create the target scenario"),
    }


@login_required
def edit(request, revision_pk, pk=None):
    revision = get_object_or_404(arch.related(request.user, m.ICTPlanRevision), pk=revision_pk)
    service.team(request.user, revision)
    item = (
        get_object_or_404(service.visible_assessments(request.user), pk=pk, plan_revision=revision)
        if pk
        else m.PlanningSolutionAssessment(plan_revision=revision)
    )
    if not pk:
        solution_id = request.POST.get("solution") or request.GET.get("solution")
        if solution_id:
            try:
                item.solution = get_object_or_404(
                    service.related(request.user, m.PlanningSolution), pk=solution_id, plan_revision=revision
                )
            except (ValidationError, ValueError) as exc:
                raise Http404 from exc
    try:
        service.editable(revision)
    except ValidationError as exc:
        # An old tab or Back reaches a revision no longer in draft: say why where it is read (R6-PLAN-07).
        messages.error(request, " ".join(exc.messages))
        if item.solution_id:
            return redirect("management:planning-value-detail", kind="solutions", pk=item.solution_id)
        return redirect(cycle_url(revision.plan.cycle, "plan", revision=revision))
    form = assessment_form(request.user, request.POST or None, instance=item)
    form.fields["plan_revision"].disabled = True
    form.initial["plan_revision"] = revision.pk
    # Earlier revisions hold copies of the same solutions: offer only this revision's.
    form.fields["plan_revision"].queryset = form.fields["plan_revision"].queryset.filter(pk=revision.pk)
    form.fields["solution"].queryset = form.fields["solution"].queryset.filter(plan_revision=revision)
    form.fields["option"].queryset = form.fields["option"].queryset.filter(solution__plan_revision=revision)
    # The target scenario belongs to this revision; each one names the solutions whose assessment uses it, so
    # another solution's scenario, copied with the revision, is not taken for this one (R14-PLAN-01).
    scenarios = (
        form.fields["scenario"]
        .queryset.filter(plan_revision=revision)
        # Only the assessments the reader sees name their solutions.
        .prefetch_related(
            Prefetch(
                "planningsolutionassessment_set",
                queryset=service.visible_assessments(request.user).select_related("solution"),
            )
        )
    )
    form.fields["scenario"].queryset = scenarios

    def scenario_label(scenario):
        codes = sorted(
            {
                assessment.solution.code
                for assessment in scenario.planningsolutionassessment_set.all()
                if assessment.solution_id and assessment.pk != item.pk
            }
        )
        return f"{scenario} — {', '.join(codes)}" if codes else str(scenario)

    form.fields["scenario"].label_from_instance = scenario_label
    # Back from "Create the target scenario": the new scenario comes chosen.
    created = request.GET.get("scenario")
    if created and not form.is_bound:
        try:
            if scenarios.filter(pk=created).exists():
                form.initial["scenario"] = created
        except ValidationError:
            pass
    if not pk and item.solution_id and not form.is_bound:
        # A solution with a single alternative assesses that one (R7-PLAN-04).
        options = list(item.solution.options.values_list("pk", flat=True)[:2])
        if len(options) == 1:
            form.initial["option"] = options[0]
    # Which conclusion fits the alternative, before saving (R8-PLAN-04).
    try:
        option = form.fields["option"].queryset.filter(pk=form["option"].value() or None).first()
    except ValidationError:  # a malformed id posted
        option = None
    form.fields["conclusion"].help_text = service.conclusion_help(option)
    heading_links, description = [], ""
    if not (item.solution_id and item.solution.analysis_level == "SIMPLIFIED"):
        # Offered even when the revision has scenarios: they may all be other solutions' (R14-PLAN-01).
        description = (
            _(
                "A complete analysis of a change needs a target scenario of this plan revision: choose this "
                "solution's, or create it when those listed belong to other solutions."
            )
            if scenarios.exists()
            else _(
                "A complete analysis of a change needs a target scenario of this plan revision in Enterprise "
                "architecture."
            )
        )
        link = _scenario_link(request, item, request.get_full_path())
        if link:
            heading_links.append(link)
    if request.method == "POST" and form.is_valid():
        values = form.cleaned_data.copy()
        values["dimensions"] = {
            key: {name: values.pop(f"{key}_{name}") for name in ("applicable", "conclusion", "evidence")}
            for key in service.DIMENSIONS
            if f"{key}_applicable" in values
        }
        try:
            item = service.save_assessment(request.user, item, values)
        except ValidationError as exc:
            form.add_error(None, exc)
        else:
            messages.success(request, _("Assessment saved."))
            return redirect("management:planning-value-detail", kind="solutions", pk=item.solution_id)
    return render(
        request,
        "management/form.html",
        {
            "title": _("Assess solution and alternatives"),
            "description": description,
            "heading_links": heading_links,
            "form": form,
            "cancel_url": reverse("management:planning-value-detail", args=["solutions", item.solution_id])
            if item.solution_id
            else reverse("management:planning-assurance", args=[revision.pk]),
            "navigation_cycle": revision.plan.cycle,
            "navigation_plan": revision.plan,
        },
    )


@login_required
def consolidate(request, pk):
    @require_POST
    def execute(request):
        item = get_object_or_404(service.visible_assessments(request.user), pk=pk)
        try:
            service.complete_assessment(request.user, item)
        except ValidationError as exc:
            refusal = " · ".join(exc.messages)
            missing_scenario = _("Describe the target architecture and transition for the proposed change.")
            edit_url = reverse("management:planning-assessment-edit", args=[item.plan_revision_id, item.pk])
            link = missing_scenario in exc.messages and _scenario_link(request, item, edit_url)
            messages.error(
                request,
                format_html('{} <a href="{}">{}</a>', refusal, link["url"], link["label"])
                if link
                else refusal,
            )
        else:
            messages.success(request, _("Assessment completed."))
        if request.GET.get("origin") == "assurance" or not item.solution_id:
            return redirect("management:planning-assurance", pk=item.plan_revision_id)
        return redirect("management:planning-value-detail", kind="solutions", pk=item.solution_id)

    return execute(request)


@login_required
@require_POST
def allocation_delete(request, procurement_pk, pk):
    procurement = get_object_or_404(service.related(request.user, m.PlanningProcurement), pk=procurement_pk)
    item = get_object_or_404(m.PlanningProcurementAllocation, pk=pk, procurement=procurement)
    try:
        service.delete_allocation(request.user, item)
    except ValidationError as exc:
        messages.error(request, " ".join(exc.messages))
    else:
        messages.success(request, _("Allocation removed."))
    return redirect("management:planning-value-detail", kind="procurements", pk=procurement.pk)


@login_required
def allocation(request, procurement_pk, pk=None):
    procurement = get_object_or_404(service.related(request.user, m.PlanningProcurement), pk=procurement_pk)
    service.require(request.user, procurement, "update")
    if procurement.state not in {"PLANNED", "PREPARATION"}:
        messages.error(request, _("Preserve the authorized allocation after supplier selection."))
        return redirect("management:planning-value-detail", kind="procurements", pk=procurement.pk)
    model = m.PlanningProcurementAllocation
    item = get_object_or_404(model, pk=pk, procurement=procurement) if pk else model(procurement=procurement)
    form_class = forms.modelform_factory(model, form=StyledModelForm, fields=arch.editable_fields(model))
    form = form_class(request.POST or None, instance=item)
    for field in form.fields.values():
        if hasattr(field, "queryset"):
            field.queryset = service.related(request.user, field.queryset.model)
    form.fields["procurement"].disabled = True
    form.initial["procurement"] = procurement.pk
    # The shared label calls any amount "Amount"; the relations have no translated model name.
    labels = {
        "procurement": _("Procurement"),
        "assessment": _("Assessment"),
        "amount": _("Projected amount"),
    }
    for name, label in labels.items():
        form.fields[name].label = label
    # Offer what can authorize this procurement: assessments and budget items of its needs,
    # keeping an earlier allocation's own choices editable.
    demands = procurement.demand_ids()
    assessment = form.fields["assessment"]
    assessment.queryset = assessment.queryset.filter(
        Q(solution__needs__inventory_item__in=demands)
        | Q(solution__isnull=True, demand__in=demands)
        | Q(pk=item.assessment_id)
    ).distinct()
    budget = form.fields["budget_item"]
    budget.queryset = (
        budget.queryset.filter(
            # Keep an earlier allocation's item editable; procurement_issues flags it if it no longer fits.
            Q(plan_revision__state="APPROVED", action__needs__inventory_item__in=demands)
            | Q(pk=item.budget_item_id)
        )
        .distinct()
        .select_related("action")
        .order_by("action__code", "fiscal_year", "category")
    )
    if not pk:
        for name in ("assessment", "budget_item"):
            choices = list(form.fields[name].queryset[:2])
            if len(choices) == 1:
                form.initial[name] = choices[0].pk
    scope = form.fields["scope"]
    scope.required = False
    scope.description = _("Leave blank to use the acquisition scope approved in the assessment.")
    # The shared descriptions of "amount" and "budget_item" speak of financial entries.
    form.fields["amount"].description = ""
    budget.description = ""
    budget.label_from_instance = lambda row: (
        f"{row.action.code} · {row.fiscal_year} · {row.category} · {format_money(row.planned_amount)}"
    )
    budget.help_text = _(
        "Project the disbursement of this procurement on each budget item it will use: one allocation "
        "per fiscal year and category."
    )
    if request.method == "POST" and form.is_valid():
        values = dict(form.cleaned_data)
        if not (values.get("scope") or "").strip() and values.get("assessment"):
            values["scope"] = service.approved_procurement_scope(values["assessment"])
        try:
            service.save_allocation(request.user, item, values)
        except ValidationError as exc:
            form.add_error(None, exc)
        else:
            messages.success(request, _("Allocation saved."))
            return redirect("management:planning-value-detail", kind="procurements", pk=procurement.pk)
    return render(
        request,
        "management/form.html",
        {
            "title": _("Allocate approved procurement scope"),
            "form": form,
            "cancel_url": reverse("management:planning-value-detail", args=["procurements", procurement.pk]),
        },
    )


@login_required
def authority(request, pk):
    plan = get_object_or_404(
        m.ICTPlan.objects.filter(cycle__in=planning_access.scoped_planning_cycles(request.user)), pk=pk
    )
    planning_access.ensure_cycle_manager(request.user, plan.cycle)
    revision = None
    if request.GET.get("revision"):
        try:
            revision_pk = UUID(request.GET["revision"])
        except ValueError:
            raise Http404 from None
        revision = get_object_or_404(plan.revisions, pk=revision_pk)
    return_url = request.GET.get("next", "")
    if not url_has_allowed_host_and_scheme(
        return_url, {request.get_host()}, require_https=request.is_secure()
    ) or not return_url.startswith("/"):
        return_url = cycle_url(
            plan.cycle,
            plan=plan,
            revision=revision,
            filters=request.GET,
        )

    from governance.services.planning import staffed_bodies

    bodies = service.related(request.user, m.GovernanceBody)
    staffed = {body.pk for body in staffed_bodies(plan.cycle, bodies)}

    class AuthorityForm(CommandForm):
        # Empty follows the cycle's final-draft body, and its later changes (R4-PLAN-01).
        body = forms.ModelChoiceField(
            label=_("Final approving authority"),
            queryset=bodies,
            required=False,
            empty_label=_("Follow the cycle (%(body)s)") % {"body": plan.cycle.final_body},
        )

    form = AuthorityForm(
        request.POST or None,
        initial={"body": plan.approval_body_id if plan.approval_body_customized else None},
    )
    form.fields["body"].label_from_instance = lambda body: (
        str(body) if body.pk in staffed else _("%(body)s (no eligible recorder)") % {"body": body}
    )
    if request.method == "POST" and form.is_valid():
        try:
            service.configure_authority(request.user, plan, form.cleaned_data["body"])
        except ValidationError as exc:
            form.add_error(None, exc)
        else:
            messages.success(request, _("Approval authority saved."))
            return redirect(return_url)
    return render(
        request,
        "management/form.html",
        {
            "title": _("Plan approval authority"),
            "form": form,
            "cancel_url": return_url,
            "navigation_cycle": plan.cycle,
            "navigation_plan": plan,
        },
    )


@login_required
def tactical(request, pk):
    cycle = get_object_or_404(planning_access.scoped_planning_cycles(request.user), pk=pk)
    planning_access.ensure_cycle_manager(request.user, cycle, action="create")

    class TacticalForm(CommandForm):
        code = forms.CharField(label=_("Plan code"), max_length=60)
        title = forms.CharField(label=_("Title"), max_length=255)
        body = forms.ModelChoiceField(
            label=_("Final approving authority"), queryset=service.related(request.user, m.GovernanceBody)
        )
        # The cycle manager already holds planning rights over the whole cycle scope.
        unit = forms.ModelChoiceField(
            label=_("Unit"),
            queryset=(
                cycle.covered_units
                if cycle.scope == m.PlanningScope.SELECTED_UNITS
                else OrganizationUnit.objects
            ).filter(active=True),
        )

    form = TacticalForm(request.POST or None, initial={"body": cycle.final_body_id})
    if request.method == "POST" and form.is_valid():
        try:
            plan = service.create_tactical_plan(request.user, cycle, **form.cleaned_data)
        except ValidationError as exc:
            form.add_error(None, exc)
        else:
            messages.success(request, _("Tactical plan created."))
            return redirect(cycle_url(cycle, plan=plan, filters=request.GET))
    return render(
        request,
        "management/form.html",
        {
            "form": form,
            "title": _("New IT tactical plan"),
            "cancel_url": cycle_url(cycle, filters=request.GET),
            "navigation_cycle": cycle,
        },
    )
