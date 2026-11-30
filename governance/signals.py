from __future__ import annotations

import logging

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.db import DEFAULT_DB_ALIAS, connections, transaction
from django.db.models import Q
from django.db.models.signals import m2m_changed, post_delete, post_migrate, post_save, pre_save
from django.dispatch import receiver
from django.utils.translation import gettext

from core.models import Position, RoleAssignment
from governance.models import (
    SERVICE_NODE_KIND,
    Application,
    ChangeAssessment,
    ChangeStatus,
    ConfigurationItem,
    Contract,
    ContractInstrument,
    ContractPerformanceReview,
    ExerciseOutcome,
    GovernanceBody,
    GuidingDocumentRevision,
    GuidingDocumentRevisionState,
    ICTPlanRevision,
    ICTPlanRevisionState,
    ICTStrategicObjectiveVersion,
    ITProcess,
    Lifecycle,
    MeasurementState,
    NodeKind,
    PlanningAction,
    PlanningCycle,
    PlanningGoal,
    PlanningNeed,
    PlanningNeedState,
    PlanningPersonnelAction,
    PlanningSolution,
    PlanningTacticalObjective,
    Product,
    Service,
    Supplier,
    TopologyEdge,
    TopologyNode,
    TopologyReachability,
)
from governance.services.topology import add_edge_to_closure, rebuild_closure, validate_edge

logger = logging.getLogger(__name__)


@receiver(post_save, sender=Service)
def sync_service_node(sender, instance: Service, raw=False, **kwargs) -> None:
    if raw:
        return
    TopologyNode.objects.update_or_create(
        service=instance,
        defaults={
            "kind": SERVICE_NODE_KIND[instance.service_type],
            "label": instance.name,
            "unit": instance.unit,
            "active": instance.lifecycle != Lifecycle.RETIRED,
        },
    )


@receiver(post_save, sender=Product)
@receiver(post_save, sender=Application)
@receiver(post_save, sender=ConfigurationItem)
def sync_portfolio_node(sender, instance, raw=False, **kwargs):
    if raw:
        return
    field, kind = {
        Product: ("product", NodeKind.PRODUCT),
        Application: ("application", NodeKind.APPLICATION),
        ConfigurationItem: ("configuration_item", NodeKind.CI),
    }[sender]
    TopologyNode.objects.update_or_create(
        **{field: instance},
        defaults={
            "kind": kind,
            "label": instance.name,
            "unit": instance.unit,
            "active": instance.lifecycle != Lifecycle.RETIRED,
        },
    )


@receiver(post_save, sender=ITProcess)
def sync_process_node(sender, instance: ITProcess, raw=False, **kwargs) -> None:
    if raw:
        return
    TopologyNode.objects.update_or_create(
        process=instance,
        defaults={
            "kind": NodeKind.IT_PROCESS,
            "label": f"{instance.code} — {instance.name}",
            "unit": instance.unit,
            "active": instance.lifecycle != Lifecycle.RETIRED,
        },
    )


@receiver(post_save, sender=Contract)
def sync_contract_node(sender, instance: Contract, raw=False, **kwargs) -> None:
    if raw:
        return
    TopologyNode.objects.update_or_create(
        contract=instance,
        defaults={
            "kind": NodeKind.CONTRACT,
            "label": gettext("Contract {value0}").format(value0=f"{instance.display_number}"),
            "unit": instance.unit,
            "active": instance.active,
        },
    )


@receiver(post_save, sender=Supplier)
def sync_supplier_node(sender, instance: Supplier, raw: bool = False, **kwargs) -> None:
    if raw:
        return
    TopologyNode.objects.update_or_create(
        supplier=instance,
        defaults={
            "kind": NodeKind.SUPPLIER,
            "label": instance.legal_name,
            # A blocked supplier still supports what it supplies (D13); only an inactive one is retired.
            "active": instance.status != "INACTIVE",
        },
    )


@receiver(post_save, sender=TopologyNode)
def ensure_self_reachability(sender, instance: TopologyNode, **kwargs) -> None:
    TopologyReachability.objects.get_or_create(ancestor=instance, descendant=instance, defaults={"depth": 0})


@receiver(pre_save, sender=TopologyEdge)
def enforce_edge_rules(sender, instance: TopologyEdge, raw=False, **kwargs) -> None:
    if raw:
        return
    instance._previous_endpoints = (
        None
        if instance._state.adding
        else TopologyEdge.objects.filter(pk=instance.pk).values_list("source_id", "target_id").first()
    )
    validate_edge(instance)


@receiver(post_save, sender=TopologyEdge)
def extend_reachability(sender, instance: TopologyEdge, created: bool, **kwargs) -> None:
    if created:
        add_edge_to_closure(instance)
        return
    previous = getattr(instance, "_previous_endpoints", None)
    if previous is not None and previous == (instance.source_id, instance.target_id):
        # Metadata-only edits (e.g. notes, relation label) do not alter graph reachability.
        return
    rebuild_closure()


@receiver(post_delete, sender=TopologyEdge)
def shrink_reachability(sender, **kwargs) -> None:
    rebuild_closure()


@receiver(post_delete, sender=TopologyNode)
def drop_node_reachability(sender, instance: TopologyNode, **kwargs) -> None:
    # Deleting the node's edges first rebuilt the closure while the node still existed.
    TopologyReachability.objects.filter(Q(ancestor_id=instance.pk) | Q(descendant_id=instance.pk)).delete()


@receiver(pre_save, sender=ContractInstrument)
def remember_instrument_contract(sender, instance: ContractInstrument, **kwargs) -> None:
    instance._previous_contract_id = (
        None
        if instance._state.adding
        else sender.objects.filter(pk=instance.pk).values_list("contract_id", flat=True).first()
    )


@receiver([post_save, post_delete], sender=ContractInstrument)
def refresh_contract_values(sender, instance: ContractInstrument, **kwargs) -> None:
    from work.project_services import lock_graph

    previous_id = getattr(instance, "_previous_contract_id", None)
    with transaction.atomic():
        # Re-read under the locks: recalculate() saves status-derived columns from the instance it holds,
        # and one loaded before a close committed would reopen the contract. A moved instrument must also
        # stop counting towards its previous contract.
        lock_graph()
        ids = {instance.contract_id, previous_id} - {None}
        for contract in Contract.objects.select_for_update().filter(pk__in=ids).order_by("pk"):
            contract.recalculate()
            if contract.pk == instance.contract_id:
                instance.contract = contract


@receiver(m2m_changed, sender=ChangeAssessment.target_nodes.through)
def protect_assessed_change_scope(sender, instance, action: str, reverse: bool, pk_set, **kwargs) -> None:
    if action not in {"pre_add", "pre_remove", "pre_clear"}:
        return
    changes = ChangeAssessment.objects.all()
    if reverse:
        changes = changes.filter(target_nodes=instance) if pk_set is None else changes.filter(pk__in=pk_set)
    else:
        changes = changes.filter(pk=instance.pk)
    states = changes.select_for_update().values_list("status", flat=True)
    if any(state not in {ChangeStatus.DRAFT, ChangeStatus.RETURNED} for state in states):
        raise ValidationError(gettext("The scope of an assessed change cannot change."))


@receiver(m2m_changed, sender=ContractPerformanceReview.measurements.through)
def protect_approved_review_measurements(
    sender, instance, action: str, reverse: bool, pk_set, **kwargs
) -> None:
    if action not in {"pre_add", "pre_remove", "pre_clear"}:
        return
    reviews = ContractPerformanceReview.objects.all()
    if reverse:
        reviews = reviews.filter(measurements=instance) if pk_set is None else reviews.filter(pk__in=pk_set)
    else:
        reviews = reviews.filter(pk=instance.pk)
    states = reviews.select_for_update().values_list("state", flat=True)
    if any(state in {MeasurementState.REVIEW, MeasurementState.APPROVED} for state in states):
        raise ValidationError(
            gettext("Measurements of a submitted or approved monitoring record are immutable.")
        )


@receiver(m2m_changed, sender=GuidingDocumentRevision.controls.through)
def protect_guiding_document_control_mapping(
    sender, instance, action: str, reverse: bool, pk_set, **kwargs
) -> None:
    if action not in {"pre_add", "pre_remove", "pre_clear"}:
        return
    revisions = GuidingDocumentRevision.objects.all()
    if reverse:
        revisions = revisions.filter(controls=instance) if pk_set is None else revisions.filter(pk__in=pk_set)
    else:
        revisions = revisions.filter(pk=instance.pk)
    states = revisions.order_by("pk").select_for_update(of=("self",)).values_list("state", flat=True)
    if any(
        state not in {GuidingDocumentRevisionState.DRAFT, GuidingDocumentRevisionState.RETURNED}
        for state in states
    ):
        raise ValidationError(gettext("The SCF mapping of a submitted review is unchangeable."))


@receiver(m2m_changed, sender=GovernanceBody.members.through)
def validate_governance_body_members(
    sender, instance: GovernanceBody, action: str, reverse: bool, pk_set, **kwargs
) -> None:
    if action != "pre_add" or reverse or not pk_set:
        return
    scope = Q(unit__isnull=True)
    if instance.unit_id:
        scope |= Q(unit_id=instance.unit_id)
    scoped_user_ids = RoleAssignment.objects.filter(scope, role__active=True).values("user_id")
    invalid = (
        get_user_model().objects.filter(pk__in=pk_set).exclude(Q(is_active=True) & Q(pk__in=scoped_user_ids))
    )
    if invalid.exists():
        raise ValidationError(gettext("All members must be active and act within the body's scope."))


def _protect_plan_content_mapping(instance, action: str, reverse: bool, **kwargs) -> None:
    if action not in {"pre_add", "pre_remove", "pre_clear"}:
        return
    if reverse:
        raise ValidationError(gettext("Edit these links from the draft of the plan."))
    if isinstance(instance, ICTStrategicObjectiveVersion):
        if not instance.plan_revision_id:
            return
    plan_revision_id = instance.plan_revision_id
    from work.project_services import lock_graph

    lock_graph()
    plan_state = (
        ICTPlanRevision.objects.select_for_update().values_list("state", flat=True).get(pk=plan_revision_id)
    )
    if plan_state not in {
        ICTPlanRevisionState.DRAFT,
        ICTPlanRevisionState.RETURNED,
    }:
        raise ValidationError(gettext("The links of a submitted draft are immutable."))
    if isinstance(instance, PlanningSolution) and action == "pre_add":
        from governance.services.planning_solutions import validate_links

        target = kwargs.get("model")
        chosen = target.objects.filter(pk__in=kwargs.get("pk_set") or set())
        validate_links(
            instance,
            list(instance.needs.all()) + list(chosen) if target is PlanningNeed else instance.needs.all(),
            list(instance.goals.all()) + list(chosen) if target is PlanningGoal else instance.goals.all(),
        )
    if isinstance(instance, PlanningAction) and action == "pre_add":
        chosen = kwargs.get("model").objects.filter(pk__in=kwargs.get("pk_set") or set())
        if instance.solution_id:
            relation = (
                instance.solution.needs
                if kwargs.get("model") is PlanningNeed
                else instance.solution.goals
                if kwargs.get("model") is PlanningGoal
                else None
            )
            if relation is not None and chosen.exclude(pk__in=relation.values("pk")).exists():
                raise ValidationError(gettext("Select needs and goals belonging to the action's solution."))
    if isinstance(instance, PlanningGoal) and action == "pre_add":
        chosen = instance.indicator_commitments.model.objects.filter(pk__in=kwargs.get("pk_set") or set())
        if chosen.exclude(plan_revision_id=instance.plan_revision_id, **instance.commitment_parent).exists():
            raise ValidationError(gettext("The goal indicators shall belong to the objective of the goal."))


for planning_sender in (
    PlanningSolution.needs.through,
    PlanningSolution.goals.through,
    PlanningAction.contributing_goals.through,
    ICTStrategicObjectiveVersion.services.through,
    ICTStrategicObjectiveVersion.products.through,
    ICTStrategicObjectiveVersion.applications.through,
    ICTStrategicObjectiveVersion.configuration_items.through,
    ICTStrategicObjectiveVersion.processes.through,
    PlanningGoal.indicator_commitments.through,
    PlanningTacticalObjective.programs.through,
    PlanningAction.needs.through,
    PlanningAction.services.through,
    PlanningAction.products.through,
    PlanningAction.applications.through,
    PlanningAction.configuration_items.through,
    PlanningAction.processes.through,
    PlanningAction.contracts.through,
    PlanningAction.governance_risks.through,
    PlanningAction.linked_indicators.through,
    PlanningPersonnelAction.needs.through,
):
    m2m_changed.connect(
        _protect_plan_content_mapping,
        sender=planning_sender,
        dispatch_uid=f"protect-planning-content-{planning_sender._meta.label_lower}",
    )


def _protect_need_mapping(instance, action: str, reverse: bool, **kwargs) -> None:
    if action not in {"pre_add", "pre_remove", "pre_clear"}:
        return
    if reverse:
        raise ValidationError(gettext("Edit these links from the need."))
    need_state = PlanningNeed.objects.values_list("state", flat=True).get(pk=instance.pk)
    if need_state not in {PlanningNeedState.DRAFT, PlanningNeedState.RETURNED}:
        raise ValidationError(gettext("The links of a submitted need are unchangeable."))


for need_sender in (
    PlanningNeed.services.through,
    PlanningNeed.products.through,
    PlanningNeed.applications.through,
    PlanningNeed.configuration_items.through,
    PlanningNeed.processes.through,
    PlanningNeed.contracts.through,
):
    m2m_changed.connect(
        _protect_need_mapping,
        sender=need_sender,
        dispatch_uid=f"protect-planning-need-{need_sender._meta.label_lower}",
    )


@receiver(m2m_changed, sender=PlanningCycle.covered_units.through)
def protect_planning_cycle_scope(
    sender, instance: PlanningCycle, action: str, reverse: bool, **kwargs
) -> None:
    if action not in {"pre_add", "pre_remove", "pre_clear"}:
        return
    if reverse:
        raise ValidationError(gettext("Edit the coverage from the planning cycle."))
    if instance.plans.exists():
        raise ValidationError(gettext("The range of the cycle is immutable after initializing the plans."))


@receiver(pre_save, sender="work.Project")
@receiver(pre_save, sender="governance.GovernanceRisk")
@receiver(pre_save, sender="governance.ContinuityExercise")
@receiver(pre_save, sender="governance.IndicatorMeasurement")
def enforce_planned_execution(sender, instance, raw=False, **kwargs):
    if raw:
        return
    from governance.services import pdca

    previous = sender.objects.filter(pk=instance.pk).first() if not instance._state.adding else None
    name = sender.__name__
    if (
        name == "Project"
        and instance.status == "ACTIVE"
        and (previous is None or previous.status not in {"ACTIVE", "PAUSED"})
    ):
        pdca.require_project(instance)
    elif (
        name == "GovernanceRisk"
        and instance.status == "TREATING"
        and (previous is None or previous.status != "TREATING")
    ):
        pdca.require_risk(instance)
    elif name == "ContinuityExercise" and instance.outcome not in {
        ExerciseOutcome.PLANNED,
        ExerciseOutcome.CANCELLED,
    }:
        if previous is None or previous.outcome == ExerciseOutcome.PLANNED:
            pdca.require_continuity(instance.plan)
    elif name == "IndicatorMeasurement" and instance.state in {"REVIEW", "APPROVED"}:
        if previous is None or previous.state in {"DRAFT", "RETURNED"}:
            pdca.require_indicator(instance.indicator, monitoring_period=instance.source_monitoring_period)


@receiver(post_migrate)
def ensure_builtin_processes(sender, using, plan=None, **kwargs):
    """Upgrades and restores: the built-in processes of a root unit that already has a head."""
    if sender.name != "governance" or any(backwards for _migration, backwards in plan or ()):
        return
    # ensure() writes through the default database; the schema is migrated whatever it meets.
    if (
        using != DEFAULT_DB_ALIAS
        or "governance_itprocess" not in connections[using].introspection.table_names()
    ):
        return
    from governance.services import builtin_processes

    try:
        builtin_processes.ensure()
    except Exception:
        logger.exception("Built-in processes not created; they are created when a root unit's head is saved.")


@receiver(post_save, sender=Position)
def ensure_builtin_processes_for_head(sender, instance, raw=False, **kwargs):
    """A root unit that gets a head gets the built-in processes, after the assignment commits."""
    if raw or instance.leadership != "HEAD" or not instance.occupant_id or instance.unit.parent_id:
        return
    from governance.services import builtin_processes

    transaction.on_commit(builtin_processes.ensure, robust=True)


@receiver(post_migrate)
def ensure_institutional_risk_program(sender, using, apps=None, **kwargs):
    if sender.name != "governance":
        return
    if apps is None:
        from django.apps import apps

    if "governance_riskmanagementprogram" not in connections[using].introspection.table_names():
        return
    try:
        model = apps.get_model("governance", "RiskManagementProgram")
    except LookupError:
        return  # The program does not exist in historical migration states.
    model.objects.using(using).get_or_create(code="RISCOS-TI")
