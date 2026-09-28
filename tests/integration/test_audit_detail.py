import pytest
from django.urls import reverse

from core.models import AuditEvent, Role
from governance.models import Contract, Supplier
from governance.services.audit_presentation import action_label

pytestmark = pytest.mark.django_db


def test_action_labels_are_readable():
    assert action_label("WORKFLOW_APPROVE").endswith("Approve")
    assert action_label("COMPLIANCE_BASELINE_SCHEDULED") == "Compliance baseline scheduled"


def test_audit_detail_shows_field_changes_and_record_history(client, unit, user_factory):
    auditor = user_factory(role=Role.AUDITOR)
    contract = Contract.objects.create(
        number="5", year=2026, object="Before", supplier=Supplier.objects.create(legal_name="S"), unit=unit
    )
    event = AuditEvent.append(
        action="UPDATE",
        object_type="governance.contract",
        object_id=str(contract.pk),
        actor=None,
        before={"object": "Before", "notes": ""},
        after={"object": "After", "notes": ""},
    )
    client.force_login(auditor)
    response = client.get(reverse("management:audit-detail", args=[event.pk]))
    assert response.status_code == 200
    changed = [row for row in response.context["changes"] if row["changed"]]
    assert [(row["before"], row["after"]) for row in changed] == [("Before", "After")]
    assert len(response.context["changes"]) == 2
    history = client.get(reverse("management:audit-list"), {"object": str(contract.pk)})
    assert list(history.context["page"]) and all(
        item.object_id == str(contract.pk) for item in history.context["page"]
    )

    contract_page = client.get(reverse("management:contract-detail", args=[contract.pk]))
    if contract_page.status_code == 200:
        assert f"?object={contract.pk}" in contract_page.content.decode()


def test_audit_detail_requires_audit_access(client, user_factory):
    viewer = user_factory(role=Role.VIEWER)
    event = AuditEvent.append(action="CREATE", object_type="core.user", object_id="1", actor=None)
    client.force_login(viewer)
    assert client.get(reverse("management:audit-detail", args=[event.pk])).status_code == 403
