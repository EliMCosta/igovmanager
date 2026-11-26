from django.core.exceptions import ValidationError
from django.utils.translation import gettext

from compliance.models import AssessmentMethod, ConformityResult, ObjectiveResult, TestResult
from core.issues import Issue


def objective_snapshot(control):
    return [
        {
            "code": objective.code,
            "statement": objective.statement,
            "source_row": objective.source_row,
            "source_metadata": objective.source_metadata,
        }
        for objective in control.assessment_objectives.all()
    ]


def validate_objective_links(assessment, rows):
    """Draft entries can be incomplete, but their objective codes and test IDs must be in scope."""
    codes = {row["code"] for row in rows}
    available = {item["code"] for item in assessment.snapshot.get("assessment_objectives", [])}
    if len(codes) != len(rows) or not codes <= available:
        raise ValidationError(gettext("Use each objective from this assessment at most once."))
    selected_tests = {test_id for row in rows for test_id in row.get("test_executions", [])}
    if selected_tests and not selected_tests <= {str(run.pk) for run in assessment.test_runs.all()}:
        raise ValidationError(gettext("Select only tests linked to this assessment."))


def objective_submission_issues(assessment, runs):
    objectives = assessment.snapshot.get("assessment_objectives", [])
    if not objectives:
        return []

    method_notes = {
        AssessmentMethod.EXAMINE: assessment.examination_notes.strip(),
        AssessmentMethod.INTERVIEW: assessment.interview_notes.strip(),
    }
    performed = {str(run.pk) for run in runs if run.result in TestResult.values}
    results = {row["code"]: row for row in assessment.objective_results}
    not_applicable = assessment.result == ConformityResult.NOT_APPLICABLE
    incomplete, unsupported, contradictory = [], [], []
    for objective in objectives:
        code = objective["code"]
        row = results.get(code, {})
        result = row.get("result")
        if not_applicable and not result:
            continue
        if result not in ObjectiveResult.values or not row.get("notes", "").strip():
            incomplete.append(code)
            continue
        if (not_applicable and result != ObjectiveResult.NOT_APPLICABLE) or (
            assessment.result == ConformityResult.CONFORMS and result == ObjectiveResult.NOT_MET
        ):
            contradictory.append(code)
        methods = row.get("methods", [])
        tests = row.get("test_executions", [])
        if (
            any(not method_notes.get(method) for method in methods)
            or not set(tests) <= performed
            or (result != ObjectiveResult.NOT_APPLICABLE and not (methods or tests))
        ):
            unsupported.append(code)

    issues = []
    for codes, message in (
        (incomplete, gettext("Record and justify the result for these SCF objectives: %(codes)s.")),
        (
            unsupported,
            gettext(
                "Link documented examination, interview or completed tests to these SCF objectives: %(codes)s."
            ),
        ),
        (contradictory, gettext("Reconcile the overall conclusion with these SCF objectives: %(codes)s.")),
    ):
        if codes:
            issues.append(Issue(message % {"codes": ", ".join(codes)}, anchor="assessment-objectives"))
    if not not_applicable and all(
        results.get(objective["code"], {}).get("result") == ObjectiveResult.NOT_APPLICABLE
        for objective in objectives
    ):
        issues.append(
            Issue(
                gettext("Use a not applicable conclusion when none of the SCF objectives applies."),
                anchor="assessment-conclusion",
            )
        )
    return issues


def objective_review_rows(assessment, runs):
    results = {row["code"]: row for row in assessment.objective_results}
    tests = {str(run.pk): run.reference_label for run in runs}
    rows = []
    for objective in assessment.snapshot.get("assessment_objectives", []):
        row = results.get(objective["code"], {})
        rows.append(
            {
                "objective": objective,
                "result_label": str(ObjectiveResult(row["result"]).label)
                if row.get("result") in ObjectiveResult.values
                else "",
                "notes": row.get("notes", ""),
                "sources": [str(AssessmentMethod(method).label) for method in row.get("methods", [])]
                + [tests[test_id] for test_id in row.get("test_executions", []) if test_id in tests],
            }
        )
    return rows


def previous_equivalent_objective_results(assessment) -> dict[str, dict]:
    """Map current assessment objective codes to prior approved results via AO equivalences."""
    from compliance.services.dashboard import latest_approved_assessments
    from compliance.services.scf_equivalence import previous_equivalent_objective_codes

    latest = latest_approved_assessments([assessment.program_control]).get(assessment.program_control_id)
    if not latest:
        return {}
    prior_assessment = latest[0]
    prior_by_code = {
        row["code"]: row for row in (prior_assessment.objective_results or []) if row.get("code")
    }
    if not prior_by_code:
        return {}
    current_control = assessment.program_control.control
    prior_control = prior_assessment.program_control.control
    same_control = prior_control.pk == current_control.pk
    ao_map = (
        {}
        if same_control
        else previous_equivalent_objective_codes(current_control, source_control=prior_control)
    )
    has_equivalences = bool(ao_map)
    matched: dict[str, dict] = {}
    for objective in assessment.snapshot.get("assessment_objectives", []):
        code = objective["code"]
        if same_control:
            if code in prior_by_code:
                matched[code] = prior_by_code[code]
            continue
        if has_equivalences:
            for old_code in ao_map.get(code, ()):
                if old_code in prior_by_code:
                    matched[code] = (
                        prior_by_code[old_code]
                        if old_code == code
                        else {**prior_by_code[old_code], "previous_code": old_code}
                    )
                    break
            continue
        if code in prior_by_code:
            matched[code] = prior_by_code[code]
    return matched
