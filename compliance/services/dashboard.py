from __future__ import annotations

from collections import defaultdict

from compliance.models import AssessmentState, ControlAssessment, ExecutionMode, ProgramControl


def compliance_posture(programs) -> dict:
    controls = list(
        ProgramControl.objects.filter(baseline__current_for_programs__in=programs)
        .select_related("baseline", "control")
        .prefetch_related("exceptions")
    )
    control_ids = [item.pk for item in controls]
    latest_local = {}
    for assessment in (
        ControlAssessment.objects.filter(program_control_id__in=control_ids, state=AssessmentState.APPROVED)
        .select_related("program_control")
        .order_by("program_control_id", "-approved_at")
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
        .select_related("program_control")
        .order_by("program_control__baseline_id", "program_control__control_id", "-approved_at")
    ):
        key = (
            str(assessment.program_control.baseline_id),
            str(assessment.program_control.control_id),
        )
        latest_central.setdefault(key, assessment)

    classification = defaultdict(lambda: {"total": 0, "evaluated": 0, "results": defaultdict(int)})
    source_results = defaultdict(lambda: {"total": 0, "evaluated": 0, "results": defaultdict(int)})
    evaluated = 0
    maturity_current = []
    maturity_target = []
    for item in controls:
        classification[item.classification]["total"] += 1
        source_names = {
            origin.get("source")
            for origin in item.origins
            if origin.get("type") == "SOURCE" and origin.get("source")
        }
        for source in source_names:
            source_results[source]["total"] += 1
        if any(exception.effective for exception in item.exceptions.all()):
            continue
        assessment = latest_local.get(str(item.pk))
        if item.execution_mode == ExecutionMode.CENTRAL and item.baseline.parent_revision_id:
            assessment = latest_central.get((str(item.baseline.parent_revision_id), str(item.control_id)))
        if assessment is None:
            continue
        evaluated += 1
        classification[item.classification]["evaluated"] += 1
        classification[item.classification]["results"][assessment.result] += 1
        for source in source_names:
            source_results[source]["evaluated"] += 1
            source_results[source]["results"][assessment.result] += 1
        if assessment.actual_maturity is not None:
            maturity_current.append(assessment.actual_maturity)
        if item.target_maturity is not None:
            maturity_target.append(item.target_maturity)

    return {
        "control_count": len(controls),
        "evaluated_count": evaluated,
        "coverage": round(evaluated * 100 / len(controls)) if controls else 0,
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
    }
