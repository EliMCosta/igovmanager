"""Management guidance must preserve scope and the owning workflow's authority."""

from datetime import timedelta

import pytest
from django.urls import reverse
from django.utils import timezone

from core.models import AccessRole, AuditEvent, Capability, CapabilityCode, Role, RoleAssignment
from governance import models as m
from governance.release_models import Release, ReleaseStage
from governance.services import planning_value
from tests.support.bpm import actors as _actors
from tests.support.bpm import process as _process
from tests.support.bpm import start
from tests.support.releases import release_actor as _release_actor
from tests.support.releases import release_reviewer as _release_reviewer
from tests.support.releases import release_setup as _release_setup

actors, process = _actors, _process
release_actor, release_reviewer, release_setup = _release_actor, _release_reviewer, _release_setup

pytestmark = [pytest.mark.django_db, pytest.mark.locale("en")]


def test_bpm_restricted_demand_diagnosis_preserves_access_and_audit(
    actors, process, client, user_factory, unit
):
    from governance.services import bpm

    author, reviewer = actors
    cycle = start(author, process)
    demand = bpm.refer(author, cycle, kind="demand", reason="Restricted process redesign", create=True).demand
    # The creator can contribute but does not perform planning triage.
    assignment = RoleAssignment.objects.get(user=author)
    contributor = AccessRole.objects.create(code="CONTRIBUTOR_TEST", name="Contributor")
    contribution, _ = Capability.objects.get_or_create(
        code=CapabilityCode.PLANNING_CONTRIBUTE,
        defaults={"name": "Planning contribution", "category": "GOVERNANCE"},
    )
    contributor.capabilities.add(contribution)
    assignment.role = contributor
    assignment.save()
    author = type(author).objects.get(pk=author.pk)
    outsider = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    other_author = user_factory(role=Role.SERVICE_ARCHITECT, unit=unit)
    hidden = m.PlanningDemand.objects.create(
        unit=unit,
        owner=other_author,
        requester=other_author,
        category=demand.category,
        title="Hidden demand",
        description="Secret scope",
        justification="Secret",
        expected_outcome="Secret",
        visibility="RESTRICTED",
    )
    before = AuditEvent.objects.filter(object_id=str(demand.pk)).count()
    client.force_login(author)
    detail = client.get(reverse("management:planning-value-detail", args=["needs", demand.pk]))
    assert detail.context["restricted_triage"]
    assert "coordination cannot read" in detail.content.decode()
    response = client.get(
        reverse("management:planning-value-list", args=["needs"]), {"focus": "restricted-triage"}
    )
    assert list(response.context["page_obj"]) == [demand]
    assert hidden.title not in response.content.decode()
    assert AuditEvent.objects.filter(object_id=str(demand.pk)).count() == before
    demand.refresh_from_db()
    assert demand.visibility == "RESTRICTED"
    client.force_login(outsider)
    response = client.get(
        reverse("management:planning-value-list", args=["needs"]), {"focus": "restricted-triage"}
    )
    assert not list(response.context["page_obj"])
    assert demand.title not in response.content.decode()
    assert (
        client.get(reverse("management:planning-value-detail", args=["needs", demand.pk])).status_code == 404
    )
    assert not outsider.notifications.filter(link__contains=str(demand.pk)).exists()
    # An individually authorized update resolves the diagnosis; no batch visibility rewrite.
    demand = planning_value.save_record(author, demand, {"visibility": "INTERNAL"})
    assert not planning_value.restricted_triage_blocked(demand)
    assert AuditEvent.objects.filter(object_id=str(demand.pk)).count() > before


def test_topology_interventions_scope_pagination_and_creation_context(
    release_setup, client, user_factory, other_unit
):
    s = release_setup
    node = s["new"].product.topology_node
    ref = m.ReferenceValue.objects.get_or_create(
        kind="CHANGE_TYPE", code="NORMAL", defaults={"label": "Normal"}
    )[0]

    def change(title, unit, status="DRAFT"):
        record = m.ChangeAssessment.objects.create(
            title=title,
            description=title,
            unit=unit,
            owner=s["actor"],
            requester=s["actor"],
            change_type=ref,
            planned_start=timezone.now(),
            planned_end=timezone.now() + timedelta(hours=1),
            likelihood=1,
            status="DRAFT",
        )
        record.target_nodes.add(node)
        m.ChangeAssessment.objects.filter(pk=record.pk).update(status=status)
        record.refresh_from_db()
        return record

    ongoing = change("Visible intervention", node.unit)
    closed = change("Completed intervention", node.unit, "IMPLEMENTED")
    hidden = change("Hidden intervention", other_unit)
    client.force_login(s["actor"])
    url = reverse("management:topology")
    response = client.get(url, {"root": node.pk})
    assert set(response.context["change_page"]) == {ongoing}
    assert list(response.context["stage_page"]) == [s["stage"]]
    assert response.context["can_create_change"]
    assert hidden.title not in response.content.decode()
    closed_response = client.get(url, {"root": node.pk, "intervention_state": "closed"})
    assert list(closed_response.context["change_page"]) == [closed]
    assert not list(closed_response.context["stage_page"])
    count = m.ChangeAssessment.objects.count()
    response = client.get(reverse("management:change-create"), {"topology_node": node.pk})
    assert response.status_code == 200
    assert list(response.context["form"].initial["target_nodes"]) == [node.pk]
    assert response.context["cancel_url"].endswith(f"?root={node.pk}")
    assert m.ChangeAssessment.objects.count() == count
    for n in range(11):
        change(f"Additional {n}", node.unit)
    response = client.get(url, {"root": node.pk, "change_page": 2})
    assert response.context["change_page"].number == 2
    assert response.context["change_page"].paginator.count == 12
    reader = user_factory(role=Role.VIEWER, unit=node.unit)
    client.force_login(reader)
    assert not client.get(url, {"root": node.pk}).context["can_create_change"]
    assert client.get(reverse("management:change-create"), {"topology_node": node.pk}).status_code == 403
    out_of_scope = m.Service.objects.create(
        name="Private service", description="Secret", service_type="TECHNICAL", unit=other_unit
    ).topology_node
    client.force_login(s["actor"])
    assert (
        client.get(reverse("management:change-create"), {"topology_node": out_of_scope.pk}).status_code == 404
    )
    assert client.get(reverse("management:change-create"), {"topology_node": "invalid"}).status_code == 404
    detail = reverse("management:change-detail", args=[ongoing.pk])
    assert (
        client.get(detail, {"topology_node": node.pk}).context["topology_return"].endswith(f"?root={node.pk}")
    )
    # A node the change no longer targets only drops the way back.
    response = client.get(detail, {"topology_node": out_of_scope.pk})
    assert response.status_code == 200 and response.context["topology_return"] is None


def test_release_people_are_eligible_in_the_selected_unit(release_setup, client, user_factory, other_unit):
    from governance.release_api import ReleaseSerializer, StageSerializer
    from governance.release_views import edit_form

    s = release_setup
    reader = user_factory(role=Role.VIEWER, unit=s["target"].unit)
    unrelated = user_factory(role=Role.GOVERNANCE_MANAGER, unit=other_unit)
    form = edit_form(Release, ReleaseSerializer, s["actor"], initial={"unit": s["target"].unit_id})
    choices = form.fields["owner"]
    assert s["actor"] in choices.queryset
    assert reader not in choices.queryset and unrelated not in choices.queryset
    s["actor"].first_name = "Release Owner"
    assert choices.label_from_instance(s["actor"]) == f"Release Owner ({s['actor'].username})"
    stage_form = edit_form(ReleaseStage, StageSerializer, s["actor"], initial={"release": s["release"].pk})
    assert reader not in stage_form.fields["acceptance_owner"].queryset
    # Opening the general stage form still offers eligible people; the bound form
    # narrows them to the selected release's unit before validating a submission.
    unbound_stage = edit_form(ReleaseStage, StageSerializer, s["actor"])
    assert s["actor"] in unbound_stage.fields["acceptance_owner"].queryset


def test_release_edit_keeps_a_current_owner_no_longer_eligible(release_setup, user_factory):
    from governance.release_api import ReleaseSerializer, StageSerializer
    from governance.release_views import edit_form

    s = release_setup
    former = user_factory(role=Role.VIEWER, unit=s["target"].unit)
    Release.objects.filter(pk=s["release"].pk).update(owner=former)
    ReleaseStage.objects.filter(pk=s["stage"].pk).update(acceptance_owner=former)
    release = Release.objects.get(pk=s["release"].pk)
    stage = ReleaseStage.objects.get(pk=s["stage"].pk)
    assert (
        former in edit_form(Release, ReleaseSerializer, s["actor"], instance=release).fields["owner"].queryset
    )
    form = edit_form(ReleaseStage, StageSerializer, s["actor"], instance=stage)
    assert former in form.fields["acceptance_owner"].queryset
    assert former not in edit_form(Release, ReleaseSerializer, s["actor"]).fields["owner"].queryset


def test_manual_confirmation_defaults_inside_a_closed_window(release_setup, client):
    from governance.services.releases import approve_release, start_execution
    from tests.support.planning_helpers import plan_source_execution

    s = release_setup
    s["executor"].manual, s["executor"].endpoint, s["executor"].secret = True, "", ""
    s["executor"].save()
    plan_source_execution(s["release"])
    approve_release(actor=s["actor"], release=s["release"])
    start_execution(actor=s["actor"], stage=s["stage"])
    end = timezone.now() - timedelta(minutes=1)
    ReleaseStage.objects.filter(pk=s["stage"].pk).update(planned_end=end)
    client.force_login(s["actor"])
    response = client.get(reverse("management:release-record", args=["stages", s["stage"].pk]))
    expected = timezone.localtime(end).replace(microsecond=end.microsecond // 1000 * 1000)
    assert response.context["performed_at"] == expected.isoformat(timespec="milliseconds")[:23]
