import uuid
from datetime import timedelta

import pytest
from django.core.exceptions import PermissionDenied, ValidationError
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext

from core.access_control import granular_codes_for_capability
from core.forms import person_label
from core.models import AccessRole, Capability, CapabilityCode, Notification, RoleAssignment
from governance.service_management_models import ServiceAgreement, ServiceImprovement
from governance.services import service_management as services
from governance.services.releases import approve_version, create_version
from governance.services.responsibilities import collect_open_responsibilities
from tests.support import releases as release_fixtures
from tests.support.releases import make_agreement, observation_values
from work.models import TERMINAL_TASK_STATUSES, Task

release_actor = release_fixtures.release_actor
release_reviewer = release_fixtures.release_reviewer
release_setup = release_fixtures.release_setup

pytestmark = pytest.mark.django_db


def keys(user, domain):
    return {
        item["_key"]
        for item in collect_open_responsibilities(user, raw_domain=domain, include_internal=True)["tasks"]
    }


def synced(record):
    return Task.objects.filter(source_object_id=str(record.pk), source_type="governance")


@pytest.mark.locale("en")
def test_landing_overviews_breaches_and_queue_with_every_resource_visible(client, release_setup, unit):
    s = release_setup
    agreement = make_agreement(s, unit)
    observation = services.ingest_observation(actor=s["actor"], values=observation_values(s, unit, agreement))
    client.force_login(s["actor"])
    html = client.get(reverse("management:service-management")).content.decode()
    # Eyebrow names the clicked menu item, the heading the active tab.
    assert '<span class="page-header-eyebrow">Service management</span>\n    <h1>Overview</h1>' in html
    assert '<nav class="ui-tabs ui-tabs-line mb-4" aria-label="Service management">' in html
    assert reverse("management:service-management-list", args=["rules"]) in html
    assert reverse("management:service-management-detail", args=["observations", observation.pk]) in html
    assert reverse("management:service-detail", args=[agreement.service_id]) in html
    improvement = ServiceImprovement.objects.get(observation=observation)
    assert reverse("management:service-management-detail", args=["improvements", improvement.pk]) in html
    # A service filter narrows the breaches and the queue, and the tabs keep it.
    other = str(uuid.uuid4())
    filtered = client.get(reverse("management:service-management"), {"service": other}).content.decode()
    assert str(observation.pk) not in filtered and str(improvement.pk) not in filtered
    assert f"rules/?service={other}" in filtered
    # The improvements tab keeps its own name and lists records once, without the overview.
    tab = client.get(reverse("management:service-management-list", args=["improvements"])).content.decode()
    assert "<h1>Continual improvement</h1>" in tab and "Integrated improvement queue" not in tab


@pytest.mark.locale("en")
def test_new_agreement_revision_reaches_the_independent_approver(
    client, release_setup, unit, user_factory, django_capture_on_commit_callbacks
):
    s = release_setup
    current = make_agreement(s, unit)
    # A colleague submits the owner's revision: neither of them approves it.
    clerk = user_factory(role=None)
    RoleAssignment.objects.create(user=clerk, role=AccessRole.objects.get(pk="RELEASE_TEST"), unit=unit)
    client.force_login(clerk)
    data = {
        "title": "Citizen service v2",
        "unit": str(unit.pk),
        "owner": s["actor"].pk,
        "service": str(current.service_id),
        "revision": 2,
        "audience": "Citizens",
        "valid_from": str(current.valid_from),
        "valid_until": str(current.valid_until),
        "calendar": "24x7",
        "availability_target": "99.50",
        "response_minutes": 30,
        "resolution_minutes": 120,
        "indicator": str(current.indicator_id),
    }
    with django_capture_on_commit_callbacks(execute=True):
        response = client.post(
            "/api/v1/management/service-management/agreements/", data, content_type="application/json"
        )
    assert response.status_code == 201, response.content
    agreement = ServiceAgreement.objects.get(revision=2)
    assert Notification.objects.filter(recipient=s["reviewer"], link__contains=str(agreement.pk)).exists()
    for other in (s["actor"], clerk):
        assert not Notification.objects.filter(recipient=other, link__contains=str(agreement.pk)).exists()
        assert f"servicos:workflow:service-agreement:{agreement.pk}" not in keys(other, "servicos")
    assert f"servicos:workflow:service-agreement:{agreement.pk}" in keys(s["reviewer"], "servicos")
    assert synced(agreement).get().assignee_id == s["reviewer"].pk
    with pytest.raises(ValidationError):  # Whoever asked for the approval does not approve it.
        services.approve_record(actor=clerk, record=agreement)
    detail = client.get(reverse("management:service-management-detail", args=["agreements", agreement.pk]))
    assert "approve" not in dict(detail.context["actions"])
    assert detail.context["next_action"]["responsible"] == person_label(s["reviewer"])
    with django_capture_on_commit_callbacks(execute=True):
        services.approve_record(actor=s["reviewer"], record=agreement)
    assert synced(agreement).get().status in TERMINAL_TASK_STATUSES


@pytest.mark.locale("en")
def test_an_editor_of_a_pending_agreement_revision_cannot_approve_it(
    client, release_setup, unit, user_factory
):
    """G09: lowering a pending revision's targets disqualifies the editor from approving them."""
    s = release_setup
    current = make_agreement(s, unit)
    client.force_login(s["actor"])
    data = {
        "title": "Citizen service r2",
        "unit": str(unit.pk),
        "owner": s["actor"].pk,
        "service": str(current.service_id),
        "revision": 2,
        "audience": current.audience,
        "valid_from": str(current.valid_from),
        "valid_until": str(current.valid_until),
        "calendar": "24x7",
        "availability_target": "99.50",
        "response_minutes": 30,
        "resolution_minutes": 120,
        "indicator": str(current.indicator_id),
    }
    url = "/api/v1/management/service-management/agreements/"
    created = client.post(url, data, content_type="application/json")
    assert created.status_code == 201, created.content
    agreement = ServiceAgreement.objects.get(pk=created.json()["id"])
    task = f"servicos:workflow:service-agreement:{agreement.pk}"
    assert task in keys(s["reviewer"], "servicos")
    client.force_login(s["reviewer"])
    edit = client.patch(
        f"{url}{agreement.pk}/", {"availability_target": "90.00"}, content_type="application/json"
    )
    assert edit.status_code == 200, edit.content
    assert client.post(f"{url}{agreement.pk}/approve/").status_code == 400
    assert task not in keys(s["reviewer"], "servicos")
    detail = client.get(reverse("management:service-management-detail", args=["agreements", agreement.pk]))
    assert "approve" not in dict(detail.context["actions"])
    with pytest.raises(ValidationError, match="independent authority"):
        services.approve_record(actor=s["reviewer"], record=agreement)
    independent = user_factory(role=None)
    RoleAssignment.objects.create(user=independent, role=AccessRole.objects.get(pk="RELEASE_TEST"), unit=unit)
    assert task in keys(independent, "servicos")
    approved = services.approve_record(actor=independent, record=agreement)
    # Its approval saved it too: a second attempt reads "already approved", not "not independent".
    with pytest.raises(ValidationError, match="already approved"):
        services.approve_record(actor=independent, record=approved)


def test_draft_version_reaches_an_independent_approver(release_setup, django_capture_on_commit_callbacks):
    s = release_setup
    with django_capture_on_commit_callbacks(execute=True):
        version = create_version(actor=s["actor"], target=s["service"].service, label="3.0.0")
    assert Notification.objects.filter(recipient=s["reviewer"], link__contains=str(version.pk)).exists()
    assert f"releases:workflow:version-approval:{version.pk}" in keys(s["reviewer"], "releases")
    assert f"releases:workflow:version-approval:{version.pk}" not in keys(s["actor"], "releases")
    with django_capture_on_commit_callbacks(execute=True):
        approve_version(actor=s["reviewer"], version=version)
    assert synced(version).get().status in TERMINAL_TASK_STATUSES


def test_breach_improvement_names_the_service_and_reaches_its_owner(
    release_setup, unit, django_capture_on_commit_callbacks
):
    s = release_setup
    agreement = make_agreement(s, unit)
    with django_capture_on_commit_callbacks(execute=True):
        observation = services.ingest_observation(
            actor=s["reviewer"], values=observation_values(s, unit, agreement)
        )
    improvement = ServiceImprovement.objects.get(observation=observation)
    assert agreement.service.name in improvement.title
    assert Notification.objects.filter(recipient=s["actor"], link__contains=str(improvement.pk)).exists()
    assert synced(improvement).get().assignee_id == s["actor"].pk


@pytest.mark.locale("en")
def test_owner_treats_the_improvement_and_someone_else_verifies_it(
    client, release_setup, unit, django_capture_on_commit_callbacks
):
    s = release_setup
    owner, verifier = s["actor"], s["reviewer"]
    item = ServiceImprovement.objects.create(
        title="Restore target",
        owner=owner,
        unit=unit,
        source_key="treatment",
        expected_result="Stable service",
        due_date=timezone.localdate() + timedelta(days=5),
    )
    with pytest.raises(ValidationError):  # Nothing to verify before the owner records an action.
        services.verify_record(actor=verifier, record=item, notes="Looks fine")
    with pytest.raises(PermissionDenied):
        services.start_treatment(actor=verifier, record=item)
    client.force_login(owner)
    url = reverse("management:service-management-detail", args=["improvements", item.pk])
    assert [key for key, label in client.get(url).context["actions"]][:2] == ["start", "record-action"]
    assert client.post(url, {"operation": "start", "notes": ""}).status_code == 302
    with django_capture_on_commit_callbacks(execute=True):
        response = client.post(url, {"operation": "record-action", "notes": "Added a second node"})
    assert response.status_code == 302
    item.refresh_from_db()
    assert item.started_at and item.action_taken == "Added a second node" and item.awaiting_verification
    assert Notification.objects.filter(recipient=verifier, link=url).exists()
    assert f"servicos:workflow:service-improvement-verify:{item.pk}" in keys(verifier, "servicos")
    assert f"servicos:workflow:service-improvement-verify:{item.pk}" not in keys(owner, "servicos")
    with pytest.raises(ValidationError):  # The owner is not their own verifier.
        services.verify_record(actor=owner, record=item, notes="Done")
    with django_capture_on_commit_callbacks(execute=True):
        services.verify_record(actor=verifier, record=item, notes="Still slow", effective=False)
    item.refresh_from_db()
    assert not item.awaiting_verification
    assert Notification.objects.filter(recipient=owner, title__contains="Restore target").exists()
    assert f"servicos:workflow:service-improvement:{item.pk}" in keys(owner, "servicos")


@pytest.mark.locale("en")
def test_demand_referral_shows_only_to_who_can_refer_and_then_links_the_demand(
    client, release_setup, unit, user_factory
):
    s = release_setup
    item = ServiceImprovement.objects.create(
        title="Restore target",
        owner=s["actor"],
        unit=unit,
        source_key="referral",
        expected_result="Stable service",
        due_date=timezone.localdate(),
    )
    url = reverse("management:service-management-detail", args=["improvements", item.pk])
    refer = reverse("management:planning-value-refer", args=["improvement", item.pk])
    role = AccessRole.objects.create(code="SERVICE_READER", name="Service reader")
    role.capabilities.set(
        Capability.objects.filter(
            code__in=granular_codes_for_capability(CapabilityCode.SERVICES_MANAGE)
        ).filter(code__endswith=".read")
    )
    reader = user_factory(role=None)
    RoleAssignment.objects.create(user=reader, role=role, unit=unit)
    client.force_login(reader)
    page = client.get(url)
    assert page.status_code == 200 and refer not in page.content.decode()
    client.force_login(s["actor"])
    assert refer in client.get(url).content.decode()
    client.post(refer)
    html = client.get(url).content.decode()
    assert refer not in html and "View demand" in html


@pytest.mark.locale("en")
def test_exercise_lead_without_service_access_treats_the_continuity_improvement(
    client, release_setup, unit, user_factory, django_capture_on_commit_callbacks
):
    from governance.models import ContinuityExercise, ContinuityPlan, ReferenceValueKind
    from tests.support.governance_oversight import reference
    from tests.support.planning_helpers import plan_execution

    s = release_setup
    role = AccessRole.objects.create(code="CONTINUITY_ONLY", name="Continuity only")
    # Continuity and the task inbox, but no service-management or governance read.
    role.capabilities.set(
        Capability.objects.filter(
            code__in=[
                *granular_codes_for_capability(CapabilityCode.CONTINUITY_MANAGE),
                *granular_codes_for_capability(CapabilityCode.TASKS_MANAGE),
            ]
        )
    )
    lead = user_factory(role=None)
    RoleAssignment.objects.create(user=lead, role=role, unit=unit)
    plan = ContinuityPlan.objects.create(
        code="PC-SM",
        title="Portal continuity",
        service=s["service"].service,
        unit=unit,
        owner=lead,
        strategy=reference(ReferenceValueKind.CONTINUITY_STRATEGY, "RESTORE"),
        activation_criteria="Critical interruption.",
        recovery_procedure="Restore and validate.",
        communication_plan="Notify managers.",
        next_review=timezone.localdate() + timedelta(days=180),
    )
    plan_execution(continuity=plan)
    exercise = ContinuityExercise.objects.create(
        plan=plan,
        exercise_type=reference(ReferenceValueKind.EXERCISE_TYPE, "TECHNICAL"),
        scheduled_for=timezone.localdate(),
        led_by=lead,
        outcome="FAILED",
    )
    with django_capture_on_commit_callbacks(execute=True):
        improvement = services.continuity_improvement(exercise, s["actor"])
    url = reverse("management:service-management-detail", args=["improvements", improvement.pk])
    assert Notification.objects.filter(recipient=lead, link=url).exists()
    task = synced(improvement).get()
    assert task.assignee_id == lead.pk
    client.force_login(lead)
    assert client.get(reverse("management:task-detail", args=[task.pk])).status_code == 200
    page = client.get(url)
    assert page.status_code == 200 and not page.context["can_list"]
    # The lead sees only their own improvement, not the service-management lists.
    assert client.get(reverse("management:service-management-list", args=["improvements"])).status_code in {
        302,
        403,
    }
    with django_capture_on_commit_callbacks(execute=True):
        assert (
            client.post(url, {"operation": "record-action", "notes": "Rewrote the failover"}).status_code
            == 302
        )
    services.verify_record(actor=s["reviewer"], record=improvement, notes="Exercise passed", effective=True)
    improvement.refresh_from_db()
    assert improvement.effective is True


def test_an_earlier_submitter_stays_barred_after_someone_else_resubmits(
    client, release_setup, unit, user_factory
):
    s = release_setup
    current = make_agreement(s, unit)
    clerk = user_factory(role=None)
    RoleAssignment.objects.create(user=clerk, role=AccessRole.objects.get(pk="RELEASE_TEST"), unit=unit)
    agreement = ServiceAgreement.objects.create(
        title="Citizen service v2",
        unit=unit,
        owner=s["actor"],
        service=current.service,
        revision=2,
        audience="Citizens",
        valid_from=current.valid_from,
        valid_until=current.valid_until,
        calendar="24x7",
        availability_target="99.50",
        response_minutes=30,
        resolution_minutes=120,
        indicator=current.indicator,
    )
    services.request_agreement_approval(actor=s["reviewer"], record=agreement)
    services.request_agreement_approval(actor=clerk, record=agreement)
    for submitter in (s["reviewer"], clerk):  # Each submission bars its author, not only the latest.
        with pytest.raises(ValidationError):
            services.approve_record(actor=submitter, record=agreement)
    client.force_login(s["reviewer"])
    detail = client.get(reverse("management:service-management-detail", args=["agreements", agreement.pk]))
    assert "approve" not in dict(detail.context["actions"])


def test_planned_release_reaches_its_owner_for_approval(
    client, release_setup, django_capture_on_commit_callbacks
):
    s = release_setup
    release = s["release"]
    data = {
        name: getattr(release, name)
        for name in ("code", "justification", "acceptance_criteria", "communication", "deployment_plan")
    }
    data.update(
        rollback_plan=release.rollback_plan, unit=str(release.unit_id), owner=s["actor"].pk, title="Edited"
    )
    client.force_login(s["reviewer"])
    with django_capture_on_commit_callbacks(execute=True):
        client.post(reverse("management:release-edit", args=["releases", release.pk]), data)
    assert Notification.objects.filter(
        recipient=s["actor"], dedup_key__startswith="release-approval:"
    ).exists()
    assert synced(release).get().assignee_id == s["actor"].pk
    from governance.services.releases import approve_release

    with django_capture_on_commit_callbacks(execute=True):
        approve_release(actor=s["actor"], release=release)
    assert synced(release).get().status in TERMINAL_TASK_STATUSES


def test_release_approval_task_follows_the_owner_and_closes_on_cancel(
    release_setup, user_factory, django_capture_on_commit_callbacks
):
    from core.models import AccessRole
    from governance.services.releases import cancel_release, hand_off_release_approval
    from work.source_adapters import ResponsibilitySourceAdapter

    s = release_setup
    release = s["release"]
    with django_capture_on_commit_callbacks(execute=True):
        hand_off_release_approval(release, s["reviewer"])
    task = synced(release).get()
    assert task.assignee_id == s["actor"].pk
    successor = user_factory(role=None)
    RoleAssignment.objects.create(
        user=successor, role=AccessRole.objects.get(pk="RELEASE_TEST"), unit=release.unit
    )
    with django_capture_on_commit_callbacks(execute=True):
        # Reassigning the task from Tasks reassigns the release owner.
        ResponsibilitySourceAdapter("governance").apply_assignment(
            task=task, assignee=successor, actor=s["reviewer"], reason="Vacation"
        )
    assert synced(release).exclude(status__in=TERMINAL_TASK_STATUSES).get().assignee_id == successor.pk
    with django_capture_on_commit_callbacks(execute=True):
        cancel_release(actor=s["reviewer"], release=release, notes="Dropped")
    assert not synced(release).exclude(status__in=TERMINAL_TASK_STATUSES).exists()


@pytest.mark.locale("en")
def test_improvement_owner_picker_offers_people_who_execute_tasks_in_the_unit(
    client, release_setup, unit, other_unit, user_factory
):
    from core.models import Role, UserIdentity

    s = release_setup
    executor = user_factory(role=Role.PROJECT_MANAGER, unit=unit)
    reader, auditor = user_factory(role=Role.VIEWER, unit=unit), user_factory(role=Role.AUDITOR, unit=unit)
    bot = user_factory(role=Role.PROJECT_MANAGER, unit=unit)
    UserIdentity.objects.filter(user=bot).update(technical_account=True)
    elsewhere = user_factory(role=Role.PROJECT_MANAGER, unit=other_unit)
    client.force_login(s["actor"])
    offered = set(
        client.get(reverse("management:service-management-create", args=["improvements"]))
        .context["form"]
        .fields["owner"]
        .queryset
    )
    assert {s["actor"], executor} <= offered
    assert not {reader, auditor, bot, elsewhere} & offered
    # Whoever owns an existing improvement stays selectable.
    item = ServiceImprovement.objects.create(
        title="Kept owner",
        owner=reader,
        unit=unit,
        source_key="kept-owner",
        expected_result="Stable service",
        due_date=timezone.localdate(),
    )
    edit = client.get(reverse("management:service-management-edit", args=["improvements", item.pk]))
    assert reader in edit.context["form"].fields["owner"].queryset


@pytest.mark.locale("en")
@pytest.mark.parametrize("priority", ["HIGH", "LOW"])
def test_improvement_task_inherits_the_priority(release_setup, unit, priority):
    s = release_setup
    item = ServiceImprovement.objects.create(
        title="Prioritised fix",
        owner=s["actor"],
        unit=unit,
        source_key="priority",
        expected_result="Stable service",
        priority=priority,
        due_date=timezone.localdate() + timedelta(days=30),
    )
    # The task made on request and the one the owner finds among their responsibilities both carry it.
    assert services.create_improvement_task(actor=s["actor"], record=item).task.priority == priority
    from work.reconciliation import reconcile_responsibilities

    reconcile_responsibilities({s["actor"].pk})
    assert synced(item).get().priority == priority


@pytest.mark.locale("en")
def test_exercise_picker_names_the_exercise_type(client, release_setup, unit):
    from governance.models import ContinuityExercise, ContinuityPlan, ReferenceValueKind
    from tests.support.governance_oversight import reference

    s = release_setup
    plan = ContinuityPlan.objects.create(
        code="PC-PICK",
        title="Portal continuity",
        service=s["service"].service,
        unit=unit,
        owner=s["actor"],
        strategy=reference(ReferenceValueKind.CONTINUITY_STRATEGY, "RESTORE"),
        activation_criteria="Critical interruption.",
        recovery_procedure="Restore and validate.",
        communication_plan="Notify managers.",
        next_review=timezone.localdate() + timedelta(days=180),
    )
    for kind in ("TECHNICAL", "TABLETOP"):
        ContinuityExercise.objects.create(
            plan=plan,
            exercise_type=reference(ReferenceValueKind.EXERCISE_TYPE, kind),
            scheduled_for=timezone.localdate(),
            led_by=s["actor"],
        )
    client.force_login(s["actor"])
    form = client.get(reverse("management:service-management-create", args=["improvements"])).context["form"]
    labels = [label for value, label in form.fields["continuity_exercise"].choices if value]
    # Two exercises of one plan on the same day read differently.
    assert len(labels) == len(set(labels)) == 2
    assert all(label.startswith("PC-PICK — ") and " · " in label for label in labels)


@pytest.mark.locale("en")
def test_demand_shortcut_stops_after_an_effective_verification(
    client, release_setup, unit, django_capture_on_commit_callbacks
):
    s = release_setup
    item = ServiceImprovement.objects.create(
        title="Verified fix",
        owner=s["actor"],
        unit=unit,
        source_key="verified",
        expected_result="Stable service",
        due_date=timezone.localdate(),
    )
    client.force_login(s["actor"])
    url = reverse("management:service-management-detail", args=["improvements", item.pk])
    refer = reverse("management:planning-value-refer", args=["improvement", item.pk])
    assert refer in client.get(url).content.decode()
    services.start_treatment(actor=s["actor"], record=item)
    services.record_improvement_action(actor=s["actor"], record=item, notes="Fixed")
    with django_capture_on_commit_callbacks(execute=True):
        services.verify_record(actor=s["reviewer"], record=item, notes="Works", effective=True)
    assert refer not in client.get(url).content.decode()
    # The server refuses it too, not only the button.
    with pytest.raises(ValidationError):
        from governance.services.planning_value import refer_source

        refer_source(s["actor"], "improvement", item.pk)


@pytest.mark.locale("en")
def test_improvement_owner_picker_follows_the_unit_the_form_submits(
    client, release_setup, unit, other_unit, user_factory
):
    from core.models import Role

    s = release_setup
    RoleAssignment.objects.create(
        user=s["actor"], role=AccessRole.objects.get(pk="RELEASE_TEST"), unit=other_unit
    )
    here = user_factory(role=Role.PROJECT_MANAGER, unit=unit)
    there = user_factory(role=Role.PROJECT_MANAGER, unit=other_unit)
    item = ServiceImprovement.objects.create(
        title="Moved unit",
        owner=s["actor"],
        unit=unit,
        source_key="moved-unit",
        expected_result="Stable service",
        due_date=timezone.localdate(),
    )
    client.force_login(s["actor"])
    url = reverse("management:service-management-edit", args=["improvements", item.pk])
    # Every offered unit's people are listed, so the picker (filtered by the unit chosen) never runs dry.
    assert {here, there, s["actor"]} <= set(client.get(url).context["form"].fields["owner"].queryset)
    create = reverse("management:service-management-create", args=["improvements"])
    prefilled = client.get(f"{create}?unit={other_unit.pk}").context["form"]
    assert {here, there} <= set(prefilled.fields["owner"].queryset)

    # An edit that moves the record to a unit its owner cannot act in says so on the owner field...
    data = {
        "title": "Moved unit",
        "unit": other_unit.pk,
        "owner": here.pk,
        "expected_result": "Stable service",
        "due_date": timezone.localdate(),
        "priority": "NORMAL",
    }
    refused = client.post(url, data)
    form = refused.context["form"]
    assert form.errors["owner"] == [
        gettext("%(person)s cannot execute tasks in %(unit)s, so cannot own an improvement there.")
        % {"person": person_label(here), "unit": other_unit}
    ]
    # ...even beside other errors, and the re-shown form keeps every option.
    incomplete = client.post(url, {"title": "Moved unit", "unit": other_unit.pk, "owner": here.pk})
    assert (
        "owner" in incomplete.context["form"].errors
        and "expected_result" in incomplete.context["form"].errors
    )
    assert {here, there, s["actor"]} <= set(form.fields["owner"].queryset)
    item.refresh_from_db()
    assert item.unit_id == unit.pk

    # Someone who can act in the chosen unit owns the new record there.
    created = client.post(create, {**data, "title": "Opened there", "owner": there.pk})
    assert created.status_code == 302, created.context["form"].errors
    assert ServiceImprovement.objects.get(title="Opened there").owner_id == there.pk


@pytest.mark.locale("en")
def test_improvement_form_names_owner_units_skips_closed_changes_and_its_history_reads_once(
    client, release_setup, unit, other_unit, user_factory
):
    from core.models import Role
    from governance.models import ChangeAssessment
    from tests.support.releases import make_change

    s = release_setup
    RoleAssignment.objects.create(
        user=s["actor"], role=AccessRole.objects.get(pk="RELEASE_TEST"), unit=other_unit
    )
    there = user_factory(role=Role.PROJECT_MANAGER, unit=other_unit)
    rejected, usable = make_change(s, unit), make_change(s, unit)
    ChangeAssessment.objects.filter(pk=rejected.pk).update(status="REJECTED")
    client.force_login(s["actor"])
    create = reverse("management:service-management-create", args=["improvements"])
    page = client.get(create)
    changes = page.context["form"].fields["change"].queryset
    assert usable in changes and rejected not in changes
    # The owner picker follows the chosen unit before saving: each person names their units.
    html = page.content.decode()
    assert (
        'data-follows="unit"' in html and f'<option value="{there.pk}" data-units="{other_unit.pk}">' in html
    )

    data = {
        "title": "Single history",
        "unit": unit.pk,
        "owner": s["actor"].pk,
        "expected_result": "Stable service",
        "due_date": timezone.localdate() + timedelta(days=30),
        "priority": "NORMAL",
    }
    assert client.post(create, data).status_code == 302
    item = ServiceImprovement.objects.get(title="Single history")
    detail = client.get(reverse("management:service-management-detail", args=["improvements", item.pk]))
    assert [event.action for event in detail.context["history"]] == ["WORKFLOW_CREATE"]
