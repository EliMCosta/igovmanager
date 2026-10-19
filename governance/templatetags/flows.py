from django import template

from core.models import CapabilityCode
from core.permissions import has_action_capability, scope_queryset
from work import flows
from work.flow_models import FlowRunState, FlowTemplate
from work.flow_types import get_flow_type
from work.models import TERMINAL_TASK_STATUSES
from work.project_services import WorkCalendar

register = template.Library()


def _open_url(user, run):
    """Where the panel's "Open flow" leads: a flow's page, or the instance's for whoever reads its process."""
    if run is None or run.engine == flows.LEGACY:
        return run.url if run else ""
    from governance.models import ITProcess

    readable = scope_queryset(ITProcess.objects.filter(pk=run.source.process_id), user).exists()
    return run.instance_url if readable else ""


@register.inclusion_tag("management/_flow_run_panel.html", takes_context=True)
def flow_panel(context, flow_type_code, subject):
    """Current (or latest) flow of a record, of either engine, with the start action (on the kind's engine) and
    its latest start date."""
    flow_type = get_flow_type(flow_type_code)
    user = context["request"].user
    run = flows.latest_run(flow_type_code, subject.pk)
    running = run is not None and run.state == FlowRunState.RUNNING
    # A finished run for this very term answers the start alert; a new term date reopens it.
    target = flow_type.target_date(subject)
    renewed = bool(
        run is not None and run.state == FlowRunState.COMPLETED and target and run.target_date == target
    )
    steps = run.steps if run is not None else []
    done = sum(step.task is not None and step.task.status in TERMINAL_TASK_STATUSES for step in steps)
    bpms = flows.engine(flow_type_code) == flows.BPMS
    ready = flows.has_default(flow_type_code, subject)  # a default to plan the latest start with
    # A flow starts from any active template, a process run only from the kind's default.
    has_default = (
        ready if bpms else FlowTemplate.objects.filter(flow_type=flow_type_code, active=True).exists()
    )
    can_start = bool(
        not running
        and not renewed
        and flow_type.is_open(subject)
        # A flow type may offer the start only when it would accept it (a contract: its renewal window).
        and getattr(flow_type, "startable", lambda subject: True)(subject)
        and has_default
        and has_action_capability(
            user, flow_type.operate_capability, "update", unit_id=str(flow_type.unit_id(subject) or "")
        )
    )
    deadline, start_blocker = None, ""
    if not running and not renewed and flow_type.is_open(subject) and ready:
        deadline = flows.start_deadline(flow_type, subject, WorkCalendar.institutional())
        start_blocker = getattr(flow_type, "start_blocker", lambda subject: "")(subject)
    return {
        "flow_type": flow_type,
        "subject": subject,
        "run": run,
        "open_url": _open_url(user, run),
        "running": running,
        "done": done,
        "total": len(steps),
        "next_steps": [
            step for step in steps if step.task is not None and step.task.status not in TERMINAL_TASK_STATUSES
        ][:3],
        "can_start": can_start,
        # Why no start action is offered: nothing to start yet, or the person cannot operate the flow.
        "has_templates": has_default,
        "bpms": bpms,
        "can_configure": has_action_capability(user, CapabilityCode.SETTINGS_FLOWS_MANAGE, "update"),
        # A process run for the record is cancelled here too: whoever operates the record's flows may not read
        # the process, and so its instance page (a flow is cancelled on its own page).
        "can_cancel": running and run.engine == flows.BPMS and flows.can_operate(user, flow_type, subject),
        "is_open": flow_type.is_open(subject),
        "deadline": deadline,
        # Why the start is not offered although a template exists (e.g. the renewal window has not opened).
        "start_blocker": start_blocker,
        # Without a target date (e.g. a contract with no term yet) starting is not the next step.
        "has_target": target is not None,
        "today": flows.timezone.localdate(),
    }
