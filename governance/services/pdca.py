"""Planning coverage shared by interactive, API and scheduled execution."""

import json
from decimal import Decimal

from django.core.exceptions import PermissionDenied, ValidationError
from django.core.serializers.json import DjangoJSONEncoder
from django.db import transaction
from django.db.models import Count, F, Min, Prefetch, Q
from django.urls import reverse
from django.utils import timezone
from django.utils.text import Truncator, format_lazy
from django.utils.translation import gettext, gettext_lazy

from core.issues import Issue
from core.localization import localized_date
from governance import models as m
from governance.models import ICTPlanKind
from work.models import TaskStatus
from work.project_services import lock_graph


def json_ready(value):
    return json.loads(json.dumps(value, cls=DjangoJSONEncoder, sort_keys=True))


def baseline_definition(baseline):
    """Only the planned definition: due dates and results are operational."""
    controls = []
    for item in (
        baseline.controls.select_related("control")
        .prefetch_related("responsibilities", "services", "processes", "contracts")
        .order_by("control__code")
    ):
        controls.append(
            {
                "code": item.control.code,
                "catalog_id": str(item.control_id),
                "catalog_hash": item.control.content_hash,
                "title": item.control.title,
                "description": item.control.description,
                "local_title": item.local_title,
                "implementation_guidance": item.implementation_guidance,
                "classification": item.classification,
                "origins": item.origins,
                "owner": item.owner_id,
                "target_maturity": item.target_maturity,
                "cadence": item.cadence,
                "execution_mode": item.execution_mode,
                "rasci": [
                    {"user_id": assignment.user_id, "responsibility": assignment.responsibility}
                    for assignment in sorted(
                        item.responsibilities.all(), key=lambda row: (row.user_id, row.responsibility)
                    )
                ],
                **{
                    field: sorted(str(target.pk) for target in getattr(item, field).all())
                    for field in ("services", "processes", "contracts")
                },
            }
        )
    return json_ready(
        {
            "id": str(baseline.pk),
            "program_id": str(baseline.program_id),
            "release": str(baseline.release_id),
            "version": baseline.release.version,
            "parent_revision": baseline.parent_revision_id,
            "controls": controls,
        }
    )


def visible_content(queryset, *, public=False, restricted=True):
    if public:
        queryset = queryset.filter(visibility="PUBLIC")
    elif not restricted:
        queryset = queryset.exclude(visibility="RESTRICTED")
    return queryset


def continuity_definition(continuity):
    return {
        "id": str(continuity.pk),
        "code": continuity.code,
        "title": continuity.title,
        "activation_criteria": continuity.activation_criteria,
        "recovery_procedure": continuity.recovery_procedure,
        "communication_plan": continuity.communication_plan,
        "dependencies": continuity.dependencies,
    }


def management_payload(revision, *, public=False, restricted=True):
    annexes = visible_content(
        m.PlanningAnnex.objects.filter(plan_revision=revision), public=public, restricted=restricted
    )
    commitments = visible_content(
        m.PlanningManagementCommitment.objects.filter(plan_revision=revision).select_related(
            "action__annex", "baseline__release", "baseline__program", "continuity_plan"
        ),
        public=public,
        restricted=restricted,
    )
    if not restricted or public:
        commitments = commitments.exclude(action__visibility="RESTRICTED").exclude(
            action__annex__visibility="RESTRICTED"
        )
    rows = []
    for item in commitments:
        continuity = item.continuity_plan
        rows.append(
            {
                "id": str(item.pk),
                "action_id": str(item.action_id),
                "action_code": item.action.code,
                "annex_id": str(item.action.annex_id or ""),
                "scope": item.scope,
                "expected_result": item.expected_result,
                "verification_method": item.verification_method,
                "resources": item.resources,
                "visibility": item.visibility,
                "baseline": baseline_definition(item.baseline) if item.baseline_id else None,
                "continuity": continuity_definition(continuity) if continuity else None,
            }
        )
    pending = []
    if not public:
        pending = list(
            visible_content(
                m.PlanningImprovementProposal.objects.filter(plan_revision=revision), restricted=restricted
            ).values("id", "description", "disposition", "rationale", "action_id", "improvement__due_date")
        )
    return json_ready(
        {
            "annexes": [{"id": str(a.pk), "title": a.title, "purpose": a.purpose} for a in annexes],
            "commitments": rows,
            "previous_improvements": pending,
        }
    )


def planning_issues(revision):
    from compliance.services.programs import baseline_readiness

    errors = []
    for risk in m.PlanningRisk.objects.filter(plan_revision=revision).select_related("linked_risk"):
        try:
            risk.validate_risk_register()
        except ValidationError as exc:
            errors.extend(exc.messages)
    undecided = (
        m.PlanningImprovementProposal.objects.filter(plan_revision=revision, disposition="PENDING")
        .order_by("created_at", "pk")
        .first()
    )
    if undecided:
        # Each proposal is decided on its own page, not in the section listing this item.
        errors.append(
            Issue(
                gettext("Review the improvement proposals received from the previous review."),
                url=reverse(
                    "management:planning-content-edit",
                    args=["improvement-proposal", revision.pk, undecided.pk],
                ),
            )
        )
    for commitment in m.PlanningManagementCommitment.objects.filter(plan_revision=revision).select_related(
        "baseline", "action"
    ):
        try:
            commitment.full_clean()
        except ValidationError as exc:
            errors.extend(exc.messages)
        if commitment.baseline_id:
            for item in baseline_readiness(commitment.baseline, include_planning=False):
                parent_is_planned = (
                    item["key"] == "parent_revision"
                    and m.PlanningManagementCommitment.objects.filter(
                        plan_revision=revision, baseline_id=commitment.baseline.parent_revision_id
                    ).exists()
                )
                if not item["ready"] and not parent_is_planned:
                    errors.append(f"{commitment.action.code}: {item['label']} — {item['guidance']}")
    return errors


def lock_management_definitions(revision):
    from compliance.models import BaselineRevision

    lock_graph()
    list(
        BaselineRevision.objects.select_for_update()
        .filter(planning_commitments__plan_revision=revision)
        .order_by("pk")
        .values_list("pk", flat=True)
    )
    list(
        m.ContinuityPlan.objects.select_for_update()
        .filter(planning_commitments__plan_revision=revision)
        .order_by("pk")
        .values_list("pk", flat=True)
    )


def approved_revision(revision, on_date):
    return (
        revision.state == "APPROVED"
        and revision.start_date <= on_date <= revision.end_date
        and revision.plan.current_revision_id == revision.pk
    )


def action_definition(action):
    from governance.services.action_alignment import alignment_payload

    # Execution links are not part of the commitment: linking work must not void an authorization.
    return json_ready(
        {
            **alignment_payload(action),
            "action_id": action.pk,
            "revision_id": action.plan_revision_id,
            "title": action.title,
            "description": action.description,
            "owner_id": action.owner_id,
            "start": action.planned_start,
            "end": action.planned_end,
            "cost": action.estimated_cost,
            **(
                {
                    "solution": str(action.solution_id),
                    "execution_scope": action.execution_scope,
                    "execution_mode": action.execution_mode,
                    "execution_unit": str(action.execution_unit_id or ""),
                    "services": sorted(str(pk) for pk in action.services.values_list("pk", flat=True)),
                    "solution_choice": str(action.solution.selected_option_id),
                    "goals": sorted(
                        str(pk)
                        for pk in set(action.contributing_goals.values_list("pk", flat=True))
                        | ({action.goal_id} if action.goal_id else set())
                    ),
                    "needs": sorted(str(pk) for pk in action.needs.values_list("pk", flat=True)),
                }
                if action.solution_id
                else {}
            ),
            "commitments": [
                row
                for row in management_payload(action.plan_revision)["commitments"]
                if row["action_id"] == str(action.pk)
            ],
            "risks": sorted(
                str(pk)
                for pk in set(action.governance_risks.values_list("pk", flat=True))
                | set(
                    action.plan_risks.filter(linked_risk__isnull=False).values_list(
                        "linked_risk_id", flat=True
                    )
                )
                | set(
                    action.plan_risks.filter(updates__linked_risk__isnull=False).values_list(
                        "updates__linked_risk_id", flat=True
                    )
                )
            ),
            "indicators": sorted(str(pk) for pk in action.linked_indicators.values_list("pk", flat=True)),
        }
    )


def same_action_definition(snapshot, definition):
    # Decimal scale does not change an approved amount. Keep historical snapshots intact.
    original = dict(snapshot)
    current = dict(definition)
    for value in (original, current):
        # Snapshots taken before project links left the definition still hold them.
        value.pop("projects", None)
        if "cost" in value:
            value["cost"] = Decimal(str(value["cost"]))
    return original == current


def planning_enforced():
    """Execution gates require approved planning only while the Planning module is in use."""
    from core.module_access import current_availability

    return current_availability().enabled("planning")


def action_executable_prerequisites_met(action):
    """Structural prerequisites required before an action can run (approved or urgent)."""
    return not (
        action.plan_revision.plan.kind == ICTPlanKind.STRATEGIC
        or not action.solution_id
        or action.solution.state != "SELECTED"
        or not action.solution.selected_option_id
        or not action.execution_scope.strip()
        or not (action.goal_id or action.contributing_goals.exists())
    )


def action_executable(action, on_date):
    """The action's own conditions to run on ``on_date``, before any approval or urgent authorization."""
    return action.planned_start <= on_date <= action.planned_end and action_executable_prerequisites_met(
        action
    )


def action_authorized(action, *, on_date=None, _authorizations=None):
    today = timezone.localdate()
    on_date = on_date or today
    revision = action.plan_revision
    if not action_executable(action, on_date):
        return False
    if approved_revision(revision, today) and approved_revision(revision, on_date):
        return True
    if revision.state not in {"DRAFT", "RETURNED", "APPRAISAL", "REVIEW"}:
        return False
    # A snapshot is costly to build; it is only needed when an eligible authorization exists.
    definition = None
    authorizations = (
        action.execution_authorizations.filter(decision="APPROVED", regularize_by__gte=max(today, on_date))
        if _authorizations is None
        else (
            auth
            for auth in _authorizations
            if auth.decision == "APPROVED" and auth.regularize_by >= max(today, on_date)
        )
    )
    for auth in authorizations:
        if definition is None:
            definition = action_definition(action)
        if same_action_definition(auth.snapshot, definition):
            return True
    return False


def authorization_reason(action, on_date=None) -> Issue | None:
    """Explain why ``action_authorized`` is False for this action, or None if it is True.

    Mirrors ``action_authorized``'s branches so each cause names the action and links to
    where it is fixed, instead of the one generic "regularize the planning" message.
    """
    from governance.services.planning_workspace import cycle_url

    today = timezone.localdate()
    on_date = on_date or today
    if action_authorized(action, on_date=on_date):
        return None
    revision = action.plan_revision
    if on_date < action.planned_start and action_authorized(action, on_date=action.planned_start):
        # Waiting is the only blocker: say when instead of calling it a planning fault.
        return Issue(
            gettext(
                "Action %(code)s starts on %(start)s: wait until then, or have its planned start brought forward."
            )
            % {"code": action.code, "start": localized_date(action.planned_start)},
            url=reverse("management:planning-content-edit", args=["action", revision.pk, action.pk]),
        )
    strategic = revision.plan.kind == ICTPlanKind.STRATEGIC
    # A macro-action runs only through its tactical detail: that is its blocker, whatever its window.
    if not strategic and on_date < action.planned_start:
        # Not started is not out of the window (R6-PLAN-06).
        return Issue(
            gettext("Action %(code)s starts on %(start)s.")
            % {"code": action.code, "start": localized_date(action.planned_start)},
            url=reverse("management:planning-content-edit", args=["action", revision.pk, action.pk]),
        )
    if not strategic and on_date > action.planned_end:
        return Issue(
            gettext("Action %(code)s is outside its planned execution window (%(start)s–%(end)s).")
            % {
                "code": action.code,
                "start": localized_date(action.planned_start),
                "end": localized_date(action.planned_end),
            },
            url=reverse("management:planning-content-edit", args=["action", revision.pk, action.pk]),
        )
    from governance.services.planning_solutions import action_issues

    issues = action_issues(action)
    if strategic:
        issues.insert(
            0, gettext("Detail the strategic macro action in a tactical plan before linking execution.")
        )
    if issues:
        # The first pending item that knows where it is fixed; the action edit page otherwise.
        return Issue(
            " ".join(str(issue) for issue in issues),
            url=next((issue.url for issue in issues if getattr(issue, "url", None)), None)
            or reverse("management:planning-content-edit", args=["action", revision.pk, action.pk]),
        )
    if revision.state not in {"DRAFT", "RETURNED", "APPRAISAL", "REVIEW"}:
        return Issue(
            gettext(
                "Action %(code)s has no approved, current plan revision in effect; regularize the planning."
            )
            % {"code": action.code},
            url=cycle_url(revision.plan.cycle, "plan", revision=revision, section="approvals"),
        )
    pending = (
        action.execution_authorizations.filter(decision="PENDING", regularize_by__gte=on_date)
        .select_related("requested_by")
        .order_by("-created_at")
        .first()
    )
    if pending and same_action_definition(pending.snapshot, action_definition(action)):
        from core.forms import person_label
        from governance.services.planning_workspace import recorders

        cycle = revision.plan.cycle
        names = [person_label(user) for user in recorders(pending.requested_by, cycle, cycle.final_body)]
        who = (
            ", ".join(names[:3]) + ("…" if len(names) > 3 else "")
            if names
            else gettext("no one can deliberate it yet: set up the cycle's decision body")
        )
        return Issue(
            gettext("Urgent start requested on %(date)s by %(person)s; awaiting deliberation by %(names)s.")
            % {
                "date": localized_date(timezone.localtime(pending.created_at).date()),
                "person": person_label(pending.requested_by),
                "names": who,
            },
            url=reverse("management:planning-pdca", args=[revision.pk]),
        )
    if revision.state in {"APPRAISAL", "REVIEW"}:
        from core.forms import person_label

        # Nothing to request while it is deliberated: the assigned recorder records the stage.
        return Issue(
            gettext("Revision %(n)s awaits %(stage)s by %(names)s.")
            % {
                "n": revision.revision,
                "stage": deliberation_stage(revision),
                "names": person_label(revision.decision_recorder)
                if revision.decision_recorder_id
                else gettext("the decision body"),
            },
            url=reverse("management:planning-pdca", args=[revision.pk]),
        )
    return Issue(
        gettext(
            "Revision %(n)s of %(plan)s is still a draft: submit it for deliberation, or request an urgent start."
        )
        % {"n": revision.revision, "plan": revision.plan.code},
        url=cycle_url(revision.plan.cycle, "plan", revision=revision, section="approvals"),
    )


def action_pending(action):
    """Every item the action lacks to authorize coverage and to submit its revision, each linked to its fix."""
    from governance.services.planning import action_resource_issues
    from governance.services.planning_assurance import action_submission_issues
    from governance.services.planning_solutions import action_issues
    from governance.services.planning_workspace import cycle_url

    revision = action.plan_revision
    return [
        Issue(
            issue,
            url=issue.url or cycle_url(revision.plan.cycle, "plan", revision=revision, section=issue.section),
        )
        for issue in action_issues(action) + action_submission_issues(action) + action_resource_issues(action)
    ]


def deliberation_stage(revision):
    """The gate a revision in deliberation awaits: committee appraisal first, then the final draft."""
    gate = m.PlanningGate.COMMITTEE_APPRAISAL if revision.state == "APPRAISAL" else m.PlanningGate.FINAL_DRAFT
    return gate.label


def require_actions(actions, *, on_date=None, missing_message=None, explain=True):
    if not planning_enforced():
        return None
    actions = actions.select_related("plan_revision__plan")
    if not explain:
        # Status-only views need the same authorization check but not a query per linked action.
        today = timezone.localdate()
        actions = actions.select_related("solution").prefetch_related(
            "contributing_goals",
            Prefetch(
                "execution_authorizations",
                queryset=m.PlanningExecutionAuthorization.objects.filter(
                    decision="APPROVED", regularize_by__gte=min(today, on_date or today)
                ),
                to_attr="_eligible_coverage_authorizations",
            ),
        )
    actions = list(actions)
    if not actions:
        raise ValidationError(
            missing_message
            or gettext("Link the project to a planned action to enable start and monitoring."),
            code="planning_coverage",
        )
    for action in actions:
        if action_authorized(
            action,
            on_date=on_date,
            _authorizations=getattr(action, "_eligible_coverage_authorizations", None),
        ):
            return action
    if not explain:
        # Status-only callers do not display individual explanations or restricted record titles.
        raise ValidationError(
            missing_message or gettext("Planning authorization is pending."), code="planning_coverage"
        )
    # An action and its revised copy are one commitment: explain the version in force (the approved
    # one, else the latest), not a draft copy's window nor a superseded version's.
    by_pk = {action.pk: action for action in actions}
    hidden = set()
    for action in actions:
        if previous := by_pk.get(action.predecessor_action_id):
            draft_copy = (
                action.plan_revision.state != "APPROVED" and previous.plan_revision.state == "APPROVED"
            )
            hidden.add(action.pk if draft_copy else previous.pk)
    reasons = [authorization_reason(action, on_date=on_date) for action in actions if action.pk not in hidden]
    raise ValidationError(
        [ValidationError(reason, code="planning_coverage") for reason in dict.fromkeys(reasons)]
    )


def action_coverage(action, lineage=None):
    if action.plan_revision.plan.kind == ICTPlanKind.STRATEGIC:
        # A macro-action is covered through the tactical actions of approved, current revisions that
        # detail any earlier version of it; name them (R6-PLAN-06, R12 review).
        lineage = m.revision_lineage_map(action.plan_revision) if lineage is None else lineage
        versions = [pk for pk, head in lineage.items() if head == action.pk]
        details = (
            m.PlanningAction.objects.filter(
                strategic_action_id__in=versions,
                plan_revision__state="APPROVED",
                plan_revision__plan__current_revision=F("plan_revision"),
            )
            .select_related("plan_revision__plan")
            .order_by("code")
        )
        if details:
            notice = gettext("Covered through tactical action %(actions)s.") % {
                "actions": ", ".join(f"{item.code} ({item.plan_revision.plan.code})" for item in details)
            }
            if timezone.localdate() < action.planned_start:
                notice += " " + gettext("Starts on %(date)s.") % {
                    "date": localized_date(action.planned_start)
                }
            return {"action_id": str(action.pk), "authorized": True, "reason": "", "notice": notice}
    if not action_authorized(action):
        return {
            "action_id": str(action.pk),
            "authorized": False,
            "reason": authorization_reason(action),
        }
    notices = []
    try:
        for commitment in action.management_commitments.select_related("baseline", "continuity_plan"):
            if commitment.baseline_id:
                require_baseline(commitment.baseline)
            else:
                require_continuity(commitment.continuity_plan)
                if continuity_changed(commitment.continuity_plan):
                    notices.append(f"{commitment.continuity_plan.code}: {CONTINUITY_CHANGED}")
    except ValidationError as exc:
        return {"action_id": str(action.pk), "authorized": False, "reason": " ".join(exc.messages)}
    return {"action_id": str(action.pk), "authorized": True, "reason": "", "notice": " ".join(notices)}


def require_baseline(baseline, *, on_date=None):
    if not planning_enforced():
        return None
    commitments = (
        m.PlanningManagementCommitment.objects.filter(baseline=baseline)
        .exclude(plan_revision__state="DISCARDED")
        .select_related("action__plan_revision__plan")
    )
    first = None
    for commitment in commitments:
        action = commitment.action
        if not action_authorized(action, on_date=on_date):
            first = first or commitment
            continue
        if action.plan_revision.state == "APPROVED":
            planned = (
                action.plan_revision.snapshot.get("restricted", {})
                .get("management", {})
                .get("commitments", [])
            )
            definition = baseline_definition(baseline)
            if not any(row.get("baseline") == definition for row in planned):
                continue
        return commitment
    # The first commitment whose action is not covered says where to fix it, as ``require_actions`` does.
    if first and (reason := authorization_reason(first.action, on_date=on_date)):
        raise ValidationError(reason, code="planning_coverage")
    raise ValidationError(
        gettext(
            "The baseline requires configuration corresponding to approved and current planning or valid urgent authorization."
        )
    )


def require_project(project):
    # Links on a discarded draft can no longer be confirmed or removed; they are history.
    links = project.planning_action_links.exclude(action__plan_revision__state="DISCARDED")
    if planning_enforced():
        from governance.services.planning_solutions import check_execution_scope

        # A draft's scope (or a superseded one) gates nothing until it is authorized.
        for link in links.select_related("action__plan_revision__plan"):
            if action_authorized(link.action):
                check_execution_scope(link, project)
    return require_actions(m.PlanningAction.objects.filter(project_links__in=links))


def _frozen_continuity(revision, plan):
    """The continuity block the approved revision froze for ``plan``, or None."""
    return next(
        (
            row["continuity"]
            for row in revision.snapshot.get("restricted", {}).get("management", {}).get("commitments", [])
            if (row.get("continuity") or {}).get("id") == str(plan.pk)
        ),
        None,
    )


def require_continuity(plan, *, on_date=None):
    if not planning_enforced():
        return None
    for commitment in plan.planning_commitments.select_related("action__plan_revision__plan"):
        if not action_authorized(commitment.action, on_date=on_date):
            continue
        # The approved plan covers the continuity plan itself; later edits approved in its own
        # workflow keep it covered (see continuity_changed) until the next revision re-freezes it.
        if commitment.plan_revision.state == "APPROVED" and not _frozen_continuity(
            commitment.plan_revision, plan
        ):
            continue
        return commitment
    raise ValidationError(
        gettext("The exercise requires an approved continuity commitment or valid urgent authorization.")
    )


def continuity_changed(plan):
    """Whether the plan changed since an approved IT plan covering it froze its text."""
    if not planning_enforced():
        return False
    current = continuity_definition(plan)
    for commitment in plan.planning_commitments.filter(plan_revision__state="APPROVED").select_related(
        "action__plan_revision__plan"
    ):
        frozen = _frozen_continuity(commitment.plan_revision, plan)
        if frozen and frozen != current and action_authorized(commitment.action):
            return True
    return False


CONTINUITY_CHANGED = gettext_lazy(
    "Changed since the IT plan approval — will be updated in the next revision."
)


def risk_actions(risk):
    """The same coverage relationships for the execution gate and its UI guidance."""
    if risk is None or risk._state.adding:
        return m.PlanningAction.objects.none()
    return (
        m.PlanningAction.objects.filter(
            Q(governance_risks=risk)
            | Q(plan_risks__linked_risk=risk)
            | Q(plan_risks__updates__linked_risk=risk)
        )
        .exclude(plan_revision__state="DISCARDED")
        .distinct()
    )


def require_risk(risk, *, explain=True):
    return require_actions(
        risk_actions(risk),
        missing_message=gettext("Link this risk to an authorized planning action to start treatment."),
        explain=explain,
    )


def require_indicator(indicator, *, monitoring_period=None):
    if not planning_enforced():
        return None
    if monitoring_period is not None:
        from governance.services.planning import applicable_indicator_commitments

        revision = monitoring_period.plan_revision
        commitment = applicable_indicator_commitments(revision).filter(indicator=indicator).first()
        if (
            commitment is not None
            and monitoring_period.state in {"OPEN", "RETURNED", "REVIEW", "APPROVED"}
            and approved_revision(revision, monitoring_period.period_start)
            and approved_revision(revision, monitoring_period.period_end)
        ):
            return commitment
        raise ValidationError(
            gettext("The measurement requires commitment in approved planning for the monitored period.")
        )
    for commitment in m.PlanningIndicatorCommitment.objects.filter(indicator=indicator).select_related(
        "plan_revision__plan"
    ):
        if approved_revision(commitment.plan_revision, timezone.localdate()):
            return commitment
    return require_actions(
        m.PlanningAction.objects.filter(linked_indicators=indicator),
        missing_message=gettext("Link this indicator to an authorized planning action to enable monitoring."),
    )


@transaction.atomic
def copy_catalog_controls(*, actor, revision, baseline, control_ids, rationale):
    from compliance.models import BaselineDirectControl, BaselineRevision, SCFControl
    from compliance.permissions import can_manage_program
    from compliance.services.programs import rebuild_baseline_controls
    from core.review import record_transition
    from governance.services.planning_access import ensure_cycle_manager

    lock_graph()
    revision = m.ICTPlanRevision.objects.select_for_update().get(pk=revision.pk)
    baseline = BaselineRevision.objects.select_for_update().select_related("program").get(pk=baseline.pk)
    ensure_cycle_manager(actor, revision.plan.cycle)
    if not can_manage_program(actor, baseline.program):
        raise PermissionDenied(gettext("You cannot elaborate the baseline in this scope."))
    if revision.state not in {"DRAFT", "RETURNED"} or baseline.state != "DRAFT":
        raise ValidationError(gettext("The copy requires plan and baseline in preparation."))
    if not m.PlanningManagementCommitment.objects.filter(plan_revision=revision, baseline=baseline).exists():
        raise ValidationError(
            gettext("Link the baseline to a commitment of this review before copying controls.")
        )
    if not rationale.strip():
        raise ValidationError(gettext("Give the reason for adopting the controls."))
    selected = {str(pk) for pk in control_ids}
    controls = list(SCFControl.objects.filter(pk__in=selected, release_id=baseline.release_id))
    if not selected or {str(item.pk) for item in controls} != selected:
        raise ValidationError(gettext("Select controls from the same SCF version of the baseline."))
    created = 0
    for control in controls:
        _, added = BaselineDirectControl.objects.get_or_create(
            baseline=baseline, control=control, defaults={"rationale": rationale.strip()}
        )
        created += int(added)
    rebuild_baseline_controls(baseline)
    record_transition(
        revision,
        actor,
        "PLANNING_SCF_COPY",
        metadata={"baseline_id": str(baseline.pk), "controls": sorted(selected), "created": created},
    )
    return {"selected": len(selected), "created": created}


@transaction.atomic
def request_authorization(*, actor, action, justification, scope, regularize_by):
    from core.review import notify, record_transition
    from governance.services.grc_work import pending_task
    from governance.services.planning_access import ensure_cycle_manager
    from governance.services.planning_workspace import recorders
    from work.project_services import lock_graph

    lock_graph()
    # The revision row first, as discard_plan_revision locks it: no request lands on a discarded draft.
    state = (
        m.ICTPlanRevision.objects.select_for_update()
        .values_list("state", flat=True)
        .get(pk=action.plan_revision_id)
    )
    action = (
        m.PlanningAction.objects.select_for_update()
        .select_related("plan_revision__plan__cycle__final_body")
        .get(pk=action.pk)
    )
    ensure_cycle_manager(actor, action.plan_revision.plan.cycle)
    if state not in {"DRAFT", "RETURNED"}:
        raise ValidationError(gettext("Urgent authorization requires commitment in draft."))
    if not action_executable_prerequisites_met(action):
        raise ValidationError(
            gettext(
                "Urgent authorization requires a tactical action with a selected solution, goal, and execution scope."
            )
        )
    minimum_regularize_by = max(timezone.localdate(), action.planned_start)
    if regularize_by < minimum_regularize_by:
        raise ValidationError(
            gettext("The regularization deadline cannot be earlier than the action start date.")
            if action.planned_start > timezone.localdate()
            else gettext("The regularization deadline has already expired.")
        )
    item = m.PlanningExecutionAuthorization.objects.create(
        action=action,
        justification=justification,
        scope=scope,
        regularize_by=regularize_by,
        requested_by=actor,
        snapshot=action_definition(action),
    )
    record_transition(action, actor, "PLANNING_URGENCY_REQUEST", metadata={"authorization_id": str(item.pk)})
    cycle = action.plan_revision.plan.cycle
    eligible = recorders(actor, cycle, cycle.final_body)
    if eligible:
        title = format_lazy(gettext_lazy("Urgent authorization requested: {value0}"), value0=f"{action.code}")
        for recipient in eligible:
            notify(
                recipient,
                key=f"planning-urgency-request:{item.pk}:{recipient.pk}",
                title=title,
                message=format_lazy(gettext_lazy("Deadline {value0}."), value0=localized_date(regularize_by)),
                link=reverse("management:planning-pdca", args=[action.plan_revision_id]),
                about=item,
            )
        chair = cycle.final_body.chair
        assignee = chair if chair in eligible else min(eligible, key=lambda user: user.username)
        pending_task(
            item,
            assignee=assignee,
            title=title,
            url=reverse("management:planning-pdca", args=[action.plan_revision_id]),
            unit_id=action.execution_unit_id,
            due_date=regularize_by,
            kind="REVIEW",
        )
    return item


@transaction.atomic
def decide_authorization(
    *, actor, authorization, approve, reference, evidence_url="", decided_on=None, opinion="", evidence=None
):
    from core.review import record_transition, request_subject, settle_requests
    from governance.services.grc_work import finish_task
    from governance.services.planning import _validate_decision_recorder, apply_deliberation_evidence
    from work.project_services import lock_graph

    lock_graph()
    item = (
        m.PlanningExecutionAuthorization.objects.select_for_update(
            of=(
                "self",
                "action",
                "action__plan_revision",
                "action__plan_revision__plan",
                "action__plan_revision__plan__cycle",
            )
        )
        .select_related("action__plan_revision__plan__cycle", "requested_by")
        .get(pk=authorization.pk)
    )
    cycle = item.action.plan_revision.plan.cycle
    _validate_decision_recorder(actor, item.requested_by, cycle, cycle.final_body)
    if item.decision != "PENDING":
        raise ValidationError(gettext("The authorization has already been decided."))
    changed = not same_action_definition(item.snapshot, action_definition(item.action))
    # A changed commitment can still be rejected; only approving it is refused.
    if item.regularize_by < timezone.localdate() or (approve and changed):
        raise ValidationError(
            gettext("The request has expired or the commitment has changed. Register new request.")
        )
    if not reference.strip():
        raise ValidationError(gettext("Enter the decision reference."))
    if decided_on and decided_on > timezone.localdate():
        raise ValidationError({"decided_on": gettext("The decision date cannot be in the future.")})
    if cycle.external_decisions and (not evidence or evidence_url):
        raise ValidationError(gettext("External deliberation requires attached PDF document."))
    item.decision = "APPROVED" if approve else "REJECTED"
    item.recorded_by = actor
    item.reference = reference
    item.decided_on = decided_on
    item.opinion = opinion
    apply_deliberation_evidence(item, upload=evidence, url=evidence_url)
    item.decided_at = timezone.now()
    item.save()
    finish_task(item)
    # Every eligible recorder was asked; the task holds only one of them.
    settle_requests(request_subject(item))
    record_transition(
        item.action,
        actor,
        "PLANNING_URGENCY_DECISION",
        metadata={"authorization_id": str(item.pk), "decision": item.decision},
    )
    if approve:
        from governance.services.risk_planning import settle_coverage_requests

        settle_coverage_requests()
    return item


def review_payload(period, *, restricted=True):
    reviews = period.management_reviews.select_related("action").prefetch_related("improvements")
    if not restricted:
        reviews = (
            reviews.exclude(action__visibility="RESTRICTED")
            .exclude(action__annex__visibility="RESTRICTED")
            .exclude(action__management_commitments__visibility="RESTRICTED")
        )
    return json_ready(
        [
            {
                "action_code": review.action.code,
                "analysis": review.analysis,
                "has_deviation": review.has_deviation,
                "disposition": review.disposition,
                "rationale": review.rationale,
                "improvements": list(
                    review.improvements.values(
                        "id", "description", "owner_id", "due_date", "task_id", "verification", "completed_at"
                    )
                ),
            }
            for review in reviews
        ]
    )


def monitoring_evidence(period, *, restricted=True):
    from compliance.models import ControlAssessment

    commitments = visible_content(
        m.PlanningManagementCommitment.objects.filter(plan_revision=period.plan_revision).select_related(
            "action", "baseline", "continuity_plan"
        ),
        restricted=restricted,
    )
    if not restricted:
        commitments = commitments.exclude(action__visibility="RESTRICTED").exclude(
            action__annex__visibility="RESTRICTED"
        )
    rows = []
    for item in commitments:
        assessments = []
        exercises = []
        if item.baseline_id:
            assessments = list(
                ControlAssessment.objects.filter(
                    campaign__baseline=item.baseline,
                    campaign__starts_on__lte=period.period_end,
                    campaign__due_date__gte=period.period_start,
                ).values(
                    "id", "program_control__control__code", "state", "result", "actual_maturity", "due_date"
                )
            )
        if item.continuity_plan_id:
            exercises = [
                {
                    "id": exercise.pk,
                    "scheduled_for": exercise.scheduled_for,
                    "outcome": exercise.outcome,
                    "findings": exercise.findings,
                    "corrective_actions": exercise.corrective_actions,
                    "action_due": exercise.action_due,
                    "met_rto": exercise.met_rto,
                    "met_rpo": exercise.met_rpo,
                }
                for exercise in item.continuity_plan.exercises.select_related(
                    "plan__service",
                    "plan__process",
                    "plan__product",
                    "plan__application",
                    "plan__configuration_item",
                ).filter(scheduled_for__range=(period.period_start, period.period_end))
            ]
        rows.append(
            {
                "action_id": str(item.action_id),
                "action_code": item.action.code,
                "assessments": assessments,
                "exercises": exercises,
                "continuity_plan_id": item.continuity_plan_id,
            }
        )
    return json_ready(rows)


def missing_analyses(period):
    """Actions with control or continuity commitments whose PDCA analysis the period still lacks."""
    return (
        m.PlanningAction.objects.filter(
            plan_revision=period.plan_revision, management_commitments__isnull=False
        )
        .exclude(pk__in=period.management_reviews.values("action_id"))
        .distinct()
    )


def validate_monitoring(period):
    from compliance.models import AssessmentState, ConformityResult

    for update in period.risk_updates.select_related("risk", "linked_risk"):
        update.validate_risk_register()

    if missing_analyses(period).exists():
        raise ValidationError(gettext("Register PDCA analysis of all control commitments and continuity."))
    for review in period.management_reviews.all():
        if not review.disposition or not review.rationale.strip():
            raise ValidationError(gettext("All PDCA analysis requires decision and justification."))
        if review.disposition in {"CORRECT", "REPLAN"} and not review.improvements.exists():
            raise ValidationError(
                gettext("Corrections and replanning require action with responsibility and deadline.")
            )
    for update in period.action_updates.filter(status="AT_RISK"):
        if not period.management_reviews.filter(action=update.action, has_deviation=True).exists():
            raise ValidationError(
                gettext("Register the destination of the detour of the action {value0}.").format(
                    value0=f"{update.action.code}"
                )
            )
    for row in monitoring_evidence(period):
        failed = any(
            item["state"] == AssessmentState.APPROVED
            and item["result"] in {ConformityResult.NONCONFORMING, ConformityResult.PARTIAL}
            for item in row["assessments"]
        )
        failed = failed or any(
            item["outcome"] in {"PARTIAL", "FAILED"}
            or (item["outcome"] == "SUCCESS" and (item["met_rto"] is False or item["met_rpo"] is False))
            for item in row["exercises"]
        )
        if (
            failed
            and not period.management_reviews.filter(action_id=row["action_id"], has_deviation=True).exists()
        ):
            raise ValidationError(
                gettext("Record the destination of the unsatisfactory results of {value0}.").format(
                    value0=f"{row['action_code']}"
                )
            )


@transaction.atomic
def create_improvement(*, actor, review, description, owner, due_date, task=None):
    from core.review import notify
    from governance.services.planning import ensure_cycle_monitor

    ensure_cycle_monitor(actor, review.action.plan_revision.plan.cycle)
    item = m.PlanningImprovement(
        review=review, description=description, owner=owner, due_date=due_date, task=task
    )
    if task is not None:
        # The owner is told through their own task; someone else's would leave them unaware.
        if task.assignee_id != owner.pk:
            raise ValidationError(
                gettext("Choose a task assigned to the improvement owner, or leave it empty to create one.")
            )
        item.save()
        return item
    from work.services import create_task

    try:
        with transaction.atomic():
            item.task = create_task(
                actor=actor,
                # The title says what to do, not only for which action.
                title=format_lazy(
                    gettext_lazy("Correction or improvement: {value0} — {value1}"),
                    value0=f"{review.action.code}",
                    value1=Truncator(" ".join(description.split())).chars(150),
                ),
                assignee=owner,
                unit=review.action.execution_unit,
                description=description,
                due_date=due_date,
                # A request to the owner, as the no-task notice below; finishing the task settles it (R4-PLAN-06).
                about=item,
                # Named like a service improvement's notice, not as any new task (R5-PLAN-05).
                notice_title=format_lazy(
                    gettext_lazy("Improvement to treat: {value0}"), value0=f"{review.action.code}"
                ),
            )
            item.save()
            _link_improvement_task(actor, review.action, item.task)
    except (PermissionDenied, ValidationError):
        # Roll the task creation and the failed save back together: any Task
        # created above (and its own notification) is undone with it, so the
        # owner gets exactly one notification for the no-task fallback below.
        item.task = None
        item.save()
        notify(
            owner,
            key=f"planning-improvement:{item.pk}",
            title=gettext_lazy("For correction or improvement"),
            message=format_lazy(gettext_lazy("Deadline {value0}."), value0=localized_date(due_date)),
            link=reverse("management:planning-pdca", args=[review.action.plan_revision_id]),
            about=item,
        )
    return item


def _link_improvement_task(actor, action, task):
    """Make the new task the reviewed action's execution, so its owner can start it at once.

    Not ``link_execution``: its cycle-manager check would drop the task when a monitor creates
    it. An action that cannot take execution (strategic, or without a solution and scope)
    leaves the task unlinked rather than lost.
    """
    from core.review import record_transition
    from governance.services.planning_solutions import execution_scope_snapshot
    from work.models import PlanningActionTaskLink

    try:
        PlanningActionTaskLink.objects.create(
            action=action,
            task=task,
            kind="EXECUTION",
            created_by=actor,
            scope_snapshot=execution_scope_snapshot(action, task),
        )
    except ValidationError:
        return
    record_transition(action, actor, "EXECUTION_LINKED", metadata={"type": "tasks", "target": str(task.pk)})
    record_transition(task, actor, "PLANNING_LINKED", metadata={"action": str(action.pk)})


@transaction.atomic
def verify_improvement(*, actor, improvement, verification):
    from core.review import record_transition, request_subject, settle_requests
    from governance.services.planning import ensure_cycle_monitor

    # Same lock order as PlanningImprovement.save(): graph -> monitoring period -> improvement.
    lock_graph()
    period_id = m.PlanningImprovement.objects.values_list("review__period_id", flat=True).get(
        pk=improvement.pk
    )
    m.PlanningMonitoringPeriod.objects.select_for_update().get(pk=period_id)
    item = (
        m.PlanningImprovement.objects.select_for_update(of=("self",))
        .select_related("review__period__plan_revision__plan__cycle", "task")
        .get(pk=improvement.pk)
    )
    ensure_cycle_monitor(actor, item.review.period.plan_revision.plan.cycle)
    if item.completed_at:
        raise ValidationError(gettext("Check complete is unchangeable."))
    if item.review.period.state != "APPROVED":
        raise ValidationError(gettext("The verification requires approved deliberation of the monitoring."))
    if actor.pk == item.owner_id:
        raise ValidationError(gettext("Verification requires an independent reviewer and evidence."))
    if item.task_id and item.task.status != TaskStatus.DONE:
        raise ValidationError(gettext("Complete the linked task before verifying the improvement."))
    item.verification = verification.strip()
    item.verified_by = actor
    item.completed_at = timezone.now()
    item.save()
    record_transition(item, actor, "PLANNING_IMPROVEMENT_VERIFIED")
    # The owner's request to correct or improve (sent when no task could carry it) is answered.
    settle_requests(request_subject(item))
    return item


@transaction.atomic
def schedule_authorization_alerts():
    from work.project_services import lock_graph

    lock_graph()
    from core.review import record_transition
    from governance.services.grc_work import finish_task
    from governance.services.planning import notify

    today = timezone.localdate()
    for item in m.PlanningExecutionAuthorization.objects.filter(
        decision="PENDING", regularize_by__lt=today
    ).select_related("action__plan_revision", "requested_by"):
        item.decision = "EXPIRED"
        item.save()
        finish_task(item)
        record_transition(
            item.action, None, "PLANNING_URGENCY_EXPIRED", metadata={"authorization_id": str(item.pk)}
        )
        notify(
            item.requested_by,
            key=f"planning-urgency-request-expired:{item.pk}",
            title=format_lazy(
                gettext_lazy("Urgent authorization expired: {value0}"), value0=f"{item.action.code}"
            ),
            message=format_lazy(
                gettext_lazy("Deadline {value0}."), value0=localized_date(item.regularize_by)
            ),
            link=reverse("management:planning-pdca", args=[item.action.plan_revision_id]),
        )

    count = 0
    # A discarded draft can no longer be regularized; its authorizations stopped authorizing.
    # An approved revision regularized them for good, also once superseded or past its term.
    for item in (
        m.PlanningExecutionAuthorization.objects.filter(decision="APPROVED", regularize_by__lte=today)
        .exclude(action__plan_revision__state__in=["APPROVED", "DISCARDED", "SUPERSEDED"])
        .select_related("action__plan_revision__plan__cycle__final_body", "requested_by", "recorded_by")
    ):
        cycle = item.action.plan_revision.plan.cycle
        for recipient in {
            cycle.owner,
            item.action.owner,
            item.requested_by,
            item.recorded_by,
            cycle.final_body.chair,
        }:
            if recipient:
                notify(
                    recipient,
                    key=f"planning-urgency-expired:{item.pk}:{today}:{recipient.pk}",
                    title=format_lazy(
                        gettext_lazy("Planning regularization: {value0}"), value0=f"{item.action.code}"
                    ),
                    message=format_lazy(
                        gettext_lazy(
                            "Regularization period: {value0}. New beginnings depend on current authorization."
                        ),
                        value0=localized_date(item.regularize_by),
                    ),
                    link=reverse("management:planning-pdca", args=[item.action.plan_revision_id]),
                )
        count += 1
    return count


def baseline_references(baseline, user):
    from governance.services.planning_access import can_view_cycle, scoped_planning_cycles

    items = (
        baseline.planning_commitments.filter(plan_revision__plan__cycle__in=scoped_planning_cycles(user))
        .exclude(plan_revision__state="DISCARDED")
        .select_related("plan_revision__plan__cycle", "action__annex")
    )
    return [
        item
        for item in items
        if can_view_cycle(user, item.plan_revision.plan.cycle, restricted=True)
        or (
            item.visibility != "RESTRICTED"
            and item.action.visibility != "RESTRICTED"
            and (not item.action.annex_id or item.action.annex.visibility != "RESTRICTED")
        )
    ]


def governance_attention(user, *, cycles, today=None):
    from governance.services.planning_access import can_view_cycle

    today = today or timezone.localdate()
    cycles = list(cycles)
    if not cycles:
        return []
    cycle_ids = [cycle.pk for cycle in cycles]
    restricted_ids = [cycle.pk for cycle in cycles if can_view_cycle(user, cycle, restricted=True)]
    states = ["DRAFT", "APPRAISAL", "REVIEW", "RETURNED", "APPROVED"]
    revisions = m.ICTPlanRevision.objects.filter(plan__cycle_id__in=cycle_ids, state__in=states)
    # Superseded revisions still own open improvements: they count on the plan's current revision.
    actions = m.PlanningAction.objects.filter(
        plan_revision__plan__cycle_id__in=cycle_ids, plan_revision__state__in=[*states, "SUPERSEDED"]
    )
    internal_actions = (
        actions.exclude(visibility="RESTRICTED")
        .exclude(annex__visibility="RESTRICTED")
        .exclude(management_commitments__visibility="RESTRICTED")
    )
    actions = actions.filter(Q(plan_revision__plan__cycle_id__in=restricted_ids) | Q(pk__in=internal_actions))
    pending_filter = Q(decision="PENDING")
    expired_filter = Q(decision="APPROVED", regularize_by__lt=today) & ~Q(
        action__plan_revision__state="APPROVED"
    )
    authorizations = {
        row["action__plan_revision_id"]: row
        for row in m.PlanningExecutionAuthorization.objects.filter(
            action__in=actions.filter(plan_revision__in=revisions)
        )
        .filter(pending_filter | expired_filter)
        .order_by()
        .values("action__plan_revision_id")
        .annotate(
            pending=Count("pk", filter=pending_filter),
            expired=Count("pk", filter=expired_filter),
            due_date=Min("regularize_by"),
            pending_due=Min("regularize_by", filter=pending_filter),
            expired_due=Min("regularize_by", filter=expired_filter),
        )
    }
    improvements = {}
    for row in (
        m.PlanningImprovement.objects.filter(review__action__in=actions, completed_at__isnull=True)
        .order_by()
        .values(
            "review__action__plan_revision_id",
            "review__action__plan_revision__state",
            "review__action__plan_revision__plan__current_revision_id",
        )
        .annotate(improvements=Count("pk"), due_date=Min("due_date"))
    ):
        key = (
            row["review__action__plan_revision__plan__current_revision_id"]
            if row["review__action__plan_revision__state"] == "SUPERSEDED"
            else row["review__action__plan_revision_id"]
        )
        if key is None:
            continue
        entry = improvements.setdefault(key, {"improvements": 0, "due_date": None})
        entry["improvements"] += row["improvements"]
        entry["due_date"] = min(filter(None, (entry["due_date"], row["due_date"])), default=None)
    # The PDCA opens on the period of the revision's earliest-due open improvement (superseded
    # ones are listed on the current revision whatever the period).
    periods = (
        dict(
            m.PlanningImprovement.objects.filter(
                review__action__in=actions,
                review__action__plan_revision__in=revisions,
                completed_at__isnull=True,
            )
            .order_by("-due_date", "-review__period__period_start")
            .values_list("review__action__plan_revision_id", "review__period_id")
        )
        if improvements
        else {}
    )
    cycle_by_id = {cycle.pk: cycle for cycle in cycles}
    rows = []
    for revision in revisions.filter(pk__in=authorizations.keys() | improvements.keys()).select_related(
        "plan"
    ):
        authorization = authorizations.get(revision.pk, {})
        improvement = improvements.get(revision.pk, {})
        dates = [item["due_date"] for item in (authorization, improvement) if item.get("due_date")]
        # Keep the already authorized and prefetched cycle for scope labels and navigation.
        revision.plan.cycle = cycle_by_id[revision.plan.cycle_id]
        rows.append(
            {
                "revision": revision,
                "pending": authorization.get("pending", 0),
                "expired": authorization.get("expired", 0),
                "improvements": improvement.get("improvements", 0),
                "due_date": min(dates) if dates else None,
                # Each kind's earliest deadline: the overview opens the revision holding it.
                "pending_due": authorization.get("pending_due"),
                "expired_due": authorization.get("expired_due"),
                "improvement_due": improvement.get("due_date"),
                "period": periods.get(revision.pk),
            }
        )
    return rows


def authorizations_to_deliberate(user):
    """Pending, unexpired urgent starts on draft revisions that ``user`` may record."""
    from core.models import CapabilityCode
    from core.permissions import has_action_capability
    from governance.services.planning import _validate_decision_recorder

    if not (
        has_action_capability(user, CapabilityCode.PLANNING_APPROVE, "approve")
        or has_action_capability(user, CapabilityCode.PLANNING_MANAGE, "update")
    ):
        return []
    rows = m.PlanningExecutionAuthorization.objects.filter(
        decision="PENDING",
        regularize_by__gte=timezone.localdate(),
        action__plan_revision__state__in=("DRAFT", "RETURNED"),
    ).select_related("requested_by", "action__plan_revision__plan__cycle__final_body")
    result = []
    # Rows whose commitment changed stay counted: they can still be rejected.
    # ponytail: Python filter over the few pending rows; push into SQL if they ever number in the thousands.
    for item in rows:
        cycle = item.action.plan_revision.plan.cycle
        try:
            _validate_decision_recorder(user, item.requested_by, cycle, cycle.final_body)
        except ValidationError:
            continue
        result.append(item)
    return result
