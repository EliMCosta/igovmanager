from django import forms
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.translation import gettext as _
from django.views.decorators.http import require_POST

from core.forms import person_label
from governance import models as m
from governance.planning_value_views import CommandForm
from governance.services import planning_access, planning_assurance, planning_solutions
from governance.services.planning_workspace import cycle_url


@login_required
def detail(request, pk):
    solution = get_object_or_404(planning_solutions.visible(request.user), pk=pk)
    editable = True
    try:
        planning_solutions.require(request.user, solution)
    except (PermissionDenied, ValidationError):
        editable = False
    can_consolidate = False
    if editable:
        try:
            planning_solutions.require(request.user, solution, consolidate=True)
            can_consolidate = True
        except (PermissionDenied, ValidationError):
            pass
    assessment = planning_assurance.visible_assessments(request.user).filter(solution=solution).first()
    blockers = planning_solutions.assessment_blockers(solution)
    revision = solution.plan_revision
    # Tactical drafts that may detail this strategic choice (derive_from_strategic's checks).
    pending_tactical_targets = []
    detail_targets = []
    if solution.state == "SELECTED" and revision.plan.kind == m.ICTPlanKind.STRATEGIC:
        pending_tactical_targets = list(
            m.ICTPlanRevision.objects.filter(
                strategic_plan_revision=revision,
                plan__kind=m.ICTPlanKind.TACTICAL,
                state__in=["DRAFT", "RETURNED"],
            )
            .exclude(planningsolutions__code=solution.code)
            .select_related("plan")
        )
        try:
            planning_access.ensure_cycle_manager(request.user, revision.plan.cycle, action="create")
        except PermissionDenied:
            pass
        else:
            detail_targets = pending_tactical_targets
    needs = list(solution.needs.select_related("campaign"))
    for need in needs:
        need.workspace_url = (
            cycle_url(revision.plan.cycle, "needs", foundation=need.campaign.foundation_id)
            + f"#need-{need.pk}"
        )
    comparison_years = assessment.comparison_years if assessment else 1
    options = list(solution.options.all())
    for option in options:
        option.comparison_tco = option.total_cost_for_comparison(comparison_years)
    goals = list(planning_solutions.related(request.user, m.PlanningGoal).filter(solutions=solution))
    actions = list(planning_solutions.related(request.user, m.PlanningAction).filter(solution=solution))
    real_issues = (
        [issue for issue in blockers if issue != planning_assurance.unconsolidated()] if assessment else []
    )
    workflow_steps = [
        _("Register alternatives"),
        _("Assess and consolidate"),
        _("Choose solution"),
        _("Break down into actions"),
    ]
    if solution.state == "SELECTED" and actions:
        if pending_tactical_targets:
            next_action = {
                "action": _("Detail the chosen strategic solution in a tactical plan"),
                "responsible": person_label(revision.plan.cycle.owner),
                "step": 4,
                "can_act": bool(detail_targets),
            }
        else:
            next_action = {
                "action": _("Solution selected and broken down into planned actions"),
                "responsible": "",
                "step": 5,
            }
    elif solution.state == "SELECTED":
        next_action = {
            "action": _("Break down the chosen solution into planned actions"),
            "responsible": person_label(solution.owner),
            "step": 4,
            "can_act": editable,
        }
    elif not blockers:
        next_action = {
            "action": _("Choose the solution option from the consolidated assessment"),
            "responsible": person_label(solution.owner),
            "step": 3,
            "can_act": can_consolidate,
        }
    elif assessment:
        next_action = {
            "action": _("Complete and consolidate the technical assessment"),
            "responsible": person_label(solution.owner),
            "step": 2,
            "can_act": editable if real_issues else can_consolidate,
            "pending": real_issues,
        }
    elif options:
        next_action = {
            "action": _("Assess the registered solution alternatives"),
            "responsible": person_label(solution.owner),
            "step": 2,
            "can_act": editable,
        }
    else:
        next_action = {
            "action": _("Register at least one solution alternative"),
            "responsible": person_label(solution.owner),
            "step": 1,
            "can_act": editable,
        }
    return render(
        request,
        "management/planning_solution_detail.html",
        {
            "solution": solution,
            "record": solution,
            "kind": "solutions",
            "detail_targets": detail_targets,
            "editable": editable,
            "assessment": assessment,
            "comparison_years": comparison_years,
            # The reason beside a disabled "Choose" stands for these and already asks to consolidate;
            # the rest are listed once there is an assessment (R6-PLAN-05).
            "issues": real_issues,
            "choosable": not blockers,
            "unassessed_choice": planning_solutions.unassessed_choice(),
            "options": options,
            "needs": needs,
            "plan_url": cycle_url(revision.plan.cycle, "plan", revision=revision, section="solutions"),
            "goals": goals,
            "actions": actions,
            "next_action": next_action,
            "workflow_steps": workflow_steps,
            "navigation_cycle": revision.plan.cycle,
            "navigation_plan": revision.plan,
        },
    )


@login_required
@require_POST
def derive(request, pk):
    solution = get_object_or_404(planning_solutions.visible(request.user), pk=pk)
    try:
        target = get_object_or_404(
            m.ICTPlanRevision.objects.filter(
                plan__cycle__in=planning_access.scoped_planning_cycles(request.user)
            ),
            pk=request.POST.get("revision"),
        )
    except ValidationError as exc:
        raise Http404 from exc
    try:
        derived = planning_solutions.derive_from_strategic(request.user, solution, target)
    except ValidationError as exc:
        messages.error(request, " ".join(exc.messages))
        return redirect("management:planning-value-detail", kind="solutions", pk=pk)
    messages.success(request, _("Solution detailed in the tactical plan."))
    return redirect("management:planning-value-detail", kind="solutions", pk=derived.pk)


@login_required
def select(request, pk):
    solution = get_object_or_404(planning_solutions.visible(request.user), pk=pk)
    try:
        planning_solutions.require(request.user, solution, consolidate=True)
    except ValidationError as exc:
        # A revision no longer in draft (an old tab or Back): say why on the solution (R6-PLAN-07).
        messages.error(request, " ".join(exc.messages))
        return redirect("management:planning-value-detail", kind="solutions", pk=pk)
    blockers = planning_solutions.assessment_blockers(solution) if request.method == "GET" else []
    if blockers:
        # Nothing to choose yet: say why where the assessment is made, not on an empty form (R5-PLAN-01).
        # A consolidated assessment can still block, e.g. a missing single-alternative reason on legacy
        # data: name the real blocker (R13 review).
        blocked = (
            planning_solutions.unassessed_choice()
            if planning_solutions.unassessed_choice() in blockers
            or planning_assurance.unconsolidated() in blockers
            else " ".join(str(blocker) for blocker in blockers)
        )
        messages.info(request, blocked)
        return redirect("management:planning-value-detail", kind="solutions", pk=pk)

    class Selection(CommandForm):
        option = forms.ModelChoiceField(queryset=solution.options.all(), label=_("Alternative"))
        reason = forms.CharField(widget=forms.Textarea, label=_("Comparison and decision rationale"))

    # A solution with a single alternative chooses that one (R8-PLAN-04).
    options = list(solution.options.values_list("pk", flat=True)[:2])
    form = Selection(request.POST or None, initial={"option": options[0]} if len(options) == 1 else None)
    if request.method == "POST" and form.is_valid():
        try:
            planning_solutions.select_option(request.user, solution, **form.cleaned_data)
        except ValidationError as exc:
            form.add_error(None, exc)
        else:
            messages.success(request, _("Solution selected."))
            return redirect("management:planning-value-detail", kind="solutions", pk=pk)
    return render(
        request,
        "management/form.html",
        {
            "form": form,
            "title": _("Choose the solution"),
            "cancel_url": reverse("management:planning-value-detail", args=["solutions", pk]),
        },
    )
