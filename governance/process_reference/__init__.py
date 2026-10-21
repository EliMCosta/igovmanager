"""Versioned descriptions of the workflows implemented by iGovManager."""

import html
import json
import re
from copy import deepcopy
from functools import lru_cache
from pathlib import Path

ROOT = Path(__file__).parent

# The catalog text is English source; readers get it through gettext at display time.
TRANSLATION_CONTEXT = "process reference"
TEXT_FIELDS = (
    "name",
    "level_label",
    "description",
    "purpose",
    "inputs",
    "outputs",
    "trigger",
    "actor",
    "instructions",
    "prerequisites",
    "completion_evidence",
)
NESTED_TEXT_FIELDS = {
    "destinations": ("label",),
    "measures": ("name", "calculation", "source", "frequency", "owner", "limits"),
    "related": ("name",),
    "nodes": ("name",),
}


@lru_cache(maxsize=1)
def catalog():
    return json.loads((ROOT / "catalog.json").read_text(encoding="utf-8"))


@lru_cache(maxsize=1)
def entries():
    return {entry["key"]: entry for entry in catalog()["entries"]}


def get(key):
    # Callers receive independent data; requests must not mutate the shared catalog.
    return deepcopy(entries()[key])


def children(key):
    return [deepcopy(entry) for entry in entries().values() if entry["parent"] == key]


def ancestors(key):
    result = []
    entry = get(key)
    while entry["parent"]:
        entry = get(entry["parent"])
        result.insert(0, entry)
    return result


def branch(key):
    entry = get(key)
    return [entry, *(row for child in children(key) for row in branch(child["key"]))]


@lru_cache(maxsize=128)
def diagram(key):
    entry = entries()[key]
    if entry["level"] not in {"PROCESS", "ACTIVITY"}:
        return ""
    return (ROOT / "diagrams" / f"{key}.bpmn").read_text(encoding="utf-8")


def _map_text(entry, function):
    def text(value):
        return function(value) if isinstance(value, str) and value else value

    result = {**entry, **{field: text(entry[field]) for field in TEXT_FIELDS if field in entry}}
    for field in ("rules", "decisions", "annotations"):
        if isinstance(entry.get(field), list):
            result[field] = [text(value) for value in entry[field]]
    for field, keys in NESTED_TEXT_FIELDS.items():
        if isinstance(entry.get(field), list):
            result[field] = [
                {**row, **{key: text(row[key]) for key in keys if key in row}}
                if isinstance(row, dict)
                else row
                for row in entry[field]
            ]
    if isinstance(entry.get("outline"), list):
        result["outline"] = [_map_text(step, function) for step in entry["outline"]]
    if isinstance(entry.get("xml"), str) and entry["xml"]:
        # Diagram labels follow the reader's language; ids, and so overlays and links, stay unchanged.
        result["xml"] = re.sub(
            r'(\bname=")([^"]*)(")',
            # A literal line break in an attribute would be read back as a space; keep it as &#10;.
            lambda match: match[1]
            + html.escape(text(html.unescape(match[2])), quote=True).replace("\n", "&#10;")
            + match[3],
            entry["xml"],
        )
        # Text annotations are visible diagram content, like node and flow names.
        result["xml"] = re.sub(
            r"(<(?:\w+:)?text>)([^<]*)(</(?:\w+:)?text>)",
            lambda match: match[1] + html.escape(text(html.unescape(match[2])), quote=False) + match[3],
            result["xml"],
        )
    return result


def localized(entry):
    """Copy of a catalog entry or frozen snapshot with its display text in the active language."""
    from django.utils.translation import pgettext

    return _map_text(entry, lambda value: pgettext(TRANSLATION_CONTEXT, value))


def display_strings():
    """Every catalog text shown to readers, for makemessages."""
    found = []

    def collect(value):
        found.append(value)
        return value

    for entry in catalog()["entries"]:
        _map_text(entry, collect)
        _map_text({"xml": diagram(entry["key"])}, collect)
    found.extend(legacy["name"] for legacy in catalog().get("legacy_references", {}).values())
    return list(dict.fromkeys(found))


def snapshot(key):
    entry = get(key)
    entry["xml"] = diagram(key)
    if entry["level"] == "PROCESS":
        entry["outline"] = branch(key)[1:]
    elif entry["level"] == "ACTIVITY":
        entry["outline"] = children(key)
    entry["schema_version"] = catalog().get("schema_version", 1)
    entry["catalog_version"] = catalog()["version"]
    return entry
