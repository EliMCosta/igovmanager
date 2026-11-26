"""End-to-end integration tests for local SCF catalog translations (UI, REST API, MCP, and upgrades)."""

from __future__ import annotations

import copy
import gzip
import hashlib
import html as html_lib
import json

import pytest
from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import translation

from compliance.models import (
    BaselineState,
    ComplianceProgram,
    ProgramControl,
    SCFAssessmentObjective,
    SCFCatalogRelease,
    SCFCatalogTranslation,
    SCFCatalogTranslationKind,
    SCFCatalogTranslationStatus,
    SCFControl,
    SCFRiskCatalogEntry,
)
from compliance.scf_versioning import control_body_hash, control_requirement_hash
from compliance.services.scf_loader import active_scf_release, install_verified_bundle, verify_bundle
from compliance.services.scf_translations import (
    initialize_language_translations,
    previous_translation_hint,
    update_translation,
)
from compliance.services.workflow import assessment_snapshot
from core.models import AccessRole, AuditEvent, Capability, Role, RoleAssignment
from tests.support.access_tokens import mcp_key, rpc

pytestmark = pytest.mark.django_db


def _mcp_call(client, raw, name, **arguments):
    response = rpc(client, raw, "tools/call", {"name": name, "arguments": arguments})
    assert response.status_code == 200, response.content
    return response.json()["result"]


def _grant_global_role(user, role_code: str):
    role = AccessRole.objects.get(code=role_code)
    RoleAssignment.objects.get_or_create(user=user, role=role, unit=None)


def _create_translator_only_user(user_factory):
    user = user_factory(role=None)
    role = AccessRole.objects.create(
        code="SCF_TRANSLATOR_TEST",
        name="SCF Translator",
        description="Dedicated catalog translator without import privileges.",
        protected=False,
        active=True,
    )
    caps = Capability.objects.filter(
        code__in=(
            "compliance.catalog.translations.read",
            "compliance.catalog.translations.update",
        )
    )
    assert caps.count() == 2
    role.capabilities.set(caps)
    RoleAssignment.objects.create(user=user, role=role, unit=None)
    return user


def _build_next_edition_bundle(version: str = "2026.9") -> dict:
    """Clone bundled 2026.3 in memory with renamed control, renumbered AO, and modified control."""
    base = verify_bundle("2026.3")
    controls_data = copy.deepcopy(base["controls"])
    objectives_data = copy.deepcopy(base["objectives"])
    catalog_data = copy.deepcopy(base["catalog"])
    matrix_data = json.loads(base["raw"]["matrix.json"])

    controls_data["version"] = version
    objectives_data["version"] = version
    catalog_data["version"] = version

    # Pick first two controls in the same domain for upgrade scenarios:
    # 1) controls[0]: completely unchanged
    # 2) controls[1]: renamed code (OLD -> RENAMED) + first AO renumbered, identical content
    # 3) controls[2]: modified title/description (same code)
    unchanged_code = controls_data["controls"][0]["code"]
    renamed_old = controls_data["controls"][1]["code"]
    renamed_new = f"{renamed_old}-REN"
    modified_code = controls_data["controls"][2]["code"]

    controls_data["controls"][1]["code"] = renamed_new
    controls_data["controls"][2]["title"] = "Updated Control Title in Next Edition"
    controls_data["controls"][2]["description"] = "Updated control requirement description for 2026.9."

    for obj in objectives_data["objectives"]:
        if obj["control"] == renamed_old:
            obj["control"] = renamed_new
            obj["code"] = obj["code"].replace(renamed_old, renamed_new, 1) + ".99"

    objectives_by_control: dict[str, list[tuple[str, str]]] = {}
    for obj in objectives_data["objectives"]:
        objectives_by_control.setdefault(obj["control"], []).append((obj["code"], obj["statement"]))

    for ctrl in controls_data["controls"]:
        objs = objectives_by_control.get(ctrl["code"], [])
        ctrl["requirement_hash"] = control_requirement_hash(
            code=ctrl["code"],
            title=ctrl["title"],
            description=ctrl["description"],
            question=ctrl["question"],
            maturity_criteria=ctrl["maturity_criteria"],
            deprecated=ctrl["deprecated"],
            objectives=objs,
        )
        ctrl["body_hash"] = control_body_hash(
            title=ctrl["title"],
            description=ctrl["description"],
            question=ctrl["question"],
            maturity_criteria=ctrl["maturity_criteria"],
            deprecated=ctrl["deprecated"],
            objective_statements=(stmt for _, stmt in objs),
        )
        ctrl["content_hash"] = hashlib.sha256(
            json.dumps([version, ctrl["code"], ctrl["title"], ctrl["description"]], sort_keys=True).encode()
        ).hexdigest()

    catalog_raw = json.dumps(catalog_data, ensure_ascii=False, sort_keys=True).encode()
    matrix_raw = json.dumps(matrix_data, ensure_ascii=False, sort_keys=True).encode()
    controls_raw = gzip.compress(json.dumps(controls_data, ensure_ascii=False).encode(), mtime=0)
    objectives_raw = gzip.compress(json.dumps(objectives_data, ensure_ascii=False).encode(), mtime=0)
    source_hash = hashlib.sha256(f"synthetic-scf-{version}".encode()).hexdigest()

    bundle = {
        "version": version,
        "source_hash": source_hash,
        "manifest": {
            "version": version,
            "files": {
                "source.xlsx": source_hash,
                "catalog.json": hashlib.sha256(catalog_raw).hexdigest(),
                "matrix.json": hashlib.sha256(matrix_raw).hexdigest(),
                "controls.json.gz": hashlib.sha256(controls_raw).hexdigest(),
                "objectives.json.gz": hashlib.sha256(objectives_raw).hexdigest(),
            },
        },
        "raw": {
            "catalog.json": catalog_raw,
            "matrix.json": matrix_raw,
            "controls.json.gz": controls_raw,
            "objectives.json.gz": objectives_raw,
        },
        "catalog": catalog_data,
        "controls": controls_data,
        "objectives": objectives_data,
    }
    return {
        "bundle": bundle,
        "unchanged_code": unchanged_code,
        "renamed_old": renamed_old,
        "renamed_new": renamed_new,
        "modified_code": modified_code,
    }


def test_initialize_seeds_original_english_idempotently_and_preserves_immutability(user_factory):
    admin = user_factory(role=None)
    _grant_global_role(admin, Role.GOVERNANCE_MANAGER)

    with pytest.raises(ValidationError):
        initialize_language_translations("en", actor=admin)
    with pytest.raises(ValidationError):
        initialize_language_translations("xx-zz", actor=admin)

    release = active_scf_release()
    assert release is not None
    sample_control = SCFControl.objects.filter(release=release).first()
    original_title = sample_control.title

    first = initialize_language_translations("pt-br", actor=admin, source="CLI")
    assert first["language"] == "pt-br"
    assert first["edition"] == release.version
    assert first["created"] > 0
    assert first["preserved_translated"] == 0

    entry = SCFCatalogTranslation.objects.get(
        language="pt-br",
        entity_kind=SCFCatalogTranslationKind.CONTROL,
        content_hash=sample_control.translation_hash,
    )
    assert entry.status == SCFCatalogTranslationStatus.ORIGINAL
    assert entry.source_fields["title"] == original_title
    assert entry.translated_fields == entry.source_fields
    second_reader = SCFCatalogTranslation.objects.get(pk=entry.pk)

    update_translation(
        entry,
        translated_fields={"title": "Título traduzido localmente"},
        actor=admin,
        source="WEB",
    )
    entry.refresh_from_db()
    assert entry.status == SCFCatalogTranslationStatus.TRANSLATED
    assert entry.translated_fields["title"] == "Título traduzido localmente"
    assert entry.translated_fields["description"] == entry.source_fields["description"]
    update_translation(second_reader, translated_fields={"description": "Descrição revisada"}, actor=admin)
    entry.refresh_from_db()
    assert entry.translated_fields["title"] == "Título traduzido localmente"
    assert entry.translated_fields["description"] == "Descrição revisada"

    # Official immutable table is completely untouched.
    sample_control.refresh_from_db()
    assert sample_control.title == original_title

    # Re-initializing is idempotent and never overwrites translated entries.
    second = initialize_language_translations("pt-br", actor=admin, source="CLI")
    assert second["created"] == 0
    assert second["preserved_translated"] == 1
    entry.refresh_from_db()
    assert entry.status == SCFCatalogTranslationStatus.TRANSLATED
    assert entry.translated_fields["title"] == "Título traduzido localmente"

    # CLI command works for status and --all-initialized.
    call_command("sync_scf_translations", status=True)
    call_command("sync_scf_translations", all_initialized=True)


def test_ui_workspace_language_display_local_title_precedence_and_immutable_snapshot(
    client, user_factory, unit
):
    admin = user_factory(role=None)
    _grant_global_role(admin, Role.GOVERNANCE_MANAGER)
    client.force_login(admin)

    release = active_scf_release()
    control = (
        SCFControl.objects.filter(release=release)
        .select_related("domain")
        .prefetch_related("assessment_objectives")
        .first()
    )
    domain = control.domain
    objective = control.assessment_objectives.first()
    risk_entry = SCFRiskCatalogEntry.objects.filter(edition__version=release.version).first()
    assert objective is not None and risk_entry is not None

    # Initialize via Web UI POST.
    init_resp = client.post(
        reverse("compliance:catalog-translations-initialize"),
        {"language": "pt-br", "edition": release.version},
    )
    assert init_resp.status_code == 302

    # Edit control translation via Web UI (including maturity_criteria and solutions).
    ctrl_entry = SCFCatalogTranslation.objects.get(
        language="pt-br",
        entity_kind=SCFCatalogTranslationKind.CONTROL,
        content_hash=control.translation_hash,
    )
    post_data = {
        "action": "save",
        "field__title": "Governança de Segurança Cibernética",
        "field__description": "Descrição traduzida do controle SCF.",
        "field__question": "A organização possui governança formal?",
    }
    for subkey, val in (ctrl_entry.source_fields.get("maturity_criteria") or {}).items():
        post_data[f"map__maturity_criteria__{subkey}"] = f"Critério PT {subkey}: {val[:20]}"
    for subkey, val in (ctrl_entry.source_fields.get("solutions") or {}).items():
        post_data[f"map__solutions__{subkey}"] = f"Solução PT {subkey}: {val[:20]}"

    edit_resp = client.post(
        reverse("compliance:catalog-translation-edit", args=[ctrl_entry.pk]),
        post_data,
    )
    assert edit_resp.status_code == 302
    ctrl_entry.refresh_from_db()
    assert ctrl_entry.status == SCFCatalogTranslationStatus.TRANSLATED
    assert AuditEvent.objects.filter(
        action="SCF_CATALOG_TRANSLATION_UPDATED", object_id=str(ctrl_entry.pk)
    ).exists()

    # Translate domain, AO, and SCF risk too.
    dom_entry = SCFCatalogTranslation.objects.get(
        language="pt-br",
        entity_kind=SCFCatalogTranslationKind.DOMAIN,
        content_hash=domain.translation_hash,
    )
    update_translation(dom_entry, translated_fields={"name": "Governança Cibernética"}, actor=admin)

    ao_entry = SCFCatalogTranslation.objects.get(
        language="pt-br",
        entity_kind=SCFCatalogTranslationKind.OBJECTIVE,
        content_hash=objective.statement_hash,
    )
    update_translation(
        ao_entry,
        translated_fields={"statement": "Evidenciar a aprovação formal da política de segurança."},
        actor=admin,
    )

    risk_trans = SCFCatalogTranslation.objects.get(
        language="pt-br",
        entity_kind=SCFCatalogTranslationKind.RISK,
        content_hash=risk_entry.translation_hash,
    )
    update_translation(
        risk_trans,
        translated_fields={
            "grouping": "Controle de Acesso",
            "title": "Acesso não autorizado a ativos críticos",
            "description": "Descrição traduzida do risco SCF.",
        },
        actor=admin,
    )

    # Switch user's selected system language to pt-br via the real language selector:
    # translated texts appear across catalog, control, and risk pages.
    assert client.post(reverse("set-language"), {"language": "pt-br"}).status_code == 302
    cat_resp = client.get(
        reverse("compliance:catalog-detail", args=[release.pk]),
        {"q": "Governança de Segurança"},
    )
    assert cat_resp.status_code == 200
    assert cat_resp.headers["Content-Language"] == "pt-br"
    html = cat_resp.content.decode()
    assert control.code in html
    assert "Governança de Segurança Cibernética" in html
    assert "Governança Cibernética" in html
    assert 'lang="pt-br"' in html

    # Zero N+1 check on catalog_detail: query count in pt-br is bounded and does not scale with page size.
    with CaptureQueriesContext(connection) as pt_queries:
        client.get(reverse("compliance:catalog-detail", args=[release.pk]))
    assert client.post(reverse("set-language"), {"language": "en"}).status_code == 302
    with CaptureQueriesContext(connection) as en_queries:
        client.get(reverse("compliance:catalog-detail", args=[release.pk]))
    # At most 2 extra batch queries (domains + controls), never per-row.
    assert len(pt_queries) <= len(en_queries) + 3

    assert client.post(reverse("set-language"), {"language": "pt-br"}).status_code == 302
    detail_resp = client.get(reverse("compliance:control-detail", args=[control.pk]))
    assert detail_resp.status_code == 200
    detail_html = detail_resp.content.decode()
    assert "Governança de Segurança Cibernética" in detail_html
    assert "Descrição traduzida do controle SCF." in detail_html
    assert "Evidenciar a aprovação formal da política de segurança." in detail_html
    # Original English stays inspectable inside the disclosure.
    assert html_lib.escape(control.title) in detail_html

    risk_list_resp = client.get(
        reverse("management:scf-reference-kind-list", args=["risks"]),
        {"q": "Acesso não autorizado"},
    )
    assert risk_list_resp.status_code == 200
    assert "Acesso não autorizado a ativos críticos" in risk_list_resp.content.decode()

    risk_detail_resp = client.get(
        reverse("management:scf-reference-detail", args=["risks", risk_entry.pk]),
    )
    assert risk_detail_resp.status_code == 200
    risk_html = risk_detail_resp.content.decode()
    assert "Acesso não autorizado a ativos críticos" in risk_html
    assert "Descrição traduzida do risco SCF." in risk_html
    assert html_lib.escape(risk_entry.title) in risk_html

    # In English (or untranslated Spanish), original English text is shown.
    assert client.post(reverse("set-language"), {"language": "en"}).status_code == 302
    en_resp = client.get(reverse("compliance:control-detail", args=[control.pk]))
    en_html = en_resp.content.decode()
    assert html_lib.escape(control.title) in en_html
    assert "Governança de Segurança Cibernética" not in en_html

    assert client.post(reverse("set-language"), {"language": "es"}).status_code == 302
    es_resp = client.get(reverse("compliance:control-detail", args=[control.pk]))
    assert html_lib.escape(control.title) in es_resp.content.decode()
    assert "Governança de Segurança Cibernética" not in es_resp.content.decode()

    # Switch back to pt-br for baseline/snapshot verification.
    assert client.post(reverse("set-language"), {"language": "pt-br"}).status_code == 302

    # ProgramControl.local_title keeps priority over catalog translation, and assessment_snapshot stays English.
    program = ComplianceProgram.objects.create(code="PRG-TR", name="Programa Teste", unit=unit)
    baseline = program.baselines.create(
        release=release, revision=1, state=BaselineState.DRAFT, created_by=admin
    )
    pc_translated = ProgramControl.objects.create(baseline=baseline, control=control, local_title="")
    second_control = SCFControl.objects.filter(release=release).exclude(pk=control.pk).first()
    second_entry = SCFCatalogTranslation.objects.get(
        language="pt-br",
        entity_kind=SCFCatalogTranslationKind.CONTROL,
        content_hash=second_control.translation_hash,
    )
    update_translation(second_entry, translated_fields={"title": "Tradução do Catálogo"}, actor=admin)
    ProgramControl.objects.create(
        baseline=baseline, control=second_control, local_title="Título Customizado do Programa"
    )

    with translation.override("pt-br"):
        snap = assessment_snapshot(pc_translated)
        assert snap["control_title"] == control.title
        assert snap["control_description"] == control.description
        assert all(
            row["statement"] != "Evidenciar a aprovação formal da política de segurança."
            for row in snap["assessment_objectives"]
        )

        bl_resp = client.get(
            reverse("compliance:baseline-detail", args=[baseline.pk]),
            HTTP_ACCEPT_LANGUAGE="pt-br",
        )
        bl_html = bl_resp.content.decode()
        assert "Governança de Segurança Cibernética" in bl_html
        assert "Título Customizado do Programa" in bl_html

    # Jump link works and Reset restores original English.
    jump_resp = client.get(
        reverse("compliance:catalog-translation-jump", args=["control", control.pk]),
        {"language": "pt-br"},
    )
    assert jump_resp.status_code == 302
    assert str(ctrl_entry.pk) in jump_resp["Location"]

    reset_resp = client.post(
        reverse("compliance:catalog-translation-edit", args=[ctrl_entry.pk]),
        {"action": "reset"},
    )
    assert reset_resp.status_code == 302
    ctrl_entry.refresh_from_db()
    assert ctrl_entry.status == SCFCatalogTranslationStatus.ORIGINAL
    assert ctrl_entry.translated_fields == ctrl_entry.source_fields


def test_rest_api_rbac_dedicated_translator_role_and_localized_read_endpoints(client, user_factory):
    viewer = user_factory(role=Role.VIEWER)
    translator = _create_translator_only_user(user_factory)

    # Dedicated translator (without compliance.catalog.import!) can initialize, edit, and bulk-update.
    client.force_login(translator)
    init_resp = client.post(
        "/api/v1/management/compliance/catalog-translations/initialize/",
        data=json.dumps({"language": "pt-br"}),
        content_type="application/json",
    )
    assert init_resp.status_code == 200, init_resp.content
    assert init_resp.json()["created"] > 0

    summary_resp = client.get(
        "/api/v1/management/compliance/catalog-translations/summary/",
        {"language": "pt-br"},
    )
    assert summary_resp.status_code == 200
    assert summary_resp.json()["languages"][0]["language"] == "pt-br"

    list_resp = client.get(
        "/api/v1/management/compliance/catalog-translations/",
        {"language": "pt-br", "entity_kind": "CONTROL", "status": "ORIGINAL", "page_size": 5},
    )
    assert list_resp.status_code == 200
    results = list_resp.json()["results"]
    assert len(results) == 5
    first_item = results[0]
    second_item = results[1]

    # Single PATCH
    patch_resp = client.patch(
        f"/api/v1/management/compliance/catalog-translations/{first_item['id']}/",
        data=json.dumps({"translated_fields": {"title": "Controle Traduzido via API"}}),
        content_type="application/json",
    )
    assert patch_resp.status_code == 200, patch_resp.content
    assert patch_resp.json()["status"] == "TRANSLATED"
    assert patch_resp.json()["translated_fields"]["title"] == "Controle Traduzido via API"

    # Bulk update (valid)
    bulk_resp = client.post(
        "/api/v1/management/compliance/catalog-translations/bulk-update/",
        data=json.dumps(
            {
                "items": [
                    {
                        "id": second_item["id"],
                        "translated_fields": {"title": "Segundo Controle via Lote"},
                    }
                ]
            }
        ),
        content_type="application/json",
    )
    assert bulk_resp.status_code == 200, bulk_resp.content
    assert bulk_resp.json()["updated"] == 1

    # Bulk update rejects unexpected maturity_criteria keys atomically.
    bad_bulk = client.post(
        "/api/v1/management/compliance/catalog-translations/bulk-update/",
        data=json.dumps(
            {
                "items": [
                    {
                        "id": second_item["id"],
                        "translated_fields": {"maturity_criteria": {"INVALID_LEVEL": "x"}},
                    }
                ]
            }
        ),
        content_type="application/json",
    )
    assert bad_bulk.status_code == 400

    # Dedicated translator CANNOT upload XLSX catalog imports (separation of duties!).
    assert client.get(reverse("compliance:catalog-import-create")).status_code == 403

    # Viewer can GET translations and read localized /controls/ with Accept-Language: pt-br,
    # but receives 403 on write operations.
    client.force_login(viewer)
    assert client.get("/api/v1/management/compliance/catalog-translations/").status_code == 200
    assert (
        client.patch(
            f"/api/v1/management/compliance/catalog-translations/{first_item['id']}/",
            data=json.dumps({"translated_fields": {"title": "Tentativa"}}),
            content_type="application/json",
        ).status_code
        == 403
    )

    assert client.post(reverse("set-language"), {"language": "pt-br"}).status_code == 302
    ctrl_api = client.get(
        "/api/v1/management/compliance/controls/",
        {"q": "Controle Traduzido via API"},
    )
    assert ctrl_api.status_code == 200
    matched = ctrl_api.json()["results"]
    assert any(
        row["title"] == "Controle Traduzido via API" and row["translation_language"] == "pt-br"
        for row in matched
    )

    # Reset works for translator.
    client.force_login(translator)
    reset_resp = client.post(
        f"/api/v1/management/compliance/catalog-translations/{first_item['id']}/reset/",
    )
    assert reset_resp.status_code == 200
    assert reset_resp.json()["status"] == "ORIGINAL"


def test_mcp_end_to_end_discovery_filter_and_batch_translation(client, user_factory):
    translator = _create_translator_only_user(user_factory)
    _ro_key, ro_token = mcp_key(translator, allow_write=False)
    rw_key, rw_token = mcp_key(translator, allow_write=True)

    # 1) Discovery via list_collections & describe_collection.
    collections = _mcp_call(client, rw_token, "list_collections")
    assert not collections["isError"]
    assert "management/compliance/catalog-translations" in collections["content"][0]["text"]

    desc = _mcp_call(
        client,
        rw_token,
        "describe_collection",
        collection="management/compliance/catalog-translations",
    )
    assert not desc["isError"]
    desc_text = desc["content"][0]["text"]
    assert "bulk-update" in desc_text and "initialize" in desc_text and "translated_fields" in desc_text

    # 2) Read-only MCP key cannot call write.
    ro_denied = rpc(
        client,
        ro_token,
        "tools/call",
        {
            "name": "write",
            "arguments": {
                "method": "POST",
                "path": "management/compliance/catalog-translations/initialize/",
                "data": {"language": "pt-br"},
            },
        },
    ).json()
    assert ro_denied["error"]["code"] == -32602

    # 3) Write-enabled MCP key initializes pt-br, fetches pending page without ignored-query warnings, and translates via bulk-update & PATCH.
    init_res = _mcp_call(
        client,
        rw_token,
        "write",
        method="POST",
        path="management/compliance/catalog-translations/initialize/",
        data={"language": "pt-br"},
    )
    assert not init_res["isError"], init_res

    page_res = _mcp_call(
        client,
        rw_token,
        "get",
        path="management/compliance/catalog-translations/",
        query={
            "language": "pt-br",
            "entity_kind": "DOMAIN",
            "status": "ORIGINAL",
            "page": 1,
            "page_size": 5,
        },
    )
    assert not page_res["isError"], page_res
    # No "Ignored query parameters" secondary warning block!
    assert len(page_res["content"]) == 1
    payload = json.loads(page_res["content"][0]["text"].split("\n", 1)[1])
    assert len(payload["results"]) == 5

    dom_a = payload["results"][0]
    dom_b = payload["results"][1]

    patch_res = _mcp_call(
        client,
        rw_token,
        "write",
        method="PATCH",
        path=f"management/compliance/catalog-translations/{dom_a['id']}/",
        data={"translated_fields": {"name": "Domínio Traduzido via MCP"}},
    )
    assert not patch_res["isError"], patch_res

    bulk_res = _mcp_call(
        client,
        rw_token,
        "write",
        method="POST",
        path="management/compliance/catalog-translations/bulk-update/",
        data={
            "items": [
                {
                    "id": dom_b["id"],
                    "translated_fields": {"name": "Segundo Domínio via MCP Bulk"},
                }
            ]
        },
    )
    assert not bulk_res["isError"], bulk_res

    assert (
        SCFCatalogTranslation.objects.get(pk=dom_a["id"]).translated_fields["name"]
        == "Domínio Traduzido via MCP"
    )
    assert (
        SCFCatalogTranslation.objects.get(pk=dom_b["id"]).translated_fields["name"]
        == "Segundo Domínio via MCP Bulk"
    )

    mcp_event = AuditEvent.objects.filter(
        action="SCF_CATALOG_TRANSLATIONS_BULK_UPDATED",
        source="MCP",
    ).latest("id")
    assert mcp_event.actor == translator
    assert mcp_event.metadata["access_key"] == rw_key.key_id


def test_translations_survive_scf_edition_upgrade_including_renames_and_surface_hints(client, user_factory):
    admin = user_factory(role=None)
    _grant_global_role(admin, Role.GOVERNANCE_MANAGER)

    initialize_language_translations("pt-br", edition="2026.3", actor=admin)
    scenario = _build_next_edition_bundle("2026.9")

    old_release = SCFCatalogRelease.objects.get(version="2026.3", is_builtin=True)
    unchanged_ctrl = SCFControl.objects.get(release=old_release, code=scenario["unchanged_code"])
    renamed_ctrl = SCFControl.objects.get(release=old_release, code=scenario["renamed_old"])
    renamed_ao = SCFAssessmentObjective.objects.filter(control=renamed_ctrl).first()
    modified_ctrl = SCFControl.objects.get(release=old_release, code=scenario["modified_code"])
    assert renamed_ao is not None

    # Translate all 4 items in 2026.3.
    t_unchanged = SCFCatalogTranslation.objects.get(
        language="pt-br",
        entity_kind=SCFCatalogTranslationKind.CONTROL,
        content_hash=unchanged_ctrl.translation_hash,
    )
    update_translation(t_unchanged, translated_fields={"title": "Controle Inalterado PT"}, actor=admin)

    t_renamed = SCFCatalogTranslation.objects.get(
        language="pt-br",
        entity_kind=SCFCatalogTranslationKind.CONTROL,
        content_hash=renamed_ctrl.translation_hash,
    )
    update_translation(t_renamed, translated_fields={"title": "Controle Renomeado PT"}, actor=admin)

    t_ao = SCFCatalogTranslation.objects.get(
        language="pt-br",
        entity_kind=SCFCatalogTranslationKind.OBJECTIVE,
        content_hash=renamed_ao.statement_hash,
    )
    update_translation(t_ao, translated_fields={"statement": "Objetivo Renumerado PT"}, actor=admin)

    t_modified = SCFCatalogTranslation.objects.get(
        language="pt-br",
        entity_kind=SCFCatalogTranslationKind.CONTROL,
        content_hash=modified_ctrl.translation_hash,
    )
    update_translation(
        t_modified, translated_fields={"title": "Tradução Anterior do Modificado"}, actor=admin
    )

    # Install 2026.9: automatically syncs already-initialized 'pt-br' language!
    install_verified_bundle(scenario["bundle"], actor=admin, source="CLI")
    new_release = SCFCatalogRelease.objects.get(version="2026.9", is_builtin=True)

    # 1) Unchanged control kept its translation automatically (same content_hash, updated latest_edition).
    new_unchanged = SCFControl.objects.get(release=new_release, code=scenario["unchanged_code"])
    t_unchanged.refresh_from_db()
    assert new_unchanged.translation_hash == t_unchanged.content_hash
    assert t_unchanged.status == SCFCatalogTranslationStatus.TRANSLATED
    assert t_unchanged.latest_edition == "2026.9"

    # 2) Renamed control & renumbered AO survived automatically via content_hash!
    new_renamed = SCFControl.objects.get(release=new_release, code=scenario["renamed_new"])
    t_renamed.refresh_from_db()
    assert new_renamed.translation_hash == t_renamed.content_hash
    assert t_renamed.status == SCFCatalogTranslationStatus.TRANSLATED
    assert t_renamed.reference_code == scenario["renamed_new"]

    new_ao = SCFAssessmentObjective.objects.filter(
        control=new_renamed, statement_hash=renamed_ao.statement_hash
    ).first()
    assert new_ao is not None
    t_ao.refresh_from_db()
    assert t_ao.status == SCFCatalogTranslationStatus.TRANSLATED
    assert t_ao.reference_code == new_ao.code

    # 3) Modified control got a new ORIGINAL entry for 2026.9, preserved 2026.3's translation, and surfaces a hint!
    new_modified = SCFControl.objects.get(release=new_release, code=scenario["modified_code"])
    assert new_modified.translation_hash != modified_ctrl.translation_hash
    new_mod_entry = SCFCatalogTranslation.objects.get(
        language="pt-br",
        entity_kind=SCFCatalogTranslationKind.CONTROL,
        content_hash=new_modified.translation_hash,
    )
    assert new_mod_entry.status == SCFCatalogTranslationStatus.ORIGINAL
    assert new_mod_entry.source_fields["title"] == "Updated Control Title in Next Edition"
    hint = previous_translation_hint(new_mod_entry)
    assert hint is not None and hint.pk == t_modified.pk

    # 4) Filtering by historical edition 2026.3 still includes unchanged controls whose latest_edition is 2026.9!
    client.force_login(admin)
    hist_list = client.get(
        reverse("compliance:catalog-translation-list"),
        {"language": "pt-br", "edition": "2026.3", "entity_kind": "CONTROL", "q": scenario["unchanged_code"]},
    )
    assert hist_list.status_code == 200
    assert scenario["unchanged_code"].encode() in hist_list.content
    assert b"Controle Inalterado PT" in hist_list.content

    from compliance.services.scf_translations import translation_summary

    hist_summary = translation_summary(language="pt-br", edition="2026.3")
    assert len(hist_summary) == 1
    assert (
        hist_summary[0]["by_kind"][SCFCatalogTranslationKind.CONTROL]["total"]
        == SCFControl.objects.filter(release=old_release).values("translation_hash").distinct().count()
    )

    # 5) Control edit page renders previous-translation hint cleanly without raw Python dict literals.
    edit_resp = client.get(reverse("compliance:catalog-translation-edit", args=[new_mod_entry.pk]))
    assert edit_resp.status_code == 200
    assert b"Tradu\xc3\xa7\xc3\xa3o Anterior do Modificado" in edit_resp.content
    assert b"{&#x27;0&#x27;:" not in edit_resp.content
    assert b"{'0':" not in edit_resp.content
