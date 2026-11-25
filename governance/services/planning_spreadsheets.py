"""Spreadsheet exchange for ICT planning (plan annexes travel as spreadsheets).

Exports: the prioritized needs inventory, the goals and actions plan, and the personnel, budget
and risk plans of one plan revision (the usual ICT plan annexes), limited to what the requester may see in the cycle. Import: draft needs from a CSV, created exactly as the
need form would create them (same contributor, unit and campaign rules), all or nothing.
"""

from __future__ import annotations

import csv
import io

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.utils.translation import gettext, gettext_lazy

from core.localization import format_date
from core.models import CapabilityCode
from core.permissions import CapabilityGrants, scope_queryset
from governance.models import (
    GovernanceRisk,
    ICTPlanKind,
    ICTStrategicObjectiveVersion,
    PlanningAction,
    PlanningBudgetItem,
    PlanningGoal,
    PlanningNeed,
    PlanningNeedAlignment,
    PlanningNeedCampaign,
    PlanningNeedCategory,
    PlanningNeedDispositionState,
    PlanningNeedState,
    PlanningOperationalObjective,
    PlanningPersonnelAction,
    PlanningRisk,
    PlanningScope,
    PlanningTacticalObjective,
)
from governance.services import planning as domain
from governance.services import planning_access
from governance.services.exports import _xlsx

MAX_IMPORT_BYTES = 2 * 1024 * 1024
MAX_IMPORT_ROWS = 500
IMPORT_COLUMNS = ("code", "unit", "category", "title", "description", "justification", "expected_outcome")
REQUIRED_IMPORT_COLUMNS = frozenset(IMPORT_COLUMNS)

INVENTORY_HEADERS = (
    gettext_lazy("Rank"),
    gettext_lazy("Code"),
    gettext_lazy("Title"),
    gettext_lazy("Unit"),
    gettext_lazy("Category"),
    gettext_lazy("State"),
    gettext_lazy("Score"),
    gettext_lazy("Decision"),
    gettext_lazy("Covered by the plan"),
    gettext_lazy("Aligned organizational objectives"),
    gettext_lazy("Reason for postponing"),
)
# Goals and actions plan: one row per need met by an action.
ACTION_HEADERS = (
    gettext_lazy("Need"),
    gettext_lazy("Objective"),
    gettext_lazy("Goal"),
    gettext_lazy("Action"),
    gettext_lazy("Title"),
    gettext_lazy("Owner"),
    gettext_lazy("Execution unit"),
    gettext_lazy("Planned start"),
    gettext_lazy("Planned end"),
    gettext_lazy("Estimated effort (person-days)"),
    gettext_lazy("Estimated cost"),
    gettext_lazy("Alignment level"),
    gettext_lazy("Chosen solution"),
)
PERSONNEL_HEADERS = (
    gettext_lazy("Code"),
    gettext_lazy("Title"),
    gettext_lazy("Kind of personnel action"),
    gettext_lazy("Training track"),
    gettext_lazy("Unit"),
    gettext_lazy("Need for training or personnel"),
    gettext_lazy("Planned response"),
    gettext_lazy("Estimated number of people"),
    gettext_lazy("Deadline"),
    gettext_lazy("Owner"),
    gettext_lazy("Needs met"),
)
BUDGET_HEADERS = (
    gettext_lazy("Fiscal year"),
    gettext_lazy("Action"),
    gettext_lazy("Category"),
    gettext_lazy("Source of resources"),
    gettext_lazy("Expense nature"),
    gettext_lazy("Economic class"),
    gettext_lazy("Estimated value"),
    gettext_lazy("Notes"),
)
RISK_HEADERS = (
    gettext_lazy("Code"),
    gettext_lazy("Title"),
    gettext_lazy("Action"),
    gettext_lazy("Probability"),
    gettext_lazy("Impact"),
    gettext_lazy("Risk level"),
    gettext_lazy("Risk response"),
    gettext_lazy("Risk trigger"),
    gettext_lazy("Risk treatment"),
    gettext_lazy("Contingency action"),
    gettext_lazy("Owner"),
    gettext_lazy("Deadline"),
    gettext_lazy("Related corporate risk"),
)


EXPORT_CAPABILITIES = (
    CapabilityCode.PLANNING_MANAGE,
    CapabilityCode.PLANNING_MONITOR,
    CapabilityCode.PLANNING_APPROVE,
)


def _export_units(user) -> set[str] | None:
    grants = CapabilityGrants(user)
    units = set()
    for capability in EXPORT_CAPABILITIES:
        allowed = grants.units(capability, "export")
        if allowed is None:
            return None
        units.update(allowed)
    return units


def can_export_planning(user, cycle=None, *, plan=None) -> bool:
    allowed = _export_units(user)
    if allowed is None:
        return True
    if plan is not None:
        cycle = plan.cycle
    if cycle is None:
        return bool(allowed)
    if not allowed or cycle.scope == PlanningScope.INSTITUTIONAL:
        return False
    if not planning_access._is_cycle_team_member(user, cycle):
        return False
    unit_ids = planning_access.cycle_unit_ids(cycle)
    if plan is not None and plan.kind == ICTPlanKind.TACTICAL:
        return str(plan.unit_id) in unit_ids & allowed
    return bool(unit_ids) and unit_ids <= allowed


def _exportable_rows(queryset, units, *fields):
    """Rows without a separate owning unit inherit the plan's export scope."""
    if units is None:
        return queryset
    for field in fields or ("unit_id",):
        queryset = queryset.filter(Q(**{f"{field}__in": units}) | Q(**{f"{field}__isnull": True}))
    return queryset


def _visible(queryset, user, cycle):
    from governance.services.planning_workspace import visible

    return visible(queryset, user, cycle)


def inventory_workbook(revision, user) -> bytes:
    cycle = revision.plan.cycle
    campaign = getattr(revision.foundation, "need_campaign", None) if revision.foundation_id else None
    needs = (
        list(
            _visible(
                _exportable_rows(campaign.needs.all(), _export_units(user))
                .select_related("unit")
                .prefetch_related("scores__criterion"),
                user,
                cycle,
            )
        )
        if campaign
        else []
    )
    objectives = {}
    for alignment in _visible(
        PlanningNeedAlignment.objects.filter(need__in=needs).select_related(
            "institutional_objective_version__objective"
        ),
        user,
        cycle,
    ):
        objectives.setdefault(alignment.need_id, []).append(str(alignment.institutional_objective_version))
    rows = []
    ranked = domain.need_disposition_rows(revision, needs)
    for row in ranked:
        need = row["need"]
        decision = row["decision"]
        rows.append(
            [
                row["rank"] if row["rank"] is not None else "",
                need.code,
                need.title,
                need.unit.code,
                need.get_category_display(),
                need.get_state_display(),
                float(row["score"]),
                decision.get_state_display() if decision else "",
                gettext("Yes") if row["covered"] else gettext("No"),
                "; ".join(objectives.get(need.pk, [])),
                decision.reason
                if decision and decision.state == PlanningNeedDispositionState.DEFERRED
                else "",
            ]
        )
    # Unsent drafts are outside the inventory; other triaged needs follow the accepted ones.
    listed = {row["need"].pk for row in ranked}
    others = (n for n in needs if n.pk not in listed and n.state != PlanningNeedState.DRAFT)
    for need in sorted(others, key=lambda n: n.code):
        rows.append(
            [
                "",
                need.code,
                need.title,
                need.unit.code,
                need.get_category_display(),
                need.get_state_display(),
                "",
                "",
                "",
                "; ".join(objectives.get(need.pk, [])),
                "",
            ]
        )
    return _xlsx(rows, str(revision), headers=INVENTORY_HEADERS, title=gettext("Needs inventory"))


def action_plan_workbook(revision, user) -> bytes:
    from governance.services.planning_workspace import related_items

    cycle = revision.plan.cycle
    units = _export_units(user)
    # Only actions whose whole objective chain the user may see: operational → tactical → IT strategic
    # objective, or (macro actions of the strategic plan) strategic goal → IT strategic objective.
    objectives = _visible(ICTStrategicObjectiveVersion.objects.all(), user, cycle)
    tactical = _visible(
        PlanningTacticalObjective.objects.filter(plan_revision=revision, strategic_objective__in=objectives),
        user,
        cycle,
    )
    operational = _visible(
        PlanningOperationalObjective.objects.filter(tactical_objective__in=tactical), user, cycle
    )
    actions = list(
        _visible(
            _exportable_rows(
                PlanningAction.objects.filter(plan_revision=revision), units, "execution_unit_id"
            )
            .filter(
                Q(operational_objective__in=operational)
                | Q(objective__in=objectives)
                | Q(tactical_objective__in=tactical)
            )
            .select_related("goal", "operational_objective", "owner", "execution_unit")
            .order_by("code"),
            user,
            cycle,
        )
    )
    visible_goals = set(
        _visible(
            PlanningGoal.objects.filter(
                plan_revision_id__in=[revision.pk, revision.strategic_plan_revision_id]
            ),
            user,
            cycle,
        ).values_list("pk", flat=True)
    )
    from governance.services.planning_solutions import visible as visible_solutions

    visible_solution_ids = set(
        _exportable_rows(visible_solutions(user).filter(plan_revision=revision), units).values_list(
            "pk", flat=True
        )
    )
    rows = []
    for action in actions:
        details = [
            (action.operational_objective or action.tactical_objective or action.objective).code,
            ", ".join(
                sorted(
                    ({action.goal.code} if action.goal_id in visible_goals else set())
                    | set(
                        action.contributing_goals.filter(pk__in=visible_goals).values_list("code", flat=True)
                    )
                )
            ),
            action.code,
            action.title,
            _person(action.owner),
            action.execution_unit.code if action.execution_unit_id else "",
            format_date(action.planned_start),
            format_date(action.planned_end),
            float(action.estimated_person_days) if action.estimated_person_days is not None else "",
            action.estimated_cost,
            gettext("Strategic")
            if action.objective_id
            else gettext("Tactical")
            if action.tactical_objective_id
            else gettext("Operational"),
            str(action.solution) if action.solution_id and action.solution_id in visible_solution_ids else "",
        ]
        # An action without a visible need still gets its row, with the need left blank.
        needs = [
            str(need)
            for need in _exportable_rows(related_items(action, "needs", user, cycle), units).order_by("code")
        ] or [""]
        for index, need in enumerate(needs):
            values = list(details)
            if index:
                values[8] = values[9] = ""  # Shared action effort and cost are counted once.
            rows.append([need, *values])
    return _xlsx(rows, str(revision), headers=ACTION_HEADERS, title=gettext("Goals and actions plan"))


def personnel_plan_workbook(revision, user) -> bytes:
    from governance.services.planning_workspace import related_items

    cycle = revision.plan.cycle
    units = _export_units(user)
    items = _visible(
        _exportable_rows(
            PlanningPersonnelAction.objects.filter(plan_revision=revision),
            units,
            "unit_id",
            "action__execution_unit_id",
        )
        .select_related("owner", "training_track", "unit")
        .order_by("code"),
        user,
        cycle,
    )
    rows = [
        [
            item.code,
            item.title,
            item.get_kind_display(),
            item.training_track.display_label if item.training_track_id else "",
            item.unit.code if item.unit_id else "",
            item.competency_gap,
            item.planned_response,
            item.estimated_people,
            format_date(item.due_date),
            _person(item.owner),
            ", ".join(
                _exportable_rows(related_items(item, "needs", user, cycle), units)
                .order_by("code")
                .values_list("code", flat=True)
            ),
        ]
        for item in items
    ]
    return _xlsx(rows, str(revision), headers=PERSONNEL_HEADERS, title=gettext("Personnel plan"))


def _visible_action_codes(revision, user, cycle) -> dict:
    actions = _visible(PlanningAction.objects.filter(plan_revision=revision), user, cycle)
    return dict(actions.values_list("pk", "code"))


def budget_plan_workbook(revision, user) -> bytes:
    from governance.expense_nature import expenditure_classes
    from governance.services.planning_tactical import _class_label

    cycle = revision.plan.cycle
    actions = _visible_action_codes(revision, user, cycle)
    classes = expenditure_classes()
    items = _visible(
        _exportable_rows(
            PlanningBudgetItem.objects.filter(plan_revision=revision),
            _export_units(user),
            "action__execution_unit_id",
        ),
        user,
        cycle,
    )
    rows = [
        [
            item.fiscal_year,
            actions.get(item.action_id, ""),
            item.category,
            item.funding_source,
            item.expense_nature,
            _class_label(item.expense_nature, classes),
            item.planned_amount,
            item.notes,
        ]
        for item in items
    ]
    rows.sort(key=lambda row: (row[0], row[1], row[2]))
    return _xlsx(rows, str(revision), headers=BUDGET_HEADERS, title=gettext("Budget plan"))


def risk_plan_workbook(revision, user) -> bytes:
    cycle = revision.plan.cycle
    units = _export_units(user)
    actions = _visible_action_codes(revision, user, cycle)
    items = list(
        _visible(
            _exportable_rows(
                PlanningRisk.objects.filter(plan_revision=revision), units, "action__execution_unit_id"
            )
            .select_related("owner")
            .order_by("code"),
            user,
            cycle,
        )
    )
    corporate = dict(
        scope_queryset(
            _exportable_rows(
                GovernanceRisk.objects.filter(pk__in={item.linked_risk_id for item in items}), units
            ),
            user,
        ).values_list("pk", "code")
    )
    rows = [
        [
            item.code,
            item.title,
            actions.get(item.action_id, ""),
            item.probability,
            item.impact,
            item.score,
            item.get_response_display(),
            item.trigger,
            item.treatment,
            item.contingency,
            _person(item.owner),
            format_date(item.due_date),
            corporate.get(item.linked_risk_id, ""),
        ]
        for item in items
    ]
    return _xlsx(rows, str(revision), headers=RISK_HEADERS, title=gettext("Risk plan"))


def _person(user) -> str:
    return (user.get_full_name() or user.get_username()) if user else ""


def _import_rows(content: bytes) -> list[tuple[int, dict[str, str]]]:
    if len(content) > MAX_IMPORT_BYTES:
        raise ValidationError(gettext("The file is too large. Split it into smaller files."))
    try:
        text = content.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise ValidationError(gettext("CSV should use UTF-8 encoding.")) from exc
    if "\x00" in text:
        raise ValidationError(gettext("CSV contains invalid bytes NUL for UTF-8 text."))
    for delimiter in (";", ","):
        reader = csv.reader(io.StringIO(text, newline=""), delimiter=delimiter, strict=True)
        try:
            headers = [value.strip().lower() for value in next(reader)]
        except (StopIteration, csv.Error):
            continue
        if not REQUIRED_IMPORT_COLUMNS.issubset(headers):
            continue
        if len(set(headers)) != len(headers):
            raise ValidationError(gettext("The CSV header contains duplicate columns."))
        rows = []
        try:
            for number, values in enumerate(reader, start=2):
                if not any(value.strip() for value in values):
                    continue
                if len(values) != len(headers):
                    raise ValidationError(
                        gettext("Line {value0} has {value1} fields; {value2} were expected.").format(
                            value0=number, value1=len(values), value2=len(headers)
                        )
                    )
                if len(rows) >= MAX_IMPORT_ROWS:
                    raise ValidationError(
                        gettext("Import at most {value0} needs at a time.").format(value0=MAX_IMPORT_ROWS)
                    )
                rows.append((number, dict(zip(headers, (value.strip() for value in values), strict=True))))
        except csv.Error as exc:
            raise ValidationError(
                gettext("Structurally invalid CSV near line {value0}.").format(value0=reader.line_num)
            ) from exc
        if not rows:
            raise ValidationError(gettext("The file has no need to import."))
        return rows
    raise ValidationError(
        gettext("The CSV header must contain the columns: {value0}.").format(value0=", ".join(IMPORT_COLUMNS))
    )


@transaction.atomic
def import_draft_needs(campaign, actor, content: bytes) -> list[PlanningNeed]:
    """Create draft needs from a CSV; any invalid line rejects the whole file, naming every error."""
    from work.project_services import lock_graph

    lock_graph()
    campaign = (
        PlanningNeedCampaign.objects.select_for_update(of=("self",))
        .select_related("foundation__cycle")
        .get(pk=campaign.pk)
    )
    planning_access.ensure_need_campaign_collecting(campaign)
    units = {unit.code.upper(): unit for unit in domain.need_contributor_units(actor, campaign)}
    if not units:
        raise PermissionDenied(gettext("You can't contribute to this campaign."))
    categories = {value.casefold(): value for value in PlanningNeedCategory.values}
    categories.update({str(label).casefold(): value for value, label in PlanningNeedCategory.choices})
    errors, created = [], []
    for number, values in _import_rows(content):
        unit = units.get(values.get("unit", "").upper())
        category_text = values.get("category", "")
        category = categories.get(category_text.casefold())
        if unit is None:
            errors.append(
                gettext("Line {value0}: unit {value1} is not one you can contribute for.").format(
                    value0=number, value1=values.get("unit", "")
                )
            )
            continue
        if category is None:
            errors.append(
                gettext("Line {value0}: unknown category {value1}.").format(
                    value0=number, value1=category_text
                )
            )
            continue
        need = PlanningNeed(
            campaign=campaign,
            unit=unit,
            requester=actor,
            code=values.get("code", ""),
            category=category,
            title=values.get("title", ""),
            description=values.get("description", ""),
            justification=values.get("justification", ""),
            expected_outcome=values.get("expected_outcome", ""),
            state=PlanningNeedState.DRAFT,
        )
        try:
            domain.ensure_need_contributor(actor, campaign, unit)
            need.full_clean()
            with transaction.atomic():
                need.save()
        except (ValidationError, IntegrityError) as exc:
            detail = (
                " ".join(exc.messages) if isinstance(exc, ValidationError) else gettext("Duplicate code.")
            )
            errors.append(gettext("Line {value0}: {value1}").format(value0=number, value1=detail))
        except PermissionDenied as exc:
            errors.append(gettext("Line {value0}: {value1}").format(value0=number, value1=exc))
        else:
            created.append(need)
    if errors:
        raise ValidationError(errors)
    return created
