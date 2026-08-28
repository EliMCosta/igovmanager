import uuid

import django.core.validators
import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


def consolidate_objectives(apps, schema_editor):
    Objective = apps.get_model("governance", "GovernanceObjective")
    OldVersion = apps.get_model("governance", "PlanningStrategicObjective")
    Version = apps.get_model("governance", "StrategicObjectiveVersion")

    for objective in Objective.objects.all().iterator():
        definition = Version.objects.create(
            id=uuid.uuid4(),
            objective_id=objective.pk,
            origin="LEGACY",
            visibility="INTERNAL",
            sort_order=100,
            title=objective.title,
            description=objective.description,
            target_description=objective.target_description,
            start_date=objective.start_date,
            target_date=objective.target_date,
            owner_id=objective.owner_id,
        )
        definition.services.set(objective.services.all())
        definition.processes.set(objective.processes.all())

    for old in OldVersion.objects.select_related("plan_revision__plan__cycle").iterator():
        revision = old.plan_revision
        cycle = revision.plan.cycle
        covered_unit_ids = list(cycle.covered_units.values_list("pk", flat=True)[:2])
        unit_id = (
            covered_unit_ids[0] if cycle.scope == "SELECTED_UNITS" and len(covered_unit_ids) == 1 else None
        )
        objective, _ = Objective.objects.get_or_create(
            unit_id=unit_id,
            code=old.code.strip().upper(),
            defaults={
                "title": old.title,
                "description": old.description,
                "owner_id": old.owner_id,
                "start_date": revision.start_date,
                "target_date": revision.end_date,
                "status": "PLANNED",
                "target_description": old.description,
                "progress_percent": 0,
            },
        )
        Version.objects.create(
            id=old.pk,
            created_at=old.created_at,
            updated_at=old.updated_at,
            objective_id=objective.pk,
            plan_revision_id=old.plan_revision_id,
            origin="PLANNING",
            visibility=old.visibility,
            sort_order=old.sort_order,
            theme_id=old.theme_id,
            title=old.title,
            description=old.description,
            target_description=old.description,
            start_date=revision.start_date,
            target_date=revision.end_date,
            owner_id=old.owner_id,
        )


class Migration(migrations.Migration):
    atomic = False

    dependencies = [
        ("core", "0008_alter_capability_code"),
        ("governance", "0017_planning_item_visibility"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name="StrategicObjectiveVersion",
            fields=[
                (
                    "id",
                    models.UUIDField(
                        default=uuid.uuid4,
                        editable=False,
                        primary_key=True,
                        serialize=False,
                    ),
                ),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                (
                    "origin",
                    models.CharField(
                        choices=[
                            ("LEGACY", "Legado fora de plano"),
                            ("PLANNING", "Planejamento de TIC"),
                        ],
                        default="PLANNING",
                        max_length=12,
                    ),
                ),
                (
                    "visibility",
                    models.CharField(
                        choices=[
                            ("PUBLIC", "Público"),
                            ("INTERNAL", "Interno"),
                            ("RESTRICTED", "Restrito"),
                        ],
                        default="INTERNAL",
                        max_length=12,
                    ),
                ),
                ("sort_order", models.PositiveSmallIntegerField(default=100)),
                ("title", models.CharField(max_length=220)),
                ("description", models.TextField()),
                (
                    "target_description",
                    models.TextField(help_text="Resultado mensurável que caracteriza o alcance."),
                ),
                ("start_date", models.DateField()),
                ("target_date", models.DateField()),
                (
                    "objective",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="definitions",
                        to="governance.governanceobjective",
                    ),
                ),
                (
                    "owner",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="strategic_objective_versions",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
                (
                    "plan_revision",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="strategicobjectiveversions",
                        to="governance.ictplanrevision",
                    ),
                ),
                (
                    "processes",
                    models.ManyToManyField(
                        blank=True,
                        related_name="strategic_objective_versions",
                        to="governance.itprocess",
                    ),
                ),
                (
                    "services",
                    models.ManyToManyField(
                        blank=True,
                        related_name="strategic_objective_versions",
                        to="governance.service",
                    ),
                ),
                (
                    "theme",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="objectives",
                        to="governance.planningstrategictheme",
                    ),
                ),
            ],
            options={"ordering": ["sort_order", "created_at"]},
        ),
        migrations.AlterModelOptions(
            name="governanceobjective",
            options={"ordering": ["status", "code"]},
        ),
        migrations.RemoveConstraint(
            model_name="governanceobjective",
            name="uniq_objective_unit_code",
        ),
        migrations.AddField(
            model_name="governanceobjective",
            name="last_monitoring_period",
            field=models.ForeignKey(
                blank=True,
                editable=False,
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name="consolidated_objectives",
                to="governance.planningmonitoringperiod",
            ),
        ),
        migrations.AlterField(
            model_name="governanceobjective",
            name="code",
            field=models.CharField(max_length=60),
        ),
        migrations.AlterField(
            model_name="governanceobjective",
            name="unit",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.PROTECT,
                related_name="objectives",
                to="core.organizationunit",
            ),
        ),
        migrations.RunPython(
            consolidate_objectives,
            migrations.RunPython.noop,
            atomic=True,
        ),
        migrations.AlterField(
            model_name="planninggoal",
            name="strategic_objective",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.PROTECT,
                related_name="goals",
                to="governance.strategicobjectiveversion",
            ),
        ),
        migrations.AlterField(
            model_name="planningindicator",
            name="objective",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.PROTECT,
                related_name="planning_indicators",
                to="governance.strategicobjectiveversion",
            ),
        ),
        migrations.DeleteModel(name="PlanningStrategicObjective"),
        migrations.RemoveField(model_name="governanceobjective", name="description"),
        migrations.RemoveField(model_name="governanceobjective", name="owner"),
        migrations.RemoveField(model_name="governanceobjective", name="processes"),
        migrations.RemoveField(model_name="governanceobjective", name="services"),
        migrations.RemoveField(model_name="governanceobjective", name="start_date"),
        migrations.RemoveField(model_name="governanceobjective", name="target_date"),
        migrations.RemoveField(model_name="governanceobjective", name="target_description"),
        migrations.RemoveField(model_name="governanceobjective", name="title"),
        migrations.AddConstraint(
            model_name="governanceobjective",
            constraint=models.UniqueConstraint(
                condition=models.Q(("unit__isnull", False)),
                fields=("unit", "code"),
                name="uniq_objective_unit_code",
            ),
        ),
        migrations.AddConstraint(
            model_name="governanceobjective",
            constraint=models.UniqueConstraint(
                condition=models.Q(("unit__isnull", True)),
                fields=("code",),
                name="uniq_institutional_objective_code",
            ),
        ),
        migrations.AddConstraint(
            model_name="strategicobjectiveversion",
            constraint=models.UniqueConstraint(
                condition=models.Q(("plan_revision__isnull", False)),
                fields=("plan_revision", "objective"),
                name="uniq_planning_objective_identity",
            ),
        ),
        migrations.AddConstraint(
            model_name="strategicobjectiveversion",
            constraint=models.UniqueConstraint(
                condition=models.Q(("origin", "LEGACY")),
                fields=("objective",),
                name="uniq_legacy_objective_definition",
            ),
        ),
        migrations.AddConstraint(
            model_name="strategicobjectiveversion",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(
                        ("origin", "LEGACY"),
                        ("plan_revision__isnull", True),
                        ("theme__isnull", True),
                    ),
                    models.Q(("origin", "PLANNING"), ("plan_revision__isnull", False)),
                    _connector="OR",
                ),
                name="objective_definition_origin_parent",
            ),
        ),
        migrations.CreateModel(
            name="PlanningObjectiveUpdate",
            fields=[
                (
                    "id",
                    models.UUIDField(
                        default=uuid.uuid4,
                        editable=False,
                        primary_key=True,
                        serialize=False,
                    ),
                ),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                (
                    "status",
                    models.CharField(
                        choices=[
                            ("PLANNED", "Planejado"),
                            ("ACTIVE", "Em execução"),
                            ("AT_RISK", "Em risco"),
                            ("ACHIEVED", "Alcançado"),
                            ("CANCELLED", "Cancelado"),
                        ],
                        max_length=12,
                    ),
                ),
                (
                    "progress_percent",
                    models.PositiveSmallIntegerField(
                        validators=[
                            django.core.validators.MinValueValidator(0),
                            django.core.validators.MaxValueValidator(100),
                        ]
                    ),
                ),
                ("narrative", models.TextField()),
                ("evidence_url", models.URLField(blank=True)),
                (
                    "objective_version",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="monitoring_updates",
                        to="governance.strategicobjectiveversion",
                    ),
                ),
                (
                    "period",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="objective_updates",
                        to="governance.planningmonitoringperiod",
                    ),
                ),
                (
                    "updated_by",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="planning_objective_updates",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
            ],
            options={"ordering": ["objective_version__objective__code"]},
        ),
        migrations.AddConstraint(
            model_name="planningobjectiveupdate",
            constraint=models.UniqueConstraint(
                fields=("period", "objective_version"),
                name="uniq_planning_period_objective_update",
            ),
        ),
    ]
