from uuid import UUID

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from django.utils.translation import gettext

from core.models import CapabilityCode
from core.permissions import has_action_capability
from governance.models import (
    Application,
    ConfigurationItem,
    ITProcess,
    Lifecycle,
    Product,
    PublishedSnapshot,
    Service,
    TopologyEdge,
)

LIFECYCLE_TRANSITIONS = {
    Lifecycle.PLANNED: (Lifecycle.ACTIVE, Lifecycle.RETIRED),
    Lifecycle.ACTIVE: (Lifecycle.SUSPENDED, Lifecycle.RETIRING, Lifecycle.RETIRED),
    Lifecycle.SUSPENDED: (Lifecycle.ACTIVE, Lifecycle.RETIRING),
    Lifecycle.RETIRING: (Lifecycle.ACTIVE, Lifecycle.RETIRED),
    Lifecycle.RETIRED: (Lifecycle.PLANNED,),
}
# A process comes into force only by adopting a version (owner or release), and retires after
# being announced as retiring.
PROCESS_TRANSITIONS = {
    Lifecycle.PLANNED: (Lifecycle.RETIRED,),
    Lifecycle.ACTIVE: (Lifecycle.SUSPENDED, Lifecycle.RETIRING),
    Lifecycle.SUSPENDED: (Lifecycle.ACTIVE, Lifecycle.RETIRING),
    Lifecycle.RETIRING: (Lifecycle.ACTIVE, Lifecycle.RETIRED),
    Lifecycle.RETIRED: (Lifecycle.PLANNED,),
}
LIFECYCLE_CAPABILITIES = {
    Service: CapabilityCode.SERVICES_MANAGE,
    Product: CapabilityCode.PRODUCTS_MANAGE,
    Application: CapabilityCode.APPLICATIONS_MANAGE,
    ConfigurationItem: CapabilityCode.CONFIGURATION_ITEMS_MANAGE,
    ITProcess: CapabilityCode.PROCESSES_MANAGE,
}


# A built-in process (``ITProcess.builtin``) stays in the catalog: it is suspended at most.
BUILTIN_PROCESS_TRANSITIONS = {
    state: tuple(target for target in targets if target not in {Lifecycle.RETIRING, Lifecycle.RETIRED})
    for state, targets in PROCESS_TRANSITIONS.items()
}


def lifecycle_transitions(item) -> dict:
    if not isinstance(item, ITProcess):
        return LIFECYCLE_TRANSITIONS
    return BUILTIN_PROCESS_TRANSITIONS if item.builtin else PROCESS_TRANSITIONS


def retirement_changes(process):
    """Implemented normal changes whose scope covers the process: what authorizes retiring a critical one."""
    from governance.models import ChangeAssessment, ChangeStatus

    return ChangeAssessment.objects.filter(
        operational_class="NORMAL",
        status=ChangeStatus.IMPLEMENTED,
        target_nodes__process=process,
    ).order_by("-decision_at")


def lifecycle_reason_required(current, target) -> bool:
    return target in {Lifecycle.SUSPENDED, Lifecycle.RETIRING, Lifecycle.RETIRED} or (
        current == Lifecycle.RETIRED
    )


def retirement_blockers(item) -> list[str]:
    """Records that still depend on a catalogue item and must end before it retires."""
    from work.models import TERMINAL_PROJECT_STATUSES

    blockers = []
    projects = getattr(item, "projects", None)
    if projects is not None and projects.exclude(status__in=TERMINAL_PROJECT_STATUSES).exists():
        blockers.append(gettext("projects in progress"))
    node = getattr(item, "topology_node", None)
    if node and TopologyEdge.objects.filter(target=node, source__active=True).exclude(source=node).exists():
        blockers.append(gettext("active items that depend on it in the topology"))
    if isinstance(item, ITProcess):
        if item.default_for_flow_type:
            blockers.append(gettext("still set as the default process for its kind of record"))
        if item.bpm_cycles.exclude(state__in=["CLOSED", "CANCELLED"]).exists():
            blockers.append(gettext("an open improvement cycle"))
        if item.subprocesses.exclude(lifecycle=Lifecycle.RETIRED).exists():
            blockers.append(gettext("subprocesses not retired"))
        if item.indicators.filter(active=True).exists():
            blockers.append(gettext("active indicators"))
        if item.continuity_plans.exclude(status="RETIRED").exists():
            blockers.append(gettext("continuity plans not withdrawn"))
        if item.instances.filter(state__in=["RUNNING", "SUSPENDED"]).exists():
            blockers.append(gettext("process instances still running"))
        from governance.release_models import Release, ReleaseStage

        if (
            ReleaseStage.objects.filter(stage_items__item__version__process=item)
            .exclude(state__in=["ACCEPTED", "FAILED", "ROLLED_BACK"])
            .exclude(release__state=Release.State.CANCELLED)
            .exists()
        ):
            blockers.append(gettext("release stages of its versions still in progress"))
    if isinstance(item, Service):
        from integrations.operational_models import OperationalRule

        if item.agreements.filter(approved_at__isnull=False, valid_until__gte=timezone.localdate()).exists():
            blockers.append(gettext("service agreements in force"))
        if OperationalRule.objects.filter(service=item, enabled=True).exists():
            blockers.append(gettext("enabled operational rules"))
        if item.serviceimprovement_set.exclude(effective=True).exists():
            blockers.append(gettext("open service improvements"))
    # The approved snapshot stays public while a new draft is prepared or reviewed, so the live
    # page, not the publication state, is what blocks retirement.
    resource_type = {Service: "SERVICE", ITProcess: "PROCESS"}.get(type(item))
    if (
        resource_type
        and PublishedSnapshot.objects.filter(
            publication__resource_type=resource_type,
            publication__resource_id=str(item.pk),
            withdrawn_at__isnull=True,
        ).exists()
    ):
        blockers.append(gettext("a published catalog page (withdraw the publication first)"))
    return blockers


def allowed_lifecycle_targets(item) -> list[tuple[str, str, bool]]:
    """(value, label, reason required) for each transition offered from the current stage."""
    labels = dict(Lifecycle.choices)
    return [
        (target, labels[target], lifecycle_reason_required(item.lifecycle, target))
        for target in lifecycle_transitions(item).get(item.lifecycle, ())
    ]


@transaction.atomic
def transition_lifecycle(item, actor, target: str, *, reason: str = "", change=None):
    """``change`` is the implemented normal change authorizing a critical process's retirement."""
    from core.review import record_transition
    from work.project_services import lock_graph

    lock_graph()  # graph → rows, as the process engine: a process row is never waited for first
    model = type(item)
    item = model.objects.select_for_update(of=("self",)).get(pk=item.pk)
    if not has_action_capability(actor, LIFECYCLE_CAPABILITIES[model], "update", unit_id=str(item.unit_id)):
        raise PermissionDenied(gettext("The record is outside the scope of your unit."))
    if target not in lifecycle_transitions(item).get(item.lifecycle, ()):
        raise ValidationError(
            gettext("{value0} cannot move to {value1}.").format(
                value0=item.get_lifecycle_display(), value1=dict(Lifecycle.choices).get(target, target)
            )
        )
    reason = (reason or "").strip()
    if lifecycle_reason_required(item.lifecycle, target) and not reason:
        raise ValidationError(gettext("Report the reason for the lifecycle change."))
    if target == Lifecycle.RETIRED and (blockers := retirement_blockers(item)):
        raise ValidationError(
            gettext("Resolve before retiring: {value0}.").format(value0=", ".join(blockers))
        )
    authorization = {}
    if isinstance(item, ITProcess) and item.lifecycle == Lifecycle.RETIRING and target == Lifecycle.RETIRED:
        authorization = _authorize_process_retirement(item, actor, change, reason)
    previous = item.lifecycle
    item.lifecycle = target
    item.save(update_fields=["lifecycle", "updated_at"])
    record_transition(
        item,
        actor,
        "LIFECYCLE",
        metadata={"from": previous, "to": target, "reason": reason} | authorization,
    )
    return item


def retirement_change(actor, pk):
    """The posted change authorizing a retirement, among the changes the actor reads."""
    from core.permissions import authorized_queryset
    from governance.models import ChangeAssessment

    if not pk:
        return None
    try:
        return authorized_queryset(ChangeAssessment.objects.all(), actor).get(pk=UUID(str(pk)))
    except (ValueError, ChangeAssessment.DoesNotExist) as exc:
        raise ValidationError(gettext("Select an implemented normal change covering the process.")) from exc


def _authorize_process_retirement(process, actor, change, reason) -> dict:
    """A critical process retires by an implemented normal change; the others by their owner."""
    from core.holders import holds
    from governance.services.bpm import record_owner_change, requires_change

    if requires_change(process):
        if change is None or not retirement_changes(process).filter(pk=change.pk).exists():
            raise ValidationError(
                gettext("Retiring a critical process requires an implemented normal change covering it.")
            )
        return {"change": str(change.pk)}
    if not holds(actor, process, "owner"):
        raise ValidationError(gettext("Only the process owner retires a process that is not critical."))
    owner_change = record_owner_change(
        process,
        actor,
        title=gettext("Process retired: {value0}").format(value0=process.name),
        evidence=reason,
    )
    return {"change": str(owner_change.pk)}


def resolve_portfolio_record(object_type, object_id):
    """Resolve old service identifiers without changing immutable event payloads."""
    models = {
        "governance.service": (Service, Application, ConfigurationItem),
        "governance.product": (Product,),
        "governance.application": (Application,),
        "governance.configurationitem": (ConfigurationItem,),
    }.get(object_type, ())
    if not models:
        return None
    try:
        identifier = UUID(str(object_id))
    except (ValueError, TypeError, AttributeError):
        return None
    for model in models:
        record = model.objects.filter(pk=identifier).first()
        if record is not None:
            return record
    return None


def preserve_hidden_portfolio_links(instance, values, querysets):
    """Keep existing links an editor cannot see when replacing visible selections.

    ``querysets`` maps each many-to-many field name to the choices the editor can see."""
    if instance is None or instance._state.adding:
        return
    for name, queryset in querysets.items():
        if name in values and queryset is not None:
            hidden = getattr(instance, name).exclude(pk__in=queryset.values("pk"))
            values[name] = [*values[name], *hidden]


CATALOGUE_LINK_FIELDS = (
    "product",
    "products",
    "service",
    "services",
    "application",
    "applications",
    "configuration_item",
    "configuration_items",
    "process",
    "processes",
)


def hide_retired_choices(form, names=CATALOGUE_LINK_FIELDS):
    """Stop offering retired catalogue items while keeping the ones a record already links."""
    for name in names:
        if name not in form.fields or "lifecycle" not in {
            f.name for f in form.fields[name].queryset.model._meta.fields
        }:
            continue
        initial = form.initial.get(name, form.fields[name].initial) or []
        current = [
            getattr(value, "pk", value)
            for value in (initial if isinstance(initial, (list, tuple, set)) else [initial])
        ]
        form.fields[name].queryset = form.fields[name].queryset.filter(
            ~Q(lifecycle=Lifecycle.RETIRED) | Q(pk__in=current)
        )
