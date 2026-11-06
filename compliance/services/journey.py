"""Read-only journey projections using the same gates as campaign execution."""

from django.core.exceptions import ValidationError
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext, gettext_lazy

from compliance.lifecycle import archived
from compliance.models import CLOSED_ACTION_STATUSES, CLOSED_ASSESSMENT_STATES, ControlAssessment
from compliance.permissions import can_execute_program, can_manage_program
from compliance.services.procedures import approved_tests
from core.models import CapabilityCode, Role
from core.permissions import has_action_capability, has_role


def control_readiness(item, *, on_date=None, busy=None):
    on_date = on_date or timezone.localdate()
    program = item.baseline.program
    tests = approved_tests(item)
    executor = tests[0].default_executor if tests else None
    if not executor or not executor.is_active or not can_execute_program(executor, program):
        executor = item.owner
    reason = ""
    if program.unit_id and item.execution_mode != "LOCAL":
        reason = "central"
    elif item.classification == "DSR" and any(
        exception.status == "APPROVED" and exception.valid_until >= on_date
        for exception in item.exceptions.all()
    ):
        reason = "exception"
    elif not item.owner_id or not item.owner.is_active:
        reason = "owner"
    elif not tests:
        reason = "procedure"
    elif not executor or not executor.is_active or not can_execute_program(executor, program):
        reason = "executor"
    elif (
        busy
        if busy is not None
        else (
            ControlAssessment.objects.filter(
                campaign__program=program,
                campaign__status="ACTIVE",
                program_control__control_id=item.control_id,
            )
            .exclude(state__in=CLOSED_ASSESSMENT_STATES)
            .exists()
        )
    ):
        reason = "busy"
    return {"reason": reason, "tests": tests, "executor": executor}


REASONS = {
    "central": gettext_lazy("Assessed by the organizational program"),
    "exception": gettext_lazy("Effective exception"),
    "owner": gettext_lazy("Assign an active control owner"),
    "procedure": gettext_lazy("Approve a compatible test procedure"),
    "executor": gettext_lazy("Assign an eligible executor"),
    "busy": gettext_lazy("Already in a running campaign"),
}


def action_payload(value):
    """Serialize guidance without exposing hidden action links or lazy Issue objects."""
    allowed = value.get("can_act", False)
    return {
        "action": str(value.get("action", "")),
        "responsible": str(value.get("responsible", "")),
        "step": value.get("step", 0),
        "deadline": value["deadline"].isoformat() if value.get("deadline") else None,
        "can_act": bool(allowed),
        "url": value.get("action_url", "") if allowed else "",
        "pending": [
            {
                "message": str(issue),
                "url": getattr(issue, "url", "") if allowed or getattr(issue, "linked", False) else "",
            }
            for issue in value.get("pending", [])
        ],
    }


def assessment_guidance(assessment, user, *, include_pending=True):
    from compliance.permissions import can_execute_assessment, can_review_program
    from compliance.services.workflow import assessment_next_action

    execute = can_execute_assessment(user, assessment)
    review = (
        assessment.state == "SUBMITTED"
        and assessment.campaign.status == "ACTIVE"
        and not archived(assessment)
        and (
            can_review_program(user, assessment.campaign.program)
            or can_review_program(user, assessment.campaign.program, action="approve")
        )
        and user.pk not in {assessment.executor_id, assessment.submitted_by_id}
        and assessment.reviewer_id in {None, user.pk}
    )
    result = assessment_next_action(assessment, can_execute=execute and include_pending)
    result["deadline"] = assessment.due_date if result.get("responsible") else None
    result["can_act"] = execute or review
    result["action_url"] = (
        reverse(
            "compliance:assessment-execute" if execute else "compliance:assessment-detail",
            args=[assessment.pk],
        )
        if execute or review
        else ""
    )
    if review:
        result["action_url"] += "#assessment-review"
    return result


def assessment_roles(assessment, user, *, guidance, scope_roles):
    """Describe the reader's relationships; reuse scope lookups within this page only."""
    unit_id = str(assessment.campaign.program.unit_id or "")
    if unit_id not in scope_roles:
        scope_roles[unit_id] = (
            has_action_capability(user, CapabilityCode.COMPLIANCE_PROGRAMS_MANAGE, "update", unit_id=unit_id),
            has_role(user, Role.AUDITOR, unit_id=unit_id),
        )
    manager, auditor = scope_roles[unit_id]
    roles = []
    if assessment.executor_id == user.pk:
        roles.append(gettext("Executor"))
    if assessment.reviewer_id == user.pk or (
        assessment.reviewer_id is None and assessment.state == "SUBMITTED" and guidance["can_act"]
    ):
        roles.append(gettext("Reviewer"))
    if manager:
        roles.append(gettext("Program manager"))
    if auditor:
        roles.append(gettext("Auditor"))
    return roles or [gettext("Reader")]


def finding_guidance(finding, user, *, verification=None, decides=None):
    from compliance.permissions import can_create_finding_action, can_edit_finding, can_handle_finding_action
    from compliance.services.findings import finding_next_action, finding_verifications
    from compliance.services.followup import finding_followup

    if decides is None:
        from compliance.permissions import can_review_program

        decides = set()
        if can_review_program(user, finding.program):
            decides.update({"review", "extension"})
        if can_review_program(user, finding.program, action="publish"):
            decides.add("dispatch")
        if can_edit_finding(user, finding):
            decides.add("assign")
    verification = verification or finding_verifications([finding])[finding.pk]
    value = finding_next_action(finding, verification, decides=decides)
    followup = finding_followup(finding)
    value["deadline"] = (
        (
            finding.response_due_date
            if followup["verification"] == "verified" and followup["response"] == "pending"
            else finding.remediation_due_date
        )
        if followup["pending"]
        else None
    )
    allowed = False
    anchor = ""
    if not archived(finding) and followup["pending"]:
        if not finding.owner_id or followup["risks"] == "pending":
            allowed = can_edit_finding(user, finding)
            anchor = "#finding-risks" if finding.owner_id else ""
        elif followup["disposition"] == "pending":
            allowed = can_create_finding_action(user, finding)
            anchor = "#finding-disposition"
        elif followup["actions"] == "pending":
            allowed = any(
                can_handle_finding_action(user, item)
                for item in finding.actions.all()
                if item.status not in CLOSED_ACTION_STATUSES
            )
            anchor = "#finding-actions"
        elif followup["verification"] == "controls_missing":
            allowed = can_edit_finding(user, finding)
            anchor = "#finding-link-controls"
        elif followup["verification"] == "verified" and followup["response"] == "pending":
            allowed = can_edit_finding(user, finding)
            anchor = "#finding-response"
        elif followup["verification_work"] == "idle":
            allowed = can_manage_program(user, finding.program, action="create")
    value["can_act"] = allowed
    value["action_url"] = reverse("compliance:finding-detail", args=[finding.pk]) + anchor if allowed else ""
    return value


def program_journey(program, user, *, on_date=None):
    from compliance.services.programs import baseline_readiness, schedulable_controls
    from governance.services.pdca import planning_enforced, require_baseline

    on_date = on_date or timezone.localdate()
    if archived(program):
        return {
            "program": str(program.pk),
            "read_only": True,
            "preparation": None,
            "operation": None,
            "actions": [],
            "decisions": [],
        }
    from compliance.models import ControlException
    from core.models import CapabilityCode
    from core.permissions import has_action_capability

    decisions = []
    if has_action_capability(user, CapabilityCode.COMPLIANCE_PROGRAMS_REVIEW, "approve", unit_id=""):
        for exception in (
            ControlException.objects.filter(program_control__baseline__program=program, status="REQUESTED")
            .exclude(requested_by=user)
            .select_related("program_control__control")
        ):
            decisions.append(
                {
                    "code": "exception",
                    "label": gettext("Decide exception request: %(code)s")
                    % {"code": exception.program_control.control.code},
                    "url": reverse("compliance:program-detail", args=[program.pk])
                    + f"#exception-{exception.pk}",
                }
            )
    can_manage = can_manage_program(user, program)
    can_create = can_manage_program(user, program, action="create")
    draft = program.baselines.filter(state="DRAFT").first()
    preparation = None
    if draft:
        checks = baseline_readiness(draft)
        preparation = {
            "baseline": str(draft.pk),
            "revision": draft.revision,
            "can_activate": all(check["ready"] for check in checks),
            "checks": checks,
            "url": reverse("compliance:baseline-detail", args=[draft.pk]),
        }
    baseline = program.current_baseline
    operation, actions = None, []
    if baseline:
        planning = "authorized"
        try:
            require_baseline(baseline, on_date=on_date)
        except ValidationError:
            from governance.models import PlanningManagementCommitment

            commitments = PlanningManagementCommitment.objects.filter(baseline=baseline).exclude(
                plan_revision__state="DISCARDED"
            )
            planning = (
                "missing"
                if not commitments.exists()
                else (
                    "pending"
                    if not commitments.filter(plan_revision__state="APPROVED").exists()
                    else "incompatible"
                )
            )
        if not planning_enforced():
            planning = "not_required"
        from django.db.models import Prefetch, prefetch_related_objects

        from compliance.models import ControlTest

        items = list(
            baseline.controls.select_related("control", "owner", "baseline__program").prefetch_related(
                Prefetch(
                    "tests",
                    queryset=ControlTest.objects.select_related("approved_revision", "default_executor"),
                ),
                "exceptions",
            )
        )
        reused = [
            item
            for item in items
            if any(
                test.approved_revision_id and test.approved_revision.test_id != test.pk
                for test in item.tests.all()
            )
        ]
        if reused:
            prefetch_related_objects(
                reused,
                "tests__reuses",
                "responsibilities",
                "services",
                "processes",
                "contracts",
                "products",
                "applications",
                "configuration_items",
            )
        busy_controls = set(
            ControlAssessment.objects.filter(campaign__program=program, campaign__status="ACTIVE")
            .exclude(state__in=CLOSED_ASSESSMENT_STATES)
            .values_list("program_control__control_id", flat=True)
        )
        rows = []
        for item in items:
            check = control_readiness(item, on_date=on_date, busy=item.control_id in busy_controls)
            rows.append(
                {
                    "id": str(item.pk),
                    "code": item.control.code,
                    "reason": check["reason"],
                    "message": gettext(REASONS[check["reason"]])
                    if check["reason"]
                    else gettext("Ready to assess"),
                }
            )
        unscheduled = schedulable_controls(baseline).filter(next_due__isnull=True).count()
        eligible = sum(not row["reason"] for row in rows)
        operation = {
            "baseline": str(baseline.pk),
            "revision": baseline.revision,
            "planning": planning,
            "eligible_count": eligible,
            "controls": rows,
            "can_assess": baseline.state == "ACTIVE"
            and planning in {"authorized", "not_required"}
            and eligible > 0,
            "unscheduled_count": unscheduled,
            "scheduled": unscheduled == 0,
            "campaign_count": program.campaigns.filter(status="ACTIVE").count(),
            "url": reverse("compliance:baseline-detail", args=[baseline.pk]),
            "procedures_url": reverse("compliance:baseline-procedures", args=[baseline.pk]),
        }
        if can_create and operation["can_assess"]:
            actions.append(
                {
                    "code": "assess",
                    "label": gettext("Assess now"),
                    "url": reverse("compliance:campaign-create", args=[program.pk]),
                }
            )
        if can_manage:
            actions.append(
                {
                    "code": "prepare_tests",
                    "label": gettext("Test procedures"),
                    "url": operation["procedures_url"],
                }
            )
            actions.append(
                {
                    "code": "schedule",
                    "label": gettext("Schedule assessments"),
                    "url": operation["url"] + "#baseline-schedule-title",
                }
            )
    if draft and can_manage:
        actions.append(
            {"code": "prepare", "label": gettext("Continue preparation"), "url": preparation["url"]}
        )
    elif not baseline and can_create:
        actions.append(
            {
                "code": "create",
                "label": gettext("Create the first revision of the baseline"),
                "url": reverse("compliance:baseline-create", args=[program.pk]),
            }
        )
    priority = {"assess": 0, "create": 0, "prepare": 1, "prepare_tests": 2, "schedule": 3}
    actions.sort(key=lambda action: priority[action["code"]])
    return {
        "program": str(program.pk),
        "read_only": False,
        "preparation": preparation,
        "operation": operation,
        "actions": actions,
        "decisions": decisions,
    }
