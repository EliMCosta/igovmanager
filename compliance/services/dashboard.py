from __future__ import annotations

from collections import defaultdict

from django.db.models import Count, Q

from compliance.models import (
    AssessmentState,
    ControlAssessment,
    ExecutionMode,
    ProgramControl,
    ResponsibilityKind,
)
from core.models import RoleAssignment


def effective_control_rows(programs) -> list[dict]:
    """Return effective controls and the exact approved result used by dashboards."""

    controls = list(
        ProgramControl.objects.filter(baseline__current_for_programs__in=programs)
        .select_related("baseline__program__unit", "control")
        .prefetch_related("exceptions", "responsibilities__user")
        .annotate(
            test_count=Count("tests", distinct=True),
            active_test_count=Count("tests", filter=Q(tests__active=True), distinct=True),
        )
    )
    control_ids = [item.pk for item in controls]
    latest_local = {}
    for assessment in (
        ControlAssessment.objects.filter(
            program_control_id__in=control_ids,
            state=AssessmentState.APPROVED,
        )
        .select_related("campaign__program", "program_control")
        .order_by("program_control_id", "-approved_at", "-pk")
    ):
        latest_local.setdefault(str(assessment.program_control_id), assessment)

    parent_revisions = {
        item.baseline.parent_revision_id
        for item in controls
        if item.execution_mode == ExecutionMode.CENTRAL and item.baseline.parent_revision_id
    }
    parent_control_ids = {
        item.control_id
        for item in controls
        if item.execution_mode == ExecutionMode.CENTRAL and item.baseline.parent_revision_id
    }
    latest_central = {}
    for assessment in (
        ControlAssessment.objects.filter(
            program_control__baseline_id__in=parent_revisions,
            program_control__control_id__in=parent_control_ids,
            state=AssessmentState.APPROVED,
        )
        .select_related("campaign__program", "program_control")
        .order_by(
            "program_control__baseline_id",
            "program_control__control_id",
            "-approved_at",
            "-pk",
        )
    ):
        key = (
            str(assessment.program_control.baseline_id),
            str(assessment.program_control.control_id),
        )
        latest_central.setdefault(key, assessment)

    responsibility_users = {
        responsibility.user_id
        for control in controls
        for responsibility in control.responsibilities.all()
        if responsibility.user.is_active and not responsibility.user.is_superuser
    }
    valid_assignment_scopes = defaultdict(set)
    for user_id, unit_id in RoleAssignment.objects.filter(
        user_id__in=responsibility_users,
        role__active=True,
    ).values_list("user_id", "unit_id"):
        valid_assignment_scopes[user_id].add(str(unit_id) if unit_id else "")

    rows = []
    for item in controls:
        source_names = sorted(
            {
                origin.get("source")
                for origin in item.origins
                if origin.get("source")
            }
        )
        origin_labels = []
        for origin in item.origins:
            label = origin.get("source") or origin.get("reference")
            if not label and origin.get("type") == "DIRECT":
                label = "Inclusão direta"
            elif not label and origin.get("type") == "INHERITED":
                label = "Baseline institucional herdado"
            if label and label not in origin_labels:
                origin_labels.append(label)
        effective_exception = next(
            (exception for exception in item.exceptions.all() if exception.effective),
            None,
        )
        assessment = latest_local.get(str(item.pk))
        inherited_assessment = False
        if item.execution_mode == ExecutionMode.CENTRAL and item.baseline.parent_revision_id:
            assessment = latest_central.get(
                (str(item.baseline.parent_revision_id), str(item.control_id))
            )
            inherited_assessment = assessment is not None

        valid_kinds = set()
        unit_scope = str(item.baseline.program.unit_id) if item.baseline.program.unit_id else ""
        for responsibility in item.responsibilities.all():
            user = responsibility.user
            if not user.is_active:
                continue
            scopes = valid_assignment_scopes[user.pk]
            if user.is_superuser or "" in scopes or unit_scope in scopes:
                valid_kinds.add(responsibility.responsibility)

        effective_assessment = None if effective_exception else assessment
        rows.append(
            {
                "program_control": item,
                "program": item.baseline.program,
                "control": item.control,
                "classification": item.classification,
                "sources": source_names,
                "origins": origin_labels,
                "assessment": effective_assessment,
                "latest_assessment": assessment,
                "inherited_assessment": inherited_assessment,
                "result": effective_assessment.result if effective_assessment else "",
                "actual_maturity": (
                    effective_assessment.actual_maturity if effective_assessment else None
                ),
                "target_maturity": item.target_maturity,
                "exception": effective_exception,
                "test_count": item.test_count,
                "active_test_count": item.active_test_count,
                "rasci_gap": not {
                    ResponsibilityKind.RESPONSIBLE,
                    ResponsibilityKind.ACCOUNTABLE,
                }.issubset(valid_kinds),
            }
        )
    return rows


def compliance_posture(programs) -> dict:
    rows = effective_control_rows(programs)
    classification = defaultdict(lambda: {"total": 0, "evaluated": 0, "results": defaultdict(int)})
    source_results = defaultdict(lambda: {"total": 0, "evaluated": 0, "results": defaultdict(int)})
    maturity_current = []
    maturity_target = []
    for row in rows:
        classification[row["classification"]]["total"] += 1
        for source in row["sources"]:
            source_results[source]["total"] += 1
        if not row["assessment"]:
            continue
        classification[row["classification"]]["evaluated"] += 1
        classification[row["classification"]]["results"][row["result"]] += 1
        for source in row["sources"]:
            source_results[source]["evaluated"] += 1
            source_results[source]["results"][row["result"]] += 1
        if row["actual_maturity"] is not None:
            maturity_current.append(row["actual_maturity"])
        if row["target_maturity"] is not None:
            maturity_target.append(row["target_maturity"])

    evaluated = sum(1 for row in rows if row["assessment"])
    return {
        "rows": rows,
        "control_count": len(rows),
        "evaluated_count": evaluated,
        "coverage": round(evaluated * 100 / len(rows)) if rows else 0,
        "classification_rows": [
            {"name": name, **values, "results": dict(values["results"])}
            for name, values in sorted(classification.items())
        ],
        "source_rows": [
            {"name": name, **values, "results": dict(values["results"])}
            for name, values in sorted(source_results.items())
        ],
        "maturity": {
            "current": sum(maturity_current) / len(maturity_current) if maturity_current else None,
            "target": sum(maturity_target) / len(maturity_target) if maturity_target else None,
        },
        "controls_without_tests": sum(1 for row in rows if row["test_count"] == 0),
        "rasci_gap_count": sum(1 for row in rows if row["rasci_gap"]),
    }
