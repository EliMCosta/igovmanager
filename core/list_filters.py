from __future__ import annotations

from collections.abc import Iterable
from urllib.parse import urlencode

from django.db.models import Q, QuerySet
from django.utils.translation import gettext

# Rows per page on every management list, so paging feels the same everywhere.
PAGE_SIZE = 30


def filter_snapshot(params, keys):
    """Persist repeated choices while keeping historical single-value snapshots readable."""
    params = query_params(params)
    result = {}
    for key in keys:
        if key not in params:
            continue
        values = filter_values(params, key)
        result[key] = values if len(values) > 1 else (values[0] if values else "")
    return result


def query_params(params):
    """Restore a query dictionary from JSON filter snapshots without flattening arrays."""
    from django.http import QueryDict

    if isinstance(params, QueryDict):
        return params
    query = QueryDict(mutable=True)
    for key, value in (params or {}).items():
        query.setlist(
            key, [str(item) for item in value] if isinstance(value, (list, tuple)) else [str(value)]
        )
    return query


def filter_values(params, name, default="", *, allowed=None):
    """Read repeated query parameters or persisted scalar/list values, in stable order."""
    if name not in params:
        raw = default
    else:
        raw = params.getlist(name) if hasattr(params, "getlist") else params[name]
    if not isinstance(raw, (list, tuple, set)):
        raw = [raw]
    values = list(
        dict.fromkeys(str(value).strip() for value in raw if value is not None and str(value).strip())
    )
    if allowed is not None:
        valid = {str(value) for value in allowed}
        values = [value for value in values if value in valid]
    return values


def filter_field(records, params, name, field, *, default="", allowed=None, true_value=None):
    """Use one IN predicate for direct fields, including two-valued boolean filters."""
    values = filter_values(params, name, default, allowed=allowed)
    if not values:
        return records
    if true_value is not None:
        values = list(dict.fromkeys(value == true_value for value in values))
    return records.filter(**{f"{field}__in": values})


def filter_options(records, params, name, selected, predicate, *, allowed=None):
    """Apply alternatives to the same authorized input, then intersect subsequent fields.

    Existing scalar predicates can contain annotations, exclusions and computed sets.
    A PK subquery preserves those semantics without multiplying rows or executing a
    database query per option. In-memory lists keep their input order as well.
    """
    values = filter_values(params, name, selected, allowed=allowed)
    if not values:
        return predicate(records, "")
    if len(values) == 1:
        return predicate(records, values[0])
    if isinstance(records, tuple) and all(isinstance(part, QuerySet) for part in records):
        branches = [predicate(records, value) for value in values]
        result = []
        for index, source in enumerate(records):
            condition = Q(pk__in=[])
            for branch in branches:
                condition |= Q(pk__in=branch[index].order_by().values("pk"))
            result.append(source.filter(condition))
        return tuple(result)
    if isinstance(records, QuerySet):
        condition = Q(pk__in=[])
        for value in values:
            branch = predicate(records.all(), value)
            condition |= Q(pk__in=branch.order_by().values("pk"))
        return records.filter(condition)
    source = list(records)
    selected_ids = {id(item) for value in values for item in predicate(list(source), value)}
    return [item for item in source if id(item) in selected_ids]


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
    value: str | list[str],
    choices: Iterable[tuple[object, object]],
    *,
    empty_label: str | None = None,
    wide: bool = False,
    multiple: bool = True,
) -> dict:
    return {
        "multiple": multiple,
        "values": filter_values({"value": value}, "value"),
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
    raw_values = filter_values(params, parameter, default)
    invalid = any(value not in values for value in raw_values)
    selected = None if invalid else (raw_values[-1] if raw_values else "")

    ordered = sorted(choices, key=lambda choice: choice[0] != default)
    ordered.append(("", all_label or gettext("All")))
    tabs = []
    for value, label in ordered:
        query = params.copy()
        for key in list(query):
            if key.startswith("page") or key.endswith("_page") or key == "groups":
                query.pop(key, None)
        query[parameter] = value
        for conflict_parameter, requirements in (conflicts or {}).items():
            conflict_values = filter_values(query, conflict_parameter)
            compatible = [item for item in conflict_values if requirements.get(item) in {None, value}]
            if compatible != conflict_values:
                if compatible:
                    query.setlist(conflict_parameter, compatible)
                else:
                    query.pop(conflict_parameter, None)
        tabs.append(
            {
                "value": value,
                "label": label,
                "url": f"?{query.urlencode()}",
                "active": not invalid and ((not raw_values and value == "") or raw_values == [value]),
            }
        )

    clear_query = {parameter: default}
    for key in params:
        if key.startswith("scope_") or key in {"view", "tab", "personal_unit", "personal_mode"}:
            clear_query[key] = params.get(key)
    clear_filter_url = f"{clear_url}?{urlencode(clear_query)}"
    return {
        "status_filter_parameter": parameter,
        "status_filter_choices": choices,
        "status_filter_values": raw_values,
        "status_filter_selected": selected,
        "status_filter_invalid": invalid,
        "status_filter_tabs": tabs,
        "status_filter_clear_url": clear_filter_url,
    }
