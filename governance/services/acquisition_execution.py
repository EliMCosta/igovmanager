"""Explicit supply conditions and an immutable receipt/acceptance ledger."""

from datetime import date
from decimal import Decimal

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, transaction
from django.db.models import Count, Exists, F, OuterRef, Q, Subquery, Sum, Value
from django.db.models.functions import Coalesce
from django.urls import reverse as reverse_url
from django.utils import timezone
from django.utils.text import format_lazy
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy

from core.localization import format_date, format_quantity, localized_number
from core.models import BackgroundJob, CapabilityCode
from core.permissions import has_action_capability
from core.review import notify, record_transition
from governance.acquisition_models import (
    AcquisitionAcceptance,
    AcquisitionConsumption,
    AcquisitionContractCeiling,
    AcquisitionItem,
    AcquisitionItemSource,
    AcquisitionOperation,
    AcquisitionSupplyTerms,
    LimitState,
)
from governance.models import Contract, ContractAssignment, ContractAssignmentRole
from governance.services import acquisitions as catalog
from governance.services.planning_access import _has_cycle_capability, ensure_need_contributor
from work.permissions import eligible_users
from work.project_services import lock_graph

CAPABILITIES = {
    "terms": "management.acquisition-conditions.update",
    "consume": "management.acquisition-consumption.create",
    "reverse": "management.acquisition-reversals.create",
    "operate": "management.acquisition-operations.update",
    "accept": "management.acquisition-consumption.approve",
}


def authorize(actor, item, operation):
    item = catalog.scoped_items(actor).get(pk=item.pk)
    if item.lot_id:
        # Lot items are executed through the contract items created on award.
        raise PermissionDenied
    if operation != "operate" and not item.contract_id:
        raise PermissionDenied
    if item.contract_id:
        # The contract reviewer receives; the contract manager does everything else.
        receiving = operation == "consume"
        parent = catalog.parent_for(actor, "contract", item.contract_id, write=not receiving)
        if operation in ("terms", "operate"):
            # A closed contract takes no new terms, ceilings or events; acceptance and reversal settle what
            # it received, and consume checks the receipt date against the closing (D2).
            from governance.services.contracts import ensure_contract_open

            ensure_contract_open(parent)
        unit_id = str(parent.unit_id)
        if receiving and not has_action_capability(
            actor, CapabilityCode.CONTRACTS_INSPECT, "create", unit_id=unit_id
        ):
            raise PermissionDenied
    elif item.action_id:
        cycle = item.action.plan_revision.plan.cycle
        catalog.ensure_cycle_manager(actor, cycle)
        if item.action.execution_unit_id:
            unit_id = str(item.action.execution_unit_id)
        else:
            capability = CAPABILITIES[operation]
            if not _has_cycle_capability(actor, cycle, capability, action=capability.rsplit(".", 1)[1]):
                raise PermissionDenied
            return item
    else:
        try:
            catalog.ensure_cycle_manager(actor, item.need.campaign.foundation.cycle)
        except PermissionDenied:
            ensure_need_contributor(actor, item.need.campaign, item.need.unit)
            if item.need.requester_id != actor.pk:
                raise PermissionDenied from None
        unit_id = str(item.need.unit_id)
    if not has_action_capability(
        actor, CAPABILITIES[operation], CAPABILITIES[operation].rsplit(".", 1)[1], unit_id=unit_id
    ):
        raise PermissionDenied
    return item


def contract_actors(item):
    """Who may formalize supply, record the receipt and accept it on a contract item, as (label, users) rows."""
    units = {item.contract.unit_id}

    def holders(operation, scope, scope_action):
        capability = CAPABILITIES[operation]
        users = eligible_users(units, capability=capability, action=capability.rsplit(".", 1)[1])
        return users.filter(pk__in=eligible_users(units, capability=scope, action=scope_action).values("pk"))

    manage = (CapabilityCode.CONTRACTS_MANAGE, "update")
    return [
        (_("Supply conditions"), holders("terms", *manage)),
        (_("Provisional receipt"), holders("consume", CapabilityCode.CONTRACTS_INSPECT, "create")),
        (_("Definitive acceptance"), holders("accept", *manage)),
    ]


def receipt_blockers(item, day=None):
    """What a receipt on this contract item still waits for; validate_ledger refuses it until then."""
    day = day or timezone.localdate()
    term = at(item.supply_terms, day)
    ceiling = at(item.contract.acquisition_ceilings, day)
    blockers = []
    if not term or LimitState.UNKNOWN in (term.minimum_state, term.maximum_state, term.amount_state):
        blockers.append(("supply-terms", _("complete the supply conditions")))
    if not ceiling or ceiling.amount_state == LimitState.UNKNOWN:
        blockers.append(("contract-ceiling", _("declare the contract ceiling")))
    return blockers


def can_accept(user, unit_id):
    unit_id = str(unit_id)
    return has_action_capability(user, CAPABILITIES["accept"], "approve", unit_id=unit_id) and (
        has_action_capability(user, CapabilityCode.CONTRACTS_MANAGE, "update", unit_id=unit_id)
    )


def acceptance_managers(contract):
    """The contract's designated managers who may accept its receipts: the acceptance is theirs to record."""
    assignments = contract.assignments.current().filter(
        role=ContractAssignmentRole.MANAGER, user__is_active=True
    )
    return [row.user for row in assignments.select_related("user") if can_accept(row.user, contract.unit_id)]


def receipts_to_accept(user, contracts):
    """Standing receipts awaiting acceptance on the ``contracts`` the user manages and may accept."""
    managed = contracts.filter(
        assignments__in=ContractAssignment.objects.current().filter(
            user=user, role=ContractAssignmentRole.MANAGER
        )
    )
    receipts = (
        AcquisitionConsumption.objects.filter(
            item__contract__in=managed.values("pk"),
            reversal_of__isnull=True,
            reversal__isnull=True,
            acceptance__isnull=True,
        )
        .exclude(created_by=user)
        .select_related("item__contract__unit", "item__original_item")
        .order_by("effective_on", "created_at")
    )
    allowed = {}
    return [
        row
        for row in receipts
        if allowed.setdefault(row.item.contract.unit_id, can_accept(user, row.item.contract.unit_id))
    ]


def acceptance_title(item):
    return format_lazy(
        gettext_lazy("Accept receipt · {value0} · {value1}"),
        value0=item.original_item.code,
        value1=item.contract.display_number,
    )


def at(queryset, day):
    return queryset.filter(effective_on__lte=day).order_by("-effective_on", "-created_at", "-pk").first()


def state_at(item, day, recorded_at=None):
    events = item.operations.all()
    if recorded_at:
        events = events.filter(Q(effective_on__lt=day) | Q(effective_on=day, created_at__lte=recorded_at))
    event = at(events, day)
    return event.status if event else "OPEN"


def net_receipts(contract):
    return AcquisitionConsumption.objects.filter(
        item__contract=contract, reversal_of__isnull=True, reversal__isnull=True
    ).select_related("item")


def validate_ledger(contract):
    """Replay the entire effective-date ledger, including future limit boundaries.

    Contract locking by every writer serializes both shared and individual limits.
    Reversals correct the original fact rather than inventing a negative delivery.
    One pass in date order with running totals; terms and operations are read once.
    """
    receipts = list(net_receipts(contract).order_by("effective_on", "created_at", "pk"))
    items = {
        item.pk: item
        for item in AcquisitionItem.objects.filter(contract=contract).prefetch_related(
            "supply_terms", "operations"
        )
    }
    terms = {pk: list(item.supply_terms.all()) for pk, item in items.items()}
    operations = {pk: list(item.operations.all()) for pk, item in items.items()}
    ceilings = list(contract.acquisition_ceilings.all())

    def latest(records, day):
        candidates = [record for record in records if record.effective_on <= day]
        return (
            max(candidates, key=lambda r: (r.effective_on, r.created_at, str(r.pk))) if candidates else None
        )

    days = sorted(
        {r.effective_on for r in receipts}
        | {t.effective_on for ts in terms.values() for t in ts}
        | {c.effective_on for c in ceilings}
    )
    # Per item, what its receipts up to the day add up to: quantity, amount, units (of the receipts and of
    # the terms in force on their dates, None when none was) and currencies (``missing`` for no amount).
    missing = object()
    running = {
        pk: {"rows": 0, "quantity": Decimal(0), "amount": Decimal(0), "units": set(), "currencies": set()}
        for pk in items
    }
    shared = {"amount": Decimal(0), "currencies": set()}
    position = 0
    for day in days:
        while position < len(receipts) and receipts[position].effective_on <= day:
            r = receipts[position]
            position += 1
            totals = running[r.item_id]
            used = latest(terms[r.item_id], r.effective_on)
            totals["rows"] += 1
            totals["quantity"] += r.quantity
            totals["units"] |= {r.unit, used.unit if used else None}
            currency = r.currency if r.amount is not None else missing
            totals["currencies"].add(currency)
            shared["currencies"].add(currency)
            if r.amount is not None:
                totals["amount"] += r.amount
                shared["amount"] += r.amount
        if not position:
            continue
        ceiling = latest(ceilings, day)
        if not ceiling or ceiling.amount_state == LimitState.UNKNOWN:
            raise ValidationError(_("Declare the contract ceiling, including when no ceiling is stipulated."))
        for pk in items:
            totals = running[pk]
            if not totals["rows"]:
                continue
            term = latest(terms[pk], day)
            if not term or "UNKNOWN" in (term.minimum_state, term.maximum_state, term.amount_state):
                raise ValidationError(_("Complete all supply conditions before confirming consumption."))
            if totals["units"] != {term.unit}:
                raise ValidationError(_("The unit cannot change after consumption."))
            if term.maximum_state == LimitState.DEFINED and totals["quantity"] > term.maximum_quantity:
                raise ValidationError(
                    _("Consumption exceeds the maximum quantity."),
                    code="receipt_quantity_limit",
                    params={
                        "item_id": pk,
                        "day": day,
                        "quantity": totals["quantity"],
                        "limit": term.maximum_quantity,
                    },
                )
            if term.amount_state == LimitState.DEFINED:
                if totals["currencies"] != {term.currency}:
                    raise ValidationError(_("Consumption requires an amount in the limit currency."))
                if totals["amount"] > term.maximum_amount:
                    raise ValidationError(_("Consumption exceeds the item amount ceiling."))
        if ceiling.amount_state == LimitState.DEFINED:
            if shared["currencies"] != {ceiling.currency}:
                raise ValidationError(_("Consumption requires an amount in the contract ceiling currency."))
            if shared["amount"] > ceiling.maximum_amount:
                raise ValidationError(_("Consumption exceeds the shared contract ceiling."))
    for row in receipts:
        term = latest(terms[row.item_id], row.effective_on)
        snapshot = term.instrument_snapshot if term else {}
        signed = date.fromisoformat(snapshot["signed_at"]) if snapshot.get("signed_at") else None
        starts = date.fromisoformat(snapshot["start_date"]) if snapshot.get("start_date") else None
        ends = date.fromisoformat(snapshot["end_date"]) if snapshot.get("end_date") else None
        if not term or not signed or signed > row.effective_on:
            raise ValidationError(
                _("Consumption requires a signed supply instrument effective on the receipt date.")
            )
        if (starts and row.effective_on < starts) or (ends and row.effective_on > ends):
            raise ValidationError(_("The receipt date is outside the instrument's validity."))
        # As state_at(row.item, row.effective_on, row.created_at), on the operations read above.
        event = latest(
            [
                event
                for event in operations[row.item_id]
                if event.effective_on < row.effective_on
                or (event.effective_on == row.effective_on and event.created_at <= row.created_at)
            ],
            row.effective_on,
        )
        if (event.status if event else "OPEN") != "OPEN":
            raise ValidationError(
                _("Consumption occurred while the item was suspended, cancelled or closed.")
            )


def _ensure_one_currency(record, successors, others):
    """While ``record`` is in force, every amount limit of ``others`` then in force uses its currency.

    A receipt carries one amount in one currency, checked against both the item limit and the shared ceiling.
    """
    if record.amount_state != LimitState.DEFINED:
        return
    end = (
        successors.filter(effective_on__gt=record.effective_on)
        .order_by("effective_on")
        .values_list("effective_on", flat=True)
        .first()
    )
    for limits in others:
        later = limits.filter(effective_on__gt=record.effective_on)
        if end:
            later = later.filter(effective_on__lt=end)
        for day in {record.effective_on, *later.values_list("effective_on", flat=True)}:
            limit = at(limits, day)
            if limit and limit.amount_state == LimitState.DEFINED and limit.currency != record.currency:
                raise ValidationError(
                    _("The item amount limit and the shared contract ceiling must use the same currency.")
                )


def _idempotent(model, values, actor):
    previous = model.objects.filter(request_key=values["request_key"]).first()
    if previous:
        if previous.created_by_id != actor.pk:
            raise PermissionDenied
        for key, value in values.items():
            existing = getattr(previous, key)
            if existing != value:
                raise ValidationError(_("This request key was already used with different data."))
    return previous


def save_record(record):
    try:
        with transaction.atomic():
            record.save()
    except IntegrityError as exc:
        if type(record).objects.filter(request_key=record.request_key).exists():
            raise ValidationError(
                _("The confirmation key has already been used; reload the record.")
            ) from exc
        raise


@transaction.atomic
def supply_terms(actor, item, values):
    # Commands here take the task graph before the contract row, as contract edits do (pre_save),
    # since their audit event needs the graph lock: the reverse order deadlocks with an edit.
    lock_graph()
    item = authorize(actor, item, "terms")
    if not item.contract_id:
        raise ValidationError(_("Supply conditions require a contract."))
    Contract.objects.select_for_update().get(pk=item.contract_id)
    values = {**values, "item": item}
    previous = _idempotent(AcquisitionSupplyTerms, values, actor)
    if previous:
        return previous
    term = AcquisitionSupplyTerms(**values, created_by=actor)
    if term.instrument.contract_id != item.contract_id:
        raise ValidationError(_("The instrument must belong to the item's contract."))
    if not term.instrument.signed_at or term.instrument.signed_at > term.effective_on:
        raise ValidationError(_("Formalization requires a signed instrument."))
    term.instrument_snapshot = {
        key: str(getattr(term.instrument, key)) if getattr(term.instrument, key) is not None else None
        for key in ("signed_at", "start_date", "end_date", "identifier", "instrument_type", "sequence")
    }
    save_record(term)
    _ensure_one_currency(term, item.supply_terms.all(), [item.contract.acquisition_ceilings.all()])
    validate_ledger(item.contract)
    record_transition(term, actor, "ACQUISITION_SUPPLY_TERMS")
    return term


@transaction.atomic
def contract_ceiling(actor, item, values):
    lock_graph()
    item = authorize(actor, item, "terms")
    if not item.contract_id:
        raise ValidationError(_("A contract is required."))
    contract = Contract.objects.select_for_update().get(pk=item.contract_id)
    values = {**values, "contract": contract}
    previous = _idempotent(AcquisitionContractCeiling, values, actor)
    if previous:
        return previous
    ceiling = AcquisitionContractCeiling(**values, created_by=actor)
    if ceiling.instrument.contract_id != contract.pk:
        raise ValidationError(_("The instrument must belong to the contract."))
    if not ceiling.instrument.signed_at or ceiling.instrument.signed_at > ceiling.effective_on:
        raise ValidationError(_("A ceiling declaration requires a signed instrument."))
    save_record(ceiling)
    _ensure_one_currency(
        ceiling,
        contract.acquisition_ceilings.all(),
        [row.supply_terms.all() for row in AcquisitionItem.objects.filter(contract=contract)],
    )
    validate_ledger(contract)
    record_transition(ceiling, actor, "ACQUISITION_CONTRACT_CEILING")
    return ceiling


@transaction.atomic
def consume(actor, item, values):
    lock_graph()
    values = dict(values)
    if values.pop("accept", False):
        raise ValidationError(
            _(
                "Record the definitive acceptance separately: it must come from someone "
                "other than the person who recorded the receipt."
            )
        )
    item = authorize(actor, item, "consume")
    if not item.contract_id:
        raise ValidationError(_("Consumption requires a contractual item."))
    contract = Contract.objects.select_for_update().get(pk=item.contract_id)
    values = {**values, "item": item}
    previous = _idempotent(AcquisitionConsumption, values, actor)
    if previous:
        return previous
    if values["effective_on"] > timezone.localdate():
        raise ValidationError(_("A receipt or acceptance cannot be in the future."))
    closed_on = None
    if contract.is_closed:
        # A receipt the closing missed may still be recorded, dated up to the closing day (D2).
        from governance.services.contracts import ensure_contract_open, last_close

        closing = last_close(contract)
        if closing is None:
            ensure_contract_open(contract)
        closed_on = timezone.localdate(closing.occurred_at)
        if values["effective_on"] > closed_on:
            raise ValidationError(
                _("The contract closed on {value0}: a receipt can only be dated up to that day.").format(
                    value0=format_date(closed_on)
                )
            )
    if (
        closed_on is None
        and values["effective_on"] >= timezone.localdate()
        and (not contract.active or contract.status in ("SUSPENDED", "CLOSED"))
    ):
        raise ValidationError(_("The contract is not open for consumption."))
    term = at(item.supply_terms, values["effective_on"])
    if not term:
        raise ValidationError(_("Formalize the supply conditions before recording consumption."))
    receipt = AcquisitionConsumption(**values, unit=term.unit, created_by=actor)
    save_record(receipt)
    try:
        validate_ledger(contract)
    except ValidationError as exc:
        if getattr(exc, "code", None) != "receipt_quantity_limit" or exc.params["item_id"] != item.pk:
            raise
        available = max(Decimal(0), exc.params["limit"] - (exc.params["quantity"] - receipt.quantity))
        raise ValidationError(
            {
                "quantity": _(
                    "Consumption exceeds the maximum quantity. You entered %(requested)s; "
                    "the available quantity under the limit on %(date)s is %(available)s."
                )
                % {
                    "requested": format_quantity(receipt.quantity, term.unit),
                    "date": format_date(exc.params["day"]),
                    "available": format_quantity(available, term.unit),
                }
            }
        ) from exc
    record_transition(receipt, actor, "ACQUISITION_RECEIPT")
    # Their acceptance task opens with the receipt (responsibilities.py); this tells them at once.
    for manager in acceptance_managers(contract):
        notify(
            manager,
            key=f"contract-receipt:{receipt.pk}:{manager.pk}",
            title=acceptance_title(item),
            message=format_lazy(
                gettext_lazy("Provisional receipt of {value0} × {value1} awaits your definitive acceptance."),
                value0=localized_number(receipt.quantity),
                value1=receipt.unit,
            ),
            link=reverse_url("management:acquisition-item-detail", args=[item.pk]),
            actor=actor,
            about=item,
        )
    return receipt


@transaction.atomic
def accept(actor, item, receipt, values):
    lock_graph()
    item = authorize(actor, item, "accept")
    if not item.contract_id:
        raise ValidationError(_("Definitive acceptance requires a contractual item."))
    Contract.objects.select_for_update().get(pk=item.contract_id)
    receipt = AcquisitionConsumption.objects.select_for_update().get(pk=receipt.pk)
    values = {**values, "receipt": receipt}
    previous = _idempotent(AcquisitionAcceptance, values, actor)
    if previous:
        return previous
    if (
        receipt.item_id != item.pk
        or receipt.reversal_of_id
        or AcquisitionConsumption.objects.filter(reversal_of_id=receipt.pk).exists()
    ):
        raise ValidationError(_("Only a standing receipt of this item can be accepted."))
    if receipt.created_by_id == actor.pk:
        raise ValidationError(_("Someone other than the person who recorded the receipt must accept it."))
    if AcquisitionAcceptance.objects.filter(receipt=receipt).exists():
        raise ValidationError(_("This receipt was already accepted."))
    if values["effective_on"] > timezone.localdate():
        raise ValidationError(_("A receipt or acceptance cannot be in the future."))
    acceptance = AcquisitionAcceptance(**values, created_by=actor)
    save_record(acceptance)
    record_transition(acceptance, actor, "ACQUISITION_ACCEPTANCE")
    return acceptance


@transaction.atomic
def reverse(actor, item, original, values):
    lock_graph()
    item = authorize(actor, item, "reverse")
    if not item.contract_id:
        raise ValidationError(_("Reversal requires a contractual item."))
    Contract.objects.select_for_update().get(pk=item.contract_id)
    original = AcquisitionConsumption.objects.select_for_update().get(pk=original.pk)
    if original.item_id != item.pk or original.reversal_of_id:
        raise ValidationError(_("Invalid consumption reference."))
    values = {
        **values,
        "item": item,
        "reversal_of": original,
        "quantity": original.quantity,
        "unit": original.unit,
        "amount": original.amount,
        "currency": original.currency,
        "evidence": original.evidence,
    }
    previous = _idempotent(AcquisitionConsumption, values, actor)
    if previous:
        return previous
    if AcquisitionConsumption.objects.filter(reversal_of_id=original.pk).exists():
        raise ValidationError(_("This receipt was already reversed."))
    if values["effective_on"] < original.effective_on or values["effective_on"] > timezone.localdate():
        raise ValidationError(_("Invalid reversal date."))
    reversal = AcquisitionConsumption(**values, created_by=actor)
    save_record(reversal)
    record_transition(reversal, actor, "ACQUISITION_REVERSAL")
    return reversal


@transaction.atomic
def operate(actor, item, values):
    lock_graph()
    item = authorize(actor, item, "operate")
    if item.contract_id:
        Contract.objects.select_for_update().get(pk=item.contract_id)
    AcquisitionItem.objects.select_for_update().get(pk=item.pk)
    values = {**values, "item": item}
    previous = _idempotent(AcquisitionOperation, values, actor)
    if previous:
        return previous
    event = AcquisitionOperation(**values, created_by=actor)
    save_record(event)
    if item.contract_id:
        validate_ledger(item.contract)
    if event.status in ("OPEN", "SUSPENDED"):
        BackgroundJob.enqueue(
            "acquisition.item_compatibility",
            {"item_id": str(item.pk)},
            unique_key=f"acquisition.operation:{event.pk}",
        )
    record_transition(event, actor, "ACQUISITION_OPERATION")
    return event


def portfolio(queryset, view="", history=False, *, scope=None):
    scope = queryset if scope is None else scope
    today = timezone.localdate()
    latest = AcquisitionOperation.objects.filter(item_id=OuterRef("pk"), effective_on__lte=today).order_by(
        "-effective_on", "-created_at", "-pk"
    )
    formal = AcquisitionSupplyTerms.objects.filter(item_id=OuterRef("pk"), effective_on__lte=today)
    coverage = AcquisitionSupplyTerms.objects.filter(
        Q(item__planned_item_id=OuterRef("pk"))
        | Q(item__planned_item__source_item_id=OuterRef("pk"))
        | Q(item__planned_item__sources__source_id=OuterRef("pk"))
        | Q(item__planned_item__sources__source__source_item_id=OuterRef("pk")),
        effective_on__lte=today,
        item__in=scope,
    )
    # An open lot is still under supplier selection (cancellation closes it, contracting requires none).
    procuring = AcquisitionItemSource.objects.filter(
        Q(source_id=OuterRef("pk")) | Q(source__source_item_id=OuterRef("pk")), item__lot__state="OPEN"
    )
    approved = AcquisitionItem.objects.filter(
        pk__in=scope, source_item_id=OuterRef("pk"), action__plan_revision__state="APPROVED"
    )
    receipts = AcquisitionConsumption.objects.filter(
        item_id=OuterRef("pk"), reversal_of__isnull=True, reversal__isnull=True
    )
    accepted = (
        receipts.filter(acceptance__isnull=False)
        .values("item_id")
        .annotate(total=Sum("quantity"))
        .values("total")
    )
    current = AcquisitionSupplyTerms.objects.filter(item_id=OuterRef("pk"), effective_on__lte=today).order_by(
        "-effective_on", "-created_at", "-pk"
    )
    queryset = queryset.annotate(
        operational_status=Coalesce(Subquery(latest.values("status")[:1]), Value("OPEN")),
        formalized=Exists(formal),
        covered=Exists(coverage),
        procuring=Exists(procuring),
        included_in_approved_plan=Exists(approved),
        consumed=Exists(receipts),
        accepted_quantity=Subquery(accepted[:1]),
        # ponytail: receipts take the unit of the terms in force, so a unit change between terms is not converted.
        # Only a DEFINED maximum carries a value.
        supply_maximum=Subquery(current.values("maximum_quantity")[:1]),
    )
    if not history:
        queryset = queryset.exclude(action__plan_revision__state__in=["SUPERSEDED", "DISCARDED"])
        # A need item copied into a later cycle is represented by its copy, as a revised action by its successor,
        # once no plan in force includes it: until the copy's plan is approved, or if it never is, it stays.
        queryset = queryset.exclude(
            need__isnull=False,
            successors__in=scope.filter(need__isnull=False),
            included_in_approved_plan=False,
        )
    filters = {
        "planning": (
            Q(need__isnull=False) | Q(action__isnull=False) & ~Q(action__plan_revision__state="APPROVED")
        )
        & Q(covered=False, included_in_approved_plan=False),
        "planned": Q(action__plan_revision__state="APPROVED"),
        "procuring": Q(lot__state="OPEN") | Q(procuring=True),
        "contracted": Q(formalized=True),
        "consumed": Q(consumed=True),
        "accepted": Q(accepted_quantity__isnull=False),
        "supplied": Q(supply_maximum__isnull=False, accepted_quantity__gte=F("supply_maximum")),
        "suspended": Q(operational_status="SUSPENDED") | Q(contract__status="SUSPENDED"),
        "cancelled": Q(operational_status="CANCELLED"),
        "closed": Q(operational_status="CLOSED") | Q(contract__status="CLOSED"),
    }
    if view and view not in filters:
        raise ValidationError(_("Unknown portfolio view."))
    return queryset.filter(filters[view]) if view else queryset


def summary(item):
    day = timezone.localdate()
    term = at(item.supply_terms.select_related("instrument"), day) if item.contract_id else None
    rows = item.consumptions.filter(reversal_of__isnull=True, reversal__isnull=True)
    received = rows.aggregate(
        total=Sum("quantity"), accepted=Sum("quantity", filter=Q(acceptance__isnull=False))
    )
    quantity = received["total"] or Decimal(0)
    accepted = received["accepted"] or Decimal(0)
    amounts = {
        row["currency"]: row["total"]
        for row in rows.filter(amount__isnull=False).values("currency").annotate(total=Sum("amount"))
    }
    bounds = term or item
    ceiling = at(item.contract.acquisition_ceilings, day) if item.contract_id else None
    shared_used = (
        net_receipts(item.contract).filter(currency=ceiling.currency).aggregate(total=Sum("amount"))["total"]
        or Decimal(0)
        if ceiling and ceiling.maximum_amount is not None
        else Decimal(0)
    )
    status = state_at(item, day)
    return {
        "status": status,
        "status_label": str(AcquisitionOperation.Status(status).label),
        "formalized": bool(term),
        "unit": bounds.unit,
        "quantity": str(quantity),
        "accepted_quantity": str(accepted),
        "pending_acceptance": str(quantity - accepted),
        "amounts": {k: f"{v:.4f}" for k, v in amounts.items()},
        "available_quantity": str(bounds.maximum_quantity - quantity)
        if term and bounds.maximum_quantity is not None
        else None,
        "available_amount": f"{term.maximum_amount - amounts.get(term.currency, Decimal(0)):.4f}"
        if term and term.maximum_amount is not None
        else None,
        "currency": bounds.currency,
        "shared_available_amount": f"{ceiling.maximum_amount - shared_used:.4f}"
        if ceiling and ceiling.maximum_amount is not None
        else None,
        "shared_currency": ceiling.currency if ceiling else "",
        "minimum_unmet": bool(
            term and term.minimum_quantity is not None and quantity < term.minimum_quantity
        ),
    }


def totals(queryset):
    """Separate stages and units/currencies; never sum a procurement chain."""
    result = []
    plans = queryset.filter(contract__isnull=True, lot__isnull=True).exclude(
        action__plan_revision__state__in=["SUPERSEDED", "DISCARDED"]
    )
    # Once a need has been copied, its estimates are represented by its action.
    plans = plans.exclude(need__isnull=False, derived_items__in=queryset.filter(action__isnull=False))
    # Once copied into a later cycle, it is represented by the copy.
    plans = plans.exclude(need__isnull=False, successors__in=queryset.filter(need__isnull=False))
    for stage, rows in (
        (_("In planning"), plans.exclude(action__plan_revision__state="APPROVED")),
        (_("Planned"), plans.filter(action__plan_revision__state="APPROVED")),
        (_("In procurement"), queryset.filter(lot__state="OPEN")),
    ):
        for group in (
            rows.values("unit", "currency")
            .annotate(
                count=Count("pk", distinct=True),
                maximum=Sum("maximum_quantity"),
                amount=Sum("maximum_amount"),
            )
            .order_by("unit", "currency")
        ):
            result.append({"stage": stage, **group})
    current = AcquisitionSupplyTerms.objects.filter(
        item_id=OuterRef("item_id"), effective_on__lte=timezone.localdate()
    ).order_by("-effective_on", "-created_at", "-pk")
    terms = AcquisitionSupplyTerms.objects.filter(item__in=queryset, pk=Subquery(current.values("pk")[:1]))
    for group in (
        terms.values("unit", "currency")
        .annotate(count=Count("pk"), maximum=Sum("maximum_quantity"), amount=Sum("maximum_amount"))
        .order_by("unit", "currency")
    ):
        result.append({"stage": _("Contracted"), **group})
    receipts = AcquisitionConsumption.objects.filter(
        item__in=queryset, reversal_of__isnull=True, reversal__isnull=True
    )
    for group in (
        receipts.values("unit", "currency")
        .annotate(count=Count("pk"), maximum=Sum("quantity"), amount=Sum("amount"))
        .order_by("unit", "currency")
    ):
        result.append({"stage": _("Received (provisional)"), **group})
    return [
        {key: str(value) if isinstance(value, Decimal) else value for key, value in group.items()}
        for group in result
    ]


def coverage(actor, item, *, scope=None):
    if item.contract_id:
        return None
    lineage = {item.pk}
    current = item
    while current.predecessor_id and current.predecessor_id not in lineage:
        lineage.add(current.predecessor_id)
        current = current.predecessor
    source = "source_item_id__in" if item.need_id else "id__in"
    consolidated = Q(**{"planned_item__sources__source__" + source: lineage})
    visible = catalog.scoped_items(actor) if scope is None else scope
    children = (
        visible.filter(Q(**{"planned_item__" + source: lineage}) | consolidated).distinct()
    )
    latest = AcquisitionSupplyTerms.objects.filter(
        item_id=OuterRef("item_id"), effective_on__lte=timezone.localdate()
    ).order_by("-effective_on", "-created_at", "-pk")
    terms = AcquisitionSupplyTerms.objects.filter(item__in=children, pk=Subquery(latest.values("pk")[:1]))
    # A lot item sums several planned items, so its contracted maximum is not this item's share.
    direct = terms.exclude(item__in=children.filter(consolidated))
    known = direct.filter(unit=item.unit, maximum_state="DEFINED").aggregate(
        quantity=Sum("maximum_quantity")
    )["quantity"]
    incomplete = (
        direct.exclude(unit=item.unit, maximum_state="DEFINED").exists() or direct.count() < terms.count()
    )
    return {
        "count": terms.count(),
        "maximum": str(known) if known is not None else None,
        "unit": item.unit,
        "partial": bool(
            known is not None and item.maximum_quantity is not None and known < item.maximum_quantity
        ),
        "not_comparable": incomplete,
    }
