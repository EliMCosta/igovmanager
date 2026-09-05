import django.db.models.deletion
from django.db import migrations, models


def eliminate_apocryphal_objectives(apps, schema_editor):
    """Remove definições de OETIC fora de plano (origin=LEGACY) e identidades órfãs.

    Indicadores escopados exclusivamente a um objetivo apócrifo bloqueiam a migração:
    o vínculo é PROTECT e o escopo único do indicador não pode ser simplesmente nulado.
    """
    Version = apps.get_model("governance", "ICTStrategicObjectiveVersion")
    Identity = apps.get_model("governance", "ICTStrategicObjective")
    Indicator = apps.get_model("governance", "PerformanceIndicator")
    Update = apps.get_model("governance", "PlanningObjectiveUpdate")
    Commitment = apps.get_model("governance", "PlanningIndicatorCommitment")
    Measurement = apps.get_model("governance", "PlanningIndicatorMeasurement")
    Alignment = apps.get_model("governance", "ICTObjectiveAlignment")
    Goal = apps.get_model("governance", "PlanningGoal")
    Action = apps.get_model("governance", "PlanningAction")
    ActionUpdate = apps.get_model("governance", "PlanningActionUpdate")
    Milestone = apps.get_model("governance", "PlanningMilestone")
    BudgetItem = apps.get_model("governance", "PlanningBudgetItem")
    BudgetExecution = apps.get_model("governance", "PlanningBudgetExecution")
    Risk = apps.get_model("governance", "PlanningRisk")
    RiskUpdate = apps.get_model("governance", "PlanningRiskUpdate")

    legacy = Version.objects.filter(origin="LEGACY")
    legacy_ids = list(legacy.values_list("pk", flat=True))
    if not legacy_ids:
        return
    doomed_identities = set(legacy.values_list("objective_id", flat=True))
    doomed_identities -= set(
        Version.objects.exclude(origin="LEGACY").values_list("objective_id", flat=True)
    )
    blocking = Indicator.objects.filter(objective_id__in=doomed_identities).select_related(
        "objective"
    )
    if blocking.exists():
        details = "; ".join(
            f"indicador {indicator.code} → OETIC {indicator.objective.code}"
            for indicator in blocking
        )
        raise RuntimeError(
            "Indicadores escopados apenas a objetivos fora de plano impedem a migração. "
            "Reescope os indicadores a seguir (serviço, processo, contrato ou OEI) e "
            "reexecute: " + details
        )
    Update.objects.filter(objective_version_id__in=legacy_ids).delete()
    commitment_ids = list(
        Commitment.objects.filter(objective_id__in=legacy_ids).values_list("pk", flat=True)
    )
    Measurement.objects.filter(commitment_id__in=commitment_ids).delete()
    Commitment.objects.filter(pk__in=commitment_ids).delete()
    Alignment.objects.filter(ict_objective_version_id__in=legacy_ids).delete()
    goal_ids = list(
        Goal.objects.filter(strategic_objective_id__in=legacy_ids).values_list("pk", flat=True)
    )
    action_ids = list(
        Action.objects.filter(goal_id__in=goal_ids).values_list("pk", flat=True)
    )
    if action_ids:
        # A protected self-reference can come from an action outside the doomed
        # goals. Detach those edges before removing the descendants.
        Action.objects.filter(predecessor_action_id__in=action_ids).update(
            predecessor_action=None
        )
        ActionUpdate.objects.filter(action_id__in=action_ids).delete()
        Milestone.objects.filter(action_id__in=action_ids).delete()
        budget_ids = list(
            BudgetItem.objects.filter(action_id__in=action_ids).values_list("pk", flat=True)
        )
        BudgetExecution.objects.filter(budget_item_id__in=budget_ids).delete()
        BudgetItem.objects.filter(pk__in=budget_ids).delete()
        risk_ids = list(
            Risk.objects.filter(action_id__in=action_ids).values_list("pk", flat=True)
        )
        RiskUpdate.objects.filter(risk_id__in=risk_ids).delete()
        Risk.objects.filter(pk__in=risk_ids).delete()
        Action.objects.filter(pk__in=action_ids).delete()
    Goal.objects.filter(pk__in=goal_ids).delete()
    legacy.delete()
    # GovernançaDecision.objective é SET_NULL: decisões perdem o vínculo automaticamente.
    Identity.objects.filter(pk__in=doomed_identities, versions__isnull=True).delete()
    if schema_editor.connection.vendor == "postgresql":
        # Finish deferred cascade checks before changing the version table.
        schema_editor.execute("SET CONSTRAINTS ALL IMMEDIATE")
        schema_editor.execute("SET CONSTRAINTS ALL DEFERRED")


def noop_reverse(apps, schema_editor):
    pass


class Migration(migrations.Migration):

    dependencies = [
        ("governance", "0026_recompute_review_content_hashes"),
    ]

    operations = [
        migrations.RunPython(eliminate_apocryphal_objectives, noop_reverse),
        migrations.AlterField(
            model_name="ictstrategicobjectiveversion",
            name="plan_revision",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.CASCADE,
                related_name="ict_objective_versions",
                to="governance.ictplanrevision",
            ),
        ),
        migrations.RemoveConstraint(
            model_name="ictstrategicobjectiveversion",
            name="uniq_planning_objective_identity",
        ),
        migrations.AddConstraint(
            model_name="ictstrategicobjectiveversion",
            constraint=models.UniqueConstraint(
                fields=["plan_revision", "objective"],
                name="uniq_planning_objective_identity",
            ),
        ),
        migrations.RemoveConstraint(
            model_name="ictstrategicobjectiveversion",
            name="uniq_legacy_objective_definition",
        ),
        migrations.RemoveConstraint(
            model_name="ictstrategicobjectiveversion",
            name="objective_definition_origin_parent",
        ),
        migrations.RemoveField(
            model_name="ictstrategicobjectiveversion",
            name="origin",
        ),
    ]
