"""Operational project links, independent of approved planning documents."""

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.http import Http404
from django.shortcuts import get_object_or_404
from django.utils.translation import gettext

from governance.models import PlanningAction
from governance.services.planning import can_view_cycle, ensure_cycle_manager, scoped_planning_cycles
from work.models import PlanningActionProjectLink, Project
from work.permissions import can_view_project_summary, project_queryset_for_user
from work.services import _project_activity, create_project


def action_for_user(user, pk, *, edit=False):
    action = get_object_or_404(
        PlanningAction.objects.select_related(
            "plan_revision__plan__cycle", "goal__strategic_objective", "owner"
        ),
        pk=pk,
        plan_revision__plan__cycle__in=scoped_planning_cycles(user),
    )
    cycle = action.plan_revision.plan.cycle
    if action.visibility == "RESTRICTED" and not can_view_cycle(user, cycle, restricted=True):
        raise PermissionDenied(gettext("The action is restricted."))
    if edit:
        ensure_cycle_manager(user, cycle)
        if action.plan_revision.state not in {"DRAFT", "RETURNED", "APPROVED"}:
            raise ValidationError(gettext("Manage the projects in the review in preparation or approved."))
    return action


def eligible_projects(action, user):
    projects = project_queryset_for_user(user)
    if action.plan_revision.plan.cycle.scope != "INSTITUTIONAL":
        projects = projects.filter(unit__in=action.plan_revision.plan.cycle.covered_units.all())
    return projects


@transaction.atomic
def link_project(*, actor, action, project, remove=False):
    action = PlanningAction.objects.select_for_update().get(pk=action.pk)
    action = action_for_user(actor, action.pk, edit=True)
    project = Project.objects.select_for_update().get(pk=project.pk)
    if (
        not can_view_project_summary(actor, project)
        or not eligible_projects(action, actor).filter(pk=project.pk).exists()
    ):
        raise PermissionDenied(gettext("The project is outside its access or the scope of the cycle."))
    if remove:
        changed, _ = PlanningActionProjectLink.objects.filter(action=action, project=project).delete()
    else:
        _, changed = PlanningActionProjectLink.objects.get_or_create(
            action=action, project=project, defaults={"created_by": actor}
        )
    if changed:
        _project_activity(
            project,
            actor,
            "PLANNING_UNLINKED" if remove else "PLANNING_LINKED",
            gettext("Planning link removed.") if remove else gettext("Planning link created."),
            metadata={"action_id": str(action.pk)},
        )
        from governance.services.review_support import record_transition

        record_transition(
            action,
            actor,
            "PLANNING_PROJECT_UNLINK" if remove else "PLANNING_PROJECT_LINK",
            metadata={"project_id": str(project.pk)},
        )
    return project


@transaction.atomic
def create_linked_project(*, actor, action, **values):
    action = action_for_user(actor, action.pk, edit=True)
    project = create_project(actor=actor, **values)
    link_project(actor=actor, action=action, project=project)
    return project


def project_references(action, user):
    return Project.objects.filter(
        planning_action_links__action=action, pk__in=project_queryset_for_user(user).values("pk")
    )


def portfolio_plan_for_user(actor, pk):
    from governance.models import ICTPlan

    try:
        plan = get_object_or_404(
            ICTPlan.objects.select_related("cycle", "current_revision"),
            pk=pk,
            kind__in=["PDTI", "CONSOLIDATED"],
            cycle__in=scoped_planning_cycles(actor),
        )
    except ValidationError as exc:
        raise Http404(gettext("Nonexistent plan.")) from exc
    ensure_cycle_manager(actor, plan.cycle)
    return plan


def portfolio_unit_id(plan):
    if plan.cycle.scope == "INSTITUTIONAL":
        return None
    units = list(plan.cycle.covered_units.values_list("pk", flat=True)[:2])
    return units[0] if len(units) == 1 else None


@transaction.atomic
def link_plan_portfolio(*, actor, plan, portfolio):
    from governance.models import ICTPlan
    from work.models import ManagementPortfolio
    from work.ppm_services import require_manage, save_audited

    # Lock the plan first so concurrent requests cannot create two associations.
    plan = ICTPlan.objects.select_for_update().get(pk=plan.pk)
    portfolio_plan_for_user(actor, plan.pk)
    portfolio = ManagementPortfolio.objects.select_for_update().get(pk=portfolio.pk)
    require_manage(actor, portfolio)
    if portfolio.planning_plan_id == plan.pk:
        return portfolio
    if portfolio.planning_plan_id or ManagementPortfolio.objects.filter(planning_plan=plan).exists():
        raise ValidationError(
            gettext(
                "The IT tactical plan or portfolio already has an association. Open the associated portfolio."
            )
        )
    if portfolio.unit_id != portfolio_unit_id(plan):
        raise ValidationError(
            gettext(
                "The portfolio coverage should comprise the entire IT tactical plan: use the cycle unit or an organizational portfolio for cycles with multiple units."
            )
        )
    portfolio.planning_plan = plan
    save_audited(actor, portfolio)
    from governance.services.review_support import record_transition

    record_transition(plan, actor, "PLANNING_PORTFOLIO_LINK", metadata={"portfolio_id": str(portfolio.pk)})
    return portfolio
