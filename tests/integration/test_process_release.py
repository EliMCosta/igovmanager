import pytest
from django.core.exceptions import ValidationError
from django.urls import reverse

from governance import models as m
from governance.release_models import (
    ItemVersion,
    ReleaseStage,
)
from governance.services import bpm
from governance.services.releases import (
    create_version,
    readiness,
    validate_rollback,
)
from tests.support.bpm import actors as _fixture_actors
from tests.support.bpm import designed, planned_critical, release_version, run_stage
from tests.support.bpm import process as _fixture_process
from tests.support.bpmn import simple

actors = _fixture_actors
process = _fixture_process

pytestmark = pytest.mark.django_db


@pytest.fixture
def critical(actors, process, unit, settings):
    """A planned critical process whose TO BE was approved: its version waits for release."""
    settings.RELEASE_CALLBACK_BASE_URL = ""
    return planned_critical(actors, process, unit)


def test_critical_process_goes_live_by_normal_change_and_production_acceptance(actors, process, critical):
    owner, reviewer = actors
    version = ItemVersion.objects.get(process_revision=critical.selected)
    assert (version.state, version.label) == (ItemVersion.State.READY, critical.selected.semver)
    assert version.content == {"model_digest": critical.selected.digest}
    assert version.approved_by == reviewer
    with pytest.raises(ValidationError):
        create_version(actor=owner, target=process, label="9.0.0")

    (pilot, production), change = release_version(owner, reviewer, process, version)
    run_stage(owner, pilot, "Pilot accepted by the team")
    process.refresh_from_db()
    assert process.lifecycle == m.Lifecycle.PLANNED  # a pilot does not bring it into force

    run_stage(owner, production, "Procedure in force")
    process.refresh_from_db()
    critical.refresh_from_db()
    change.refresh_from_db()
    assert process.lifecycle == m.Lifecycle.ACTIVE
    assert bpm.latest_baseline(process) == critical.selected
    assert critical.state == "MEASURE"
    assert change.status == m.ChangeStatus.IMPLEMENTED
    assert not m.ChangeAssessment.objects.filter(owner_authorized_process=process).exists()
    production.refresh_from_db()
    with pytest.raises(ValidationError, match="not rolled back"):
        validate_rollback(production, owner)


def test_production_needs_a_normal_change_and_the_process_owner_as_acceptor(actors, process, critical):
    owner, reviewer = actors
    version = ItemVersion.objects.get(process_revision=critical.selected)
    (pilot, production), change = release_version(owner, reviewer, process, version)
    m.ChangeAssessment.objects.filter(pk=change.pk).update(operational_class="STANDARD")
    production.refresh_from_db()
    blockers = [str(issue) for issue in readiness(production)["blockers"]]
    assert "A process version goes live only through a normal change." in blockers
    ReleaseStage.objects.filter(pk=pilot.pk).update(acceptance_owner=reviewer)
    pilot.refresh_from_db()
    assert f"The process owner accepts the stages of {process.name}." in [
        str(issue) for issue in readiness(pilot)["blockers"]
    ]


def test_a_process_made_critical_after_its_design_registers_its_version(actors, process):
    owner = actors[0]
    cycle, _delivery = designed(actors, process)
    assert not ItemVersion.objects.filter(process=process).exists()
    m.ITProcess.objects.filter(pk=process.pk).update(criticality=m.Criticality.CRITICAL)
    cycle.refresh_from_db()
    cycle = bpm.transition(owner, cycle, "register_version", evidence="Now critical", version=cycle.version)
    assert ItemVersion.objects.get(process=process).process_revision == cycle.selected


def test_pages_guide_the_release_and_show_the_version_in_force(actors, process, critical, client):
    owner, reviewer = actors
    version = ItemVersion.objects.get(process_revision=critical.selected)
    client.force_login(owner)
    cycle_page = client.get(reverse("management:bpm-cycle", args=[critical.pk])).content.decode()
    assert "Release the version" in cycle_page
    assert 'id="decision-adopt"' not in cycle_page
    record = client.get(reverse("management:release-record", args=["versions", version.pk]))
    assert record.status_code == 200
    for name, pk in (("bpm-model", critical.selected_id), ("bpm-workspace", process.pk)):
        assert client.get(reverse(f"management:{name}", args=[pk])).status_code == 200
    (pilot, production), _change = release_version(owner, reviewer, process, version)
    run_stage(owner, pilot, "Pilot accepted")
    run_stage(owner, production, "In force")
    detail = client.get(reverse("management:process-detail", args=[process.pk])).content.decode()
    assert "Version in force" in detail and critical.selected.semver in detail
    assert "Normal change and release" in detail


def test_an_executable_critical_version_is_live_once_production_is_accepted(actors, process, unit, settings):
    settings.RELEASE_CALLBACK_BASE_URL = ""
    owner, reviewer = actors
    xml = simple(("userTask", "UT-0002", {"govtic__performer": "owner"}))
    cycle = planned_critical(actors, process, unit, xml=xml)
    deployment = m.ProcessDeployment.objects.get(revision=cycle.selected)
    version = ItemVersion.objects.get(process_revision=cycle.selected)
    (pilot, production), _change = release_version(owner, reviewer, process, version)
    run_stage(owner, pilot, "Pilot accepted")
    assert not deployment.is_live
    run_stage(owner, production, "In force")
    assert deployment.is_live
