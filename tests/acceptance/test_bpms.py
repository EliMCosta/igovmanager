import json
import subprocess
from pathlib import Path

import pytest
from django.urls import reverse
from django.utils import timezone

from governance.services.bpms_compile import compile_model
from tests.support.bpm import actors as _fixture_actors
from tests.support.bpm import another, approve, start
from tests.support.bpm import process as _fixture_process
from tests.support.bpmn import definitions, element, flow
from tests.support.bpms import adopt, run_jobs

actors = _fixture_actors
process = _fixture_process

pytestmark = pytest.mark.django_db

# Element -> (x, y, width, height) of its shape.
SHAPES = {
    "SE-0961": (100, 120, 36, 36),
    "UT-0962": (180, 98, 100, 80),
    "GX-0963": (330, 113, 50, 50),
    "ST-0964": (430, 98, 100, 80),
    "EE-0965": (580, 120, 36, 36),
    "EE-0966": (430, 240, 36, 36),
}
FLOWS = {
    "SF-0967": ("SE-0961", "UT-0962", None),
    "SF-0968": ("UT-0962", "GX-0963", None),
    "SF-0969": ("GX-0963", "ST-0964", "approved == 'yes'"),
    "SF-0970": ("ST-0964", "EE-0965", None),
    "SF-0971": ("GX-0963", "EE-0966", None),
}


def waypoints(bounds, source, target):
    """From the source's right side to the target's left side, or down then right to a lower target."""
    sx, sy, sw, sh = bounds[source]
    tx, ty, tw, th = bounds[target]
    if ty > sy + sh:
        return [(sx + sw // 2, sy + sh), (sx + sw // 2, ty + th // 2), (tx, ty + th // 2)]
    return [(sx + sw, sy + sh // 2), (tx, ty + th // 2)]


def model(owner, template, form, archive=False):
    """none start (with the form) → user task (the owner, with the template) → exclusive: approved → set → end;
    else end, or with ``archive`` a manual task for the starter then end."""
    bounds, flows, extra = SHAPES, FLOWS, ""
    if archive:
        bounds = {**SHAPES, "MT-0972": (400, 240, 100, 80), "EE-0966": (550, 262, 36, 36)}
        flows = {**FLOWS, "SF-0971": ("GX-0963", "MT-0972", None), "SF-0973": ("MT-0972", "EE-0966", None)}
        extra = element("manualTask", "MT-0972", name="Archive request", govtic__performer="starter")
    body = (
        element("startEvent", "SE-0961", govtic__template=str(form.pk))
        + element(
            "userTask",
            "UT-0962",
            name="Approve request",
            govtic__performer=f"user:{owner.pk}",
            govtic__template=str(template.pk),
        )
        + element("exclusiveGateway", "GX-0963", default="SF-0971")
        + element(
            "serviceTask",
            "ST-0964",
            '<bpmn:extensionElements><govtic:param name="decision" value="granted" /></bpmn:extensionElements>',
            name="Record approval",
            govtic__action="set",
        )
        + element("endEvent", "EE-0965")
        + element("endEvent", "EE-0966")
        + extra
        + "".join(flow(ident, *ends) for ident, ends in flows.items())
    )
    shapes = "".join(
        f'<bpmndi:BPMNShape id="{ident}_di" bpmnElement="{ident}">'
        f'<dc:Bounds x="{x}" y="{y}" width="{w}" height="{h}" /></bpmndi:BPMNShape>'
        for ident, (x, y, w, h) in bounds.items()
    )
    edges = "".join(
        f'<bpmndi:BPMNEdge id="{ident}_di" bpmnElement="{ident}">'
        + "".join(f'<di:waypoint x="{x}" y="{y}" />' for x, y in waypoints(bounds, source, target))
        + "</bpmndi:BPMNEdge>"
        for ident, (source, target, _condition) in flows.items()
    )
    diagram = (
        '<bpmndi:BPMNDiagram id="BPMNDiagram_1"><bpmndi:BPMNPlane id="BPMNPlane_1" bpmnElement="P-0001">'
        f"{shapes}{edges}</bpmndi:BPMNPlane></bpmndi:BPMNDiagram>"
    )
    return (
        definitions(body)
        .replace(
            'xmlns:govtic="',
            'xmlns:dc="http://www.omg.org/spec/DD/20100524/DC" '
            'xmlns:di="http://www.omg.org/spec/DD/20100524/DI" xmlns:govtic="',
        )
        .replace("</bpmn:definitions>", f"{diagram}</bpmn:definitions>")
    )


def browse(payload, step):
    result = subprocess.run(
        ["node", "tests/acceptance/bpms.browser.cjs"],
        input=json.dumps({**payload, "step": step}),
        capture_output=True,
        text=True,
        timeout=180,
    )
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.browser
@pytest.mark.django_db(transaction=True, serialized_rollback=True)
def test_bpms_browser(actors, process, client, live_server):
    from core.models import UserIdentity
    from governance import models as m
    from governance.services import bpm, bpms_engine
    from work.models import Task, TaskFieldDefinition, TaskTemplate

    owner, reviewer = actors
    UserIdentity.objects.filter(user__in=actors).update(preferred_language="en")
    template = TaskTemplate.objects.create(name="Approval")
    TaskFieldDefinition.objects.create(
        template=template, key="approved", label="Approved", field_type="CHOICE", options="yes\nno"
    )
    form = TaskTemplate.objects.create(name="Request")
    TaskFieldDefinition.objects.create(
        template=form, key="amount", label="Amount", field_type="NUMBER", required=True
    )
    xml = model(owner, template, form)
    adopt(actors, process, xml)
    # A second process whose executable TO BE is still a draft: the modeler edits it.
    drafted = another(process, "BPD")
    cycle = start(owner, drafted)
    approve(owner, reviewer, cycle.revisions.get(purpose="AS_IS"))
    to_be = cycle.revisions.get(purpose="TO_BE")
    # Its other path ends with a manual task that the user task can be separated from.
    to_be = bpm.save_revision(
        owner, to_be, xml=model(owner, template, form, archive=True), version=to_be.version
    )

    client.force_login(owner)
    artifacts = Path("/tmp/govtic-bpms-browser")
    artifacts.mkdir(exist_ok=True)
    key = f"itprocess:{process.pk}"
    payload = {
        "base": live_server.url,
        "session": client.session.session_key,
        "artifacts": str(artifacts),
        "owner": owner.pk,
        "template": str(template.pk),
        "form": str(form.pk),
        "model": reverse("management:bpm-model", args=[to_be.pk]),
        "process": reverse("management:process-detail", args=[process.pk]),
        "tasks": reverse("management:task-list") + "?tab=mine",
        "monitoring": reverse("management:process-monitoring-detail", args=[key]),
        "executions": reverse("management:process-execution-list", args=[key]),
    }
    browse(payload, "start")
    # The model saved from the panel compiles, with the template field's initial value and its start on the
    # creation of a task of the template, whose record type cleared the start form.
    to_be.refresh_from_db()
    graph = compile_model(to_be.xml, unit=drafted.unit)
    nodes = graph["nodes"]
    task, event = nodes["UT-0962"]["task"], nodes["SE-0961"]["event"]
    assert (task["performer"], task["presets"]) == (f"user:{owner.pk}", {"approved": "yes"})
    assert (event["type"], event["object_type"], event["trigger"], event["filter"]) == (
        "conditional",
        "work.task",
        "created",
        str(template.pk),
    )
    assert nodes["SE-0961"]["form"] is None
    # The responsibility renamed after a task named it: the task's performer followed its new key.
    assert graph["responsibilities"] == [{"key": "reviewer", "name": "Reviewer", "default": None}]
    assert nodes["MT-0972"]["task"]["performer"] == "binding:reviewer"
    assert (nodes["UT-0962"]["decision"], nodes["UT-0962"]["evidence_required"]) == ("approved", True)
    assert nodes["UT-0962"]["separate_from"] == ["MT-0972"]
    instance = m.ProcessInstance.objects.get(process=process)
    # The start form's number field, typed.
    assert (instance.business_key, instance.is_test, instance.variables) == ("ACC-1", False, {"amount": 1200})
    run_jobs()
    browse(payload, "task")
    run_jobs()
    instance.refresh_from_db()
    assert instance.state == "COMPLETED"
    assert instance.variables == {"amount": 1200, "approved": "yes", "decision": "granted"}
    browse(
        {**payload, "instance": reverse("management:process-instance-detail", args=[instance.pk])}, "result"
    )
    # A second instance whose task its performer cancels: an incident holds it at the task.
    stuck = bpms_engine.start(owner, process, variables={"amount": 5})
    run_jobs()
    task = Task.objects.get(source_type=bpms_engine.SOURCE, status="TODO")
    task.status, task.closed_at = "CANCELLED", timezone.now()
    task.save()
    run_jobs()
    assert stuck.incidents.get().kind == "TASK_CANCELLED"
    browse(
        {**payload, "instance": reverse("management:process-instance-detail", args=[stuck.pk])}, "incident"
    )
