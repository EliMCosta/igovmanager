import datetime
import hashlib
import json
import uuid

import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models
from django.utils.text import slugify


LEVEL_LABELS = {
    "STRATEGIC": "Estratégico",
    "TACTICAL": "Tático",
    "OPERATIONAL": "Operacional",
}
NATURE_LABELS = {
    "INPUT": "Insumo",
    "PROCESS": "Processo",
    "OUTPUT": "Produto",
    "OUTCOME": "Resultado",
    "IMPACT": "Impacto",
}
DIRECTION_LABELS = {
    "AT_LEAST": "Quanto maior, melhor",
    "AT_MOST": "Quanto menor, melhor",
    "EXACT": "Valor exato",
}
PERIOD_LABELS = {
    "MONTHLY": "Mensal",
    "BIMONTHLY": "Bimestral",
    "QUARTERLY": "Trimestral",
    "SEMIANNUAL": "Semestral",
    "ANNUAL": "Anual",
    "ON_DEMAND": "Sob demanda",
}
OLD_DIRECTIONS = {"HIGHER": "AT_LEAST", "LOWER": "AT_MOST", "EXACT": "EXACT"}


def _user_label(user):
    full_name = " ".join(
        value.strip()
        for value in (user.first_name or "", user.last_name or "")
        if value.strip()
    )
    return full_name or user.username


def _objective_label(apps, objective):
    Version = apps.get_model("governance", "ICTStrategicObjectiveVersion")
    today = datetime.date.today()
    versions = Version.objects.filter(objective_id=objective.pk)
    definition = (
        versions.filter(
            origin="PLANNING",
            plan_revision__state__in=["APPROVED", "SUPERSEDED"],
            start_date__lte=today,
            target_date__gte=today,
        )
        .order_by("-start_date", "-plan_revision__approved_at")
        .first()
    )
    if definition is None:
        definition = (
            versions.filter(
                origin="PLANNING",
                plan_revision__state__in=["APPROVED", "SUPERSEDED"],
                target_date__lt=today,
            )
            .order_by("-target_date", "-plan_revision__approved_at")
            .first()
        )
    if definition is None:
        definition = versions.filter(origin="LEGACY").first()
    if definition is None:
        definition = (
            versions.filter(
                origin="PLANNING",
                plan_revision__state="APPROVED",
                start_date__gt=today,
            )
            .order_by("start_date", "plan_revision__approved_at")
            .first()
        )
    return f"{objective.code} — {definition.title if definition else objective.code}"


def _snapshot(apps, indicator):
    if indicator.service_id:
        scope = {
            "type": "SERVICE",
            "id": str(indicator.service_id),
            "label": indicator.service.name,
        }
    elif indicator.process_id:
        scope = {
            "type": "PROCESS",
            "id": str(indicator.process_id),
            "label": f"{indicator.process.code} — {indicator.process.name}",
        }
    elif indicator.contract_id:
        scope = {
            "type": "CONTRACT",
            "id": str(indicator.contract_id),
            "label": f"{indicator.contract.number}/{indicator.contract.year}",
        }
    else:
        scope = {
            "type": "OBJECTIVE",
            "id": str(indicator.objective_id),
            "label": _objective_label(apps, indicator.objective),
        }
    return {
        "id": str(indicator.pk),
        "code": indicator.code,
        "name": indicator.name,
        "description": indicator.description,
        "unit_id": str(indicator.unit_id) if indicator.unit_id else "",
        "unit": indicator.unit.code if indicator.unit_id else "",
        "owner_id": str(indicator.owner_id),
        "owner": _user_label(indicator.owner),
        "scope": scope,
        "unit_of_measure": {
            "id": str(indicator.unit_of_measure_id),
            "label": indicator.unit_of_measure.label,
        },
        "management_level": {
            "code": indicator.management_level,
            "label": LEVEL_LABELS[indicator.management_level],
        },
        "nature": {
            "code": indicator.nature,
            "label": NATURE_LABELS[indicator.nature],
        },
        "direction": {
            "code": indicator.direction,
            "label": DIRECTION_LABELS[indicator.direction],
        },
        "periodicity": {
            "code": indicator.periodicity,
            "label": PERIOD_LABELS[indicator.periodicity],
        },
        "calculation_method": indicator.calculation_method,
    }


def _digest(snapshot):
    scope = snapshot["scope"]
    scope_ids = {
        "service_id": None,
        "process_id": None,
        "contract_id": None,
        "objective_id": None,
    }
    scope_ids[f"{scope['type'].lower()}_id"] = scope["id"]
    payload = {
        "code": snapshot["code"],
        "name": snapshot["name"],
        "description": snapshot["description"],
        "unit_id": snapshot["unit_id"] or None,
        "owner_id": snapshot["owner_id"],
        **scope_ids,
        "unit_of_measure_id": snapshot["unit_of_measure"]["id"],
        "direction": snapshot["direction"]["code"],
        "periodicity": snapshot["periodicity"]["code"],
        "calculation_method": snapshot["calculation_method"],
        "management_level": snapshot["management_level"]["code"],
        "nature": snapshot["nature"]["code"],
    }
    payload = {key: value for key, value in payload.items() if value is not None}
    return hashlib.sha256(
        json.dumps(
            payload,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
        ).encode()
    ).hexdigest()


def _measure_unit(apps, label):
    ReferenceValue = apps.get_model("governance", "ReferenceValue")
    normalized = label.strip()
    if not normalized:
        raise RuntimeError("Unidade de medida vazia em indicador de planejamento.")
    existing = ReferenceValue.objects.filter(
        kind="INDICATOR_UNIT", label__iexact=normalized
    ).first()
    if existing:
        return existing
    stem = (slugify(normalized).replace("-", "_").upper() or "UNIDADE")[:48]
    base = f"MIGRATED_{stem}"
    code = base[:60]
    suffix = 1
    while ReferenceValue.objects.filter(kind="INDICATOR_UNIT", code=code).exists():
        suffix += 1
        ending = f"_{suffix}"
        code = f"{base[:60 - len(ending)]}{ending}"
    return ReferenceValue.objects.create(
        id=uuid.uuid4(),
        kind="INDICATOR_UNIT",
        code=code,
        label=normalized,
        description="",
        sort_order=100,
        active=True,
    )


def _classification(indicator):
    if indicator.objective_id:
        return "STRATEGIC", "OUTCOME"
    if indicator.process_id:
        return "OPERATIONAL", "PROCESS"
    if indicator.service_id:
        return "OPERATIONAL", "OUTPUT"
    return "OPERATIONAL", "INPUT"


def migrate_indicator_portfolio(apps, schema_editor):
    PerformanceIndicator = apps.get_model("governance", "PerformanceIndicator")
    Commitment = apps.get_model("governance", "PlanningIndicatorCommitment")
    ObjectiveVersion = apps.get_model(
        "governance", "ICTStrategicObjectiveVersion"
    )
    PlanningIndicatorMeasurement = apps.get_model(
        "governance", "PlanningIndicatorMeasurement"
    )
    IndicatorMeasurement = apps.get_model("governance", "IndicatorMeasurement")
    PlanningDecision = apps.get_model("governance", "PlanningDecision")

    canonical_indicators = PerformanceIndicator.objects.select_related(
        "unit",
        "owner",
        "service",
        "process",
        "contract",
        "objective",
        "unit_of_measure",
    )
    for indicator in canonical_indicators.iterator():
        indicator.management_level, indicator.nature = _classification(indicator)
        indicator.definition_hash = _digest(_snapshot(apps, indicator))
        indicator.save(
            update_fields=["management_level", "nature", "definition_hash"]
        )

    conflicts = []
    commitments = Commitment.objects.select_related(
        "indicator",
        "objective__objective",
        "owner",
        "plan_revision__plan__cycle",
    ).order_by("-created_at", "-pk")
    for commitment in commitments.iterator():
        revision = commitment.plan_revision
        cycle = revision.plan.cycle
        indicator = commitment.indicator
        objective_version = commitment.objective
        if revision.plan.kind == "PDTI":
            if not revision.strategic_plan_revision_id:
                conflicts.append(
                    f"compromisso {commitment.pk} ({commitment.code}): revisão PDTI "
                    "sem revisão PETI vinculada"
                )
                continue
            objective_version = (
                ObjectiveVersion.objects.select_related("objective")
                .filter(
                    plan_revision_id=revision.strategic_plan_revision_id,
                    objective_id=commitment.objective.objective_id,
                )
                .first()
            )
            if objective_version is None:
                conflicts.append(
                    f"compromisso {commitment.pk} ({commitment.code}): o objetivo "
                    f"{commitment.objective.objective_id} não possui versão na revisão "
                    f"PETI {revision.strategic_plan_revision_id}"
                )
                continue

        if indicator is not None and indicator.periodicity != cycle.monitoring_cadence:
            conflicts.append(
                f"compromisso {commitment.pk} ({commitment.code}): cadência "
                f"{cycle.monitoring_cadence} versus periodicidade {indicator.periodicity}"
            )
            continue
        if (
            indicator is not None
            and revision.plan.kind == "PETI"
            and indicator.management_level != "STRATEGIC"
        ):
            conflicts.append(
                f"compromisso {commitment.pk} ({commitment.code}): PETI vinculado ao "
                f"indicador não estratégico {indicator.pk}"
            )
            continue
        if (
            indicator is not None
            and revision.plan.kind == "PDTI"
            and indicator.management_level not in {"TACTICAL", "OPERATIONAL"}
        ):
            conflicts.append(
                f"compromisso {commitment.pk} ({commitment.code}): indicador estratégico "
                "de PDTI deve ser reutilizado a partir do compromisso do PETI"
            )
            continue

        if indicator is None:
            code = commitment.code.strip().upper()
            if not code or len(code) > 40:
                conflicts.append(
                    f"compromisso {commitment.pk}: código canônico inválido {code!r}"
                )
                continue
            objective = objective_version.objective
            covered_units = list(cycle.covered_units.values_list("pk", flat=True)[:2])
            unit_id = objective.unit_id or (
                covered_units[0] if len(covered_units) == 1 else None
            )
            level = "TACTICAL" if revision.plan.kind == "PDTI" else "STRATEGIC"
            duplicate = canonical_indicators.filter(
                unit_id=unit_id, code=code
            ).first()
            if duplicate:
                incompatibilities = []
                if duplicate.objective_id != objective.pk:
                    incompatibilities.append("objetivo diferente")
                if duplicate.management_level != level:
                    incompatibilities.append("nível de gestão diferente")
                if duplicate.nature != "OUTCOME":
                    incompatibilities.append("natureza diferente")
                if duplicate.periodicity != cycle.monitoring_cadence:
                    incompatibilities.append("periodicidade diferente")
                if incompatibilities:
                    conflicts.append(
                        f"compromisso {commitment.pk}: código {code} já usado pelo "
                        f"indicador incompatível {duplicate.pk} no mesmo escopo "
                        f"({', '.join(incompatibilities)})"
                    )
                    continue
                indicator = duplicate
            else:
                unit_of_measure = _measure_unit(apps, commitment.unit_of_measure)
                indicator = PerformanceIndicator.objects.create(
                    id=uuid.uuid4(),
                    code=code,
                    name=commitment.name,
                    description=commitment.description,
                    unit_id=unit_id,
                    owner_id=commitment.owner_id,
                    objective_id=objective.pk,
                    unit_of_measure_id=unit_of_measure.pk,
                    management_level=level,
                    nature="OUTCOME",
                    direction=OLD_DIRECTIONS[commitment.direction],
                    target_value=commitment.target_value,
                    warning_value=None,
                    periodicity=cycle.monitoring_cadence,
                    calculation_method=commitment.calculation_method,
                    deduction_rule="",
                    weight="100.00",
                    active=True,
                    definition_hash="",
                )
                indicator = canonical_indicators.get(pk=indicator.pk)
                indicator.definition_hash = _digest(_snapshot(apps, indicator))
                indicator.save(update_fields=["definition_hash"])
        else:
            indicator = canonical_indicators.get(pk=indicator.pk)

        accepted_snapshot = _snapshot(apps, indicator)
        accepted_unit = _measure_unit(apps, commitment.unit_of_measure)
        accepted_snapshot.update(
            {
                "code": commitment.code,
                "name": commitment.name,
                "description": commitment.description,
                "owner_id": str(commitment.owner_id),
                "owner": _user_label(commitment.owner),
                "unit_of_measure": {
                    "id": str(accepted_unit.pk),
                    "label": accepted_unit.label,
                },
                "direction": {
                    "code": OLD_DIRECTIONS[commitment.direction],
                    "label": DIRECTION_LABELS[OLD_DIRECTIONS[commitment.direction]],
                },
                "periodicity": {
                    "code": cycle.monitoring_cadence,
                    "label": PERIOD_LABELS[cycle.monitoring_cadence],
                },
                "calculation_method": commitment.calculation_method,
            }
        )
        commitment.objective_id = objective_version.pk
        commitment.indicator_id = indicator.pk
        commitment.definition_snapshot = accepted_snapshot
        commitment.definition_hash = _digest(accepted_snapshot)
        commitment.save(
            update_fields=[
                "objective",
                "indicator",
                "definition_snapshot",
                "definition_hash",
            ]
        )

    duplicate_links = (
        Commitment.objects.values("plan_revision_id", "indicator_id")
        .annotate(total=models.Count("pk"))
        .filter(total__gt=1)
    )
    for duplicate in duplicate_links:
        ids = Commitment.objects.filter(
            plan_revision_id=duplicate["plan_revision_id"],
            indicator_id=duplicate["indicator_id"],
        ).values_list("pk", flat=True)
        conflicts.append(
            "compromissos duplicados para o mesmo indicador e revisão: "
            + ", ".join(str(value) for value in ids)
        )

    if conflicts:
        raise RuntimeError(
            "Migração do portfólio de indicadores interrompida:\n- "
            + "\n- ".join(conflicts)
        )

    measurement_conflicts = []
    state_map = {
        "OPEN": "DRAFT",
        "REVIEW": "REVIEW",
        "RETURNED": "RETURNED",
        "APPROVED": "APPROVED",
        "CANCELLED": "CANCELLED",
    }
    state_rank = {
        "DRAFT": 0,
        "RETURNED": 1,
        "REVIEW": 2,
        "CANCELLED": 3,
        "APPROVED": 4,
    }
    updates = PlanningIndicatorMeasurement.objects.select_related(
        "commitment__indicator", "period", "updated_by"
    ).order_by("created_at")
    for update in updates.iterator():
        period = update.period
        desired_state = state_map[period.state]
        return_decision = (
            PlanningDecision.objects.filter(
                monitoring_period_id=period.pk,
                outcome="RETURNED",
            ).first()
            if desired_state == "RETURNED"
            else None
        )
        measurement = IndicatorMeasurement.objects.filter(
            indicator_id=update.commitment.indicator_id,
            period_start=period.period_start,
            period_end=period.period_end,
        ).first()
        if measurement:
            if measurement.actual_value != update.actual_value:
                measurement_conflicts.append(
                    f"atualização {update.pk} e medição {measurement.pk}: valores "
                    f"{update.actual_value} e {measurement.actual_value}"
                )
                continue
            if (
                update.evidence_url
                and measurement.evidence_url
                and update.evidence_url != measurement.evidence_url
            ):
                measurement_conflicts.append(
                    f"atualização {update.pk} e medição {measurement.pk}: evidências incompatíveis"
                )
                continue
            if (
                measurement.state != "APPROVED"
                and measurement.source_monitoring_period_id != period.pk
            ):
                measurement_conflicts.append(
                    f"atualização {update.pk}: medição provisória {measurement.pk} "
                    "pertence a outra origem"
                )
                continue
        else:
            measurement = IndicatorMeasurement.objects.create(
                id=uuid.uuid4(),
                indicator_id=update.commitment.indicator_id,
                period_start=period.period_start,
                period_end=period.period_end,
                actual_value=update.actual_value,
                deduction_amount="0",
                source_reference="Acompanhamento do plano",
                evidence_url=update.evidence_url,
                notes="",
                source_monitoring_period_id=period.pk,
                measured_by_id=update.updated_by_id,
                state=desired_state,
                reviewer_id=period.decision_recorder_id,
                submitted_by_id=(
                    period.submitted_by_id
                    or (
                        update.updated_by_id
                        if desired_state in {"REVIEW", "RETURNED", "APPROVED"}
                        else None
                    )
                ),
                submitted_at=(
                    period.submitted_at
                    or (
                        update.updated_at
                        if desired_state in {"REVIEW", "RETURNED", "APPROVED"}
                        else None
                    )
                ),
                returned_by_id=(
                    (period.decision_recorder_id or update.updated_by_id)
                    if desired_state == "RETURNED"
                    else None
                ),
                returned_at=(period.updated_at if desired_state == "RETURNED" else None),
                return_reason=(return_decision.opinion if return_decision else ""),
                approved_by_id=(
                    (period.decision_recorder_id or update.updated_by_id)
                    if desired_state == "APPROVED"
                    else None
                ),
                approved_at=(period.updated_at if desired_state == "APPROVED" else None),
            )
            IndicatorMeasurement.objects.filter(pk=measurement.pk).update(
                created_at=update.created_at,
                updated_at=update.updated_at,
            )
        changed = []
        if update.evidence_url and not measurement.evidence_url:
            measurement.evidence_url = update.evidence_url
            changed.append("evidence_url")
        if state_rank[desired_state] > state_rank.get(measurement.state, 0):
            measurement.state = desired_state
            changed.append("state")
            if desired_state in {"REVIEW", "APPROVED"}:
                measurement.submitted_by_id = period.submitted_by_id or update.updated_by_id
                measurement.submitted_at = period.submitted_at or update.updated_at
                changed.extend(["submitted_by", "submitted_at"])
            if desired_state == "APPROVED":
                measurement.approved_by_id = (
                    period.decision_recorder_id or update.updated_by_id
                )
                measurement.approved_at = period.updated_at
                changed.extend(["approved_by", "approved_at"])
            if desired_state == "RETURNED":
                measurement.returned_by_id = (
                    period.decision_recorder_id or update.updated_by_id
                )
                measurement.returned_at = period.updated_at
                measurement.return_reason = (
                    return_decision.opinion if return_decision else ""
                )
                changed.extend(["returned_by", "returned_at", "return_reason"])
        if changed:
            measurement.save(update_fields=list(dict.fromkeys(changed)))
        update.measurement_id = measurement.pk
        update.save(update_fields=["measurement"])

    if measurement_conflicts:
        raise RuntimeError(
            "Migração das medições de planejamento interrompida:\n- "
            + "\n- ".join(measurement_conflicts)
        )
    if schema_editor.connection.vendor == "postgresql":
        # Resolve deferred references before removing the migrated columns.
        schema_editor.execute("SET CONSTRAINTS ALL IMMEDIATE")
        schema_editor.execute("SET CONSTRAINTS ALL DEFERRED")


class Migration(migrations.Migration):
    dependencies = [
        ("core", "0011_work_capabilities"),
        ("governance", "0022_published_snapshot_metadata"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.RemoveConstraint(
            model_name="planningindicator",
            name="uniq_planning_indicator_code",
        ),
        migrations.RemoveConstraint(
            model_name="planningindicatorupdate",
            name="uniq_planning_period_indicator_update",
        ),
        migrations.RemoveConstraint(
            model_name="performanceindicator",
            name="uniq_indicator_unit_code",
        ),
        migrations.AddField(
            model_name="indicatormeasurement",
            name="source_monitoring_period",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.PROTECT,
                related_name="created_indicator_measurements",
                to="governance.planningmonitoringperiod",
            ),
        ),
        migrations.AddField(
            model_name="performanceindicator",
            name="definition_hash",
            field=models.CharField(default="", editable=False, max_length=64),
        ),
        migrations.AddField(
            model_name="performanceindicator",
            name="management_level",
            field=models.CharField(
                choices=[
                    ("STRATEGIC", "Estratégico"),
                    ("TACTICAL", "Tático"),
                    ("OPERATIONAL", "Operacional"),
                ],
                default="OPERATIONAL",
                max_length=12,
            ),
        ),
        migrations.AddField(
            model_name="performanceindicator",
            name="nature",
            field=models.CharField(
                choices=[
                    ("INPUT", "Insumo"),
                    ("PROCESS", "Processo"),
                    ("OUTPUT", "Produto"),
                    ("OUTCOME", "Resultado"),
                    ("IMPACT", "Impacto"),
                ],
                default="PROCESS",
                max_length=12,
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
                    ("CANCELLED", "Cancelada"),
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
                    ("CANCELLED", "Cancelada"),
                ],
                default="DRAFT",
                max_length=12,
            ),
        ),
        migrations.AlterField(
            model_name="performanceindicator",
            name="direction",
            field=models.CharField(
                choices=[
                    ("AT_LEAST", "Quanto maior, melhor"),
                    ("AT_MOST", "Quanto menor, melhor"),
                    ("EXACT", "Valor exato"),
                ],
                max_length=12,
            ),
        ),
        migrations.AlterField(
            model_name="performanceindicator",
            name="periodicity",
            field=models.CharField(
                choices=[
                    ("MONTHLY", "Mensal"),
                    ("BIMONTHLY", "Bimestral"),
                    ("QUARTERLY", "Trimestral"),
                    ("SEMIANNUAL", "Semestral"),
                    ("ANNUAL", "Anual"),
                    ("ON_DEMAND", "Sob demanda"),
                ],
                max_length=12,
            ),
        ),
        migrations.AlterField(
            model_name="performanceindicator",
            name="unit",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.PROTECT,
                related_name="indicators",
                to="core.organizationunit",
            ),
        ),
        migrations.RenameModel(
            old_name="PlanningIndicator",
            new_name="PlanningIndicatorCommitment",
        ),
        migrations.RenameModel(
            old_name="PlanningIndicatorUpdate",
            new_name="PlanningIndicatorMeasurement",
        ),
        migrations.RenameField(
            model_name="planningindicatorcommitment",
            old_name="linked_indicator",
            new_name="indicator",
        ),
        migrations.RenameField(
            model_name="planningindicatormeasurement",
            old_name="indicator",
            new_name="commitment",
        ),
        migrations.RenameField(
            model_name="planninggoal",
            old_name="indicators",
            new_name="indicator_commitments",
        ),
        migrations.AddField(
            model_name="planningindicatorcommitment",
            name="definition_snapshot",
            field=models.JSONField(blank=True, default=dict, editable=False),
        ),
        migrations.AddField(
            model_name="planningindicatorcommitment",
            name="definition_hash",
            field=models.CharField(blank=True, editable=False, max_length=64),
        ),
        migrations.AddField(
            model_name="planningindicatormeasurement",
            name="measurement",
            field=models.ForeignKey(
                null=True,
                on_delete=django.db.models.deletion.PROTECT,
                related_name="planning_links",
                to="governance.indicatormeasurement",
            ),
        ),
        migrations.RunPython(migrate_indicator_portfolio, migrations.RunPython.noop),
        migrations.RemoveField(
            model_name="planningindicatorcommitment",
            name="code",
        ),
        migrations.RemoveField(
            model_name="planningindicatorcommitment",
            name="name",
        ),
        migrations.RemoveField(
            model_name="planningindicatorcommitment",
            name="description",
        ),
        migrations.RemoveField(
            model_name="planningindicatorcommitment",
            name="calculation_method",
        ),
        migrations.RemoveField(
            model_name="planningindicatorcommitment",
            name="unit_of_measure",
        ),
        migrations.RemoveField(
            model_name="planningindicatorcommitment",
            name="direction",
        ),
        migrations.RemoveField(
            model_name="planningindicatorcommitment",
            name="owner",
        ),
        migrations.RemoveField(
            model_name="planningindicatormeasurement",
            name="actual_value",
        ),
        migrations.RemoveField(
            model_name="planningindicatormeasurement",
            name="evidence_url",
        ),
        migrations.AlterField(
            model_name="planningindicatorcommitment",
            name="indicator",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.PROTECT,
                related_name="planning_commitments",
                to="governance.performanceindicator",
            ),
        ),
        migrations.AlterField(
            model_name="planningindicatorcommitment",
            name="objective",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.PROTECT,
                related_name="indicator_commitments",
                to="governance.ictstrategicobjectiveversion",
            ),
        ),
        migrations.AlterField(
            model_name="planningindicatormeasurement",
            name="commitment",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.PROTECT,
                related_name="monitoring_measurements",
                to="governance.planningindicatorcommitment",
            ),
        ),
        migrations.AlterField(
            model_name="planningindicatormeasurement",
            name="measurement",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.PROTECT,
                related_name="planning_links",
                to="governance.indicatormeasurement",
            ),
        ),
        migrations.AlterField(
            model_name="planningindicatormeasurement",
            name="period",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.CASCADE,
                related_name="indicator_measurements",
                to="governance.planningmonitoringperiod",
            ),
        ),
        migrations.AlterField(
            model_name="planningindicatormeasurement",
            name="updated_by",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.PROTECT,
                related_name="planning_indicator_measurements",
                to=settings.AUTH_USER_MODEL,
            ),
        ),
        migrations.AlterField(
            model_name="performanceindicator",
            name="definition_hash",
            field=models.CharField(editable=False, max_length=64),
        ),
        migrations.AlterField(
            model_name="performanceindicator",
            name="management_level",
            field=models.CharField(
                choices=[
                    ("STRATEGIC", "Estratégico"),
                    ("TACTICAL", "Tático"),
                    ("OPERATIONAL", "Operacional"),
                ],
                max_length=12,
            ),
        ),
        migrations.AlterField(
            model_name="performanceindicator",
            name="nature",
            field=models.CharField(
                choices=[
                    ("INPUT", "Insumo"),
                    ("PROCESS", "Processo"),
                    ("OUTPUT", "Produto"),
                    ("OUTCOME", "Resultado"),
                    ("IMPACT", "Impacto"),
                ],
                max_length=12,
            ),
        ),
        migrations.AddConstraint(
            model_name="performanceindicator",
            constraint=models.UniqueConstraint(
                condition=models.Q(("unit__isnull", False)),
                fields=("unit", "code"),
                name="uniq_indicator_unit_code",
            ),
        ),
        migrations.AddConstraint(
            model_name="performanceindicator",
            constraint=models.UniqueConstraint(
                condition=models.Q(("unit__isnull", True)),
                fields=("code",),
                name="uniq_global_indicator_code",
            ),
        ),
        migrations.AddConstraint(
            model_name="planningindicatorcommitment",
            constraint=models.UniqueConstraint(
                fields=("plan_revision", "indicator"),
                name="uniq_planning_indicator_commitment",
            ),
        ),
        migrations.AddConstraint(
            model_name="planningindicatormeasurement",
            constraint=models.UniqueConstraint(
                fields=("period", "commitment"),
                name="uniq_planning_period_indicator_measurement",
            ),
        ),
    ]
