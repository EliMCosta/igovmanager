from django import template

from core.models import CapabilityCode
from core.module_access import current_availability
from core.permissions import has_action_capability, scope_queryset
from work import flows
from work.flow_models import FlowRunState
from work.flow_types import get_flow_type
from work.models import TERMINAL_TASK_STATUSES
from work.project_services import WorkCalendar

register = template.Library()


def _open_url(user, run):
    """Where the panel's "Open flow" leads: the instance's page, for whoever reads its process."""
    if run is None:
        return ""
    from governance.models import ITProcess

    readable = scope_queryset(ITProcess.objects.filter(pk=run.source.process_id), user).exists()
    return run.instance_url if readable else ""


@register.inclusion_tag("management/_flow_run_panel.html", takes_context=True)
def flow_panel(context, flow_type_code, subject):
    """Current (or latest) flow of a record, with the start action and its latest start date."""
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
    ready = flows.has_default(flow_type_code, subject)  # a default process to start and plan with
    can_start = bool(
        not running
        and not renewed
        and flow_type.is_open(subject)
        # A flow type may offer the start only when it would accept it (a contract: its renewal window).
        and getattr(flow_type, "startable", lambda subject: True)(subject)
        and ready
        and has_action_capability(
            user, flow_type.operate_capability, "update", unit_id=str(flow_type.unit_id(subject) or "")
        )
    )
    deadline, start_blocker, missing_head = None, "", None
    if flow_type.is_open(subject) and not ready:
        from governance.services.builtin_processes import missing_head as head_missing

        missing_head = head_missing(flow_type, subject)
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
        "has_default": ready,
        # The built-in process waits for a head of the root unit (``builtin_processes``).
        "missing_head": missing_head,
        "processes_off": not current_availability().enabled("processes"),
        "can_set_head": missing_head is not None
        and has_action_capability(user, CapabilityCode.SETTINGS_UNITS_MANAGE, "update", unit_id=""),
        "can_configure": has_action_capability(user, CapabilityCode.SETTINGS_FLOWS_MANAGE, "update"),
        # The flow is cancelled here: whoever operates the record's flows may not read the process, and so its
        # instance page.
        "can_cancel": running and flows.can_operate(user, flow_type, subject),
        "is_open": flow_type.is_open(subject),
        "deadline": deadline,
        # Why the start is not offered although a template exists (e.g. the renewal window has not opened).
        "start_blocker": start_blocker,
        # Without a target date (e.g. a contract with no term yet) starting is not the next step.
        "has_target": target is not None,
        "today": flows.timezone.localdate(),
    }
