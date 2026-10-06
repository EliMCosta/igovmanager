from django import forms
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.translation import gettext as _

from governance import models as m
from governance.planning_value_views import CommandForm
from governance.services import planning_assurance, planning_solutions
from governance.services.planning_workspace import cycle_url


@login_required
def detail(request, pk):
    solution = get_object_or_404(planning_solutions.visible(request.user), pk=pk)
    editable = True
    try:
        planning_solutions.require(request.user, solution)
    except (PermissionDenied, ValidationError):
        editable = False
    assessment = planning_assurance.visible_assessments(request.user).filter(solution=solution).first()
    revision = solution.plan_revision
    needs = list(solution.needs.select_related("campaign"))
    for need in needs:
        need.workspace_url = (
            cycle_url(revision.plan.cycle, "needs", foundation=need.campaign.foundation_id)
            + f"#need-{need.pk}"
        )
    return render(
        request,
        "management/planning_solution_detail.html",
        {
            "solution": solution,
            "record": solution,
            "kind": "solutions",
            "editable": editable,
            "assessment": assessment,
            "issues": planning_assurance.assessment_issues(assessment, current=True) if assessment else [],
            "options": solution.options.all(),
            "needs": needs,
            "plan_url": cycle_url(revision.plan.cycle, "plan", revision=revision, section="solutions"),
            "goals": planning_solutions.related(request.user, m.PlanningGoal).filter(solutions=solution),
            "actions": planning_solutions.related(request.user, m.PlanningAction).filter(solution=solution),
        },
    )


@login_required
def select(request, pk):
    solution = get_object_or_404(planning_solutions.visible(request.user), pk=pk)
    planning_solutions.require(request.user, solution, consolidate=True)

    class Selection(CommandForm):
        option = forms.ModelChoiceField(queryset=solution.options.all(), label=_("Alternative"))
        reason = forms.CharField(widget=forms.Textarea, label=_("Comparison and decision rationale"))

    form = Selection(request.POST or None)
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
