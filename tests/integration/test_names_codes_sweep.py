"""People by name, codes in words and messages that name the action (XCUT-13)."""

import re
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.core.exceptions import ValidationError
from django.urls import reverse
from django.utils import timezone, translation
from django.utils.translation import gettext

from core.models import Notification, Role
from governance.models import Publication
from governance.release_models import Release, ReleaseStage
from governance.service_management_models import ServiceImprovement
from governance.services import releases as release_services
from governance.services import service_management as services
from governance.services.publication import approve, prepare_draft, submit_for_review
from integrations.release_transport import resolve_execution
from tests.support import releases as release_fixtures

release_actor = release_fixtures.release_actor
release_reviewer = release_fixtures.release_reviewer
_unplanned_release_setup = release_fixtures.release_setup


@pytest.fixture
def release_setup(_unplanned_release_setup):
    from tests.support.planning_helpers import plan_source_execution

    plan_source_execution(_unplanned_release_setup["release"])
    return _unplanned_release_setup


pytestmark = pytest.mark.django_db

SCOPE_CHANGED = "The work scope changed. Review and confirm its link to the plan action before starting."


def named(user, first, last):
    user.first_name, user.last_name = first, last
    user.save()
    return user


def manual_executor(s):
    s["executor"].manual, s["executor"].endpoint, s["executor"].secret = True, "", ""
    s["executor"].save()


@pytest.mark.locale("en")
def test_release_stage_and_version_records_name_people(client, release_setup):
    s = release_setup
    owner = named(s["actor"], "Diego", "Architect")
    approver = named(s["reviewer"], "Bruno", "Governance")
    release, stage = s["release"], s["stage"]
    Release.objects.filter(pk=release.pk).update(approved_by=approver)
    ReleaseStage.objects.filter(pk=stage.pk).update(
        acceptance_owner=approver, accepted_by=approver, accepted_at=timezone.now()
    )
    release_services.event(release, owner, "APPROVED")
    client.force_login(owner)
    shown = {}
    for kind, record in (("releases", release), ("stages", stage), ("versions", s["new"])):
        response = client.get(reverse("management:release-record", args=[kind, record.pk]))
        shown[kind] = {str(label): str(value) for label, value in response.context["fields"]}
    assert (
        shown["releases"][gettext("Owner")] == shown["versions"][gettext("Created by")] == "Diego Architect"
    )
    assert shown["releases"][gettext("Approved by")] == shown["versions"][gettext("Approved by")]
    assert shown["releases"][gettext("Approved by")] == "Bruno Governance"
    assert shown["stages"][gettext("Accepted by")] == shown["stages"][gettext("Acceptance owner")]
    assert shown["stages"][gettext("Accepted by")] == "Bruno Governance"
    logins = {owner.username, approver.username}
    assert not logins & {value for fields in shown.values() for value in fields.values()}
    html = client.get(reverse("management:release-record", args=["releases", release.pk])).content.decode()
    assert "· Diego Architect" in html and f"· {owner.username}" not in html


@pytest.mark.locale("en")
def test_publication_names_its_editor_and_publisher(client, unit, user_factory):
    from governance.models import Service, ServiceType

    editor = named(user_factory(role=Role.EDITOR, unit=unit), "Gina", "Editorial")
    publisher = named(user_factory(role=Role.PUBLISHER, unit=unit), "Joao", "Publisher")
    service = Service.objects.create(
        name="Published service", service_type=ServiceType.TECHNICAL, description="Technical", unit=unit
    )
    publication = prepare_draft(service, editor)
    submit_for_review(publication, editor, publisher)
    approve(publication, publisher)
    publication = Publication.objects.get(pk=publication.pk)
    client.force_login(publisher)
    detail = client.get(reverse("management:publication-detail", args=[publication.pk])).content.decode()
    assert ">Last editor: Gina Editorial<" in detail  # no leading "·" (R4-XCUT-08)
    assert "Joao Publisher" in detail
    for login in (editor.username, publisher.username):
        assert login not in detail.replace(f"/{login}/", "")
    listing = client.get(reverse("management:publication-list")).content.decode()
    assert "Gina Editorial" in listing and f">{editor.username}<" not in listing


def history_rows(html):
    """The improvement history as (person, action) pairs."""
    section = html[html.index(f"<summary>{gettext('History')} (") :]
    items = re.findall(r'<li class="ui-list-item">(.*?)</li>', section[: section.index("</ul>")])
    return [tuple(item.split(" · ")[1:]) for item in items]


@pytest.mark.locale("en")
def test_improvement_history_and_actions_read_as_words(client, release_setup, unit):
    s = release_setup
    owner = named(s["actor"], "Diego", "Architect")
    verifier = named(s["reviewer"], "Bruno", "Governance")
    item = ServiceImprovement.objects.create(
        title="Restore target",
        owner=owner,
        unit=unit,
        source_key="words",
        expected_result="Stable service",
        due_date=timezone.localdate() + timedelta(days=5),
    )
    url = reverse("management:service-management-detail", args=["improvements", item.pk])
    client.force_login(owner)
    sent = {}
    for operation, notes in (("start", ""), ("record-action", "Added a node")):
        response = client.post(url, {"operation": operation, "notes": notes}, follow=True)
        sent[operation] = [str(m) for m in response.context["messages"]]
    assert sent == {"start": ["Treatment started."], "record-action": ["Action recorded."]}
    client.force_login(verifier)
    response = client.post(url, {"operation": "verify", "notes": "Works", "effective": "true"}, follow=True)
    assert [str(m) for m in response.context["messages"]] == ["Effectiveness verified."]
    html = response.content.decode()
    assert "WORKFLOW_" not in html and "Operation registered." not in html
    history = history_rows(html)
    # The history names who did what, in words (a field label of the same name is not the history).
    assert ("Diego Architect", "Treatment started") in history
    assert ("Diego Architect", "Action recorded") in history
    assert ("Bruno Governance", "Verified") in history
    assert not [person for person, _action in history if person in {owner.username, verifier.username}]


@pytest.mark.locale("en")
def test_a_verification_that_asks_for_more_says_so(client, release_setup, unit):
    s = release_setup
    item = ServiceImprovement.objects.create(
        title="Restore target",
        owner=s["actor"],
        unit=unit,
        source_key="more",
        expected_result="Stable service",
        due_date=timezone.localdate() + timedelta(days=5),
    )
    services.start_treatment(actor=s["actor"], record=item)
    services.record_improvement_action(actor=s["actor"], record=item, notes="Tried")
    client.force_login(s["reviewer"])
    response = client.post(
        reverse("management:service-management-detail", args=["improvements", item.pk]),
        {"operation": "verify", "notes": "Still slow", "effective": "false"},
        follow=True,
    )
    assert [str(m) for m in response.context["messages"]] == ["Verified: further improvement required."]


@pytest.mark.locale("pt-br")
def test_improvement_detail_in_portuguese_has_translated_history_and_dates(client, release_setup, unit):
    s = release_setup
    item = ServiceImprovement.objects.create(
        title="Restore target",
        owner=s["actor"],
        unit=unit,
        source_key="pt",
        expected_result="Stable service",
        due_date=timezone.localdate() + timedelta(days=5),
    )
    services.start_treatment(actor=s["actor"], record=item)
    services.record_improvement_action(actor=s["actor"], record=item, notes="Tried")
    services.verify_record(actor=s["reviewer"], record=item, notes="Works", effective=True)
    client.force_login(s["actor"])
    response = client.get(reverse("management:service-management-detail", args=["improvements", item.pk]))
    html = response.content.decode()
    assert "WORKFLOW_" not in html
    labels = [label for label, _value, _url in response.context["fields"]]
    assert "Verificado em" in labels and "Verified at" not in labels
    actions = {action for _person, action in history_rows(html)}
    assert {"Tratamento iniciado", "Ação registrada", "Verificação"} <= actions


@pytest.mark.locale("en")
def test_release_operations_name_what_they_did(client, release_setup):
    s = release_setup
    manual_executor(s)
    client.force_login(s["actor"])

    def act(kind, pk, operation, **data):
        response = client.post(
            reverse("management:release-action", args=[kind, pk, operation]), data, follow=True
        )
        return [str(m) for m in response.context["messages"]]

    assert act("releases", s["release"].pk, "approve-release") == ["Release approved."]
    # A manual stage is deployed by hand, then confirmed (R7-XCUT-02).
    assert act("stages", s["stage"].pk, "execute") == ["Stage started: deploy it and confirm the result."]
    assert act(
        "stages",
        s["stage"].pk,
        "confirm-result",
        result="SUCCEEDED",
        notes="Done by hand",
        performed_by="Ops",
        performed_at=timezone.localtime().isoformat(timespec="milliseconds")[:23],
    ) == ["Result confirmed."]
    assert act("stages", s["stage"].pk, "accept-stage", notes="Fine") == ["Stage accepted."]


@pytest.mark.locale("pt-br")
def test_blocked_stage_reads_in_the_readers_language_on_every_screen(client, release_setup, unit):
    from tests.support.releases import make_change

    s = release_setup
    change = make_change(s, unit)
    ReleaseStage.objects.filter(pk=s["stage"].pk).update(
        state="BLOCKED", blocker=SCOPE_CHANGED, change=change
    )
    client.force_login(s["actor"])
    translated = "O escopo do trabalho mudou."
    calendar = client.get(reverse("management:release-workspace", args=["releases"])).content.decode()
    assert translated in calendar and SCOPE_CHANGED not in calendar
    on_change = client.get(reverse("management:change-detail", args=[change.pk])).content.decode()
    assert translated in on_change and SCOPE_CHANGED not in on_change


def test_deployment_confirmation_notice_reads_in_each_recipients_language(release_setup, user_factory):
    s = release_setup
    manual_executor(s)
    release_services.approve_release(actor=s["actor"], release=s["release"])
    release_services.start_execution(actor=s["actor"], stage=s["stage"])
    with translation.override("pt-br"):
        resolve_execution(
            actor=s["reviewer"],
            stage=s["stage"],
            status="SUCCEEDED",
            notes="Done by hand",
            performed_by="Ops",
            performed_at=timezone.now(),
        )
    notice = Notification.objects.get(recipient=s["actor"], title__contains="R1")
    with translation.override("en"):
        assert notice.display_message == "Result confirmed by the executor."
    with translation.override("pt-br"):
        assert notice.display_message == "Resultado confirmado pelo executor."


@pytest.mark.locale("en")
def test_service_pages_name_the_owner_not_the_login(client, release_setup, unit):
    s = release_setup
    owner = named(s["actor"], "Diego", "Architect")
    ServiceImprovement.objects.create(
        title="Restore target",
        owner=owner,
        unit=unit,
        source_key="owner",
        expected_result="Stable service",
        due_date=timezone.localdate() + timedelta(days=5),
    )
    client.force_login(owner)
    for url in (
        reverse("management:service-management"),
        reverse("management:service-management-list", args=["improvements"]),
    ):
        html = client.get(url).content.decode()
        assert "Diego Architect" in html and f"· {owner.username}" not in html, url


@pytest.mark.locale("en")
def test_portfolio_pages_name_the_owner_not_the_login(client, release_setup):
    s = release_setup
    owner = named(s["actor"], "Diego", "Architect")
    client.force_login(owner)
    listing = client.get(reverse("management:product-list"), {"lifecycle": ""}).content.decode()
    assert re.search(r"<td(?:\s[^>]*)?>Diego Architect</td>", listing)
    assert not re.search(rf"<td(?:\s[^>]*)?>{re.escape(owner.username)}</td>", listing)
    detail = client.get(reverse("management:product-detail", args=[s["new"].product.pk])).content.decode()
    assert "<dd>Diego Architect</dd>" in detail and f"<dd>{owner.username}</dd>" not in detail


@pytest.mark.locale("en")
def test_functional_acceptance_says_so(client, release_setup):
    s = release_setup
    s["executor"].protocol_version, s["executor"].supports_activation = 2, True
    s["executor"].save()
    ReleaseStage.objects.filter(pk=s["stage"].pk).update(activation_required=True)
    release_services.approve_release(actor=s["actor"], release=s["release"])
    release_fixtures.callback(
        release_fixtures.dispatch(release_services.start_execution(actor=s["actor"], stage=s["stage"]))
    )
    client.force_login(s["actor"])
    response = client.post(
        reverse("management:release-action", args=["stages", s["stage"].pk, "accept-stage"]),
        {"notes": "Functional validation completed"},
        follow=True,
    )
    assert [str(m) for m in response.context["messages"]] == ["Functional acceptance recorded."]


def blocked_by_conflict(s):
    """A stage the scheduler blocks (in English, as the worker runs) because another release holds its window."""
    release_services.approve_release(actor=s["actor"], release=s["release"])
    other = release_fixtures.conflicting_stage(s)
    ReleaseStage.objects.filter(pk=other.pk).update(state="DEPLOYED")
    # The release is explicitly planned; exercise the conflict without bypassing task projection.
    with translation.override("en"):
        release_services.schedule_releases()
    stage = ReleaseStage.objects.get(pk=s["stage"].pk)
    assert stage.state == "BLOCKED" and "operational conflict with another release stage" in stage.blocker
    return stage


@pytest.mark.locale("pt-br")
def test_a_conflict_blocker_generated_in_english_reads_in_portuguese(client, release_setup):
    s = release_setup
    stage = blocked_by_conflict(s)
    assert stage.blocker_i18n  # the recipe keeps the conflict's values apart from its words
    client.force_login(s["actor"])
    page = client.get(reverse("management:release-workspace", args=["releases"])).content.decode()
    assert "Existe conflito operacional com outra etapa de implantação: R2 · Conflicting stage" in page
    assert "operational conflict" not in page
    assert "janela de" in page
    record = client.get(reverse("management:release-record", args=["stages", stage.pk]))
    assert "Existe conflito operacional" in dict(record.context["fields"])[gettext("Pending item")]
    release = client.get(reverse("management:release-record", args=["releases", stage.release_id]))
    assert any(
        "Existe conflito operacional" in str(item) for item in release.context["next_action"]["pending"]
    )
    notice = Notification.objects.get(recipient=s["actor"], message__contains="conflito operacional")
    with translation.override("en"):
        assert notice.display_message.startswith("There is operational conflict with another release stage")


def test_a_blocker_without_a_recipe_still_reads_through_its_stored_text(release_setup):
    stage = release_setup["stage"]
    ReleaseStage.objects.filter(pk=stage.pk).update(blocker=SCOPE_CHANGED, blocker_i18n={})
    stage.refresh_from_db()
    with translation.override("pt-br"):
        assert stage.display_blocker.startswith("O escopo do trabalho mudou.")


def test_an_executor_refusal_notice_reads_in_each_recipients_language(release_setup):
    from unittest.mock import patch

    import httpx

    from integrations.release_transport import dispatch_release

    s = release_setup
    release_services.approve_release(actor=s["actor"], release=s["release"])
    operation = release_services.start_execution(actor=s["actor"], stage=s["stage"])
    with (
        patch("integrations.release_transport.validate_endpoint", return_value="203.0.113.8"),
        patch("httpx.HTTPTransport.handle_request", autospec=True, return_value=httpx.Response(502)),
        translation.override("en"),
    ):
        dispatch_release({"execution_id": str(operation.pk)})
    operation.refresh_from_db()
    assert operation.error == "Executor replied HTTP 502; confirm the result before proceeding."
    notice = Notification.objects.get(recipient=s["actor"], message__contains="HTTP 502")
    with translation.override("pt-br"):
        assert (
            notice.display_message == "Executor respondeu HTTP 502; confirme o resultado antes de prosseguir."
        )


def test_the_scheduler_blocks_a_stage_whose_refusal_is_by_field(release_setup):
    # A save that fails full_clean() raises a ValidationError by field (no error_list).
    s = release_setup
    release_services.approve_release(actor=s["actor"], release=s["release"])
    refusal = ValidationError({"__all__": ["The stage could not be saved."]})
    with (
        patch("work.release_services.reconcile_release_tasks"),
        patch.object(release_services, "start_execution", side_effect=refusal),
    ):
        release_services.schedule_releases()
    stage = ReleaseStage.objects.get(pk=s["stage"].pk)
    assert (stage.state, stage.blocker) == ("BLOCKED", "The stage could not be saved.")
    assert stage.blocker_i18n == {"fn": "gettext", "args": ["The stage could not be saved."]}
