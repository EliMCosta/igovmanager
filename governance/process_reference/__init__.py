"""Versioned descriptions of the workflows implemented by GovTIC."""

import json
from copy import deepcopy
from functools import lru_cache
from pathlib import Path

ROOT = Path(__file__).parent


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
    if entry["level"] != "PROCESS" and not (entry["level"] == "ACTIVITY" and len(children(key)) > 1):
        return ""
    return (ROOT / "diagrams" / f"{key}.bpmn").read_text(encoding="utf-8")


def snapshot(key):
    entry = get(key)
    entry["xml"] = diagram(key)
    if entry["level"] == "PROCESS":
        entry["outline"] = branch(key)[1:]
    elif entry["xml"]:
        entry["outline"] = children(key)
        for index, task in enumerate(entry["outline"], 1):
            task["element_id"] = f"Activity_task_{index}"
    entry["catalog_version"] = catalog()["version"]
    return entry
