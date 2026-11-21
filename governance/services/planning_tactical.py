"""IT tactical plan panels: initiative portfolio, spend by catalog classification and economic class."""

from __future__ import annotations

from collections import defaultdict
from decimal import Decimal
from types import SimpleNamespace

from django.utils import timezone
from django.utils.translation import gettext as _

from core.localization import organization_settings
from core.permissions import scope_queryset
from governance import models as m
from governance.acquisition_models import AcquisitionClassification, AcquisitionItem
from governance.expense_nature import class_for, expenditure_classes
from governance.services import planning_access
from governance.services.acquisitions import classification_path_hash


def contract_budget_rows(period: m.PlanningMonitoringPeriod, *, restricted: bool = True) -> list[dict]:
    """Net contract commitments, recognized obligations and payments per plan budget item, up to the period end."""
    from governance.services.contracts import item_totals

    items = period.plan_revision.planningbudgetitems.filter(action__isnull=False).select_related("action")
    if not restricted:
        items = items.exclude(visibility=m.PlanningVisibility.RESTRICTED)
    rows = []
    for item in items.order_by("fiscal_year", "action__code", "category"):
        totals = item_totals(item, until=period.period_end)
        if any(totals.values()):
            rows.append(
                {
                    "budget_item_id": str(item.pk),
                    "action": item.action.code,
                    "fiscal_year": item.fiscal_year,
                    "category": item.category,
                    **totals,
                }
            )
    return rows


def _actions(revision, restricted):
    return planning_access._visible(
        m.PlanningAction.objects.filter(plan_revision=revision), public=False, restricted=restricted
    )


def _budget_items(revision, restricted):
    return planning_access._visible(
        m.PlanningBudgetItem.objects.filter(plan_revision=revision).select_related("action"),
        public=False,
        restricted=restricted,
    )


def _class_label(code, classes):
    found = class_for(code, classes)
    return found.display_label if found else _("Unclassified")


def portfolio_by_initiative(revision, *, restricted=True):
    rows = {}
    for action in _actions(revision, restricted).select_related("initiative_type"):
        row = rows.setdefault(
            action.initiative_type_id,
            {"type": action.initiative_type, "actions": 0, "cost": Decimal(0), "person_days": Decimal(0)},
        )
        row["actions"] += 1
        row["cost"] += action.estimated_cost or 0
        row["person_days"] += action.estimated_person_days or 0
    return sorted(
        rows.values(),
        key=lambda row: (row["type"] is None, row["type"].sort_order if row["type"] else 0, str(row["type"])),
    )


def estimated_amount(item):
    if item.maximum_amount is not None:
        return item.maximum_amount
    if item.estimated_unit_price is not None and item.maximum_quantity is not None:
        return item.estimated_unit_price * item.maximum_quantity
    return None


def _ancestors(items, level):
    """Resolve, in one query, each item's classification node at the requested level."""
    nodes = {
        (node.version_id, node.path_hash): node
        for node in AcquisitionClassification.objects.filter(
            version_id__in={item.original_item.version_id for item in items},
            path_hash__in={
                classification_path_hash(item.original_item.classification.path[:level]) for item in items
            },
        )
    }

    def ancestor(item):
        leaf = item.original_item.classification
        return nodes.get((leaf.version_id, classification_path_hash(leaf.path[:level])), leaf)

    return ancestor


def spend_by_classification(revision, *, level=1, restricted=True):
    """Acquisition estimates of the plan actions, grouped by catalog classification level and economic class."""
    items = list(
        AcquisitionItem.objects.filter(action__in=_actions(revision, restricted)).select_related(
            "action", "original_item__classification", "original_item__version__catalog"
        )
    )
    ancestor = _ancestors(items, level)
    classes = expenditure_classes()
    groups = {}
    for item in items:
        leaf = item.original_item.classification
        node = ancestor(item)
        economic = _class_label(item.expense_nature, classes)
        key = (
            item.original_item.version.catalog.identifier,
            tuple(leaf.path[:level]),
            economic,
            item.currency,
        )
        row = groups.setdefault(
            key,
            {
                "catalog": item.original_item.version.catalog.name,
                "classification": f"{node.code} — {node.name}",
                "level_label": node.label,
                "economic_class": economic,
                "currency": item.currency,
                "items": 0,
                "amount": Decimal(0),
                "without_estimate": 0,
            },
        )
        row["items"] += 1
        amount = estimated_amount(item)
        if amount is None:
            row["without_estimate"] += 1
        else:
            row["amount"] += amount
    return {
        "level": level,
        "levels": range(1, max((i.original_item.classification.depth for i in items), default=1) + 1),
        "rows": sorted(
            groups.values(), key=lambda row: (row["catalog"], row["classification"], row["currency"])
        ),
        "actions": _action_estimates(revision, items, restricted),
    }


def _action_estimates(revision, items, restricted):
    """Compare each action's acquisition estimate with its planned budget; divergence is informative only.

    Only actions with acquisition items are listed: budget without purchases (staff, operations) is expected.
    """
    estimates = defaultdict(lambda: defaultdict(Decimal))
    unpriced = defaultdict(int)
    for item in items:
        amount = estimated_amount(item)
        if amount is None:
            # Keep the action listed; with no currency, the item must not hide the comparison of the others.
            estimates[item.action]
            unpriced[item.action] += 1
        else:
            estimates[item.action][item.currency] += amount
    budgets = defaultdict(Decimal)
    for budget in _budget_items(revision, restricted).filter(action__isnull=False):
        budgets[budget.action] += budget.planned_amount
    currency = organization_settings().currency
    rows = []
    for action in sorted(estimates, key=lambda action: action.code):
        amounts = estimates[action]
        estimate = amounts[currency] if set(amounts) == {currency} else None
        budget = budgets.get(action, Decimal(0))
        rows.append(
            {
                "action": action,
                "estimates": [
                    {"currency": code, "amount": amount} for code, amount in sorted(amounts.items())
                ],
                "estimate": estimate,
                "without_estimate": unpriced[action],
                "budget": budget,
                "difference": budget - estimate if estimate is not None else None,
            }
        )
    return rows


def budget_by_class(rows, classes=None):
    """Planned budget per fiscal year and economic class, from budget snapshot rows."""
    classes = expenditure_classes() if classes is None else classes
    table = defaultdict(lambda: defaultdict(Decimal))
    for row in rows:
        label = _class_label(row.get("expense_nature", ""), classes)
        table[row["fiscal_year"]][label] += Decimal(str(row["planned_amount"] or 0))
    labels = sorted({label for year in table.values() for label in year})
    return {
        "labels": labels,
        "years": [
            {
                "year": year,
                "amounts": [table[year].get(label, Decimal(0)) for label in labels],
                "pairs": [(label, table[year].get(label, Decimal(0))) for label in labels],
                "total": sum(table[year].values(), Decimal(0)),
            }
            for year in sorted(table)
        ],
    }


def _share(part, whole):
    return round(part * 100 / whole, 1) if whole else None


def capacity_split(revision, *, restricted=True):
    """Share of each envelope's person-days reserved for sustaining operations versus planned projects."""
    person_days = defaultdict(Decimal)
    for unit_id, year, days in _actions(revision, restricted).values_list(
        "execution_unit_id", "planned_start__year", "estimated_person_days"
    ):
        person_days[unit_id, year] += days or 0
    rows = []
    for envelope in planning_access._visible(
        m.PlanningResourceEnvelope.objects.filter(plan_revision=revision).select_related("unit"),
        public=False,
        restricted=restricted,
    ):
        projects = person_days[envelope.unit_id, envelope.fiscal_year]
        total = envelope.available_person_days
        rows.append(
            {
                "unit": envelope.unit.code,
                "year": envelope.fiscal_year,
                "total": total,
                "operating": envelope.operating_person_days,
                "projects": projects,
                "operating_share": _share(envelope.operating_person_days, total),
                "project_share": _share(projects, total),
            }
        )
    return rows


def training_by_track(revision, *, restricted=True):
    """Training actions per track, with people reached in the latest approved monitoring period."""
    period = revision.monitoring_periods.filter(state="APPROVED").order_by("-period_end").first()
    reached = (
        dict(period.personnel_updates.values_list("personnel_action_id", "people_reached")) if period else {}
    )
    rows = {}
    for action in planning_access._visible(
        m.PlanningPersonnelAction.objects.filter(
            plan_revision=revision, kind=m.PlanningPersonnelActionKind.TRAINING
        ).select_related("training_track"),
        public=False,
        restricted=restricted,
    ):
        row = rows.setdefault(
            action.training_track_id,
            {"track": action.training_track, "actions": 0, "people": 0, "reached": 0},
        )
        row["actions"] += 1
        row["people"] += action.estimated_people
        row["reached"] += reached.get(action.pk, 0)
    return {
        "period": period,
        "rows": sorted(rows.values(), key=lambda row: (row["track"] is None, str(row["track"] or ""))),
    }


def resources_panels(revision, *, restricted=True, level=1, contracts=None):
    return {
        "capacity": capacity_split(revision, restricted=restricted),
        "execution": budget_execution(revision, restricted=restricted)
        if revision.monitoring_periods.filter(state="APPROVED").exists()
        else None,
        "training": training_by_track(revision, restricted=restricted),
        "renewals": renewal_schedule(revision, contracts)
        if contracts is not None and revision.plan.kind != m.ICTPlanKind.STRATEGIC
        else [],
        "spend": spend_by_classification(revision, level=level, restricted=restricted),
        "budget_classes": budget_by_class(
            _budget_items(revision, restricted).values("fiscal_year", "expense_nature", "planned_amount")
        ),
    }


def class_snapshot():
    return [{"code": value.code, "match_prefix": value.match_prefix} for value in expenditure_classes()]


def decorate_snapshot(snapshot):
    """Resolve labels for the PDF without storing language-dependent text in hashed payloads."""
    types = {
        value.code: value.display_label
        for value in m.ReferenceValue.objects.filter(kind=m.ReferenceValueKind.INITIATIVE_TYPE)
    }
    for action in snapshot.get("actions", []):
        if action.get("initiative_type"):
            action["initiative_type_label"] = types.get(action["initiative_type"], action["initiative_type"])
    tracks = {
        value.code: value.display_label
        for value in m.ReferenceValue.objects.filter(kind=m.ReferenceValueKind.TRAINING_TRACK)
    }
    for item in snapshot.get("personnel", []):
        if item.get("kind") in m.PlanningPersonnelActionKind.values:
            item["kind_label"] = m.PlanningPersonnelActionKind(item["kind"]).label
        if item.get("training_track"):
            item["training_track_label"] = tracks.get(item["training_track"], item["training_track"])
    capabilities = {
        value.code: value.display_label
        for value in m.ReferenceValue.objects.filter(kind=m.ReferenceValueKind.BUSINESS_CAPABILITY)
    }
    for item in snapshot.get("foundation", {}).get("diagnosis", {}).get("capabilities", []):
        if item.get("business_capability"):
            item["business_capability"] = capabilities.get(
                item["business_capability"], item["business_capability"]
            )
    class_labels = {
        value.code: value.display_label
        for value in m.ReferenceValue.objects.filter(kind=m.ReferenceValueKind.EXPENDITURE_CLASS)
    }
    # Class membership is frozen at submission; snapshots without it fall back to the current classes.
    classes = (
        [
            SimpleNamespace(
                match_prefix=row["match_prefix"], display_label=class_labels.get(row["code"], row["code"])
            )
            for row in snapshot["expenditure_classes"]
        ]
        if "expenditure_classes" in snapshot
        else expenditure_classes()
    )
    for row in snapshot.get("budget", []):
        row["economic_class"] = _class_label(row.get("expense_nature", ""), classes)
    snapshot["budget_classes"] = budget_by_class(snapshot.get("budget", []), classes)
    return snapshot


def _expense_nature(item):
    """Contract items keep the qualification of their planned source; a lot item falls back to its sources."""
    source = item.planned_item if item.contract_id and item.planned_item_id else item
    if source.expense_nature or not source.lot_id:
        return source.expense_nature
    natures = {row.source.expense_nature for row in source.sources.all()} - {""}
    return natures.pop() if len(natures) == 1 else ""


def planned_contract_ids(revision, ids):
    """Contracts among ``ids`` that a plan action, or a need not rejected, of the revision lists."""
    return {
        *m.PlanningAction.objects.filter(plan_revision=revision, contracts__in=ids).values_list(
            "contracts", flat=True
        ),
        *m.PlanningNeed.objects.filter(campaign__foundation=revision.foundation, contracts__in=ids)
        .exclude(state="REJECTED")
        .values_list("contracts", flat=True),
    }


def contract_is_planned(contract):
    """Whether a live tactical plan revision spanning the contract's term end lists it: covered, as the renewal listing counts."""
    end = contract.current_end_date
    revisions = (
        m.ICTPlanRevision.objects.filter(start_date__lte=end, end_date__gte=end)
        .exclude(plan__kind=m.ICTPlanKind.STRATEGIC)
        .exclude(state__in=[m.ICTPlanRevisionState.SUPERSEDED, m.ICTPlanRevisionState.DISCARDED])
    )
    return any(contract.pk in planned_contract_ids(revision, [contract.pk]) for revision in revisions)


def renewal_schedule(revision, contracts):
    """Contracts of the plan scope ending within the plan horizon, with renewal state and plan coverage.

    A unit's tactical plan lists the contracts of its unit: each unit plans its own renewals.
    """
    from core.models import GovernanceSettings
    from core.unit_scope import unit_scope_query
    from governance.services.attention import _with_contract_renewal_state

    cycle = revision.plan.cycle
    if cycle.scope != m.PlanningScope.INSTITUTIONAL:
        contracts = contracts.filter(unit__in=cycle.covered_units.all())
    contracts = contracts.filter(unit_scope_query(revision.plan.unit))
    contracts = list(
        _with_contract_renewal_state(
            contracts.filter(active=True, current_end_date__range=(revision.start_date, revision.end_date)),
            today=timezone.localdate(),
            settings=GovernanceSettings.load(),
        )
        .select_related("supplier")
        .order_by("current_end_date", "number")
    )
    ids = [contract.pk for contract in contracts]
    covered = {
        *planned_contract_ids(revision, ids),
        # Only open demands: a satisfied one covered an earlier renewal, not the next.
        *m.PlanningDemand.objects.filter(source_contract__in=ids)
        .exclude(state__in=["SATISFIED", "WITHDRAWN"])
        .values_list("source_contract", flat=True),
    }
    items = list(
        AcquisitionItem.objects.filter(contract__in=ids)
        .select_related("planned_item", "original_item__classification")
        .prefetch_related("planned_item__sources__source", "sources__source")
    )
    ancestor = _ancestors(items, 1)
    classes = expenditure_classes()
    groups = defaultdict(lambda: {"classifications": set(), "classes": set()})
    for item in items:
        groups[item.contract_id]["classifications"].add(ancestor(item).name)
        found = class_for(_expense_nature(item), classes)
        if found:
            groups[item.contract_id]["classes"].add(found.display_label)
    return [
        {
            "contract": contract,
            "end_date": contract.current_end_date,
            "value": contract.current_value,
            "state": contract._dashboard_renewal_state,
            "state_label": m.RenewalState(contract._dashboard_renewal_state).label,
            "classifications": sorted(groups[contract.pk]["classifications"]),
            "economic_classes": sorted(groups[contract.pk]["classes"]),
            "covered": contract.pk in covered,
            # Closed contracts, and those that will not be renewed, need no planned coverage, even once expired.
            "uncovered": contract.pk not in covered
            and contract.status != m.ContractStatus.CLOSED
            and contract.renewal_decision != m.ContractRenewalDecision.WILL_NOT_RENEW,
        }
        for contract in contracts
    ]


def renewal_snapshot(rows):
    return [
        {
            "contract_id": str(row["contract"].pk),
            "contract": row["contract"].number,
            "object": row["contract"].object,
            "supplier": str(row["contract"].supplier),
            "end_date": row["end_date"],
            "value": row["value"],
            "state": row["state"],
            "classifications": row["classifications"],
            "economic_classes": row["economic_classes"],
            "covered": row["covered"],
            # Frozen as the tab shows it; older rows without these fall back to the renewal state.
            "uncovered": row["uncovered"],
            "year": row["contract"].year,
        }
        for row in rows
    ]


def visible_renewal_snapshot(rows, user):
    """Authorize frozen contract data by stable identity, without changing the stored snapshot.

    Older rows without an identity cannot be authorized by their non-unique contract number.
    """
    if user is None:
        return []
    ids = {row["contract_id"] for row in rows if row.get("contract_id")}
    permitted = {
        str(pk)
        for pk in scope_queryset(m.Contract.objects.filter(pk__in=ids), user).values_list("pk", flat=True)
    }
    return [row for row in rows if row.get("contract_id") in permitted]


def contract_reported(periods):
    """Contract commitments and recognized obligations per budget item, cumulative to the latest period.

    A submitted period reads its frozen report; an open one reads the contracts live.
    """
    period = max(periods, key=lambda period: period.period_end, default=None)
    if period is None:
        return {}
    return {
        row["budget_item_id"]: (Decimal(str(row["committed"])), Decimal(str(row["settled"])))
        for row in period_contract_budget(period)
    }


def period_contract_budget(period):
    """A period's contract amounts per budget item: frozen once submitted, live while open."""
    if period.state in {"REVIEW", "APPROVED"}:
        return (period.snapshot or {}).get("restricted", {}).get("contract_budget", [])
    return contract_budget_rows(period)


def budget_execution(revision, *, restricted=True, periods=None, chain=None, actions=None):
    """Planned versus committed and executed amounts.

    Contract amounts are cumulative, taken from the latest period; executed contract amounts are the
    recognized obligations. Earlier manual reports, of each period and summed, count across the revisions
    this one revises, on the item each line became. By default, the approved periods of those revisions.
    A caller that already has the revision chain and its action map passes them.
    """
    from governance.services.planning import chain_action_map, revision_chain

    chain = chain or revision_chain(revision)
    if periods is None:
        periods = m.PlanningMonitoringPeriod.objects.filter(plan_revision_id__in=chain, state="APPROVED")
    periods = list(periods)
    end = max((period.period_end for period in periods), default=None)
    actions = chain_action_map(revision, chain) if actions is None else actions
    # A line across revisions: the action it became, its fiscal year and category.
    lines = {
        str(pk): (actions.get(action_id), year, category)
        for pk, action_id, year, category in m.PlanningBudgetItem.objects.filter(
            plan_revision_id__in=chain, action__isnull=False
        ).values_list("pk", "action_id", "fiscal_year", "category")
    }

    def line(pk):
        return lines.get(str(pk), str(pk))

    classes = expenditure_classes()
    reported = defaultdict(lambda: [Decimal(0), Decimal(0)])
    legacy = m.PlanningBudgetExecution.objects.filter(period__in=[period.pk for period in periods])
    if end is not None:
        legacy |= m.PlanningBudgetExecution.objects.filter(
            period__plan_revision_id__in=chain[1:], period__state="APPROVED", period__period_end__lte=end
        )
    for update in legacy:
        reported[line(update.budget_item_id)][0] += update.committed_amount
        reported[line(update.budget_item_id)][1] += update.executed_amount
    contracted = defaultdict(lambda: [Decimal(0), Decimal(0)])
    for pk, (committed, settled) in contract_reported(periods).items():
        contracted[line(pk)][0] += committed
        contracted[line(pk)][1] += settled
    rows = {}
    for item in _budget_items(revision, restricted).select_related("action__execution_unit"):
        unit = item.action.execution_unit.code if item.action_id and item.action.execution_unit_id else ""
        key = (item.fiscal_year, unit, _class_label(item.expense_nature, classes))
        row = rows.setdefault(
            key,
            {
                "fiscal_year": key[0],
                "unit": unit,
                "economic_class": key[2],
                "planned": Decimal(0),
                "committed": Decimal(0),
                "executed": Decimal(0),
                "contract_committed": Decimal(0),
                "contract_executed": Decimal(0),
            },
        )
        contract_committed, contract_executed = contracted[line(item.pk)]
        row["planned"] += item.planned_amount
        row["contract_committed"] += contract_committed
        row["contract_executed"] += contract_executed
        row["committed"] += reported[line(item.pk)][0] + contract_committed
        row["executed"] += reported[line(item.pk)][1] + contract_executed
    for row in rows.values():
        row["executed_share"] = _share(row["executed"], row["planned"])
    return sorted(rows.values(), key=lambda row: (row["fiscal_year"], row["unit"], row["economic_class"]))


def _procurements_in_scope(cycle, restricted):
    # An aggregate over the cycle's units with the plan's restricted access, like the other sources:
    # the same for every reader of the cycle, whoever owns or requested the demands.
    procurements = m.PlanningProcurement.objects.all()
    if not restricted:
        procurements = procurements.exclude(demand__visibility=m.PlanningVisibility.RESTRICTED)
    if cycle.scope != m.PlanningScope.INSTITUTIONAL:
        procurements = procurements.filter(demand__unit__in=cycle.covered_units.all())
    return procurements


def _plan_services(revision, restricted):
    return m.Service.objects.filter(planning_actions__in=_actions(revision, restricted))


def _observations(revision, start, end, restricted, user):
    from governance.service_management_models import ServiceAgreement, ServiceObservation
    from governance.services.service_management import visible

    return visible(user, ServiceObservation).filter(
        agreement__in=visible(user, ServiceAgreement),
        agreement__service__in=_plan_services(revision, restricted),
        agreement__approved_at__isnull=False,
        quality="COMPLETE",
        period_start__date__gte=start,
        period_end__date__lte=end,
    )


def _suggestion_window(commitment, period):
    from governance.services.planning import measurement_window

    revision = getattr(period, "plan_revision", None)
    indicator = getattr(commitment, "indicator", None)
    has_snapshot = hasattr(commitment, "definition_snapshot")
    snapshot = getattr(commitment, "definition_snapshot", None) or {}
    raw_periodicity = snapshot.get("periodicity") if isinstance(snapshot, dict) else None
    snapshot_code = raw_periodicity.get("code") if isinstance(raw_periodicity, dict) else raw_periodicity
    has_periodicity = has_snapshot and (bool(snapshot_code) or hasattr(indicator, "periodicity"))
    cycle = getattr(getattr(revision, "plan", None), "cycle", None)
    has_revision_dates = (
        getattr(revision, "start_date", None) is not None
        and getattr(cycle, "monitoring_cadence", None) is not None
    )
    if has_periodicity and has_revision_dates:
        return measurement_window(commitment, period)
    return period.period_start, period.period_end


def suggested_measurement(commitment, period, *, user, restricted=True):
    """Value calculated for the measurement window when the indicator has a system source; None without data."""
    source = commitment.indicator.system_source
    revision = period.plan_revision
    start, end = _suggestion_window(commitment, period)
    if source == m.IndicatorSystemSource.PROCUREMENT_CYCLE_DAYS:
        days = [
            item.cycle_days()
            for item in _procurements_in_scope(revision.plan.cycle, restricted).filter(
                contracted_on__range=(start, end)
            )
        ]
        if not days:
            return None
        value = Decimal(sum(days)) / len(days)
        formula = _(
            "Average days from the earliest of registration, preparation and supplier selection to contracting "
            "of %(count)s procurements."
        ) % {"count": len(days)}
    elif source == m.IndicatorSystemSource.BUDGET_EXECUTION_PERCENT:
        # Year to date: approved earlier periods plus this period's own report, against the year's plan.
        periods = revision.monitoring_periods.filter(
            state="APPROVED", period_end__lt=end, period_end__year=end.year
        ) | revision.monitoring_periods.filter(pk=period.pk)
        rows = [
            row
            for row in budget_execution(revision, restricted=restricted, periods=periods)
            if row["fiscal_year"] == end.year
        ]
        planned = sum((row["planned"] for row in rows), Decimal(0))
        if not planned:
            return None
        value = sum((row["executed"] for row in rows), Decimal(0)) * 100 / planned
        formula = _(
            "Amount executed in %(year)s up to this period divided by the amount planned for the year."
        ) % {"year": end.year}
    elif source == m.IndicatorSystemSource.SERVICE_AVAILABILITY:
        observations = list(_observations(revision, start, end, restricted, user))
        weights = [(item.period_end - item.period_start).total_seconds() for item in observations]
        if not sum(weights):
            return None
        value = sum(
            (item.availability * Decimal(weight) for item, weight in zip(observations, weights, strict=True)),
            Decimal(0),
        ) / Decimal(sum(weights))
        formula = _(
            "Duration-weighted availability of %(count)s complete observations of the plan services."
        ) % {"count": len(observations)}
    else:
        return None
    return {
        "actual_value": value.quantize(Decimal("0.01")),
        "source_reference": _("Calculated by the system: %(source)s")
        % {"source": m.IndicatorSystemSource(source).label},
        "notes": formula,
    }


def service_levels(revision, user, *, restricted=True, today=None):
    """Current approved agreements of the services linked to plan actions, with the latest observation."""
    from governance.service_management_models import ServiceAgreement, ServiceObservation
    from governance.services.service_management import visible

    today = today or timezone.localdate()
    observations = visible(user, ServiceObservation).filter(quality="COMPLETE")
    rows = []
    for agreement in (
        visible(user, ServiceAgreement)
        .filter(
            service__in=_plan_services(revision, restricted),
            approved_at__isnull=False,
            valid_from__lte=today,
            valid_until__gte=today,
        )
        .select_related("service")
        .distinct()
        .order_by("service__name", "audience")
    ):
        latest = observations.filter(agreement=agreement).order_by("-period_end").first()
        rows.append(
            {
                "agreement": agreement,
                "latest": latest,
                "below_target": bool(latest and latest.availability < agreement.availability_target),
            }
        )
    return rows
