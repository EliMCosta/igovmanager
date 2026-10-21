"""Operation pages, notifications and search read through the API as the person reads the pages, so MCP does too."""

import json

import pytest
from django.test import Client
from django.urls import reverse

from core.models import BackgroundJob, JobStatus, Notification, Role
from governance.models import ExportFormat, ExportRequest, InstitutionalPage, Supplier
from governance.services.exports import generate_export
from tests.support.access_tokens import mcp_key, rpc
from tests.support.jobs import grant_job_operation

pytestmark = pytest.mark.django_db


def call(client, raw, name, **arguments):
    result = rpc(client, raw, "tools/call", {"name": name, "arguments": arguments}).json()["result"]
    status, _, body = result["content"][0]["text"].partition("\n")
    return status, json.loads(body) if body.startswith(("{", "[")) else body


def page_context(user, name, query=None, *args):
    browser = Client()
    browser.force_login(user)
    response = browser.get(reverse(f"management:{name}", args=args), query or {})
    assert response.status_code == 200
    return response


def ids(rows):
    return [str(row["id"]) for row in rows]


def test_queue_reads_like_its_pages(client, user_factory):
    dead = BackgroundJob.objects.create(
        job_type="example.dead", status=JobStatus.DEAD, last_error="Authorization: Bearer secret-error"
    )
    BackgroundJob.objects.create(job_type="example.done", status=JobStatus.SUCCEEDED)
    auditor = user_factory(role=Role.AUDITOR)
    _key, raw = mcp_key(auditor)

    shown = page_context(auditor, "job-list", {"status": "DEAD"}).context["page"]
    status, listed = call(client, raw, "get", path="operation/queue", query={"status": "DEAD"})
    assert status == "HTTP 200" and ids(listed["results"]) == [str(job.pk) for job in shown] == [str(dead.pk)]
    assert listed["results"][0]["error"] == "Authorization: Bearer [protected]"
    status, job = call(client, raw, "get", path=f"operation/queue/{dead.pk}")
    assert status == "HTTP 200" and (job["status_label"], job["can_retry"]) == ("Failed", False)

    _key, reader = mcp_key(user_factory(role=Role.VIEWER))
    assert call(client, reader, "get", path="operation/queue")[0] == "HTTP 403"
    assert call(client, reader, "get", path=f"operation/queue/{dead.pk}")[0] == "HTTP 403"

    # Retry is the job page's action: the retry grant and a stated reason, as on the page.
    _key, auditor_writes = mcp_key(auditor, allow_write=True)
    path = f"operation/queue/{dead.pk}/retry"
    assert (
        call(client, auditor_writes, "write", method="POST", path=path, data={"reason": "x"})[0] == "HTTP 403"
    )
    operator = user_factory(role=Role.ADMIN)
    grant_job_operation(operator)
    _key, writes = mcp_key(operator, allow_write=True)
    assert call(client, writes, "write", method="POST", path=path, data={"reason": ""})[0] == "HTTP 400"
    status, retried = call(
        client, writes, "write", method="POST", path=path, data={"reason": "Fixed upstream"}
    )
    assert status == "HTTP 200" and retried["status"] != JobStatus.DEAD


def test_exports_read_like_their_pages(client, user_factory):
    owner = user_factory(role=Role.CONTRACT_MANAGER)
    mine = generate_export(ExportRequest.objects.create(requested_by=owner, format=ExportFormat.CSV))
    theirs = generate_export(
        ExportRequest.objects.create(
            requested_by=user_factory(role=Role.CONTRACT_MANAGER), format=ExportFormat.CSV
        )
    )
    _key, raw = mcp_key(owner)

    shown = page_context(owner, "export-list").context["page"]
    status, listed = call(client, raw, "get", path="operation/exports")
    assert status == "HTTP 200" and ids(listed["results"]) == [str(item.pk) for item in shown] == [
        str(mine.pk)
    ]
    status, export = call(client, raw, "get", path=f"operation/exports/{mine.pk}")
    assert status == "HTTP 200" and export["status_label"] == "Ready"
    assert export["download_url"] == reverse("export-download", args=[mine.pk])
    path = export["download_url"].removeprefix("/api/v1/")
    download = rpc(client, raw, "tools/call", {"name": "get", "arguments": {"path": path}}).json()["result"]
    mine.refresh_from_db()
    assert (
        not download["isError"] and download["content"][1]["resource"]["text"] == bytes(mine.content).decode()
    )
    assert mine.downloaded_at is not None
    assert call(client, raw, "get", path=f"operation/exports/{theirs.pk}")[0] == "HTTP 403"

    _key, reader = mcp_key(user_factory(role=Role.VIEWER))
    assert call(client, reader, "get", path="operation/exports")[0] == "HTTP 403"


def test_notifications_read_like_their_page_and_mark_read(client, user_factory):
    person, other = user_factory(), user_factory()
    first = Notification.objects.create(recipient=person, dedup_key="api-1", title="First", message="One")
    Notification.objects.create(recipient=person, dedup_key="api-2", title="Second", message="Two")
    foreign = Notification.objects.create(recipient=other, dedup_key="api-3", title="Other", message="Three")
    _key, raw = mcp_key(person, allow_write=True)

    shown = page_context(person, "notification-list", {"read": "unread"}).context["page"]
    status, listed = call(client, raw, "get", path="notifications", query={"read": "unread"})
    assert status == "HTTP 200" and ids(listed["results"]) == [str(item.pk) for item in shown]
    assert len(listed["results"]) == 2 and str(foreign.pk) not in ids(listed["results"])

    status, read = call(client, raw, "write", method="POST", path=f"notifications/{first.pk}/read")
    assert status == "HTTP 200" and read["read_at"]
    assert call(client, raw, "write", method="POST", path=f"notifications/{foreign.pk}/read")[0] == "HTTP 404"
    status, body = call(client, raw, "write", method="POST", path="notifications/read-all")
    assert status == "HTTP 200" and body == {"marked_read": 1}
    foreign.refresh_from_db()
    assert foreign.read_at is None


def test_organizational_pages_read_like_their_pages(client, user_factory):
    about = InstitutionalPage.objects.create(title="About us", slug="about-us", body="Who we are")
    InstitutionalPage.objects.create(title="Archive", slug="archive", body="Old", active=False)
    publisher = user_factory(role=Role.PUBLISHER)
    _key, raw = mcp_key(publisher)

    shown = page_context(publisher, "page-list", {"active": "yes"}).context["page"]
    status, listed = call(client, raw, "get", path="operation/pages", query={"active": "yes"})
    assert status == "HTTP 200" and ids(listed["results"]) == [str(item.pk) for item in shown] == [
        str(about.pk)
    ]
    # The detail is the page's form, which only page managers open.
    assert call(client, raw, "get", path=f"operation/pages/{about.pk}")[0] == "HTTP 403"
    editor = user_factory(role=Role.EDITOR)
    page_context(editor, "page-edit", None, about.pk)
    _key, editor_key = mcp_key(editor)
    status, detail = call(client, editor_key, "get", path=f"operation/pages/{about.pk}")
    assert status == "HTTP 200" and detail["body"] == "Who we are"

    outsider = user_factory(role=Role.PROJECT_MANAGER)
    browser = Client()
    browser.force_login(outsider)
    assert browser.get(reverse("management:page-list")).status_code == 403
    _key, reader = mcp_key(outsider)
    assert call(client, reader, "get", path="operation/pages")[0] == "HTTP 403"


def test_search_answers_like_the_page(client, user_factory):
    Supplier.objects.create(legal_name="Quokka Supplies")
    for role, expected in ((Role.CONTRACT_MANAGER, 1), (Role.PROJECT_MANAGER, 0)):
        person = user_factory(role=role)
        shown = page_context(person, "global-search", {"q": "Quokka"}).json()
        _key, raw = mcp_key(person)
        status, found = call(client, raw, "get", path="search", query={"q": "Quokka"})
        assert status == "HTTP 200" and found == shown and len(found["results"]) == expected
