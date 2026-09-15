from datetime import timedelta

import pytest
from django.utils import timezone

from core.models import AccessRole, Capability, RoleAssignment
from governance import models as m
from governance.services import bpm


@pytest.fixture
def actors(user_factory, unit):
    role = AccessRole.objects.create(code="BPM_TEST", name="Process delivery test")
    role.capabilities.add(*Capability.objects.all())
    actors = user_factory(role=None), user_factory(role=None)
    for actor in actors:
        RoleAssignment.objects.create(user=actor, role=role, unit=unit)
    return actors


@pytest.fixture
def process(actors, unit):
    return m.ITProcess.objects.create(
        code="BPM",
        name="Case handling",
        description="Requests wait in a queue",
        purpose="Respond within two days",
        inputs="Request",
        outputs="Decision",
        unit=unit,
        owner=actors[0],
        category=m.ReferenceValue.objects.get_or_create(
            kind="PROCESS_CATEGORY", code="BPM", defaults={"label": "Management"}
        )[0],
        next_review=timezone.localdate() + timedelta(days=90),
    )


def start(actor, process):
    cycle = bpm.start(
        actor,
        process,
        title="Reduce waiting",
        problem="Repeated entry",
        expected_outcome="Respond within two days",
        due_date=timezone.localdate() + timedelta(days=30),
    )
    cycle.refresh_from_db()
    return bpm.update_analysis(
        actor,
        cycle,
        version=cycle.version,
        values={
            "analysis": "Owner interview: repeated validation",
            "baseline_evidence": "Five-day average from case register",
        },
    )


def approve(author, reviewer, revision):
    revision = bpm.model_decision(author, revision, "submit", "", revision.version)
    return bpm.model_decision(
        reviewer, revision, "approve", "Reviewed with process participants", revision.version
    )


def designed(actors, process):
    author, reviewer = actors
    cycle = start(author, process)
    approve(author, reviewer, cycle.revisions.get(purpose="AS_IS"))
    cycle.refresh_from_db()
    delivery = bpm.refer(author, cycle, kind="task", reason="Implement the approved procedure", create=True)
    approve(author, reviewer, cycle.revisions.get(purpose="TO_BE"))
    cycle.refresh_from_db()
    return cycle, delivery
