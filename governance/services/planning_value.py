"""Scoped demand intake, investment choices, evidence and continuing outcomes."""

from decimal import Decimal
from urllib.parse import urlencode

from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import F, Q, Sum
from django.urls import reverse
from django.utils import timezone
from django.utils.text import format_lazy
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy

from core.issues import Issue
from core.models import CapabilityCode, OrganizationUnit
from core.module_access import current_availability
from core.permissions import (
    CapabilityGrants,
    action_capability_candidates,
    has_action_capability,
    scope_queryset,
    unit_tree,
)
from core.review import notify, record_transition, request_subject, settle_requests
from governance import models as m
from governance.models import PlanningScope, PlanningVisibility
from governance.performance import MET, evaluate
from governance.services import planning_access
from governance.services.planning_access import visible_demands
from governance.services.planning_solutions import payload, save_option, save_solution
from governance.services.planning_solutions import related as solution_related
from governance.services.planning_solutions import require as require_solution
from governance.services.planning_solutions import select_option as select_solution
from governance.services.scoped_records import apply_scoped_values
from work.models import TaskStatus
from work.project_services import lock_graph

RESOURCES = {
    "solutions": (m.PlanningSolution, gettext_lazy("Solutions")),
    "needs": (m.PlanningDemand, gettext_lazy("Demands")),
    "streams": (m.ValueStream, gettext_lazy("Value streams")),
    "options": (m.PlanningSolutionOption, gettext_lazy("Solution options")),
    "procurements": (m.PlanningProcurement, gettext_lazy("Procurement references")),
    "lots": (m.ProcurementLot, gettext_lazy("Procurement lots")),
}


def visible(actor, model):
    if model is m.PlanningDemand:
        return visible_demands(actor)
    if model is m.PlanningProcurement:
        demands = visible_demands(actor)
        participating = model.participating_demands.through.objects.filter(planningdemand__in=demands)
        return model.objects.filter(
            Q(demand__in=demands) | Q(pk__in=participating.values("planningprocurement"))
        )
    if model in {m.PlanningSolution, m.PlanningSolutionOption}:
        return solution_related(actor, model)
    if model is m.ProcurementLot:
        return model.objects.filter(procurement__in=visible(actor, m.PlanningProcurement))
    if model is m.ValueStream:
        return scope_queryset(model.objects.all(), actor, capability=CapabilityCode.PLANNING_MANAGE)
    if model is m.PlanningResultReview:
        from governance.services.service_management import visible as service_visible

        return model.objects.filter(measurement__in=related(actor, m.IndicatorMeasurement)).filter(
            Q(demand__in=visible_demands(actor)) | Q(benefit__in=service_visible(actor, m.ServiceBenefit))
        )
    raise ValueError(model)


def lead_demand(record):
    if isinstance(record, m.ProcurementLot):
        return record.procurement.demand
    if isinstance(record, (m.PlanningSolutionOption, m.PlanningProcurement)):
        return record.demand
    return None


def require(actor, record, action="update"):
    if isinstance(record, (m.PlanningSolution, m.PlanningSolutionOption)):
        return require_solution(
            actor, record if isinstance(record, m.PlanningSolution) else record.solution, action=action
        )
    lead = lead_demand(record)
    unit_id = lead.unit_id if lead else record.unit_id
    # A procurement and its lots are maintained after creation: creating one takes the update
    # grant too, so a create-only planning grant cannot leave a record its author cannot edit.
    actions = (
        {action, "update"} if isinstance(record, (m.PlanningProcurement, m.ProcurementLot)) else {action}
    )
    managed = all(
        has_action_capability(actor, CapabilityCode.PLANNING_MANAGE, item, unit_id=str(unit_id))
        for item in actions
    )
    contributed = (
        isinstance(record, m.PlanningDemand)
        and has_action_capability(actor, CapabilityCode.PLANNING_CONTRIBUTE, action, unit_id=str(unit_id))
        and (record._state.adding or actor.pk in {record.owner_id, record.requester_id})
    )
    if not managed and not contributed:
        raise PermissionDenied(_("You cannot manage demands in this unit."))
    if not record._state.adding and not visible(actor, type(record)).filter(pk=record.pk).exists():
        raise PermissionDenied
    # Participating needs grant visibility only; the lead need's unit manages the record.
    if lead and not visible_demands(actor).filter(pk=lead.pk).exists():
        raise PermissionDenied


def related(actor, model):
    from compliance.models import ComplianceFinding
    from integrations.operational_models import OperationalRecord

    if model in {m.PlanningSolution, m.PlanningNeed, m.PlanningGoal, m.ICTPlanRevision}:
        return solution_related(actor, model)
    if model is OperationalRecord:
        from governance.services.service_management import visible as service_visible

        return service_visible(actor, model)
    if model is ComplianceFinding:
        from compliance.permissions import scoped_findings

        return scoped_findings(actor)
    if model is m.PlanningResultReview:
        return visible(actor, model)
    if model in {entry[0] for entry in RESOURCES.values()}:
        return visible(actor, model)
    if model is OrganizationUnit:
        return scope_queryset(
            model.objects.filter(active=True),
            actor,
            field="pk",
            roles=(CapabilityCode.PLANNING_MANAGE, CapabilityCode.PLANNING_CONTRIBUTE),
        )
    if model is get_user_model():
        return model.objects.filter(is_active=True)
    if model is m.ReferenceValue:
        return model.objects.filter(active=True)
    if model is m.IndicatorMeasurement:
        indicators = scope_queryset(m.PerformanceIndicator.objects.all(), actor)
        return planning_access.visible_indicator_measurements(
            model.objects.filter(indicator__in=indicators, state="APPROVED"), actor
        )
    from governance.service_management_api import related_queryset

    return related_queryset(actor, model)


@transaction.atomic
def save_record(actor, instance, values):
    from governance.services import architecture, planning_assurance

    if isinstance(instance, m.PlanningSolution):
        return save_solution(actor, instance, values)
    if isinstance(instance, m.PlanningSolutionOption):
        return save_option(actor, instance, values)
    architecture.lock()
    lock_graph()
    adding = instance._state.adding
    if isinstance(instance, (m.PlanningSolutionOption, m.PlanningProcurement)):
        parent_id = (
            values["demand"].pk
            if adding
            else type(instance).objects.values_list("demand_id", flat=True).get(pk=instance.pk)
        )
        m.PlanningDemand.objects.select_for_update().get(pk=parent_id)
    if isinstance(instance, m.ProcurementLot):
        parent_id = (
            values["procurement"].pk
            if adding
            else type(instance).objects.values_list("procurement_id", flat=True).get(pk=instance.pk)
        )
        parent = m.PlanningProcurement.objects.select_for_update().get(pk=parent_id)
        if parent.state not in {"PLANNED", "PREPARATION"}:
            raise ValidationError(_("Organize lots before supplier selection."))
    previous_state = getattr(instance, "state", None)
    if not adding:
        instance = type(instance).objects.select_for_update().get(pk=instance.pk)
        previous_state = getattr(instance, "state", None)
        require(actor, instance)
        if isinstance(instance, m.PlanningProcurement) and instance.state in {"CONTRACTED", "CANCELLED"}:
            raise ValidationError(
                _("Preserve concluded procurement as history; register new work separately.")
            )
        if isinstance(instance, m.PlanningDemand) and instance.state in {"SATISFIED", "WITHDRAWN"}:
            raise ValidationError(_("Reopen the demand before changing its proposed work."))
        if isinstance(instance, m.ProcurementLot) and instance.state != "OPEN":
            raise ValidationError(_("Preserve concluded lots as history."))
    editable = {
        f.name for f in instance._meta.get_fields() if getattr(f, "editable", False) and not f.auto_created
    }
    if set(values) - editable:
        raise ValidationError(_("Unsupported fields."))
    for name, value in values.items():
        field = instance._meta.get_field(name)
        if not adding and name == "demand" and getattr(value, "pk", None) != instance.demand_id:
            raise ValidationError(_("The parent demand is immutable."))
        if not adding and name == "procurement" and getattr(value, "pk", None) != instance.procurement_id:
            raise ValidationError(_("The parent procurement is immutable."))
        if name == "owner" and getattr(value, "pk", None) != (actor.pk if adding else instance.owner_id):
            unit_value = values["unit"] if "unit" in values else instance.unit
            unit_id = getattr(unit_value, "pk", None)
            if not unit_id or not has_action_capability(
                actor,
                CapabilityCode.PLANNING_MANAGE,
                "assign" if adding else "reassign",
                unit_id=str(unit_id),
            ):
                raise PermissionDenied
        if field.is_relation:
            limit = field.get_limit_choices_to()
            rows = value if field.many_to_many else [value] if value else []
            if limit and rows:
                allowed = field.related_model._default_manager.complex_filter(limit)
                if allowed.filter(pk__in=[row.pk for row in rows]).count() != len(rows):
                    raise ValidationError(
                        _("Select only allowed values for %(field)s.") % {"field": field.verbose_name}
                    )
            if not adding and not field.many_to_many and field.related_model is not get_user_model():
                previous_id = getattr(instance, field.attname)
                if (
                    previous_id
                    and previous_id != getattr(value, "pk", None)
                    and not related(actor, field.related_model).filter(pk=previous_id).exists()
                ):
                    raise PermissionDenied(_("A linked record is outside your access."))
    relations = apply_scoped_values(actor, instance, values, related)
    if adding and isinstance(instance, m.PlanningDemand):
        instance.requester = actor
    if isinstance(instance, (m.PlanningSolutionOption, m.PlanningProcurement)):
        instance.demand = m.PlanningDemand.objects.select_for_update().get(pk=instance.demand_id)
        # Cancelling stays open: it releases what the procurement still reserves.
        cancelling = previous_state != "CANCELLED" and getattr(instance, "state", None) == "CANCELLED"
        if instance.demand.state in {"SATISFIED", "WITHDRAWN"} and not cancelling:
            raise ValidationError(_("Reopen the demand before changing its proposed work."))
    if isinstance(instance, m.PlanningProcurement) and "participating_demands" in relations:
        _check_participants(actor, instance, relations["participating_demands"], adding, previous_state)
    require(actor, instance, "create" if adding else "update")
    instance.full_clean()
    instance.save()
    for name, rows in relations.items():
        relation = getattr(instance, name)
        permitted = related(actor, relation.model)
        retained = list(relation.exclude(pk__in=permitted))
        relation.set([*retained, *rows])
    if isinstance(instance, m.PlanningProcurement) and instance.state == "CANCELLED":
        # Saved one by one so each cancelled lot reaches the audit trail.
        for lot in instance.lots.filter(state="OPEN"):
            lot.state = "CANCELLED"
            lot.save()
        if previous_state != "CANCELLED":
            from work.flows import cancel_for_subject

            cancel_for_subject("procurement", instance.pk, actor=actor, reason=_("Procurement cancelled."))
    # After the relations, so consolidated needs are part of the authorization check.
    if isinstance(instance, m.PlanningProcurement) and instance.state in {"SELECTION", "CONTRACTED"}:
        # Rules for the earlier phases still apply on the way into supplier selection.
        planning_assurance.require_procurement(instance, previous_state)
    state = getattr(instance, "state", None)
    record_transition(
        instance,
        actor,
        "CREATE" if adding else "UPDATE",
        metadata={"from": previous_state, "to": state} if not adding and state != previous_state else None,
    )
    if adding and isinstance(instance, m.PlanningDemand):
        notify_triage(instance, actor)
    return instance


def demand_handlers(demand, action="update"):
    """Who acts on the demand next: the managers of the active cycles covering its unit, or with no
    such cycle the unit's planning managers (as ``planning_contacts``). Returns ``(cycles, users)``.

    Of the covering cycles, those collecting needs now are where the demand goes (R5-PLAN-05), and the
    one whose annual review would open a collection may take it too (R8-PLAN-01): the most recent, as
    ``collection_guidance`` names (R9-PLAN-05)."""
    from work.permissions import eligible_users

    covering = list(planning_access.covering_cycles({demand.unit_id}))
    if collecting := collecting_cycles(covering):
        reviewing = review_cycle(cycle for cycle in covering if cycle not in collecting)
        cycles = collecting + ([reviewing] if reviewing else [])
    else:
        cycles = covering
    if cycles:
        return cycles, cycle_coordination(cycles, action)
    return [], list(
        eligible_users({demand.unit_id}, capability=CapabilityCode.PLANNING_MANAGE, action=action)
    )


def collecting_cycles(cycles) -> list:
    """Of ``cycles``, those with a needs collection open."""
    cycles = list(cycles)
    open_ids = set(
        m.PlanningNeedCampaign.objects.filter(foundation__cycle__in=cycles, state="OPEN").values_list(
            "foundation__cycle", flat=True
        )
    )
    return [cycle for cycle in cycles if cycle.pk in open_ids]


def review_cycle(cycles):
    """Of ``cycles``, the most recent whose base is approved with no review under way: the one whose
    annual review would open a new collection, once its plan revisions in progress are approved or
    discarded (R9-PLAN-01). None when there is none."""
    from governance.services.planning import annual_review_in_progress

    return max(
        (
            cycle
            for cycle in cycles
            if cycle.current_foundation_id
            and cycle.current_foundation.state == m.PlanningFoundationState.READY
            and not annual_review_in_progress(cycle)
        ),
        key=lambda cycle: cycle.created_at,
        default=None,
    )


def cycle_coordination(cycles, action="update"):
    """The cycles' managers (``cycle_managers``) who coordinate them: the owner or a team member
    other than a collaborator, who contributes even when holding planning management (R7-PLAN-05)."""
    coordination = {cycle.owner_id for cycle in cycles} | set(
        m.PlanningTeamMember.objects.filter(cycle__in=cycles, active=True)
        .exclude(role=m.PlanningTeamRole.COLLABORATOR)
        .values_list("user_id", flat=True)
    )
    return [user for user in planning_access.cycle_managers(cycles, action=action) if user.pk in coordination]


def notify_triage(demand, actor, *, campaign=None):
    """Tell who triages the demand (``demand_handlers``) that it awaits them: on registration, or when the
    needs ``campaign`` it was deferred to opens."""
    from core.forms import person_label

    if campaign is None:
        message = format_lazy(
            gettext_lazy("{value0} registered a demand of {value1}."),
            value0=person_label(actor),
            value1=str(demand.unit),
        )
    else:
        message = format_lazy(
            gettext_lazy("The demand was deferred to a needs collection; {value0} is now open."),
            value0=campaign.title,
        )
    for user in demand_handlers(demand, "execute")[1]:
        # A restricted demand stays with its owner and requester (superusers see it, but are not told).
        private = demand.visibility == PlanningVisibility.RESTRICTED
        if private and user.pk not in {demand.owner_id, demand.requester_id}:
            continue
        if not visible_demands(user).filter(pk=demand.pk).exists():
            continue
        notify(
            user,
            key=f"planning-demand-registered:{demand.pk}:{user.pk}"
            if campaign is None
            else f"planning-demand-deferred:{demand.pk}:{campaign.pk}:{user.pk}",
            title=format_lazy(gettext_lazy("Demand awaiting triage: {value0}"), value0=demand.title),
            message=message,
            link=reverse("management:planning-value-detail", args=["needs", demand.pk]),
            actor=actor,
            about=demand,
        )


def return_deferred_demands(campaign, actor):
    """Deferred demands of the units a needs collection covers return to triage when it opens."""
    cycle = campaign.foundation.cycle
    demands = m.PlanningDemand.objects.filter(state="OPEN", triage="DEFERRED")
    if cycle.scope != PlanningScope.INSTITUTIONAL:
        demands = demands.filter(unit__in=cycle.covered_units.all())
    for demand in demands.select_for_update():
        demand.triage = "PENDING"
        demand.save(update_fields=["triage", "updated_at"])
        record_transition(
            demand, actor, "NEED_TRIAGE", metadata={"disposition": "PENDING", "campaign": str(campaign.pk)}
        )
        notify_triage(demand, actor, campaign=campaign)


def initiative_ended(project, actor):
    """Demands triaged to the project as an existing initiative follow its end: a completed project lets
    their owners verify the outcome, a cancelled one sends them back to triage."""
    from work.models import ProjectStatus

    completed = project.status == ProjectStatus.COMPLETED
    for demand in m.PlanningDemand.objects.filter(
        state="OPEN", triage="EXISTING", triage_project=project
    ).select_for_update():
        if not completed:
            demand.triage = "PENDING"
            demand.save(update_fields=["triage", "updated_at"])
            record_transition(
                demand, actor, "NEED_TRIAGE", metadata={"disposition": "PENDING", "project": str(project.pk)}
            )
        notify(
            demand.owner,
            key=f"planning-demand-initiative:{demand.pk}:{project.pk}:{project.status}",
            title=format_lazy(gettext_lazy("Initiative ended for demand: {value0}"), value0=demand.title),
            message=format_lazy(
                gettext_lazy("Project {value0} is completed: move the demand to outcome verification.")
                if completed
                else gettext_lazy("Project {value0} was cancelled: the demand returns to triage."),
                value0=project.code,
            ),
            link=reverse("management:planning-value-detail", args=["needs", demand.pk]),
            actor=actor,
            about=demand,
        )


def existing_initiative_completed(demand) -> bool:
    """A demand triaged to an existing initiative is verified once that project completes."""
    from work.models import ProjectStatus

    return bool(
        demand.triage == "EXISTING"
        and demand.triage_project_id
        and demand.triage_project.status == ProjectStatus.COMPLETED
    )


def _check_participants(actor, procurement, rows, adding, previous_state):
    ids = {row.pk for row in rows}
    current = (
        set()
        if adding
        else set(
            procurement.participating_demands.filter(pk__in=related(actor, m.PlanningDemand)).values_list(
                "pk", flat=True
            )
        )
    )
    if ids == current:
        return
    if previous_state not in {"PLANNED", "PREPARATION"}:
        raise ValidationError(_("Change participating demands before supplier selection."))
    if procurement.demand_id in ids:
        raise ValidationError(_("The lead demand cannot also be a participating demand."))
    added = m.PlanningDemand.objects.select_for_update().filter(pk__in=ids - current)
    if added.filter(state__in=["SATISFIED", "WITHDRAWN"]).exists():
        raise ValidationError(_("Reopen the demand before changing its proposed work."))


def select_option(actor, demand, option, reason):
    """Internal compatibility entry point; decisions always belong to an explicit solution."""

    if not option.solution_id:
        raise ValidationError(_("Choose the alternative in its planning solution."))
    if not option.solution.needs.filter(inventory_item=demand).exists():
        raise ValidationError(_("The solution does not address this demand."))
    return select_solution(actor, option.solution, option, reason)


def solution_snapshot(demand, *, option=None):
    if option is None:
        if isinstance(demand, m.PlanningSolution) and demand.state != "SELECTED":
            return {}
        option = demand.selected_option
    if not option:
        return {}
    return {
        "option_id": str(option.pk),
        "title": option.title,
        "approach": option.approach,
        "description": option.description,
        "benefit": option.expected_benefit,
        "risks": option.risks,
        "initial_cost": str(option.initial_cost),
        "annual_running_cost": str(option.annual_running_cost),
        "person_days": str(option.person_days),
        "assumptions": option.assumptions,
        "reason": demand.decision_reason,
        "decided_at": demand.decided_at.isoformat() if demand.decided_at else None,
        "migration_cost": str(option.migration_cost),
        "retirement_cost": str(option.retirement_cost),
        "partner": option.partner,
        "partnership_reference": option.partnership_reference,
        "partnership_commitments": option.partnership_commitments,
    }


def plan_solution_choices(revision, *, public=False, restricted=True):
    return payload(revision, public=public, restricted=restricted)


def proposed_need(demand):
    """The demand's newest need still in a cycle's hands — in its collection, or accepted (or merged)
    and awaiting or covered by a plan — or None once the demand may be proposed again: its newest
    need rejected, an unsent draft when its collection closed, or the demand reopened after an
    approved plan covered it (R17-PLAN-01)."""
    need = (
        demand.plan_entries.select_related("campaign__foundation__cycle", "merged_into")
        .order_by("-created_at")
        .first()
    )
    if need is None or need.state == "REJECTED":
        return None
    if need.state == "DRAFT" and need.campaign.state != "OPEN":
        # Unsent drafts stay outside the inventory when the collection closes (R17-PLAN-01).
        return None
    if need.state in {"ACCEPTED", "MERGED"} and demand.state == "OPEN":
        target = need.merged_into if need.state == "MERGED" and need.merged_into_id else need
        covered = (
            m.PlanningNeed.objects.filter(pk=target.pk)
            .filter(
                Q(planning_actions__plan_revision__state__in=["APPROVED", "SUPERSEDED"])
                | Q(planning_personnel_actions__plan_revision__state__in=["APPROVED", "SUPERSEDED"])
            )
            .exists()
        )
        if covered:
            return None
    return need


def proposed_need_message(actor, need):
    """Why the demand cannot be proposed again, naming its need only to who may see it (R17-PLAN-01)."""
    rows = (
        related(actor, m.PlanningNeed)
        .filter(pk=need.pk)
        .filter(~Q(visibility="RESTRICTED") | Q(requester=actor))
    )
    if rows.exists():
        return _("This demand is already proposed as need %(code)s of cycle %(cycle)s.") % {
            "code": need.code,
            "cycle": need.campaign.foundation.cycle.code,
        }
    return _("This demand is already proposed to a needs collection.")


@transaction.atomic
def adopt_demand(actor, demand, campaign, code):
    # Match the campaign -> need lock order of collection and triage.
    campaign = (
        m.PlanningNeedCampaign.objects.select_for_update()
        .select_related("foundation__cycle")
        .get(pk=campaign.pk)
    )
    demand = m.PlanningDemand.objects.select_for_update().get(pk=demand.pk)
    require(actor, demand)
    cycle = campaign.foundation.cycle
    planning_access.ensure_cycle_manager(actor, cycle, action="create")
    planning_access.ensure_need_campaign_collecting(campaign)
    if demand.state in {"SATISFIED", "WITHDRAWN"}:
        raise ValidationError(_("Reopen this demand before proposing another commitment."))
    if (
        cycle.scope != PlanningScope.INSTITUTIONAL
        and not cycle.covered_units.filter(pk=demand.unit_id).exists()
    ):
        raise ValidationError(_("The requesting unit is outside the campaign."))
    existing = m.PlanningNeed.objects.filter(campaign=campaign, inventory_item=demand).first()
    if existing:
        return existing
    need = proposed_need(demand)
    if need is not None and need.campaign_id != campaign.pk:
        raise ValidationError(proposed_need_message(actor, need))
    if not code.strip():
        raise ValidationError(_("Enter a need code for this campaign."))
    need = m.PlanningNeed.objects.create(
        campaign=campaign,
        inventory_item=demand,
        solution_snapshot={},
        code=code,
        unit=demand.unit,
        requester=actor,
        title=demand.title,
        category=demand.category,
        description=demand.description,
        justification=demand.justification,
        expected_outcome=demand.expected_outcome,
        visibility=demand.visibility,
    )
    if demand.service_id:
        need.services.add(demand.service)
    if demand.process_id:
        need.processes.add(demand.process)
    if demand.institutional_objective_id:
        versions = m.InstitutionalObjectiveVersion.objects.filter(
            objective_id=demand.institutional_objective_id,
            document_revision_id__in=m.PlanningGuidingDocument.objects.filter(
                foundation=campaign.foundation
            ).values("document_revision_id"),
        )
        if versions.count() == 1:
            m.PlanningNeedAlignment.objects.create(
                need=need,
                institutional_objective_version=versions.get(),
                rationale=demand.justification,
                visibility=demand.visibility,
            )
    if demand.triage == "PENDING":
        # Proposing it to planning is the triage decision: it no longer awaits triage.
        demand.triage = "PLANNING"
        demand.save()
        settle_requests(request_subject(demand))
    record_transition(
        demand, actor, "PROPOSED_TO_PLAN", metadata={"need": str(need.pk), "campaign": str(campaign.pk)}
    )
    notify(
        demand.requester,
        key=f"planning-demand-proposed:{need.pk}",
        title=format_lazy(gettext_lazy("Demand proposed to planning: {value0}"), value0=demand.title),
        message=format_lazy(
            gettext_lazy("Registered as need {value0} in cycle {value1}."),
            value0=need.code,
            value1=cycle.code,
        ),
        link=reverse("management:planning-value-detail", args=["needs", demand.pk]),
        actor=actor,
    )
    return need


DEMAND_STEPS = (
    gettext_lazy("Triage"),
    gettext_lazy("Needs collection"),
    gettext_lazy("Plan"),
    gettext_lazy("Verify outcome"),
)


def demand_next_action(demand, plan_entries, restricted_blocked=None, *, actor=None) -> dict:
    """Who acts next on the demand, for the workflow block its requester sees.

    ``restricted_blocked`` passes an already computed ``restricted_triage_blocked``; ``actor``, the
    reader, is told how to reach a collection when that is theirs to do."""
    step = _demand_step(demand, plan_entries, restricted_blocked, actor=actor)
    if demand.state in {"OPEN", "PLANNED"} and _unawarded_procurements(demand).exists():
        # Supplier selection ended with no lot awarded: it waits on a decision, not on bidders.
        step = {
            **step,
            "pending": [
                *step.get("pending", []),
                _(
                    "A procurement of this demand ended every lot without an award. Cancel it or register "
                    "a new procurement for the remaining scope."
                ),
            ],
        }
    return step


def _unawarded_procurements(demand):
    return (
        m.PlanningProcurement.objects.filter(
            Q(demand=demand) | Q(participating_demands=demand), state="SELECTION"
        )
        .filter(lots__isnull=False)
        .exclude(lots__state__in=["OPEN", "AWARDED"])
        .distinct()
    )


def _demand_step(demand, plan_entries, restricted_blocked=None, *, actor=None) -> dict:
    from core.forms import person_label

    managers = _("Planning managers of %(unit)s") % {"unit": demand.unit}
    if demand.state == "VERIFY":
        return {"action": _("Verify the outcome"), "responsible": person_label(demand.owner), "step": 4}
    if demand.state == "PLANNED":
        # An in-force action to execute with no project yet: that comes first (R10-PLAN-03).
        covered = m.PlanningAction.objects.filter(
            needs__inventory_item=demand,
            plan_revision__plan__kind__in=["TACTICAL", "CONSOLIDATED"],
            plan_revision__plan__current_revision=F("plan_revision"),
        )
        unlinked = list(
            covered.exclude(visibility=PlanningVisibility.RESTRICTED)
            .filter(project_links__isnull=True)
            .select_related("owner", "plan_revision__plan")
            .order_by("code")
            .distinct()
        )
        if not unlinked:
            # Only the strategy in force covers it yet: its solution is detailed in a tactical plan next
            # (R14-PLAN-02).
            # Restricted actions count as coverage too; the generic step names none of them.
            if not covered.exists() and (detail := _tactical_detail_step(demand, actor)):
                return detail
            return {
                "action": _("Deliver the plan actions; then verify the outcome"),
                "responsible": _("Owners of the plan actions"),
                "step": 3,
            }
        # The first action's execution page, for whoever may open it, and the actions' owners (R11-PLAN-03).
        step = {
            "action": _("Create or link a project for action %(code)s")
            % {"code": ", ".join(dict.fromkeys(action.code for action in unlinked))},
            "responsible": ", ".join(dict.fromkeys(person_label(action.owner) for action in unlinked)),
            "step": 3,
        }
        first = unlinked[0]
        if _scoped(actor, first.plan_revision.plan.cycle):
            step["action_url"] = reverse("management:planning-action-projects", args=[first.pk])
        return step
    if demand.state != "OPEN":
        return {"action": _("Demand closed"), "responsible": person_label(demand.owner), "step": 5}
    if plan_entries:
        return _need_step(demand, plan_entries[0], actor)
    if demand.triage == "PENDING":
        from core.localization import format_date

        if restricted_triage_blocked(demand) if restricted_blocked is None else restricted_blocked:
            return {
                "action": _("Review the owner and visibility before routing the restricted demand"),
                "responsible": restricted_demand_contacts(demand),
                "step": 1,
                "pending": [_("The planning coordination cannot read this restricted demand.")],
            }
        return {
            "action": _("Triage the demand"),
            # The people notify_triage told.
            "responsible": demand_coordination(demand, "execute"),
            "step": 1,
            "pending": [_("Awaiting triage since %(date)s") % {"date": format_date(demand.created_at)}],
        }
    if demand.triage == "PLANNING":
        step = {
            "action": _("Propose the demand to a needs collection"),
            "responsible": demand_coordination(demand),
            "step": 2,
        }
        message, links, responsible = collection_guidance(actor, demand) if actor else (None, [], None)
        if links:
            issue = Issue(message, url=links[0]["url"])
            issue.link_text = links[0]["text"]
            step["pending"] = [issue]
        if responsible:
            step["responsible"] = responsible
        return step
    if demand.triage == "EXISTING" and demand.triage_project_id:
        project = demand.triage_project
        if existing_initiative_completed(demand):
            return {
                "action": _("Project %(code)s is completed: move the demand to outcome verification")
                % {"code": project.code},
                "responsible": person_label(demand.owner),
                "step": 3,
            }
        return {
            "action": _("Follow project %(code)s; verify the outcome once it completes")
            % {"code": project.code},
            "responsible": person_label(project.manager),
            "step": 3,
        }
    if demand.triage == "DEFERRED":
        return {
            "action": _("Deferred: the demand returns to triage when a needs collection covering it opens"),
            "responsible": managers,
            "step": 2,
        }
    return {"action": _("Handle the demand as decided in the triage"), "responsible": managers, "step": 2}


def _scoped(actor, cycle):
    return bool(actor) and planning_access.scoped_planning_cycles(actor).filter(pk=cycle.pk).exists()


def _most_advanced(revisions):
    """Of the plan ``revisions`` in progress, the furthest towards approval — review before appraisal,
    drafts last, then the lowest plan code — the one whose next step the demand waits for
    (R16-PLAN-01)."""
    rank = {"REVIEW": 0, "APPRAISAL": 1, "DRAFT": 2, "RETURNED": 2}
    return min(revisions, key=lambda revision: (rank[revision.state], revision.plan.code), default=None)


def _need_step(demand, need, actor):
    """The next step of the demand's newest need in its collection, named as the needs list names it: its
    sender while it is to be sent, the cycle's coordination after (R14-PLAN-03); an accepted need then
    waits on the inventory's deliberation or on the plan revision answering it, whose recorder is named
    (R16-PLAN-01)."""
    from core.forms import person_label
    from governance.services.planning_workspace import cycle_url, managers

    campaign = need.campaign
    cycle = campaign.foundation.cycle
    values = {"code": need.code}
    if need.state in {"DRAFT", "RETURNED"} and campaign.state == "OPEN":
        step = {
            "action": _("Send need %(code)s to the collection") % values,
            "responsible": person_label(need.requester),
            "step": 2,
        }
    elif need.state == "SUBMITTED":
        step = {
            "action": _("Accept or return need %(code)s") % values,
            "responsible": demand_coordination(demand, cycles=[cycle]),
            "step": 2,
        }
    else:
        step = {
            "action": _("Assess the linked needs in the planning cycle"),
            "responsible": demand_coordination(demand, cycles=[cycle]),
            "step": 3,
        }
        # The accepted need waits on the cycle's strategic work: the inventory's consolidation and
        # deliberation, then the revision answering it, to finish or deliberate (R15-PLAN-01, R16-PLAN-01).
        if need.state == "ACCEPTED" and need.category != "PERSONNEL":
            foundation = campaign.foundation
            if foundation.state == "INVENTORY_REVIEW":
                step["action"] = _("Deliberate the needs inventory of cycle %(cycle)s") % {
                    "cycle": cycle.code
                }
                if foundation.decision_recorder_id:
                    step["responsible"] = person_label(foundation.decision_recorder)
            elif foundation.state != "READY":
                if campaign.state == "OPEN":
                    # Still collecting: closing the collection comes before consolidating it (R17 review).
                    step["action"] = _(
                        "Close the collection of cycle %(cycle)s, then consolidate and submit the needs inventory"
                    ) % {"cycle": cycle.code}
                else:
                    step["action"] = _("Consolidate and submit the needs inventory of cycle %(cycle)s") % {
                        "cycle": cycle.code
                    }
            else:
                revision = _most_advanced(
                    m.ICTPlanRevision.objects.filter(
                        plan__cycle=cycle,
                        plan__kind__in=["STRATEGIC", "CONSOLIDATED"],
                        foundation=campaign.foundation_id,
                        state__in=["DRAFT", "RETURNED", "APPRAISAL", "REVIEW"],
                    ).select_related("plan", "decision_recorder")
                )
                solved = revision is not None and need.solutions.filter(plan_revision=revision).exists()
                if revision and not solved and revision.state in {"DRAFT", "RETURNED"}:
                    step["action"] = _("Create the solution for need %(code)s") % values
                    # Only who may create the solution gets its form: a reader without that grant
                    # gets no link at all (R15-PLAN-01).
                    if actor and managers(actor, cycle, action="create"):
                        create = reverse("management:planning-value-create", args=["solutions"])
                        step["action_url"] = (
                            f"{create}?{urlencode({'revision': revision.pk, 'need': need.pk})}"
                        )
                    return step
                if solved:
                    detail = {"n": revision.revision, "plan": revision.plan.code}
                    if revision.state in {"DRAFT", "RETURNED"}:
                        step["action"] = (
                            _("Finish strategic revision %(n)s of %(plan)s and submit it for deliberation")
                            if revision.plan.kind == "STRATEGIC"
                            else _("Finish revision %(n)s of %(plan)s and submit it for deliberation")
                        ) % detail
                        if _scoped(actor, cycle):
                            step["action_url"] = cycle_url(cycle, "overview", revision=revision)
                    else:
                        step["action"] = (
                            _("Deliberate strategic revision %(n)s of %(plan)s")
                            if revision.plan.kind == "STRATEGIC"
                            else _("Deliberate revision %(n)s of %(plan)s")
                        ) % detail
                        if revision.decision_recorder_id:
                            step["responsible"] = person_label(revision.decision_recorder)
                        if _scoped(actor, cycle):
                            step["action_url"] = cycle_url(
                                cycle, "plan", revision=revision, section="approvals"
                            )
    if _scoped(actor, cycle) and "action_url" not in step:
        step["action_url"] = cycle_url(cycle, "needs", foundation=campaign.foundation_id) + f"#need-{need.pk}"
    return step


def _tactical_detail_step(demand, actor):
    """For a demand only the strategy in force covers: detail its chosen solution in the cycle's tactical
    plan, from the solution page while a tactical draft follows that strategy, else from the plan's card;
    once a draft details it, finish and submit that draft, then deliberate it."""
    from core.forms import person_label
    from governance.services.planning_workspace import cycle_url

    solution = (
        m.PlanningSolution.objects.filter(
            needs__inventory_item=demand,
            state="SELECTED",
            plan_revision__plan__kind="STRATEGIC",
            plan_revision__plan__current_revision=F("plan_revision"),
        )
        .exclude(visibility=PlanningVisibility.RESTRICTED)
        .select_related("plan_revision__plan__cycle")
        .order_by("code")
        .first()
    )
    if solution is None:
        return None
    cycle = solution.plan_revision.plan.cycle
    drafts = m.ICTPlanRevision.objects.filter(
        strategic_plan_revision=solution.plan_revision,
        plan__kind="TACTICAL",
        state__in=["DRAFT", "RETURNED"],
    )
    # In deliberation too: then the deliberation is what remains (R15-PLAN-02). With several tactical
    # plans detailing it, the most advanced leads: a draft must not hide one awaiting decision.
    detailed = _most_advanced(
        m.ICTPlanRevision.objects.filter(
            strategic_plan_revision=solution.plan_revision,
            plan__kind="TACTICAL",
            state__in=["DRAFT", "RETURNED", "APPRAISAL", "REVIEW"],
            planningsolutions__code=solution.code,
        ).select_related("plan", "decision_recorder")
    )
    values = {"n": detailed.revision, "plan": detailed.plan.code} if detailed else {"code": solution.code}
    if detailed and detailed.state in {"APPRAISAL", "REVIEW"}:
        step = {
            "action": _("Deliberate tactical revision %(n)s of %(plan)s") % values,
            "responsible": person_label(detailed.decision_recorder)
            if detailed.decision_recorder_id
            else demand_coordination(demand, cycles=[cycle]),
            "step": 3,
        }
    else:
        step = {
            "action": _("Finish tactical revision %(n)s of %(plan)s and submit it for deliberation") % values
            if detailed
            else _("Detail solution %(code)s in the tactical plan") % values,
            "responsible": demand_coordination(demand, cycles=[cycle]),
            "step": 3,
        }
    if _scoped(actor, cycle):
        tactical = cycle.plans.filter(kind="TACTICAL").order_by("code").first()
        if detailed and detailed.state in {"APPRAISAL", "REVIEW"}:
            step["action_url"] = cycle_url(cycle, "plan", revision=detailed, section="approvals")
        elif detailed:
            step["action_url"] = cycle_url(cycle, "overview", revision=detailed)
        elif drafts.exists() or tactical is None:
            step["action_url"] = reverse("management:planning-value-detail", args=["solutions", solution.pk])
        else:
            step["action_url"] = cycle_url(cycle, "overview", plan=tactical)
    return step


def restricted_demand_contacts(demand):
    """Name only existing owners/requesters who can read and update this demand."""
    from core.forms import person_label

    contacts = []
    for user in (demand.owner, demand.requester):
        if user is None or not user.is_active:
            continue
        try:
            require(user, demand, "update")
        except PermissionDenied:
            continue
        label = person_label(user)
        if label not in contacts:
            contacts.append(label)
    return ", ".join(contacts) or _("An authorized administrator must review the existing role assignments")


def restricted_triage_blocked(demand):
    """A read-only diagnosis; it never changes visibility or bypasses demand access."""
    if (
        demand.visibility != PlanningVisibility.RESTRICTED
        or demand.state != "OPEN"
        or demand.triage != "PENDING"
    ):
        return False
    handlers = demand_handlers(demand)[1]
    return bool(handlers) and not any(
        visible_demands(user).filter(pk=demand.pk).exists() for user in handlers
    )


def restricted_triage_demands(actor, rows=None):
    """Only diagnose demands this actor can already read, including older referrals."""
    accessible = visible_demands(actor)
    rows = accessible if rows is None else rows.filter(pk__in=accessible.values("pk"))
    candidates = rows.filter(visibility=PlanningVisibility.RESTRICTED, state="OPEN", triage="PENDING")
    # As restricted_triage_blocked, batched: handlers depend only on the unit, and each handler's
    # reach over the candidates is read once.
    by_unit = {}
    for demand in candidates.only("pk", "unit_id"):
        by_unit.setdefault(demand.unit_id, []).append(demand)
    readable = {}
    blocked = []
    for demands in by_unit.values():
        handlers = demand_handlers(demands[0])[1]
        for user in handlers:
            if user.pk not in readable:
                readable[user.pk] = set(
                    visible_demands(user).filter(pk__in=candidates.values("pk")).values_list("pk", flat=True)
                )
        blocked += [
            demand.pk
            for demand in demands
            if handlers and not any(demand.pk in readable[user.pk] for user in handlers)
        ]
    return rows.filter(pk__in=blocked)


def demand_coordination(demand, action="create", cycles=None):
    """Name ``demand_handlers``, or the coordination of ``cycles`` when given: the coordination of
    its cycles, else the unit's planning managers. The demand's author is not named as next."""
    from core.forms import person_label

    if cycles is None:
        cycles, users = demand_handlers(demand, action)
    else:
        users = cycle_coordination(cycles, action)
    if cycles:
        group = _("Coordination of cycle %(cycle)s") % {"cycle": ", ".join(cycle.code for cycle in cycles)}
    else:
        group = _("Planning managers of %(unit)s") % {"unit": demand.unit}
    # ponytail: the first five names, as planning_contacts.
    names = [person_label(user) for user in users if user.pk != demand.requester_id][:5]
    return f"{group}: {', '.join(names)}" if names else group


def adoption_cycles(actor, demand) -> list:
    """The cycles covering the demand's unit where the actor may propose it (adopt_demand's check)."""
    cycles = []
    for cycle in planning_access.covering_cycles({demand.unit_id}):
        try:
            planning_access.ensure_cycle_manager(actor, cycle, action="create")
        except PermissionDenied:
            continue
        cycles.append(cycle)
    return cycles


def collection_guidance(actor, demand):
    """Why ``actor`` has no open collection to propose the demand to, and the way forward, as
    ``(message, links, responsible)``; no message when one of theirs is open.
    ``responsible`` names who acts when it is not ``demand_coordination(demand)``. The adopt page
    and the demand's next action say the same (R6-PLAN-03)."""
    from governance.services.planning import (
        plan_revisions_in_progress,
        revision_in_progress_message,
        revision_reference,
    )
    from governance.services.planning_workspace import cycle_url

    cycles = adoption_cycles(actor, demand)
    campaigns = m.PlanningNeedCampaign.objects.filter(foundation__cycle__in=cycles)
    if open_cycles := [
        cycle for cycle in cycles if campaigns.filter(state="OPEN", foundation__cycle=cycle).exists()
    ]:
        # The reader proposes it there: their collecting cycle is next, not every cycle told of it.
        return None, [], demand_coordination(demand, cycles=open_cycles)
    covering = planning_access.covering_cycles({demand.unit_id})
    # Open, but in cycles the reader does not manage: their coordination is the alternative.
    collecting = collecting_cycles(covering)
    alternative = (
        " "
        + _("Alternatively, the coordination of the open collection can propose it. Ask: %(names)s.")
        % {"names": demand_coordination(demand, cycles=collecting)}
        if collecting
        else ""
    )
    if draft := campaigns.filter(state="DRAFT").select_related("foundation__cycle").first():
        # The reader coordinates that cycle: opening its collection comes first (R7-PLAN-02).
        cycle = draft.foundation.cycle
        message = _("The collection of your cycle %(cycle)s is a draft: open the collection.") % {
            "cycle": cycle.code
        }
        return (
            message + alternative,
            [
                {
                    "url": cycle_url(cycle, "needs", foundation=draft.foundation),
                    "label": _("Open collection"),
                    "text": message,
                }
            ],
            demand_coordination(demand, cycles=[cycle]),
        )
    # Mid-term, a new collection opens with the annual review of a cycle the reader coordinates, even
    # while another cycle collects (R6-PLAN-03, R8-PLAN-01).
    if cycle := review_cycle(cycles):
        # Its plan revisions in progress come first: the annual review refuses to start (R9-PLAN-01).
        if pending := list(plan_revisions_in_progress(cycle)):
            return (
                " ".join(revision_in_progress_message(revision) for revision in pending) + alternative,
                [
                    {
                        "url": cycle_url(cycle, "plan", revision=revision, section="approvals"),
                        "label": f"{revision.plan.code} · {_('Review and submit')}",
                        # Only the revision is the link, not the alternative after it (R10-PLAN-03).
                        "text": revision_reference(revision),
                    }
                    for revision in pending
                ],
                demand_coordination(demand, cycles=[cycle]),
            )
        message = (
            _(
                "No collection is open in your cycle %(cycle)s: start its annual review to open a new collection."
            )
            if collecting
            else _("No collection is open: start the annual review of %(cycle)s to open a new collection.")
        ) % {"cycle": cycle.code}
        return (
            message + alternative,
            [
                {
                    "url": reverse("management:planning-clone-annual", args=[cycle.pk]),
                    "label": _("Annual review"),
                    "text": message,
                }
            ],
            demand_coordination(demand, cycles=[cycle]),
        )
    if collecting:
        return (
            _("Only the cycle coordination can propose the demand to the open collection. Ask: %(names)s.")
            % {"names": demand_coordination(demand, cycles=collecting)},
            [],
            # The cycles the guidance names, not the wider set triage tells (R8 review I1).
            demand_coordination(demand, cycles=collecting),
        )
    return (
        _("No needs collection is open. Ask the coordination of cycle %(cycle)s.")
        % {"cycle": ", ".join(cycle.code for cycle in cycles or covering) or "—"},
        [],
        None,
    )


def can_refer(actor, source, field):
    """Match refer_source's visibility, existing-need and creation checks."""
    from governance.services.service_management import visible as service_visible

    queryset = (
        service_visible(actor, type(source))
        if field == "source_improvement"
        else related(actor, type(source))
    )
    if not queryset.filter(pk=source.pk).exists():
        return False
    closed = {"state__in": ["SATISFIED", "WITHDRAWN"]} if field == "source_contract" else {}
    if visible_demands(actor).filter(**{field: source}).exclude(**closed).exists():
        return True
    if m.PlanningDemand.objects.filter(**{field: source}).exclude(**closed).exists():
        return False
    if field == "source_improvement" and source.effective is True:
        return False  # a verified improvement has nothing left to ask planning for
    subject = source.demand or source.benefit if field == "source_result" else source
    unit_id = subject.program.unit_id if field == "source_finding" else getattr(subject, "unit_id", None)
    if unit_id is None:
        return False
    return any(
        has_action_capability(actor, capability, "create", unit_id=str(unit_id))
        for capability in (CapabilityCode.PLANNING_MANAGE, CapabilityCode.PLANNING_CONTRIBUTE)
    )


def can_refer_decision(actor, decision):
    return can_refer(actor, decision, "source_decision")


@transaction.atomic
def refer_source(actor, kind, pk):
    from compliance.models import ComplianceFinding
    from governance.services.architecture import lock
    from integrations.operational_models import OperationalRecord

    lock()
    lock_graph()
    from governance.services.service_management import visible as service_visible

    sources = {
        "improvement": (m.ServiceImprovement, "source_improvement"),
        "risk": (m.GovernanceRisk, "source_risk"),
        "decision": (m.GovernanceDecision, "source_decision"),
        "operation": (OperationalRecord, "source_operation"),
        "finding": (ComplianceFinding, "source_finding"),
        "contract": (m.Contract, "source_contract"),
        "result": (m.PlanningResultReview, "source_result"),
    }
    if kind not in sources:
        raise ValidationError(_("Unknown demand source."))
    model, field = sources[kind]
    queryset = service_visible(actor, model) if kind == "improvement" else related(actor, model)
    if not queryset.filter(pk=pk).exists():
        raise model.DoesNotExist
    source = model.objects.select_for_update().get(pk=pk)
    if not queryset.filter(pk=source.pk).exists():
        raise model.DoesNotExist
    subject = source.demand or source.benefit if kind == "result" else source
    unit = subject.program.unit if kind == "finding" else subject.unit
    if unit is None:
        raise ValidationError(_("A demand requires an organizational unit."))
    source_owner = getattr(subject, "owner", None)
    owner = source_owner if source_owner is not None and source_owner.is_active else actor
    title = str(getattr(subject, "title", "") or subject)
    # Contracts renew repeatedly, so a closed demand does not stand for the next renewal.
    closed = {"state__in": ["SATISFIED", "WITHDRAWN"]} if kind == "contract" else {}
    existing = visible_demands(actor).filter(**{field: source}).exclude(**closed).first()
    if existing:
        return existing
    if kind == "improvement" and source.effective is True:
        raise ValidationError(_("A verified improvement needs no demand."))
    if m.PlanningDemand.objects.filter(**{field: source}).exclude(**closed).exists():
        raise PermissionDenied(
            _("This source already has a demand you cannot see. Ask the planning managers of %(unit)s.")
            % {"unit": unit}
        )
    justification = getattr(source, "analysis", "") or getattr(subject, "rationale", "") or title
    if kind == "contract":
        from core.localization import format_date, format_money

        # What a renewal decision weighs: when the term ends, what it costs, what was decided.
        justification = _(
            "Contract %(contract)s: term ends on %(end)s; current value %(value)s; renewal decision: %(decision)s."
        ) % {
            "contract": source.display_number,
            "end": format_date(source.current_end_date),
            "value": format_money(source.current_value) if source.current_value is not None else "—",
            "decision": source.get_renewal_decision_display(),
        }
    demand = m.PlanningDemand(
        unit=unit,
        owner=owner,
        requester=actor,
        title=title,
        category="CONTRACTING" if kind == "contract" else "OTHER",
        description=getattr(subject, "description", "")
        or getattr(subject, "decision", "")
        or getattr(subject, "object", "")
        or title,
        justification=justification,
        expected_outcome=getattr(subject, "expected_result", "")
        or getattr(subject, "recommendation", "")
        or title,
        # Triage needs the unit's planning managers to see it; only a restricted subject stays restricted.
        visibility=PlanningVisibility.RESTRICTED
        if getattr(subject, "visibility", "") == PlanningVisibility.RESTRICTED
        else PlanningVisibility.INTERNAL,
        **{field: source},
    )
    require(actor, demand, "create")
    demand.save()
    record_transition(demand, actor, "SOURCE_REFERRED", metadata={"source": str(source.pk), "kind": kind})
    notify_triage(demand, actor)
    if kind == "contract":
        from governance.services.contracts import renewal_demand_registered

        renewal_demand_registered(source, demand, actor)
    return demand


@transaction.atomic
def transition_demand(actor, demand, state, reason):
    from governance.services import architecture, planning_assurance

    architecture.lock()
    demand = m.PlanningDemand.objects.select_for_update().get(pk=demand.pk)
    require(actor, demand)
    if state not in {"OPEN", "VERIFY", "WITHDRAWN"} or not reason.strip():
        raise ValidationError(_("Choose reopen, verify or withdraw and explain the reason."))
    if (
        state == "WITHDRAWN"
        and m.PlanningProcurement.objects.filter(Q(demand=demand) | Q(participating_demands=demand))
        .exclude(state__in=["CONTRACTED", "CANCELLED"])
        .exists()
    ):
        raise ValidationError(_("Conclude or cancel the procurement of this demand before withdrawing it."))
    if (
        state == "VERIFY"
        and not demand.plan_entries.filter(planning_actions__plan_revision__state="APPROVED").exists()
        and not (
            demand.triage in {"OPERATION", "IMPROVEMENT"}
            and demand.triage_task_id
            and demand.triage_task.status == TaskStatus.DONE
            and demand.operational_benefit_id
            and demand.operational_benefit.handover_evidence.strip()
        )
        and not existing_initiative_completed(demand)
    ):
        raise ValidationError(_("Outcome verification requires an approved planning commitment."))
    if state == "VERIFY" and (issues := planning_assurance.delivery_issues(demand)):
        raise ValidationError(issues)
    demand.state = state
    demand.save()
    record_transition(demand, actor, "DEMAND_" + state, metadata={"reason": reason})
    return demand


@transaction.atomic
def review_result(actor, subject, measurement, outcome, analysis, next_review=None):
    lock_graph()
    subject = type(subject).objects.select_for_update().get(pk=subject.pk)
    if isinstance(subject, m.PlanningDemand):
        require(actor, subject)
        if subject.state not in {"VERIFY", "SATISFIED"}:
            raise ValidationError(_("Mark the demand ready for outcome verification first."))
    else:
        from governance.services.service_management import require as service_require

        service_require(actor, subject, "update")
        if not subject.handover_evidence.strip() or subject.target_value is None:
            raise ValidationError(_("Record the benefit target and operational acceptance first."))
    if actor.pk != subject.owner_id:
        raise PermissionDenied(_("The accountable outcome owner must verify the result."))
    measurement = m.IndicatorMeasurement.objects.select_for_update().get(
        pk=measurement.pk, pk__in=related(actor, m.IndicatorMeasurement).values("pk")
    )
    if measurement.state != "APPROVED" or not analysis.strip():
        raise ValidationError(_("Use approved measurement evidence and explain the observed outcome."))
    target = None
    direction = measurement.indicator.direction
    if isinstance(subject, m.ServiceBenefit):
        if measurement.indicator_id != subject.indicator_id:
            raise ValidationError(_("The measurement must use the benefit indicator."))
        target = subject.target_value
    else:
        commitments = demand_indicator_commitments(subject).filter(
            indicator=measurement.indicator,
            plan_revision__start_date__lte=measurement.period_end,
        )
        commitments = planning_access.visible_indicator_commitments(commitments, actor)
        targets = {(item.target_value, item.definition_snapshot["direction"]["code"]) for item in commitments}
        if not targets and subject.operational_benefit_id:
            benefit = subject.operational_benefit
            if (
                benefit.indicator_id == measurement.indicator_id
                and benefit.target_value is not None
                and benefit.handover_evidence.strip()
                and benefit.service_id == subject.triage_service_id
                and related(actor, m.ServiceBenefit).filter(pk=benefit.pk).exists()
            ):
                targets.add((benefit.target_value, benefit.indicator.direction))
        if len(targets) != 1:
            raise ValidationError(
                _("Select a measurement with one unambiguous target in this demand's approved commitments.")
            )
        target, direction = targets.pop()
    actual = measurement.actual_value
    met = evaluate(direction, actual, target) == MET
    if outcome == "MET" and not met:
        raise ValidationError(_("The approved measurement has not reached the committed target."))
    if outcome != "MET" and not next_review:
        raise ValidationError(_("Schedule a follow-up for an outcome that is not achieved."))
    if next_review and next_review <= timezone.localdate():
        raise ValidationError(_("The next review must be in the future."))
    review = m.PlanningResultReview.objects.create(
        demand=subject if isinstance(subject, m.PlanningDemand) else None,
        benefit=subject if isinstance(subject, m.ServiceBenefit) else None,
        measurement=measurement,
        outcome=outcome,
        analysis=analysis.strip(),
        next_review=next_review,
        reviewed_by=actor,
        snapshot={
            "indicator": measurement.indicator.code,
            "actual": str(actual),
            "target": str(target),
            "direction": direction,
            "period_end": str(measurement.period_end),
            "evidence": measurement.evidence_url,
        },
    )
    if isinstance(subject, m.PlanningDemand):
        subject.state = "SATISFIED" if outcome_complete(subject) else "VERIFY"
        subject.save()
    record_transition(
        subject, actor, "OUTCOME_REVIEWED", metadata={"review": str(review.pk), "outcome": outcome}
    )
    return review


def demand_indicator_commitments(demand):
    """Approved indicator commitments tied to a demand, including via an existing initiative."""
    filter_q = Q(goals__actions__needs__inventory_item=demand) | Q(
        goals__contributing_actions__needs__inventory_item=demand
    )
    if demand.triage == "EXISTING" and demand.triage_project_id:
        action_ids = m.successor_action_ids(
            m.PlanningAction.objects.filter(project_links__project_id=demand.triage_project_id).values_list(
                "pk", flat=True
            )
        )
        filter_q |= Q(goals__actions__pk__in=action_ids) | Q(goals__contributing_actions__pk__in=action_ids)
    return m.PlanningIndicatorCommitment.objects.filter(filter_q, plan_revision__state="APPROVED").distinct()


def _operational_benefit_eligible(actor, subject, indicator_id):
    if not subject.operational_benefit_id:
        return False
    benefit = subject.operational_benefit
    return bool(
        benefit.indicator_id == indicator_id
        and benefit.target_value is not None
        and benefit.handover_evidence.strip()
        and benefit.service_id == subject.triage_service_id
        and related(actor, m.ServiceBenefit).filter(pk=benefit.pk).exists()
    )


def eligible_review_measurements(actor, subject=None):
    """Approved measurements eligible for a result review of ``subject``."""
    base = related(actor, m.IndicatorMeasurement).select_related("indicator")
    if subject is None:
        return base
    if isinstance(subject, m.ServiceBenefit):
        return base.filter(indicator_id=subject.indicator_id)
    commitments = list(
        planning_access.visible_indicator_commitments(
            demand_indicator_commitments(subject), actor
        ).select_related("plan_revision")
    )
    indicator_ids = {item.indicator_id for item in commitments}
    if subject.operational_benefit_id:
        indicator_ids.add(subject.operational_benefit.indicator_id)
    if not indicator_ids:
        return base.none()
    candidates = list(base.filter(indicator_id__in=indicator_ids))
    eligible_ids = []
    for measurement in candidates:
        targets = {
            (item.target_value, item.definition_snapshot["direction"]["code"])
            for item in commitments
            if item.indicator_id == measurement.indicator_id
            and item.plan_revision.start_date <= measurement.period_end
        }
        if not targets and _operational_benefit_eligible(actor, subject, measurement.indicator_id):
            eligible_ids.append(measurement.pk)
        elif len(targets) == 1:
            eligible_ids.append(measurement.pk)
    if not eligible_ids:
        return base.none()
    return base.filter(pk__in=eligible_ids)


def outcome_complete(subject):
    required = demand_indicator_commitments(subject)
    latest = {}
    for evidence in subject.result_reviews.select_related("measurement").order_by("-created_at", "-pk"):
        latest.setdefault(evidence.measurement.indicator_id, evidence)
    if not required and subject.operational_benefit_id:
        benefit = subject.operational_benefit
        evidence = latest.get(benefit.indicator_id)
        return bool(
            evidence
            and evidence.outcome == "MET"
            and evidence.measurement.state == "APPROVED"
            and benefit.target_value is not None
            and Decimal(evidence.snapshot["target"]) == benefit.target_value
            and evidence.snapshot["direction"] == benefit.indicator.direction
        )
    complete = bool(required)
    for commitment in required:
        evidence = latest.get(commitment.indicator_id)
        complete = complete and bool(
            evidence
            and evidence.outcome == "MET"
            and evidence.measurement.state == "APPROVED"
            and Decimal(evidence.snapshot["target"]) == commitment.target_value
            and evidence.snapshot["direction"] == commitment.definition_snapshot["direction"]["code"]
            and evidence.measurement.period_end >= commitment.plan_revision.start_date
        )
    return complete


def lock_plan_demands(revision):
    return list(
        m.PlanningDemand.objects.select_for_update()
        .filter(
            pk__in=m.PlanningNeed.objects.filter(pk__in=planning_access.covered_needs(revision)).values(
                "inventory_item_id"
            )
        )
        .order_by("pk")
    )


def mark_plan_demands(revision):
    for demand in lock_plan_demands(revision):
        if demand.state == "OPEN" or demand.state == "SATISFIED" and not outcome_complete(demand):
            demand.state = "PLANNED"
            demand.save(update_fields=["state", "updated_at"])
        if demand.state == "PLANNED":
            notify(
                demand.requester,
                # Once per cycle: its strategic and tactical plans, and each new revision, cover it again.
                key=f"planning-demand-planned:{demand.pk}:{revision.plan.cycle_id}",
                title=format_lazy(
                    gettext_lazy("Demand included in an approved plan: {value0}"), value0=demand.title
                ),
                message=f"{revision.plan.code} — {revision.plan.title}",
                link=reverse("management:planning-value-detail", args=["needs", demand.pk]),
            )


def revision_lineages(items, *, grouped=True):
    """One row per plan action or solution of a plan, which each revision copies (R3-PLAN-07, R4-PLAN-05).

    Yields its version in force, else its open draft; the open draft beside the version in force; and the
    superseded and discarded copies, for the row's history. Ungrouped, every copy is its own row.
    """
    lineages = {}
    for item in items:
        key = (item.plan_revision.plan_id, item.code) if grouped else item.pk
        lineages.setdefault(key, []).append(item)
    open_states = {"DRAFT", "RETURNED", "APPRAISAL", "REVIEW"}
    for copies in lineages.values():
        copies.sort(key=lambda item: item.plan_revision.revision)
        current = next(
            (item for item in copies if item.plan_revision_id == item.plan_revision.plan.current_revision_id),
            None,
        )
        draft = next((item for item in copies if item.plan_revision.state in open_states), None)
        shown = current or draft or copies[-1]
        yield (
            shown,
            (draft if draft is not shown else None),
            [item for item in copies if item not in {shown, draft}],
        )


def traceability(actor, demand, *, grouped=True):
    """The plan actions serving a demand. Grouped, one row per action of a plan (the page); otherwise one
    row per revision's copy (the API contract)."""
    from governance.service_management_api import related_queryset
    from work.permissions import project_queryset_for_user

    require(actor, demand, "read")
    actions = (
        related_queryset(actor, m.PlanningAction)
        .filter(needs__inventory_item=demand)
        .distinct()
        .select_related(
            "plan_revision__plan",
            "goal__strategic_objective",
            "operational_objective__tactical_objective__strategic_objective",
            "execution_unit",
        )
    )
    projects = project_queryset_for_user(actor)
    # Where its projects are created or linked, for whoever may open it (R10-PLAN-03).
    execution_cycles = set(planning_access.scoped_planning_cycles(actor).values_list("pk", flat=True))
    rows = []

    def shown(item, restricted):
        return item if item and (restricted or item.visibility != "RESTRICTED") else None

    for action, draft, history in revision_lineages(actions, grouped=grouped):
        links = projects.filter(planning_action_links__action=action).distinct()
        updates = m.official_action_updates(action.progress_updates)
        restricted = planning_access.can_view_cycle(actor, action.plan_revision.plan.cycle, restricted=True)
        rows.append(
            {
                "draft": draft,
                "history": history,
                "action": action,
                "goal": shown(action.goal, restricted),
                "operational_objective": shown(action.operational_objective, restricted),
                "objective": shown(action.strategic_objective, restricted),
                "projects": list(links),
                "official": updates.first(),
                "url": reverse("management:planning-action-projects", args=[action.pk])
                if action.plan_revision.plan.cycle_id in execution_cycles
                and (restricted or action.visibility != "RESTRICTED")
                else planning_access._planning_cycle_link(
                    action.plan_revision.plan.cycle_id, "plan", revision=action.plan_revision_id
                ),
            }
        )
    return rows


def resource_position(revision, *, public=False, restricted=True):
    rows = []
    for envelope in planning_access._visible(
        m.PlanningResourceEnvelope.objects.filter(plan_revision=revision).select_related("unit"),
        public=public,
        restricted=restricted,
    ):
        actions = planning_access._visible(
            m.PlanningAction.objects.filter(plan_revision=revision, execution_unit=envelope.unit),
            public=public,
            restricted=restricted,
        )
        budgets = planning_access._visible(
            m.PlanningBudgetItem.objects.filter(
                plan_revision=revision, fiscal_year=envelope.fiscal_year, action__in=actions
            ),
            public=public,
            restricted=restricted,
        )
        total = budgets.aggregate(value=Sum("planned_amount"))["value"] or Decimal(0)
        # Capacity is charged in the planned start year; show this assumption explicitly.
        days = actions.filter(planned_start__year=envelope.fiscal_year).aggregate(
            value=Sum("estimated_person_days")
        )["value"] or Decimal(0)
        available_days = envelope.available_person_days - envelope.operating_person_days
        # Other currently approved plans consume the same annual team capacity.
        # Superseded revisions of this plan are replaced, never counted twice.
        shared_days = Decimal(0)
        if not public and restricted:
            others = m.PlanningAction.objects.filter(
                execution_unit=envelope.unit,
                planned_start__year=envelope.fiscal_year,
                plan_revision__state="APPROVED",
                plan_revision__plan__current_revision_id=F("plan_revision_id"),
            ).exclude(plan_revision__plan_id=revision.plan_id)
            # Each lineage counts once (R6-PLAN-02). A strategic macro-action is the authorized envelope of
            # the tactical actions detailing it: those details never count beside it, and a macro-action
            # this plan details is already counted in this plan's own actions.
            others = others.filter(strategic_action__isnull=True).exclude(
                pk__in=m.PlanningAction.objects.filter(
                    plan_revision=revision, strategic_action__isnull=False
                ).values("strategic_action_id")
            )
            shared_days = others.aggregate(value=Sum("estimated_person_days"))["value"] or Decimal(0)
        incomplete = (
            actions.filter(
                planned_start__year=envelope.fiscal_year, estimated_person_days__isnull=True
            ).exists()
            or planning_access._visible(
                m.PlanningBudgetItem.objects.filter(
                    plan_revision=revision, fiscal_year=envelope.fiscal_year, action__isnull=True
                ),
                public=public,
                restricted=restricted,
            ).exists()
        )
        rows.append(
            {
                "unit": envelope.unit.code,
                "year": envelope.fiscal_year,
                "budget": envelope.available_budget,
                "allocated_budget": total,
                "budget_remaining": envelope.available_budget - total,
                "capacity": available_days,
                "allocated_days": days,
                "other_approved_days": shared_days,
                "days_remaining": available_days - days - shared_days,
                "overcommitted": total > envelope.available_budget or days + shared_days > available_days,
                "incomplete": incomplete,
                "assumptions": envelope.assumptions,
            }
        )
    return rows


def ensure_inventory_entry(need):
    """Called only after the existing campaign contribution checks have passed."""
    if not need.inventory_item_id:
        objective = need.institutional_alignments.select_related("institutional_objective_version").first()
        demand = m.PlanningDemand.objects.create(
            unit=need.unit,
            owner=need.requester,
            requester=need.requester,
            title=need.title,
            category=need.category,
            description=need.description,
            justification=need.justification,
            expected_outcome=need.expected_outcome,
            visibility=need.visibility,
            institutional_objective_id=objective.institutional_objective_version.objective_id
            if objective
            else None,
        )
        need.inventory_item = demand
    demand = m.PlanningDemand.objects.select_for_update().get(pk=need.inventory_item_id)
    need.solution_snapshot = {}
    need.save(update_fields=["inventory_item", "solution_snapshot", "updated_at"])


def execution_evidence(actor, action, *, projects=None, visible_tasks=None):
    from work.models import ProjectCost, TaskTimeEntry
    from work.permissions import can_view_project_detail, task_queryset_for_user
    from work.planning import project_references

    projects = list(project_references(action, actor)) if projects is None else list(projects)
    detailed = {project.pk for project in projects if can_view_project_detail(actor, project)}
    costs, hours = {}, {}
    if detailed:
        costs = dict(
            ProjectCost.objects.filter(project_id__in=detailed)
            .values("project_id")
            .annotate(total=Sum("actual"))
            .values_list("project_id", "total")
        )
        scoped_tasks = visible_tasks if visible_tasks is not None else task_queryset_for_user(actor)
        hours = dict(
            TaskTimeEntry.objects.filter(task__project_id__in=detailed, task__in=scoped_tasks)
            .values("task__project_id")
            .annotate(total=Sum("hours"))
            .values_list("task__project_id", "total")
        )
    evidence = []
    for project in projects:
        row = {
            "project": project,
            "progress": project.progress_percent,
            "actual_cost": None,
            "logged_person_days": None,
            "logged_hours": None,
        }
        if project.pk in detailed:
            row["actual_cost"] = costs.get(project.pk)
            logged = row["logged_hours"] = hours.get(project.pk)
            # Person-days of 8 hours, the unit tactical plan actions use for estimated effort.
            row["logged_person_days"] = round(logged / 8, 1) if logged else None
        evidence.append(row)
    # A project can fulfill several actions. These costs are evidence, never summed into a plan automatically.
    return evidence


def logged_effort(evidence, estimated_person_days) -> dict | None:
    """Person-days logged on an action's linked projects, against the action's estimate.
    Projects may serve several actions, so this is evidence, not the action's own effort."""
    hours = [row["logged_hours"] for row in evidence if row["logged_hours"]]
    if not hours:
        return None
    logged = sum(hours) / 8
    return {
        "logged": round(logged, 1),
        "estimated": estimated_person_days,
        "percent": round(logged * 100 / estimated_person_days) if estimated_person_days else None,
    }


def linked_project_progress(evidence) -> int | None:
    """Progress of an action's linked projects, weighted by each project's planned duration."""
    weighted = total = 0
    for row in evidence:
        project = row["project"]
        if row["progress"] is None:
            continue
        days = (
            (project.planned_end - project.planned_start).days + 1
            if project.planned_start and project.planned_end
            else 1
        )
        weight = max(days, 1)
        weighted += row["progress"] * weight
        total += weight
    return round(weighted / total) if total else None


def _lot_command(actor, lot, *, award=False):
    """Lock in the planning order (global, catalogs, procurement, lot) and authorize."""
    from governance.acquisition_models import AcquisitionCatalog, AcquisitionItem
    from governance.services import architecture

    architecture.lock()
    lock_graph()
    lot_items = list(AcquisitionItem.objects.filter(lot_id=lot.pk).select_related("original_item__version"))
    for catalog_id in sorted({str(item.original_item.version.catalog_id) for item in lot_items}):
        AcquisitionCatalog.objects.select_for_update().get(pk=catalog_id)
    procurement = m.PlanningProcurement.objects.select_for_update().get(pk=lot.procurement_id)
    lot = m.ProcurementLot.objects.select_for_update().get(pk=lot.pk)
    if not (award and awardable_lots(actor).filter(pk=lot.pk).exists()):
        require(actor, lot)
        if not has_action_capability(
            actor, CapabilityCode.PLANNING_MANAGE, "execute", unit_id=str(procurement.demand.unit_id)
        ):
            raise PermissionDenied
    if lot.state != "OPEN" or procurement.state in {"CONTRACTED", "CANCELLED"}:
        raise ValidationError(_("Preserve concluded lots as history."))
    return procurement, lot, lot_items


def _conclude_procurement(actor, procurement):
    states = set(procurement.lots.values_list("state", flat=True))
    if "OPEN" not in states and "AWARDED" in states:
        procurement.state = "CONTRACTED"
        procurement.save()
        record_transition(procurement, actor, "PROCUREMENT_CONTRACTED")


def award_unit_ids(procurement) -> set[str]:
    """Units whose contracts may receive the procurement's lots: the need units and those below them."""
    units = {procurement.demand.unit_id, *procurement.participating_demands.values_list("unit_id", flat=True)}
    return unit_tree().descendant_ids(unit for unit in units if unit)


def awardable_lots(actor):
    """Open lots under supplier selection that the contracts area may award without planning access.

    The award lands on a contract, so updating contracts in one of the procurement's award units is
    enough; the procurement itself stays with planning. Lots of a restricted demand are left to the
    actors who see that demand.
    """
    lots = m.ProcurementLot.objects.filter(state="OPEN", procurement__state="SELECTION")
    # A restricted demand stays with the readers it names, also during the award.
    lots = lots.filter(
        ~Q(procurement__demand__visibility="RESTRICTED")
        | Q(procurement__in=visible(actor, m.PlanningProcurement))
    )
    units = CapabilityGrants(actor).units(CapabilityCode.CONTRACTS_MANAGE, "update")
    if units is None:
        return lots
    # A contract unit lies at or below a need unit: match need units against these and their ancestors.
    tree = unit_tree()
    reach = units.union(*(tree.ancestor_ids(unit) for unit in units))
    return lots.filter(
        procurement__in=m.PlanningProcurement.objects.filter(
            Q(demand__unit_id__in=reach) | Q(participating_demands__unit_id__in=reach)
        )
    )


def award_contracts(actor, lot):
    """Open contracts the actor may update in the lot's award units: the award form's choices."""
    return scope_queryset(
        m.Contract.objects.filter(active=True, unit_id__in=award_unit_ids(lot.procurement))
        .exclude(status="CLOSED")
        .exclude(supplier__in=m.Supplier.objects.currently_blocked()),
        actor,
        roles=action_capability_candidates(CapabilityCode.CONTRACTS_MANAGE, "update"),
    )


@transaction.atomic
def award_lot(actor, lot, contract, reason, awarded_on=None):
    from governance.acquisition_models import AcquisitionItem
    from governance.services import acquisitions, planning_assurance

    procurement, lot, lot_items = _lot_command(actor, lot, award=True)
    if procurement.state != "SELECTION":
        raise ValidationError(_("Award lots during supplier selection."))
    if not reason.strip():
        raise ValidationError(_("A justification is required."))
    if awarded_on and awarded_on > timezone.localdate():
        raise ValidationError(_("The award date cannot be in the future."))
    if awarded_on and procurement.selection_started_on and awarded_on < procurement.selection_started_on:
        raise ValidationError(_("The award date cannot precede supplier selection."))
    if not current_availability().allows(("contracts-register",)):
        raise PermissionDenied(_("The contracts register is disabled."))
    contract = m.Contract.objects.select_for_update().get(pk=contract.pk)
    if not contract.active or contract.status == "CLOSED":
        raise ValidationError(_("Select an active contract."))
    contract.supplier.ensure_can_contract()
    if str(contract.unit_id) not in award_unit_ids(procurement):
        raise ValidationError(
            _("Select a contract of the procurement's demand units or the units below them.")
        )
    if not award_contracts(actor, lot).filter(pk=contract.pk).exists():
        raise PermissionDenied
    if lot_items:
        # Copying the classified items onto the contract is what needs the acquisition modules.
        acquisitions.parent_for(actor, "contract", contract.pk, write=True)
    planning_assurance.require_procurement(procurement)
    lot.state, lot.contract, lot.awarded_on = "AWARDED", contract, awarded_on or timezone.localdate()
    lot.save()
    for item in acquisitions.attach_current(lot_items):
        if not item.current_item or not item.current_item.selectable:
            raise ValidationError(_("Resolve the current classification of every lot item before the award."))
        acquisitions.save_item(
            actor,
            AcquisitionItem(),
            {
                "contract": contract,
                "planned_item": item,
                "original_item": item.current_item,
                "reference_date": lot.awarded_on,
                "description": item.description,
            },
        )
    contract.recalculate()
    _conclude_procurement(actor, procurement)
    record_transition(
        lot, actor, "PROCUREMENT_LOT_AWARD", metadata={"contract": str(contract.pk), "reason": reason}
    )
    return lot


@transaction.atomic
def close_lot(actor, lot, state, reason):
    procurement, lot, _items = _lot_command(actor, lot)
    if state not in {"FAILED", "DESERTED", "CANCELLED"}:
        raise ValidationError(_("Select how the lot was concluded."))
    if state != "CANCELLED" and procurement.state != "SELECTION":
        raise ValidationError(_("Only a lot under supplier selection can end without an award."))
    if not reason.strip():
        raise ValidationError(_("A justification is required."))
    lot.state = state
    lot.save()
    _conclude_procurement(actor, procurement)
    record_transition(lot, actor, "PROCUREMENT_LOT_CLOSE", metadata={"state": state, "reason": reason})
    return lot
