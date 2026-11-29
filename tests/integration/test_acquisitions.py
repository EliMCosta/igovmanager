from datetime import date
from unittest.mock import patch

import pytest
from django.core.exceptions import PermissionDenied, ValidationError
from django.urls import reverse
from django.utils import translation
from django.utils.translation import gettext

from core.models import AccessRole, Capability, Role, RoleAssignment
from governance.acquisition_models import (
    AcquisitionCatalog,
    AcquisitionCatalogItem,
    AcquisitionClassification,
    AcquisitionCompatibility,
    AcquisitionImportProfile,
    AcquisitionItem,
)
from governance.services import acquisitions as service
from tests.support.acquisitions import acquire, csv_file, import_rows, publish_rows, row
from tests.support.acquisitions import actor as _fixture_actor
from tests.support.acquisitions import catalog as _fixture_catalog
from tests.support.acquisitions import private_media as _fixture_private_media
from tests.support.client import refused_post
from tests.support.frontend import Elements

pytest_plugins = ["tests.support.contracts"]

pytestmark = pytest.mark.django_db


actor = _fixture_actor
catalog = _fixture_catalog
private_media = _fixture_private_media


def operate(actor, item, status, day=date(2022, 1, 1)):
    from uuid import uuid4

    from governance.services import acquisition_execution

    acquisition_execution.operate(
        actor, item, {"status": status, "effective_on": day, "reason": "Recorded", "request_key": uuid4()}
    )


def test_import_snapshot_and_duplicate_upload(actor, catalog):
    version = import_rows(actor, catalog, [row(name="D" * 1500)])
    assert version.state == "READY"
    item = AcquisitionCatalogItem.objects.get(version=version)
    assert item.code == "001" and len(item.description) == 1500
    same = service.upload(
        actor, catalog, csv_file([row(name="D" * 1500)]), AcquisitionImportProfile.objects.get(name="Test")
    )
    assert same.pk == version.pk
    profile = AcquisitionImportProfile.objects.get(name="Test")
    profile.mapping["code"] = "different"
    profile.save()
    version.refresh_from_db()
    assert version.profile_snapshot["code"] == "code"


@pytest.mark.parametrize(
    "rows", [[row(), row()], [row(code="")], [row(name="")], [row(active="unknown")], [row()[:-1] + [""]]]
)
def test_invalid_source_cannot_publish(actor, catalog, rows):
    version = import_rows(actor, catalog, rows)
    assert version.state == "INVALID"
    with pytest.raises(ValidationError):
        service.publish(actor, version)


def test_ten_levels_and_missing_levels(actor, catalog):
    item = ["0001", "Item", "GOODS", "true"] + [value for n in range(10) for value in (str(n), f"Level {n}")]
    version = import_rows(actor, catalog, [item], 10)
    assert version.state == "READY"
    assert AcquisitionCatalogItem.objects.get(version=version).classification.depth == 10
    profile = service.builtin_profiles()["Generic CSV"]
    profile["levels"].append(profile["levels"][0])
    with pytest.raises(ValidationError):
        service.validate_profile(profile)


def test_normalization_and_reconciliation(actor, catalog, contract):
    first = publish_rows(
        actor, catalog, [row(name="Café"), row("002", "Old"), row("003", "Gone"), row("004", "Same")]
    )
    items = [acquire(actor, contract, first, code=f"{n:03}") for n in range(1, 5)]
    second = publish_rows(
        actor,
        catalog,
        [
            row(name=" Cafe\u0301 ", active="false", group="02"),
            row("002", "Changed"),
            row("099", "Gone"),
            row("004", "Same", group="02"),
        ],
    )
    links = list(AcquisitionCompatibility.objects.filter(version=second).order_by("source__code"))
    # An exact match the new version marks inactive is not an equivalent: it waits for a decision.
    assert [link.result for link in links] == ["PENDING", "PENDING", "PENDING", "AUTOMATIC"]
    assert links[0].target is None
    assert links[3].target.classification.code == "02"
    items[0].refresh_from_db()
    assert items[0].original_item.version_id == first.pk
    with pytest.raises(ValidationError):
        acquire(actor, contract, second)
    with pytest.raises(ValidationError):
        acquire(actor, contract, first)


def test_manual_resolution_and_stale_version(actor, catalog, contract):
    first = publish_rows(actor, catalog, [row()])
    item = acquire(actor, contract, first)
    second = publish_rows(actor, catalog, [row("002", "New")])
    target = AcquisitionCatalogItem.objects.get(version=second)
    service.resolve(actor, second, [item.pk], target, "Verified equivalent")
    assert item.compatibilities.get(version=second).result == "MANUAL"
    third = publish_rows(actor, catalog, [row("002", "New", group="02")])
    assert item.compatibilities.get(version=third).result == "AUTOMATIC"
    with pytest.raises(ValidationError):
        service.resolve(actor, second, [item.pk], target, "Stale")
    service.resolve(actor, third, [item.pk], None, "No equivalent after review")
    assert item.compatibilities.get(version=third).result == "NO_EQUIVALENT"


def test_history_cutoff_and_active_contract(actor, catalog, contract):
    first = publish_rows(actor, catalog, [row()])
    active = acquire(actor, contract, first, reference_date=date(2000, 1, 1))
    operate(actor, active, "CLOSED")
    ongoing = acquire(actor, contract, first, reference_date=date(2000, 1, 1))
    boundary = acquire(actor, contract, first, reference_date=date(2021, 9, 16))
    operate(actor, boundary, "CLOSED")
    old = acquire(actor, contract, first, reference_date=date(2021, 9, 15))
    operate(actor, old, "CLOSED")
    with patch.object(service.timezone, "localdate", return_value=date(2026, 9, 16)):
        second = publish_rows(actor, catalog, [row(group="02")])
    assert active.compatibilities.filter(version=second).exists()
    contract.active = False
    contract.status = "CLOSED"
    contract.save()
    with patch.object(service.timezone, "localdate", return_value=date(2026, 9, 16)):
        third = publish_rows(actor, catalog, [row(group="03")])
    assert ongoing.compatibilities.filter(version=third).exists()
    assert boundary.compatibilities.filter(version=third).exists()
    assert not old.compatibilities.filter(version=third).exists()
    with patch.object(service.timezone, "localdate", return_value=date(2026, 9, 16)):
        [labelled] = service.attach_current([AcquisitionItem.objects.get(pk=old.pk)])
    assert labelled.compatibility_label == gettext("Outside the automatic history window")
    service.resolve(
        actor, third, [old.pk], AcquisitionCatalogItem.objects.get(version=third), "Historical inclusion"
    )
    assert old.compatibilities.filter(version=third).exists()
    with patch.object(service.timezone, "localdate", return_value=date(2024, 2, 29)):
        assert service._with_cutoff(third).cutoff_date == date(2019, 2, 28)


def test_publication_serialized_and_reconcile_idempotent(actor, catalog, contract):
    first = publish_rows(actor, catalog, [row()])
    acquire(actor, contract, first)
    second = import_rows(actor, catalog, [row(group="02")])
    service.publish(actor, second)
    third = import_rows(actor, catalog, [row(group="03")])
    with pytest.raises(ValidationError):
        service.publish(actor, third)
    service.reconcile(second.pk)
    service.reconcile(second.pk)
    assert AcquisitionCompatibility.objects.filter(version=second).count() == 1
    service.publish(actor, third)


def test_import_retry_from_checkpoint(actor, catalog, monkeypatch):
    monkeypatch.setattr(service, "BATCH_SIZE", 2)
    profile = AcquisitionImportProfile.objects.get(name="Generic CSV")
    profile.mapping["levels"] = profile.mapping["levels"][:1]
    version = service.upload(actor, catalog, csv_file([row(str(n)) for n in range(5)]), profile)
    original = service._save_import_batch

    def interrupted(version, expected, number, *args):
        if expected == 2:
            raise OSError("worker interrupted")
        return original(version, expected, number, *args)

    with patch.object(service, "_save_import_batch", side_effect=interrupted), pytest.raises(OSError):
        service.import_version(version.pk)
    version.refresh_from_db()
    assert version.processed_rows == 2
    service.import_version(version.pk)
    assert AcquisitionCatalogItem.objects.filter(version=version).count() == 5


def test_scope_denies_foreign_and_scoped_publication(actor, catalog, contract, user_factory, other_unit):
    version = publish_rows(actor, catalog, [row()])
    item = acquire(actor, contract, version)
    outsider = user_factory(role=None)
    role = AccessRole.objects.get(code="ACQUISITION_TEST")
    RoleAssignment.objects.create(user=outsider, role=role, unit=other_unit)
    assert not service.scoped_items(outsider).exists()
    with pytest.raises(PermissionDenied):
        service.resolve(outsider, version, [item.pk], None, "Not authorized")
    with pytest.raises(PermissionDenied):
        service.save_catalog(
            outsider, AcquisitionCatalog(), {"identifier": "bad", "name": "Bad", "nature": "GOODS"}
        )


def test_contract_acquisition_link_resolves_parent_outside_analysis_scope(
    actor, catalog, contract, client, user_factory, other_unit
):
    version = publish_rows(actor, catalog, [row()])
    item = acquire(actor, contract, version)
    client.force_login(user_factory(role=Role.CONTRACT_MANAGER))
    contract_url = reverse("management:contract-detail", args=[contract.pk])
    detail = client.get(contract_url, {"scope_unit": other_unit.pk, "scope_mode": "own"})
    assert detail.status_code == 200
    list_url = reverse("management:acquisition-items")
    items_url = next(
        attrs["href"]
        for tag, attrs in Elements(detail.text).elements
        if tag == "a" and attrs.get("href", "").startswith(f"{list_url}?contract={contract.pk}")
    )
    scoped = client.get(items_url)
    assert scoped.status_code == 200
    assert scoped.context["parent"] == contract
    assert not scoped.context["page"].object_list

    in_scope = client.get(list_url, {"contract": contract.pk, "scope_unit": contract.unit_id})
    assert list(in_scope.context["page"]) == [item]

    client.force_login(user_factory(role=Role.CONTRACT_MANAGER, unit=other_unit))
    assert client.get(items_url).status_code == 404


def test_published_content_immutable(actor, catalog):
    version = publish_rows(actor, catalog, [row()])
    item = AcquisitionCatalogItem.objects.get(version=version)
    item.description = "Changed"
    with pytest.raises(ValidationError):
        item.save()
    with pytest.raises(ValidationError):
        AcquisitionCatalogItem.objects.filter(pk=item.pk).update(description="Changed")
    with pytest.raises(ValidationError):
        AcquisitionClassification.objects.filter(version=version).delete()
    version.profile_snapshot = {}
    with pytest.raises(ValidationError):
        version.save()


def test_web_and_api_flow(actor, catalog, contract, client):
    version = publish_rows(actor, catalog, [row()])
    item = acquire(actor, contract, version)
    client.force_login(actor)
    for route, args, query in [
        ("acquisition-catalog-list", [], ""),
        ("acquisition-catalog-detail", [catalog.pk], ""),
        ("acquisition-version", [version.pk], ""),
        ("acquisition-profile-edit", [AcquisitionImportProfile.objects.get(name="Generic CSV").pk], ""),
        ("acquisition-items", [], f"?contract={contract.pk}"),
        ("acquisition-item-edit", [], f"?contract={contract.pk}"),
        ("acquisition-item-edit", [item.pk], ""),
        ("acquisition-resolve", [version.pk], "?all=1"),
    ]:
        result = client.get(reverse("management:" + route, args=args) + query)
        assert result.status_code == 200, (route, result.content[:1000])
    for path in [
        "acquisition-catalogs",
        "acquisition-catalogs/profiles",
        "acquisition-catalogs/versions",
        "acquisition-catalogs/classifications",
        "acquisition-catalogs/items",
        "acquisition-items",
        "acquisition-items/compatibilities",
    ]:
        result = client.get(f"/api/v1/portfolio/{path}/")
        assert result.status_code == 200, (path, result.content[:1000])
    result = client.post(
        "/api/v1/portfolio/acquisition-items/",
        data={
            "contract": str(contract.pk),
            "original_item": str(item.original_item_id),
            "reference_date": "2026-09-16",
        },
        content_type="application/json",
    )
    assert result.status_code == 201, result.content


def test_planning_items_are_copied_and_frozen(actor, catalog, unit, user_factory, contract):
    from governance.models import ICTPlanKind, ICTPlanRevision, PlanningMode
    from governance.services.planning import _clone_plan_contents, plan_payload
    from tests.support.planning import (
        _approved_foundation,
        _cycle,
        _revision,
        _strategic_content,
        _tactical_content,
    )

    approver = user_factory(superuser=True)
    cycle = _cycle(mode=PlanningMode.CONSOLIDATED, manager=actor, approver=approver)
    foundation, need = _approved_foundation(cycle, actor, approver, unit)
    plan = cycle.plans.get(kind=ICTPlanKind.CONSOLIDATED)
    revision = _revision(plan, foundation, actor)
    objective, indicator = _strategic_content(revision, actor)
    action, _, _ = _tactical_content(revision, objective, need, actor)
    version = publish_rows(actor, catalog, [row()])
    original = AcquisitionCatalogItem.objects.get(version=version)
    planned = service.save_item(
        actor,
        AcquisitionItem(),
        {"action": action, "original_item": original, "reference_date": date(2026, 9, 16)},
    )
    contractual = service.save_item(
        actor,
        AcquisitionItem(),
        {
            "contract": contract,
            "planned_item": planned,
            "original_item": original,
            "reference_date": date(2026, 9, 16),
        },
    )
    assert contractual.planned_item == planned
    action.visibility = "RESTRICTED"
    action.save()
    outsider = user_factory(role=None)
    RoleAssignment.objects.create(user=outsider, role=AccessRole.objects.get(code="ACQUISITION_TEST"))
    assert not service.scoped_items(outsider).filter(pk=planned.pk).exists()
    assert not service.scoped_actions(outsider).filter(pk=action.pk).exists()
    action.visibility = "INTERNAL"
    action.save()
    before = plan_payload(revision)
    assert before["actions"][0]["acquisition_items"][0]["code"] == "001"
    ICTPlanRevision.objects.filter(pk=revision.pk).update(state="APPROVED")
    next_revision = _revision(plan, foundation, actor, predecessor=revision)
    _clone_plan_contents(revision, next_revision, need_by_key={(str(need.unit_id), need.code): need})
    clone = AcquisitionItem.objects.get(action__plan_revision=next_revision)
    assert clone.predecessor == planned and clone.original_item == original
    # Approval carry-over compares these snapshots, so a clone must hash identically.
    [before_item], [after_item] = service.action_snapshot(action), service.action_snapshot(clone.action)
    assert {**before_item, "id": None} == {**after_item, "id": None} and before_item["state"] == ""
    assert "qualification" not in before_item
    ICTPlanRevision.objects.filter(pk=revision.pk).update(state="APPROVED")
    with pytest.raises(ValidationError):
        service.save_item(actor, planned, {"description": "Cannot change approved content"})
    second = publish_rows(actor, catalog, [row("002", "New")])
    service.resolve(
        actor,
        second,
        [planned.pk],
        AcquisitionCatalogItem.objects.get(version=second),
        "Approved equivalence",
    )
    planned.refresh_from_db()
    assert planned.original_item == original
    assert service.action_snapshot(action) == before["actions"][0]["acquisition_items"]


@pytest.mark.postgres
@pytest.mark.django_db(transaction=True)
def test_concurrent_publications_use_one_catalog_lock(actor, catalog):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from django.db import close_old_connections

    first = import_rows(actor, catalog, [row()])
    second = import_rows(actor, catalog, [row(group="02")])
    ready = Barrier(2)

    def publish_one(version):
        close_old_connections()
        try:
            ready.wait(timeout=10)
            try:
                service.publish(actor, version)
                return "published"
            except ValidationError:
                return "blocked"
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(publish_one, [first, second]))
    assert sorted(results) == ["blocked", "published"]
    assert catalog.versions.filter(compatibility_running=True).count() == 1


def test_bad_profile_payload_fails_clearly(actor):
    mapping = service.builtin_profiles()["Generic CSV"]
    for key, value in [
        ("encoding", []),
        ("nature_values", []),
        ("status_values", {"x": "true"}),
        ("delimiter", ";;"),
    ]:
        with pytest.raises(ValidationError):
            service.validate_profile({**mapping, key: value})


def test_corrected_profile_can_reimport_same_file(actor, catalog):
    profile = AcquisitionImportProfile.objects.get(name="Generic CSV")
    profile.mapping["levels"] = profile.mapping["levels"][:1]
    profile.mapping["description"] = "missing_column"
    first = service.upload(actor, catalog, csv_file([row()]), profile)
    service.import_version(first.pk)
    first.refresh_from_db()
    assert first.state == "INVALID"
    profile.mapping["description"] = "description"
    second = service.upload(actor, catalog, csv_file([row()]), profile)
    assert first.pk != second.pk and first.source_hash == second.source_hash
    service.import_version(second.pk)
    second.refresh_from_db()
    assert second.state == "READY"
    first.refresh_from_db()
    assert first.profile_snapshot["description"] == "missing_column"


def test_preview_counts_automatic_manual_and_hierarchy_changes(actor, catalog, contract):
    first = publish_rows(actor, catalog, [row(), row("002", "Old")])
    acquire(actor, contract, first)
    acquire(actor, contract, first, code="002")
    candidate = import_rows(actor, catalog, [row(group="02"), row("002", "Changed"), row("003", "New")])
    impact = service.preview(actor, candidate)
    assert impact == {
        "new": 1,
        "removed": 0,
        "changed": 1,
        "inactivated": 0,
        "reclassified": 1,
        "affected": 2,
        "automatic": 1,
        "pending": 1,
    }


def test_reconcile_resumes_and_revisits_older_pending_items(actor, catalog, contract, monkeypatch):
    first = publish_rows(actor, catalog, [row(), row("002", "Second")])
    acquire(actor, contract, first)
    acquire(actor, contract, first, code="002")
    candidate = import_rows(actor, catalog, [row("003", "Replacement")])
    service.publish(actor, candidate)
    monkeypatch.setattr(service, "BATCH_SIZE", 1)
    original = service._compatibility
    calls = 0

    def interrupted(item, version):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise OSError("worker stopped")
        return original(item, version)

    with patch.object(service, "_compatibility", side_effect=interrupted), pytest.raises(OSError):
        service.reconcile(candidate.pk)
    assert AcquisitionCompatibility.objects.filter(version=candidate).count() == 1
    service.reconcile(candidate.pk)
    assert AcquisitionCompatibility.objects.filter(version=candidate, result="PENDING").count() == 2
    latest = publish_rows(actor, catalog, [row(group="02"), row("002", "Second", group="02")])
    assert AcquisitionCompatibility.objects.filter(version=latest, result="AUTOMATIC").count() == 2


def test_execute_permission_must_cover_the_acquisition_unit(
    actor, catalog, contract, user_factory, other_unit
):
    version = publish_rows(actor, catalog, [row()])
    item = acquire(actor, contract, version)
    user = user_factory(role=None)
    read = AccessRole.objects.create(code="ACQ_READ_CONTRACT_WRITE", name="Global contract editor")
    read.capabilities.set(
        Capability.objects.filter(
            code__in=[
                "management.acquisition-catalogs.read",
                "contracts.records.read",
                "contracts.records.update",
            ]
        )
    )
    RoleAssignment.objects.create(user=user, role=read)
    execute = AccessRole.objects.create(code="ACQ_SCOPED_EXECUTE", name="Scoped compatibility")
    execute.capabilities.set(
        Capability.objects.filter(
            code__in=["management.acquisition-catalogs.read", "management.acquisition-catalogs.execute"]
        )
    )
    RoleAssignment.objects.create(user=user, role=execute, unit=other_unit)
    assert service.scoped_items(user).filter(pk=item.pk).exists()
    with pytest.raises(PermissionDenied):
        service.resolve(user, version, [item.pk], None, "Wrong scope")


@pytest.mark.external
@pytest.mark.parametrize(
    "name,nature,count,inactive", [("CATMAT", "GOODS", 343352, 0), ("CATSER", "SERVICES", 3095, 82)]
)
def test_full_local_source_files(actor, name, nature, count, inactive, record_property):
    import time
    from pathlib import Path

    from django.core.files import File

    path = Path("refs") / (name.lower() + ".csv")
    if not path.exists():
        pytest.skip("The optional local reference CSV is unavailable.")
    catalog = service.save_catalog(
        actor, AcquisitionCatalog(), {"identifier": name.lower(), "name": name, "nature": nature}
    )
    started = time.monotonic()
    with path.open("rb") as source:
        version = service.upload(
            actor, catalog, File(source, name=path.name), AcquisitionImportProfile.objects.get(name=name)
        )
    service.import_version(version.pk)
    version.refresh_from_db()
    assert version.state == "READY", version.report
    assert AcquisitionCatalogItem.objects.filter(version=version).count() == count
    assert AcquisitionCatalogItem.objects.filter(version=version, selectable=False).count() == inactive
    if name == "CATSER":
        assert AcquisitionCatalogItem.objects.filter(version=version, classification__depth=1).count() == 704
    record_property("import_seconds", round(time.monotonic() - started, 2))


def test_historical_api_retrieval_and_invalid_filter(actor, catalog, client):
    first = publish_rows(actor, catalog, [row()])
    item = AcquisitionCatalogItem.objects.get(version=first)
    publish_rows(actor, catalog, [row(group="02")])
    client.force_login(actor)
    assert client.get(f"/api/v1/portfolio/acquisition-catalogs/items/{item.pk}/").status_code == 200
    assert (
        client.get(
            f"/api/v1/portfolio/acquisition-catalogs/classifications/{item.classification_id}/"
        ).status_code
        == 200
    )
    assert client.get("/api/v1/portfolio/acquisition-catalogs/items/?version=invalid").status_code == 400
    assert client.get("/manage/portfolio/acquisition-items/?contract=invalid").status_code == 400


def test_reopened_old_acquisition_gets_current_classification(actor, catalog, contract):
    first = publish_rows(actor, catalog, [row()])
    item = acquire(actor, contract, first, reference_date=date(2000, 1, 1))
    operate(actor, item, "CLOSED")
    contract.active = False
    contract.status = "CLOSED"
    contract.save()
    second = publish_rows(actor, catalog, [row(group="02")])
    assert not item.compatibilities.filter(version=second).exists()
    # A closed contract takes no operational events (D2): its item reopens with the contract.
    contract.status = "NORMAL"
    contract.save()
    operate(actor, item, "OPEN", date(2022, 1, 2))
    service.reconcile_item(item.pk)
    assert item.compatibilities.get(version=second).result == "AUTOMATIC"


def test_upload_audit_failure_removes_uncommitted_source(actor, catalog, settings):
    from pathlib import Path

    profile = AcquisitionImportProfile.objects.get(name="Generic CSV")
    with (
        patch.object(service, "record_transition", side_effect=RuntimeError("audit failed")),
        pytest.raises(RuntimeError),
    ):
        service.upload(actor, catalog, csv_file([row()]), profile)
    assert not catalog.versions.exists()
    assert not list(Path(settings.MEDIA_ROOT).rglob("*.csv"))


@pytest.mark.parametrize("account", ["superuser", "administrator", "unassigned"])
def test_acquisition_pages_without_business_permission_are_forbidden(
    account, actor, catalog, contract, client, user_factory, monkeypatch
):
    from core.models import Role

    # MFA has separate coverage; exercise an already authenticated account.
    monkeypatch.setattr("core.middleware.requires_totp", lambda user: False)
    version = publish_rows(actor, catalog, [row()])
    item = acquire(actor, contract, version)
    user = user_factory(
        role=Role.ADMIN if account == "administrator" else None,
        superuser=account == "superuser",
    )
    client.force_login(user)
    for route, args in (
        ("acquisition-catalog-list", []),
        ("acquisition-items", []),
        ("acquisition-catalog-detail", [catalog.pk]),
        ("acquisition-item-detail", [item.pk]),
        ("acquisition-catalog-create", []),
        ("acquisition-template", []),
    ):
        assert client.get(reverse("management:" + route, args=args)).status_code == 403
    assert refused_post(client.post(reverse("management:acquisition-catalog-create"), {}))


@pytest.mark.parametrize("route", ["acquisition-catalog-list", "acquisition-items"])
def test_acquisition_lists_require_login(client, route):
    response = client.get(reverse("management:" + route))
    assert response.status_code == 302
    assert "/login/" in response.url


@pytest.mark.locale("pt-br")
def test_generic_profile_accepts_level_columns_the_file_leaves_out(client, actor, catalog):
    # The file only carries level 1; levels 2-10 are absent, which is the same as empty.
    profile = AcquisitionImportProfile.objects.get(name="Generic CSV")
    assert len(profile.mapping["levels"]) == 10
    version = service.upload(actor, catalog, csv_file([row()]), profile)
    service.import_version(version.pk)
    version.refresh_from_db()
    assert version.state == "READY"
    assert [level["label"] for level in version.report["skipped_levels"]][:2] == ["Level 2", "Level 3"]
    # The page lists the one level used, in the reader's language, and no notice about the unused ones.
    client.force_login(actor)
    page = client.get(reverse("management:acquisition-version", args=[version.pk]))
    assert page.context["levels"] == [("Nível 1", "level_1_code", "level_1_name")]
    assert "Nível 2" not in page.content.decode() and "Level 2" not in page.content.decode()


def test_import_failure_names_the_missing_columns_and_stays_translatable(client, actor, catalog):
    profile = AcquisitionImportProfile.objects.get(name="Generic CSV")
    profile.mapping["levels"] = profile.mapping["levels"][:1]
    profile.mapping["description"] = "details"
    profile.mapping["status"] = "state"
    version = service.upload(actor, catalog, csv_file([row()]), profile)
    service.import_version(version.pk)
    version.refresh_from_db()
    assert version.state == "INVALID"
    assert "details" in version.report["fatal"] and "state" in version.report["fatal"]
    assert "[" not in version.report["fatal"]
    client.force_login(actor)
    url = reverse("management:acquisition-version", args=[version.pk])
    page = client.get(url).content.decode()
    assert "The file lacks the columns: details, state." in page
    assert "Correct the source file and upload a new version." in page
    # The stored recipe renders in the reader's language, not the language of the worker.
    with translation.override("pt-br"):
        assert "details, state" in version.fatal_messages[0]
        assert "The file lacks" not in version.fatal_messages[0]


def test_row_errors_read_without_the_internal_field_name(client, actor, catalog):
    profile = AcquisitionImportProfile.objects.get(name="Generic CSV")
    profile.mapping["levels"] = profile.mapping["levels"][:1]
    bad = csv_file([row() + ["extra"]])
    version = service.upload(actor, catalog, bad, profile)
    service.import_version(version.pk)
    client.force_login(actor)
    page = client.get(reverse("management:acquisition-version", args=[version.pk])).content.decode()
    assert "Row has an incorrect number of columns." in page and "row:" not in page


def test_a_level_missing_between_present_levels_is_reported_not_skipped(actor, catalog):
    import csv
    import io

    from django.core.files.uploadedfile import SimpleUploadedFile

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
            "level_3_code",
            "level_3_name",
        ]
    )
    writer.writerow(["001", "Desk", "GOODS", "true", "01", "Group 01", "03", "Group 03"])
    profile = AcquisitionImportProfile.objects.get(name="Generic CSV")
    version = service.upload(
        actor, catalog, SimpleUploadedFile("c.csv", out.getvalue().encode("utf-8-sig")), profile
    )
    service.import_version(version.pk)
    version.refresh_from_db()
    assert version.state == "INVALID"
    assert "level_2_code, level_2_name" in version.report["fatal"]
    assert not AcquisitionCatalogItem.objects.filter(version=version).exists()


@pytest.mark.locale("en")
def test_an_inactive_exact_match_waits_for_a_compatibility_decision(actor, catalog, contract):
    item = acquire(actor, contract, publish_rows(actor, catalog, [row()]))
    version = import_rows(actor, catalog, [row(active="false")])
    assert service.preview(actor, version)["automatic"] == 0
    assert service.preview(actor, version)["pending"] == 1
    service.publish(actor, version)
    service.reconcile(version.pk)
    link = item.compatibilities.get(version=version)
    assert link.result == "PENDING" and link.target is None
    assert link.reason == "Exact match is inactive in this version."
    [current] = service.attach_current([AcquisitionItem.objects.get(pk=item.pk)])
    assert current.current_item is None


@pytest.mark.parametrize("codec", ["rot13", "base64", "zlib", "hex", "bz2"])
def test_an_import_profile_needs_a_text_encoding(codec):
    mapping = service.builtin_profiles()["Generic CSV"]
    with pytest.raises(ValidationError, match="Unknown file encoding"):
        service.validate_profile({**mapping, "encoding": codec})


@pytest.mark.parametrize("codec", ["utf-8", "latin-1", "cp1252"])
def test_an_import_profile_takes_a_text_encoding(codec):
    mapping = service.builtin_profiles()["Generic CSV"]
    assert service.validate_profile({**mapping, "encoding": codec})["encoding"] == codec


@pytest.mark.locale("en")
def test_a_queued_version_whose_profile_has_no_text_encoding_ends_invalid(actor, catalog):
    profile = AcquisitionImportProfile.objects.get(name="Generic CSV")
    profile.mapping["levels"] = profile.mapping["levels"][:1]
    version = service.upload(actor, catalog, csv_file([row()]), profile)
    type(version).objects.filter(pk=version.pk).update(
        profile_snapshot={**version.profile_snapshot, "encoding": "rot13"}
    )
    assert service.import_version(version.pk) == {"state": "INVALID"}
    version.refresh_from_db()
    assert version.state == "INVALID" and version.fatal_messages == ["Unknown file encoding."]


@pytest.mark.locale("en")
def test_a_file_without_data_rows_says_so(actor, catalog):
    version = import_rows(actor, catalog, [])
    assert version.state == "INVALID" and version.processed_rows == 0
    assert version.fatal_messages == ["The file has no data rows."]


def test_patching_an_items_parent_to_null_is_a_client_error(actor, catalog, contract, client):
    item = acquire(actor, contract, publish_rows(actor, catalog, [row()]))
    client.force_login(actor)
    result = client.patch(
        f"/api/v1/portfolio/acquisition-items/{item.pk}/",
        data={"contract": None},
        content_type="application/json",
    )
    assert result.status_code == 400, result.content
    item.refresh_from_db()
    assert item.contract == contract
