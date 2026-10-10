from __future__ import annotations

from collections.abc import Iterable
from urllib.parse import urlencode

from django.utils.translation import gettext

# Rows per page on every management list, so paging feels the same everywhere.
PAGE_SIZE = 30


def search_filter(
    name: str,
    label: str,
    value: str,
    *,
    placeholder: str = "",
    wide: bool = True,
) -> dict:
    return {
        "type": "search",
        "name": name,
        "id": f"list-filter-{name}",
        "label": label,
        "value": value,
        "placeholder": placeholder,
        "wide": wide,
    }


def date_filter(name: str, label: str, value: str) -> dict:
    return {
        "type": "date",
        "name": name,
        "id": f"list-filter-{name}",
        "label": label,
        "value": value,
        "wide": False,
    }


def choice_filter(
    name: str,
    label: str,
    value: str,
    choices: Iterable[tuple[object, object]],
    *,
    empty_label: str | None = None,
    wide: bool = False,
) -> dict:
    return {
        "type": "select",
        "name": name,
        "id": f"list-filter-{name}",
        "label": label,
        "value": value,
        "choices": [(str(option_value), str(option_label)) for option_value, option_label in choices],
        "empty_label": gettext("All") if empty_label is None else empty_label,
        "wide": wide,
    }


def list_filter_context(
    *,
    clear_url: str,
    total: int,
    controls: Iterable[dict],
    active_labels: Iterable[str | None],
    filter_id: str,
    hidden: dict[str, str] | None = None,
) -> dict:
    controls = list(controls)
    # The search box sits outside the Filters popover, which the template renders for a leading search only.
    search = next((control for control in controls if control["type"] == "search"), None)
    if search is not None:
        controls = [search, *(control for control in controls if control is not search)]
    return {
        "filter_controls": controls,
        "filter_hidden": [(name, value) for name, value in (hidden or {}).items() if value],
        "filter_total": total,
        "active_filter": " · ".join(str(label) for label in active_labels if label),
        "clear_filter_url": clear_url,
        "filter_id": filter_id,
    }


def apply_sort(queryset, request, whitelist: dict, default=None):
    """Order `queryset` from the request's ``?sort=`` value, checked against `whitelist`.

    `whitelist` maps a public sort key to one or more model field names (in
    ascending order); a leading "-" on the request value reverses every field.
    An unknown, missing, or empty key leaves the queryset ordered by `default`
    (an `order_by()` argument tuple), or untouched when `default` is None. `pk`
    is appended as a stable tiebreaker whenever a whitelisted key is applied,
    so pagination stays stable when the sorted field repeats or is nullable.
    """
    raw = request.GET.get("sort", "")
    key = raw[1:] if raw.startswith("-") else raw
    fields = whitelist.get(key)
    if not fields:
        return queryset.order_by(*default) if default else queryset
    if isinstance(fields, str):
        fields = (fields,)
    if raw.startswith("-"):
        fields = tuple(f"-{field}" for field in fields)
    return queryset.order_by(*fields, "pk")


def status_tabs_context(
    params,
    *,
    parameter: str,
    choices: Iterable[tuple[object, object]],
    clear_url: str,
    default: str = "ACTIVE",
    conflicts: dict[str, dict[str, str]] | None = None,
    all_label: str | None = None,
) -> dict:
    """Build canonical status tabs while preserving unrelated query filters."""
    choices = [(str(value), str(label)) for value, label in choices]
    values = {value for value, _ in choices}
    raw_value = params.get(parameter) if parameter in params else default
    invalid = raw_value not in {"", *values}
    selected = None if invalid else raw_value

    ordered = sorted(choices, key=lambda choice: choice[0] != default)
    ordered.append(("", all_label or gettext("All")))
    tabs = []
    for value, label in ordered:
        query = params.copy()
        query.pop("page", None)
        query[parameter] = value
        for conflict_parameter, requirements in (conflicts or {}).items():
            conflict_value = query.get(conflict_parameter, "")
            required_status = requirements.get(conflict_value)
            if required_status is not None and required_status != value:
                query.pop(conflict_parameter, None)
        tabs.append(
            {"value": value, "label": label, "url": f"?{query.urlencode()}", "active": value == selected}
        )

    clear_query = {parameter: selected if selected is not None else default}
    clear_filter_url = f"{clear_url}?{urlencode(clear_query)}"
    return {
        "status_filter_parameter": parameter,
        "status_filter_selected": selected,
        "status_filter_invalid": invalid,
        "status_filter_tabs": tabs,
        "status_filter_clear_url": clear_filter_url,
    }
