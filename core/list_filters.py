from __future__ import annotations

from collections.abc import Iterable

from django.utils.translation import gettext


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
    empty_label: str = gettext("All"),
    wide: bool = False,
) -> dict:
    return {
        "type": "select",
        "name": name,
        "id": f"list-filter-{name}",
        "label": label,
        "value": value,
        "choices": [(str(option_value), str(option_label)) for option_value, option_label in choices],
        "empty_label": empty_label,
        "wide": wide,
    }


def list_filter_context(
    *,
    clear_url: str,
    total: int,
    controls: Iterable[dict],
    active_labels: Iterable[str | None],
    filter_id: str,
) -> dict:
    return {
        "filter_controls": list(controls),
        "filter_total": total,
        "active_filter": " · ".join(str(label) for label in active_labels if label),
        "clear_filter_url": clear_url,
        "filter_id": filter_id,
    }
