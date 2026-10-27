"""Read-only platform processes displayed alongside the organizational catalog."""

from core.list_filters import filter_values
from governance import process_reference as reference


def platform_process_groups(params, *, lifecycle, focus, invalid=False):
    # Organizational ownership/review metadata does not apply to platform definitions.
    if (
        invalid
        or filter_values(params, "origin") == ["organization"]
        or (
            filter_values(params, "lifecycle", lifecycle)
            and "ACTIVE" not in filter_values(params, "lifecycle", lifecycle)
        )
        or (filter_values(params, "focus", focus) and "active" not in filter_values(params, "focus", focus))
        or (
            filter_values(params, "classification_level")
            and "PROCESS" not in filter_values(params, "classification_level")
        )
        or params.get("parent", "").strip()
        or params.get("owner", "").strip()
    ):
        return []

    entries = reference.entries()
    query = params.get("q", "").strip().casefold()
    groups = {}
    for source in entries.values():
        if source["level"] != "PROCESS":
            continue
        process = reference.localized(source)
        group = reference.localized(entries[process["parent"]])
        category = reference.localized(entries[group["parent"]])
        if query and not any(
            query in str(row.get(field, "")).casefold()
            for row in (source, process, group, category)
            for field in ("code", "name", "description", "purpose")
        ):
            continue
        groups.setdefault(group["key"], {"category": category, "group": group, "processes": []})[
            "processes"
        ].append(process)

    sort = params.get("sort", "")
    if sort.lstrip("-") in {"code", "name"}:
        for group in groups.values():
            group["processes"].sort(
                key=lambda row: row[sort.lstrip("-")].casefold(), reverse=sort.startswith("-")
            )
    order = {key: index for index, key in enumerate(entries)}
    return sorted(
        groups.values(), key=lambda row: (order[row["category"]["key"]], order[row["group"]["key"]])
    )
