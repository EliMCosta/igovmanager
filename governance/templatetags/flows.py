from django import template
from django.db.models import Case, IntegerField, Value, When

from core.models import CapabilityCode
from core.permissions import has_action_capability
from work import flows
from work.flow_models import FlowRun, FlowRunState, FlowTemplate
from work.flow_types import get_flow_type
from work.models import TERMINAL_TASK_STATUSES
from work.project_services import WorkCalendar

register = template.Library()


@register.inclusion_tag("management/_flow_run_panel.html", takes_context=True)
def flow_panel(context, flow_type_code, subject):
    """Current (or latest) flow of a record, with the start action and its latest start date."""
    flow_type = get_flow_type(flow_type_code)
    user = context["request"].user
    run = (
        FlowRun.objects.filter(flow_type=flow_type_code, subject_id=str(subject.pk))
        .select_related("template")
        .order_by(
            Case(
                When(state=FlowRunState.RUNNING, then=Value(0)), default=Value(1), output_field=IntegerField()
            ),
            # Same-day runs: the latest created wins, so a completed run outranks the cancelled one before it.
            "-started_on",
            "-created_at",
        )
        .first()
    )
    running = run is not None and run.state == FlowRunState.RUNNING
    # A finished run for this very term answers the start alert; a new term date reopens it.
    target = flow_type.target_date(subject)
    renewed = bool(
        run is not None and run.state == FlowRunState.COMPLETED and target and run.target_date == target
    )
    steps, done = [], 0
    if run is not None:
        steps = list(run.steps.select_related("task").order_by("projected_start", "position"))
        done = sum(step.task.status in TERMINAL_TASK_STATUSES for step in steps)
    templates = FlowTemplate.objects.filter(flow_type=flow_type_code, active=True)
    can_start = bool(
        not running
        and not renewed
        and flow_type.is_open(subject)
        # A flow type may offer the start only when it would accept it (a contract: its renewal window).
        and getattr(flow_type, "startable", lambda subject: True)(subject)
        and templates.exists()
        and has_action_capability(
            user, flow_type.operate_capability, "update", unit_id=str(flow_type.unit_id(subject) or "")
        )
    )
    deadline, start_blocker = None, ""
    default = flows.default_template(flow_type_code)
    if not running and not renewed and default is not None and flow_type.is_open(subject):
        deadline = flows.start_deadline(flow_type, default, subject, WorkCalendar.institutional())
        start_blocker = getattr(flow_type, "start_blocker", lambda subject: "")(subject)
    return {
        "flow_type": flow_type,
        "subject": subject,
        "run": run,
        "running": running,
        "done": done,
        "total": len(steps),
        "next_steps": [step for step in steps if step.task.status not in TERMINAL_TASK_STATUSES][:3],
        "can_start": can_start,
        # Why no start action is offered: no template yet, or the person cannot operate the flow.
        "has_templates": templates.exists(),
        "can_configure": has_action_capability(user, CapabilityCode.SETTINGS_FLOWS_MANAGE, "update"),
        "is_open": flow_type.is_open(subject),
        "deadline": deadline,
        # Why the start is not offered although a template exists (e.g. the renewal window has not opened).
        "start_blocker": start_blocker,
        # Without a target date (e.g. a contract with no term yet) starting is not the next step.
        "has_target": target is not None,
        "today": flows.timezone.localdate(),
    }
