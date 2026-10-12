"""People by name, codes in words and messages that name the action (XCUT-13)."""

from datetime import timedelta

import pytest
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
release_setup = release_fixtures.release_setup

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
    assert "· last editor: Gina Editorial" in detail
    assert "Joao Publisher" in detail
    for login in (editor.username, publisher.username):
        assert login not in detail.replace(f"/{login}/", "")
    listing = client.get(reverse("management:publication-list")).content.decode()
    assert "Gina Editorial" in listing and f">{editor.username}<" not in listing


@pytest.mark.locale("en")
def test_improvement_history_and_actions_read_as_words(client, release_setup, unit):
    s = release_setup
    owner, verifier = s["actor"], s["reviewer"]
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
    assert "WORKFLOW_" not in html and "Operation recorded" not in html
    assert "Treatment started" in html and "Action recorded" in html and "Verified" in html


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
    assert "Tratamento iniciado" in html and "Ação registrada" in html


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
    assert act("stages", s["stage"].pk, "execute") == ["Deployment requested."]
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
