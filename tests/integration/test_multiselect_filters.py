from datetime import timedelta
from urllib.parse import parse_qs, urlsplit

import pytest
from django.http import QueryDict
from django.urls import reverse
from django.utils import timezone

from core.list_filters import (
    filter_options,
    filter_snapshot,
    filter_values,
    query_params,
    status_tabs_context,
)
from governance.services.export_registry import _task_records
from tests.support.project_workspace import project_setup as project_setup
from tests.support.project_workspace import task_for
from work.models import Task

pytestmark = pytest.mark.django_db


def dated_task(actor, project, title, *, due_date, **kwargs):
    task = task_for(actor, project, title, **kwargs)
    Task.objects.filter(pk=task.pk).update(start_date=due_date - timedelta(days=7), due_date=due_date)
    return task


@pytest.mark.parametrize(
    "params,expected",
    [
        ({"priority": "HIGH"}, ["HIGH"]),
        ({"priority": ["HIGH", "", "URGENT", "HIGH", "invalid"]}, ["HIGH", "URGENT"]),
        ({}, []),
        ({"priority": ""}, []),
    ],
)
def test_normalize_scalar_and_array_snapshots(params, expected):
    assert filter_values(params, "priority", allowed=("HIGH", "URGENT")) == expected
    assert filter_values(query_params(params), "priority", allowed=("HIGH", "URGENT")) == expected


def test_status_tabs_preserve_alternatives_and_reset_the_shortcut():
    params = QueryDict("status=ACTIVE&status=PLANNED&priority=HIGH&priority=URGENT&page=3")
    context = status_tabs_context(
        params,
        parameter="status",
        choices=[("ACTIVE", "Active"), ("PLANNED", "Planned")],
        clear_url="/projects/",
    )
    assert context["status_filter_values"] == ["ACTIVE", "PLANNED"]
    assert not any(tab["active"] for tab in context["status_filter_tabs"])
    for tab in context["status_filter_tabs"]:
        query = parse_qs(urlsplit(tab["url"]).query, keep_blank_values=True)
        assert query["status"] == [tab["value"]]
        assert query["priority"] == ["HIGH", "URGENT"]
        assert "page" not in query
    assert context["status_filter_clear_url"] == "/projects/?status=ACTIVE"


def test_task_priority_or_and_deadline_and_export_parity(project_setup, client):  # noqa: F811
    actor, project = project_setup
    today = timezone.localdate()
    high = dated_task(actor, project, "High overdue", priority="HIGH", due_date=today - timedelta(days=1))
    urgent = dated_task(
        actor, project, "Urgent overdue", priority="URGENT", due_date=today - timedelta(days=2)
    )
    dated_task(actor, project, "Normal overdue", priority="NORMAL", due_date=today - timedelta(days=1))
    dated_task(actor, project, "Urgent later", priority="URGENT", due_date=today + timedelta(days=2))
    client.force_login(actor)
    params = {"tab": "managed", "priority": ["", "HIGH", "URGENT", "HIGH"], "due": "overdue"}
    response = client.get(reverse("management:task-list"), params)
    assert response.status_code == 200
    assert {task.pk for task in response.context["page"]} == {high.pk, urgent.pk}
    html = response.content.decode()
    assert 'name="priority" multiple data-filter-multiple' in html
    assert '<option value="HIGH" selected>' in html
    assert '<option value="URGENT" selected>' in html
    assert "Apply filters" in html
    snapshot = filter_snapshot(query_params(params), params)
    assert snapshot["priority"] == ["HIGH", "URGENT"]
    exported = _task_records(actor, {"filters": snapshot})
    assert set(exported.values_list("pk", flat=True)) == {high.pk, urgent.pk}


def test_overlapping_date_choices_return_unique_tasks(project_setup, client):  # noqa: F811
    actor, project = project_setup
    today = timezone.localdate()
    old = dated_task(actor, project, "Overdue", due_date=today - timedelta(days=1))
    soon = dated_task(actor, project, "Soon", due_date=today + timedelta(days=1))
    dated_task(actor, project, "Later", due_date=today + timedelta(days=30))
    client.force_login(actor)
    response = client.get(reverse("management:task-list"), {"tab": "managed", "due": ["overdue", "soon"]})
    tasks = list(response.context["page"])
    assert {task.pk for task in tasks} == {old.pk, soon.pk}
    assert len(tasks) == 2


def test_alternatives_keep_the_authorized_input_and_drop_invalid_values(project_setup):  # noqa: F811
    actor, project = project_setup
    high = task_for(actor, project, "High", priority="HIGH")
    urgent = task_for(actor, project, "Urgent", priority="URGENT")
    source = Task.objects.filter(pk=high.pk)
    result = filter_options(
        source,
        {"priority": ["HIGH", "URGENT", "invalid"]},
        "priority",
        "",
        lambda rows, value: rows.filter(priority=value) if value else rows,
        allowed=("HIGH", "URGENT"),
    )
    assert list(result) == [high]
    assert urgent not in result


def test_in_memory_choices_preserve_order_and_identity():
    first, second, third = {"value": "a"}, {"value": "b"}, {"value": "c"}
    result = filter_options(
        [first, second, third],
        {"kind": ["b", "a", "b"]},
        "kind",
        "",
        lambda rows, value: [row for row in rows if row["value"] == value],
    )
    assert result == [first, second]


def test_one_chip_removal_preserves_other_alternatives_and_context():
    from django.template import Context, Template
    from django.test import RequestFactory

    request = RequestFactory().get("/tasks/?priority=HIGH&priority=URGENT&scope_unit=all&sort=title&page=3")
    rendered = Template('{% load igovmanager %}{% querystring_without_value "priority" "HIGH" %}').render(
        Context({"request": request})
    )
    query = parse_qs(urlsplit(rendered.replace("&amp;", "&")).query)
    assert query == {"priority": ["URGENT"], "scope_unit": ["all"], "sort": ["title"]}


def test_lifecycle_alternatives_and_explicit_all(client, unit, user_factory):
    from core.models import Role
    from governance.models import Service

    actor = user_factory(role=Role.SERVICE_ARCHITECT, unit=unit)
    first = Service.objects.create(
        name="Active service", lifecycle="ACTIVE", unit=unit, service_type="BUSINESS"
    )
    second = Service.objects.create(
        name="Planned service", lifecycle="PLANNED", unit=unit, service_type="BUSINESS"
    )
    third = Service.objects.create(
        name="Retired service", lifecycle="RETIRED", unit=unit, service_type="BUSINESS"
    )
    client.force_login(actor)
    url = reverse("management:service-list")
    response = client.get(url, {"lifecycle": ["", "ACTIVE", "PLANNED"]})
    assert {item.pk for item in response.context["page"]} == {first.pk, second.pk}
    assert not any(tab["active"] for tab in response.context["status_filter_tabs"])
    assert b"Active, Planned" in response.content
    assert {item.pk for item in client.get(url, {"lifecycle": ""}).context["page"]} == {
        first.pk,
        second.pk,
        third.pk,
    }
    assert {item.pk for item in client.get(url).context["page"]} == {first.pk}


def test_contract_overlapping_horizons_and_statuses(unit, user_factory):
    from governance.models import Contract, Supplier
    from governance.services.contracts import filter_contracts

    actor = user_factory(superuser=True)
    supplier = Supplier.objects.create(legal_name="Multiple contracts supplier")
    first = Contract.objects.create(
        number="M1",
        year=2026,
        supplier=supplier,
        unit=unit,
        current_end_date=timezone.localdate() + timedelta(days=30),
    )
    second = Contract.objects.create(
        number="M2",
        year=2026,
        supplier=supplier,
        unit=unit,
        current_end_date=timezone.localdate() + timedelta(days=120),
    )
    Contract.objects.create(
        number="M3",
        year=2026,
        supplier=supplier,
        unit=unit,
        current_end_date=timezone.localdate() + timedelta(days=400),
    )
    records, _ = filter_contracts(Contract.objects.all(), actor, {"status": "", "horizon": ["90", "180"]})
    assert set(records.values_list("pk", flat=True)) == {first.pk, second.pk}
    assert records.count() == 2


def test_export_form_preserves_the_task_inbox_and_implicit_open_default(project_setup, client, user_factory):  # noqa: F811
    from html.parser import HTMLParser

    from governance.templatetags.analysis_scope import export_filter_fields

    actor, project = project_setup
    mine = task_for(actor, project, "My open assignment")
    closed = task_for(actor, project, "My closed assignment")
    other = task_for(actor, project, "Another assignment")
    Task.objects.filter(pk=closed.pk).update(status="DONE", closed_at=timezone.now())
    Task.objects.filter(pk=other.pk).update(assignee=user_factory(role=None))
    client.force_login(actor)
    response = client.get(reverse("management:task-list"))
    fields = QueryDict(mutable=True)

    class Fields(HTMLParser):
        def handle_starttag(self, tag, attrs):
            attrs = dict(attrs)
            if tag == "input":
                fields.appendlist(attrs["name"], attrs["value"])

    Fields().feed(
        str(
            export_filter_fields(
                {"request": response.wsgi_request, "board_view": False, "selected_tab": "mine"}
            )
        )
    )
    assert fields["tab"] == "mine"
    assert fields["view"] == "list"
    assert set(
        _task_records(actor, {"filters": filter_snapshot(fields, fields)}).values_list("pk", flat=True)
    ) == {mine.pk}


def test_export_job_persists_and_applies_repeated_priorities(project_setup):  # noqa: F811
    from governance.services.exports import generate_export, request_export

    actor, project = project_setup
    task_for(actor, project, "Export high", priority="HIGH")
    task_for(actor, project, "Export urgent", priority="URGENT")
    task_for(actor, project, "Exclude normal", priority="NORMAL")
    export, _job = request_export(
        actor=actor, format="CSV", resource="TASKS", filters=QueryDict("priority=HIGH&priority=URGENT")
    )
    assert export.parameters["filters"]["priority"] == ["HIGH", "URGENT"]
    contents = bytes(generate_export(export).content).decode("utf-8-sig")
    assert "Export high" in contents and "Export urgent" in contents
    assert "Exclude normal" not in contents


def test_legacy_filter_codes_are_canonicalized_without_losing_alternatives():
    from compliance.views import _canonical_filter_params

    params = QueryDict("state=OLD&state=NEW&priority=HIGH&priority=URGENT")
    normalized = _canonical_filter_params(params, "state", {"OLD": "CURRENT"})
    assert normalized.getlist("state") == ["CURRENT", "NEW"]
    assert normalized.getlist("priority") == ["HIGH", "URGENT"]
    assert params.getlist("state") == ["OLD", "NEW"]
