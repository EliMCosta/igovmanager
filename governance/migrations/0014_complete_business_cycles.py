from django.conf import settings
from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):
    dependencies = [
        ("governance", "0013_explicit_review_workflows"),
    ]

    operations = [
        migrations.AddField(
            model_name="normativerevision",
            name="revoke_reason",
            field=models.TextField(blank=True),
        ),
        migrations.AddField(
            model_name="continuityplan",
            name="retire_reason",
            field=models.TextField(blank=True),
        ),
        migrations.AddField(
            model_name="continuityplan",
            name="retired_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="continuityplan",
            name="retired_by",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.PROTECT,
                related_name="retired_continuity_plans",
                to=settings.AUTH_USER_MODEL,
            ),
        ),
        migrations.AlterField(
            model_name="continuityexercise",
            name="outcome",
            field=models.CharField(
                choices=[
                    ("PLANNED", "Planejado"),
                    ("SUCCESS", "Bem-sucedido"),
                    ("PARTIAL", "Parcial"),
                    ("FAILED", "Falhou"),
                    ("CANCELLED", "Cancelado"),
                ],
                default="PLANNED",
                max_length=12,
            ),
        ),
        migrations.AddField(
            model_name="continuityexercise",
            name="cancellation_reason",
            field=models.TextField(blank=True),
        ),
        migrations.AddField(
            model_name="continuityexercise",
            name="cancelled_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="continuityexercise",
            name="cancelled_by",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.PROTECT,
                related_name="cancelled_continuity_exercises",
                to=settings.AUTH_USER_MODEL,
            ),
        ),
        migrations.AddField(
            model_name="supplierevaluation",
            name="action_completed_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="supplierevaluation",
            name="action_completed_by",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.PROTECT,
                related_name="completed_supplier_actions",
                to=settings.AUTH_USER_MODEL,
            ),
        ),
        migrations.AddField(
            model_name="supplierevaluation",
            name="action_completion_notes",
            field=models.TextField(blank=True),
        ),
        migrations.AddField(
            model_name="supplierevaluation",
            name="action_evidence_url",
            field=models.URLField(blank=True),
        ),
        migrations.AddField(
            model_name="supplierevaluation",
            name="action_responsible",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.PROTECT,
                related_name="responsible_supplier_actions",
                to=settings.AUTH_USER_MODEL,
            ),
        ),
        migrations.AlterField(
            model_name="publication",
            name="resource_type",
            field=models.CharField(
                choices=[
                    ("SERVICE", "Serviço"),
                    ("PROCESS", "Processo"),
                    ("SUPPLIER", "Fornecedor"),
                    ("CONTRACT", "Contrato"),
                    ("PAGE", "Página institucional"),
                    ("NORMATIVE", "Normativo"),
                    ("INDICATOR", "Indicador de desempenho"),
                ],
                max_length=12,
            ),
        ),
        migrations.AddField(
            model_name="publication",
            name="withdraw_reason",
            field=models.TextField(blank=True),
        ),
        migrations.AddField(
            model_name="publication",
            name="withdrawn_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="publication",
            name="withdrawn_by",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.PROTECT,
                related_name="withdrawn_publications",
                to=settings.AUTH_USER_MODEL,
            ),
        ),
    ]
