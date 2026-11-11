from datetime import timedelta

import pytest
from django.core.exceptions import ValidationError
from django.utils import timezone

from governance import models as m
from governance.release_models import ReleaseItem, ReleaseStage, StageItem
from governance.services import architecture as arch
from governance.services import bpm
from governance.services.releases import create_process_version
from tests.support.architecture import element
from tests.support.planning_workspace import planning_case as _fixture_planning_case
from tests.support.releases import release_actor as _fixture_release_actor
from tests.support.releases import release_reviewer as _fixture_release_reviewer
from tests.support.releases import release_setup as _fixture_release_setup

planning_case = _fixture_planning_case
release_actor = _fixture_release_actor
release_reviewer = _fixture_release_reviewer
release_setup = _fixture_release_setup

pytestmark = pytest.mark.django_db


def test_accepted_stage_realizes_only_the_matching_process_resource(planning_case, release_setup, unit):
    s = release_setup
    actor = s["actor"]
    *_, revision, action = planning_case
    process = m.ITProcess.objects.create(
        code="ARCH-PROCESS",
        name="Architecture process",
        unit=unit,
        owner=actor,
        next_review=timezone.localdate() + timedelta(days=90),
        category=m.ReferenceValue.objects.get_or_create(
            kind="PROCESS_CATEGORY", code="ARCH", defaults={"label": "Architecture"}
        )[0],
    )
    model = bpm.steps_draft(actor, process)
    model = bpm.publish(actor, model, version=model.version)
    version = create_process_version(model)
    resource = element(actor, unit, "PROCESS-RESOURCE", kind="RESOURCE", resource=process.topology_node)
    arch.verify(actor, resource, "Canonical process confirmed")
    baseline = arch.capture(actor, unit, "Before realization")
    scenario = m.ArchitectureScenario.objects.create(
        title="Target",
        unit=unit,
        owner=actor,
        baseline=baseline,
        plan_revision=revision,
        target_description="Adopt process",
        gaps="New process",
        transition_strategy="Release",
    )
    transition = m.ArchitectureTransition.objects.create(
        title="Process adoption",
        unit=unit,
        owner=actor,
        scenario=scenario,
        action=action,
        element=resource,
        kind="CHANGE",
        target_definition="Accepted version",
    )
    m.ICTPlanRevision.objects.filter(pk=revision.pk).update(state="APPROVED")
    ReleaseStage.objects.filter(pk=s["stage"].pk).update(state="ACCEPTED")
    s["stage"].refresh_from_db()
    with pytest.raises(ValidationError, match="must deliver this architecture resource"):
        arch.realize(actor, transition, "Unrelated release", stage=s["stage"])
    # Add the process deliverable while the release is still an editable fixture.
    ReleaseStage.objects.filter(pk=s["stage"].pk).update(state="PLANNED")
    item = ReleaseItem.objects.create(release=s["release"], version=version)
    StageItem.objects.create(stage=s["stage"], item=item)
    ReleaseStage.objects.filter(pk=s["stage"].pk).update(state="ACCEPTED")
    s["stage"].refresh_from_db()
    transition = arch.realize(actor, transition, "Process version accepted", stage=s["stage"])
    assert transition.realized_at and transition.release_stage_id == s["stage"].pk
