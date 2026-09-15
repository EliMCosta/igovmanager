from datetime import timedelta

import pytest
from django.utils import timezone

from core.models import Role, RoleAssignment
from governance import models as m
from governance.services import architecture as arch


@pytest.fixture
def architect(user_factory, unit):
    actor = user_factory()
    RoleAssignment.objects.create(user=actor, role_id=Role.SERVICE_ARCHITECT, unit=unit)
    return actor


def element(actor, unit, code="P1", **values):
    return arch.save_record(
        actor,
        m.ArchitectureElement(),
        {
            "unit": unit,
            "owner": actor,
            "title": code,
            "code": code,
            "kind": "PROCESS",
            "description": "Institutional case handling",
            "source_evidence": "Process owner interview",
            "next_review": timezone.localdate() + timedelta(days=90),
            **values,
        },
    )
