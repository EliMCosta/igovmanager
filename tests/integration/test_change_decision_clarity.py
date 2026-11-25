from __future__ import annotations

import re
from datetime import timedelta

import pytest
from django.core.exceptions import ValidationError
from django.urls import reverse
from django.utils import timezone, translation

from core.models import AccessRole, Capability, Role, RoleAssignment
from governance.models import Application, ChangeAssessment, ChangeStatus, ReferenceValueKind
from governance.models.common import GuidingDocumentKind
from governance.services.oversight import assess_change, close_change, decide_change, return_change
from tests.support.governance_oversight import join_change_board, reference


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


@pytest.mark.django_db
def test_change_validation_reports_every_problem_at_once(unit, user_factory):
    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    change = _change(unit, owner)
    change.operational_class = "STANDARD"
    change.planned_end = change.planned_start - timedelta(hours=1)
    with pytest.raises(ValidationError) as error:
        change.clean()
    assert {"policy", "change_type", "planned_end"} == set(error.value.message_dict)

    change.operational_class = "EMERGENCY"
    with pytest.raises(ValidationError) as error:
        change.clean()
    assert {"emergency_reason", "review_due", "change_type", "planned_end"} == set(error.value.message_dict)


@pytest.mark.django_db
def test_reclassifying_a_change_in_its_form_derives_the_type_again(client, unit, user_factory):
    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    change = _change(unit, owner)
    RoleAssignment.objects.create(user=owner, role=Role.SERVICE_ARCHITECT, unit=unit)
    client.force_login(owner)
    url = reverse("management:change-edit", args=[change.pk])
    form = client.get(url).context["form"]
    assert "change_type" not in form.fields
    data = {}
    for name in form.fields:
        value = form[name].value()
        if hasattr(value, "strftime"):
            value = value.strftime("%Y-%m-%dT%H:%M")
        data[name] = "" if value is None else value
    data |= {
        "operational_class": "EMERGENCY",
        "emergency_reason": "Outage.",
        "review_due": (timezone.localdate() + timedelta(days=3)).isoformat(),
    }

    response = client.post(url, data)

    assert response.status_code == 302, response.context["form"].errors
    change.refresh_from_db()
    assert change.operational_class == "EMERGENCY" and change.change_type.code == "EMERGENCY"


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
    join_change_board(unit, decider)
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
    join_change_board(unit, decider)
    assess_change(rejected, owner, decider)
    decide_change(rejected, decider, approve=False, notes="Window clashes with payroll.")
    copy_url = f"{reverse('management:change-create')}?copy={rejected.pk}"
    assert copy_url in client.get(reverse("management:change-detail", args=[rejected.pk])).content.decode()
    assert client.get(f"{reverse('management:change-create')}?copy=not-a-uuid").status_code == 404


@pytest.mark.django_db
def test_duplicate_belongs_to_whoever_copies_so_the_original_decider_cannot_decide_it(
    client, unit, user_factory
):
    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    decider = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    rejected = _change(unit, owner, title="Rejected rotation")
    join_change_board(unit, decider)
    assess_change(rejected, owner, decider)
    decide_change(rejected, decider, approve=False, notes="Window clashes with payroll.")
    # Choosing affected items needs the topology permission real change requesters hold.
    RoleAssignment.objects.create(user=decider, role=Role.SERVICE_ARCHITECT, unit=unit)
    client.force_login(decider)

    url = f"{reverse('management:change-create')}?copy={rejected.pk}"
    form = client.get(url).context["form"]
    assert form.initial["owner"] == form.initial["requester"] == decider.pk
    assert "external_reference" not in form.initial
    data = {}
    for name in form.fields:
        value = form[name].value()
        if hasattr(value, "strftime"):
            value = value.strftime("%Y-%m-%dT%H:%M")
        data[name] = "" if value is None else value
    response = client.post(url, data)
    assert response.status_code == 302, response.context["form"].errors

    copy = ChangeAssessment.objects.exclude(pk=rejected.pk).get(title="Rejected rotation")
    assert copy.status == ChangeStatus.DRAFT
    assert copy.owner == copy.requester == decider
    with pytest.raises(ValidationError):
        assess_change(copy, owner, decider)


@pytest.mark.django_db
def test_requester_withdraws_own_draft_with_update_permission(client, unit, user_factory):
    editor = AccessRole.objects.create(code="TEST_CHANGE_EDITOR", name="Change editor")
    editor.capabilities.add(
        *Capability.objects.filter(code__in=["governance.changes.read", "governance.changes.update"])
    )
    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    requester = user_factory(role=None)
    RoleAssignment.objects.create(user=requester, role=editor, unit=unit)
    draft = _change(unit, owner, requester=requester)
    close_url = reverse("management:change-close", args=[draft.pk, "cancelled"])
    client.force_login(requester)

    assert close_url in client.get(reverse("management:change-detail", args=[draft.pk])).content.decode()
    client.post(close_url, {"notes": "No longer needed."})
    draft.refresh_from_db()
    assert draft.status == ChangeStatus.CANCELLED


@pytest.mark.django_db
def test_change_form_derives_a_blank_type_from_the_operational_class(client, unit, user_factory):
    owner = user_factory(role=Role.SERVICE_ARCHITECT, unit=unit)
    target = Application.objects.create(name="Message bus", description="Bus", unit=unit)
    start = timezone.localtime() + timedelta(days=1)
    client.force_login(owner)

    response = client.post(
        reverse("management:change-create"),
        {
            "title": "Patch the bus",
            "description": "Security patch.",
            "operational_class": "EMERGENCY",
            "emergency_reason": "Exploited vulnerability.",
            "review_due": (start + timedelta(days=3)).date().isoformat(),
            "unit": unit.pk,
            "owner": owner.pk,
            "change_type": "",
            "target_nodes": [target.topology_node.pk],
            "planned_start": start.strftime("%Y-%m-%dT%H:%M"),
            "planned_end": (start + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M"),
            "likelihood": 2,
        },
    )

    assert response.status_code == 302, response.context["form"].errors
    assert ChangeAssessment.objects.get(title="Patch the bus").change_type.code == "EMERGENCY"


@pytest.mark.django_db
def test_editing_a_change_keeps_its_deactivated_built_in_type_while_the_class_stays(
    client, unit, user_factory
):
    from governance.models import ReferenceValue

    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    change = _change(unit, owner)
    RoleAssignment.objects.create(user=owner, role=Role.SERVICE_ARCHITECT, unit=unit)
    ReferenceValue.objects.filter(kind=ReferenceValueKind.CHANGE_TYPE, code="NORMAL").update(active=False)
    client.force_login(owner)
    url = reverse("management:change-edit", args=[change.pk])
    form = client.get(url).context["form"]
    data = {}
    for name in form.fields:
        value = form[name].value()
        if hasattr(value, "strftime"):
            value = value.strftime("%Y-%m-%dT%H:%M")
        data[name] = "" if value is None else value
    data["title"] = "Rotate the message bus certificate again"

    response = client.post(url, data)

    assert response.status_code == 302, response.context["form"].errors
    change.refresh_from_db()
    assert change.title.endswith("again") and change.change_type.code == "NORMAL"


@pytest.mark.django_db
def test_a_class_without_an_active_type_is_refused_on_the_classification(client, unit, user_factory):
    from governance.models import ReferenceValue

    owner = user_factory(role=Role.SERVICE_ARCHITECT, unit=unit)
    target = Application.objects.create(name="Message bus", description="Bus", unit=unit)
    ReferenceValue.objects.filter(kind=ReferenceValueKind.CHANGE_TYPE, code="NORMAL").update(active=False)
    start = timezone.localtime() + timedelta(days=1)
    client.force_login(owner)

    response = client.post(
        reverse("management:change-create"),
        {
            "title": "Patch the bus",
            "description": "Security patch.",
            "operational_class": "NORMAL",
            "unit": unit.pk,
            "owner": owner.pk,
            "target_nodes": [target.topology_node.pk],
            "planned_start": start.strftime("%Y-%m-%dT%H:%M"),
            "planned_end": (start + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M"),
            "likelihood": 2,
        },
    )

    assert response.status_code == 200
    assert "operational_class" in response.context["form"].errors
    assert not ChangeAssessment.objects.exists()


@pytest.mark.django_db
def test_completion_and_failure_are_disabled_before_the_window(client, unit, user_factory):
    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    change = _change(unit, owner, status=ChangeStatus.APPROVED)
    client.force_login(owner)

    html = client.get(reverse("management:change-detail", args=[change.pk])).content.decode()

    assert 'id="change-window-pending"' in html
    failed = reverse("management:change-close", args=[change.pk, "failed"])
    assert re.search(
        rf'formaction="{re.escape(failed)}(?:\?[^"]*)?" disabled aria-describedby="change-window-pending"',
        html,
    )
    implemented = reverse("management:change-close", args=[change.pk, "implemented"])
    assert re.search(rf'formaction="{re.escape(implemented)}(?:\?[^"]*)?" disabled', html)


@pytest.mark.django_db
def test_execute_only_role_cancels_an_approved_change(client, unit, user_factory):
    executor_role = AccessRole.objects.create(code="TEST_CHANGE_EXECUTOR", name="Change executor")
    executor_role.capabilities.add(
        *Capability.objects.filter(code__in=["governance.changes.read", "governance.changes.execute"])
    )
    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    executor = user_factory(role=None)
    RoleAssignment.objects.create(user=executor, role=executor_role, unit=unit)
    change = _change(unit, owner, status=ChangeStatus.APPROVED)
    client.force_login(executor)

    response = client.post(
        reverse("management:change-close", args=[change.pk, "cancelled"]), {"notes": "Window withdrawn."}
    )

    assert response.status_code == 302
    change.refresh_from_db()
    assert change.status == ChangeStatus.CANCELLED
