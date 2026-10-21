"""Contract-renewal flows on the process engine, shared by the flow tests and the flow read API tests."""

from __future__ import annotations

from datetime import timedelta

import pytest
from django.utils import timezone

from governance.models import Contract
from governance.services.bpm_steps import xml_from_steps
from tests.support.bpms import adopt, run_jobs
from work import flows

RENEWAL = "contract-renewal"


def step(code, name, predecessors, duration, performer="starter", **extra):
    return {
        "code": code,
        "name": name,
        "performer": performer,
        "duration": duration,
        "predecessors": predecessors,
        **extra,
    }


# Consult (2 days), then Report (3 days), then Authorization after both (1 day): 6 working days, 2 of margin.
STEPS = [
    step("Step_1", "Consult the contractor", [], 2),
    step("Step_2", "Report", ["Step_1"], 3),
    step("Step_3", "Authorization", ["Step_1", "Step_2"], 1),
]


def install(actors, process, kind, steps, margin=2):
    """``steps`` published on ``process``, the default process of ``kind``."""
    xml = xml_from_steps(steps, [], process_code=process.code, name=process.name, frame={"margin": margin})
    adopt(actors, process, xml)
    process.flow_type, process.default_for_flow_type = kind, True
    process.save(update_fields=["flow_type", "default_for_flow_type"])
    return process


@pytest.fixture
def serving(actors, process):
    """The process contract renewals run by default: its steps are performed by who starts the flow."""
    return install(actors, process, RENEWAL, STEPS)


@pytest.fixture
def renewal(contract):
    # Inside the renewal window, after a "Renew" decision: the flow may start.
    Contract.objects.filter(pk=contract.pk).update(
        current_end_date=timezone.localdate() + timedelta(days=60), renewal_decision="RENEW"
    )
    contract.refresh_from_db()
    return contract


def start(actor, subject, kind=RENEWAL, **options):
    instance = flows.start_run(actor=actor, flow_type_code=kind, subject=subject, **options)
    run_jobs()
    instance.refresh_from_db()
    return instance
