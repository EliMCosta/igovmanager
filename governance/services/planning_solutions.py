"""One revision-owned decision from accepted needs to authorized actions."""

from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import Q, Sum
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext as _

from core.issues import Issue
from core.localization import format_money
from core.models import CapabilityCode, OrganizationUnit
from core.permissions import has_action_capability
from core.review import record_transition
from governance import models as m
from governance.models import ICTPlanKind
from governance.services import planning_access
from work.project_services import lock_graph


def visible(actor):
    rows = m.PlanningSolution.objects.filter(
        plan_revision__plan__cycle__in=planning_access.scoped_planning_cycles(actor)
    )
    hidden_needs = m.PlanningNeed.objects.exclude(inventory_item__in=planning_access.visible_demands(actor))
    rows = rows.exclude(needs__in=hidden_needs).filter(
        Q(visibility__in=["PUBLIC", "INTERNAL"])
        | Q(
            plan_revision__plan__cycle_id__in=[
                cycle.pk
                for cycle in planning_access.scoped_planning_cycles(actor)
                if planning_access.can_view_cycle(actor, cycle, restricted=True)
            ]
        )
    )
    return rows.distinct()


def related(actor, model):
    from governance.services import planning_assurance, planning_value

    if model is m.ICTPlanRevision:
        return model.objects.filter(plan__cycle__in=planning_access.scoped_planning_cycles(actor))
    if model is m.PlanningSolution:
        return visible(actor)
    if model is m.PlanningSolutionOption:
        return model.objects.filter(solution__in=visible(actor))
    if model is m.PlanningNeed:
        return model.objects.filter(
            inventory_item__in=planning_access.visible_demands(actor),
            campaign__foundation__cycle__in=planning_access.scoped_planning_cycles(actor),
        )
    if model in {
        m.PlanningGoal,
        m.PlanningAction,
        m.ICTStrategicObjectiveVersion,
        m.PlanningTacticalObjective,
        m.PlanningOperationalObjective,
        m.PlanningAnnex,
    }:
        return model.objects.filter(
            plan_revision__plan__cycle__in=planning_access.scoped_planning_cycles(actor)
        ).exclude(
            Q(visibility="RESTRICTED")
            & ~Q(
                plan_revision__plan__cycle_id__in=[
                    c.pk
                    for c in planning_access.scoped_planning_cycles(actor)
                    if planning_access.can_view_cycle(actor, c, restricted=True)
                ]
            )
        )

    if model in {get_user_model(), OrganizationUnit}:
        return planning_value.related(actor, model)
    return planning_assurance.related(actor, model)


def _hidden_links(actor, instance, name):
    relation = getattr(instance, name)
    return relation.exclude(pk__in=related(actor, relation.model))


def _set_links(actor, instance, relations):
    """Replace each link set with the rows chosen, keeping the links the editor may not read: their
    browser or API client never received them, so they cannot have asked to drop them."""
    for name, rows in relations.items():
        relation = getattr(instance, name)
        relation.set([*_hidden_links(actor, instance, name), *rows])


def require(actor, solution, *, consolidate=False, action="update"):
    planning_access.team(actor, solution.plan_revision, consolidate=consolidate, action=action)
    planning_access.editable(solution.plan_revision)
    if not solution._state.adding and not visible(actor).filter(pk=solution.pk).exists():
        raise PermissionDenied
    if not has_action_capability(
        actor, CapabilityCode.PLANNING_MANAGE, action, unit_id=str(solution.unit_id)
    ):
        raise PermissionDenied


def validate_links(solution, needs, goals):
    needs, goals = list(needs), list(goals)
    for need in needs:
        if need.state != "ACCEPTED" or need.campaign.foundation_id != solution.plan_revision.foundation_id:
            raise ValidationError(_("Choose accepted needs from this plan's inventory."))
        if (
            m.PlanningSolution.objects.filter(plan_revision=solution.plan_revision, needs=need)
            .exclude(pk=solution.pk)
            .exists()
        ):
            raise ValidationError(_("A need already belongs to another solution in this revision."))
    allowed_revisions = {solution.plan_revision_id, solution.plan_revision.strategic_plan_revision_id}
    if any(goal.plan_revision_id not in allowed_revisions for goal in goals):
        raise ValidationError(
            _("Choose goals of solution %(code)s from this plan or its authorizing strategic revision.")
            % {"code": solution.code}
        )
    levels = {"PUBLIC": 0, "INTERNAL": 1, "RESTRICTED": 2}
    if any(levels[need.visibility] > levels[solution.visibility] for need in needs):
        raise ValidationError(_("The solution must preserve the visibility of its needs."))


def _decision_basis(solution, needs, goals):
    return (
        solution.analysis_level,
        solution.significant_change,
        solution.high_risk,
        {need.pk for need in needs},
        # A strategic goal and its successor in a newer strategic revision are the same choice: the
        # revision copy and the tactical realignment match them by objective lineage and code (R6-PLAN-01).
        {
            (goal.strategic_objective.objective_id, goal.code) if goal.strategic_objective_id else goal.pk
            for goal in goals
        },
    )


@transaction.atomic
def save_solution(actor, instance, values):
    from governance.services.scoped_records import apply_scoped_values

    lock_graph()
    creating = instance._state.adding
    if not creating:
        instance = m.PlanningSolution.objects.select_for_update().get(pk=instance.pk)
        require(actor, instance)
        decided = _decision_basis(instance, instance.needs.all(), instance.goals.all())
    editable = {f.name for f in instance._meta.get_fields() if f.editable and not f.auto_created}
    if set(values) - editable:
        raise ValidationError(_("Unsupported fields."))
    relations = apply_scoped_values(actor, instance, values, related)
    # Serialize membership decisions across all solutions in a revision.
    instance.plan_revision = m.ICTPlanRevision.objects.select_for_update().get(pk=instance.plan_revision_id)
    require(actor, instance, action="create" if creating else "update")
    needs = relations.get("needs", instance.needs.all() if not instance._state.adding else [])
    goals = relations.get("goals", instance.goals.all() if not instance._state.adding else [])
    validate_links(instance, needs, goals)
    # Descriptive edits keep the choice; a new scope or analysis framing reopens it.
    # The editor never saw the links they cannot read, which the stored choice still counts.
    basis = {
        name: [*rows, *_hidden_links(actor, instance, name)] if name in relations and not creating else rows
        for name, rows in (("needs", needs), ("goals", goals))
    }
    if creating or _decision_basis(instance, basis["needs"], basis["goals"]) != decided:
        instance.state = "DRAFT"
        instance.selected_option = None
        instance.decision_reason = ""
        instance.decided_by = None
        instance.decided_at = None
    instance.save()
    _set_links(actor, instance, relations)
    record_transition(instance, actor, "SOLUTION_SAVED")
    return instance


@transaction.atomic
def save_option(actor, instance, values):
    from governance.services.scoped_records import apply_scoped_values

    lock_graph()
    creating = instance._state.adding
    if not creating:
        instance = m.PlanningSolutionOption.objects.select_for_update().get(pk=instance.pk)
    if set(values) - {f.name for f in instance._meta.fields if f.editable and not f.auto_created}:
        raise ValidationError(_("Unsupported fields."))
    apply_scoped_values(actor, instance, values, related)
    if not instance.solution_id:
        raise ValidationError(_("Create the alternative in a planning solution."))
    solution = m.PlanningSolution.objects.select_for_update().get(pk=instance.solution_id)
    require(actor, solution, action="create" if creating else "update")
    instance.save()
    record_transition(instance, actor, "SOLUTION_OPTION_SAVED")
    return instance


# Approaches that make a complete analysis mandatory, like a significant change or a high risk.
COMPLETE_ANALYSIS_APPROACHES = {"BUILD", "BUY", "PARTNER"}


def choice_issues(solution, option):
    issues = []
    if not solution.needs.exists():
        issues.append(_("Link accepted needs to the solution."))
    if not solution.analysis_reason.strip():
        issues.append(_("Explain the analysis depth."))
    complete = (
        solution.high_risk or solution.significant_change or option.approach in COMPLETE_ANALYSIS_APPROACHES
    )
    if complete and solution.analysis_level != "COMPLETE":
        issues.append(
            _("New solutions, procurement, partnerships and significant changes require complete analysis.")
        )
    if (
        solution.analysis_level == "COMPLETE"
        and solution.options.count() < 2
        and not solution.single_option_reason.strip()
    ):
        issues.append(
            Issue(
                _("Compare viable alternatives or explain why only one is viable."),
                url=reverse("management:planning-value-edit", args=["solutions", solution.pk])
                + "#id_single_option_reason",
            )
        )
    try:
        validate_links(solution, solution.needs.all(), solution.goals.all())
    except ValidationError as exc:
        issues.extend(exc.messages)
    return issues


def unassessed_choice():
    return _("Consolidate the assessment of the proposed alternative before selecting it.")


def assessment_blockers(solution, option=None):
    """What keeps ``option`` (by default the assessed one) from being chosen for want of a current,
    consolidated assessment; empty once it may be chosen. The solution page and select_option ask
    the same (R5-PLAN-01)."""
    from governance.services.planning_assurance import assessment_issues

    assessment = m.PlanningSolutionAssessment.objects.filter(solution=solution).first()
    if assessment is None or option is not None and assessment.option_id != option.pk:
        return [unassessed_choice()]
    return assessment_issues(assessment, current=True)


@transaction.atomic
def select_option(actor, solution, option, reason):
    lock_graph()
    solution = m.PlanningSolution.objects.select_for_update().get(pk=solution.pk)
    require(actor, solution, consolidate=True)
    option = m.PlanningSolutionOption.objects.select_for_update().get(pk=option.pk)
    if option.solution_id != solution.pk or not reason.strip():
        raise ValidationError(_("Choose an alternative of this solution and explain the decision."))
    issues = choice_issues(solution, option) + assessment_blockers(solution, option)
    if issues:
        raise ValidationError(issues)
    solution.selected_option, solution.decision_reason = option, reason.strip()
    solution.decided_by, solution.decided_at = actor, timezone.now()
    solution.state = "SELECTED"
    solution.save()
    record_transition(
        solution, actor, "SOLUTION_SELECTED", metadata={"option": str(option.pk), "reason": reason}
    )
    return solution


def action_issues(action):
    """Every pending item of the action at once, each linked to the page that fixes it."""
    edit = reverse("management:planning-content-edit", args=["action", action.plan_revision_id, action.pk])
    issues = []
    solution = action.solution if action.solution_id else None
    if solution is None:
        issues.append(
            Issue(_("Link action %(code)s to a chosen solution.") % {"code": action.code}, url=edit)
        )
    else:
        if solution.plan_revision_id != action.plan_revision_id:
            issues.append(Issue(_("The action and solution must belong to the same revision."), url=edit))
        if solution.state != "SELECTED" or not solution.selected_option_id:
            issues.append(
                Issue(
                    _("Select the solution before consolidating its actions."),
                    url=reverse("management:planning-value-detail", args=["solutions", solution.pk]),
                )
            )
        if action.needs.exclude(pk__in=solution.needs.values("pk")).exists():
            issues.append(Issue(_("An action can only address needs of its solution."), url=edit))
    goals = set(action.contributing_goals.values_list("pk", flat=True))
    if action.goal_id:
        goals.add(action.goal_id)
    if not goals or (solution and goals - set(solution.goals.values_list("pk", flat=True))):
        issues.append(
            Issue(
                _("Link action %(code)s to measurable goals of its solution.") % {"code": action.code},
                url=edit,
            )
        )
    if not action.execution_scope.strip():
        issues.append(Issue(_("Describe the authorized execution scope."), url=edit))
    return issues


@transaction.atomic
def save_action(actor, instance, values):
    """Save the draft decomposition through the same operation for forms and API."""
    from governance.services.scoped_records import apply_scoped_values

    lock_graph()
    creating = instance._state.adding
    if not creating:
        instance = m.PlanningAction.objects.select_for_update().get(pk=instance.pk)
        planning_access.ensure_cycle_manager(actor, instance.plan_revision.plan.cycle)
        if (
            "plan_revision" in values
            and getattr(values["plan_revision"], "pk", values["plan_revision"]) != instance.plan_revision_id
        ):
            raise ValidationError(_("The plan revision of an action is immutable."))
        planning_access.editable(instance.plan_revision)
        concrete_fields = {f.name: f for f in instance._meta.fields}
        for name, value in values.items():
            field = concrete_fields.get(name)
            if field is None or not field.is_relation or field.related_model is get_user_model():
                continue
            previous_id = getattr(instance, field.attname)
            new_id = getattr(value, "pk", value)
            if (
                previous_id
                and previous_id != new_id
                and not related(actor, field.related_model).filter(pk=previous_id).exists()
            ):
                raise PermissionDenied(_("A linked record is outside your access."))
    many = apply_scoped_values(actor, instance, values, related)
    instance.plan_revision = m.ICTPlanRevision.objects.select_for_update().get(pk=instance.plan_revision_id)
    planning_access.ensure_cycle_manager(
        actor, instance.plan_revision.plan.cycle, action="create" if creating else "update"
    )
    planning_access.editable(instance.plan_revision)
    if instance.solution_id:
        needs = (
            [*many["needs"], *(_hidden_links(actor, instance, "needs") if not creating else ())]
            if "needs" in many
            else list(instance.needs.all() if not creating else [])
        )
        goals = (
            [
                *many["contributing_goals"],
                *(_hidden_links(actor, instance, "contributing_goals") if not creating else ()),
            ]
            if "contributing_goals" in many
            else list(instance.contributing_goals.all() if not creating else [])
        )
        if instance.goal_id:
            goals.append(instance.goal)
        if {n.pk for n in needs} - set(instance.solution.needs.values_list("pk", flat=True)) or {
            g.pk for g in goals
        } - set(instance.solution.goals.values_list("pk", flat=True)):
            raise ValidationError(_("Select needs and goals belonging to the action's solution."))
    instance.save()
    _set_links(actor, instance, many)
    return instance


@transaction.atomic
def derive_from_strategic(actor, solution, tactical_revision):
    """Detail in a tactical revision the solution chosen in the strategic revision it details (PLAN-03).

    The copy keeps the needs, goals, alternatives, assessment and target scenario (without its
    transitions, which name strategic actions). The choice carries over when the copied assessment says
    the same, as in a revision copy; otherwise the team consolidates and chooses it here.
    """
    from governance import architecture_models
    from governance.services import architecture
    from governance.services.planning import ASSESSMENT_RELATIONS, _clone_row, _inherit_selection

    architecture.lock()
    # The audit event below needs the graph lock: take it before the revision row, as plan decisions do.
    lock_graph()
    tactical_revision = (
        m.ICTPlanRevision.objects.select_for_update(of=("self",))
        .select_related("plan__cycle")
        .get(pk=tactical_revision.pk)
    )
    planning_access.ensure_cycle_manager(actor, tactical_revision.plan.cycle, action="create")
    planning_access.editable(tactical_revision)
    solution = visible(actor).filter(pk=solution.pk).first()
    if solution is None:
        raise PermissionDenied
    if (
        tactical_revision.plan.kind != ICTPlanKind.TACTICAL
        or solution.plan_revision_id != tactical_revision.strategic_plan_revision_id
        or solution.state != "SELECTED"
    ):
        raise ValidationError(
            _("Choose a solution selected in the strategic plan this tactical plan details.")
        )
    if m.PlanningSolution.objects.filter(plan_revision=tactical_revision, code=solution.code).exists():
        raise ValidationError(
            _("The tactical plan already details solution %(code)s.") % {"code": solution.code}
        )
    # The same needs, or those of the tactical plan's inventory with the same unit and code.
    accepted = {
        (need.unit_id, need.code): need
        for need in m.PlanningNeed.objects.filter(
            campaign__foundation=tactical_revision.foundation_id, state="ACCEPTED"
        )
    }
    needs = [accepted[key] for need in solution.needs.all() if (key := (need.unit_id, need.code)) in accepted]
    derived = _clone_row(
        solution,
        plan_revision_id=tactical_revision.pk,
        predecessor_id=None,
        selected_option_id=None,
        state="DRAFT",
        decided_by_id=None,
        decided_at=None,
        decision_reason="",
    )
    validate_links(derived, needs, solution.goals.all())
    derived.needs.set(needs)
    derived.goals.set(solution.goals.all())
    options = {option.pk: _clone_row(option, solution_id=derived.pk) for option in solution.options.all()}
    assessment = architecture_models.PlanningSolutionAssessment.objects.filter(solution=solution).first()
    if assessment:
        scenario = (
            _clone_row(assessment.scenario, plan_revision_id=tactical_revision.pk)
            if assessment.scenario_id
            else None
        )
        copy = _clone_row(
            assessment,
            plan_revision_id=tactical_revision.pk,
            solution_id=derived.pk,
            option_id=options[assessment.option_id].pk,
            scenario_id=scenario.pk if scenario else None,
            state="DRAFT",
            completed_by_id=None,
            completed_at=None,
        )
        for field in ASSESSMENT_RELATIONS:
            getattr(copy, field).set(getattr(assessment, field).all())
        _inherit_selection(
            assessment,
            copy,
            actor,
            metadata={"from_solution": str(solution.pk), "from_revision": solution.plan_revision.revision},
        )
    record_transition(
        derived,
        actor,
        "SOLUTION_DERIVED",
        metadata={"from_solution": str(solution.pk), "from_revision": solution.plan_revision.revision},
    )
    return m.PlanningSolution.objects.get(pk=derived.pk)


def plan_issues(revision):
    issues = []
    for solution in m.PlanningSolution.objects.filter(plan_revision=revision):
        url = reverse("management:planning-value-detail", args=["solutions", solution.pk])
        issues += [
            issue if getattr(issue, "url", None) else Issue(issue, url=url)
            for issue in _solution_issues(solution)
        ]
    for action in revision.planningactions.all():
        issues.extend(action_issues(action))
    for detail in revision.planningpersonnelactions.all():
        url = reverse("management:planning-content-edit", args=["personnel", revision.pk, detail.pk])
        if not detail.action_id or detail.action.plan_revision_id != revision.pk:
            issues.append(Issue(_("Link the personnel detail to an action of this plan."), url=url))
        elif detail.needs.exclude(pk__in=detail.action.needs.values("pk")).exists():
            issues.append(Issue(_("Personnel details must address needs covered by their action."), url=url))
    return list(dict.fromkeys(issues))


def _solution_issues(solution):
    from governance.services.planning_assurance import assessment_issues

    issues = []
    if not solution.selected_option_id or solution.state != "SELECTED":
        return [_("Select solution %(code)s with a documented decision.") % {"code": solution.code}]
    issues.extend(choice_issues(solution, solution.selected_option))
    assessment = m.PlanningSolutionAssessment.objects.filter(solution=solution).first()
    if not assessment or assessment.option_id != solution.selected_option_id:
        issues.append(_("The chosen alternative needs its own consolidated assessment."))
    else:
        issues.extend(assessment_issues(assessment, current=True))
    if assessment:
        option = solution.selected_option
        estimate = (
            option.initial_cost
            + option.migration_cost
            + option.retirement_cost
            + option.annual_running_cost * assessment.comparison_years
        )
        budget = (
            m.PlanningBudgetItem.objects.filter(action__solution=solution).aggregate(
                total=Sum("planned_amount")
            )["total"]
            or 0
        )
        if estimate != budget and not solution.reconciliation.strip():
            # The amounts and the field that explains them (R5-PLAN-02).
            issues.append(
                Issue(
                    _(
                        "The alternative's estimate (%(estimate)s) differs from its actions' budgets "
                        "(%(budget)s): explain how they reconcile."
                    )
                    % {"estimate": format_money(estimate), "budget": format_money(budget)},
                    url=reverse("management:planning-value-edit", args=["solutions", solution.pk])
                    + "#id_reconciliation",
                )
            )
    if not solution.goals.exists():
        issues.append(_("Define measurable goals for each solution."))
    # Each goal without an indicator target, named and leading to its form when this revision owns it, as
    # _goal_issues says it (R13-PLAN-03).
    for goal in solution.goals.filter(indicator_commitments__isnull=True).distinct():
        issues.append(
            Issue(
                _("Link an indicator, target value and deadline to goal %(code)s.") % {"code": goal.code},
                url=reverse("management:planning-content-edit", args=["goal", goal.plan_revision_id, goal.pk])
                if goal.plan_revision_id == solution.plan_revision_id
                else None,
                section="actions",
            )
        )
    if solution.needs.exclude(planning_actions__solution=solution).exists():
        issues.append(_("Every need included in a solution requires action coverage."))
    return issues


def payload(revision, *, public=False, restricted=True):
    from governance.services.planning_value import solution_snapshot

    rows = planning_access._visible(
        m.PlanningSolution.objects.filter(plan_revision=revision), public=public, restricted=restricted
    )
    result = []
    for solution in rows.order_by("code"):
        needs = planning_access._visible(solution.needs.all(), public=public, restricted=restricted)
        visible_demands = planning_access._visible(
            m.PlanningDemand.objects.all(), public=public, restricted=restricted
        )
        needs = needs.filter(inventory_item__in=visible_demands)
        if needs.count() != solution.needs.count():
            continue
        result.append(
            {
                "id": str(solution.pk),
                "code": solution.code,
                "title": solution.title,
                "description": solution.description,
                "unit": solution.unit.code,
                "owner": solution.owner.get_full_name() or solution.owner.get_username(),
                "state": solution.state,
                "needs": list(needs.order_by("code").values_list("code", flat=True)),
                "goals": list(
                    planning_access._visible(solution.goals.all(), public=public, restricted=restricted)
                    .order_by("code")
                    .values_list("code", flat=True)
                ),
                "analysis_level": solution.analysis_level,
                "analysis_reason": solution.analysis_reason,
                "choice": solution_snapshot(solution),
            }
        )
    return result


def execution_scope_snapshot(action, target):
    if action.plan_revision.plan.kind == ICTPlanKind.STRATEGIC:
        raise ValidationError(
            _("Detail the strategic macro action in a tactical plan before linking execution.")
        )
    if not action.execution_scope.strip() or not action.solution_id:
        raise ValidationError(
            _("Define the chosen solution and authorized execution scope before linking work.")
        )
    return {
        "scope": action.execution_scope,
        "solution": str(action.solution_id),
        "target": str(target.pk),
        "title": target.title,
        "description": target.description,
        "unit": str(target.unit_id or ""),
    }


def check_execution_scope(link, target):
    if link.scope_snapshot != execution_scope_snapshot(link.action, target):
        raise ValidationError(
            _("The work scope changed. Review and confirm its link to the plan action before starting.")
        )
