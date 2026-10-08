import pytest
from django.urls import reverse

from core.models import Role
from governance.models import Contract, ExportFormat, FinancialEntry, Supplier
from governance.services.exports import can_download_export, generate_export, request_export
from tests.support.work import grant_work_management
from work.models import Task
from work.services import create_task

pytestmark = pytest.mark.django_db


def _tasks(unit, other_unit, user_factory):
    manager = user_factory(role=Role.PROJECT_MANAGER, unit=unit)
    grant_work_management(manager, unit=unit)
    elsewhere = user_factory(role=Role.PROJECT_MANAGER, unit=other_unit)
    grant_work_management(elsewhere, unit=other_unit)
    mine = create_task(actor=manager, title="Renew certificates", unit=unit, assignee=manager)
    theirs = create_task(actor=elsewhere, title="Hidden elsewhere", unit=other_unit, assignee=elsewhere)
    return manager, elsewhere, mine, theirs


def test_task_export_contains_only_exportable_rows(unit, other_unit, user_factory):
    manager, _elsewhere, mine, theirs = _tasks(unit, other_unit, user_factory)
    export, _job = request_export(
        actor=manager, format=ExportFormat.CSV, resource="TASKS", filters={"q": "Renew"}
    )
    content = bytes(generate_export(export).content).decode("utf-8-sig")
    assert "Renew certificates" in content and "Hidden elsewhere" not in content
    assert export.parameters["exported_ids"] == [str(mine.pk)]
    assert export.filename.startswith("govtic-tasks-")


def test_task_export_download_rechecks_current_visibility(unit, other_unit, user_factory):
    manager, elsewhere, mine, _theirs = _tasks(unit, other_unit, user_factory)
    export = generate_export(request_export(actor=manager, format=ExportFormat.XLSX, resource="TASKS")[0])
    assert can_download_export(export, manager)
    assert not can_download_export(export, elsewhere)
    Task.objects.filter(pk=mine.pk).update(unit=other_unit)
    assert not can_download_export(export, manager)


def test_export_create_view_accepts_a_resource(client, unit, other_unit, user_factory):
    manager, *_ = _tasks(unit, other_unit, user_factory)
    client.force_login(manager)
    content = client.get(reverse("management:task-list"), {"tab": "managed"}).content.decode()
    assert 'name="resource" value="TASKS"' in content
    response = client.post(
        reverse("management:export-create", args=["CSV"]), {"resource": "TASKS", "q": "Renew"}
    )
    assert response.status_code == 302
    viewer = user_factory(role=Role.VIEWER, unit=unit)
    client.force_login(viewer)
    assert (
        client.post(reverse("management:export-create", args=["CSV"]), {"resource": "TASKS"}).status_code
        == 403
    )
    assert (
        client.post(reverse("management:export-create", args=["CSV"]), {"resource": "NOPE"}).status_code
        == 403
    )


def test_contract_export_includes_financial_columns(unit, user_factory):
    from datetime import date
    from decimal import Decimal

    manager = user_factory(role=Role.CONTRACT_MANAGER)
    contract = Contract.objects.create(
        number="9", year=2026, object="Cloud", supplier=Supplier.objects.create(legal_name="S"), unit=unit
    )
    FinancialEntry.objects.create(
        contract=contract,
        entry_type="COMMITMENT",
        reference="NE-1",
        occurred_on=date(2026, 1, 5),
        amount=Decimal("1000"),
        fiscal_year=2026,
    )
    export, _ = request_export(actor=manager, format=ExportFormat.CSV)
    header, row = bytes(generate_export(export).content).decode("utf-8-sig").splitlines()[:2]
    assert header.split(";")[-4:] == ["Committed", "Recognized obligations", "Paid", "Available balance"]
    assert "1,000" in row.split(";")[-4] or "1.000" in row.split(";")[-4]


def test_exports_follow_each_resource_module(client, unit, other_unit, user_factory):
    from core.models import ModuleConfiguration

    manager, *_ = _tasks(unit, other_unit, user_factory)
    client.force_login(manager)
    url = reverse("management:export-create", args=["CSV"])

    ModuleConfiguration.objects.update_or_create(pk=1, defaults={"disabled_keys": ["contracts-register"]})
    response = client.post(url, {"resource": "TASKS"})
    assert response.status_code == 302
    export_pk = response["Location"].split("/")[-2]

    ModuleConfiguration.objects.update_or_create(pk=1, defaults={"disabled_keys": ["tasks"]})
    assert client.post(url, {"resource": "TASKS"}).status_code == 403
    assert client.get(reverse("management:export-download", args=[export_pk])).status_code == 403


def test_auditor_exports_the_risk_register_and_the_reader_does_not(client, unit, user_factory):
    from tests.support.risk_governance import create_risk

    risk = create_risk(unit, user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit))
    auditor = user_factory(role=Role.AUDITOR)
    export, _job = request_export(actor=auditor, format=ExportFormat.CSV, resource="RISKS")
    generate_export(export)
    assert export.parameters["exported_ids"] == [str(risk.pk)]
    client.force_login(auditor)
    assert "Export risks" in client.get(reverse("management:risk-list")).text
    client.force_login(user_factory(role=Role.VIEWER))
    assert "Export risks" not in client.get(reverse("management:risk-list")).text
