from datetime import timedelta

from django.db import migrations, models

from core.database_protection import ensure_identity_triggers


def month_to_period(apps, schema_editor):
    Review = apps.get_model("governance", "ContractPerformanceReview")
    for review in Review.objects.all().only("pk", "reference_month"):
        start = review.reference_month
        end = (start + timedelta(days=32)).replace(day=1) - timedelta(days=1)
        Review.objects.filter(pk=review.pk).update(kind="PERIODIC", period_start=start, period_end=end)


def period_to_month(apps, schema_editor):
    Review = apps.get_model("governance", "ContractPerformanceReview")
    for review in Review.objects.all().only("pk", "period_start"):
        Review.objects.filter(pk=review.pk).update(reference_month=review.period_start.replace(day=1))


class Migration(migrations.Migration):
    dependencies = [
        ("governance", "0043_contract_final_report"),
    ]

    operations = [
        ensure_identity_triggers(reverse=True),
        migrations.AddField(
            model_name="contractperformancereview",
            name="kind",
            field=models.CharField(
                choices=[
                    ("PERIODIC", "Periodic (e.g. monthly)"),
                    ("ONE_OFF", "One-off delivery"),
                    ("ON_DEMAND", "On demand"),
                ],
                default="PERIODIC",
                max_length=12,
                verbose_name="Monitoring type",
            ),
        ),
        migrations.AddField(
            model_name="contractperformancereview",
            name="period_start",
            field=models.DateField(null=True, verbose_name="Start of period"),
        ),
        migrations.AddField(
            model_name="contractperformancereview",
            name="period_end",
            field=models.DateField(null=True, verbose_name="End of period"),
        ),
        migrations.AlterField(
            model_name="contractperformancereview",
            name="reference_month",
            field=models.DateField(null=True, verbose_name="Reference month"),
        ),
        migrations.RunPython(month_to_period, period_to_month),
        migrations.RemoveConstraint(
            model_name="contractperformancereview",
            name="uniq_contract_review_month",
        ),
        migrations.RemoveField(
            model_name="contractperformancereview",
            name="reference_month",
        ),
        migrations.AlterField(
            model_name="contractperformancereview",
            name="period_start",
            field=models.DateField(verbose_name="Start of period"),
        ),
        migrations.AlterField(
            model_name="contractperformancereview",
            name="period_end",
            field=models.DateField(verbose_name="End of period"),
        ),
        migrations.AlterModelOptions(
            name="contractperformancereview",
            options={
                "ordering": ["-period_end", "contract__number"],
                "verbose_name": "Execution monitoring record",
                "verbose_name_plural": "Execution monitoring records",
            },
        ),
        migrations.AddConstraint(
            model_name="contractperformancereview",
            constraint=models.CheckConstraint(
                condition=models.Q(("period_end__gte", models.F("period_start"))),
                name="review_period_order",
            ),
        ),
        ensure_identity_triggers(),
    ]
