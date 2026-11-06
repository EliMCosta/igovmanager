from urllib.parse import parse_qs, urlsplit

import pytest
from django.test import Client
from django.urls import reverse
from django.utils import translation

from core.access_control import RESOURCE_LABELS, granular_capability_definitions
from core.models import CAPABILITY_METADATA, Notification
from governance.acquisition_forms import CatalogForm
from governance.forms import GLPIConnectionForm, RiskPolicyForm
from governance.services.planning_workspace import monitoring_workspace
from tests.support.client import refused_post, without_analysis, without_analysis_html
from tests.support.planning import _approve_plan, _decision
from tests.support.planning_workspace import planning_case as _planning_case

planning_case = _planning_case


@pytest.mark.django_db
@pytest.mark.locale("en")
def test_notification_links_and_recipient_isolated_bulk_read(client, user_factory):
    owner, other = user_factory(), user_factory()
    target = reverse("management:task-list")
    own = Notification.objects.create(recipient=owner, title="Open task", link=target, dedup_key="own")
    foreign = Notification.objects.create(recipient=other, title="Other", dedup_key="other")
    client.force_login(owner)
    response = client.get(reverse("management:notification-list"))
    open_url = reverse("management:notification-open", args=[own.pk])
    assert f'<a href="{open_url}">Open task</a>' in without_analysis_html(response.content.decode())
    endpoint = reverse("management:notification-read-all")
    assert client.get(endpoint).status_code == 405
    csrf_client = Client(enforce_csrf_checks=True)
    csrf_client.force_login(owner)
    assert csrf_client.post(endpoint).status_code == 403
    assert client.post(reverse("management:notification-read", args=[foreign.pk])).status_code == 404
    assert client.get(reverse("management:notification-open", args=[foreign.pk])).status_code == 404
    assert client.post(endpoint).status_code == 302
    own.refresh_from_db()
    foreign.refresh_from_db()
    assert own.read_at is not None and foreign.read_at is None
    stamp = own.read_at
    client.post(endpoint)
    own.refresh_from_db()
    assert own.read_at == stamp
    response = client.post(reverse("management:notification-read", args=[own.pk]))
    assert without_analysis(response.url) == reverse("management:notification-list")
    # Back to the list page the person was on; any other target falls back to the list.
    page = reverse("management:notification-list") + "?read=unread&page=2"
    assert without_analysis(client.post(endpoint, {"next": page}).url) == page
    for unsafe in ("https://evil.example/", reverse("management:task-list")):
        assert without_analysis(client.post(endpoint, {"next": unsafe}).url) == reverse(
            "management:notification-list"
        )
    drawer = client.post(endpoint, HTTP_HX_REQUEST="true")
    assert drawer.status_code == 200 and 'id="notification-drawer-list"' in drawer.content.decode()


@pytest.mark.django_db
@pytest.mark.locale("en")
def test_notification_open_marks_read_and_redirects_to_safe_link(client, user_factory):
    owner = user_factory()
    target = reverse("management:task-list")
    notification = Notification.objects.create(
        recipient=owner, title="Open task", link=target, dedup_key="open-safe"
    )
    client.force_login(owner)
    response = client.get(reverse("management:notification-open", args=[notification.pk]))
    assert response.status_code == 302
    assert without_analysis(response.url) == target
    notification.refresh_from_db()
    assert notification.read_at is not None


@pytest.mark.django_db
@pytest.mark.locale("en")
@pytest.mark.parametrize("link", ["", "https://evil.example/steal", "//evil.example/steal"])
def test_notification_open_falls_back_to_list_for_unsafe_or_empty_link(client, user_factory, link):
    owner = user_factory()
    notification = Notification.objects.create(
        recipient=owner, title="Open task", link=link, dedup_key=f"open-unsafe-{link}"
    )
    client.force_login(owner)
    response = client.get(reverse("management:notification-open", args=[notification.pk]))
    assert without_analysis(response.url) == reverse("management:notification-list")
    notification.refresh_from_db()
    assert notification.read_at is not None


@pytest.mark.django_db
@pytest.mark.locale("en")
def test_monitoring_context_survives_forms_and_failed_submission(client, planning_case):
    from governance.services.planning import submit_plan_revision

    manager, approver, _, _, _, revision, action = planning_case
    submit_plan_revision(revision, manager, approver)
    _approve_plan(revision, approver, **_decision("UX"))
    period = revision.monitoring_periods.first()
    client.force_login(manager)
    response = client.get(
        reverse("management:planning-monitoring-detail", args=[period.pk]),
        {"mine": "1"},
    )
    assert response.status_code == 200
    plan_path = f"/plans/{revision.plan_id}/"
    assert plan_path in response.context["back_url"]
    assert response.context["monitoring_pending_count"] > 0
    assert 'id="monitoring-missing"' in response.text and "Items pending submission" in response.text
    pdca = client.get(
        reverse("management:planning-pdca", args=[revision.pk]),
        {"period": period.pk},
    )
    assert pdca.status_code == 200
    assert f"plan={revision.plan_id}" in pdca.context["monitoring_query"]
    assert plan_path in pdca.context["back_url"]

    row = next(g for g in response.context["monitoring_groups"] if g["kind"] == "action")["rows"][0]
    assert row["editable"]
    form_response = client.get(row["url"])
    assert form_response.status_code == 200
    assert str(form_response.context["form"]["action"].value()) == str(action.pk)
    params = parse_qs(urlsplit(form_response.context["cancel_url"]).query)
    assert params["plan"] == [str(revision.plan_id)] and params["mine"] == ["1"]
    invalid = client.post(row["url"], {})
    assert invalid.status_code == 200
    assert invalid.context["form"].errors
    assert invalid.context["cancel_url"] == form_response.context["cancel_url"]
    submit_url = (
        reverse("management:planning-monitoring-submit", args=[period.pk])
        + "?"
        + response.context["monitoring_query"]
    )
    submitted = client.post(submit_url, {"recorder": approver.pk})
    assert submitted.status_code == 302
    assert parse_qs(urlsplit(without_analysis(submitted.url)).query)["plan"] == [str(revision.plan_id)]
    period.refresh_from_db()
    assert period.state == "OPEN"


@pytest.mark.django_db
@pytest.mark.locale("en")
def test_monitoring_read_only_guidance_and_operation_permissions(
    client, planning_case, user_factory, monkeypatch
):
    from governance.services import planning

    manager, approver, _, _, _, revision, _ = planning_case
    planning.submit_plan_revision(revision, manager, approver)
    _approve_plan(revision, approver, **_decision("UX-READ"))
    period = revision.monitoring_periods.first()
    viewer = user_factory()
    context = monitoring_workspace(period, viewer)
    assert not context["can_monitor"]
    assert not any(row["editable"] for group in context["monitoring_groups"] for row in group["rows"])
    client.force_login(viewer)
    assert (
        client.post(reverse("management:planning-monitoring-submit", args=[period.pk]), {}).status_code == 403
    )
    # A create-only contributor must see the same operation checked by the endpoint.
    actions = []

    def permission(user, cycle, *, owner_id=None, action="update"):
        actions.append(action)
        return action == "create"

    monkeypatch.setattr(planning, "can_update_monitoring_item", permission)
    monitoring_workspace(period, manager)
    assert actions and set(actions) == {"create"}


def test_catalog_help_is_specific_and_permissions_have_complete_labels():
    with translation.override("en"):
        form = CatalogForm()
        assert "supplies this catalog" in str(form.fields["source"].description)
        assert "goods, services" in str(form.fields["nature"].description)
        assert "historical" in str(form.fields["history_years"].description)
        assert set(RESOURCE_LABELS) == {code.rsplit(".", 1)[0] for code in CAPABILITY_METADATA}
        label = granular_capability_definitions()["governance.release_execution.approve"][1]
        assert label == "Release execution — Approve"


@pytest.mark.django_db
@pytest.mark.locale("en")
def test_task_requirements_are_optional_searchable_and_validated(user_factory):
    from core.form_presentation import form_layout
    from work.forms import TaskForm

    form = TaskForm(actor=user_factory(superuser=True))
    group = next(
        section
        for section in form_layout(form)["sections"]
        if str(section["title"]) == "Assignment requirements"
    )
    assert group["secondary"] and not group["open"]
    assert form.fields["required_capability"].widget.attrs["data-permission-select"] == "true"
    assert form.fields["required_capability"].widget.attrs["data-searchable"] == "true"


@pytest.mark.django_db
@pytest.mark.locale("en")
def test_risk_owner_select_renders_searchable():
    from django.template.loader import render_to_string

    from governance.forms import GovernanceRiskForm

    form = GovernanceRiskForm()
    assert form.fields["owner"].widget.attrs.get("data-searchable") == "true"
    html = render_to_string("management/_form_field.html", {"field": form["owner"]})
    assert "data-searchable-query" in html


@pytest.mark.django_db
@pytest.mark.locale("en")
def test_monitoring_create_only_owner_cannot_edit_or_submit(client, planning_case):
    from core.models import AccessRole, Capability, RoleAssignment
    from governance.services.planning import submit_plan_revision

    manager, approver, _, _, _, revision, action = planning_case
    submit_plan_revision(revision, manager, approver)
    _approve_plan(revision, approver, **_decision("UX-CREATE"))
    period = revision.monitoring_periods.first()
    manager.is_superuser = False
    manager.save(update_fields=["is_superuser"])
    role = AccessRole.objects.create(code="UX_CONTRIBUTOR", name="Create-only contributor")
    role.capabilities.set(
        Capability.objects.filter(code__in=["governance.planning.read", "governance.planning.create"])
    )
    RoleAssignment.objects.create(user=manager, role=role)
    RoleAssignment.objects.filter(user=manager).exclude(role=role).delete()
    manager = type(manager).objects.get(pk=manager.pk)
    client.force_login(manager)
    rows = next(
        g for g in monitoring_workspace(period, manager)["monitoring_groups"] if g["kind"] == "action"
    )["rows"]
    assert rows[0]["editable"]
    created = client.post(
        rows[0]["url"],
        {"action": action.pk, "status": "ACTIVE", "progress_percent": "10", "narrative": "Owner update"},
    )
    assert created.status_code == 302
    update = period.action_updates.get(action=action)
    manager = type(manager).objects.get(pk=manager.pk)
    rows = next(
        g for g in monitoring_workspace(period, manager)["monitoring_groups"] if g["kind"] == "action"
    )["rows"]
    assert not rows[0]["editable"]
    assert (
        client.post(
            reverse("management:planning-monitoring-update-edit", args=[period.pk, "action", update.pk]),
            {"narrative": "Unauthorized edit"},
        ).status_code
        == 403
    )
    assert (
        client.post(
            reverse("management:planning-monitoring-submit", args=[period.pk]), {"recorder": approver.pk}
        ).status_code
        == 403
    )


@pytest.mark.django_db
@pytest.mark.locale("en")
def test_monitoring_closure_states_and_assigned_recorder(client, planning_case):
    from governance.services.planning import submit_plan_revision

    manager, approver, _, _, _, revision, _ = planning_case
    submit_plan_revision(revision, manager, approver)
    _approve_plan(revision, approver, **_decision("UX-STATES"))
    period = revision.monitoring_periods.first()
    detail = reverse("management:planning-monitoring-detail", args=[period.pk])
    decide = reverse("management:planning-monitoring-decide", args=[period.pk])
    for state, expected in [
        ("RETURNED", "Returned for corrections"),
        ("APPROVED", "This period contains approved results"),
        ("REVIEW", "Awaiting deliberation by"),
    ]:
        type(period).objects.filter(pk=period.pk).update(state=state, decision_recorder=approver)
        client.force_login(manager)
        response = client.get(detail)
        assert expected in without_analysis_html(response.content.decode())
        assert f'href="{decide}?' not in without_analysis_html(response.content.decode())
    client.force_login(approver)
    response = client.get(detail)
    assert f'href="{decide}?' in without_analysis_html(response.content.decode())
    response = client.get(decide)
    assert response.status_code == 200
    assert parse_qs(urlsplit(response.context["cancel_url"]).query)["revision"] == [
        str(period.plan_revision_id)
    ]


@pytest.mark.django_db
@pytest.mark.locale("en")
def test_plan_waiting_for_a_decision_names_the_person_not_the_login(client, planning_case):
    from governance.services.planning import submit_plan_revision

    manager, approver, _, _, _, revision, _ = planning_case
    approver.first_name, approver.last_name = "Alice", "Recorder"
    approver.save(update_fields=["first_name", "last_name"])
    submit_plan_revision(revision, manager, approver)
    client.force_login(manager)
    url = reverse("management:planning-cycle-detail", args=[revision.plan.cycle_id])
    body = without_analysis_html(
        client.get(url, {"tab": "plan", "section": "approvals", "revision": revision.pk}).content.decode()
    )
    assert "Awaiting decision of Alice Recorder" in body
    assert f"Awaiting decision of {approver.username}" not in body


@pytest.mark.django_db
@pytest.mark.locale("en")
def test_committed_need_explains_unrecorded_triage_without_changing_it(client, user_factory, unit):
    from core.models import Role
    from tests.support.planning_value import demand

    actor = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    need = demand(actor, unit)
    type(need).objects.filter(pk=need.pk).update(state="PLANNED")
    client.force_login(actor)
    response = client.get(reverse("management:planning-value-detail", args=["needs", need.pk]))
    assert response.status_code == 200
    assert response.context["next_action"]["step"] == 3  # planned: the plan actions deliver it
    body = without_analysis_html(response.content.decode())
    assert "Triage not recorded" in body and "Reassess routing" in body
    assert "does not change approved planning commitments" in body
    need.refresh_from_db()
    assert need.triage == "PENDING" and need.triage_reason == ""


@pytest.mark.django_db
@pytest.mark.locale("en")
@pytest.mark.parametrize("state", ["SATISFIED", "WITHDRAWN"])
@pytest.mark.parametrize("access", ["owner", "manager", "viewer"])
def test_closed_need_preserves_review_and_reopening_actions(client, user_factory, unit, state, access):
    from core.models import Role
    from tests.support.planning_value import demand

    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    need = demand(owner, unit)
    type(need).objects.filter(pk=need.pk).update(state=state)
    actor = (
        owner
        if access == "owner"
        else user_factory(role=Role.GOVERNANCE_MANAGER if access == "manager" else Role.VIEWER, unit=unit)
    )
    client.force_login(actor)
    detail_url = reverse("management:planning-value-detail", args=["needs", need.pk])
    response = client.get(detail_url)
    assert response.status_code == 200
    body = without_analysis_html(response.content.decode())
    urls = {
        operation: reverse("management:planning-value-command", args=[need.pk, operation])
        for operation in ("triage", "adopt", "transition", "review")
    }
    for operation in ("triage", "adopt"):
        assert f'href="{urls[operation]}"' not in body
    assert (f'href="{urls["review"]}"' in body) == (access == "owner" and state == "SATISFIED")
    assert (f'href="{urls["transition"]}"' in body) == (access != "viewer")
    if access == "owner" and state == "SATISFIED":
        assert client.get(urls["review"]).status_code == 200
    reopened = client.post(urls["transition"], {"state": "OPEN", "reason": "Reassess the need"})
    need.refresh_from_db()
    if access == "viewer":
        assert refused_post(reopened)
        assert need.state == state
    else:
        assert reopened.status_code == 302 and without_analysis(reopened.url) == detail_url
        assert need.state == "OPEN"
        assert f'href="{urls["triage"]}"' in without_analysis_html(client.get(detail_url).content.decode())


def test_monitoring_context_identifies_the_plan_revision():
    from types import SimpleNamespace

    from governance.services.planning_workspace import monitoring_context

    period = SimpleNamespace(plan_revision_id="revision", plan_revision=SimpleNamespace(plan_id="plan"))
    assert monitoring_context(period) == {"revision": "revision", "plan": "plan"}
    assert monitoring_context(period, mine=True)["mine"] == "1"


@pytest.mark.django_db
@pytest.mark.locale("en")
def test_task_assignment_requirement_validation_preserves_existing_choices(user_factory):
    from core.form_presentation import form_layout
    from core.models import AccessRole, Capability
    from work.forms import TaskForm

    actor = user_factory(superuser=True)
    role = AccessRole.objects.filter(active=True).first()
    capability = Capability.objects.get(code="governance.planning.read")
    form = TaskForm(
        data={
            "title": "Invalid requirements",
            "required_role": role.pk,
            "required_capability": capability.pk,
        },
        actor=actor,
    )
    assert not form.is_valid()
    assert "Select either a required role or a required permission." in form.non_field_errors()
    section = next(s for s in form_layout(form)["sections"] if str(s["title"]) == "Assignment requirements")
    assert section["open"]
    assert str(form["required_capability"].value()) == capability.pk


@pytest.mark.django_db
@pytest.mark.locale("en")
def test_first_publication_explains_absent_baseline(client, user_factory):
    from core.models import Role
    from governance.models import InstitutionalPage
    from governance.services.publication import prepare_draft

    editor = user_factory(role=Role.EDITOR)
    page = InstitutionalPage.objects.create(
        title="First page", slug="ux-first", summary="Summary", body="Content"
    )
    publication = prepare_draft(page, editor)
    client.force_login(editor)
    response = client.get(reverse("management:publication-detail", args=[publication.pk]))
    assert response.status_code == 200
    body = without_analysis_html(response.content.decode())
    assert "No published version yet. This draft will be the first public version." in body
    assert "Send for review" in body and "Confirm Upload" not in body
    assert 'class="ui-table ui-table-compact"' not in body


@pytest.mark.django_db
@pytest.mark.locale("en")
def test_acquisition_empty_state_explains_sources_and_filters(client, user_factory):
    from core.models import AccessRole, Capability, RoleAssignment

    actor = user_factory()
    role = AccessRole.objects.create(code="UX_ACQUISITION", name="Acquisition viewer")
    role.capabilities.set(
        Capability.objects.filter(
            code__in=[
                "management.acquisition-catalogs.read",
                "governance.planning.read",
                "contracts.records.read",
            ]
        )
    )
    RoleAssignment.objects.create(user=actor, role=role)
    client.force_login(actor)
    response = client.get(reverse("management:acquisition-items"))
    assert response.status_code == 200
    assert (
        "Register acquisition items from a need, a planning action, or a contract."
        in without_analysis_html(response.content.decode())
    )
    response = client.get(reverse("management:acquisition-items"), {"q": "absent"})
    assert "No acquisition items match these filters." in without_analysis_html(response.content.decode())
    assert "Clear filters" in without_analysis_html(response.content.decode())


@pytest.mark.parametrize("language", ["pt-br", "es"])
def test_updated_copy_and_plurals_are_translated(language):
    from django.utils.translation import gettext, ngettext

    with translation.override(language):
        for text in [
            "Contracts needing renewal attention",
            "Mark all as read",
            "Search permissions",
            "Triage not recorded",
            "Overdue planning regularizations",
            "Business version",
        ]:
            assert gettext(text) != text
        singular, plural = "of {value0} open objective", "of {value0} open objectives"
        assert ngettext(singular, plural, 1) not in {singular, plural}
        assert ngettext(singular, plural, 2) not in {singular, plural}
        assert "{value0}" in ngettext(singular, plural, 2)


@pytest.mark.django_db
@pytest.mark.locale("en")
def test_field_labels_do_not_leak_generic_keys_across_forms():
    # RiskPolicy.version used to inherit the generic FIELD_LABELS["version"] entry
    # ("GLPI version"), which had nothing to do with the risk policy numbering.
    assert RiskPolicyForm().fields["version"].label == "Version"
    # GLPIConnection.version is the one form that actually is about a GLPI version;
    # moving the generic key into its own field_labels must not drop the label.
    assert GLPIConnectionForm().fields["version"].label == "GLPI version"


@pytest.mark.locale("en")
def test_only_bare_task_widgets_get_an_aria_label():
    from work.forms import AttachmentForm, ChecklistItemForm, CommentForm, ReasonForm

    for form, name in ((CommentForm(), "body"), (ChecklistItemForm(), "title"), (AttachmentForm(), "file")):
        assert form.fields[name].widget.attrs["aria-label"] == str(form.fields[name].label)
    assert all("aria-label" not in field.widget.attrs for field in ReasonForm().fields.values())


@pytest.mark.django_db
@pytest.mark.locale("en")
def test_list_page_tables_have_accessible_names(client, user_factory):
    import re

    from core.models import Role, RoleAssignment

    user = user_factory(role=Role.CONTRACT_MANAGER)
    RoleAssignment.objects.create(user=user, role=Role.GOVERNANCE_MANAGER, unit=None)
    client.force_login(user)
    routes = ("management:contract-list", "management:risk-list", "management:task-list")
    for route in routes:
        response = client.get(reverse(route))
        assert response.status_code == 200
        html = response.content.decode()
        tables = re.findall(r"<table\b[^>]*>", html)
        assert tables, f"no <table> found on {route}"
        for tag in tables:
            assert "aria-label" in tag, f"{route}: table missing an accessible name: {tag}"
