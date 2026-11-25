import csv
import io
from datetime import date

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile

from core.models import AccessRole, Capability, RoleAssignment
from governance.acquisition_models import (
    AcquisitionCatalog,
    AcquisitionCatalogItem,
    AcquisitionImportProfile,
    AcquisitionItem,
)
from governance.services import acquisitions as service


@pytest.fixture
def actor(user_factory):
    user = user_factory(role=None)
    role = AccessRole.objects.create(code="ACQUISITION_TEST", name="Acquisition tests")
    role.capabilities.set(Capability.objects.all())
    RoleAssignment.objects.create(user=user, role=role)
    return user


@pytest.fixture(autouse=True)
def private_media(settings, tmp_path):
    settings.MEDIA_ROOT = tmp_path
    for name, mapping in service.builtin_profiles().items():
        AcquisitionImportProfile.objects.get_or_create(name=name, defaults={"mapping": mapping})


@pytest.fixture
def catalog(actor):
    return service.save_catalog(
        actor, AcquisitionCatalog(), {"identifier": "test", "name": "Test", "nature": "GOODS"}
    )


def csv_file(rows, levels=1):
    out = io.StringIO()
    writer = csv.writer(out, delimiter=";")
    headers = ["code", "description", "nature", "active"]
    for n in range(1, levels + 1):
        headers += [f"level_{n}_code", f"level_{n}_name"]
    writer.writerow(headers)
    writer.writerows(rows)
    return SimpleUploadedFile("catalog.csv", out.getvalue().encode("utf-8-sig"))


def import_rows(actor, catalog, rows, levels=1):
    mapping = service.builtin_profiles()["Generic CSV"]
    mapping["levels"] = mapping["levels"][:levels]
    profile, _ = AcquisitionImportProfile.objects.get_or_create(name="Test", defaults={"mapping": mapping})
    profile.mapping = mapping
    version = service.upload(actor, catalog, csv_file(rows, levels), profile)
    service.import_version(version.pk)
    version.refresh_from_db()
    return version


def publish_rows(actor, catalog, rows):
    version = import_rows(actor, catalog, rows)
    service.publish(actor, version)
    service.reconcile(version.pk)
    version.refresh_from_db()
    catalog.refresh_from_db()
    return version


def row(code="001", name="Desk", active="true", group="01"):
    return [code, name, "GOODS", active, group, "Group " + group]


def acquire(actor, contract, version, code="001", **kwargs):
    return service.save_item(
        actor,
        AcquisitionItem(),
        {
            "contract": contract,
            "original_item": AcquisitionCatalogItem.objects.get(version=version, code=code),
            "reference_date": date(2026, 1, 1),
            **kwargs,
        },
    )
