"""Read-only journey projections using the same gates as campaign execution."""

from django.core.exceptions import ValidationError
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext, gettext_lazy

from compliance.lifecycle import archived
from compliance.models import CLOSED_ACTION_STATUSES, CLOSED_ASSESSMENT_STATES, ControlAssessment
from compliance.permissions import (
    active_role_user_ids,
    can_execute_program,
    can_manage_program,
    can_review_program,
    role_has_program_executor,
)
from compliance.services.procedures import approved_tests, procedures_requiring_rereview
from core.holders import holder_label, holds, role_grants, unassigned
from core.issues import Issue
from core.models import CapabilityCode, Role
from core.permissions import has_action_capability, has_role


def control_readiness(item, *, on_date=None, busy=None, role_members_cache=None, capability_cache=None):
    on_date = on_date or timezone.localdate()
    program = item.baseline.program
    program_unit = str(program.unit_id or "")
    tests = approved_tests(item)
    rereview = procedures_requiring_rereview(item)
    cache = role_members_cache if role_members_cache is not None else {}
    cap_cache = capability_cache if capability_cache is not None else {}

    def eligible(person):
        if not (person and person.is_active):
            return False
        key = ("exec", person.pk, program.pk)
        cached = cap_cache.get(key)
        if cached is None:
            cached = bool(can_execute_program(person, program))
            cap_cache[key] = cached
        return cached

    def can_review(person):
        if not (person and person.is_active):
            return False
        key = ("review", person.pk, program.pk)
        cached = cap_cache.get(key)
        if cached is None:
            cached = bool(can_review_program(person, program))
            cap_cache[key] = cached
        return cached

    def role_held(holder, capability, action):
        if not (holder and holder.role_id):
            return False
        grant_key = ("role_grant", holder.pk, capability, action, program_unit)
        granted = cap_cache.get(grant_key)
        if granted is None:
            granted = bool(role_grants(holder, capability, action, program_unit))
            cap_cache[grant_key] = granted
        return bool(
            granted
            and (
                role_has_program_executor(holder, program, cache=cache)
                if action == "execute"
                else active_role_user_ids(holder, cache=cache)
            )
        )

    executor, executor_holder = (
        (tests[0].default_executor, tests[0].default_executor_holder) if tests else (None, None)
    )
    if not (
        eligible(executor)
        or (not executor and role_held(executor_holder, CapabilityCode.COMPLIANCE_PROGRAMS_MANAGE, "execute"))
    ):
        executor, executor_holder = item.owner, item.owner_holder
    executor_ready = eligible(executor) or (
        not executor and role_held(executor_holder, CapabilityCode.COMPLIANCE_PROGRAMS_MANAGE, "execute")
    )
    if not executor_ready:
        executor, executor_holder = None, None
    owner_role_inactive = bool(
        not item.owner_id
        and item.owner_holder_id
        and item.owner_holder.role_id
        and not (item.owner_holder.role.active and item.owner_holder.unit.active)
    )
    reason = ""
    if program.unit_id and item.execution_mode != "LOCAL":
        reason = "central"
    elif item.classification == "DSR" and any(
        exception.status == "APPROVED" and exception.valid_until >= on_date
        for exception in item.exceptions.all()
    ):
        reason = "exception"
    elif unassigned(item, "owner") or (item.owner_id and not item.owner.is_active) or owner_role_inactive:
        reason = "owner"
    elif rereview:
        reason = "procedure_review"
    elif not executor_ready:
        reason = "executor"
    elif (
        busy
        if busy is not None
        else (
            ControlAssessment.objects.filter(
                campaign__program=program,
                campaign__status="ACTIVE",
                program_control__control__code=item.control.code,
            )
            .exclude(state__in=CLOSED_ASSESSMENT_STATES)
            .exists()
        )
    ):
        reason = "busy"
    reviewer = (
        item.default_reviewer
        if (getattr(item, "default_reviewer_id", None) and can_review(item.default_reviewer))
        else None
    )
    reviewer_holder = getattr(item, "default_reviewer_holder", None)
    if not (reviewer or role_held(reviewer_holder, CapabilityCode.COMPLIANCE_PROGRAMS_REVIEW, "review")):
        reviewer_holder = None
    return {
        "reason": reason,
        "procedure_review_required": bool(rereview),
        "tests": tests,
        "executor": executor,
        "executor_holder": executor_holder,
        "reviewer": reviewer,
        "reviewer_holder": reviewer_holder,
    }


REASONS = {
    "central": gettext_lazy("Assessed by the organizational program"),
    "exception": gettext_lazy("Effective exception"),
    "owner": gettext_lazy("Assign an active control owner"),
    "procedure_review": gettext_lazy("Re-review affected test procedures"),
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
        "url": (value.get("action_url") or value.get("decide_url") or "") if allowed else "",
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
        and user.pk != assessment.submitted_by_id
        and not holds(user, assessment, "executor")
        and (unassigned(assessment, "reviewer") or holds(user, assessment, "reviewer"))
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
        result["action_label"] = gettext("Open review")
    elif execute:
        result["action_label"] = gettext("Perform assessment")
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
    if holds(user, assessment, "executor"):
        roles.append(gettext("Executor"))
    if holds(user, assessment, "reviewer") or (
        unassigned(assessment, "reviewer") and assessment.state == "SUBMITTED" and guidance["can_act"]
    ):
        roles.append(gettext("Reviewer"))
    if manager:
        roles.append(gettext("Program manager"))
    if auditor:
        roles.append(gettext("Auditor"))
    return roles or [gettext("Reader")]


def reassessment_controls(finding):
    from compliance.models import ProgramControl
    from compliance.services.findings import finding_control_codes

    # A catalog upgrade preserves control codes, not catalog row identifiers.
    controls = ProgramControl.objects.filter(
        baseline_id=finding.program.current_baseline_id, control__code__in=finding_control_codes(finding)
    )
    return controls.filter(execution_mode="LOCAL") if finding.program.unit_id else controls


def can_start_reassessment(finding, user):
    return (
        can_manage_program(user, finding.program, action="create")
        and finding.program.status == "ACTIVE"
        and reassessment_controls(finding).exists()
    )


def finding_guidance(finding, user, *, verification=None):
    from compliance.permissions import (
        can_coordinate_findings,
        can_create_finding_action,
        can_edit_finding,
        can_handle_finding_action,
    )
    from compliance.services.findings import (
        finding_control_choices,
        finding_next_action,
        finding_verifications,
    )
    from compliance.services.followup import finding_followup

    program = finding.program
    if archived(finding):
        return finding_next_action(finding)
    edit = can_edit_finding(user, finding)
    review = can_review_program(user, program)
    approve = can_review_program(user, program, action="approve")
    extensions = [item for item in finding.deadline_extensions.all() if item.status == "REQUESTED"]
    responses = {item.status: item for item in finding.responses.all()}
    followup = finding_followup(finding)
    review_response = (review or approve) and (
        "SUBMITTED" in responses and responses["SUBMITTED"].prepared_by_id != user.pk
    )
    dispatch = can_review_program(user, program, action="publish") and not any(
        item.kind == "RESPONSE" for item in extensions
    )
    decide_extension = any(
        item.requested_by_id != user.pk
        and (review or (approve and (item.kind == "RESPONSE" or followup["verification"] != "verified")))
        for item in extensions
    )
    decides = {
        key
        for key, allowed in {
            "assign": edit,
            "review": review_response,
            "extension": decide_extension,
            "dispatch": dispatch,
        }.items()
        if allowed
    }
    verification = verification or finding_verifications([finding])[finding.pk]
    value = finding_next_action(finding, verification, decides=decides, viewer=user)
    page = reverse("compliance:finding-detail", args=[finding.pk])
    target, label = "", ""
    deadline = (value.get("deadline") or finding.remediation_due_date) if followup["pending"] else None
    reply_is_next = followup["verification"] == "verified" and followup["response"] == "pending"
    can_prepare_response = (
        edit and finding.external_report_id and not {"SUBMITTED", "APPROVED", "SENT"} & responses.keys()
    )
    if followup["pending"]:
        if unassigned(finding, "owner"):
            pass
        elif followup["risks"] == "pending":
            if edit:
                target, label = page + "#finding-risks", gettext("Link risks")
        elif followup["disposition"] == "pending":
            if can_create_finding_action(user, finding):
                target, label = (
                    page + "#finding-disposition",
                    gettext("Decide the corrective measures and planning adjustment"),
                )
        elif followup["actions"] == "pending":
            action = next(
                (
                    item
                    for item in finding.actions.all()
                    if item.status not in CLOSED_ACTION_STATUSES
                    and can_handle_finding_action(user, item, permission_action="execute")
                ),
                None,
            )
            if action:
                target, label, deadline = (
                    page + f"#finding-action-{action.pk}",
                    gettext("Conclude action"),
                    action.due_date,
                )
                value.update(action=action.title, responsible=holder_label(action, "owner"))
        elif verification.get("confirmations") and verification["state"] == "not_verified":
            if can_create_finding_action(user, finding):
                target = reverse("compliance:finding-action-create", args=[finding.pk])
                label = gettext("Address review observations")
        elif followup["verification"] == "controls_missing":
            if can_coordinate_findings(user, program) and finding_control_choices(finding).exists():
                target, label = page + "#finding-link-controls", gettext("Link controls")
        elif followup["classification"] == "pending":
            if edit:
                target, label = (
                    reverse("compliance:finding-edit", args=[finding.pk]),
                    gettext("Classify the severity of the finding."),
                )
        elif followup["verification"] != "verified" and followup["verification_work"] == "idle":
            from compliance.services.confirmation import can_confirm_correction

            # Same gate as the finding page's confirmation panel: corrective work must exist.
            has_actions = any(item.status != "CANCELLED" for item in finding.actions.all())
            if has_actions and can_confirm_correction(user, finding):
                target = page + "#finding-confirmation"
                label = gettext("Confirm correction")

        if followup["response"] == "pending":
            if reply_is_next and not target:
                if review_response or (dispatch and "APPROVED" in responses):
                    issue = next(
                        item
                        for item in value["pending"]
                        if item.linked and item.url.endswith("#finding-response")
                    )
                    target = issue.url
                    label = (
                        gettext("Review formal response")
                        if review_response
                        else gettext("Register the external submission of the approved response")
                    )
                    value["pending"].remove(issue)
                elif can_prepare_response:
                    target, label = page + "#finding-response", gettext("Prepare and submit formal response")
                if target:
                    value.update(action=label, responsible="")
                    deadline = finding.response_due_date
                else:
                    deadline = finding.response_due_date
            elif can_prepare_response:
                reply = Issue(gettext("Prepare and submit formal response"), url=page + "#finding-response")
                reply.linked = True
                value["pending"].append(reply)
    if not followup["pending"] and not target and decide_extension:
        issue = next(
            (item for item in value["pending"] if item.linked and item.url.endswith("#finding-extensions")),
            None,
        )
        if issue:
            target, label = issue.url, gettext("Decide the pending extension")
            value.update(action=str(issue), responsible="")
            value["pending"].remove(issue)
    # A link to one action must not make the other pending entries available to this reader.
    for issue in value.get("pending", []):
        if isinstance(issue, Issue) and issue.url and not issue.linked:
            issue.url = ""
    value.update(
        action_url=target,
        action_label=label,
        can_act=bool(target or value.get("viewer_decides")),
        deadline=deadline,
    )
    return value


def baseline_preparation_step(baseline, checks, user, *, planning_url=""):
    blocked = [check for check in checks if not check["ready"]]
    if not blocked:
        return {"url": "", "label": gettext("Ready to activate"), "guidance": ""}
    blocker = blocked[0]
    key = blocker["key"]
    page = reverse("compliance:baseline-detail", args=[baseline.pk])
    step = {
        "url": "",
        "label": blocker["label"],
        "guidance": blocker["guidance"],
        "responsible": gettext("Program managers"),
        "after": (
            gettext("Next check after this one: %(check)s.") % {"check": blocked[1]["label"]}
            if len(blocked) > 1
            else gettext("Resolving this item makes the revision ready to activate.")
        ),
    }
    if key == "planning":
        step.update(url=planning_url or page + "#baseline-planning", responsible=gettext("Planning manager"))
    elif key == "exceptions":
        step.update(
            url=reverse("compliance:program-detail", args=[baseline.program_id]) + "#program-exceptions",
            responsible=gettext("Second-line compliance reviewers"),
        )
    elif key == "sources":
        step["url"] = page + "#baseline-requirements"
    elif key == "parent_revision" and can_manage_program(user, baseline.program, action="delete"):
        step["url"] = page + "#baseline-discard-form"
    elif key == "controls" and can_manage_program(user, baseline.program):
        step["url"] = page + "#baseline-direct"
    elif key not in {"parent_revision", "controls"}:
        step["url"] = page + "#baseline-controls"
    return step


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
            "next_step": baseline_preparation_step(draft, checks, user),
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
            baseline.controls.select_related(
                "control",
                "owner",
                "owner_holder__role",
                "owner_holder__unit",
                "default_reviewer",
                "default_reviewer_holder__role",
                "default_reviewer_holder__unit",
                "baseline__program",
            ).prefetch_related(
                Prefetch(
                    "tests",
                    queryset=ControlTest.objects.select_related(
                        "approved_revision",
                        "default_executor",
                        "default_executor_holder__role",
                        "default_executor_holder__unit",
                    ),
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
                "tests__approved_revision__test__program_control",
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
            .values_list("program_control__control__code", flat=True)
        )
        rows = []
        role_members_cache: dict = {}
        capability_cache: dict = {}
        for item in items:
            check = control_readiness(
                item,
                on_date=on_date,
                busy=item.control.code in busy_controls,
                role_members_cache=role_members_cache,
                capability_cache=capability_cache,
            )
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
                    "label": gettext("New campaign"),
                    "url": reverse("compliance:campaign-create", args=[program.pk]),
                }
            )
        if can_create and planning not in {"authorized", "not_required"}:
            actions.append(
                {
                    "code": "planning",
                    "label": gettext("Review planning coverage"),
                    "url": operation["url"] + "#baseline-planning",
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
    priority = {"assess": 0, "create": 0, "prepare": 1, "planning": 2, "prepare_tests": 3, "schedule": 4}
    actions.sort(key=lambda action: priority[action["code"]])
    return {
        "program": str(program.pk),
        "read_only": False,
        "preparation": preparation,
        "operation": operation,
        "actions": actions,
        "decisions": decisions,
    }
