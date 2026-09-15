from datetime import timedelta
from decimal import Decimal

import pytest
from django.utils import timezone

from core.access_control import granular_codes_for_capability
from core.models import AccessRole, Capability, CapabilityCode
from governance.models import ReferenceValue, ReferenceValueKind
from tests.support.planning_helpers import plan_execution as plan_execution
from work.project_services import (
    save_resource,
    transition_cycle,
)
from work.services import create_project, create_task, transition_project


def offered_transition(html, target):
    import re

    option = re.search(r'<option value="' + target + r'"[^>]*>', html)
    return bool(option and "disabled" not in option.group())


def make_project_setup(user_factory):
    role = AccessRole.objects.create(
        code="TEST_PROJECT_MANAGER",
        name="Gestor de projetos dos testes",
    )
    role.capabilities.add(
        *Capability.objects.filter(
            code__in={
                *granular_codes_for_capability(CapabilityCode.PROJECTS_MANAGE),
                *granular_codes_for_capability(CapabilityCode.TASKS_MANAGE),
            }
        )
    )
    actor = user_factory(role=role)
    today = timezone.localdate()
    project = create_project(
        actor=actor,
        code="HYB-1",
        title="Projeto híbrido",
        description="Teste",
        manager=actor,
        planned_start=today - timedelta(days=60),
        planned_end=today + timedelta(days=365),
        approach="TRADITIONAL",
        kanban_enabled=True,
        okr_enabled=True,
    )
    plan_execution(project=project)
    project = transition_project(actor=actor, project=project, target_status="ACTIVE")
    return actor, project


def task_for(actor, project, title, **values):
    if project and values.get("structure_type", "ACTIVITY") != "PACKAGE" and "parent" not in values:
        values["parent"] = project.tasks.get(
            title="Entrega principal", structure_type="PACKAGE", parent__isnull=True
        )
    day = timezone.localdate()
    return create_task(
        actor=actor,
        project=project,
        assignee=actor,
        title=title,
        start_date=values.pop("start_date", day),
        due_date=values.pop("due_date", day + timedelta(days=2)),
        **values,
    )


def okr_for(actor, project, decreasing=False):
    today = timezone.localdate()
    cycle = save_resource(
        actor=actor,
        project=project,
        kind="cycles",
        values={
            "title": "Ciclo",
            "start_date": today - timedelta(days=7),
            "end_date": today + timedelta(days=30),
        },
    )
    objective = save_resource(
        actor=actor,
        project=project,
        kind="objectives",
        values={"title": "Melhorar atendimento", "owner": actor, "cycle": cycle},
    )
    result = save_resource(
        actor=actor,
        project=project,
        kind="key-results",
        values={
            "objective": objective,
            "title": "Tempo de atendimento" if decreasing else "Satisfação",
            "owner": actor,
            "unit_of_measure": ReferenceValue.objects.get(
                kind=ReferenceValueKind.INDICATOR_UNIT, code="PERCENT"
            ),
            "initial_value": Decimal(100 if decreasing else 0),
            "target_value": Decimal(0 if decreasing else 100),
            "direction": "DECREASE" if decreasing else "INCREASE",
            "due_date": cycle.end_date,
        },
    )
    transition_cycle(actor=actor, cycle=cycle, action="activate")
    cycle.refresh_from_db()
    return cycle, objective, result


@pytest.fixture
def project_setup(user_factory):
    return make_project_setup(user_factory)
