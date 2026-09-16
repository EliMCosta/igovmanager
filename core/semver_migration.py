"""Deterministic historical mapping, shared by the read-only preflight and migration.

This mapping is a migration contract: do not change its numbering policy.
"""

import re
from collections import defaultdict

# table, scope columns, original ordinal, origin column
SPECS = (
    ("governance_planningfoundationrevision", ("cycle_id",), "revision", "predecessor_id"),
    ("governance_ictplanrevision", ("plan_id",), "revision", "predecessor_id"),
    ("governance_guidingdocumentrevision", ("document_id",), "revision", None),
    ("governance_riskpolicy", (), "version", None),
    ("governance_processmodelrevision", ("version_process_id",), None, "parent_id"),
    ("governance_grcreport", ("version_series",), "version", "predecessor_id"),
    ("governance_publishedsnapshot", ("publication_id",), "revision", None),
    ("compliance_baselinerevision", ("program_id",), "revision", None),
    ("compliance_controltestrevision", ("test_id",), "version", None),
    ("compliance_externalauditdiligenceresponse", ("diligence_id",), "revision", None),
    ("compliance_findingresponse", ("finding_id",), "revision", None),
)
TARGETS = (
    "product",
    "service",
    "application",
    "configuration_item",
    "technical_document",
    "guiding_document",
)
PROFILE = re.compile(r"(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)(-(alpha|beta|rc)\.[1-9][0-9]*)?")


def read_rows(connection, table, wanted):
    # Historical reports can contain large snapshots: mapping only needs identities.
    with connection.cursor() as cursor:
        available = {column.name for column in connection.introspection.get_table_description(cursor, table)}
        columns = sorted(set(wanted) & available)
        quote = connection.ops.quote_name
        cursor.execute(f"SELECT {', '.join(map(quote, columns))} FROM {quote(table)}")
        columns = [column[0] for column in cursor.description]
        return [dict(zip(columns, row, strict=True)) for row in cursor.fetchall()]


def mapping(connection):
    groups = defaultdict(list)
    updates = []
    cycles = {
        str(row["id"]): row["process_id"]
        for row in read_rows(connection, "governance_processcycle", ["id", "process_id"])
    }
    documents = {}
    for table, scope, ordinal, origin in SPECS:
        rows = read_rows(
            connection,
            table,
            ["id", *scope, ordinal, origin, "semver", "created_at", "published_at", "cycle_id"],
        )
        lookup = {str(row["id"]): row for row in rows}
        for row in rows:
            extra = {}
            if table == "governance_processmodelrevision":
                extra["version_process_id"] = cycles[str(row["cycle_id"])]
            if table == "governance_grcreport":
                root, visited = row, set()
                while root["predecessor_id"]:
                    if str(root["id"]) in visited:
                        raise ValueError(f"Cyclic report lineage: {row['id']}")
                    visited.add(str(root["id"]))
                    root = lookup[str(root["predecessor_id"])]
                extra["version_series"] = root["id"]
            identity = (table, *(str(extra.get(name, row.get(name))) for name in scope))
            unit = {
                "table": table,
                "id": row["id"],
                "original": row.get(ordinal, ""),
                "scope": identity,
                "semver": row.get("semver") or "",
                "extra": extra,
                "sort": (
                    row.get(ordinal) or 0,
                    str(row.get("created_at", row.get("published_at", ""))),
                    str(row["id"]),
                ),
            }
            groups[identity].append(unit)
            if table == "governance_guidingdocumentrevision":
                documents[str(row["id"])] = unit
    catalog_rows = read_rows(
        connection,
        "governance_itemversion",
        [
            "id",
            "label",
            "origin_id",
            "guiding_revision_id",
            "created_at",
            *[f"{name}_id" for name in TARGETS],
        ],
    )
    catalog_by_id = {str(row["id"]): row for row in catalog_rows}
    for row in catalog_rows:
        targets = [name for name in TARGETS if row[f"{name}_id"]]
        if len(targets) != 1:
            raise ValueError(f"Invalid catalog target: {row['id']}")
        target = targets[0]
        if row["origin_id"]:
            parent = catalog_by_id.get(str(row["origin_id"]))
            if (
                not parent
                or parent[f"{target}_id"] != row[f"{target}_id"]
                or str(parent["id"]) == str(row["id"])
            ):
                raise ValueError(f"Inconsistent catalog origin: {row['id']}")
        identity = ("governance_itemversion", target, str(row[f"{target}_id"]))
        unit = {
            "table": "governance_itemversion",
            "id": row["id"],
            "original": row["label"],
            "scope": identity,
            "semver": row["label"],
            "extra": {},
            "sort": (0, str(row["created_at"]), str(row["id"])),
        }
        if target == "guiding_document":
            document = documents.get(str(row["guiding_revision_id"]))
            if not document or document["scope"][1] != str(row["guiding_document_id"]):
                raise ValueError(f"Inconsistent document version: {row['id']}")
            if "catalog" in document:
                raise ValueError(f"Repeated document revision: {row['id']}")
            document["catalog"] = unit
            if PROFILE.fullmatch(row["label"]):
                if document["semver"] and document["semver"] != row["label"]:
                    raise ValueError(f"Conflicting document version: {row['id']}")
                document["semver"] = row["label"]
        else:
            groups[identity].append(unit)
    for identity, units in sorted(groups.items()):
        used = set()
        for unit in units:
            value = unit["semver"]
            if PROFILE.fullmatch(value):
                if value in used:
                    raise ValueError(f"Duplicate version {value}: {identity}")
                used.add(value)
        counter = 1
        for unit in sorted(units, key=lambda unit: unit["sort"]):
            value = unit["semver"]
            if not PROFILE.fullmatch(value):
                while f"0.0.{counter}" in used:
                    counter += 1
                value = f"0.0.{counter}"
                used.add(value)
                counter += 1
            for record in [unit, *([unit["catalog"]] if "catalog" in unit else [])]:
                field = "label" if record["table"] == "governance_itemversion" else "semver"
                values = {**record["extra"], field: value}
                if field == "label" and value != record["original"]:
                    values["legacy_label"] = record["original"]
                updates.append({**record, "proposed": value, "values": values})
    return updates
