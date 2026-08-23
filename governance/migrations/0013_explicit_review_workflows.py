import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


SYSTEM_RETURN_REASON = "Fluxo devolvido automaticamente para atribuição de um revisor nominal."


def user_fk(related_name):
    return models.ForeignKey(
        blank=True,
        null=True,
        on_delete=django.db.models.deletion.PROTECT,
        related_name=related_name,
        to=settings.AUTH_USER_MODEL,
    )


def normalize_open_reviews(apps, schema_editor):
    NormativeRevision = apps.get_model("governance", "NormativeRevision")
    Publication = apps.get_model("governance", "Publication")
    ChangeAssessment = apps.get_model("governance", "ChangeAssessment")

    open_instruments = (
        NormativeRevision.objects.filter(state__in=["DRAFT", "REVIEW"])
        .values_list("instrument_id", flat=True)
        .distinct()
    )
    for instrument_id in open_instruments:
        revisions = list(
            NormativeRevision.objects.filter(
                instrument_id=instrument_id,
                state__in=["DRAFT", "REVIEW"],
            ).order_by("-revision")
        )
        current, *obsolete = revisions
        NormativeRevision.objects.filter(pk__in=[item.pk for item in obsolete]).update(
            state="SUPERSEDED"
        )
        if current.state == "REVIEW":
            current.state = "RETURNED"
            current.return_reason = SYSTEM_RETURN_REASON
            current.save(update_fields=["state", "return_reason"])

    Publication.objects.filter(state="REVIEW").update(
        state="RETURNED",
        return_reason=SYSTEM_RETURN_REASON,
    )
    ChangeAssessment.objects.filter(status="ASSESSED").update(
        status="RETURNED",
        return_reason=SYSTEM_RETURN_REASON,
    )


class Migration(migrations.Migration):
    dependencies = [
        ("compliance", "0009_compliancefinding_remediation_summary"),
        ("governance", "0012_alter_publication_resource_type_and_more"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.RemoveConstraint(
            model_name="normativerevision",
            name="uniq_normative_instrument_draft",
        ),
        migrations.AddField(
            model_name="changeassessment",
            name="decision_reviewer",
            field=user_fk("review_change_assessments"),
        ),
        migrations.AddField(
            model_name="changeassessment", name="return_reason", field=models.TextField(blank=True)
        ),
        migrations.AddField(
            model_name="changeassessment", name="returned_at", field=models.DateTimeField(blank=True, null=True)
        ),
        migrations.AddField(
            model_name="changeassessment",
            name="returned_by",
            field=user_fk("returned_change_assessments"),
        ),
        migrations.AddField(
            model_name="continuityplan", name="return_reason", field=models.TextField(blank=True)
        ),
        migrations.AddField(
            model_name="continuityplan", name="returned_at", field=models.DateTimeField(blank=True, null=True)
        ),
        migrations.AddField(
            model_name="continuityplan",
            name="returned_by",
            field=user_fk("returned_continuity_plans"),
        ),
        migrations.AddField(
            model_name="continuityplan", name="reviewer", field=user_fk("review_continuity_plans")
        ),
        migrations.AddField(
            model_name="continuityplan", name="submitted_at", field=models.DateTimeField(blank=True, null=True)
        ),
        migrations.AddField(
            model_name="continuityplan",
            name="submitted_by",
            field=user_fk("submitted_continuity_plans"),
        ),
        migrations.AddField(
            model_name="contractperformancereview", name="return_reason", field=models.TextField(blank=True)
        ),
        migrations.AddField(
            model_name="contractperformancereview",
            name="returned_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="contractperformancereview",
            name="returned_by",
            field=user_fk("returned_contract_performance_reviews"),
        ),
        migrations.AddField(
            model_name="contractperformancereview",
            name="reviewer",
            field=user_fk("review_contract_performance_reviews"),
        ),
        migrations.AddField(
            model_name="contractperformancereview",
            name="submitted_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="contractperformancereview",
            name="submitted_by",
            field=user_fk("submitted_contract_performance_reviews"),
        ),
        migrations.AddField(
            model_name="indicatormeasurement", name="return_reason", field=models.TextField(blank=True)
        ),
        migrations.AddField(
            model_name="indicatormeasurement",
            name="returned_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="indicatormeasurement",
            name="returned_by",
            field=user_fk("returned_indicator_measurements"),
        ),
        migrations.AddField(
            model_name="indicatormeasurement",
            name="reviewer",
            field=user_fk("review_indicator_measurements"),
        ),
        migrations.AddField(
            model_name="indicatormeasurement",
            name="submitted_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="indicatormeasurement",
            name="submitted_by",
            field=user_fk("submitted_indicator_measurements"),
        ),
        migrations.AddField(
            model_name="normativerevision", name="return_reason", field=models.TextField(blank=True)
        ),
        migrations.AddField(
            model_name="normativerevision", name="returned_at", field=models.DateTimeField(blank=True, null=True)
        ),
        migrations.AddField(
            model_name="normativerevision",
            name="returned_by",
            field=user_fk("returned_normative_revisions"),
        ),
        migrations.AddField(
            model_name="normativerevision", name="reviewer", field=user_fk("review_normative_revisions")
        ),
        migrations.AddField(
            model_name="publication", name="return_reason", field=models.TextField(blank=True)
        ),
        migrations.AddField(
            model_name="publication", name="returned_at", field=models.DateTimeField(blank=True, null=True)
        ),
        migrations.AddField(
            model_name="publication", name="returned_by", field=user_fk("returned_publications")
        ),
        migrations.AddField(
            model_name="publication", name="reviewer", field=user_fk("review_publications")
        ),
        migrations.AddField(
            model_name="supplierevaluation", name="return_reason", field=models.TextField(blank=True)
        ),
        migrations.AddField(
            model_name="supplierevaluation", name="returned_at", field=models.DateTimeField(blank=True, null=True)
        ),
        migrations.AddField(
            model_name="supplierevaluation",
            name="returned_by",
            field=user_fk("returned_supplier_evaluations"),
        ),
        migrations.AddField(
            model_name="supplierevaluation", name="reviewer", field=user_fk("review_supplier_evaluations")
        ),
        migrations.AddField(
            model_name="supplierevaluation", name="submitted_at", field=models.DateTimeField(blank=True, null=True)
        ),
        migrations.AddField(
            model_name="supplierevaluation",
            name="submitted_by",
            field=user_fk("submitted_supplier_evaluations"),
        ),
        migrations.RunPython(normalize_open_reviews, migrations.RunPython.noop),
        migrations.AlterField(
            model_name="changeassessment",
            name="status",
            field=models.CharField(
                choices=[
                    ("DRAFT", "Rascunho"),
                    ("ASSESSED", "Avaliada"),
                    ("RETURNED", "Devolvida"),
                    ("APPROVED", "Aprovada"),
                    ("REJECTED", "Rejeitada"),
                    ("IMPLEMENTED", "Implementada"),
                    ("FAILED", "Falhou"),
                    ("CANCELLED", "Cancelada"),
                ],
                default="DRAFT",
                max_length=12,
            ),
        ),
        migrations.AlterField(
            model_name="continuityplan",
            name="status",
            field=models.CharField(
                choices=[
                    ("DRAFT", "Rascunho"),
                    ("REVIEW", "Em revisão"),
                    ("RETURNED", "Devolvido"),
                    ("APPROVED", "Aprovado"),
                    ("REVIEW_REQUIRED", "Revisão necessária"),
                    ("RETIRED", "Retirado"),
                ],
                default="DRAFT",
                max_length=20,
            ),
        ),
        migrations.AlterField(
            model_name="contractperformancereview",
            name="state",
            field=models.CharField(
                choices=[
                    ("DRAFT", "Rascunho"),
                    ("REVIEW", "Em revisão"),
                    ("RETURNED", "Devolvida"),
                    ("APPROVED", "Aprovada"),
                ],
                default="DRAFT",
                max_length=12,
            ),
        ),
        migrations.AlterField(
            model_name="indicatormeasurement",
            name="state",
            field=models.CharField(
                choices=[
                    ("DRAFT", "Rascunho"),
                    ("REVIEW", "Em revisão"),
                    ("RETURNED", "Devolvida"),
                    ("APPROVED", "Aprovada"),
                ],
                default="DRAFT",
                max_length=12,
            ),
        ),
        migrations.AlterField(
            model_name="normativerevision",
            name="state",
            field=models.CharField(
                choices=[
                    ("DRAFT", "Rascunho"),
                    ("REVIEW", "Em revisão"),
                    ("RETURNED", "Devolvido"),
                    ("APPROVED", "Aprovado"),
                    ("SUPERSEDED", "Substituído"),
                    ("REVOKED", "Revogado"),
                ],
                default="DRAFT",
                max_length=12,
            ),
        ),
        migrations.AlterField(
            model_name="publication",
            name="state",
            field=models.CharField(
                choices=[
                    ("DRAFT", "Rascunho"),
                    ("REVIEW", "Em revisão"),
                    ("RETURNED", "Devolvido"),
                    ("PUBLISHED", "Publicado"),
                    ("WITHDRAWN", "Retirado"),
                ],
                default="DRAFT",
                max_length=12,
            ),
        ),
        migrations.AlterField(
            model_name="supplierevaluation",
            name="state",
            field=models.CharField(
                choices=[
                    ("DRAFT", "Rascunho"),
                    ("REVIEW", "Em revisão"),
                    ("RETURNED", "Devolvida"),
                    ("APPROVED", "Aprovada"),
                ],
                default="DRAFT",
                max_length=12,
            ),
        ),
        migrations.AddConstraint(
            model_name="normativerevision",
            constraint=models.UniqueConstraint(
                condition=models.Q(state__in=["DRAFT", "REVIEW", "RETURNED"]),
                fields=("instrument",),
                name="uniq_normative_instrument_open",
            ),
        ),
    ]
