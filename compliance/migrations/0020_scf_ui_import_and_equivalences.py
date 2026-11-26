"""Add UI XLSX import fields, canonical body/statement hashes, and control/AO equivalence models."""

from collections import defaultdict
import hashlib
import json
import uuid

from django.conf import settings
from django.db import migrations, models
import django.db.models.deletion

from core.database_protection import ensure_identity_triggers


def _norm(text: str) -> str:
    return " ".join(str(text or "").split())


def _body_hash(control, objective_statements) -> str:
    payload = {
        "title": _norm(control.title),
        "description": _norm(control.description),
        "question": _norm(control.question),
        "maturity_criteria": {str(k): _norm(v) for k, v in (control.maturity_criteria or {}).items()},
        "deprecated": bool(control.deprecated),
        "objective_statements": sorted(_norm(stmt) for stmt in objective_statements),
    }
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(encoded).hexdigest()


def backfill(apps, schema_editor):
    alias = schema_editor.connection.alias
    SCFControl = apps.get_model("compliance", "SCFControl")
    SCFAssessmentObjective = apps.get_model("compliance", "SCFAssessmentObjective")

    objectives = list(SCFAssessmentObjective.objects.using(alias).all())
    statements_by_control: defaultdict = defaultdict(list)
    for ao in objectives:
        ao.statement_hash = hashlib.sha256(_norm(ao.statement).encode()).hexdigest()
        statements_by_control[ao.control_id].append(ao.statement)
    if objectives:
        SCFAssessmentObjective.objects.using(alias).bulk_update(
            objectives, ["statement_hash"], batch_size=1000
        )

    controls = list(SCFControl.objects.using(alias).all())
    for control in controls:
        control.body_hash = _body_hash(control, statements_by_control.get(control.pk, ()))
    if controls:
        SCFControl.objects.using(alias).bulk_update(controls, ["body_hash"], batch_size=500)


class Migration(migrations.Migration):
    dependencies = [
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
        ("compliance", "0019_scf_active_edition_and_requirement_hash"),
    ]

    operations = [
        ensure_identity_triggers(reverse=True),
        migrations.AddField(
            model_name="scfcatalogimport",
            name="import_format",
            field=models.CharField(
                choices=[("CSV_LEGACY", "Legacy CSV"), ("XLSX", "SCF Excel workbook")],
                default="CSV_LEGACY",
                max_length=16,
                verbose_name="Import format",
            ),
        ),
        migrations.AddField(
            model_name="scfcatalogimport",
            name="staged_bundle",
            field=models.BinaryField(blank=True, editable=False, null=True, verbose_name="Staged bundle"),
        ),
        migrations.AddField(
            model_name="scfcatalogimport",
            name="confirmed_by",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.PROTECT,
                related_name="confirmed_scf_catalog_imports",
                to=settings.AUTH_USER_MODEL,
                verbose_name="Confirmed by",
            ),
        ),
        migrations.AddField(
            model_name="scfcatalogimport",
            name="installed_release",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.PROTECT,
                related_name="import_batches",
                to="compliance.scfcatalogrelease",
                verbose_name="Installed release",
            ),
        ),
        migrations.AddField(
            model_name="scfcatalogimport",
            name="mapping_overrides",
            field=models.JSONField(blank=True, default=dict, verbose_name="Mapping overrides"),
        ),
        migrations.AddField(
            model_name="scfcatalogimport",
            name="equivalence_overrides",
            field=models.JSONField(blank=True, default=dict, verbose_name="Equivalence overrides"),
        ),
        migrations.AlterField(
            model_name="scfcatalogimport",
            name="status",
            field=models.CharField(
                choices=[
                    ("UPLOADED", "Received"),
                    ("VALIDATING", "Validating"),
                    ("NEEDS_MAPPING", "Needs column mapping"),
                    ("VALIDATED", "Validated"),
                    ("PROCESSING", "Importing"),
                    ("COMPLETED", "Completed"),
                    ("FAILED", "Failed"),
                ],
                default="UPLOADED",
                max_length=16,
                verbose_name="Status",
            ),
        ),
        migrations.AddField(
            model_name="scfcontrol",
            name="body_hash",
            field=models.CharField(
                blank=True, db_index=True, max_length=64, verbose_name="Canonical body hash"
            ),
        ),
        migrations.AddField(
            model_name="scfassessmentobjective",
            name="statement_hash",
            field=models.CharField(blank=True, db_index=True, max_length=64),
        ),
        migrations.CreateModel(
            name="SCFControlEquivalence",
            fields=[
                (
                    "id",
                    models.UUIDField(
                        default=uuid.uuid4,
                        editable=False,
                        primary_key=True,
                        serialize=False,
                        verbose_name="Id",
                    ),
                ),
                ("created_at", models.DateTimeField(auto_now_add=True, verbose_name="Created at")),
                ("updated_at", models.DateTimeField(auto_now=True, verbose_name="Updated at")),
                (
                    "match_kind",
                    models.CharField(
                        choices=[
                            ("EXACT_CODE", "Same code"),
                            ("CONTENT_EXACT", "Identical content"),
                            ("MANUAL", "Confirmed mapping"),
                        ],
                        default="EXACT_CODE",
                        max_length=16,
                        verbose_name="Match kind",
                    ),
                ),
                ("content_equal", models.BooleanField(default=False, verbose_name="Identical content")),
                (
                    "source_control",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="outgoing_equivalences",
                        to="compliance.scfcontrol",
                        verbose_name="Source control",
                    ),
                ),
                (
                    "source_release",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="outgoing_control_equivalences",
                        to="compliance.scfcatalogrelease",
                        verbose_name="Source release",
                    ),
                ),
                (
                    "target_control",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="incoming_equivalences",
                        to="compliance.scfcontrol",
                        verbose_name="Target control",
                    ),
                ),
                (
                    "target_release",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="incoming_control_equivalences",
                        to="compliance.scfcatalogrelease",
                        verbose_name="Target release",
                    ),
                ),
            ],
            options={
                "verbose_name": "SCF control equivalence",
                "verbose_name_plural": "SCF control equivalences",
            },
        ),
        migrations.CreateModel(
            name="SCFObjectiveEquivalence",
            fields=[
                (
                    "id",
                    models.UUIDField(
                        default=uuid.uuid4,
                        editable=False,
                        primary_key=True,
                        serialize=False,
                        verbose_name="Id",
                    ),
                ),
                ("created_at", models.DateTimeField(auto_now_add=True, verbose_name="Created at")),
                ("updated_at", models.DateTimeField(auto_now=True, verbose_name="Updated at")),
                (
                    "match_kind",
                    models.CharField(
                        choices=[
                            ("EXACT_CODE", "Same code"),
                            ("CONTENT_EXACT", "Identical content"),
                            ("MANUAL", "Confirmed mapping"),
                        ],
                        default="EXACT_CODE",
                        max_length=16,
                        verbose_name="Match kind",
                    ),
                ),
                (
                    "control_equivalence",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="objective_equivalences",
                        to="compliance.scfcontrolequivalence",
                        verbose_name="Control equivalence",
                    ),
                ),
                (
                    "source_objective",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="outgoing_equivalences",
                        to="compliance.scfassessmentobjective",
                        verbose_name="Source objective",
                    ),
                ),
                (
                    "target_objective",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="incoming_equivalences",
                        to="compliance.scfassessmentobjective",
                        verbose_name="Target objective",
                    ),
                ),
            ],
            options={
                "verbose_name": "SCF objective equivalence",
                "verbose_name_plural": "SCF objective equivalences",
            },
        ),
        migrations.AddConstraint(
            model_name="scfcontrolequivalence",
            constraint=models.UniqueConstraint(
                fields=("source_release", "target_release", "source_control"),
                name="uniq_scf_ctrl_equiv_source",
            ),
        ),
        migrations.AddConstraint(
            model_name="scfcontrolequivalence",
            constraint=models.UniqueConstraint(
                fields=("source_release", "target_release", "target_control"),
                name="uniq_scf_ctrl_equiv_target",
            ),
        ),
        migrations.AddConstraint(
            model_name="scfobjectiveequivalence",
            constraint=models.UniqueConstraint(
                fields=("control_equivalence", "source_objective"),
                name="uniq_scf_ao_equiv_source",
            ),
        ),
        migrations.AddConstraint(
            model_name="scfobjectiveequivalence",
            constraint=models.UniqueConstraint(
                fields=("control_equivalence", "target_objective"),
                name="uniq_scf_ao_equiv_target",
            ),
        ),
        migrations.RunPython(backfill, migrations.RunPython.noop),
        ensure_identity_triggers(),
    ]
