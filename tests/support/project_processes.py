"""A project running a process: the owner and operator, a manager who is not an operator, a member, an active
traditional project with its delivery, and a process available for projects (Prepare → Review)."""

from datetime import timedelta
from types import SimpleNamespace

import pytest
from django.utils import timezone

from core.access_control import granular_codes_for_capability
from core.models import AccessRole, Capability, CapabilityCode, RoleAssignment
from governance import models as m
from governance.services import bpms_engine as engine
from tests.support.bpmn import chain, definitions, element
from tests.support.bpms import adopt, run_jobs
from tests.support.planning_helpers import plan_execution
from work import services as work
from work.models import ProjectMember, Task, TaskFieldDefinition, TaskPoolPolicy, TaskTemplate


def pool():
    return f"role:{AccessRole.objects.get(pk='BPM_TEST').id}"


def model(template, *, prepare="binding:executor", after=(), **extra):
    """Prepare (the executor, due in two working days) → Review (the reviewer, someone other than who
    prepared, the verdict its decision) → ``after`` → end."""
    responsibilities = (
        "<bpmn:extensionElements>"
        '<govtic:responsibility key="executor" name="Executor" />'
        f'<govtic:responsibility key="reviewer" name="Reviewer" default="{pool()}" />'
        "</bpmn:extensionElements>"
    )
    return definitions(
        responsibilities
        + chain(
            ("startEvent", "SE-0001"),
            element(
                "userTask",
                "UT-0002",
                name="Prepare",
                govtic__performer=prepare,
                govtic__template=str(template.pk),
                govtic__dueIn="P2D",
                **extra,
            ),
            element(
                "userTask",
                "UT-0003",
                name="Review",
                govtic__performer="binding:reviewer",
                govtic__template=str(template.pk),
                govtic__separateFrom="UT-0002",
                govtic__decision="verdict",
            ),
            *after,
            ("endEvent", "EE-0099"),
        )
    )


def role(code, *capabilities):
    access = AccessRole.objects.create(code=code, name=code)
    codes = {code for capability in capabilities for code in granular_codes_for_capability(capability)}
    access.capabilities.add(*Capability.objects.filter(code__in=codes))
    return access


def person(user_factory, access, unit):
    user = user_factory(role=None)
    RoleAssignment.objects.create(user=user, role=access, unit=unit)
    return user


def available(actors, process, xml):
    deployment = adopt(actors, process, xml)
    m.ProcessDeployment.objects.filter(pk=deployment.pk).update(project_use=True)
    return deployment


@pytest.fixture
def world(actors, process, unit, user_factory):
    owner, operator = actors
    TaskPoolPolicy.objects.create(
        unit=unit,
        self_claim_enabled=True,
        configured_by=owner,
        required_role=AccessRole.objects.get(pk="BPM_TEST"),
    )
    template = TaskTemplate.objects.create(name="Product review")
    TaskFieldDefinition.objects.create(template=template, key="notes", label="Notes")
    TaskFieldDefinition.objects.create(
        template=template, key="verdict", label="Verdict", field_type="CHOICE", options="Approve\nAdjust"
    )
    available(actors, process, model(template))
    # The manager runs projects and their tasks but does not operate processes.
    manager = person(
        user_factory, role("PM", CapabilityCode.PROJECTS_MANAGE, CapabilityCode.TASKS_MANAGE), unit
    )
    member = person(user_factory, role("DOER", CapabilityCode.TASKS_MANAGE), unit)
    # Members read the project they work in.
    AccessRole.objects.get(code="DOER").capabilities.add(
        Capability.objects.get(code="portfolio.projects.read")
    )
    today = timezone.localdate()
    project = work.create_project(
        actor=manager,
        code="PRJ-1",
        title="Rollout",
        description="Roll the product out",
        manager=manager,
        unit=unit,
        planned_start=today - timedelta(days=30),
        planned_end=today + timedelta(days=365),
        approach="TRADITIONAL",
    )
    for user in (member, operator):
        ProjectMember.objects.create(project=project, user=user, unit=unit, added_by=manager)
    plan_execution(project=project)
    project = work.transition_project(actor=manager, project=project, target_status="ACTIVE")
    type(project).objects.filter(pk=project.pk).update(kanban_enabled=True)
    project.refresh_from_db()
    delivery = project.tasks.get(structure_type="PACKAGE")
    return SimpleNamespace(
        owner=owner,
        operator=operator,
        manager=manager,
        member=member,
        project=project,
        delivery=delivery,
        process=process,
        template=template,
        unit=unit,
    )


def begin(w, **options):
    options = {
        "business_key": "Product X",
        "parent": w.delivery,
        "responsibilities": {"executor": f"user:{w.member.pk}"},
        **options,
    }
    instance = engine.start_in_project(w.manager, options.pop("process", w.process), w.project, **options)
    run_jobs()
    instance.refresh_from_db()
    return instance


def step_task(instance, name):
    """The latest task of the step ``name`` of ``instance``."""
    ident = next(key for key, node in instance.deployment.graph["nodes"].items() if node["name"] == name)
    tokens = instance.tokens.filter(element_id=ident).values_list("pk", flat=True)
    return Task.objects.filter(source_object_id__in=[str(pk) for pk in tokens]).latest("created_at")
