import django.db.models.deletion
from django.db import migrations, models

from core.database_protection import ensure_identity_triggers

KINDS = {"PETI": "STRATEGIC", "PDTI": "TACTICAL"}
TEMPLATES = {
    "SISP": (
        "SISP — PETI/PDTI",
        "Modelo estruturado em preparação, diagnóstico e planejamento, "
        "com revisão anual e vigência mínima de dois anos para o PDTI.",
    ),
    "STANDARD": (
        "Standard IT planning",
        "Modelo estruturado em preparação, diagnóstico e planejamento, "
        "com revisão anual e vigência mínima de dois anos para o plano tático de TI.",
    ),
}


def _convert(apps, kinds, old_code, new_code):
    for model, field in (("ICTPlan", "kind"), ("PlanningTemplateSection", "applies_to")):
        manager = apps.get_model("governance", model).objects
        for old, new in kinds.items():
            manager.filter(**{field: old}).update(**{field: new})
    name, description = TEMPLATES[new_code]
    apps.get_model("governance", "PlanningTemplate").objects.filter(
        code=old_code, name=TEMPLATES[old_code][0]
    ).update(code=new_code, name=name, description=description)


def forward(apps, schema_editor):
    _convert(apps, KINDS, "SISP", "STANDARD")


def backward(apps, schema_editor):
    _convert(apps, {new: old for old, new in KINDS.items()}, "STANDARD", "SISP")


KIND_CHOICES = [
    ("STRATEGIC", "IT strategic plan"),
    ("TACTICAL", "IT tactical plan"),
    ("CONSOLIDATED", "consolidated strategic/tactical IT plan"),
]


class Migration(migrations.Migration):
    dependencies = [
        ("governance", "0027_supplier_evaluation_contract"),
    ]

    operations = [
        ensure_identity_triggers(reverse=True),
        migrations.RemoveConstraint(model_name="ictplan", name="uniq_cycle_plan_kind"),
        migrations.RunPython(forward, backward),
        migrations.AlterField(
            model_name="ictplan",
            name="kind",
            field=models.CharField(choices=KIND_CHOICES, max_length=16, verbose_name="List"),
        ),
        migrations.AlterField(
            model_name="planningtemplatesection",
            name="applies_to",
            field=models.CharField(
                blank=True,
                choices=KIND_CHOICES,
                help_text="Empty applies the section to the common base of the cycle.",
                max_length=16,
                null=True,
                verbose_name="Applies to",
            ),
        ),
        migrations.AddConstraint(
            model_name="ictplan",
            constraint=models.UniqueConstraint(
                condition=models.Q(("kind", "TACTICAL"), _negated=True),
                fields=("cycle", "kind"),
                name="uniq_cycle_plan_kind",
            ),
        ),
        migrations.RenameField(
            model_name="planningtemplate", old_name="minimum_pdti_months", new_name="minimum_tactical_months"
        ),
        migrations.RenameField(
            model_name="planningtemplate", old_name="minimum_peti_months", new_name="minimum_strategic_months"
        ),
        migrations.RenameField(
            model_name="planningtemplate", old_name="maximum_peti_months", new_name="maximum_strategic_months"
        ),
        migrations.AlterField(
            model_name="ictplanrevision",
            name="strategic_plan_revision",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.PROTECT,
                related_name="tactical_revisions",
                to="governance.ictplanrevision",
                verbose_name="Approved revision of the IT strategic plan",
            ),
        ),
        ensure_identity_triggers(),
    ]
