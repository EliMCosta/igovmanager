"""Regression tests for Acquisition Catalogs (#7) and Acquisition Items (#9) hardening."""

from __future__ import annotations

import csv
import io
import uuid
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

import pytest
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone, translation

from core.models import (
    AccessRole,
    AuditEvent,
    Capability,
    CapabilityCode,
    ModuleConfiguration,
    RoleAssignment,
)
from governance import jobs
from governance.acquisition_forms import CatalogForm, ProfileForm, ReversalForm, UploadForm
from governance.acquisition_models import (
    AcquisitionAcceptance,
    AcquisitionCatalog,
    AcquisitionCatalogItem,
    AcquisitionCatalogVersion,
    AcquisitionClassification,
    AcquisitionCompatibility,
    AcquisitionConsumption,
    AcquisitionContractCeiling,
    AcquisitionImportProfile,
    AcquisitionItem,
    LimitState,
    validate_currency_amount,
)
from governance.models import (
    Contract,
    ContractInstrument,
    ICTPlanKind,
    PlanningMode,
    PlanningNeedState,
    Product,
    Supplier,
)
from governance.services import acquisition_execution as execution
from governance.services import acquisitions as service
from governance.services.releases import create_version
from tests.integration.test_acquisitions import (
    acquire,
    csv_file,
    import_rows,
    publish_rows,
    row,
)
from tests.support.acquisitions import private_media as _fixture_private_media
from tests.support.planning import (
    _approved_foundation,
    _cycle,
    _revision,
    _strategic_content,
    _tactical_content,
)
from tests.support.planning_value import investment, procurement
from tests.support.planning_workspace import planning_case as _planning_case
from work.release_models import VersionProject
from work.services import create_project

pytest_plugins = ["tests.support.contracts"]
pytestmark = pytest.mark.django_db

private_media = _fixture_private_media
planning_case = _planning_case

DAY = date(2026, 1, 10)


def _cmd(**extra):
    return {
        "effective_on": DAY,
        "reason": "Hardening test",
        "request_key": uuid.uuid4(),
        **extra,
    }


@pytest.fixture
def actor(user_factory, unit):
    user = user_factory(role=None)
    role = AccessRole.objects.create(code="ACQ_HARDENING_FULL", name="Acquisitions hardening")
    role.capabilities.set(Capability.objects.all())
    RoleAssignment.objects.create(user=user, role=role)
    return user


@pytest.fixture
def reader(user_factory, unit):
    user = user_factory(role=None)
    role = AccessRole.objects.create(code="ACQ_HARDENING_READ", name="Acquisitions reader")
    role.capabilities.set(Capability.objects.filter(code__endswith=".read"))
    RoleAssignment.objects.create(user=user, role=role, unit=unit)
    return user


@pytest.fixture
def catalog(actor):
    return service.save_catalog(
        actor,
        AcquisitionCatalog(),
        {"identifier": "hardening-cat", "name": "Hardening catalog", "nature": "MIXED"},
    )


@pytest.fixture
def instrument(contract):
    return ContractInstrument.objects.create(
        contract=contract,
        instrument_type="INITIAL",
        sequence=0,
        identifier="TERMO-HARD-01",
        signed_at=date(2026, 1, 1),
        start_date=date(2026, 1, 1),
        end_date=date(2027, 12, 31),
    )


# ---------------------------------------------------------------------------
# Audit #7 — Acquisition Catalogs
# ---------------------------------------------------------------------------


def test_published_content_and_version_immutability_bulk_update_and_delete(actor, catalog):
    version = publish_rows(actor, catalog, [row()])
    item = AcquisitionCatalogItem.objects.get(version=version)
    node = AcquisitionClassification.objects.get(version=version)

    item.description = "Tampered"
    with pytest.raises(ValidationError):
        AcquisitionCatalogItem.objects.bulk_update([item], ["description"])

    node.name = "Tampered"
    with pytest.raises(ValidationError):
        AcquisitionClassification.objects.bulk_update([node], ["name"])

    version.source_name = "tampered.csv"
    with pytest.raises(ValidationError):
        AcquisitionCatalogVersion.objects.bulk_update([version], ["source_name"])

    with pytest.raises(ValidationError):
        AcquisitionCatalogVersion.objects.filter(pk=version.pk).delete()

    with pytest.raises(ValidationError):
        version.delete()


def test_failed_csv_row_does_not_poison_nodes_or_insert_orphan_classifications(actor, catalog):
    profile = AcquisitionImportProfile.objects.get(name="Generic CSV")
    profile.mapping["levels"] = profile.mapping["levels"][:2]
    out = io.StringIO()
    writer = csv.writer(out, delimiter=";")
    writer.writerow(
        [
            "code",
            "description",
            "nature",
            "active",
            "level_1_code",
            "level_1_name",
            "level_2_code",
            "level_2_name",
        ]
    )
    # Row 1: bad level 2 (missing name) -> must NOT poison level 1 node "01"/"Wrong" or create orphan "99"
    writer.writerow(["001", "Bad row", "GOODS", "true", "01", "Wrong Name", "02", ""])
    # Row 2: valid row using level 1 "01"/"Real Name" -> must NOT get false conflict error!
    writer.writerow(["002", "Good row", "GOODS", "true", "01", "Real Name", "02", "Sub"])
    # Row 3: duplicate code of Row 2 with new classification "99" -> must NOT insert orphan "99"
    writer.writerow(["002", "Dup row", "GOODS", "true", "99", "Orphan Group", "01", "Orphan Sub"])

    version = service.upload(
        actor, catalog, SimpleUploadedFile("poison.csv", out.getvalue().encode("utf-8-sig")), profile
    )
    service.import_version(version.pk)
    version.refresh_from_db()
    assert version.state == "INVALID"
    assert version.report["error_count"] == 2
    assert not any("Conflicting" in err["message"] for err in version.report_errors)
    assert not AcquisitionClassification.objects.filter(version=version, code="99").exists()
    assert AcquisitionClassification.objects.filter(version=version, code="01", name="Real Name").exists()


def test_blank_intermediate_classification_level_is_rejected(actor, catalog):
    profile = AcquisitionImportProfile.objects.get(name="Generic CSV")
    profile.mapping["levels"] = profile.mapping["levels"][:2]
    out = io.StringIO()
    writer = csv.writer(out, delimiter=";")
    writer.writerow(
        [
            "code",
            "description",
            "nature",
            "active",
            "level_1_code",
            "level_1_name",
            "level_2_code",
            "level_2_name",
        ]
    )
    writer.writerow(["001", "Skipped level 1", "GOODS", "true", "", "", "02", "Level 2"])
    version = service.upload(
        actor, catalog, SimpleUploadedFile("gap.csv", out.getvalue().encode("utf-8-sig")), profile
    )
    service.import_version(version.pk)
    version.refresh_from_db()
    assert version.state == "INVALID"
    assert "Intermediate classification levels cannot be blank." in version.report_errors[0]["message"]
    assert not AcquisitionCatalogItem.objects.filter(version=version).exists()


def test_terminal_invalid_write_does_not_overwrite_ready_or_published_version(actor, catalog):
    version = import_rows(actor, catalog, [row()])
    assert version.state == "READY"
    # Simulate a racing worker that saw QUEUED before version became READY, then hit a ValidationError.
    with patch.object(service, "validate_profile", side_effect=ValidationError("boom")):
        # Force the initial check to pass by patching state on the fetched object once.
        original_get = AcquisitionCatalogVersion.objects.select_related("catalog").get

        def stale_get(*args, **kwargs):
            obj = original_get(*args, **kwargs)
            obj.state = "QUEUED"
            return obj

        with patch("governance.services.acquisitions.AcquisitionCatalogVersion.objects") as mock_mgr:
            mock_mgr.select_related.return_value.get.side_effect = stale_get
            mock_mgr.select_for_update.return_value.get.side_effect = (
                lambda **kw: AcquisitionCatalogVersion.objects.filter(**kw).select_for_update().get()
            )
            # Directly verify the real guarded terminal write by making version READY during read:
    # Cleaner test: flip version to READY inside open() before raising csv.Error
    profile = AcquisitionImportProfile.objects.get(name="Generic CSV")
    profile.mapping["levels"] = profile.mapping["levels"][:1]
    queued = service.upload(actor, catalog, csv_file([row("009", "Race")]), profile)

    def flip_and_fail(*args, **kwargs):
        AcquisitionCatalogVersion.objects.filter(pk=queued.pk).update(state="READY")
        raise csv.Error("corrupt")

    with patch("governance.services.acquisitions.csv.DictReader", side_effect=flip_and_fail):
        result = service.import_version(queued.pk)
    assert result == {"state": "READY"}
    queued.refresh_from_db()
    assert queued.state == "READY"


def test_reconcile_uses_batched_queries_and_skips_reconciled(actor, catalog, contract):
    v1 = publish_rows(actor, catalog, [row(f"{i:03d}", f"Item {i}") for i in range(10)])
    for cat_item in AcquisitionCatalogItem.objects.filter(version=v1):
        service.save_item(
            actor,
            AcquisitionItem(),
            {"contract": contract, "original_item": cat_item, "reference_date": DAY},
        )
    v2 = import_rows(actor, catalog, [row(f"{i:03d}", f"Item {i}", group="02") for i in range(10)])
    service.publish(actor, v2)
    with CaptureQueriesContext(connection) as queries:
        service.reconcile(v2.pk)
    # 10 items in 1 batch: O(1) bulk SELECTs instead of 3*N per-item SELECTs.
    compat_selects = [
        q for q in queries if q["sql"].startswith('SELECT "governance_acquisitioncompatibility"')
    ]
    item_selects = [
        q for q in queries if q["sql"].startswith('SELECT "governance_acquisitioncatalogitem"')
    ]
    assert len(compat_selects) == 1, f"Expected 1 batched compatibility SELECT, got {len(compat_selects)}"
    assert len(item_selects) == 1, f"Expected 1 batched catalog-item SELECT, got {len(item_selects)}"
    assert AcquisitionCompatibility.objects.filter(version=v2, result="AUTOMATIC").count() == 10


def test_api_permissions_checked_before_serializer_validation(actor, reader, catalog, contract, client):
    v1 = publish_rows(actor, catalog, [row()])
    item = acquire(actor, contract, v1)
    profile = AcquisitionImportProfile.objects.get(name="Generic CSV")
    client.force_login(reader)

    # Duplicate/invalid payloads must return 403, not 400.
    assert (
        client.post(
            "/api/v1/portfolio/acquisition-catalogs/",
            {"identifier": catalog.identifier, "name": "", "nature": "BAD"},
            content_type="application/json",
        ).status_code
        == 403
    )
    assert (
        client.patch(
            f"/api/v1/portfolio/acquisition-catalogs/{catalog.pk}/",
            {"history_years": 999},
            content_type="application/json",
        ).status_code
        == 403
    )
    assert (
        client.post(
            f"/api/v1/portfolio/acquisition-catalogs/{catalog.pk}/upload/",
            {},
        ).status_code
        == 403
    )
    assert (
        client.post(
            "/api/v1/portfolio/acquisition-catalogs/profiles/",
            {"name": profile.name, "mapping": "bad"},
            content_type="application/json",
        ).status_code
        == 403
    )
    assert (
        client.post(
            f"/api/v1/portfolio/acquisition-catalogs/versions/{v1.pk}/resolve/",
            {"acquisitions": [], "target": None, "reason": ""},
            content_type="application/json",
        ).status_code
        == 403
    )
    # ItemViewSet acceptances/reversals: unauthorized reader gets 403 even for nonexistent receipt UUID
    assert (
        client.post(
            f"/api/v1/portfolio/acquisition-items/{item.pk}/acceptances/",
            {
                "receipt": str(uuid.uuid4()),
                "evidence": "Ev",
                "effective_on": str(DAY),
                "reason": "Try",
                "request_key": str(uuid.uuid4()),
            },
            content_type="application/json",
        ).status_code
        == 403
    )
    assert (
        client.post(
            f"/api/v1/portfolio/acquisition-items/{item.pk}/reversals/",
            {
                "original": str(uuid.uuid4()),
                "effective_on": str(DAY),
                "reason": "Try",
                "request_key": str(uuid.uuid4()),
            },
            content_type="application/json",
        ).status_code
        == 403
    )


def test_profile_form_and_validate_profile_hardening(actor):
    with pytest.raises(ValidationError):
        service.validate_profile({**service.builtin_profiles()["Generic CSV"], "code": "   "})
    with pytest.raises(ValidationError):
        service.validate_profile({**service.builtin_profiles()["Generic CSV"], "metadata": ["   "]})

    # Non-default valid encoding preserved on edit
    custom = service.save_profile(
        actor,
        AcquisitionImportProfile(),
        {
            "name": "Latin1 Profile",
            "mapping": {
                **service.builtin_profiles()["Generic CSV"],
                "encoding": "latin-1",
                "nature_values": {"G": "GOODS", "G2": "GOODS", "S": "SERVICES"},
            },
        },
    )
    form = ProfileForm(
        data={
            "name": "Latin1 Profile",
            "encoding": "latin-1",
            "delimiter": ";",
            "code": "code",
            "description": "description",
            "nature": "nature",
            "nature_default": "GOODS",
            "goods_value": "G",
            "services_value": "S",
            "status": "active",
            "active_values": "true\n\n  \n",
            "inactive_values": "\nfalse\n",
            "selectable_default": True,
            "metadata_columns": "\ncol_a\n\n",
            "level_1_label": "Level 1",
            "level_1_code": "level_1_code",
            "level_1_name": "level_1_name",
        },
        profile=custom,
    )
    assert form.is_valid(), form.errors
    mapping = form.cleaned_data["mapping"]
    assert mapping["encoding"] == "latin-1"
    assert mapping["metadata"] == ["col_a"]
    assert mapping["status_values"] == {"true": True, "false": False}
    assert mapping["nature_values"] == {"G": "GOODS", "G2": "GOODS", "S": "SERVICES"}

    # Equal goods_value / services_value rejected
    bad = ProfileForm(
        data={
            **form.data,
            "goods_value": "SAME",
            "services_value": "SAME",
        }
    )
    assert not bad.is_valid()


def test_catalog_form_upload_form_download_404_and_reuse_status(actor, catalog, client):
    form = CatalogForm(instance=catalog)
    assert form.fields["identifier"].disabled and form.fields["nature"].disabled
    assert AuditEvent.objects.filter(action="WORKFLOW_ACQUISITION_CATALOG_SAVE").exists()

    profile = AcquisitionImportProfile.objects.get(name="Generic CSV")
    pdf_form = UploadForm(
        data={"profile": str(profile.pk)},
        files={"file": SimpleUploadedFile("bad.csv", b"%PDF-1.7 binary")},
    )
    assert not pdf_form.is_valid()

    ext_form = UploadForm(
        data={"profile": str(profile.pk)},
        files={"file": SimpleUploadedFile("notes.txt", b"a;b\n1;2\n")},
    )
    assert not ext_form.is_valid()

    # Windows path + control chars sanitized
    profile.mapping["levels"] = profile.mapping["levels"][:1]
    profile.save()
    content = csv_file([row()]).read()
    v1 = service.upload(
        actor,
        catalog,
        SimpleUploadedFile("C:\\temp\\bad\r\nfile.csv", content),
        profile,
    )
    assert v1.source_name == "badfile.csv"

    # Re-upload returns 200 on API and flashes info on Web
    client.force_login(actor)
    api_reuse = client.post(
        f"/api/v1/portfolio/acquisition-catalogs/{catalog.pk}/upload/",
        {"profile": str(profile.pk), "file": SimpleUploadedFile("dup.csv", content)},
    )
    assert api_reuse.status_code == 200

    web_reuse = client.post(
        reverse("management:acquisition-upload", args=[catalog.pk]),
        {"profile": str(profile.pk), "file": SimpleUploadedFile("dup.csv", content)},
        follow=True,
    )
    assert web_reuse.status_code == 200
    assert any("already uploaded" in str(m) for m in web_reuse.context["messages"])

    # Missing file on disk -> 404 on both web and API download
    Path(v1.source_file.path).unlink()
    assert client.get(reverse("management:acquisition-download", args=[v1.pk])).status_code == 404
    assert (
        client.get(f"/api/v1/portfolio/acquisition-catalogs/versions/{v1.pk}/download/").status_code == 404
    )


def test_version_publish_confirm_superseded_resolve_and_need_lot_display(
    actor, catalog, unit, contract, client, user_factory
):
    v1 = publish_rows(actor, catalog, [row("001", "Old")])
    item_contract = acquire(actor, contract, v1)
    # Create a need item as well
    from governance.models import PlanningNeed, PlanningNeedCampaign

    approver = user_factory(superuser=True)
    cycle = _cycle(mode=PlanningMode.CONSOLIDATED, manager=actor, approver=approver)
    foundation, need = _approved_foundation(cycle, actor, approver, unit)
    PlanningNeed.objects.filter(pk=need.pk).update(state=PlanningNeedState.DRAFT)
    PlanningNeedCampaign.objects.filter(pk=need.campaign_id).update(
        state="OPEN",
        starts_on=timezone.localdate() - timedelta(days=1),
        ends_on=timezone.localdate() + timedelta(days=10),
    )
    need.refresh_from_db()
    item_need = service.save_item(
        actor,
        AcquisitionItem(),
        {"need": need, "original_item": AcquisitionCatalogItem.objects.get(version=v1), "reference_date": DAY},
    )

    v2 = import_rows(actor, catalog, [row("002", "New")])
    client.force_login(actor)
    # Ready version detail shows data-confirm on publish button
    ready_html = client.get(reverse("management:acquisition-version", args=[v2.pk])).content.decode()
    assert "data-confirm=" in ready_html

    # Publish v2 so v1 is superseded
    service.publish(actor, v2)
    service.reconcile(v2.pk)

    # Superseded v1 hides Reconcile CTA and warns/blocks on resolve GET/POST
    v1_html = client.get(reverse("management:acquisition-version", args=[v1.pk])).content.decode()
    assert reverse("management:acquisition-resolve", args=[v1.pk]) not in v1_html
    res_v1_get = client.get(reverse("management:acquisition-resolve", args=[v1.pk]))
    assert res_v1_get.status_code == 200
    assert not res_v1_get.context["is_current"]
    res_v1_post = client.post(
        reverse("management:acquisition-resolve", args=[v1.pk]),
        {"acquisitions": [str(item_contract.pk)], "target": "", "reason": "Try stale"},
    )
    assert res_v1_post.status_code == 400

    # Publishing an already-published version via POST redirects (PRG 302)
    pub_err = client.post(reverse("management:acquisition-version", args=[v2.pk]))
    assert pub_err.status_code == 302

    # Resolve page on current v2 displays need parent properly (no literal None) and excludes v2-native items
    v2_item = acquire(actor, contract, v2, code="002")
    res_v2_get = client.get(reverse("management:acquisition-resolve", args=[v2.pk]) + "?all=1")
    html = res_v2_get.content.decode()
    assert str(need) in html
    assert "None ·" not in html
    assert v2_item.pk not in {obj.pk for obj in res_v2_get.context["page"]}

    # Invalid target on resolve POST returns 400 (not 404)
    bad_target = client.post(
        reverse("management:acquisition-resolve", args=[v2.pk]),
        {"acquisitions": [str(item_need.pk)], "target": str(uuid.uuid4()), "reason": "Bad target"},
    )
    assert bad_target.status_code == 400


def test_model_clean_guards_preview_immutability_and_empty_publish(actor, catalog, contract):
    v1 = import_rows(actor, catalog, [row()])
    assert v1.cutoff_date is None
    service.preview(actor, v1)
    # preview() must NOT mutate version.cutoff_date in memory
    assert v1.cutoff_date is None

    # AcquisitionCatalog.clean rejects unpublished current_version
    catalog.current_version = v1
    with pytest.raises(ValidationError):
        catalog.clean()
    catalog.current_version = None

    # publish() rejects empty READY version
    AcquisitionCatalogItem.objects.filter(version=v1).delete()
    with pytest.raises(ValidationError):
        service.publish(actor, v1)

    # AcquisitionCompatibility.clean validates invariants
    v_pub = publish_rows(actor, catalog, [row("010", "Ten")])
    acq = acquire(actor, contract, v_pub, code="010")
    cat_item = AcquisitionCatalogItem.objects.get(version=v_pub)
    bad_compat = AcquisitionCompatibility(
        acquisition=acq,
        version=v_pub,
        source=cat_item,
        target=None,
        result=AcquisitionCompatibility.Result.MANUAL,
        reason="Missing target",
    )
    with pytest.raises(ValidationError):
        bad_compat.clean()


def test_api_filters_draft_version_gating_and_attach_current_empty(actor, reader, catalog, client):
    v1 = publish_rows(actor, catalog, [row("001", "Active", active="true"), row("002", "Off", active="false")])
    draft = import_rows(actor, catalog, [row("003", "Draft")])
    client.force_login(reader)

    # selectable=false works; invalid selectable returns 400
    resp_false = client.get("/api/v1/portfolio/acquisition-catalogs/items/?selectable=false")
    assert resp_false.status_code == 200
    assert [r["code"] for r in resp_false.json()["results"]] == ["002"]
    assert client.get("/api/v1/portfolio/acquisition-catalogs/items/?selectable=maybe").status_code == 400

    # Reader cannot see unpublished draft version items
    resp_draft = client.get(f"/api/v1/portfolio/acquisition-catalogs/items/?version={draft.pk}")
    assert resp_draft.status_code == 200 and resp_draft.json()["results"] == []

    # Classification from another version rejected with 400
    draft_node = AcquisitionClassification.objects.filter(version=draft).first()
    assert (
        client.get(
            f"/api/v1/portfolio/acquisition-catalogs/items/?version={v1.pk}&classification={draft_node.pk}"
        ).status_code
        == 400
    )

    # Invalid result/nature filters return 400
    assert client.get("/api/v1/portfolio/acquisition-items/compatibilities/?result=BOGUS").status_code == 400
    assert client.get("/api/v1/portfolio/acquisition-catalogs/?nature=BOGUS").status_code == 400
    assert client.get(reverse("management:acquisition-catalog-list") + "?nature=BOGUS").status_code == 400

    # attach_current([]) executes zero queries
    with CaptureQueriesContext(connection) as queries:
        assert service.attach_current([]) == []
    assert len(queries) == 0


def test_row_error_i18n_and_report_defensive_init(actor, catalog):
    profile = AcquisitionImportProfile.objects.get(name="Generic CSV")
    profile.mapping["levels"] = profile.mapping["levels"][:1]
    version = service.upload(actor, catalog, csv_file([row(active="WEIRD")]), profile)
    # Seed report with only skipped_levels (no errors/error_count keys)
    AcquisitionCatalogVersion.objects.filter(pk=version.pk).update(report={"skipped_levels": []})
    service.import_version(version.pk)
    version.refresh_from_db()
    assert version.state == "INVALID"
    assert version.report["error_count"] == 1
    assert "message_i18n" in version.report["errors"][0]
    with translation.override("en"):
        assert "Unknown source status: WEIRD" in version.report_errors[0]["message"]


def test_job_module_guard_and_web_malformed_uuid_and_missing_select(actor, catalog, contract, client):
    ModuleConfiguration.objects.update_or_create(pk=1, defaults={"disabled_keys": ["acquisition-catalogs"]})
    try:
        with pytest.raises(RuntimeError):
            jobs.acquisition_import({"version_id": str(uuid.uuid4())})
        with pytest.raises(RuntimeError):
            jobs.acquisition_compatibility({"version_id": str(uuid.uuid4())})
        with pytest.raises(RuntimeError):
            jobs.acquisition_item_compatibility({"item_id": str(uuid.uuid4())})
    finally:
        ModuleConfiguration.objects.update_or_create(pk=1, defaults={"disabled_keys": []})

    v1 = publish_rows(actor, catalog, [row()])
    item = acquire(actor, contract, v1)
    client.force_login(actor)
    # Malformed query UUIDs return 404 (not raw 400 text/plain)
    assert (
        client.get(reverse("management:acquisition-version", args=[v1.pk]) + "?classification=bad").status_code
        == 404
    )
    assert (
        client.get(
            reverse("management:acquisition-item-edit") + f"?contract={contract.pk}&select=bad"
        ).status_code
        == 404
    )
    # Existing invariant preserved: ?contract=invalid still returns 400
    assert client.get(reverse("management:acquisition-items") + "?contract=invalid").status_code == 400
    # POST to item_edit without ?select= returns 400 with error message
    missing_sel = client.post(
        reverse("management:acquisition-item-edit") + f"?contract={contract.pk}",
        {"description": "No selection", "reference_date": str(DAY)},
    )
    assert missing_sel.status_code == 400
    assert missing_sel.context["selection_error"]
    # Non-contract item reversal/acceptance URL returns 404
    assert (
        client.get(
            reverse("management:acquisition-execution-command", args=[item.pk, "reversals"]) + "?original=bad"
        ).status_code
        == 404
    )


def test_catalog_versions_project_module_guard_and_filter_banner(actor, unit, client):
    product = Product.objects.create(
        unit=unit, owner=actor, name="Hardened Product", description="D", purpose="P", expected_results="R"
    )
    ver = create_version(actor=actor, target=product, label="1.0.0")
    project = create_project(
        actor=actor,
        code="PRJ-HARD-01",
        title="Linked Project",
        description="Project filter test",
        unit=unit,
        manager=actor,
        planned_start=timezone.localdate(),
        planned_end=timezone.localdate() + timedelta(days=30),
    )
    VersionProject.objects.create(version=ver, project=project)

    client.force_login(actor)
    url = reverse("management:product-detail", args=[product.pk]) + f"?tab=versions&project={project.pk}"
    ok = client.get(url)
    assert ok.status_code == 200
    assert "Linked Project" in ok.content.decode()
    assert "Clear filter" in ok.content.decode()

    ModuleConfiguration.objects.update_or_create(pk=1, defaults={"disabled_keys": ["projects"]})
    try:
        assert client.get(url).status_code == 403
    finally:
        ModuleConfiguration.objects.update_or_create(pk=1, defaults={"disabled_keys": []})


# ---------------------------------------------------------------------------
# Audit #9 — Acquisition Items
# ---------------------------------------------------------------------------


def test_cross_contract_instrument_oracle_blocked_in_api_and_service(actor, catalog, contract, unit, client):
    other_supplier = Supplier.objects.create(
        legal_name="Foreign Supplier Inc.", tax_id="22333444000199", tax_country="BR"
    )
    other_contract = Contract.objects.create(
        number="99",
        year=2026,
        object="Foreign contract",
        supplier=other_supplier,
        unit=unit,
    )
    foreign_unsigned = ContractInstrument.objects.create(
        contract=other_contract,
        instrument_type="INITIAL",
        sequence=0,
        identifier="FOREIGN-01",
        signed_at=None,
        start_date=date(2026, 1, 1),
        end_date=date(2027, 12, 31),
    )
    v1 = publish_rows(actor, catalog, [row()])
    item = acquire(actor, contract, v1)

    # Service checks instrument.contract_id BEFORE signed_at (so error is contract mismatch, not unsigned)
    with pytest.raises(ValidationError, match="belong to the item's contract"):
        execution.supply_terms(
            actor,
            item,
            _cmd(
                instrument=foreign_unsigned,
                unit="unit",
                minimum_state="NONE",
                maximum_state="NONE",
                amount_state="NONE",
            ),
        )
    with pytest.raises(ValidationError, match="belong to the contract"):
        execution.contract_ceiling(
            actor, item, _cmd(instrument=foreign_unsigned, amount_state="NONE")
        )

    # API serializer scopes instrument queryset to item.contract.instruments
    client.force_login(actor)
    resp = client.post(
        f"/api/v1/portfolio/acquisition-items/{item.pk}/contract-ceiling/",
        {
            "amount_state": "NONE",
            "instrument": str(foreign_unsigned.pk),
            "effective_on": str(DAY),
            "reason": "Probe",
            "request_key": str(uuid.uuid4()),
        },
        content_type="application/json",
    )
    assert resp.status_code == 400
    assert "instrument" in resp.json()["error"]["detail"]


def test_totals_api_invalid_view_returns_400_and_supports_history(actor, client):
    client.force_login(actor)
    assert client.get("/api/v1/portfolio/acquisition-items/totals/?view=invalid").status_code == 400
    assert client.get("/api/v1/portfolio/acquisition-items/totals/?history=1").status_code == 200


def test_stale_receipt_reversal_check_and_idempotency_oracle(
    actor, catalog, contract, instrument, user_factory, unit
):
    v1 = publish_rows(actor, catalog, [row()])
    item = acquire(actor, contract, v1)
    execution.contract_ceiling(actor, item, _cmd(instrument=instrument, amount_state="NONE"))
    execution.supply_terms(
        actor,
        item,
        _cmd(
            instrument=instrument,
            unit="unit",
            minimum_state="NONE",
            maximum_state="DEFINED",
            maximum_quantity=Decimal("10"),
            amount_state="NONE",
        ),
    )
    rec = execution.consume(
        actor, item, _cmd(quantity=Decimal("2"), evidence="NF-1", effective_on=DAY)
    )
    # Hold a stale reference BEFORE reversing
    stale_rec = AcquisitionConsumption.objects.get(pk=rec.pk)
    execution.reverse(actor, item, rec, _cmd(effective_on=DAY))

    # Reversing again with stale instance raises ValidationError (NOT IntegrityError)
    with pytest.raises(ValidationError, match="already reversed"):
        execution.reverse(actor, item, stale_rec, _cmd(effective_on=DAY))

    # Accepting with stale instance raises ValidationError
    acceptor = user_factory(role=None)
    role = AccessRole.objects.get(code="ACQ_HARDENING_FULL")
    RoleAssignment.objects.create(user=acceptor, role=role)
    with pytest.raises(ValidationError, match="standing receipt"):
        execution.accept(acceptor, item, stale_rec, _cmd(evidence="Termo", effective_on=DAY))

    # Cross-user request_key with DIFFERENT payload raises PermissionDenied (not ValidationError oracle)
    key = uuid.uuid4()
    execution.operate(actor, item, {"status": "SUSPENDED", "effective_on": DAY, "reason": "A", "request_key": key})
    with pytest.raises(PermissionDenied):
        execution.operate(
            acceptor, item, {"status": "OPEN", "effective_on": DAY, "reason": "Different", "request_key": key}
        )


def test_cross_parent_patch_and_new_item_missing_original(actor, reader, catalog, contract, unit, user_factory):
    approver = user_factory(superuser=True)
    cycle = _cycle(mode=PlanningMode.CONSOLIDATED, manager=actor, approver=approver)
    foundation, need = _approved_foundation(cycle, actor, approver, unit)
    plan = cycle.plans.get(kind=ICTPlanKind.CONSOLIDATED)
    revision = _revision(plan, foundation, actor)
    objective, _ = _strategic_content(revision, actor)
    action, _, _ = _tactical_content(revision, objective, need, actor)
    v1 = publish_rows(actor, catalog, [row()])
    cat_item = AcquisitionCatalogItem.objects.get(version=v1)
    action_item = service.save_item(
        actor,
        AcquisitionItem(),
        {"action": action, "original_item": cat_item, "reference_date": DAY},
    )

    # Attacker with contract edit permission + read permissions (but NOT cycle manager) tries PATCH {contract: ...}
    attacker = user_factory(role=None)
    atk_role = AccessRole.objects.create(code="ACQ_ATK", name="Attacker")
    atk_role.capabilities.set(
        Capability.objects.filter(code__endswith=".read")
        | Capability.objects.filter(code=CapabilityCode.CONTRACTS_MANAGE)
    )
    RoleAssignment.objects.create(user=attacker, role=atk_role, unit=unit)
    with pytest.raises(PermissionDenied):
        service.save_item(attacker, action_item, {"contract": contract})

    # new=True with original_item=None raises ValidationError (not AttributeError)
    with pytest.raises(ValidationError):
        service.save_item(actor, AcquisitionItem(), {"contract": contract, "reference_date": DAY})


def test_need_parent_open_model_guard_and_validation_fixes(actor, catalog, contract, instrument, unit, user_factory):
    approver = user_factory(superuser=True)
    cycle = _cycle(mode=PlanningMode.CONSOLIDATED, manager=actor, approver=approver)
    foundation, need = _approved_foundation(cycle, actor, approver, unit)
    v1 = publish_rows(actor, catalog, [row()])
    cat_item = AcquisitionCatalogItem.objects.get(version=v1)

    # Direct .save() on ACCEPTED need must fail!
    assert need.state == PlanningNeedState.ACCEPTED
    with pytest.raises(ValidationError):
        AcquisitionItem(need=need, original_item=cat_item, reference_date=DAY).save()

    # Currency validation even when value is None
    with pytest.raises(ValidationError) as exc:
        validate_currency_amount("usd", None)
    assert "currency" in exc.value.message_dict

    # Bounds clean strips unit and rejects NaN
    item = AcquisitionItem(
        contract=contract,
        original_item=cat_item,
        reference_date=DAY,
        unit="  box  ",
        minimum_state=LimitState.DEFINED,
        minimum_quantity=Decimal("1"),
    )
    item.clean()
    assert item.unit == "box"
    item.minimum_quantity = Decimal("NaN")
    with pytest.raises(ValidationError):
        item.clean()

    # Ceiling clean keys error on maximum_amount
    ceiling = AcquisitionContractCeiling(
        contract=contract,
        instrument=instrument,
        amount_state=LimitState.DEFINED,
        maximum_amount=None,
        effective_on=DAY,
        reason="Test",
        request_key=uuid.uuid4(),
        created_by=actor,
    )
    with pytest.raises(ValidationError) as exc:
        ceiling.clean()
    assert "maximum_amount" in exc.value.message_dict

    # Whitespace-only evidence rejected on consumption and acceptance
    cons_item = acquire(actor, contract, v1)
    cons = AcquisitionConsumption(
        item=cons_item,
        quantity=Decimal("1"),
        evidence="   ",
        effective_on=DAY,
        reason="Test",
        request_key=uuid.uuid4(),
        created_by=actor,
    )
    with pytest.raises(ValidationError) as exc:
        cons.clean()
    assert "evidence" in exc.value.message_dict

    cons.evidence = "NF-001"
    acc = AcquisitionAcceptance(
        receipt=cons,
        evidence="   ",
        effective_on=DAY,
        reason="Test",
        request_key=uuid.uuid4(),
        created_by=actor,
    )
    with pytest.raises(ValidationError) as exc:
        acc.clean()
    assert "evidence" in exc.value.message_dict


def test_http_method_guards_next_action_reversal_form_and_cycle_capability(
    actor, catalog, contract, instrument, unit, client, user_factory
):
    v1 = publish_rows(actor, catalog, [row()])
    item = acquire(actor, contract, v1)
    client.force_login(actor)

    # Read-only HTML views reject POST with 405
    assert client.post(reverse("management:acquisition-catalog-list"), {}).status_code == 405
    assert client.post(reverse("management:acquisition-items"), {}).status_code == 405
    assert client.post(reverse("management:acquisition-item-detail", args=[item.pk]), {}).status_code == 405
    assert client.post(reverse("management:acquisition-template"), {}).status_code == 405
    assert client.delete(reverse("management:acquisition-catalog-create")).status_code == 405

    # Next action directs to contract-ceiling when supply terms are already complete
    execution.supply_terms(
        actor,
        item,
        _cmd(
            instrument=instrument,
            unit="unit",
            minimum_state="NONE",
            maximum_state="DEFINED",
            maximum_quantity=Decimal("5"),
            amount_state="NONE",
        ),
    )
    detail = client.get(reverse("management:acquisition-item-detail", args=[item.pk]))
    assert "contract-ceiling" in (detail.context["next_action"]["action_url"] or "")

    # Closed item next action reflects closed status
    execution.operate(actor, item, _cmd(status="CLOSED", effective_on=DAY))
    closed_detail = client.get(reverse("management:acquisition-item-detail", args=[item.pk]))
    assert not closed_detail.context["next_action"]["can_act"]
    assert "closed" in closed_detail.context["next_action"]["action"].lower()

    # ReversalForm validates missing request_key
    rev_form = ReversalForm(data={"effective_on": str(DAY), "reason": "Mistake"})
    assert not rev_form.is_valid()
    assert rev_form.non_field_errors()

    # authorize() for action with execution_unit=None falls back to _has_cycle_capability (scoped user works)
    from governance.models import PlanningTeamMember, PlanningTeamRole

    approver = user_factory(superuser=True)
    scoped_mgr = user_factory(role=None)
    role = AccessRole.objects.create(code="ACQ_SCOPED_MGR", name="Scoped cycle manager")
    role.capabilities.set(Capability.objects.all())
    RoleAssignment.objects.create(user=scoped_mgr, role=role, unit=unit)
    cycle = _cycle(mode=PlanningMode.CONSOLIDATED, manager=actor, approver=approver, units=(unit,))
    PlanningTeamMember.objects.create(
        cycle=cycle, user=scoped_mgr, role=PlanningTeamRole.COORDINATOR, active=True
    )
    foundation, need = _approved_foundation(cycle, actor, approver, unit)
    plan = cycle.plans.get(kind=ICTPlanKind.CONSOLIDATED)
    revision = _revision(plan, foundation, scoped_mgr)
    objective, _ = _strategic_content(revision, scoped_mgr)
    action, _, _ = _tactical_content(revision, objective, need, scoped_mgr)
    action.execution_unit = None
    action.save(update_fields=["execution_unit"])
    action_item = service.save_item(
        scoped_mgr,
        AcquisitionItem(),
        {"action": action, "original_item": AcquisitionCatalogItem.objects.get(version=v1), "reference_date": DAY},
    )
    assert execution.authorize(scoped_mgr, action_item, "operate").pk == action_item.pk


def test_posted_sources_locale_parsing_and_reversal_view_description(
    actor, catalog, contract, instrument, client
):
    from django.test import RequestFactory

    from governance.acquisition_views import _posted_sources

    v1 = publish_rows(actor, catalog, [row()])
    item = acquire(actor, contract, v1)
    execution.contract_ceiling(actor, item, _cmd(instrument=instrument, amount_state="NONE"))
    execution.supply_terms(
        actor,
        item,
        _cmd(
            instrument=instrument,
            unit="unit",
            minimum_state="NONE",
            maximum_state="DEFINED",
            maximum_quantity=Decimal("10"),
            amount_state="NONE",
        ),
    )
    rec = execution.consume(actor, item, _cmd(quantity=Decimal("2"), evidence="NF-REV-99", effective_on=DAY))
    client.force_login(actor)
    rev_page = client.get(
        reverse("management:acquisition-execution-command", args=[item.pk, "reversals"])
        + f"?original={rec.pk}"
    )
    assert rev_page.status_code == 200
    assert "NF-REV-99" in rev_page.context["description"]

    # Locale-aware decimal parsing handles pt-BR thousands separator
    rf = RequestFactory()
    with translation.override("pt-br"):
        req = rf.post("/", {f"source_{item.pk}": "1.000,50"})
        parsed = _posted_sources(req, [item])
    assert parsed == [(item, Decimal("1000.50"))]


def test_check_sources_rejects_sub_quantum_precision_and_overflow(planning_case, user_factory):
    manager, *_, action = planning_case
    cat = service.save_catalog(
        manager, AcquisitionCatalog(), {"identifier": "hard-lots", "name": "Hard Lots", "nature": "GOODS"}
    )
    cat_item = publish_rows(manager, cat, [row()]).acquisitioncatalogitem_set.get()
    planned = service.save_item(
        manager,
        AcquisitionItem(),
        {
            "action": action,
            "original_item": cat_item,
            "reference_date": DAY,
            "unit": "unit",
            "minimum_state": LimitState.NONE,
            "maximum_state": LimitState.NONE,
        },
    )
    _, assessment, *_ = investment(planning_case)
    proc = procurement(planning_case, assessment)
    lot = proc.lots.get()

    for bad_qty in (Decimal("0.0000005"), Decimal("1.1234567"), Decimal("1e18")):
        with pytest.raises(ValidationError):
            service.save_item(
                manager,
                AcquisitionItem(),
                {
                    "lot": lot,
                    "original_item": cat_item,
                    "reference_date": DAY,
                    "unit": "unit",
                    "sources": [(planned, bad_qty)],
                },
            )

    # Valid lot item created, then hidden source blocks replacement for restricted editor
    lot_item = service.save_item(
        manager,
        AcquisitionItem(),
        {
            "lot": lot,
            "original_item": cat_item,
            "reference_date": DAY,
            "unit": "unit",
            "sources": [(planned, Decimal("2.500000"))],
        },
    )
    from governance.models import PlanningAction

    PlanningAction.objects.filter(pk=action.pk).update(visibility="RESTRICTED")
    restricted_editor = user_factory(role=None)
    role = AccessRole.objects.create(code="ACQ_LOT_RESTRICTED", name="Lot restricted")
    role.capabilities.set(Capability.objects.all())
    RoleAssignment.objects.create(user=restricted_editor, role=role, unit=proc.demand.unit)
    with pytest.raises(ValidationError, match="outside your access"):
        service.save_item(restricted_editor, lot_item, {"sources": []})
    assert lot_item.sources.count() == 1

