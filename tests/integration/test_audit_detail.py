import uuid

import pytest
from django.urls import reverse

from core.models import AuditEvent, Role
from governance.models import Contract, Supplier
from governance.services.audit_presentation import action_label

pytestmark = pytest.mark.django_db


def test_action_labels_are_readable():
    assert action_label("WORKFLOW_APPROVE") == "Approved"
    assert action_label("COMPLIANCE_BASELINE_SCHEDULED") == "Scheduled"
    assert action_label("settings.user.created") == "Created"
    assert action_label("AUTH_LOGIN_FAILED") == "Sign-in failed"
    assert action_label("ACQUISITION_SUPPLY_TERMS") == "Acquisition supply terms"
    # Risk treatment referrals read as words, not codes.
    assert action_label("WORKFLOW_TREATMENT_SENT") == "Treatment sent for decision"
    assert action_label("WORKFLOW_TREATMENT_RETURNED") == "External decision recorded"
    assert (
        action_label("WORKFLOW_TREATMENT_RETURNED", {"outcome": "REJECTED"})
        == "External decision recorded · Rejected"
    )


def test_audit_detail_names_the_event_and_shows_initial_values_on_creation(client, user_factory):
    auditor = user_factory(role=Role.AUDITOR)
    event = AuditEvent.append(
        action="WORKFLOW_CREATE",
        object_type="governance.contract",
        object_id="9",
        actor=None,
        after={"object": "X"},
    )
    client.force_login(auditor)
    html = client.get(reverse("management:audit-detail", args=[event.pk])).content.decode()
    assert '<h1 id="audit-event-heading">Created · Contract</h1>' in html
    assert "Initial value" in html
    assert ">changed<" not in html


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

    # The auditor opens the audited record from the event and reads the records being audited.
    assert response.context["record_url"] == reverse("management:contract-detail", args=[contract.pk])
    contract_page = client.get(reverse("management:contract-detail", args=[contract.pk]))
    assert contract_page.status_code == 200
    assert f"?object={contract.pk}&amp;type=governance.contract" in contract_page.content.decode()
    assert client.get(reverse("management:decision-list")).status_code == 200


def test_audit_detail_requires_audit_access(client, user_factory):
    viewer = user_factory(role=Role.VIEWER)
    event = AuditEvent.append(action="CREATE", object_type="core.user", object_id="1", actor=None)
    client.force_login(viewer)
    response = client.get(reverse("management:audit-detail", args=[event.pk]))
    assert response.status_code == 403
    # The refusal keeps the management layout and says whom to ask.
    assert "management/forbidden.html" in [template.name for template in response.templates]
    assert response.context["management_sidebar"]
    assert "contact your unit administrator" in response.content.decode()


def test_audit_history_filters_by_object_type_and_keeps_filter(client, user_factory):
    auditor = user_factory(role=Role.AUDITOR)
    AuditEvent.append(action="CREATE", object_type="governance.contract", object_id="7", actor=None)
    AuditEvent.append(action="CREATE", object_type="governance.supplier", object_id="7", actor=None)
    client.force_login(auditor)
    response = client.get(reverse("management:audit-list"), {"object": "7", "type": "governance.contract"})
    assert [event.object_type for event in response.context["page"]] == ["governance.contract"]
    html = response.content.decode()
    assert '<input type="hidden" name="object" value="7">' in html
    assert '<input type="hidden" name="type" value="governance.contract">' in html
    assert len(client.get(reverse("management:audit-list"), {"object": "7"}).context["page"]) == 2


def test_audit_detail_renders_nested_metadata_as_json(client, user_factory):
    auditor = user_factory(role=Role.AUDITOR)
    event = AuditEvent.append(
        action="CREATE", object_type="core.user", object_id="1", actor=None, metadata={"items": {"a": 1}}
    )
    client.force_login(auditor)
    response = client.get(reverse("management:audit-detail", args=[event.pk]))
    assert response.context["metadata"] == [("items", '{"a": 1}')]


def test_audit_search_by_record_id_includes_records_that_reference_it(client, user_factory):
    auditor = user_factory(role=Role.AUDITOR)
    task_id = "0c6375f4-39ab-486c-80c7-783d0613c0e6"
    AuditEvent.append(action="CREATE", object_type="work.task", object_id=task_id, actor=None)
    AuditEvent.append(
        action="CREATE", object_type="work.taskcomment", object_id="c1", actor=None, after={"task": task_id}
    )
    AuditEvent.append(
        action="DELETE",
        object_type="work.taskattachment",
        object_id="a1",
        actor=None,
        before={"task": task_id},
    )
    AuditEvent.append(
        action="CREATE", object_type="work.taskcomment", object_id="c2", actor=None, after={"task": "other"}
    )
    client.force_login(auditor)

    by_id = client.get(reverse("management:audit-list"), {"q": task_id}).context["page"]
    assert sorted(event.object_type for event in by_id) == [
        "work.task",
        "work.taskattachment",
        "work.taskcomment",
    ]
    dashless = client.get(reverse("management:audit-list"), {"q": task_id.replace("-", "")}).context["page"]
    assert len(list(dashless)) == 3
    request_id = uuid.uuid4()
    AuditEvent.append(
        action="UPDATE", object_type="work.task", object_id="t9", actor=None, request_id=request_id
    )
    AuditEvent.append(
        action="UPDATE",
        object_type="work.taskcomment",
        object_id="c9",
        actor=None,
        after={"r": str(request_id)},
    )
    by_request = client.get(reverse("management:audit-list"), {"q": request_id.hex}).context["page"]
    assert [event.object_id for event in by_request] == ["t9"]
    # Free text keeps matching the event columns only.
    assert not list(client.get(reverse("management:audit-list"), {"q": "other"}).context["page"])


def test_audit_values_read_like_the_record_and_the_list_names_the_record(client, unit, user_factory):
    auditor = user_factory(role=Role.AUDITOR)
    owner = user_factory(role=None)
    type(owner).objects.filter(pk=owner.pk).update(first_name="Ana", last_name="Lima")
    contract = Contract.objects.create(
        number="6", year=2026, object="Hosting", supplier=Supplier.objects.create(legal_name="S"), unit=unit
    )
    event = AuditEvent.append(
        action="UPDATE",
        object_type="work.task",
        object_id=str(uuid.uuid4()),
        actor=None,
        before={"assignee_id": None, "status": "TODO", "closed_at": None},
        after={"assignee_id": owner.pk, "status": "DONE", "closed_at": "2026-03-04T15:06:07.123456+00:00"},
    )
    AuditEvent.append(
        action="UPDATE", object_type="governance.contract", object_id=str(contract.pk), actor=None
    )
    client.force_login(auditor)
    rows = {
        row["field"]: row["after"]
        for row in client.get(reverse("management:audit-detail", args=[event.pk])).context["changes"]
    }
    assert rows["Assignee"] == f"Ana Lima ({owner.username})"
    assert rows["Status"] == "Completed"
    assert "2026" in rows["Closing date"] and ".123456" not in rows["Closing date"]
    page = client.get(reverse("management:audit-list"), {"object": str(contract.pk)}).content.decode()
    assert f"{contract}</a>" in page


def test_return_and_link_events_have_readable_labels():
    assert action_label("WORKFLOW_RETURN") == "Returned"
    assert action_label("M2M_ADD") == "Link added"


def test_audit_history_of_several_records_ignores_the_type(client, user_factory):
    auditor = user_factory(role=Role.AUDITOR)
    for object_type, object_id in [
        ("compliance.compliancefinding", "7"),
        ("compliance.findingresponse", "8"),
    ]:
        AuditEvent.append(action="UPDATE", object_type=object_type, object_id=object_id, actor=None)
    AuditEvent.append(action="UPDATE", object_type="governance.contract", object_id="9", actor=None)
    client.force_login(auditor)
    response = client.get(
        reverse("management:audit-list"), {"object": ["7", "8"], "type": "compliance.compliancefinding"}
    )
    assert sorted(event.object_id for event in response.context["page"]) == ["7", "8"]
    html = response.content.decode()
    assert '<input type="hidden" name="object" value="8">' in html
    assert '<input type="hidden" name="type"' not in html


def test_audit_trail_finds_grc_records_by_code_or_title_and_reads_as_cards(client, unit, user_factory):
    from tests.support.risk_governance import create_risk

    auditor = user_factory(role=Role.AUDITOR)
    risk = create_risk(unit, user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit), code="GRC9-R01")
    other = create_risk(unit, risk.owner, code="R-OTHER", title="Unrelated")
    for record in (risk, other):
        AuditEvent.append(
            action="UPDATE", object_type="governance.governancerisk", object_id=str(record.pk), actor=None
        )
    client.force_login(auditor)

    for query in ("grc9-r01", "unavailability"):
        response = client.get(reverse("management:audit-list"), {"q": query})
        assert {event.object_id for event in response.context["page"]} == {str(risk.pk)}
    html = response.content.decode()
    assert "operational-table operational-table--wide" in html
    assert 'data-label="Actor"' in html and 'data-label="Action"' in html


def test_link_controls_audit_action_is_translated():
    from django.utils.translation import override

    with override("pt-br"):
        assert action_label("WORKFLOW_LINK_CONTROLS") == "Controles vinculados"
    assert action_label("WORKFLOW_LINK_CONTROLS") == "Controls linked"


def test_process_engine_audit_actions_are_told_apart_in_words():
    from django.utils.translation import override

    labels = {
        "WORKFLOW_BPMS_INCIDENT_RETRIED": ("Incident retried", "Nova tentativa do incidente"),
        "WORKFLOW_BPMS_INCIDENT_RESOLVED": ("Incident resolved", "Incidente resolvido"),
        "WORKFLOW_BPMS_MESSAGE_ACCEPTED": ("Message accepted", "Mensagem aceita"),
        "WORKFLOW_BPMS_VARIABLE_CORRECTED": ("Variable corrected", "Variável corrigida"),
        "WORKFLOW_BPMS_CONNECTOR_SECRET_CHANGED": (
            "Connector secret changed",
            "Segredo do conector alterado",
        ),
    }
    for action, (english, portuguese) in labels.items():
        assert action_label(action) == english
        with override("pt-br"):
            assert action_label(action) == portuguese


def test_audit_summary_resolves_the_record_name_for_several_ids(client, unit, user_factory):
    auditor = user_factory(role=Role.AUDITOR)
    supplier = Supplier.objects.create(legal_name="Summary Supplier")
    client.force_login(auditor)
    response = client.get(
        reverse("management:audit-list"),
        {"object": [str(supplier.pk), str(uuid.uuid4())], "type": "governance.supplier"},
    )
    html = response.content.decode()
    assert "Summary Supplier" in html and f"{supplier.pk} +1" not in html and "+1" in html


def test_records_without_a_name_of_their_own_are_named_after_their_record(unit, user_factory):
    from types import SimpleNamespace

    from governance.services.audit_presentation import object_names
    from tests.support.work import grant_work_management
    from work.models import TaskFollower
    from work.services import add_comment, create_task

    owner = user_factory(role=None)
    grant_work_management(owner, unit=unit)
    task = create_task(actor=owner, title="Quarterly review", unit=unit, assignee=owner)
    comment = add_comment(actor=owner, task=task, body="Looks fine")
    follower = TaskFollower.objects.get(task=task, user=owner)
    names = object_names(
        [
            SimpleNamespace(object_type="work.taskcomment", object_id=str(comment.pk)),
            SimpleNamespace(object_type="work.taskfollower", object_id=str(follower.pk)),
        ]
    )
    assert names[("work.taskcomment", str(comment.pk))].endswith("· Quarterly review")
    assert names[("work.taskfollower", str(follower.pk))].endswith("· Quarterly review")
    assert "object (" not in " ".join(names.values())
