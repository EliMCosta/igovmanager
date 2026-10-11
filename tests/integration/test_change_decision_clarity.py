from __future__ import annotations

from datetime import timedelta

import pytest
from django.core.exceptions import ValidationError
from django.urls import reverse
from django.utils import timezone, translation

from core.models import Role
from governance.models import Application, ChangeAssessment, ChangeStatus, ReferenceValueKind
from governance.models.common import GuidingDocumentKind
from governance.services.oversight import assess_change, close_change, decide_change, return_change
from tests.support.governance_oversight import reference


def _change(unit, owner, status=ChangeStatus.DRAFT, **values):
    start = timezone.now() + timedelta(days=1)
    change = ChangeAssessment.objects.create(
        **{
            "title": "Rotate the message bus certificate",
            "description": "Certificate rotation.",
            "unit": unit,
            "change_type": reference(
                ReferenceValueKind.CHANGE_TYPE, values.get("operational_class", "NORMAL")
            ),
            "owner": owner,
            "requester": owner,
            "planned_start": start,
            "planned_end": start + timedelta(hours=2),
            "likelihood": 2,
            **values,
        }
    )
    change.target_nodes.add(
        Application.objects.create(name="Message bus", description="Bus", unit=unit).topology_node
    )
    ChangeAssessment.objects.filter(pk=change.pk).update(status=status)
    change.refresh_from_db()
    return change


@pytest.mark.django_db
def test_decider_sees_class_targets_evidence_and_emergency_reason(client, unit, user_factory):
    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    decider = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    change = _change(
        unit,
        owner,
        operational_class="EMERGENCY",
        emergency_reason="Bus down since 23h.",
        review_due=timezone.localdate() + timedelta(days=3),
        precondition_evidence="Rollback: restore the previous certificate.",
        test_evidence="Handshake verified in staging.",
    )
    assess_change(change, owner, decider)
    client.force_login(decider)

    response = client.get(reverse("management:change-detail", args=[change.pk]))
    html = response.content.decode()

    with translation.override(response["Content-Language"]):
        emergency = str(change.get_operational_class_display())
    assert f"· {emergency}</span>" in html
    for text in (
        "Message bus",
        "Bus down since 23h.",
        "Rollback: restore the previous",
        "Handshake verified",
    ):
        assert text in html


@pytest.mark.django_db
def test_change_type_must_agree_with_operational_class_or_is_derived(unit, user_factory):
    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    change = _change(unit, owner)
    change.operational_class = "EMERGENCY"
    change.emergency_reason = "Outage."
    change.review_due = timezone.localdate()
    with pytest.raises(ValidationError) as error:
        change.full_clean()
    assert "change_type" in error.value.message_dict

    change.change_type = None
    change.clean()
    assert change.change_type.code == "EMERGENCY"


def test_standard_change_class_is_not_the_document_kind():
    field = ChangeAssessment._meta.get_field("operational_class")
    with translation.override("pt-br"):
        assert str(dict(field.choices)["STANDARD"]) == "Padrão"
        assert str(GuidingDocumentKind.STANDARD.label) == "Norma"


@pytest.mark.django_db
def test_result_cannot_be_recorded_before_the_window(unit, user_factory):
    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    change = _change(unit, owner, status=ChangeStatus.APPROVED)
    with pytest.raises(ValidationError):
        close_change(change, owner, outcome=ChangeStatus.IMPLEMENTED, notes="Done early")
    change.refresh_from_db()
    assert change.status == ChangeStatus.APPROVED


@pytest.mark.django_db
def test_return_reason_heads_the_correction_form_and_leaves_after_resubmission(client, unit, user_factory):
    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    decider = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    change = _change(unit, owner)
    assess_change(change, owner, decider)
    return_change(change, decider, reason="Add the rollback plan.")
    client.force_login(owner)

    assert (
        "Add the rollback plan."
        in client.get(reverse("management:change-edit", args=[change.pk])).content.decode()
    )

    assess_change(change, owner, decider)
    detail = client.get(reverse("management:change-detail", args=[change.pk])).content.decode()
    assert "Add the rollback plan." not in detail


@pytest.mark.django_db
def test_draft_can_be_withdrawn_and_rejected_change_duplicated(client, unit, user_factory):
    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    decider = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    draft = _change(unit, owner)
    client.force_login(owner)
    detail = reverse("management:change-detail", args=[draft.pk])
    assert (
        reverse("management:change-close", args=[draft.pk, "cancelled"])
        in client.get(detail).content.decode()
    )

    client.post(
        reverse("management:change-close", args=[draft.pk, "cancelled"]), {"notes": "No longer needed."}
    )
    draft.refresh_from_db()
    assert draft.status == ChangeStatus.CANCELLED

    rejected = _change(unit, owner, title="Rejected rotation")
    assess_change(rejected, owner, decider)
    decide_change(rejected, decider, approve=False, notes="Window clashes with payroll.")
    copy_url = f"{reverse('management:change-create')}?copy={rejected.pk}"
    assert copy_url in client.get(reverse("management:change-detail", args=[rejected.pk])).content.decode()
    form = client.get(copy_url).context["form"]
    assert form.initial["title"] == "Rejected rotation"
    assert "external_reference" not in form.initial
