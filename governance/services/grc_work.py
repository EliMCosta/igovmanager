"""Actionable GRC responsibilities in the existing task inbox."""

from django.apps import apps
from django.db.models import Q

from core.holders import unassigned_q
from work.adapters import SourceTaskSpec
from work.models import TERMINAL_TASK_STATUSES, Task
from work.services import close_source_task, upsert_source_task

# Open states in which a grc-pending task for that model may legitimately stay open.
# Derived from every pending_task/finish_task call site (dispositions, procedures,
# grc_reports, institutional_risks, findings, diligences): anything outside these states
# (or a deleted row) means the task is stale. A dict holds the open-row lookups instead.
PENDING = {
    "compliance.findingdisposition": ("PENDING",),
    "compliance.controltestrevision": ("REVIEW",),
    "compliance.controlexception": ("REQUESTED",),
    "governance.grcreport": ("DRAFT", "REVIEW", "RETURNED"),
    "governance.planningexecutionauthorization": ("PENDING",),
    "governance.risktreatmentreferral": ("PENDING",),
    # In review, or a draft whose owner was asked to publish it (bpm.request_publication).
    "governance.processmodelrevision": {
        "state__in": ("REVIEW", "DRAFT"),
        "cycle__state__in": ("ANALYZE", "DESIGN"),
    },
    "governance.processcycle": ("ANALYZE", "DESIGN", "IMPLEMENT", "MEASURE", "DEFERRED"),
    # A referral waits for its destination manager while the cycle can still take it.
    "governance.processdelivery": {
        "assignee__isnull": False,
        "cycle__state__in": ("ANALYZE", "DESIGN", "IMPLEMENT"),
    },
    "compliance.findingresponse": ("SUBMITTED",),
    "compliance.externalauditdiligenceresponse": ("SUBMITTED",),
    "compliance.findingdeadlineextension": ("REQUESTED",),
    "compliance.externalauditdiligenceextension": ("REQUESTED",),
    # Having no owner is not a state: the task to assign one stays open while it is empty.
    "compliance.compliancefinding": unassigned_q("owner") & Q(program__archived_at__isnull=True),
    # An acceptance awaiting the second line (risks.acceptance_awaits_decision); the residual and
    # policy limits are not lookups, so record_risk_snapshot closes the task when they clear it.
    "governance.governancerisk": {
        "response": "ACCEPT",
        "acceptance_approved_at__isnull": True,
        "status__in": ("OPEN", "TREATING", "MONITORING"),
    },
}

_STATE_FIELDS = ("state", "decision", "outcome", "status")


def _state_field(model) -> str:
    return next(name for name in _STATE_FIELDS if hasattr(model, name))


def pending_task(
    instance,
    *,
    assignee=None,
    required_capability=None,
    holder=None,
    title,
    url,
    unit_id=None,
    due_date=None,
    kind="EXECUTE",
    description="",
    domain="GRC",
):
    role = holder.role_id if holder is not None and assignee is None else None
    if role:  # a role answers: the task goes to its holders in the role's unit
        unit_id, required_capability = holder.unit_id, None
    if assignee is None and required_capability is None and not role:
        return None
    task, _ = upsert_source_task(
        SourceTaskSpec(
            source_type=instance._meta.label_lower,
            source_object_id=str(instance.pk),
            responsibility_key="grc-pending",
            title=title,
            description=description,
            unit_id=str(unit_id) if unit_id else None,
            assignee_id=assignee.pk if assignee else None,
            required_capability_id=required_capability if assignee is None else None,
            required_role_id=role,
            source_url=url,
            due_date=due_date,
            kind=kind,
            domain=domain,
        )
    )
    return task


def finish_task(instance, *, cancelled=False, actor=None) -> bool:
    return close_source_task(
        source_key=f"{instance._meta.label_lower}:{instance.pk}:grc-pending", cancelled=cancelled, actor=actor
    )


def close_stale() -> int:
    """Close open grc-pending tasks whose source row is gone or left its PENDING states."""
    from compliance.lifecycle import reconcile_archived_programs

    reconcile_archived_programs()
    from compliance.services.followup import reconcile_verification_tasks

    reconcile_verification_tasks()
    closed = 0
    for source_type, open_states in PENDING.items():
        tasks = list(
            Task.objects.filter(source_type=source_type, source_key__endswith=":grc-pending").exclude(
                status__in=TERMINAL_TASK_STATUSES
            )
        )
        if not tasks:
            continue
        model = apps.get_model(source_type)
        if isinstance(open_states, Q):
            live_qs = model.objects.filter(open_states, pk__in=[task.source_object_id for task in tasks])
        else:
            if not isinstance(open_states, dict):
                open_states = {f"{_state_field(model)}__in": open_states}
            live_qs = model.objects.filter(pk__in=[task.source_object_id for task in tasks], **open_states)
        live_ids = {str(pk) for pk in live_qs.values_list("pk", flat=True)}
        for task in tasks:
            if task.source_object_id in live_ids:
                continue
            if close_source_task(source_key=task.source_key):
                closed += 1
    return closed


def decision_count(sources, route, **params) -> tuple[int, str]:
    """Items waiting in ``sources`` ((queryset, unit field) pairs) and the list showing all of them.

    Every unit, as counted, whatever unit the session narrows to.
    """
    from urllib.parse import urlencode

    from django.urls import reverse

    # Explicit content too, so the link never inherits a coverage filter from the page it is on.
    params["scope_unit"] = "all"
    params["scope_content"] = "all"
    return sum(queryset.count() for queryset, _field in sources), f"{reverse(route)}?{urlencode(params)}"


def waiting_decisions(user, *, risk_policy=None, section: str | None = None) -> list[dict]:
    """The GRC decisions waiting for this user, one entry per list showing them: domain, label, count, url.

    Counted from the source records with the deciding services' own rules, so a closed task pool
    never hides them. ``risk_policy`` saves reading the policy again when the caller has it.
    """
    from django.urls import reverse
    from django.utils.translation import gettext_lazy

    from compliance.services.dashboard import decision_sources
    from core.models import CapabilityCode
    from core.permissions import has_action_capability
    from governance.models import RiskPolicy
    from governance.services.bpm import reviews_waiting
    from governance.services.guiding_documents import revisions_awaiting_review
    from governance.services.institutional_risks import returns_to_record
    from governance.services.pdca import authorizations_to_deliberate
    from governance.services.risk_planning import coverage_requests_to_answer
    from governance.services.risks import acceptances_awaiting_approval, can_manage_risk

    entries = []

    def add(domain, label, sources, route, **params):
        count, url = decision_count(sources, route, **params)
        if count:
            entries.append({"domain": domain, "label": label, "count": count, "url": url})

    if section in (None, "grc"):
        if sources := decision_sources(user):
            add(
                "conformidade",
                gettext_lazy("Awaiting my decision"),
                [(queryset, field) for queryset, field, _row in sources],
                "compliance:awaiting-decision-list",
            )
        if can_manage_risk(user):
            policy = risk_policy or RiskPolicy.current()
            add(
                "riscos",
                gettext_lazy("Risk acceptances to approve"),
                [(acceptances_awaiting_approval(user, policy), "unit_id")],
                "management:risk-list",
                focus="acceptance_pending",
            )
            add(
                "riscos",
                gettext_lazy("External returns to record"),
                [(returns_to_record(user), "risk__unit_id")],
                "management:risk-list",
                focus="return_pending",
            )
    if section in (None, "governance") and has_action_capability(
        user, CapabilityCode.GUIDING_DOCUMENTS_REVIEW, "review"
    ):
        add(
            "documentos-direcionadores",
            gettext_lazy("Guiding documents to review"),
            [(revisions_awaiting_review(user), "document__unit_id")],
            "management:guiding-document-list",
            focus="review",
        )
    if section in (None, "grc", "management", "portfolio") and has_action_capability(
        user, CapabilityCode.PLANNING_MANAGE, "update"
    ):
        requests = coverage_requests_to_answer(user)
        if (
            oldest := requests.select_related("risk", "baseline", "indicator", "project")
            .order_by("created_at")
            .first()
        ):
            entries.append(
                {
                    "domain": "planejamento",
                    "label": gettext_lazy("Coverage requests"),
                    "count": requests.count(),
                    "url": oldest.subject_url,
                }
            )
    if section in (None, "portfolio"):
        # Process reviews have no list of their own: link the oldest, as coverage requests do.
        models, measuring = reviews_waiting(user)
        for label, rows, route in (
            (gettext_lazy("Process models to review"), models, "management:bpm-model"),
            (gettext_lazy("Process improvements to verify"), measuring, "management:bpm-cycle"),
        ):
            if rows:
                entries.append(
                    {
                        "domain": "processos",
                        "label": label,
                        "count": len(rows),
                        "url": reverse(route, args=[rows[0].pk]),
                    }
                )
    if section in (None, "management") and (pending := authorizations_to_deliberate(user)):
        revisions = {item.action.plan_revision_id for item in pending}
        entries.append(
            {
                "domain": "planejamento",
                "label": gettext_lazy("Urgent starts to deliberate"),
                "count": len(pending),
                "url": reverse("management:planning-pdca", args=[revisions.pop()])
                if len(revisions) == 1
                else reverse("management:planning-list") + "?focus=urgent-decisions&scope_unit=all",
            }
        )
    return entries
