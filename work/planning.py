"""Operational project links, independent of approved planning documents."""

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.shortcuts import get_object_or_404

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
        raise PermissionDenied("A ação é restrita.")
    if edit:
        ensure_cycle_manager(user, cycle)
        if action.plan_revision.state not in {"DRAFT", "RETURNED", "APPROVED"}:
            raise ValidationError("Gerencie os projetos na revisão em elaboração ou aprovada.")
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
        raise PermissionDenied("O projeto está fora do seu acesso ou da abrangência do ciclo.")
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
            "Vínculo de planejamento removido." if remove else "Vínculo de planejamento criado.",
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
