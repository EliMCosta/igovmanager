from __future__ import annotations

from collections import Counter, defaultdict
from datetime import date, timedelta
from decimal import Decimal
from functools import cache
from urllib.parse import urlencode

from django.core.exceptions import PermissionDenied
from django.db.models import (
    ExpressionWrapper,
    F,
    IntegerField,
    OuterRef,
    Q,
    Subquery,
)
from django.http import Http404
from django.urls import reverse
from django.utils import timezone
from django.utils.text import format_lazy
from django.utils.translation import gettext, gettext_lazy

from compliance.models import (
    ASSESSMENT_EXECUTOR_STATES,
    CLOSED_ACTION_STATUSES,
    CLOSED_ASSESSMENT_STATES,
    AssessmentState,
    CampaignStatus,
    ExternalAuditDiligenceStatus,
    FindingAction,
    ProgramStatus,
)
from compliance.permissions import can_review_program
from compliance.permissions import (
    scoped_assessments as scoped_compliance_assessments,
)
from compliance.permissions import (
    scoped_external_audit_diligences as scoped_compliance_diligences,
)
from compliance.permissions import (
    scoped_findings as scoped_compliance_findings,
)
from core.holders import held_by_q, holds, unassigned
from core.localization import localized_choice_label, localized_date, localized_money, localized_number
from core.models import CapabilityCode, OrganizationUnit, RoleAssignment
from core.permissions import (
    GOVERNANCE_READ_CAPABILITIES,
    CapabilityGrants,
    has_action_capability,
    unit_tree_scope,
)
from core.unit_scope import available_management_units, resolve_unit_scope, unit_scope_query
from governance.models import (
    ChangeAssessment,
    ChangeStatus,
    ContinuityExercise,
    ContinuityPlan,
    ContinuityPlanStatus,
    Contract,
    ContractAssignment,
    ContractAssignmentRole,
    ContractObligation,
    ContractPerformanceReview,
    ContractStatus,
    DecisionStatus,
    EvaluationState,
    ExerciseOutcome,
    FinancialEntry,
    FinancialForecast,
    GovernanceDecision,
    GovernanceRisk,
    GovernanceSettings,
    GuidingDocumentRevision,
    GuidingDocumentRevisionState,
    ICTPlanRevision,
    ICTPlanRevisionState,
    ICTStrategicObjective,
    IndicatorMeasurement,
    ITProcess,
    Lifecycle,
    MeasurementResult,
    MeasurementState,
    MonitoringKind,
    ObjectiveStatus,
    ObligationStatus,
    PerformanceIndicator,
    PlanningDecision,
    PlanningDecisionOutcome,
    PlanningDemand,
    PlanningFoundationRevision,
    PlanningFoundationState,
    PlanningGate,
    PlanningImprovement,
    PlanningMonitoringPeriod,
    PlanningMonitoringState,
    PlanningNeed,
    PlanningNeedState,
    PublicationState,
    RenewalState,
    RiskStatus,
    SupplierEvaluation,
)
from governance.services.acquisition_execution import acceptance_title, receipts_to_accept
from governance.services.attention import (
    ATTENTION_HORIZON_DAYS,
    PERSONAL_TASK_DOMAINS,
    PERSONAL_TASK_GROUP_LABELS,
    PERSONAL_TASK_GROUPS,
    _dashboard_findings,
    _DashboardAccess,
    _finding_priority_details,
    _high_risk_level,
    _present_priorities,
    _priority_item,
    _priority_sort,
    _resolve_unit,
    _risk_policy_thresholds,
    _scoped,
    _scoped_guiding_documents,
    _with_contract_renewal_state,
    _with_indicator_result,
)
from governance.services.objectives import objective_catalog
from governance.services.publication import publication_unit_ids, publications_for_units

PERSONAL_TASK_DOMAIN_LABELS = dict(PERSONAL_TASK_DOMAINS)
# Who holds a planning coordination task: the recorder deliberates; only the cycle owner executes
# ("cycle_owner" is a label that keeps the task off the closed planning pool, not a reassignable field).
COORDINATION_FIELDS = {"review": "decision_recorder", "execute": "cycle_owner", "follow": ""}
# An open monitoring period becomes a task this many days before it ends.
MONITORING_TASK_LEAD_DAYS = 15


def _dashboard_objectives(user, selected_unit=None) -> list[ICTStrategicObjective]:
    # Expired objectives remain pending: an overdue objective
    # requires attention until formally achieved or cancelled.
    objectives = [item for item in objective_catalog(user) if item.definition_state in {"CURRENT", "ENDED"}]
    if selected_unit is not None:
        objectives = [item for item in objectives if resolve_unit_scope(selected_unit).contains(item.unit_id)]
    return objectives


def _deduplicated_priorities(items: list[dict], *, limit: int | None) -> list[dict]:
    selected = []
    keys = set()
    for item in sorted(items, key=_priority_sort):
        if item["_key"] in keys:
            continue
        selected.append(item)
        keys.add(item["_key"])
        if limit is not None and len(selected) == limit:
            break
    return selected


def _deliberation_due(item, cycle, started_at=None):
    started_at = started_at or item.submitted_at
    return (
        timezone.localdate(started_at) + timedelta(days=cycle.deliberation_due_days) if started_at else None
    )


def _person(user) -> str:
    return (user.get_full_name() or user.get_username()) if user else ""


def _responsibility_item(*, source, assignment_field: str, next_step: str = "", **values) -> dict:
    return {
        **_priority_item(**values),
        "_source_model": source._meta.label_lower,
        "_source_object_id": str(source.pk),
        "_assignment_field": assignment_field,
        # Held by a role in a unit (a holder and no single person answering): its holders share one task.
        "_role_held": bool(
            assignment_field
            and getattr(source, f"{assignment_field}_holder_id", None)
            and getattr(source, f"{assignment_field}_id", None) is None
        ),
        # A source without a description of its own is described by its next step, never by a
        # bare status (GRC-15): only workflow steps pass one.
        "_source_description": getattr(source, "description", next_step) or "",
    }


COMMITMENT_ROLE_ORDER = [
    ContractAssignmentRole.MANAGER,
    ContractAssignmentRole.INSPECTOR,
    ContractAssignmentRole.ADMINISTRATIVE_INSPECTOR,
    ContractAssignmentRole.REQUESTER_INSPECTOR,
    ContractAssignmentRole.SECTORAL_INSPECTOR,
    ContractAssignmentRole.SUBSTITUTE_INSPECTOR,
]


def commitment_owner_id(contract, designated, can_record):
    """The designated person who reinforces the contract's commitment: its manager first, then a reviewer,
    among those who record inspection (a commitment record) in the contract's unit. ``designated`` holds the
    contract's current assignments of active users; ``can_record(user, unit_id)`` answers the capability."""
    designated = sorted(designated, key=lambda row: (COMMITMENT_ROLE_ORDER.index(row.role), row.name, row.pk))
    # Inspection, not budget alone: the task lives in the contracts domain, which inspection reads.
    return next((row.user_id for row in designated if can_record(row.user, str(contract.unit_id))), None)


def _personal_task_candidates(
    user,
    *,
    today: date,
    horizon: date,
    records: dict[str, list],
    compliance_access: bool,
) -> list[dict]:
    candidates = []
    for item in records.get("objectives", []):
        if item.owner_id != user.pk or not (
            item.status == ObjectiveStatus.AT_RISK or item.target_date < today
        ):
            continue
        candidates.append(
            _responsibility_item(
                source=item,
                assignment_field="owner",
                identity=item.pk,
                domain="estrategia",
                title=f"{item.code} · {item.title}",
                unit=item.unit,
                state=gettext_lazy("Deadline passed") if item.is_overdue else item.get_status_display(),
                url=reverse("management:objective-detail", args=[item.pk]),
                urgency=0 if item.is_overdue else 1,
                due_date=item.target_date,
                assignees=[user.pk],
            )
        )
    for item in records.get("decisions", []):
        if item.owner_id != user.pk or item.status in {
            DecisionStatus.IMPLEMENTED,
            DecisionStatus.CANCELLED,
        }:
            continue
        candidates.append(
            _responsibility_item(
                source=item,
                assignment_field="owner",
                identity=item.pk,
                domain="decisoes",
                title=f"{item.reference} · {item.title}",
                unit=item.unit,
                state=gettext_lazy("Deadline passed") if item.is_overdue else item.get_status_display(),
                url=reverse("management:decision-detail", args=[item.pk]),
                urgency=0 if item.is_overdue else 2,
                due_date=item.due_date,
                assignees=[user.pk],
            )
        )
    _, high_threshold, critical_threshold = _risk_policy_thresholds()
    for item in records.get("risks", []):
        if not holds(user, item, "owner") or (
            item.residual_score < high_threshold and not item.review_overdue
        ):
            continue
        candidates.append(
            _responsibility_item(
                source=item,
                assignment_field="owner",
                identity=item.pk,
                domain="riscos",
                title=f"{item.code} · {item.title}",
                unit=item.unit,
                state=gettext_lazy("Review overdue")
                if item.review_overdue
                else format_lazy(
                    gettext_lazy("Risk: {value0}"),
                    value0=_high_risk_level(item.residual_score, critical_threshold),
                ),
                url=reverse("management:risk-detail", args=[item.pk]),
                urgency=0 if item.review_overdue else 1,
                due_date=item.next_review,
                assignees=[user.pk],
            )
        )
    for item in records.get("indicators", []):
        if item.owner_id != user.pk:
            continue
        if item._dashboard_result == "NO_DATA":
            state = gettext_lazy("No measurement approved")
            urgency = 2
        elif item._dashboard_result in {MeasurementResult.WARNING, MeasurementResult.MISSED}:
            state = MeasurementResult(item._dashboard_result).label
            urgency = 0 if item._dashboard_result == MeasurementResult.MISSED else 1
        else:
            continue
        candidates.append(
            _responsibility_item(
                source=item,
                assignment_field="owner",
                identity=item.pk,
                domain="indicadores",
                title=f"{item.code} · {item.name}",
                unit=item.unit,
                state=state,
                url=reverse("management:indicator-detail", args=[item.pk]),
                urgency=urgency,
                due_date=item._dashboard_period_end,
                assignees=[user.pk],
            )
        )
    for item in records.get("contracts", []):
        if item._dashboard_renewal_state not in {
            RenewalState.START,
            RenewalState.URGENT,
            RenewalState.EXPIRED,
            RenewalState.NO_DATE,
        }:
            continue
        renewal_state = item._dashboard_renewal_state
        candidates.append(
            _responsibility_item(
                source=item,
                assignment_field="",
                identity=item.pk,
                domain="contratos",
                title=format_lazy(gettext_lazy("Contract {value0}"), value0=f"{item.display_number}"),
                unit=item.unit,
                state=RenewalState(renewal_state).label,
                url=reverse("management:contract-detail", args=[item.pk]),
                urgency=0
                if renewal_state == RenewalState.EXPIRED
                else 1
                if renewal_state == RenewalState.URGENT
                else 2,
                due_date=item.current_end_date,
                assignees=[user.pk],
            )
        )
    for item in records.get("monitoring_due", []):
        candidates.append(
            _responsibility_item(
                source=item,
                assignment_field="",
                identity=f"{item.pk}:monitoring",
                domain="contratos",
                title=format_lazy(gettext_lazy("Contract {value0}"), value0=f"{item.display_number}"),
                unit=item.unit,
                state=gettext_lazy("Execution monitoring due"),
                url=reverse("management:contract-review-create", args=[item.pk]),
                urgency=1,
                due_date=item._monitoring_due,
                assignees=[user.pk],
            )
        )
    for item, expected, committed, uncovered_from in records.get("commitment_gaps", []):
        candidates.append(
            _responsibility_item(
                source=item,
                # Assigned to commitment_owner_id: an empty field would make it a closed contract pool task.
                assignment_field="assignments",
                next_step=gettext_lazy("Reinforce the commitment"),
                identity=f"{item.pk}:commitment",
                domain="contratos",
                title=format_lazy(
                    gettext_lazy("Reinforce the commitment · {value0}"), value0=f"{item.display_number}"
                ),
                unit=item.unit,
                state=format_lazy(
                    gettext_lazy("Commitment {value0} below the {value1} expected this year"),
                    value0=localized_money(committed),
                    value1=localized_money(expected),
                ),
                url=reverse("management:contract-detail", args=[item.pk]),
                urgency=1,
                due_date=uncovered_from,
                assignees=[user.pk],
            )
        )
    for receipt in records.get("receipts_to_accept", []):
        item = receipt.item
        candidates.append(
            _responsibility_item(
                source=item,
                # The contract's designated managers hold it: an empty field would make it a closed pool task.
                assignment_field="assignments",
                identity=f"{receipt.pk}:accept",
                domain="contratos",
                title=acceptance_title(item),
                unit=item.contract.unit,
                state=format_lazy(
                    gettext_lazy("Received {value0} × {value1} on {value2}"),
                    value0=localized_number(receipt.quantity),
                    value1=receipt.unit,
                    value2=localized_date(receipt.effective_on),
                ),
                url=reverse("management:acquisition-execution-command", args=[item.pk, "acceptances"])
                + f"?receipt={receipt.pk}",
                urgency=2,
                assignees=[user.pk],
            )
        )
    for item in records.get("obligations", []):
        if item.owner_id != user.pk or item.status != ObligationStatus.PENDING:
            continue
        candidates.append(
            _responsibility_item(
                source=item,
                assignment_field="owner",
                identity=item.pk,
                domain="obrigacoes",
                title=item.title,
                unit=item.contract.unit,
                state=gettext_lazy("Deadline passed") if item.is_overdue else item.get_status_display(),
                url=reverse("management:contract-detail", args=[item.contract_id]),
                urgency=0 if item.is_overdue else 2,
                due_date=item.due_date,
                assignees=[user.pk],
            )
        )
    for item in records.get("processes", []):
        if (
            not holds(user, item, "owner")
            or item.lifecycle == Lifecycle.RETIRED
            or (not item.review_overdue and item.next_review > horizon)
        ):
            continue
        candidates.append(
            _responsibility_item(
                source=item,
                assignment_field="owner",
                identity=item.pk,
                domain="processos",
                title=f"{item.code} · {item.name}",
                unit=item.unit,
                state=gettext_lazy("Review overdue")
                if item.review_overdue
                else gettext_lazy("Next revision"),
                url=reverse("management:process-detail", args=[item.pk]),
                urgency=0 if item.review_overdue else 2,
                due_date=item.next_review,
                assignees=[user.pk],
            )
        )
    for item in records.get("plans", []):
        if item.owner_id != user.pk or (
            not item.review_overdue
            and item.status != ContinuityPlanStatus.REVIEW_REQUIRED
            and item.next_review > horizon
        ):
            continue
        candidates.append(
            _responsibility_item(
                source=item,
                assignment_field="owner",
                identity=item.pk,
                domain="continuidade",
                title=f"{item.code} · {item.title}",
                unit=item.unit,
                state=gettext_lazy("Review overdue") if item.review_overdue else item.get_status_display(),
                url=reverse("management:continuity-detail", args=[item.pk]),
                urgency=0
                if item.review_overdue
                else 1
                if item.status == ContinuityPlanStatus.REVIEW_REQUIRED
                else 2,
                due_date=item.next_review,
                assignees=[user.pk],
            )
        )
    for item in records.get("guiding_documents", []):
        revision = item.current_revision
        if (
            item.owner_id != user.pk
            or not revision
            or not (revision.review_due or revision.effective_status == "EXPIRED")
        ):
            continue
        candidates.append(
            _responsibility_item(
                source=item,
                assignment_field="owner",
                identity=item.pk,
                domain="documentos-direcionadores",
                title=f"{item.code} · {revision.title}",
                unit=item.unit,
                state=gettext_lazy("Validity expired")
                if revision.effective_status == "EXPIRED"
                else gettext_lazy("Review overdue"),
                url=reverse("management:guiding-document-detail", args=[item.pk]),
                urgency=0,
                due_date=revision.effective_to
                if revision.effective_status == "EXPIRED"
                else revision.next_review,
                assignees=[user.pk],
            )
        )
    for item in records.get("changes", []):
        if item.owner_id != user.pk or item.status not in {
            ChangeStatus.DRAFT,
            ChangeStatus.RETURNED,
            ChangeStatus.ASSESSED,
            ChangeStatus.APPROVED,
        }:
            continue
        candidates.append(
            _responsibility_item(
                source=item,
                assignment_field="owner",
                identity=item.pk,
                domain="mudancas",
                title=f"{item.external_reference} · {item.title}",
                unit=item.unit,
                state=(
                    format_lazy(gettext_lazy("Waiting for {value0}"), value0=_person(item.decision_reviewer))
                    if item.status == ChangeStatus.ASSESSED
                    else item.get_status_display()
                ),
                url=reverse("management:change-detail", args=[item.pk]),
                urgency=0 if item.status == ChangeStatus.RETURNED else 2,
                due_date=timezone.localdate(item.planned_start),
                assignees=[user.pk],
                group="follow" if item.status == ChangeStatus.ASSESSED else "execute",
            )
        )
    for item in records.get("evaluations", []):
        if (
            (item.action_responsible_id or item.evaluator_id) != user.pk
            or not item.action_plan
            or not item.action_due
            or item.action_due > horizon
        ):
            continue
        candidates.append(
            _responsibility_item(
                source=item,
                assignment_field="action_responsible" if item.action_responsible_id else "evaluator",
                identity=item.pk,
                domain="fornecedores",
                title=format_lazy(gettext_lazy("Action plan · {value0}"), value0=item.task_label),
                unit=item.unit,
                state=gettext_lazy("Deadline passed")
                if item.action_due < today
                else gettext_lazy("Next deadline"),
                url=reverse("management:supplier-evaluation-detail", args=[item.pk]),
                urgency=0 if item.action_due < today else 2,
                due_date=item.action_due,
                assignees=[user.pk],
            )
        )
    if compliance_access:
        for item in records.get("diligences", []):
            # Under review the second line holds the decision task; a return reopens this one.
            if not holds(user, item, "owner") or item.status not in {
                ExternalAuditDiligenceStatus.RECEIVED,
                ExternalAuditDiligenceStatus.IN_PROGRESS,
            }:
                continue
            candidates.append(
                _responsibility_item(
                    source=item,
                    assignment_field="owner",
                    identity=item.pk,
                    domain="conformidade",
                    title=format_lazy(
                        gettext_lazy("Audit request · {value0} — {value1}"),
                        value0=f"{item.reference}",
                        value1=f"{item.title}",
                    ),
                    unit=item.engagement.program.unit,
                    state=gettext_lazy("Deadline passed") if item.overdue else item.get_status_display(),
                    url=reverse("compliance:external-audit-diligence-detail", args=[item.pk]),
                    urgency=0 if item.overdue else 1 if item.response_due_date <= horizon else 2,
                    due_date=item.response_due_date,
                    assignees=[user.pk],
                    kind="followup",
                    type_label=gettext_lazy("External audit request"),
                )
            )
        for item in records.get("actions", []):
            if not holds(user, item, "owner") or item.status in CLOSED_ACTION_STATUSES:
                continue
            candidates.append(
                _responsibility_item(
                    source=item,
                    assignment_field="owner",
                    identity=item.pk,
                    domain="conformidade",
                    title=format_lazy(gettext_lazy("Action · {value0}"), value0=f"{item.title}"),
                    unit=item.finding.program.unit,
                    state=gettext_lazy("Deadline passed") if item.overdue else item.get_status_display(),
                    url=reverse("compliance:finding-detail", args=[item.finding_id]),
                    urgency=0 if item.overdue else 1 if item.due_date <= horizon else 2,
                    due_date=item.due_date,
                    assignees=[user.pk],
                    kind="followup",
                    type_label=(
                        gettext_lazy("Internal action")
                        if item.finding.assessment_id
                        else gettext_lazy("External action")
                    ),
                )
            )
        for item in records.get("assessments", []):
            # Executor and reviewer get distinct task identities tied to who is
            # currently holding the assessment, so reassigning one role doesn't
            # drop the other's task (see reconciliation dedup on identity).
            if holds(user, item, "executor") and item.state in ASSESSMENT_EXECUTOR_STATES:
                assignment_field, identity, group = "executor", f"{item.pk}:executor", "execute"
            elif holds(user, item, "reviewer"):
                assignment_field, identity, group = "reviewer", f"{item.pk}:reviewer", "review"
            else:
                # No designated reviewer: a pool task for anyone with review capability.
                assignment_field, identity, group = "", f"{item.pk}:reviewer", "review"
            candidates.append(
                _responsibility_item(
                    source=item,
                    assignment_field=assignment_field,
                    identity=identity,
                    domain="conformidade",
                    title=format_lazy(
                        gettext_lazy("Assessment · {value0}"), value0=f"{item.program_control.control.code}"
                    ),
                    unit=item.campaign.program.unit,
                    state=gettext_lazy("Deadline passed") if item.overdue else item.get_state_display(),
                    url=reverse("compliance:assessment-detail", args=[item.pk]),
                    urgency=0 if item.overdue else 2,
                    due_date=item.due_date,
                    assignees=[user.pk],
                    group=group,
                )
            )
        for item in records.get("findings", []):
            state, urgency, due_date = _finding_priority_details(item, today=today)
            if not holds(user, item, "owner"):
                continue
            candidates.append(
                _responsibility_item(
                    source=item,
                    assignment_field="owner",
                    identity=item.pk,
                    domain="conformidade",
                    title=format_lazy(gettext_lazy("Finding · {value0}"), value0=item.display_title_lazy),
                    unit=item.program.unit,
                    state=state,
                    url=reverse("compliance:finding-detail", args=[item.pk]),
                    urgency=urgency,
                    due_date=due_date,
                    assignees=[user.pk],
                )
            )
    return candidates


def _workflow_task_candidates(
    user,
    *,
    selected_unit,
    unit_ids: set[str] | None,
    period_owner_cache=None,
) -> list[dict]:
    candidates: list[dict] = []

    def append(
        *,
        source,
        assignment_field,
        identity,
        domain,
        title,
        unit,
        state,
        url,
        group,
        urgency=2,
        due_date=None,
        raw_identity=False,
    ):
        candidates.append(
            _responsibility_item(
                source=source,
                assignment_field=assignment_field,
                identity=identity if raw_identity else f"workflow:{identity}",
                domain=domain,
                title=title,
                unit=unit,
                state=state,
                next_step=state,
                url=url,
                urgency=urgency,
                due_date=due_date,
                assignees=[user.pk],
                group=group,
            )
        )

    measurements = _scoped(
        IndicatorMeasurement.objects.filter(
            Q(reviewer=user, state=MeasurementState.REVIEW)
            | Q(
                measured_by=user,
                state__in=[MeasurementState.DRAFT, MeasurementState.RETURNED],
            )
            | Q(submitted_by=user, state=MeasurementState.REVIEW)
        )
        .filter(source_monitoring_period__isnull=True)
        .select_related("indicator__unit", "reviewer", "submitted_by", "measured_by"),
        selected_unit,
        unit_ids,
        field="indicator__unit_id",
    )
    for item in measurements:
        if item.state == MeasurementState.REVIEW and item.reviewer_id == user.pk:
            group, state, urgency = "review", gettext_lazy("Review and decide"), 1
        elif item.state == MeasurementState.REVIEW:
            group, state, urgency = (
                "follow",
                format_lazy(gettext_lazy("Waiting for {value0}"), value0=_person(item.reviewer)),
                2,
            )
        else:
            group = "execute"
            state = (
                gettext_lazy("Fix and resend")
                if item.state == MeasurementState.RETURNED
                else gettext_lazy("Complete and send")
            )
            urgency = 0 if item.state == MeasurementState.RETURNED else 2
        append(
            source=item,
            assignment_field="reviewer" if group == "review" else "measured_by",
            identity=f"measurement:{item.pk}",
            domain="indicadores",
            title=format_lazy(
                gettext_lazy("Measurement · {value0} · {value1}"),
                value0=f"{item.indicator.code}",
                value1=localized_date(item.period_end),
            ),
            unit=item.indicator.unit,
            state=state,
            url=reverse("management:indicator-detail", args=[item.indicator_id]),
            group=group,
            urgency=urgency,
        )

    reviews = _scoped(
        ContractPerformanceReview.objects.filter(
            Q(reviewer=user, state=MeasurementState.REVIEW)
            | Q(
                prepared_by=user,
                state__in=[MeasurementState.DRAFT, MeasurementState.RETURNED],
            )
            | Q(submitted_by=user, state=MeasurementState.REVIEW)
        ).select_related("contract__unit", "reviewer", "submitted_by", "prepared_by"),
        selected_unit,
        unit_ids,
        field="contract__unit_id",
    )
    for item in reviews:
        if item.state == MeasurementState.REVIEW and item.reviewer_id == user.pk:
            group, state, urgency = "review", gettext_lazy("Review monitoring record"), 1
        elif item.state == MeasurementState.REVIEW:
            group, state, urgency = (
                "follow",
                format_lazy(gettext_lazy("Waiting for {value0}"), value0=_person(item.reviewer)),
                2,
            )
        else:
            group = "execute"
            state = (
                gettext_lazy("Fix and resend")
                if item.state == MeasurementState.RETURNED
                else gettext_lazy("Complete and send")
            )
            urgency = 0 if item.state == MeasurementState.RETURNED else 2
        append(
            source=item,
            assignment_field="reviewer" if group == "review" else "prepared_by",
            identity=f"contract-review:{item.pk}",
            domain="contratos",
            title=format_lazy(
                gettext_lazy("Monitoring record · {value0} · {value1}"),
                value0=f"{item.contract.display_number}",
                value1=item.period_text,
            ),
            unit=item.contract.unit,
            state=state,
            url=reverse("management:contract-detail", args=[item.contract_id]),
            group=group,
            urgency=urgency,
        )

    visible_instruments = _scoped_guiding_documents(user, selected_unit, _DashboardAccess(user)).values("pk")
    revisions = (
        GuidingDocumentRevision.objects.filter(document_id__in=visible_instruments)
        .filter(
            Q(reviewer=user, state=GuidingDocumentRevisionState.REVIEW)
            | Q(
                Q(created_by=user) | Q(submitted_by=user),
                state__in=[
                    GuidingDocumentRevisionState.DRAFT,
                    GuidingDocumentRevisionState.RETURNED,
                ],
            )
            | Q(submitted_by=user, state=GuidingDocumentRevisionState.REVIEW)
        )
        .select_related("document__unit", "reviewer", "submitted_by", "created_by")
    )
    for item in revisions:
        if item.state == GuidingDocumentRevisionState.REVIEW and item.reviewer_id == user.pk:
            group, state, urgency = "review", gettext_lazy("Review and decide"), 1
        elif item.state == GuidingDocumentRevisionState.REVIEW:
            group, state, urgency = (
                "follow",
                format_lazy(gettext_lazy("Waiting for {value0}"), value0=_person(item.reviewer)),
                2,
            )
        else:
            group = "execute"
            state = (
                gettext_lazy("Fix and resend")
                if item.state == GuidingDocumentRevisionState.RETURNED
                else gettext_lazy("Complete and send")
            )
            urgency = 0 if item.state == GuidingDocumentRevisionState.RETURNED else 2
        append(
            source=item,
            assignment_field="reviewer" if group == "review" else "",
            identity=f"guiding-document:{item.pk}",
            domain="documentos-direcionadores",
            # The reviewer's task says what to do (R4-PLAN-06).
            title=format_lazy(
                gettext_lazy("Review guiding document: {value0} · revision {value1}")
                if group == "review"
                else gettext_lazy("{value0} · revision {value1}"),
                value0=f"{item.document.code}",
                value1=f"{item.revision}",
            ),
            unit=item.document.unit,
            state=state,
            url=reverse("management:guiding-document-detail", args=[item.document_id]),
            group=group,
            urgency=urgency,
        )

    changes = _scoped(
        ChangeAssessment.objects.filter(
            Q(decision_reviewer=user, status=ChangeStatus.ASSESSED)
            | Q(
                Q(requester=user) | Q(owner=user) | Q(assessed_by=user),
                status__in=[
                    ChangeStatus.DRAFT,
                    ChangeStatus.RETURNED,
                    ChangeStatus.ASSESSED,
                ],
            )
        ).select_related("unit", "decision_reviewer", "assessed_by"),
        selected_unit,
        unit_ids,
    ).distinct()
    for item in changes:
        if item.status == ChangeStatus.ASSESSED and item.decision_reviewer_id == user.pk:
            group, state, urgency = "review", gettext_lazy("Decide change"), 1
        elif item.status == ChangeStatus.ASSESSED:
            group, state, urgency = (
                "follow",
                format_lazy(gettext_lazy("Waiting for {value0}"), value0=_person(item.decision_reviewer)),
                2,
            )
        else:
            group = "execute"
            state = (
                gettext_lazy("Fix and resend")
                if item.status == ChangeStatus.RETURNED
                else gettext_lazy("Assess impact and submit")
            )
            urgency = 0 if item.status == ChangeStatus.RETURNED else 2
        append(
            source=item,
            assignment_field="decision_reviewer" if group == "review" else "owner",
            identity=item.pk,
            domain="mudancas",
            title=f"{item.external_reference} · {item.title}",
            unit=item.unit,
            state=state,
            url=reverse("management:change-detail", args=[item.pk]),
            group=group,
            urgency=urgency,
            due_date=timezone.localdate(item.planned_start),
            raw_identity=True,
        )

    plans = _scoped(
        ContinuityPlan.objects.filter(
            Q(reviewer=user, status=ContinuityPlanStatus.REVIEW)
            | Q(
                Q(owner=user) | Q(submitted_by=user),
                status__in=[
                    ContinuityPlanStatus.DRAFT,
                    ContinuityPlanStatus.RETURNED,
                ],
            )
            | Q(submitted_by=user, status=ContinuityPlanStatus.REVIEW)
        ).select_related("unit", "reviewer", "submitted_by", "owner"),
        selected_unit,
        unit_ids,
    )
    for item in plans:
        if item.status == ContinuityPlanStatus.REVIEW and item.reviewer_id == user.pk:
            group, state, urgency = "review", gettext_lazy("Review plan"), 1
        elif item.status == ContinuityPlanStatus.REVIEW:
            group, state, urgency = (
                "follow",
                format_lazy(gettext_lazy("Waiting for {value0}"), value0=_person(item.reviewer)),
                2,
            )
        else:
            group = "execute"
            state = (
                gettext_lazy("Fix and resend")
                if item.status == ContinuityPlanStatus.RETURNED
                else gettext_lazy("Complete and send")
            )
            urgency = 0 if item.status == ContinuityPlanStatus.RETURNED else 2
        append(
            source=item,
            assignment_field="reviewer" if group == "review" else "owner",
            identity=f"continuity:{item.pk}",
            domain="continuidade",
            title=f"{item.code} · {item.title}",
            unit=item.unit,
            state=state,
            url=reverse("management:continuity-detail", args=[item.pk]),
            group=group,
            urgency=urgency,
        )

    # A planned exercise waits on its lead until it is completed or cancelled.
    exercises = _scoped(
        ContinuityExercise.objects.filter(led_by=user, outcome=ExerciseOutcome.PLANNED).select_related(
            "plan__unit"
        ),
        selected_unit,
        unit_ids,
        field="plan__unit_id",
    )
    for item in exercises:
        append(
            source=item,
            assignment_field="led_by",
            identity=f"continuity-exercise:{item.pk}",
            domain="continuidade",
            title=format_lazy(
                "{} · {}",
                item.plan.code,
                format_lazy(gettext_lazy("Exercise {value0}"), value0=localized_date(item.scheduled_for)),
            ),
            unit=item.plan.unit,
            state=gettext_lazy("Complete exercise"),
            url=reverse("management:continuity-exercise-complete", args=[item.pk]),
            group="execute",
            urgency=0 if item.scheduled_for < timezone.localdate() else 2,
            due_date=item.scheduled_for,
        )

    evaluations = _scoped(
        SupplierEvaluation.objects.filter(
            Q(reviewer=user, state=EvaluationState.REVIEW)
            | Q(
                evaluator=user,
                state__in=[EvaluationState.DRAFT, EvaluationState.RETURNED],
            )
            | Q(submitted_by=user, state=EvaluationState.REVIEW)
        ).select_related("unit", "supplier", "contract", "reviewer", "submitted_by", "evaluator"),
        selected_unit,
        unit_ids,
    )
    for item in evaluations:
        if item.state == EvaluationState.REVIEW and item.reviewer_id == user.pk:
            group, state, urgency = "review", gettext_lazy("Review evaluation"), 1
        elif item.state == EvaluationState.REVIEW:
            group, state, urgency = (
                "follow",
                format_lazy(gettext_lazy("Waiting for {value0}"), value0=_person(item.reviewer)),
                2,
            )
        else:
            group = "execute"
            state = (
                gettext_lazy("Fix and resend")
                if item.state == EvaluationState.RETURNED
                else gettext_lazy("Complete and send")
            )
            urgency = 0 if item.state == EvaluationState.RETURNED else 2
        append(
            source=item,
            assignment_field="reviewer" if group == "review" else "evaluator",
            identity=f"supplier-evaluation:{item.pk}",
            domain="fornecedores",
            title=format_lazy(gettext_lazy("Evaluation · {value0}"), value0=item.task_label),
            unit=item.unit,
            state=state,
            url=reverse("management:supplier-evaluation-detail", args=[item.pk]),
            group=group,
            urgency=urgency,
        )

    foundations = (
        PlanningFoundationRevision.objects.filter(
            Q(cycle__owner=user)
            | Q(cycle__team_memberships__user=user, cycle__team_memberships__active=True)
            | Q(submitted_by=user)
            | Q(decision_recorder=user)
        )
        .select_related("cycle", "submitted_by", "decision_recorder")
        .distinct()
    )
    plan_revisions = (
        ICTPlanRevision.objects.filter(
            Q(plan__cycle__owner=user)
            | Q(plan__cycle__team_memberships__user=user, plan__cycle__team_memberships__active=True)
            | Q(submitted_by=user)
            | Q(decision_recorder=user)
        )
        .select_related("plan__cycle", "submitted_by", "decision_recorder")
        .distinct()
    )
    periods = (
        PlanningMonitoringPeriod.objects.filter(
            Q(plan_revision__plan__cycle__owner=user)
            | Q(
                plan_revision__plan__cycle__team_memberships__user=user,
                plan_revision__plan__cycle__team_memberships__active=True,
            )
            | Q(submitted_by=user)
            | Q(decision_recorder=user)
        )
        .select_related("plan_revision__plan__cycle", "submitted_by", "decision_recorder")
        .distinct()
    )
    needs = PlanningNeed.objects.filter(requester=user).select_related("campaign__foundation__cycle", "unit")
    if selected_unit is not None:
        foundations = foundations.filter(
            Q(cycle__scope="INSTITUTIONAL")
            | Q(**{"cycle__covered_units__in": resolve_unit_scope(selected_unit).unit_ids})
        )
        plan_revisions = plan_revisions.filter(
            Q(plan__cycle__scope="INSTITUTIONAL")
            | Q(**{"plan__cycle__covered_units__in": resolve_unit_scope(selected_unit).unit_ids})
        )
        periods = periods.filter(
            Q(plan_revision__plan__cycle__scope="INSTITUTIONAL")
            | Q(
                **{
                    "plan_revision__plan__cycle__covered_units__in": resolve_unit_scope(
                        selected_unit
                    ).unit_ids
                }
            )
        )
        needs = needs.filter(unit_scope_query(selected_unit, "unit"))
    foundations = foundations.exclude(state=PlanningFoundationState.READY)
    for item in foundations:
        deliberation = item.state in {
            PlanningFoundationState.PREPARATION_REVIEW,
            PlanningFoundationState.INVENTORY_REVIEW,
        }
        if deliberation:
            if item.decision_recorder_id == user.pk:
                group, state, urgency = "review", gettext_lazy("Register deliberation"), 1
            else:
                group, state, urgency = (
                    "follow",
                    format_lazy(gettext_lazy("Waiting for {value0}"), value0=_person(item.decision_recorder)),
                    2,
                )
        elif item.cycle.owner_id == user.pk:
            group, state, urgency = "execute", localized_choice_label(item, "state"), 1
        else:
            continue
        preparation = item.state.startswith("PREPARATION")
        append(
            source=item,
            assignment_field=COORDINATION_FIELDS[group],
            identity=f"planning-foundation:{item.pk}",
            domain="planejamento",
            # The coordinator's and the recorder's tasks say what to do (R4-PLAN-06); a follower's, which
            # deliberation the base is heading to.
            # The revision of the base tells apart the rounds of one cycle, as for plan drafts (R6-PLAN-08).
            title=format_lazy(
                {
                    ("execute", True): gettext_lazy(
                        "Complete and submit the work plan: {value0} · revision {value1}"
                    ),
                    ("execute", False): gettext_lazy(
                        "Complete and submit the needs inventory: {value0} · revision {value1}"
                    ),
                    ("review", True): gettext_lazy(
                        "Deliberate on the work plan: {value0} · revision {value1}"
                    ),
                    ("review", False): gettext_lazy(
                        "Deliberate on the inventory of needs: {value0} · revision {value1}"
                    ),
                }[group, preparation],
                value0=item.cycle.code,
                value1=f"{item.revision}",
            )
            if group != "follow"
            else format_lazy(
                "{} · {}",
                item.cycle.code,
                PlanningGate.WORK_PLAN.label if preparation else PlanningGate.NEEDS_INVENTORY.label,
            ),
            unit=selected_unit,
            state=state,
            url=f"{reverse('management:planning-cycle-detail', args=[item.cycle_id])}?tab={'needs' if item.state in {PlanningFoundationState.DIAGNOSIS_DRAFT, PlanningFoundationState.INVENTORY_REVIEW, PlanningFoundationState.INVENTORY_RETURNED} else 'preparation'}&foundation={item.pk}",
            group=group,
            urgency=urgency,
            due_date=_deliberation_due(item, item.cycle) if deliberation else None,
        )
    plan_revisions = plan_revisions.filter(
        state__in=[
            ICTPlanRevisionState.DRAFT,
            ICTPlanRevisionState.RETURNED,
            ICTPlanRevisionState.APPRAISAL,
            ICTPlanRevisionState.REVIEW,
        ]
    )
    # The final draft stage starts when the committee appraisal is recorded.
    plan_revisions = plan_revisions.annotate(
        _appraised_at=Subquery(
            PlanningDecision.objects.filter(
                plan_revision=OuterRef("pk"),
                gate=PlanningGate.COMMITTEE_APPRAISAL,
                outcome=PlanningDecisionOutcome.APPROVED,
            )
            .order_by("-created_at")
            .values("created_at")[:1]
        )
    )
    for item in plan_revisions:
        if item.state in {ICTPlanRevisionState.APPRAISAL, ICTPlanRevisionState.REVIEW}:
            if item.decision_recorder_id == user.pk:
                group, state, urgency = "review", gettext_lazy("Register draft deliberation"), 1
            else:
                group, state, urgency = (
                    "follow",
                    format_lazy(gettext_lazy("Waiting for {value0}"), value0=_person(item.decision_recorder)),
                    2,
                )
        elif item.plan.cycle.owner_id == user.pk:
            group, urgency = "execute", 1
            state = (
                gettext_lazy("Address the reason for the return, then submit the draft again.")
                if item.state == ICTPlanRevisionState.RETURNED
                else gettext_lazy("Complete the content, resolve the pending items and submit the draft.")
            )
        else:
            continue
        append(
            source=item,
            assignment_field=COORDINATION_FIELDS[group],
            identity=f"planning-revision:{item.pk}",
            domain="planejamento",
            title=format_lazy(
                # The revision tells apart the drafts deliberated in turn (R5-PLAN-05).
                gettext_lazy("Appraise the plan draft: {value0} · revision {value1}")
                if item.state == ICTPlanRevisionState.APPRAISAL
                else gettext_lazy("Deliberate on the final draft: {value0} · revision {value1}"),
                value0=item.plan.code,
                value1=f"{item.revision}",
            )
            if group == "review"
            else format_lazy(
                "{} · {}",
                item.plan.code,
                PlanningGate.COMMITTEE_APPRAISAL.label
                if item.state == ICTPlanRevisionState.APPRAISAL
                else PlanningGate.FINAL_DRAFT.label,
            )
            if group == "follow"
            else format_lazy(
                gettext_lazy("Fix and resubmit the returned draft: {value0} · revision {value1}")
                if item.state == ICTPlanRevisionState.RETURNED
                else gettext_lazy("Prepare and submit the draft: {value0} · revision {value1}"),
                value0=f"{item.plan.code}",
                value1=f"{item.revision}",
            ),
            unit=selected_unit,
            state=state,
            url=f"{reverse('management:planning-cycle-detail', args=[item.plan.cycle_id])}?tab=plan&section=approvals&revision={item.pk}",
            group=group,
            urgency=urgency,
            due_date=_deliberation_due(
                item,
                item.plan.cycle,
                item._appraised_at if item.state == ICTPlanRevisionState.REVIEW else None,
            )
            if item.state in {ICTPlanRevisionState.APPRAISAL, ICTPlanRevisionState.REVIEW}
            else None,
        )
    periods = periods.filter(
        Q(state__in=[PlanningMonitoringState.REVIEW, PlanningMonitoringState.RETURNED])
        | Q(
            state=PlanningMonitoringState.OPEN,
            period_end__lte=timezone.localdate() + timedelta(days=MONITORING_TASK_LEAD_DAYS),
        )
    )
    for item in periods:
        if item.state == PlanningMonitoringState.REVIEW:
            if item.decision_recorder_id == user.pk:
                group, state, urgency = "review", gettext_lazy("Deliberate follow-up"), 1
            else:
                group, state, urgency = (
                    "follow",
                    format_lazy(gettext_lazy("Waiting for {value0}"), value0=_person(item.decision_recorder)),
                    2,
                )
        elif item.plan_revision.plan.cycle.owner_id == user.pk:
            group, state, urgency = "execute", localized_choice_label(item, "state"), 1
        else:
            continue
        period = f"{item.plan_revision.plan.code} · {item.period_end:%m/%Y}"
        append(
            source=item,
            assignment_field=COORDINATION_FIELDS[group],
            identity=f"planning-period:{item.pk}",
            domain="planejamento",
            title=format_lazy(gettext_lazy("Close and submit the monitoring report: {value0}"), value0=period)
            if group == "execute"
            else format_lazy(gettext_lazy("Deliberate on the monitoring report: {value0}"), value0=period)
            if group == "review"
            else period,
            unit=selected_unit,
            state=state,
            url=reverse("management:planning-monitoring-detail", args=[item.pk]),
            group=group,
            urgency=urgency,
            due_date=item.due_date if item.state == PlanningMonitoringState.OPEN else None,
        )

    # Owners of items still missing their update (objectives, actions, due indicators) get their
    # own reminder near the period's end, apart from the cycle owner's coordination task above.
    from governance.services.planning import owners_with_missing_updates

    owner_periods = (
        PlanningMonitoringPeriod.objects.filter(
            state=PlanningMonitoringState.OPEN,
            period_end__lte=timezone.localdate() + timedelta(days=MONITORING_TASK_LEAD_DAYS),
        )
        .exclude(plan_revision__plan__cycle__owner=user)
        .select_related("plan_revision__plan__cycle")
    )
    if selected_unit is not None:
        owner_periods = owner_periods.filter(
            Q(plan_revision__plan__cycle__scope="INSTITUTIONAL")
            | Q(plan_revision__plan__cycle__covered_units__in=resolve_unit_scope(selected_unit).unit_ids)
        )
    for period in owner_periods.distinct():
        # The expensive calculation depends on the period, not its reader. Share
        # only within this reconciliation pass; authorization remains per person.
        if period_owner_cache is None:
            owners = owners_with_missing_updates(period)
        else:
            if period.pk not in period_owner_cache:
                period_owner_cache[period.pk] = owners_with_missing_updates(period)
            owners = period_owner_cache[period.pk]
        if user.pk not in owners:
            continue
        append(
            source=period,
            assignment_field="owner",
            identity=f"planning-period-owner:{period.pk}:{user.pk}",
            domain="planejamento",
            title=format_lazy(
                gettext_lazy("Update your planning items for period {value0}"),
                value0=f"{period.plan_revision.plan.code} · {period.period_end:%m/%Y}",
            ),
            unit=selected_unit,
            state=gettext_lazy("Update pending."),
            url=f"{reverse('management:planning-monitoring-detail', args=[period.pk])}?mine=1",
            group="execute",
            urgency=2,
            due_date=period.due_date,
        )
    for item in needs.filter(state__in=[PlanningNeedState.DRAFT, PlanningNeedState.RETURNED]):
        if item.state == PlanningNeedState.DRAFT and (
            item.campaign.state != "OPEN" or item.campaign.ends_on < timezone.localdate()
        ):
            continue
        append(
            source=item,
            assignment_field="requester",
            identity=f"planning-need:{item.pk}",
            domain="planejamento",
            title=f"{item.code} · {item.title}",
            unit=item.unit,
            state=item.get_state_display(),
            url=f"{reverse('management:planning-cycle-detail', args=[item.campaign.foundation.cycle_id])}?tab=needs&foundation={item.campaign.foundation_id}#need-{item.pk}",
            group="execute",
            urgency=0 if item.state == PlanningNeedState.RETURNED else 2,
            # Drafts are due when collection ends; a returned need may be resent after that.
            due_date=item.campaign.ends_on if item.state == PlanningNeedState.DRAFT else None,
        )

    demands = PlanningDemand.objects.filter(owner=user, state="VERIFY").select_related("unit")
    if selected_unit is not None:
        demands = demands.filter(unit_scope_query(selected_unit, "unit"))
    for item in demands:
        latest_review = item.result_reviews.first()
        append(
            source=item,
            assignment_field="owner",
            identity=f"planning-demand:{item.pk}",
            domain="planejamento",
            title=item.title,
            unit=item.unit,
            state=item.get_state_display(),
            url=reverse("management:planning-value-detail", args=["needs", item.pk]),
            group="execute",
            urgency=2,
            due_date=latest_review.next_review if latest_review else None,
        )

    # Untriaged demands wait on the planning managers of their unit (planning_assurance.can_triage).
    from governance.services.planning_access import awaiting_triage, visible_demands

    @cache
    def can_triage(unit_id):
        return has_action_capability(user, CapabilityCode.PLANNING_MANAGE, "execute", unit_id=str(unit_id))

    untriaged = awaiting_triage(visible_demands(user)).select_related("unit")
    if selected_unit is not None:
        untriaged = untriaged.filter(unit_scope_query(selected_unit, "unit"))
    for item in untriaged:
        if not can_triage(item.unit_id):
            continue
        append(
            source=item,
            assignment_field="",
            identity=f"planning-demand-triage:{item.pk}",
            domain="planejamento",
            title=format_lazy(gettext_lazy("Triage demand: {value0}"), value0=item.title),
            unit=item.unit,
            state=item.get_triage_display(),
            url=reverse("management:planning-value-detail", args=["needs", item.pk]),
            group="execute",
            urgency=1,
        )

    # A done correction or improvement waits on an independent cycle monitor (verify_improvement).
    from governance.services.planning import ensure_cycle_monitor
    from work.models import TaskStatus

    improvements = (
        PlanningImprovement.objects.filter(
            Q(review__period__plan_revision__plan__cycle__owner=user)
            | Q(
                review__period__plan_revision__plan__cycle__team_memberships__user=user,
                review__period__plan_revision__plan__cycle__team_memberships__active=True,
            ),
            completed_at__isnull=True,
            task__status=TaskStatus.DONE,
            review__period__state=PlanningMonitoringState.APPROVED,
        )
        .exclude(owner=user)
        .select_related("review__action", "review__period__plan_revision__plan__cycle")
        .distinct()
    )
    if selected_unit is not None:
        improvements = improvements.filter(
            Q(review__period__plan_revision__plan__cycle__scope="INSTITUTIONAL")
            | Q(
                review__period__plan_revision__plan__cycle__covered_units__in=resolve_unit_scope(
                    selected_unit
                ).unit_ids
            )
        )

    @cache
    def can_verify(cycle):
        try:
            ensure_cycle_monitor(user, cycle)
        except PermissionDenied:
            return False
        return True

    for item in improvements:
        period = item.review.period
        if not can_verify(period.plan_revision.plan.cycle):
            continue
        append(
            source=item,
            assignment_field="",
            identity=f"planning-improvement-verify:{item.pk}",
            domain="planejamento",
            title=format_lazy(
                gettext_lazy("Verify the improvement: {value0}"), value0=item.review.action.code
            ),
            unit=selected_unit,
            state=gettext_lazy("Awaiting verification"),
            url=f"{reverse('management:planning-pdca', args=[period.plan_revision_id])}?period={period.pk}",
            group="review",
            urgency=1,
            due_date=item.due_date,
        )

    # Service agreements and versions wait on independent approvers; a service improvement on its
    # owner's treatment, then on an independent verifier (service_management, releases).
    from governance.service_management_models import ServiceAgreement, ServiceImprovement
    from governance.services.releases import VERSION_CAP, visible_versions
    from work.permissions import eligible_users

    @cache
    def can(capability, action, unit_id):
        return has_action_capability(user, capability, action, unit_id=str(unit_id or ""))

    from core.models import AuditEvent

    # What this user submitted or edited (agreement_submitter_ids, version_authors): never theirs to approve.
    authored = AuditEvent.objects.filter(
        actor=user, action__in=("WORKFLOW_REQUEST_APPROVAL", "UPDATE")
    ).values_list("object_id", flat=True)
    agreements = _scoped(
        ServiceAgreement.objects.filter(approved_at__isnull=True)
        .exclude(owner=user)
        # ponytail: a list, not a subquery: object_id is text and SQLite stores UUID pks without
        # hyphens, so no portable SQL join; it holds only this user's own submissions and edits.
        .exclude(pk__in=list(authored.filter(object_type="governance.serviceagreement")))
        .select_related("unit"),
        selected_unit,
        unit_ids,
    )
    for item in agreements:
        if not can(CapabilityCode.GOVERNANCE_MANAGE, "approve", item.unit_id):
            continue
        append(
            source=item,
            assignment_field="",
            identity=f"service-agreement:{item.pk}",
            domain="servicos",
            title=format_lazy(gettext_lazy("Approve service agreement: {value0}"), value0=item.title),
            unit=item.unit,
            state=gettext_lazy("Awaiting approval"),
            url=reverse("management:service-management-detail", args=["agreements", item.pk]),
            group="review",
            urgency=1,
        )

    if eligible_users(None, capability=VERSION_CAP, action="approve").filter(pk=user.pk).exists():
        drafts = _scoped(
            visible_versions(user)
            .filter(state="DRAFT", created_by__isnull=False)
            .exclude(owner=user)
            .exclude(created_by=user)
            .exclude(pk__in=list(authored.filter(object_type="governance.itemversion", action="UPDATE")))
            .select_related("unit"),
            selected_unit,
            unit_ids,
        )
        for item in drafts:
            if not can(VERSION_CAP, "approve", item.unit_id):
                continue
            append(
                source=item,
                assignment_field="",
                identity=f"version-approval:{item.pk}",
                domain="releases",
                title=format_lazy(gettext_lazy("Approve version: {value0}"), value0=str(item)),
                unit=item.unit,
                state=gettext_lazy("Awaiting approval"),
                url=reverse("management:release-record", args=["versions", item.pk]),
                group="review",
                urgency=1,
            )

    # A planned release waits for its owner's approval (approve_release: owner with approval and execution).
    from governance.release_models import Release
    from governance.services.releases import EXECUTE_CAP, RELEASE_CAP

    releases = _scoped(
        Release.objects.filter(owner=user, state=Release.State.DRAFT, stages__required=True)
        .distinct()
        .select_related("unit"),
        selected_unit,
        unit_ids,
    )
    for item in releases:
        if not (can(RELEASE_CAP, "approve", item.unit_id) and can(EXECUTE_CAP, "execute", item.unit_id)):
            continue
        append(
            source=item,
            assignment_field="owner",
            identity=f"release-approval:{item.pk}",
            domain="releases",
            title=format_lazy(gettext_lazy("Approve release: {value0}"), value0=str(item)),
            unit=item.unit,
            state=gettext_lazy("Awaiting approval"),
            url=reverse("management:release-record", args=["releases", item.pk]),
            group="review",
            urgency=1,
        )

    # A deployed stage waits on whoever accept_stage lets accept it: its acceptance owner, else the
    # release owner, with release approval.
    from governance.release_models import ReleaseStage

    stages = _scoped(
        ReleaseStage.objects.filter(
            Q(acceptance_owner=user) | Q(acceptance_owner__isnull=True, release__owner=user),
            state=ReleaseStage.State.DEPLOYED,
            functional_accepted_at__isnull=True,
        ).select_related("release__unit"),
        selected_unit,
        unit_ids,
        field="release__unit_id",
    )
    for item in stages:
        if not can(RELEASE_CAP, "approve", item.release.unit_id):
            continue
        append(
            source=item,
            assignment_field="acceptance_owner",
            identity=f"release-acceptance:{item.pk}",
            domain="releases",
            title=format_lazy(gettext_lazy("Accept stage: {value0}"), value0=str(item)),
            unit=item.release.unit,
            state=gettext_lazy("Record functional acceptance")
            if item.activation_required
            else gettext_lazy("Accept and make available"),
            url=reverse("management:release-record", args=["stages", item.pk]),
            group="review",
            urgency=1,
        )

    improvements = _scoped(
        ServiceImprovement.objects.exclude(effective=True).select_related("unit"), selected_unit, unit_ids
    )
    for item in improvements.filter(owner=user):
        if item.awaiting_verification:
            continue
        append(
            source=item,
            assignment_field="owner",
            identity=f"service-improvement:{item.pk}",
            domain="servicos",
            title=item.title,
            unit=item.unit,
            state=gettext_lazy("Record the action taken")
            if item.started_at
            else gettext_lazy("Start treatment"),
            url=reverse("management:service-management-detail", args=["improvements", item.pk]),
            group="execute",
            urgency=0 if item.due_date < timezone.localdate() else 2,
            due_date=item.due_date,
        )
        # The owner treats their improvement even without reading service management.
        candidates[-1]["_owner_access"] = True
        # The task keeps the improvement's own priority (overdue still raises it).
        candidates[-1]["_priority"] = item.priority
    awaiting = improvements.exclude(owner=user).filter(
        Q(verified_at__isnull=True) | Q(verified_at__lt=F("action_recorded_at")),
        action_recorded_at__isnull=False,
    )
    for item in awaiting:
        if not can(CapabilityCode.GOVERNANCE_MANAGE, "review", item.unit_id):
            continue
        append(
            source=item,
            assignment_field="",
            identity=f"service-improvement-verify:{item.pk}",
            domain="servicos",
            title=format_lazy(gettext_lazy("Verify the improvement: {value0}"), value0=item.title),
            unit=item.unit,
            state=gettext_lazy("Awaiting verification"),
            url=reverse("management:service-management-detail", args=["improvements", item.pk]),
            group="review",
            urgency=1,
            due_date=item.due_date,
        )

    publications = list(
        publications_for_units(
            user, unit_ids, resolve_unit_scope(selected_unit) if selected_unit is not None else None
        )
        .filter(
            Q(reviewer=user, state=PublicationState.REVIEW)
            | Q(
                updated_by=user,
                state__in=[PublicationState.DRAFT, PublicationState.RETURNED],
            )
            | Q(submitted_by=user, state=PublicationState.REVIEW)
        )
        .select_related("reviewer", "submitted_by", "updated_by")
    )
    publication_units = publication_unit_ids(publications)
    unit_cache = {
        str(unit.pk): unit
        for unit in OrganizationUnit.objects.filter(
            pk__in={unit_id for unit_id in publication_units.values() if unit_id}
        )
    }
    for item in publications:
        item_unit_id = publication_units.get(item.pk, "")
        if item.state == PublicationState.REVIEW and item.reviewer_id == user.pk:
            group, state, urgency = "review", gettext_lazy("Review and publish"), 1
        elif item.state == PublicationState.REVIEW:
            group, state, urgency = (
                "follow",
                format_lazy(gettext_lazy("Waiting for {value0}"), value0=_person(item.reviewer)),
                2,
            )
        else:
            group = "execute"
            state = (
                gettext_lazy("Fix and resend")
                if item.state == PublicationState.RETURNED
                else gettext_lazy("Complete and send")
            )
            urgency = 0 if item.state == PublicationState.RETURNED else 2
        append(
            source=item,
            # Only the current editor can fix and resend: the task is theirs, as a measurement's is its author's.
            assignment_field="reviewer" if group == "review" else "updated_by",
            identity=f"publication:{item.pk}",
            domain="publicacoes",
            title=item.title,
            unit=unit_cache.get(item_unit_id),
            state=state,
            url=reverse("management:publication-detail", args=[item.pk]),
            group=group,
            urgency=urgency,
        )

    return candidates


def collect_open_responsibilities(
    user,
    raw_unit: str = "",
    raw_domain: str = "",
    raw_group: str = "",
    raw_kind: str = "",
    *,
    include_internal: bool = False,
    period_owner_cache=None,
) -> dict:
    today = timezone.localdate()
    horizon = today + timedelta(days=ATTENTION_HORIZON_DAYS)
    access = _DashboardAccess(user)
    available_units = available_management_units(user)
    has_global_data_assignment = (
        RoleAssignment.objects.filter(
            user=user,
            unit__isnull=True,
            role__active=True,
            role__capabilities__category__in={
                "PORTFOLIO",
                "MANAGEMENT",
                "CONTRACTS",
                "GOVERNANCE",
                "PUBLICATION",
                "COMPLIANCE",
                "OPERATION",
            },
        )
        .exclude(role_id="ADMIN")
        .exists()
    )
    unit_ids = None if has_global_data_assignment else set(available_units.values_list("pk", flat=True))
    units, selected_unit = _resolve_unit(raw_unit.strip(), unit_ids, user)
    selected_domain = raw_domain.strip()
    if selected_domain and selected_domain not in PERSONAL_TASK_DOMAIN_LABELS:
        raise Http404(gettext("Invalid pending items domain."))
    selected_group = raw_group.strip()
    if selected_group and selected_group not in PERSONAL_TASK_GROUP_LABELS:
        raise Http404(gettext("Invalid pending item group."))
    selected_kind = raw_kind.strip()
    if selected_kind not in {"", "followup"}:
        selected_kind = ""

    records: dict[str, list] = defaultdict(list)

    records["objectives"] = [
        item
        for item in _dashboard_objectives(user, selected_unit)
        if item.owner_id == user.pk
        and item.status not in {ObjectiveStatus.ACHIEVED, ObjectiveStatus.CANCELLED}
        and (item.status == ObjectiveStatus.AT_RISK or item.target_date < today)
    ]
    records["decisions"] = list(
        _scoped(GovernanceDecision.objects.all(), selected_unit, unit_ids)
        .filter(owner=user)
        .exclude(status__in=[DecisionStatus.IMPLEMENTED, DecisionStatus.CANCELLED])
        .select_related("unit")
    )
    _, high_threshold, _ = _risk_policy_thresholds()
    records["risks"] = list(
        _scoped(GovernanceRisk.objects.exclude(status=RiskStatus.CLOSED), selected_unit, unit_ids)
        .filter(held_by_q(user, "owner"))
        .annotate(
            _dashboard_score=ExpressionWrapper(
                F("residual_probability") * F("residual_impact"),
                output_field=IntegerField(),
            )
        )
        .filter(Q(_dashboard_score__gte=high_threshold) | Q(next_review__lt=today))
        .select_related("unit")
    )
    records["indicators"] = list(
        _with_indicator_result(
            _scoped(
                PerformanceIndicator.objects.filter(active=True, owner=user),
                selected_unit,
                unit_ids,
            ),
            user,
            access.capability_unit_ids(*GOVERNANCE_READ_CAPABILITIES),
        )
        .filter(
            _dashboard_result__in=[
                MeasurementResult.WARNING,
                MeasurementResult.MISSED,
                "NO_DATA",
            ]
        )
        .exclude(
            measurements__measured_by=user,
            measurements__state__in=[
                MeasurementState.DRAFT,
                MeasurementState.REVIEW,
                MeasurementState.RETURNED,
            ],
        )
        .distinct()
        .select_related("unit")
    )
    records["changes"] = list(
        _scoped(ChangeAssessment.objects.all(), selected_unit, unit_ids)
        .filter(
            owner=user,
            status=ChangeStatus.APPROVED,
        )
        .select_related("unit")
    )
    records["plans"] = list(
        _scoped(
            ContinuityPlan.objects.filter(
                status__in=[
                    ContinuityPlanStatus.APPROVED,
                    ContinuityPlanStatus.REVIEW_REQUIRED,
                ]
            ),
            selected_unit,
            unit_ids,
        )
        .filter(owner=user)
        .filter(
            Q(next_review__lt=today)
            | Q(status=ContinuityPlanStatus.REVIEW_REQUIRED)
            | Q(next_review__lte=horizon)
        )
        .select_related("unit")
    )
    records["processes"] = list(
        _scoped(ITProcess.objects.all(), selected_unit, unit_ids)
        .filter(held_by_q(user, "owner"), next_review__lte=horizon)
        .exclude(lifecycle=Lifecycle.RETIRED)
        .select_related("unit")
    )
    contract_queryset = _scoped(Contract.objects.all(), selected_unit, unit_ids)
    renewal_settings = GovernanceSettings.load()
    from governance.services.contracts import is_renewal_recipient

    # The renewal is the task of its renewal recipients: the user's designations, or the unit's contract
    # managers when no designation reaches anyone. The prefetched designations are checked against each unit's
    # readers and managers, read once per unit.
    fallbacks = {}
    with unit_tree_scope():
        records["contracts"] = [
            contract
            for contract in _with_contract_renewal_state(
                contract_queryset.filter(active=True),
                today=today,
                settings=renewal_settings,
            )
            .filter(
                Q(assignments__in=ContractAssignment.objects.current(today).filter(user=user))
                | CapabilityGrants(user).scope_q(CapabilityCode.CONTRACTS_MANAGE, "update"),
                _dashboard_renewal_state__in=[
                    RenewalState.START,
                    RenewalState.URGENT,
                    RenewalState.EXPIRED,
                    RenewalState.NO_DATE,
                ],
            )
            .select_related("unit")
            .prefetch_related("assignments")
            .distinct()
            if is_renewal_recipient(user, contract, today, fallbacks=fallbacks)
        ]
    # Periodic monitoring follows its own cadence: the next record is due once a period as long as the last
    # one has passed without it.
    records["monitoring_due"] = []
    # A suspended contract is not executing, so nothing is due on it until it resumes.
    inspected = contract_queryset.filter(
        active=True,
        assignments__in=ContractAssignment.objects.current(today).filter(
            user=user,
            role__in=[
                ContractAssignmentRole.INSPECTOR,
                ContractAssignmentRole.ADMINISTRATIVE_INSPECTOR,
                ContractAssignmentRole.REQUESTER_INSPECTOR,
                ContractAssignmentRole.SECTORAL_INSPECTOR,
                ContractAssignmentRole.SUBSTITUTE_INSPECTOR,
            ],
        ),
    ).exclude(status=ContractStatus.SUSPENDED)
    inspected = list(inspected.select_related("unit").distinct())
    # The latest periodic record of every inspected contract, in one query.
    latest = {}
    for contract_id, period_start, period_end in (
        ContractPerformanceReview.objects.filter(
            contract__in=[contract.pk for contract in inspected], kind=MonitoringKind.PERIODIC
        )
        .exclude(state=MeasurementState.CANCELLED)
        .order_by("contract_id", "-period_end")
        .values_list("contract_id", "period_start", "period_end")
    ):
        latest.setdefault(contract_id, (period_start, period_end))
    for contract in inspected:
        if contract.pk not in latest:
            continue
        period_start, period_end = latest[contract.pk]
        if contract.current_end_date and period_end >= contract.current_end_date:
            continue
        due = period_end + (period_end - period_start) + timedelta(days=1)
        if due < today:
            contract._monitoring_due = due
            records["monitoring_due"].append(contract)
    # One person per contract reinforces a commitment short of the year's projection: its manager, else a
    # reviewer, among those designated who can record a commitment (a module pool would stay closed).
    from governance.services import finance

    records["commitment_gaps"] = []
    candidates = list(
        contract_queryset.filter(
            active=True,
            assignments__in=ContractAssignment.objects.current(today).filter(user=user),
        )
        .select_related("unit")
        .prefetch_related("instruments")
        .distinct()
    )
    designated = defaultdict(list)
    for row in (
        ContractAssignment.objects.current(today)
        .filter(contract__in=candidates, user__is_active=True)
        .select_related("user")
    ):
        designated[row.contract_id].append(row)
    # One check per person and unit, not per contract (users compare by pk).
    can_record = cache(
        lambda person, unit_id: has_action_capability(
            person, CapabilityCode.CONTRACTS_INSPECT, "create", unit_id=unit_id
        )
    )
    owned = [
        contract
        for contract in candidates
        if commitment_owner_id(contract, designated[contract.pk], can_record) == user.pk
    ]
    # The schedule inputs and the cover of every owned contract, in a few queries instead of a few per contract.
    entries = FinancialEntry.objects.filter(contract__in=owned)
    actual, overrides = defaultdict(dict), defaultdict(dict)
    for (contract_id, month), total in finance.net_by(
        entries.filter(accrual_period__year=today.year), finance.T.SETTLEMENT, "contract_id", "accrual_period"
    ).items():
        actual[contract_id][month] = total
    for contract_id, period, amount in FinancialForecast.objects.filter(
        contract__in=owned, period__year=today.year
    ).values_list("contract_id", "period", "amount"):
        overrides[contract_id][period] = amount
    cover = finance.commitment_cover(entries, today.year)
    for contract in owned:
        cells = finance.contract_schedule(
            contract, today.year, actual=actual[contract.pk], overrides=overrides[contract.pk]
        )
        expected = sum((cell["value"] for cell in cells), Decimal(0))
        committed = cover[contract.pk]
        if expected > committed:
            # Due in the first month the commitment no longer covers the projection (cumulatively).
            running = Decimal(0)
            for cell in cells:
                running += cell["value"]
                if running > committed:
                    uncovered_from = cell["month"]
                    break
            records["commitment_gaps"].append((contract, expected, committed, uncovered_from))
    # The contract's managers accept what its reviewers received (user decision FIN-01).
    records["receipts_to_accept"] = receipts_to_accept(user, contract_queryset)
    records["obligations"] = list(
        ContractObligation.objects.filter(
            contract_id__in=contract_queryset.order_by().values("pk"),
            # A closed contract's pending obligations stay dormant until it is reopened (D6).
            contract__active=True,
            owner=user,
            status=ObligationStatus.PENDING,
        ).select_related("contract__unit")
    )
    guiding_document_attention_filter = Q(
        current_revision__state=GuidingDocumentRevisionState.APPROVED,
        current_revision__next_review__lte=today,
    ) | Q(
        current_revision__state=GuidingDocumentRevisionState.APPROVED,
        current_revision__effective_to__lt=today,
    )
    records["guiding_documents"] = list(
        _scoped_guiding_documents(user, selected_unit, access)
        .filter(owner=user)
        .filter(guiding_document_attention_filter)
    )
    records["evaluations"] = list(
        _scoped(
            SupplierEvaluation.objects.filter(
                state=EvaluationState.APPROVED,
                action_completed_at__isnull=True,
            ),
            selected_unit,
            unit_ids,
        )
        .filter(
            Q(action_responsible=user) | Q(action_responsible__isnull=True, evaluator=user),
            action_due__lte=horizon,
        )
        .exclude(action_plan="")
        .select_related("unit", "supplier", "contract")
    )

    compliance_access = False
    compliance_access = access.has_capability_in_scope(
        CapabilityCode.COMPLIANCE_VIEW, selected_unit
    ) or access.has_capability_in_scope(CapabilityCode.COMPLIANCE_ASSURANCE_READ, selected_unit)
    if compliance_access:
        from compliance.services.followup import with_followup

        personal_findings = (
            scoped_compliance_findings(user)
            .filter(held_by_q(user, "owner"))
            .exclude(program__status=ProgramStatus.ARCHIVED)
        )
        if selected_unit is not None:
            personal_findings = personal_findings.filter(unit_scope_query(selected_unit, "program__unit"))
        records["findings"] = list(
            _dashboard_findings(with_followup(personal_findings))
            .filter(Q(followup_has_risks=False) | Q(external_report__isnull=False, followup_reply_sent=False))
            .select_related("program__unit", "assessment__program_control__control", "assessment__campaign")
        )
        personal_diligences = (
            scoped_compliance_diligences(user)
            .filter(
                held_by_q(user, "owner"),
                status__in=[ExternalAuditDiligenceStatus.RECEIVED, ExternalAuditDiligenceStatus.IN_PROGRESS],
            )
            .exclude(engagement__program__status=ProgramStatus.ARCHIVED)
        )
        if selected_unit is not None:
            personal_diligences = personal_diligences.filter(
                unit_scope_query(selected_unit, "engagement__program__unit")
            )
        records["diligences"] = list(personal_diligences.select_related("engagement__program__unit"))
        personal_actions = (
            FindingAction.objects.filter(
                held_by_q(user, "owner"),
                finding__in=scoped_compliance_findings(user),
            )
            .exclude(status__in=CLOSED_ACTION_STATUSES)
            .exclude(finding__program__status=ProgramStatus.ARCHIVED)
        )
        if selected_unit is not None:
            personal_actions = personal_actions.filter(
                unit_scope_query(selected_unit, "finding__program__unit")
            )
        records["actions"] = list(personal_actions.select_related("finding__program__unit"))
        personal_assessments = scoped_compliance_assessments(user).exclude(
            campaign__program__status=ProgramStatus.ARCHIVED
        )
        if selected_unit is not None:
            personal_assessments = personal_assessments.filter(
                unit_scope_query(selected_unit, "campaign__program__unit")
            )
        open_assessments = (
            personal_assessments.filter(campaign__status=CampaignStatus.ACTIVE)
            .exclude(state__in=CLOSED_ASSESSMENT_STATES)
            .distinct()
        )
        # C5: the executor task/alerts exist only while the assessment is with the
        # executor; the reviewer (designated, or the eligible pool when none is set)
        # only gets one once it is SUBMITTED.
        records["assessments"] = [
            item
            for item in open_assessments
            if (holds(user, item, "executor") and item.state in ASSESSMENT_EXECUTOR_STATES)
            or (item.state == AssessmentState.SUBMITTED and holds(user, item, "reviewer"))
            or (
                item.state == AssessmentState.SUBMITTED
                and unassigned(item, "reviewer")
                and can_review_program(user, item.campaign.program, action="review")
            )
        ]

    candidates = _personal_task_candidates(
        user,
        today=today,
        horizon=horizon,
        records=records,
        compliance_access=compliance_access,
    )
    candidates.extend(
        _workflow_task_candidates(
            user,
            selected_unit=selected_unit,
            unit_ids=unit_ids,
            period_owner_cache=period_owner_cache,
        )
    )
    from work.source_adapters import DOMAIN_CAPABILITIES

    @cache
    def readable(domain_key, unit_id):
        return any(
            has_action_capability(user, capability, "read", unit_id=unit_id)
            for capability in DOMAIN_CAPABILITIES.get(domain_key, ())
        )

    candidates = [
        item
        for item in candidates
        if item.get("_owner_access") or readable(item["domain_key"], item["_unit_id"] or "")
    ]
    all_tasks = _deduplicated_priorities(candidates, limit=None)
    domain_counts = Counter(item["domain_key"] for item in all_tasks)
    domain_tasks = (
        [item for item in all_tasks if item["domain_key"] == selected_domain]
        if selected_domain
        else all_tasks
    )
    kind_tasks = (
        [item for item in domain_tasks if item["kind"] == selected_kind] if selected_kind else domain_tasks
    )
    group_counts = Counter(item["group"] for item in kind_tasks)
    tasks = kind_tasks
    if selected_group:
        tasks = [item for item in tasks if item["group"] == selected_group]
    if not include_internal:
        tasks = _present_priorities(tasks)

    def task_url(*, group: str = "", domain: str = selected_domain) -> str:
        params = {
            key: value
            for key, value in {
                "domain": domain,
                "group": group,
                "kind": selected_kind,
            }.items()
            if value
        }
        query = urlencode(params)
        base = reverse("management:task-list")
        return f"{base}?{query}" if query else base

    return {
        "tasks": tasks,
        "task_groups": [
            {
                "key": key,
                "label": label,
                "count": group_counts[key],
                "url": task_url(group=key),
            }
            for key, label in PERSONAL_TASK_GROUPS
        ],
        "filters": {
            "units": units,
            "selected_unit": selected_unit,
            "selected_unit_id": str(selected_unit.pk) if selected_unit else "",
            "domains": [
                {
                    "key": key,
                    "label": label,
                    "count": domain_counts[key],
                    "url": task_url(domain=key),
                }
                for key, label in PERSONAL_TASK_DOMAINS
                if domain_counts[key]
            ],
            "domain_counts": dict(domain_counts),
            "selected_domain": selected_domain,
            "selected_group": selected_group,
            "selected_kind": selected_kind,
        },
    }
