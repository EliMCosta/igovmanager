"""Spreadsheet exchange for ICT planning (SISP annexes travel as spreadsheets).

Exports: the prioritized needs inventory and the action plan of one plan revision, limited to
what the requester may see in the cycle. Import: draft needs from a CSV, created exactly as the
need form would create them (same contributor, unit and campaign rules), all or nothing.
"""

from __future__ import annotations

import csv
import io

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, transaction
from django.utils.translation import gettext, gettext_lazy

from core.localization import format_date
from core.models import CapabilityCode
from core.permissions import has_action_capability
from governance.models import PlanningAction, PlanningNeed, PlanningNeedCategory, PlanningNeedState
from governance.services import planning as domain
from governance.services.exports import _xlsx

MAX_IMPORT_BYTES = 2 * 1024 * 1024
MAX_IMPORT_ROWS = 500
IMPORT_COLUMNS = ("code", "unit", "category", "title", "description", "justification", "expected_outcome")
REQUIRED_IMPORT_COLUMNS = frozenset(
    {"code", "unit", "title", "description", "justification", "expected_outcome"}
)

INVENTORY_HEADERS = (
    gettext_lazy("Rank"),
    gettext_lazy("Code"),
    gettext_lazy("Title"),
    gettext_lazy("Unit"),
    gettext_lazy("Category"),
    gettext_lazy("State"),
    gettext_lazy("Score"),
    gettext_lazy("Decision"),
    gettext_lazy("Covered by an action"),
)
ACTION_HEADERS = (
    gettext_lazy("Code"),
    gettext_lazy("Title"),
    gettext_lazy("Goal"),
    gettext_lazy("Owner"),
    gettext_lazy("Execution unit"),
    gettext_lazy("Planned Start"),
    gettext_lazy("Planned End"),
    gettext_lazy("Estimated effort (person-days)"),
    gettext_lazy("Needs"),
)


def can_export_planning(user) -> bool:
    return any(
        has_action_capability(user, capability, "export")
        for capability in (
            CapabilityCode.PLANNING_MANAGE,
            CapabilityCode.PLANNING_MONITOR,
            CapabilityCode.PLANNING_APPROVE,
        )
    )


def _visible(queryset, user, cycle):
    from governance.services.planning_workspace import visible

    return visible(queryset, user, cycle)


def inventory_workbook(revision, user) -> bytes:
    cycle = revision.plan.cycle
    campaign = getattr(revision.foundation, "need_campaign", None) if revision.foundation_id else None
    needs = (
        list(
            _visible(
                campaign.needs.select_related("unit").prefetch_related("scores__criterion"),
                user,
                cycle,
            )
        )
        if campaign
        else []
    )
    rows = []
    ranked = domain.need_disposition_rows(revision, needs)
    for position, row in enumerate(ranked, start=1):
        need = row["need"]
        rows.append(
            [
                row["rank"] if row["rank"] is not None else position,
                need.code,
                need.title,
                need.unit.code,
                need.get_category_display(),
                need.get_state_display(),
                float(row["score"]),
                row["decision"].get_state_display() if row["decision"] else "",
                gettext("Yes") if row["covered"] else gettext("No"),
            ]
        )
    listed = {row["need"].pk for row in ranked}
    for need in sorted((n for n in needs if n.pk not in listed), key=lambda n: n.code):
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
            ]
        )
    return _xlsx(rows, str(revision), headers=INVENTORY_HEADERS, title=gettext("Needs inventory"))


def action_plan_workbook(revision, user) -> bytes:
    actions = _visible(
        PlanningAction.objects.filter(plan_revision=revision)
        .select_related("goal", "owner", "execution_unit")
        .prefetch_related("needs")
        .order_by("code"),
        user,
        revision.plan.cycle,
    )
    rows = [
        [
            action.code,
            action.title,
            action.goal.code if action.goal_id else "",
            (action.owner.get_full_name() or action.owner.get_username()) if action.owner_id else "",
            action.execution_unit.code if action.execution_unit_id else "",
            format_date(action.planned_start),
            format_date(action.planned_end),
            float(action.estimated_person_days) if action.estimated_person_days is not None else "",
            ", ".join(sorted(need.code for need in action.needs.all())),
        ]
        for action in actions
    ]
    return _xlsx(rows, str(revision), headers=ACTION_HEADERS, title=gettext("Action plan"))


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
        rows = []
        try:
            for number, values in enumerate(reader, start=2):
                if not any(value.strip() for value in values):
                    continue
                if len(values) != len(headers):
                    raise ValidationError(
                        gettext("The {value0} line has {value1} fields; {value2} were expected.").format(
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
    domain.ensure_need_campaign_collecting(campaign)
    units = {unit.code.upper(): unit for unit in domain.need_contributor_units(actor, campaign)}
    if not units:
        raise PermissionDenied(gettext("You can't contribute to this campaign."))
    categories = {value: value for value in PlanningNeedCategory.values}
    categories.update({str(label).casefold(): value for value, label in PlanningNeedCategory.choices})
    errors, created = [], []
    for number, values in _import_rows(content):
        unit = units.get(values.get("unit", "").upper())
        category_text = values.get("category", "")
        category = categories.get(category_text) or categories.get(category_text.casefold())
        if unit is None:
            errors.append(
                gettext("Line {value0}: unit {value1} is not one you can contribute for.").format(
                    value0=number, value1=values.get("unit", "")
                )
            )
            continue
        if category_text and category is None:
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
            category=category or PlanningNeedCategory.OTHER,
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
