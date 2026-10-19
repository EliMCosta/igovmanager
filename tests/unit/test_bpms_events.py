import json
import re

import pytest
from django.apps import apps
from django.contrib.auth import get_user_model
from django.db import models

from core.models import OrganizationUnit
from governance.bpms_models import ProcessInstance
from governance.services.bpms_events import (
    CATALOG,
    OFFSETS,
    choices,
    describe,
    holds,
    payload,
    project_bound,
    raised,
    record,
    triggers,
)
from governance.services.bpms_expr import check
from integrations.operational_models import OperationalRecord


@pytest.mark.parametrize("object_type", sorted(CATALOG))
def test_the_catalog_names_real_fields(object_type):
    source, meta = CATALOG[object_type], apps.get_model(object_type)._meta
    fields = {name: meta.get_field(name) for name in source.fields}  # each one exists
    person = [source.person] if source.person else []
    assert {*source.states, *source.dates, *person, *source.ended, "unit"} <= set(fields)
    assert fields["unit"].related_model is OrganizationUnit
    for name in source.states:
        assert fields[name].choices, name
    for name in source.dates:  # a DateTimeField is a DateField too
        assert isinstance(fields[name], models.DateField), name
    if source.person:
        assert fields[source.person].related_model is get_user_model()
    for name, values in source.ended.items():
        assert set(values) <= {value for value, _label in fields[name].flatchoices}, name
    # The modeler's example condition is one that compiles, on a field of the type (a state value it has).
    check(source.example)
    name, value = re.fullmatch(r'record\.(\w+) [=<>]=? "?(\w+)"?', source.example).groups()
    assert name in fields and (not fields[name].choices or value in dict(fields[name].flatchoices)), name


def test_a_write_raises_its_creation_its_person_and_its_new_states():
    new = {"title": "Request", "status": "TODO", "priority": "NORMAL", "assignee": None}
    assert raised("work.task", {}, new, created=True) == {
        "created",
        "state:status:TODO",
        "state:priority:NORMAL",
    }
    assert raised("work.task", new, {**new, "title": "Renamed"}, created=False) == set()
    claimed = {**new, "assignee": 7}
    assert raised("work.task", new, claimed, created=False) == {"received"}  # assignment or claim
    assert raised("work.task", claimed, {**claimed, "assignee": 8}, created=False) == {"received"}
    assert raised("work.task", claimed, new, created=False) == set()  # back to the pool
    assert raised("work.task", claimed, {**claimed, "status": "DONE"}, created=False) == {"state:status:DONE"}
    assert "received" in raised("work.task", {}, claimed, created=True)
    assert raised("core.organizationunit", {}, {"code": "IT"}, created=True) == set()
    assert raised("work.task", new, {}, created=False) == set()  # a delete: nothing after


def test_a_project_delivery_or_milestone_done_is_a_project_event():
    package = {"structure_type": "PACKAGE", "status": "IN_PROGRESS", "project": "p1"}
    done = {**package, "status": "DONE"}
    assert raised("work.task", package, done, created=False) == {"state:status:DONE", "delivered"}
    assert "delivered" not in raised(
        "work.task", {**package, "project": None}, {**done, "project": None}, created=False
    )
    milestone = {"structure_type": "MILESTONE", "status": "TODO", "project": "p1"}
    assert "milestone" in raised("work.task", milestone, {**milestone, "status": "DONE"}, created=False)
    assert holds("work.task", "delivered", done) and not holds("work.task", "delivered", package)
    assert {"delivered", "milestone"} <= triggers("work.task", start=True)
    assert not {"delivered", "milestone"} & triggers("work.task", start=False)
    assert describe("work.task", "delivered") == "Project · delivery completed"
    assert project_bound("work.task", "milestone") and project_bound("work.project", "state:status:PAUSED")
    assert not project_bound("work.task", "state:status:DONE") and not project_bound("core.user", "created")


def test_a_record_keeps_its_whitelisted_fields_with_amounts_as_numbers():
    values = {"number": "7", "current_value": "1500.0000", "notes": "Call Ana", "final_objectives": "Met"}
    whole = record("governance.contract", values)
    assert set(whole) == set(CATALOG["governance.contract"].fields)
    assert whole["current_value"] == 1500 and isinstance(whole["current_value"], int)
    assert record("governance.contract", {**values, "current_value": "1500.5000"})["current_value"] == 1500.5
    assert record("governance.contract", {"current_value": None})["current_value"] is None
    assert whole["number"] == "7" and whole["object"] is None


def test_a_glpi_ticket_is_labelled_by_its_reference_never_by_its_free_text():
    ticket = OperationalRecord(
        external_type="Ticket",
        external_id="4512",
        kind="INCIDENT",
        status="New",
        title="Ana Souza's laptop does not start",
        source_responsible="Ana Souza",
    )
    data = payload("integrations.operationalrecord", ticket)
    assert (data["label"], data["kind"], data["external_id"]) == ("Ticket 4512", "INCIDENT", "4512")
    assert "Ana" not in json.dumps(data)


def test_the_events_of_a_type_and_their_words():
    starts = triggers("governance.contract", start=True)
    assert {
        "created",
        "state:renewal_decision:RENEW",
        "state:phase:CLOSED",
        "date:current_end_date:-90",
    } <= starts
    assert not {"received", "state:status:EXPIRED", "date:current_end_date:-5"} & starts
    waits = triggers("work.task", start=False)
    assert {"received", "state:status:DONE", "state:priority:HIGH"} <= waits
    assert not {"created", "date:due_date:-7"} & waits
    assert {f"date:deadline:{days}" for days in OFFSETS} <= triggers("work.task", start=True)
    assert triggers("core.user", start=True) == set()
    assert describe("governance.contract", "state:renewal_decision:RENEW") == (
        "Contract · Renewal decision becomes · Renew"
    )
    assert describe("work.task", "received") == "Task · received"
    assert describe("work.task", "created") == "Task · created"
    # Mid-sentence a field's label reads in lower case; it keeps its capital where a part starts.
    assert describe("governance.contract", "date:current_end_date:-90") == (
        "Contract · 90 days before current end date"
    )
    assert describe("work.task", "date:due_date:1") == "Task · 1 day after due date"
    assert describe("work.task", "date:deadline:0") == "Task · Deadline is today"
    assert describe("integrations.operationalrecord", "state:kind:INCIDENT") == (
        "GLPI ticket · Kind becomes · Incident"
    )
    assert describe("work.task", "state:status:GONE") == "state:status:GONE"  # not, or no longer, an event


def test_a_date_label_mid_sentence_reads_in_lower_case_in_each_language_but_an_acronym_as_written(
    monkeypatch,
):
    from django.utils import translation

    from governance.services import bpms_events

    with translation.override("pt-br"):
        assert describe("governance.contract", "date:current_end_date:-90") == (
            "Contrato · 90 dias antes de data de término atual"
        )
    found = bpms_events.moments("work.task")
    monkeypatch.setattr(
        bpms_events, "moments", lambda object_type: {**found, "dates": {"due_date": "SLA date"}}
    )
    assert describe("work.task", "date:due_date:-1") == "Task · 1 day before SLA date"


def test_the_modeler_choices():
    data = json.loads(json.dumps(choices()))
    assert data["offsets"] == list(OFFSETS)
    assert list(data["types"]) == list(CATALOG)
    task = data["types"]["work.task"]
    assert (task["label"], task["moments"]) == ("Task", ["created", "received", "delivered", "milestone"])
    assert task["states"]["status"]["label"] == "Status"
    assert ["DONE", "Completed"] in task["states"]["status"]["values"]
    assert task["dates"] == {"due_date": "Due date", "deadline": "Deadline"}
    assert data["types"]["governance.contract"]["moments"] == ["created"]
    # Each type's own example of a condition, never another type's fields.
    assert task["example"] == 'record.priority == "HIGH"'
    assert data["types"]["governance.contract"]["example"] == "record.current_value > 100000"


def test_whether_a_record_already_holds_an_event():
    assert holds("work.task", "received", {"assignee": 3})
    assert not holds("work.task", "received", {"assignee": None})
    assert holds("work.task", "state:status:DONE", {"status": "DONE"})
    assert not holds("work.task", "state:status:DONE", {"status": "TODO"})


def test_an_instance_is_titled_by_its_record_else_its_business_key():
    assert ProcessInstance(variables={"record": {"label": "Hosting"}}, business_key="7").title == "Hosting"
    assert ProcessInstance(variables={}, business_key="7").title == "7"
