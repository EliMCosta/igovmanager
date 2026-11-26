"""Automatic content-based equivalence engine across SCF catalog editions."""

from __future__ import annotations

from collections import defaultdict, deque

from django.db import DEFAULT_DB_ALIAS
from django.db.models import Q

from compliance.models import (
    EquivalenceMatchKind,
    SCFAssessmentObjective,
    SCFCatalogRelease,
    SCFControl,
    SCFControlEquivalence,
    SCFObjectiveEquivalence,
)
from compliance.scf_versioning import control_body_hash, objective_statement_hash


def _match_objectives(
    old_aos: list[tuple[str, str]],
    new_aos: list[tuple[str, str]],
) -> list[dict]:
    """Match old -> new Assessment Objectives by exact code first, then unique identical statement hash."""
    pairs: list[dict] = []
    old_by_code = {code: shash for code, shash in old_aos}
    new_by_code = {code: shash for code, shash in new_aos}
    matched_old: set[str] = set()
    matched_new: set[str] = set()

    # Pass 1: exact AO code + identical statement hash.
    for code in sorted(set(old_by_code) & set(new_by_code)):
        if old_by_code[code] and old_by_code[code] == new_by_code[code]:
            pairs.append(
                {
                    "old_code": code,
                    "new_code": code,
                    "match_kind": EquivalenceMatchKind.EXACT_CODE,
                }
            )
            matched_old.add(code)
            matched_new.add(code)

    # Pass 2: renumbered AO with unique identical statement hash (1-to-1).
    old_by_hash: defaultdict[str, list[str]] = defaultdict(list)
    for code, shash in old_aos:
        if code not in matched_old and shash:
            old_by_hash[shash].append(code)
    new_by_hash: defaultdict[str, list[str]] = defaultdict(list)
    for code, shash in new_aos:
        if code not in matched_new and shash:
            new_by_hash[shash].append(code)

    for shash in sorted(set(old_by_hash) & set(new_by_hash)):
        if len(old_by_hash[shash]) == 1 and len(new_by_hash[shash]) == 1:
            old_code = old_by_hash[shash][0]
            new_code = new_by_hash[shash][0]
            pairs.append(
                {
                    "old_code": old_code,
                    "new_code": new_code,
                    "match_kind": EquivalenceMatchKind.CONTENT_EXACT,
                }
            )
            matched_old.add(old_code)
            matched_new.add(new_code)
    return pairs


def compute_equivalences_for_preview(
    source_release: SCFCatalogRelease | None,
    new_controls_data: dict,
    new_objectives_data: dict,
    *,
    equivalence_overrides: dict[str, str] | None = None,
    using: str = DEFAULT_DB_ALIAS,
) -> dict:
    """Compare an extracted edition against ``source_release`` and build control/AO equivalence plan."""
    overrides = {str(k).strip(): str(v).strip() for k, v in (equivalence_overrides or {}).items()}
    new_aos_by_ctrl: defaultdict[str, list[tuple[str, str]]] = defaultdict(list)
    new_ao_stmts_by_ctrl: defaultdict[str, list[str]] = defaultdict(list)
    for item in new_objectives_data.get("objectives", []):
        shash = item.get("statement_hash") or objective_statement_hash(item["statement"])
        new_aos_by_ctrl[item["control"]].append((item["code"], shash))
        new_ao_stmts_by_ctrl[item["control"]].append(item["statement"])

    new_controls: dict[str, dict] = {}
    for item in new_controls_data.get("controls", []):
        ao_list = new_aos_by_ctrl.get(item["code"], [])
        bhash = item.get("body_hash") or control_body_hash(
            title=item["title"],
            description=item["description"],
            question=item["question"],
            maturity_criteria=item["maturity_criteria"],
            deprecated=item["deprecated"],
            objective_statements=new_ao_stmts_by_ctrl.get(item["code"], ()),
        )
        new_controls[item["code"]] = {
            "code": item["code"],
            "title": item["title"],
            "content_hash": item["content_hash"],
            "requirement_hash": item.get("requirement_hash", ""),
            "body_hash": bhash,
            "deprecated": bool(item["deprecated"]),
            "aos": ao_list,
        }

    if source_release is None:
        return {
            "source_release_id": "",
            "from_version": "",
            "control_pairs": [],
            "renamed_identical": [],
            "diff": {
                "from_version": "",
                "controls_added": len(new_controls),
                "controls_changed": 0,
                "controls_removed": 0,
                "controls_unchanged": 0,
                "controls_requirement_changed": 0,
                "controls_metadata_only": 0,
                "controls_newly_deprecated": 0,
                "controls_renamed_identical": 0,
                "objectives_renumbered": 0,
                "sources_added": len(new_controls_data.get("sources", [])),
                "sources_removed": 0,
                "mappings_added": new_controls_data.get("summary", {}).get("external_mappings", 0),
                "mappings_removed": 0,
                "renamed_controls": [],
            },
        }

    old_aos_by_ctrl: defaultdict[str, list[tuple[str, str]]] = defaultdict(list)
    for ctrl_code, ao_code, stmt, shash in (
        SCFAssessmentObjective.objects.using(using)
        .filter(control__release=source_release)
        .values_list("control__code", "code", "statement", "statement_hash")
    ):
        old_aos_by_ctrl[ctrl_code].append((ao_code, shash or objective_statement_hash(stmt)))

    old_controls: dict[str, dict] = {}
    for ctrl in SCFControl.objects.using(using).filter(release=source_release):
        old_controls[ctrl.code] = {
            "code": ctrl.code,
            "title": ctrl.title,
            "content_hash": ctrl.content_hash,
            "requirement_hash": ctrl.requirement_hash,
            "body_hash": ctrl.body_hash,
            "deprecated": bool(ctrl.deprecated),
            "aos": old_aos_by_ctrl.get(ctrl.code, []),
        }

    control_pairs: list[dict] = []
    matched_old: set[str] = set()
    matched_new: set[str] = set()
    unchanged = 0
    req_changed = 0
    meta_only = 0
    newly_deprecated = 0

    # Pass 1: exact control code match.
    for code in sorted(set(old_controls) & set(new_controls)):
        old_c = old_controls[code]
        new_c = new_controls[code]
        content_equal = bool(old_c["body_hash"] and old_c["body_hash"] == new_c["body_hash"])
        ao_pairs = _match_objectives(old_c["aos"], new_c["aos"])
        control_pairs.append(
            {
                "old_code": code,
                "new_code": code,
                "old_title": old_c["title"],
                "new_title": new_c["title"],
                "match_kind": EquivalenceMatchKind.EXACT_CODE,
                "content_equal": content_equal,
                "ao_pairs": ao_pairs,
            }
        )
        matched_old.add(code)
        matched_new.add(code)
        if not old_c["deprecated"] and new_c["deprecated"]:
            newly_deprecated += 1
        if content_equal and old_c["content_hash"] == new_c["content_hash"]:
            unchanged += 1
        elif content_equal:
            meta_only += 1
        else:
            req_changed += 1

    # Pass 2: explicit manual equivalence overrides (for renamed/moved controls).
    for old_code, target_code in sorted(overrides.items()):
        if old_code in matched_old or old_code not in old_controls:
            continue
        if not target_code:
            # Explicit rejection of auto-rename for this old_code.
            matched_old.add(old_code)
            continue
        if target_code in matched_new or target_code not in new_controls:
            continue
        old_c = old_controls[old_code]
        new_c = new_controls[target_code]
        content_equal = bool(old_c["body_hash"] and old_c["body_hash"] == new_c["body_hash"])
        control_pairs.append(
            {
                "old_code": old_code,
                "new_code": target_code,
                "old_title": old_c["title"],
                "new_title": new_c["title"],
                "match_kind": EquivalenceMatchKind.MANUAL,
                "content_equal": content_equal,
                "ao_pairs": _match_objectives(old_c["aos"], new_c["aos"]),
            }
        )
        matched_old.add(old_code)
        matched_new.add(target_code)

    # Pass 3: unique 1-to-1 content-identical match across unmapped old/new controls.
    old_by_body: defaultdict[str, list[str]] = defaultdict(list)
    for code, data in old_controls.items():
        if code not in matched_old and data["body_hash"]:
            old_by_body[data["body_hash"]].append(code)
    new_by_body: defaultdict[str, list[str]] = defaultdict(list)
    for code, data in new_controls.items():
        if code not in matched_new and data["body_hash"]:
            new_by_body[data["body_hash"]].append(code)

    for bhash in sorted(set(old_by_body) & set(new_by_body)):
        if len(old_by_body[bhash]) == 1 and len(new_by_body[bhash]) == 1:
            old_code = old_by_body[bhash][0]
            new_code = new_by_body[bhash][0]
            old_c = old_controls[old_code]
            new_c = new_controls[new_code]
            control_pairs.append(
                {
                    "old_code": old_code,
                    "new_code": new_code,
                    "old_title": old_c["title"],
                    "new_title": new_c["title"],
                    "match_kind": EquivalenceMatchKind.CONTENT_EXACT,
                    "content_equal": True,
                    "ao_pairs": _match_objectives(old_c["aos"], new_c["aos"]),
                }
            )
            matched_old.add(old_code)
            matched_new.add(new_code)

    renamed_identical = [
        {
            "old_code": pair["old_code"],
            "new_code": pair["new_code"],
            "title": pair["new_title"],
            "match_kind": pair["match_kind"],
            "content_equal": pair["content_equal"],
            "ao_matched": len(pair["ao_pairs"]),
        }
        for pair in control_pairs
        if pair["old_code"] != pair["new_code"]
    ]
    ao_renumbered = sum(
        1 for pair in control_pairs for ao in pair["ao_pairs"] if ao["old_code"] != ao["new_code"]
    )
    old_source_keys = set(source_release.reference_sources.using(using).values_list("key", flat=True))
    new_source_keys = {src["key"] for src in new_controls_data.get("sources", [])}
    old_mappings = source_release.summary.get("external_mappings", 0)
    new_mappings = new_controls_data.get("summary", {}).get("external_mappings", 0)

    removed_count = len(set(old_controls) - {p["old_code"] for p in control_pairs})
    added_count = len(set(new_controls) - {p["new_code"] for p in control_pairs})

    return {
        "source_release_id": str(source_release.pk),
        "from_version": source_release.version,
        "control_pairs": control_pairs,
        "renamed_identical": renamed_identical,
        "diff": {
            "from_version": source_release.version,
            "controls_added": added_count,
            "controls_changed": req_changed + meta_only,
            "controls_removed": removed_count,
            "controls_unchanged": unchanged,
            "controls_requirement_changed": req_changed,
            "controls_metadata_only": meta_only,
            "controls_newly_deprecated": newly_deprecated,
            "controls_renamed_identical": len(renamed_identical),
            "objectives_renumbered": ao_renumbered,
            "sources_added": len(new_source_keys - old_source_keys),
            "sources_removed": len(old_source_keys - new_source_keys),
            "mappings_added": max(0, new_mappings - old_mappings),
            "mappings_removed": max(0, old_mappings - new_mappings),
            "renamed_controls": renamed_identical,
        },
    }


def persist_equivalences(
    source_release: SCFCatalogRelease,
    target_release: SCFCatalogRelease,
    equivalence_plan: dict,
    *,
    using: str = DEFAULT_DB_ALIAS,
) -> int:
    """Persist immutable control & AO equivalence rows between ``source_release`` and ``target_release``."""
    pairs = equivalence_plan.get("control_pairs") or []
    if not pairs or source_release.pk == target_release.pk:
        return 0
    if (
        SCFControlEquivalence.objects.using(using)
        .filter(source_release=source_release, target_release=target_release)
        .exists()
    ):
        return 0

    src_controls = {c.code: c for c in SCFControl.objects.using(using).filter(release=source_release)}
    tgt_controls = {c.code: c for c in SCFControl.objects.using(using).filter(release=target_release)}
    src_aos = {
        (ao.control_id, ao.code): ao
        for ao in SCFAssessmentObjective.objects.using(using).filter(control__release=source_release)
    }
    tgt_aos = {
        (ao.control_id, ao.code): ao
        for ao in SCFAssessmentObjective.objects.using(using).filter(control__release=target_release)
    }

    ctrl_rows: list[SCFControlEquivalence] = []
    pair_specs: list[tuple[SCFControlEquivalence, list[dict]]] = []
    for pair in pairs:
        src = src_controls.get(pair["old_code"])
        tgt = tgt_controls.get(pair["new_code"])
        if src is None or tgt is None:
            continue
        row = SCFControlEquivalence(
            source_release=source_release,
            target_release=target_release,
            source_control=src,
            target_control=tgt,
            match_kind=pair["match_kind"],
            content_equal=bool(pair["content_equal"]),
        )
        ctrl_rows.append(row)
        pair_specs.append((row, pair.get("ao_pairs") or []))

    if not ctrl_rows:
        return 0
    SCFControlEquivalence.objects.using(using).bulk_create(ctrl_rows, batch_size=1000)

    ao_rows: list[SCFObjectiveEquivalence] = []
    for ctrl_eq, ao_pairs in pair_specs:
        for ao_pair in ao_pairs:
            src_ao = src_aos.get((ctrl_eq.source_control_id, ao_pair["old_code"]))
            tgt_ao = tgt_aos.get((ctrl_eq.target_control_id, ao_pair["new_code"]))
            if src_ao is None or tgt_ao is None:
                continue
            ao_rows.append(
                SCFObjectiveEquivalence(
                    control_equivalence=ctrl_eq,
                    source_objective=src_ao,
                    target_objective=tgt_ao,
                    match_kind=ao_pair["match_kind"],
                )
            )
    if ao_rows:
        SCFObjectiveEquivalence.objects.using(using).bulk_create(ao_rows, batch_size=2000)
    return len(ctrl_rows)


def resolve_target_control(
    source_control: SCFControl,
    target_release: SCFCatalogRelease,
) -> tuple[SCFControl | None, SCFControlEquivalence | None]:
    """Resolve ``source_control`` into ``target_release`` via explicit equivalence first, then code match."""
    if source_control.release_id == target_release.pk:
        return source_control, None
    eq = (
        SCFControlEquivalence.objects.select_related("target_control")
        .filter(source_control=source_control, target_release=target_release)
        .first()
    )
    if eq is not None:
        return eq.target_control, eq

    # Bounded BFS across forward equivalence edges up to 5 hops without overshooting target_release.
    target_ver = (target_release.version_year, target_release.version_minor)
    has_target_ver = target_ver != (0, 0)
    queue: deque[tuple[SCFControl, bool, int]] = deque([(source_control, True, 0)])
    visited: set = {source_control.pk}
    while queue:
        current, chain_content_equal, depth = queue.popleft()
        if depth >= 5:
            continue
        direct = (
            SCFControlEquivalence.objects.select_related("target_control")
            .filter(source_control=current, target_release=target_release)
            .first()
        )
        if direct is not None:
            combined_equal = chain_content_equal and bool(direct.content_equal)
            if depth == 0:
                return direct.target_control, direct
            return (
                direct.target_control,
                SCFControlEquivalence(
                    source_release_id=source_control.release_id,
                    target_release_id=target_release.pk,
                    source_control=source_control,
                    target_control=direct.target_control,
                    match_kind=direct.match_kind,
                    content_equal=combined_equal,
                ),
            )
        edges = SCFControlEquivalence.objects.select_related("target_control", "target_release").filter(
            source_control=current
        )
        if has_target_ver:
            edges = edges.filter(
                Q(target_release_id=target_release.pk)
                | Q(target_release__version_year__lt=target_ver[0])
                | Q(
                    target_release__version_year=target_ver[0],
                    target_release__version_minor__lte=target_ver[1],
                )
            )
        for edge in edges.order_by("target_release__version_year", "target_release__version_minor"):
            if edge.target_control_id in visited:
                continue
            visited.add(edge.target_control_id)
            queue.append((edge.target_control, chain_content_equal and bool(edge.content_equal), depth + 1))

    fallback = target_release.controls.filter(code=source_control.code).first()
    if (
        fallback is not None
        and SCFControlEquivalence.objects.filter(target_control=fallback)
        .exclude(source_control__code=source_control.code)
        .exists()
    ):
        return None, None
    return fallback, None


def controls_content_equivalent(source_control: SCFControl, target_control: SCFControl) -> bool:
    """Return True if ``source_control`` and ``target_control`` have identical substantive content."""
    if source_control.pk == target_control.pk:
        return True
    if source_control.code == target_control.code and (
        source_control.requirement_hash and source_control.requirement_hash == target_control.requirement_hash
    ):
        return True
    if source_control.body_hash and source_control.body_hash == target_control.body_hash:
        # Check direct or transitive equivalence or exact code match so unrelated duplicates never collide.
        if source_control.code == target_control.code:
            return True
        if SCFControlEquivalence.objects.filter(
            source_control=source_control,
            target_control=target_control,
            content_equal=True,
        ).exists():
            return True
        resolved, eq = resolve_target_control(source_control, target_control.release)
        if resolved is not None and resolved.pk == target_control.pk:
            return bool(eq is None or eq.content_equal)
    return False


def equivalent_control_ancestors(controls: list[SCFControl], *, max_hops: int = 5) -> dict:
    """Find content-equivalent historical control IDs for each target control."""
    ancestors = {control.pk: {control.pk} for control in controls}
    frontier = {control_id: {control_id} for control_id in ancestors}
    for _ in range(max_hops):
        if not frontier:
            break
        rows = SCFControlEquivalence.objects.filter(
            target_control_id__in=frontier, content_equal=True
        ).values_list("source_control_id", "target_control_id")
        next_frontier = defaultdict(set)
        for source_id, target_id in rows:
            for root_id in frontier[target_id]:
                if source_id not in ancestors[root_id]:
                    ancestors[root_id].add(source_id)
                    next_frontier[source_id].add(root_id)
        frontier = next_frontier
    return ancestors


def previous_equivalent_objective_codes(
    target_control: SCFControl,
    *,
    source_control: SCFControl | None = None,
    max_hops: int = 5,
) -> dict[str, list[str]]:
    """Map each AO code of ``target_control`` to equivalent historical AO codes from prior releases."""
    mapping: defaultdict[str, list[str]] = defaultdict(list)
    initial_rows = list(
        SCFObjectiveEquivalence.objects.filter(
            control_equivalence__target_control=target_control
        ).values_list(
            "target_objective_id",
            "target_objective__code",
            "source_objective_id",
            "source_objective__code",
            "source_objective__control_id",
        )
    )
    if not initial_rows:
        return {}
    source_control_id = source_control.pk if source_control is not None else None
    visited_by_root: defaultdict[str, set] = defaultdict(set)
    frontier: defaultdict[object, set[str]] = defaultdict(set)
    for tgt_ao_id, tgt_code, src_ao_id, src_code, src_ctrl_id in initial_rows:
        visited_by_root[tgt_code].add(tgt_ao_id)
        if src_ao_id in visited_by_root[tgt_code]:
            continue
        visited_by_root[tgt_code].add(src_ao_id)
        if source_control_id is None or src_ctrl_id == source_control_id:
            if src_code not in mapping[tgt_code]:
                mapping[tgt_code].append(src_code)
        if source_control_id is None or src_ctrl_id != source_control_id:
            frontier[src_ao_id].add(tgt_code)
    for _ in range(max_hops - 1):
        if not frontier:
            break
        rows = SCFObjectiveEquivalence.objects.filter(
            target_objective_id__in=frontier
        ).values_list(
            "target_objective_id",
            "source_objective_id",
            "source_objective__code",
            "source_objective__control_id",
        )
        next_frontier: defaultdict[object, set[str]] = defaultdict(set)
        for tgt_ao_id, src_ao_id, src_code, src_ctrl_id in rows:
            for root_code in frontier[tgt_ao_id]:
                if src_ao_id in visited_by_root[root_code]:
                    continue
                visited_by_root[root_code].add(src_ao_id)
                if source_control_id is None or src_ctrl_id == source_control_id:
                    if src_code not in mapping[root_code]:
                        mapping[root_code].append(src_code)
                if source_control_id is None or src_ctrl_id != source_control_id:
                    next_frontier[src_ao_id].add(root_code)
        frontier = next_frontier
    return dict(mapping)
