"""Preserve evidenced choices; ambiguous action coverage remains a draft pending item."""

from django.db import migrations


def forward(apps, schema_editor):
    db = schema_editor.connection.alias
    Solution = apps.get_model("governance", "PlanningSolution")
    Option = apps.get_model("governance", "PlanningSolutionOption")
    Assessment = apps.get_model("governance", "PlanningSolutionAssessment")
    Action = apps.get_model("governance", "PlanningAction")
    Need = apps.get_model("governance", "PlanningNeed")
    Personnel = apps.get_model("governance", "PlanningPersonnelAction")
    for assessment in (
        Assessment.objects.using(db).select_related("demand", "option", "plan_revision").iterator()
    ):
        if not assessment.demand_id or assessment.solution_id:
            continue
        demand, revision = assessment.demand, assessment.plan_revision
        needs = Need.objects.using(db).filter(
            inventory_item=demand, campaign__foundation_id=revision.foundation_id
        )
        if not needs.exists():
            continue
        solution = Solution.objects.using(db).create(
            plan_revision=revision,
            code=f"SOL-{str(assessment.pk)[:12]}",
            title=demand.title,
            description=assessment.requirements,
            unit_id=demand.unit_id,
            owner_id=demand.owner_id,
            visibility=demand.visibility,
            analysis_level="COMPLETE",
            analysis_reason="Imported technical assessment; review the analysis depth and alternatives.",
        )
        solution.needs.set(needs)
        option_map = {}
        for option in Option.objects.using(db).filter(demand=demand, solution__isnull=True):
            values = {
                f.attname: getattr(option, f.attname)
                for f in Option._meta.concrete_fields
                if not f.primary_key and f.name not in {"created_at", "updated_at", "solution"}
            }
            option_map[option.pk] = Option.objects.using(db).create(solution=solution, **values)
        chosen = option_map.get(assessment.option_id)
        if chosen is None:
            continue
        # Retain the reason only when the two former sources actually agreed.
        if demand.selected_option_id == assessment.option_id and demand.decision_reason:
            solution.selected_option = chosen
            solution.decision_reason = demand.decision_reason
            solution.decided_by_id, solution.decided_at = demand.decided_by_id, demand.decided_at
            solution.save(using=db)
        assessment.solution, assessment.option = solution, chosen
        assessment.save(using=db, update_fields=["solution", "option"])
    for action in Action.objects.using(db).filter(solution__isnull=True).iterator():
        needs = set(action.needs.values_list("pk", flat=True))
        matches = list(
            Solution.objects.using(db)
            .filter(plan_revision_id=action.plan_revision_id, needs__in=needs)
            .distinct()
        )
        if len(matches) == 1 and needs <= set(matches[0].needs.values_list("pk", flat=True)):
            action.solution = matches[0]
            action.save(using=db, update_fields=["solution"])
            if action.goal_id:
                matches[0].goals.add(action.goal_id)
    for detail in Personnel.objects.using(db).filter(action__isnull=True).iterator():
        needs = set(detail.needs.values_list("pk", flat=True))
        actions = list(
            Action.objects.using(db)
            .filter(plan_revision_id=detail.plan_revision_id, needs__in=needs)
            .distinct()
        )
        if len(actions) == 1 and needs <= set(actions[0].needs.values_list("pk", flat=True)):
            detail.action = actions[0]
            detail.save(using=db, update_fields=["action"])


class Migration(migrations.Migration):
    dependencies = [("governance", "0036_planning_solutions")]
    operations = [migrations.RunPython(forward, migrations.RunPython.noop)]
