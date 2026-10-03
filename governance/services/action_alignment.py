"""Objective alignment shared by planning, execution and publications."""

from django.core.exceptions import ValidationError
from django.utils.translation import gettext as _

from governance.models import ICTPlanKind, PlanningVisibility


def validate_action_alignment(action):
    if not action.plan_revision_id:
        return
    # Older clients describe a strategic action through its goal.
    if (
        not any((action.objective_id, action.tactical_objective_id, action.operational_objective_id))
        and action.goal_id
    ):
        action.objective_id = action.goal.strategic_objective_id
    targets = [
        (name, getattr(action, name))
        for name in ("objective", "tactical_objective", "operational_objective")
        if getattr(action, f"{name}_id")
    ]
    if len(targets) != 1:
        raise ValidationError(_("Link exactly one objective."))
    field, objective = targets[0]
    revision = action.plan_revision
    strategic_revision_id = revision.strategic_plan_revision_id or revision.pk
    expected_revision = strategic_revision_id if field == "objective" else revision.pk
    if revision.plan.kind == ICTPlanKind.STRATEGIC and field != "objective":
        raise ValidationError(_("Macro actions of the IT strategic plan have no operational objective."))
    if objective.plan_revision_id != expected_revision:
        raise ValidationError({field: _("Select an objective from the authorizing plan revision.")})
    if (
        field == "operational_objective"
        and objective.tactical_objective.plan_revision_id != revision.pk
        or action.strategic_objective.plan_revision_id != strategic_revision_id
    ):
        raise ValidationError({field: _("Select an objective from the authorizing plan revision.")})
    if action.goal_id:
        goal_field = "strategic_objective" if field == "objective" else field
        if (
            getattr(action.goal, f"{goal_field}_id") != objective.pk
            or action.goal.plan_revision_id != expected_revision
        ):
            raise ValidationError({"goal": _("The goal must belong to the selected objective and revision.")})
    if (
        action.strategic_action_id
        and action.strategic_action.strategic_objective != action.strategic_objective
    ):
        raise ValidationError(
            {"strategic_action": _("The macro action must support the same strategic objective.")}
        )


def alignment_payload(action, *, public=False, restricted=True):
    """Keep legacy approval/authorization hashes byte-compatible where the old format suffices."""
    if action.operational_objective_id:
        return {}
    if (
        action.plan_revision.plan.kind in {ICTPlanKind.STRATEGIC, ICTPlanKind.CONSOLIDATED}
        and action.objective_id
        and action.goal_id
        and action.goal.strategic_objective_id == action.objective_id
    ):
        return {}
    field = "objective" if action.objective_id else "tactical_objective"
    target = getattr(action, field)
    visible = target and (
        target.visibility == PlanningVisibility.PUBLIC
        if public
        else restricted or target.visibility != PlanningVisibility.RESTRICTED
    )
    return {
        "alignment": {
            "level": "STRATEGIC" if field == "objective" else "TACTICAL",
            "objective": target.code if visible else "",
        }
    }


def coverage_warnings(revision, user):
    from governance.models import (
        ICTStrategicObjectiveVersion,
        PlanningAction,
        PlanningOperationalObjective,
        PlanningTacticalObjective,
    )
    from governance.services.planning_workspace import visible

    cycle = revision.plan.cycle
    actions = visible(PlanningAction.objects.filter(plan_revision=revision), user, cycle)
    supported = {action.strategic_objective.pk for action in actions if action.strategic_objective}
    warnings = []
    for objective in visible(
        ICTStrategicObjectiveVersion.objects.filter(
            plan_revision_id=revision.strategic_plan_revision_id or revision.pk
        ),
        user,
        cycle,
    ):
        if objective.pk not in supported:
            warnings.append(_("Objective %(code)s has no execution action.") % {"code": objective.code})
    for objective in visible(PlanningTacticalObjective.objects.filter(plan_revision=revision), user, cycle):
        if (
            not actions.filter(tactical_objective=objective).exists()
            and not actions.filter(operational_objective__tactical_objective=objective).exists()
        ):
            warnings.append(_("Objective %(code)s has no execution action.") % {"code": objective.code})
    for objective in visible(
        PlanningOperationalObjective.objects.filter(plan_revision=revision), user, cycle
    ):
        if not actions.filter(operational_objective=objective).exists():
            warnings.append(_("Objective %(code)s has no execution action.") % {"code": objective.code})
    return warnings
