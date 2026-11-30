"""Process workspace: inherit context, expose next steps, retain domain authority."""

import json
from datetime import date, timedelta
from urllib.parse import urlencode
from uuid import UUID, uuid4

from django import forms
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.db.models import Prefetch
from django.http import Http404, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy, gettext_noop, pgettext
from django.views.decorators.http import require_http_methods

from core.forms import person_label, picker_label
from core.issues import Issue
from core.models import AccessRole, AuditEvent, Capability, CapabilityCode, Holder, OrganizationUnit, Position
from core.permissions import (
    authorized_queryset,
    has_action_capability,
    read_capability_snapshot,
    unit_tree_scope,
)
from governance import models as m
from governance.bpm_models import ProcessCycle, ProcessDelivery, ProcessModelRevision
from governance.bpms_models import unit_line, usable_connectors
from governance.forms import StyledModelForm
from governance.planning_value_views import CommandForm
from governance.services import (
    bpm,
    bpm_steps,
    bpmn_ids,
    bpms_compile,
    bpms_engine,
    bpms_events,
    bpms_summary,
    process_execution,
)
from governance.templatetags.semantic_versions import semver_order
from work.models import TaskFieldDefinition, TaskTemplate
from work.permissions import eligible_users
from work.task_workflow import ACTION_LABELS


def can_cycle_action(actor, cycle, action):
    units = {cycle.unit_id, *cycle.participants.values_list("unit_id", flat=True)}
    return all(has_action_capability(actor, bpm.CAP, action, unit_id=str(unit)) for unit in units)


# What the BPMN modeler's properties panel and linter show, in the reader's language.
EDITOR_TEXTS = (
    gettext_noop("General"),
    gettext_noop("Documentation"),
    gettext_noop("Name"),
    gettext_noop("ID"),
    gettext_noop("Process name"),
    gettext_noop("Element documentation"),
    gettext_noop("Process documentation"),
    gettext_noop("Select an element to edit its properties."),
    gettext_noop("Multiple elements are selected. Select a single element to edit its properties."),
    gettext_noop("ID must not be empty."),
    gettext_noop("ID must be unique."),
    gettext_noop("Process"),
    gettext_noop("Task"),
    gettext_noop("User Task"),
    gettext_noop("Service Task"),
    gettext_noop("Manual Task"),
    gettext_noop("Start Event"),
    gettext_noop("End Event"),
    gettext_noop("Exclusive Gateway"),
    gettext_noop("Parallel Gateway"),
    gettext_noop("Sequence Flow"),
    gettext_noop("Collapsed Sub Process"),
    gettext_noop("Expanded Sub Process"),
    gettext_noop("Participant"),
    gettext_noop("Lane"),
    gettext_noop("Text Annotation"),
    gettext_noop("No Issues"),
    gettext_noop("{errors} Errors, {warnings} Warnings"),
    gettext_noop("Issues for child elements"),
    gettext_noop("Toggle linting overlays"),
    gettext_noop("Element is not connected"),
    gettext_noop("Element is missing label/name"),
    gettext_noop("Process is missing start event"),
    gettext_noop("Process is missing end event"),
    gettext_noop("Only recorded: a generic task does nothing on the platform."),
    gettext_noop("Execution"),
    gettext_noop("Run on the platform"),
    gettext_noop("The platform runs this process once the model is approved."),
    gettext_noop("Performer"),
    gettext_noop("Recipient"),
    gettext_noop("Inherit from lane"),
    gettext_noop("None"),
    gettext_noop("Starter"),
    gettext_noop("Process owner"),
    gettext_noop("User"),
    gettext_noop("Position"),
    gettext_noop("Role"),
    gettext_noop("Capability"),
    gettext_noop("Expression (advanced)"),
    gettext_noop("Expression"),
    gettext_noop("Person"),
    gettext_noop("Choose"),
    gettext_noop("An expression giving the user id."),
    gettext_noop("Unit"),
    gettext_noop("Process unit"),
    gettext_noop("Task template"),
    gettext_noop("Due in"),
    gettext_noop("Planned duration (working days)"),
    gettext_noop("Safety margin (working days)"),
    gettext_noop(
        "Working days kept between the end of the steps and the target date of the record the process runs for."
    ),
    gettext_noop("Time unit"),
    gettext_noop("minutes"),
    gettext_noop("hours"),
    gettext_noop("days"),
    gettext_noop("working days"),
    gettext_noop("weeks"),
    gettext_noop("months"),
    gettext_noop("Other value (advanced)"),
    gettext_noop(
        "Days are working days (P3D is three working days, a week is five); months are calendar months."
    ),
    gettext_noop("Initial values"),
    gettext_noop("Remove unknown initial values"),
    gettext_noop("Text; {name} inserts a value."),
    gettext_noop("Action"),
    gettext_noop("Set variables"),
    gettext_noop("Notify"),
    gettext_noop("Create task"),
    gettext_noop("Update record"),
    gettext_noop("HTTP call"),
    gettext_noop("Variables"),
    gettext_noop("Title"),
    gettext_noop("Message"),
    gettext_noop("Description"),
    gettext_noop("Task action"),
    gettext_noop("Justification"),
    gettext_noop("Target process"),
    gettext_noop("The message the target process waits for."),
    gettext_noop(
        "A plain intermediate event can't run on the platform: under Change element, choose one that sends a "
        "message or that waits for a message, a time or a record event."
    ),
    gettext_noop("Connector"),
    gettext_noop("Path"),
    gettext_noop("Method"),
    gettext_noop("Result variable"),
    gettext_noop("Request body"),
    gettext_noop("Parameters"),
    gettext_noop(
        "One name=value per line. Text is taken as written; {name} inserts a value; start with = to compute."
    ),
    gettext_noop("Calls"),
    gettext_noop("Task template · {name}"),
    gettext_noop("Correlation"),
    gettext_noop("An expression matching the message to this process instance."),
    gettext_noop("A person or the API"),
    gettext_noop("Start form"),
    gettext_noop("Only a start by a person or the API takes a form."),
    gettext_noop("Record type"),
    gettext_noop("Only record events take a record type."),
    gettext_noop("Event"),
    gettext_noop("{field} becomes"),
    gettext_noop("{field} — days before/after"),
    gettext_noop("Value"),
    gettext_noop("{days} days before"),
    gettext_noop("1 day before"),
    gettext_noop("On the day"),
    gettext_noop("1 day after"),
    gettext_noop("{days} days after"),
    gettext_noop("Any"),
    gettext_noop("Record"),
    gettext_noop(
        "The variable holding the record id, e.g. the result of Create task; empty means this instance's record."
    ),
    gettext_noop("Condition (optional)"),
    gettext_noop("For example: {example}"),
    gettext_noop("Condition expression"),
    gettext_noop('For example: amount > 1000 and status == "open"'),
    gettext_noop("When"),
    gettext_noop("After a duration"),
    gettext_noop("On a date"),
    gettext_noop("Repeat every"),
    gettext_noop("Wait for"),
    gettext_noop("Date"),
    gettext_noop(
        "For example 2026-11-01 or 2026-11-01T09:00:00Z (with a time zone), or a {name} holding a date."
    ),
    gettext_noop("Every"),
    gettext_noop("Times"),
    gettext_noop("From 1 to 1,000 repetitions."),
    gettext_noop("Starting"),
    gettext_noop(
        "Optional: when the repetitions start, such as 2026-11-01 or 2026-11-01T09:00:00Z (with a time zone)."
    ),
    gettext_noop("Set when starting"),
    gettext_noop("People chosen by whoever starts the process, e.g. Executor, Reviewer."),
    gettext_noop("Set when starting · {name}"),
    gettext_noop("Responsibility {number}"),
    gettext_noop("Key · {name}"),
    gettext_noop("Lowercase letters, digits and underscores, starting with a letter."),
    gettext_noop("Default pool · {name}"),
    gettext_noop("Add responsibility"),
    gettext_noop("Remove responsibility · {name}"),
    gettext_noop("Decision field"),
    gettext_noop("Evidence required"),
    gettext_noop("Must be someone other than who performed"),
    gettext_noop("Mark milestone done"),
    gettext_noop("Accept release delivery"),
    gettext_noop("Performed by"),
    gettext_noop(
        "The action runs as the person who performed this step, with that person's own permissions."
    ),
    gettext_noop("Milestone"),
    gettext_noop("The milestone's title in the project; {name} inserts a value."),
    gettext_noop("Release delivery"),
    gettext_noop(
        "The release delivery id; empty means the one of the project delivery the process works under."
    ),
    gettext_noop("Acceptance notes"),
    gettext_noop("Project delivery completed"),
    gettext_noop("Project milestone reached"),
    # The library's own texts, as its translate service receives them.
    # The palette and the context pad.
    gettext_noop("Activate hand tool"),
    gettext_noop("Activate lasso tool"),
    gettext_noop("Activate create/remove space tool"),
    gettext_noop("Activate global connect tool"),
    gettext_noop("Create start event"),
    gettext_noop("Create intermediate/boundary event"),
    gettext_noop("Create end event"),
    gettext_noop("Create gateway"),
    gettext_noop("Create data object reference"),
    gettext_noop("Create data store reference"),
    gettext_noop("Create expanded sub-process"),
    gettext_noop("Create pool/participant"),
    gettext_noop("Create group"),
    gettext_noop("Delete"),
    gettext_noop("Add lane above"),
    gettext_noop("Add lane below"),
    gettext_noop("Divide into two lanes"),
    gettext_noop("Divide into three lanes"),
    gettext_noop("Append task"),
    gettext_noop("Append end event"),
    gettext_noop("Append gateway"),
    gettext_noop("Append intermediate/boundary event"),
    gettext_noop("Append receive task"),
    gettext_noop("Append message intermediate catch event"),
    gettext_noop("Append timer intermediate catch event"),
    gettext_noop("Append conditional intermediate catch event"),
    gettext_noop("Append signal intermediate catch event"),
    gettext_noop("Append compensation activity"),
    gettext_noop("Change element"),
    gettext_noop("Add text annotation"),
    gettext_noop("Connect to other element"),
    gettext_noop("Connect using association"),
    gettext_noop("Connect using data input association"),
    gettext_noop("Align elements"),
    gettext_noop("Align elements left"),
    gettext_noop("Align elements center"),
    gettext_noop("Align elements right"),
    gettext_noop("Align elements top"),
    gettext_noop("Align elements middle"),
    gettext_noop("Align elements bottom"),
    gettext_noop("Distribute elements horizontally"),
    gettext_noop("Distribute elements vertically"),
    gettext_noop("Open {element}"),
    gettext_noop("Search in diagram"),
    # The "Change element" menu.
    gettext_noop("User task"),
    gettext_noop("Service task"),
    gettext_noop("Send task"),
    gettext_noop("Receive task"),
    gettext_noop("Manual task"),
    gettext_noop("Business rule task"),
    gettext_noop("Script task"),
    gettext_noop("Call activity"),
    gettext_noop("Sub-process (collapsed)"),
    gettext_noop("Sub-process (expanded)"),
    gettext_noop("Ad-hoc sub-process (collapsed)"),
    gettext_noop("Ad-hoc sub-process (expanded)"),
    gettext_noop("Ad-hoc sub-process"),
    gettext_noop("Sub-process"),
    gettext_noop("Transaction"),
    gettext_noop("Event sub-process"),
    gettext_noop("Exclusive gateway"),
    gettext_noop("Parallel gateway"),
    gettext_noop("Inclusive gateway"),
    gettext_noop("Complex gateway"),
    gettext_noop("Event-based gateway"),
    gettext_noop("Data store reference"),
    gettext_noop("Data object reference"),
    gettext_noop("Expanded pool/participant"),
    gettext_noop("Empty pool/participant"),
    gettext_noop("Empty pool/participant (removes content)"),
    gettext_noop("Start event"),
    gettext_noop("Intermediate throw event"),
    gettext_noop("End event"),
    gettext_noop("Sequence flow"),
    gettext_noop("Default flow"),
    gettext_noop("Conditional flow"),
    gettext_noop("Parallel multi-instance"),
    gettext_noop("Sequential multi-instance"),
    gettext_noop("Participant multiplicity"),
    gettext_noop("Toggle non-interrupting"),
    gettext_noop("Message start event"),
    gettext_noop("Timer start event"),
    gettext_noop("Conditional start event"),
    gettext_noop("Signal start event"),
    gettext_noop("Error start event"),
    gettext_noop("Escalation start event"),
    gettext_noop("Compensation start event"),
    gettext_noop("Message start event (non-interrupting)"),
    gettext_noop("Timer start event (non-interrupting)"),
    gettext_noop("Conditional start event (non-interrupting)"),
    gettext_noop("Signal start event (non-interrupting)"),
    gettext_noop("Escalation start event (non-interrupting)"),
    gettext_noop("Message intermediate catch event"),
    gettext_noop("Timer intermediate catch event"),
    gettext_noop("Conditional intermediate catch event"),
    gettext_noop("Link intermediate catch event"),
    gettext_noop("Signal intermediate catch event"),
    gettext_noop("Message intermediate throw event"),
    gettext_noop("Escalation intermediate throw event"),
    gettext_noop("Link intermediate throw event"),
    gettext_noop("Compensation intermediate throw event"),
    gettext_noop("Signal intermediate throw event"),
    gettext_noop("Message boundary event"),
    gettext_noop("Timer boundary event"),
    gettext_noop("Escalation boundary event"),
    gettext_noop("Conditional boundary event"),
    gettext_noop("Error boundary event"),
    gettext_noop("Cancel boundary event"),
    gettext_noop("Signal boundary event"),
    gettext_noop("Compensation boundary event"),
    gettext_noop("Message boundary event (non-interrupting)"),
    gettext_noop("Timer boundary event (non-interrupting)"),
    gettext_noop("Escalation boundary event (non-interrupting)"),
    gettext_noop("Conditional boundary event (non-interrupting)"),
    gettext_noop("Signal boundary event (non-interrupting)"),
    gettext_noop("Message end event"),
    gettext_noop("Escalation end event"),
    gettext_noop("Error end event"),
    gettext_noop("Cancel end event"),
    gettext_noop("Compensation end event"),
    gettext_noop("Signal end event"),
    gettext_noop("Terminate end event"),
    # The element types the panel header names.
    gettext_noop("Send Task"),
    gettext_noop("Receive Task"),
    gettext_noop("Business Rule Task"),
    gettext_noop("Script Task"),
    gettext_noop("Call Activity"),
    gettext_noop("Event Sub Process"),
    gettext_noop("Collapsed Ad Hoc Sub Process"),
    gettext_noop("Expanded Ad Hoc Sub Process"),
    gettext_noop("Inclusive Gateway"),
    gettext_noop("Complex Gateway"),
    gettext_noop("Event Based Gateway"),
    gettext_noop("Intermediate Throw Event"),
    gettext_noop("Intermediate Catch Event"),
    gettext_noop("Boundary Event"),
    gettext_noop("Default Flow"),
    gettext_noop("Conditional Flow"),
    gettext_noop("Message Flow"),
    gettext_noop("Association"),
    gettext_noop("Data Input Association"),
    gettext_noop("Data Output Association"),
    gettext_noop("Data Object Reference"),
    gettext_noop("Data Store Reference"),
    gettext_noop("Collaboration"),
    gettext_noop("Message Start Event"),
    gettext_noop("Timer Start Event"),
    gettext_noop("Conditional Start Event"),
    gettext_noop("Signal Start Event"),
    gettext_noop("Error Start Event"),
    gettext_noop("Escalation Start Event"),
    gettext_noop("Compensate Start Event"),
    gettext_noop("Message Start Event (Non Interrupting)"),
    gettext_noop("Timer Start Event (Non Interrupting)"),
    gettext_noop("Conditional Start Event (Non Interrupting)"),
    gettext_noop("Signal Start Event (Non Interrupting)"),
    gettext_noop("Escalation Start Event (Non Interrupting)"),
    gettext_noop("Message Intermediate Catch Event"),
    gettext_noop("Timer Intermediate Catch Event"),
    gettext_noop("Conditional Intermediate Catch Event"),
    gettext_noop("Link Intermediate Catch Event"),
    gettext_noop("Signal Intermediate Catch Event"),
    gettext_noop("Message Intermediate Throw Event"),
    gettext_noop("Escalation Intermediate Throw Event"),
    gettext_noop("Link Intermediate Throw Event"),
    gettext_noop("Compensate Intermediate Throw Event"),
    gettext_noop("Signal Intermediate Throw Event"),
    gettext_noop("Message Boundary Event"),
    gettext_noop("Timer Boundary Event"),
    gettext_noop("Escalation Boundary Event"),
    gettext_noop("Conditional Boundary Event"),
    gettext_noop("Error Boundary Event"),
    gettext_noop("Cancel Boundary Event"),
    gettext_noop("Signal Boundary Event"),
    gettext_noop("Compensate Boundary Event"),
    gettext_noop("Message Boundary Event (Non Interrupting)"),
    gettext_noop("Timer Boundary Event (Non Interrupting)"),
    gettext_noop("Escalation Boundary Event (Non Interrupting)"),
    gettext_noop("Conditional Boundary Event (Non Interrupting)"),
    gettext_noop("Signal Boundary Event (Non Interrupting)"),
    gettext_noop("Message End Event"),
    gettext_noop("Escalation End Event"),
    gettext_noop("Error End Event"),
    gettext_noop("Cancel End Event"),
    gettext_noop("Compensate End Event"),
    gettext_noop("Signal End Event"),
    gettext_noop("Terminate End Event"),
    # The library's properties groups, tooltips and linter messages.
    gettext_noop("Toggle section"),
    gettext_noop("Section contains edits"),
    gettext_noop("Section contains an error"),
    gettext_noop("Participant Name"),
    gettext_noop("Global message reference"),
    gettext_noop("<none>"),
    gettext_noop("Create new ..."),
    gettext_noop("Error"),
    gettext_noop("Global error reference"),
    gettext_noop("Code"),
    gettext_noop("Signal"),
    gettext_noop("Global signal reference"),
    gettext_noop("Escalation"),
    gettext_noop("Global escalation reference"),
    gettext_noop("Link"),
    gettext_noop("Compensation"),
    gettext_noop("Wait for completion"),
    gettext_noop("Activity reference"),
    gettext_noop("Multi-instance"),
    gettext_noop("Loop cardinality"),
    gettext_noop("Completion condition"),
    gettext_noop("Completion"),
    gettext_noop("Cancel remaining instances"),
    gettext_noop("Timer"),
    gettext_noop("Type"),
    gettext_noop("Cycle"),
    gettext_noop("A specific point in time defined as ISO 8601 combined date and time representation."),
    gettext_noop("UTC time"),
    gettext_noop("UTC plus 2 hours zone offset"),
    gettext_noop("Documentation: Timer events"),
    gettext_noop("A cycle defined as ISO 8601 repeating intervals format."),
    gettext_noop("every 10 seconds, up to 5 times"),
    gettext_noop("every day, infinitely"),
    gettext_noop("A time duration defined as ISO 8601 durations format."),
    gettext_noop("15 seconds"),
    gettext_noop("1 hour and 30 minutes"),
    gettext_noop("14 days"),
    gettext_noop("Sub process is missing start event"),
    gettext_noop("Sub process is missing end event"),
    gettext_noop("flow elements must be children of pools/participants"),
    gettext_noop("Data object must be placed within a pool/participant."),
    gettext_noop("BPMN: maximum 2 MB."),
)


def editor_texts():
    """EDITOR_TEXTS in the reader's language, and the words of record events in their own sense: a start
    "Starts on" a record type, not a date, and a record's moments are events (its creation, its receipt);
    so are the library's words that the application uses in another sense (a timer's duration, not a
    validity, a loop marker, not an incident)."""
    return {
        **{text: _(text) for text in EDITOR_TEXTS},
        "Starts on": pgettext("record event", "Starts on"),
        "Created": pgettext("record event", "Created"),
        "Received": pgettext("record event", "Received"),
        "Duration": pgettext("timer", "Duration"),
        "Loop": pgettext("BPMN marker", "Loop"),
        "Collection": pgettext("BPMN marker", "Collection"),
        "Group": pgettext("BPMN element", "Group"),
    }


def execution_choices(actor, process):
    """What the editor's Execution properties offer, as [id, label] pairs: the people, units and processes
    of the process unit line (the processes its owner can operate, as approval requires), the active fields
    of each task template, the messages each process waits for, the task actions and the record events."""
    line = unit_line(process.unit_id)
    units = authorized_queryset(
        OrganizationUnit.objects.filter(active=True, pk__in=line), actor, field="pk", roles=(bpm.CAP,)
    )
    templates = TaskTemplate.objects.filter(active=True).prefetch_related(
        Prefetch("task_fields", TaskFieldDefinition.objects.filter(active=True), to_attr="active_fields")
    )
    candidates = (
        bpm.processes(actor).filter(unit_id__in=line).exclude(lifecycle=m.Lifecycle.RETIRED).order_by("code")
    )
    owner = process.owner
    if owner is not None and owner.is_active:
        from core.permissions import action_capability_candidates

        with unit_tree_scope(), read_capability_snapshot(owner):  # the owner's grants are read once
            owner_readable_ids = set(
                authorized_queryset(
                    candidates,
                    owner,
                    roles=action_capability_candidates(CapabilityCode.PROCESSES_MANAGE, "read"),
                ).values_list("pk", flat=True)
            )
            processes = [
                row
                for row in candidates
                if owner.pk == row.owner_id
                or (
                    row.pk in owner_readable_ids
                    and has_action_capability(
                        owner, CapabilityCode.PROCESSES_MANAGE, "execute", unit_id=str(row.unit_id)
                    )
                )
            ]
    else:
        processes = []
    # ponytail: 500 people; beyond that use a role or capability pool
    people = eligible_users(line, capability=CapabilityCode.TASKS_MANAGE, action="execute")[:500]
    return {
        "roles": [[str(role.id), role.display_name] for role in AccessRole.objects.filter(active=True)],
        # Who performs a task, as approval requires; a notice may go to any role.
        "task_roles": [[str(role.id), role.display_name] for role in bpms_compile.task_roles()],
        "capabilities": [[row.code, row.display_name] for row in Capability.objects.all()],
        "templates": [[str(row.pk), row.name] for row in templates],
        "fields": {
            str(row.pk): [[f.key, f.label, f.field_type, f.option_list] for f in row.active_fields]
            for row in templates
            if row.active_fields
        },
        "units": [[str(unit.pk), str(unit)] for unit in units],
        "users": [[str(user.pk), picker_label(user)] for user in people],
        # A position performs through whoever occupies it, the vacancy passing up the unit line.
        "positions": [
            [str(position.pk), str(Holder(position=position))]
            for position in Position.objects.filter(active=True, unit_id__in=line).select_related(
                "unit", "career_position", "function"
            )
        ],
        "processes": [[row.code, f"{row.code} — {row.name}"] for row in processes],
        "messages": bpms_engine.waited_messages(processes),
        "connectors": [[row.code, row.name] for row in usable_connectors(process.unit_id)],
        "task_actions": [[action, str(label)] for action, label in ACTION_LABELS.items()],
        "events": bpms_events.choices(),
    }


def record_label(record):
    """A picker option in the reader's language: generated task titles carry localized dates."""
    return getattr(record, "display_title", None) or str(record)


def target_field(actor, kind, **kwargs):
    """The existing-record picker, searchable; a task is offered while open, with its status and assignee."""
    from work.models import TERMINAL_TASK_STATUSES

    queryset = bpm.related(actor, bpm.target_model(kind))
    if kind == "task":
        queryset = queryset.exclude(status__in=TERMINAL_TASK_STATUSES).select_related("assignee")
    field = forms.ModelChoiceField(
        label=_("Existing record"),
        queryset=queryset,
        widget=forms.Select(attrs={"data-searchable": "true"}),
        **kwargs,
    )
    field.label_from_instance = (
        (
            lambda task: " · ".join(
                [
                    record_label(task),
                    task.get_status_display(),
                    person_label(task.assignee) or _("Unassigned"),
                ]
            )
        )
        if kind == "task"
        else record_label
    )
    return field


def standing_decline(row, events):
    """The decline the referral still stands on: handed back and not routed again since."""
    return bpm.standing(row, events, "WORKFLOW_BPM_REFERRAL_DECLINED")


def referral_status(row, cycle, events):
    """Where a referral without a record stands, said alike on the cycle and referral pages (R5-PROC-01).

    A waiver or decline the cycle still stands on outranks the cycle's state: it says what was decided.
    """
    if waived := bpm.standing(row, events, bpm.WAIVED):
        return _("Waived by %(person)s: %(reason)s") % {
            "person": person_label(waived.actor),
            "reason": waived.metadata.get("reason", ""),
        }
    if declined := standing_decline(row, events):
        return _("Declined by %(person)s: %(reason)s") % {
            "person": person_label(declined.actor),
            "reason": declined.metadata.get("reason", ""),
        }
    if cycle.state == "DEFERRED":
        return _("On hold until the improvement cycle resumes.")
    if cycle.state == "CANCELLED":
        return _("Not carried out: the improvement cycle is no longer open.")
    if cycle.state not in bpm.ROUTING:
        return _("Not carried out: the cycle has moved past implementation.")
    if row.assignee_id:
        return _("Waiting for %(person)s") % {"person": person_label(row.assignee)}
    return _("Awaiting referral")


def cycle_history(cycle, limit=20):
    """The cycle's latest audit events, newest first, one line per step.

    Saving the cycle for a workflow step audits it twice: a generic CREATE/UPDATE row and the named
    ``WORKFLOW_`` event. The generic row of the same request, right before the named event, is the
    same step and folds into it; an edit made on its own stays.
    """
    events = AuditEvent.objects.filter(object_id=str(cycle.pk)).select_related("actor").order_by("-id")
    rows, named = [], None
    for event in events[: 2 * limit]:
        if event.action in {"CREATE", "UPDATE"} and named == (event.request_id,):
            continue
        if not event.action.startswith("M2M_"):
            # No request id (seeds, shell): nothing ties the rows to one step.
            named = (event.request_id,) if event.request_id and event.action.startswith("WORKFLOW_") else None
        rows.append(event)
    return rows[:limit]


def name_referral_steps(history, items, labels):
    """Each referral step of the history names its kind and who or what it went to (R4-PROC-02),
    and each model step the model it was taken on: "Model approved: TO BE v1" (R5-PROC-02).

    ``items`` are the cycle page's delivery rows by referral id: their names and links already
    hide the records the reader cannot see. ``labels`` are model_labels; whoever reads the cycle
    opens its models.
    """
    from django.contrib.auth import get_user_model

    ids = {(e.metadata or {}).get("assignee") for e in history if e.action == "WORKFLOW_BPM_REFERRED"}
    people = {str(pk): user for pk, user in get_user_model().objects.in_bulk(ids - {None, ""}).items()}
    models = {str(pk): label for pk, label in labels.items()}
    for event in history:
        if (model := (event.metadata or {}).get("revision")) in models:
            event.model = {
                "label": models[model],
                "url": reverse("management:bpm-model", args=[model]),
            }
        # Only the routing events (asked, fulfilled, declined, waived) name a referral.
        item = items.get((event.metadata or {}).get("referral"))
        if item is None:
            continue
        metadata = event.metadata
        routed = event.action == "WORKFLOW_BPM_REFERRED"
        # The record it went to: fulfilled, or linked or created at the cycle.
        record = item["row"].target and (event.action.endswith("FULFILLED") or metadata.get("target"))
        event.referral = {
            "kind": item["label"],
            "routed": routed,
            "person": person_label(people[metadata["assignee"]])
            if metadata.get("assignee") in people
            else "",
            "record": item["name"] if record else "",
            "url": item["url"] if record else "",
            "reason": "" if routed else metadata.get("reason", ""),
        }
    return history


def cycle_url(cycle):
    return reverse("management:bpm-cycle", args=[cycle.pk])


def query_uuid(request, name):
    try:
        return UUID(request.GET.get(name, ""))
    except ValueError as exc:
        raise Http404 from exc


def decision_form(data=None, *, cycle=None, revision=None, operation=None):
    fields = {
        "evidence": forms.CharField(
            label=_("Evidence or decision reason"),
            required=False,
            help_text=_("Required to approve or return; optional when submitting.") if revision else "",
            widget=forms.Textarea(attrs={"rows": 3}),
        ),
        "version": forms.IntegerField(
            widget=forms.HiddenInput, initial=revision.version if revision else cycle.version
        ),
    }
    if cycle and operation == "verify":
        fields["outcome"] = forms.ChoiceField(
            label=_("Observed outcome"), choices=ProcessCycle._meta.get_field("outcome").choices
        )
    return type("BPMDecision", (CommandForm,), fields)(data)


@login_required
@require_http_methods(["GET", "HEAD"])
def workspace(request, pk):
    bpm.architecture.require_module("processes")
    process = get_object_or_404(bpm.processes(request.user), pk=pk)
    baseline = bpm.latest_baseline(process)
    if baseline and not bpm.visible(request.user).filter(pk=baseline.cycle_id).exists():
        baseline = None
    return render(
        request,
        "management/bpm_workspace.html",
        {
            "process": process,
            "cycles": bpm.visible(request.user).filter(process=process),
            "open_cycle": open_cycle(request.user, process),
            "baseline": baseline,
            "can_create": has_action_capability(
                request.user, bpm.CAP, "create", unit_id=str(process.unit_id)
            ),
        },
    )


def open_cycle(user, process):
    return bpm.visible(user).filter(process=process).exclude(state__in=bpm.TERMINAL).first()


def cycle_form(actor, *args, create=False, **kwargs):
    fields = [
        "title",
        "problem",
        "expected_outcome",
        "due_date",
        "indicator",
        "target_value",
        "priority",
        "priority_reason",
        "value_stream",
    ]
    fields += ["participants"]
    if not create:
        fields += ["analysis", "baseline_evidence"]
    cls = forms.modelform_factory(
        ProcessCycle,
        form=StyledModelForm,
        fields=fields,
        widgets={
            "due_date": forms.DateInput(attrs={"type": "date"}),
            **{
                name: forms.Textarea(attrs={"rows": 3})
                for name in ("problem", "expected_outcome", "analysis", "baseline_evidence")
            },
        },
        labels={"participants": _("Participating processes"), "indicator": _("Indicator")},
    )
    if args and args[0] is not None and "priority" not in args[0]:
        data = args[0].copy()
        data["priority"] = kwargs["instance"].priority or "NORMAL"
        args = (data, *args[1:])
    form = cls(*args, **kwargs)
    form.fields["indicator"].queryset = bpm.related(actor, m.PerformanceIndicator).filter(
        unit_id=form.instance.unit_id
    )
    if form.instance.origin_measurement_id:
        form.fields["indicator"].disabled = True
    form.fields["participants"].queryset = bpm.processes(actor, "create" if create else "update")
    form.fields["priority"].initial = form.instance.priority or "NORMAL"
    form.fields["value_stream"].queryset = bpm.planning_value.visible(actor, m.ValueStream).filter(
        processes=form.instance.process
    )
    if (
        form.instance.value_stream_id
        and not form.fields["value_stream"].queryset.filter(pk=form.instance.value_stream_id).exists()
    ):
        form.fields.pop("value_stream")
    if not create:
        form.fields["version"] = forms.IntegerField(widget=forms.HiddenInput, initial=form.instance.version)
    form.layout_sections = [
        {
            "title": _("Alignment and priority"),
            "fields": [f for f in ("priority", "priority_reason", "value_stream") if f in form.fields],
        },
        {"title": _("Outcome and scope"), "fields": ["title", "problem", "expected_outcome", "due_date"]},
        {
            "title": _("Performance and participating processes"),
            "fields": [f for f in ("indicator", "target_value", "participants") if f in form.fields],
            "secondary": True,
        },
    ]
    if not create:
        form.layout_sections.append({"title": _("Analysis"), "fields": ["analysis", "baseline_evidence"]})
    return form


@login_required
@require_http_methods(["GET", "POST"])
def start(request, pk):
    process = get_object_or_404(bpm.processes(request.user), pk=pk)
    instance = ProcessCycle(process=process, unit=process.unit, owner=process.owner, created_by=request.user)
    bpm.require(request.user, instance, "create")
    previous = (
        get_object_or_404(bpm.visible(request.user), pk=query_uuid(request, "previous"), process=process)
        if request.GET.get("previous")
        else None
    )
    if previous and (followup := bpm.visible(request.user).filter(previous_cycle=previous).first()):
        messages.info(request, _("This cycle already has a follow-up."))
        return redirect(cycle_url(followup))
    source = None
    if request.GET.get("project"):
        source = get_object_or_404(
            bpm.related(request.user, bpm.target_model("project")), pk=query_uuid(request, "project")
        )
    initial = {
        "title": previous.title if previous else source.title if source else process.name,
        "problem": previous.verification or previous.problem
        if previous
        else source.description
        if source
        else process.description,
        "expected_outcome": previous.expected_outcome if previous else process.purpose,
        "due_date": timezone.localdate() + timedelta(days=30),
    }
    if previous:
        initial.update(
            priority=previous.priority,
            priority_reason=previous.priority_reason,
            value_stream=previous.value_stream_id,
        )
    origin = None
    if request.GET.get("measurement"):
        origin = get_object_or_404(
            bpm.related(request.user, m.IndicatorMeasurement)
            .select_related("indicator")
            .filter(
                indicator__process=process,
                state=m.MeasurementState.APPROVED,
                period_end__lte=timezone.localdate(),
            ),
            pk=query_uuid(request, "measurement"),
        )
        initial.update(
            indicator=origin.indicator_id,
            target_value=origin.indicator.target_value,
            title=_("Improve %(indicator)s") % {"indicator": origin.indicator.name},
            problem=_("Measurement on %(date)s: %(actual)s; target: %(target)s.")
            % {
                "date": origin.period_end,
                "actual": origin.actual_value,
                "target": origin.indicator.target_value,
            },
            baseline_evidence=origin.notes,
        )
    current = open_cycle(request.user, process)
    if current and current != previous:
        messages.info(request, _("This process already has an open improvement cycle."))
        return redirect(cycle_url(current))
    operation = None
    if request.GET.get("workflow") and not origin:
        try:
            operation = (
                request.GET["workflow"],
                request.GET.get("measure", ""),
                date.fromisoformat(request.GET.get("start", "")),
                date.fromisoformat(request.GET.get("end", "")),
            )
        except ValueError as exc:
            raise Http404 from exc
        if process_execution.instrumented(operation[0]) is None:
            raise Http404
        try:
            evidence = process_execution.operational_origin(request.user, process, *operation)
        except ValidationError as exc:
            messages.error(request, "; ".join(exc.messages))
            return redirect("management:process-monitoring-detail", operation[0])
        initial.update(
            title=_("Improve %(process)s") % {"process": process.name},
            problem=process_execution.origin_text(evidence),
        )
    form = cycle_form(request.user, request.POST or None, instance=instance, initial=initial, create=True)
    if origin:
        form.fields["indicator"].disabled = True
    if request.method == "POST" and form.is_valid():
        from django.db import transaction

        try:
            with transaction.atomic():
                cycle = bpm.start(
                    request.user,
                    process,
                    **form.cleaned_data,
                    previous=previous,
                    origin_measurement=origin,
                    origin_operation=operation,
                )
                if source:
                    bpm.refer(
                        request.user, cycle, kind="project", target=source, reason=cycle.expected_outcome
                    )
        except ValidationError as exc:
            form.add_error(None, "; ".join(exc.messages))
        else:
            messages.success(request, _("Process improvement started."))
            return redirect(cycle_url(cycle))
    return render(
        request,
        "management/form.html",
        {
            "title": _("Start process improvement"),
            "form": form,
            "cancel_url": reverse("management:bpm-workspace", args=[pk]),
        },
    )


@login_required
@require_http_methods(["GET", "POST"])
def launch(request):
    if not has_action_capability(request.user, bpm.CAP, "create"):
        raise PermissionDenied
    source = get_object_or_404(
        bpm.related(request.user, bpm.target_model("project")), pk=query_uuid(request, "project")
    )
    form = type(
        "BPMProcess",
        (CommandForm,),
        {
            "process": forms.ModelChoiceField(
                label=_("Process to improve"), queryset=bpm.processes(request.user, "create")
            )
        },
    )(request.POST or None)
    if request.method == "POST" and form.is_valid():
        return redirect(
            reverse("management:bpm-start", args=[form.cleaned_data["process"].pk])
            + "?"
            + urlencode({"project": source.pk})
        )
    return render(
        request,
        "management/form.html",
        {
            "title": _("Start process improvement from project"),
            "form": form,
            "cancel_url": reverse("management:project-detail", args=[source.pk]),
        },
    )


@login_required
@require_http_methods(["GET", "POST"])
def edit(request, pk):
    cycle = get_object_or_404(bpm.visible(request.user), pk=pk)
    bpm.require(request.user, cycle)
    form = cycle_form(request.user, request.POST or None, instance=cycle)
    if request.method == "POST" and form.is_valid():
        try:
            values = form.cleaned_data.copy()
            bpm.update_analysis(request.user, cycle, version=values.pop("version"), values=values)
        except ValidationError as exc:
            form.add_error(None, "; ".join(exc.messages))
        else:
            messages.success(request, _("Process cycle updated."))
            return redirect(cycle_url(cycle))
    return render(
        request,
        "management/form.html",
        {"title": _("Analyze process improvement"), "form": form, "cancel_url": cycle_url(cycle)},
    )


def change_fields(*, required):
    """What creating a change from a cycle needs: its type, probability and window."""
    return {
        "change_type": forms.ModelChoiceField(
            label=_("Type of change"),
            queryset=m.ReferenceValue.objects.filter(kind="CHANGE_TYPE", active=True),
            required=required,
        ),
        "planned_start": forms.DateTimeField(
            label=_("Change window start"),
            required=required,
            widget=forms.DateTimeInput(attrs={"type": "datetime-local"}),
        ),
        "planned_end": forms.DateTimeField(
            label=_("Change window end"),
            required=required,
            widget=forms.DateTimeInput(attrs={"type": "datetime-local"}),
        ),
        "likelihood": forms.IntegerField(
            label=_("Probability (1–5)"), min_value=1, max_value=5, required=required
        ),
    }


def cycle_decision_form(actor, cycle, operation, data=None):
    form = decision_form(data, cycle=cycle, operation=operation)
    form.auto_id = f"id_{operation}_%s"
    form.fields["evidence"].required = True
    if operation == "verify" and cycle.indicator_id:
        measurements = bpm.related(actor, m.IndicatorMeasurement).filter(
            indicator=cycle.indicator, state="APPROVED"
        )
        if adopted := m.ProcessBaselineAdoption.objects.filter(revision=cycle.selected_id).first():
            measurements = measurements.filter(period_end__gte=timezone.localdate(adopted.created_at))
        form.fields["measurement"] = forms.ModelChoiceField(
            label=_("Approved measurement"),
            queryset=measurements,
            required=True,
        )
    return form


STAGES = (
    ("ANALYZE", gettext_lazy("Analyze current process")),
    ("DESIGN", gettext_lazy("Design future process")),
    ("IMPLEMENT", gettext_lazy("Implement")),
    ("MEASURE", gettext_lazy("Measure results")),
    ("CLOSED", gettext_lazy("Reviewed")),
)


def cycle_guidance(user, cycle, revisions, labels):
    """The cycle's one next action for this reader: what, by whom, and the link to do it."""
    url = cycle_url(cycle)
    # A deferred cycle stays at the stage it resumes to.
    current = cycle.resume_state if cycle.state == "DEFERRED" else cycle.state
    step = next((n for n, (state, _label) in enumerate(STAGES, 1) if state == current), 0)
    owner_acts = can_cycle_action(user, cycle, "update")
    result = {"step": step, "responsible": person_label(cycle.owner), "can_act": owner_acts}
    reviewer = _("an independent reviewer")
    if cycle.state in {"ANALYZE", "DESIGN"}:
        purpose = "AS_IS" if cycle.state == "ANALYZE" else "TO_BE"
        models = [r for r in revisions if r.purpose == purpose]
        if not cycle.light:
            edit_url = reverse("management:bpm-edit", args=[cycle.pk]) + "#id_analysis_section"
            missing = [
                Issue(text, url=edit_url)
                for text, value in (
                    (_("Record the analysis before submitting a model."), cycle.analysis),
                    (_("Record baseline performance or measurement gaps."), cycle.baseline_evidence),
                )
                if not value.strip()
            ]
            if missing:
                return result | {
                    "action": _("Record the analysis and baseline evidence"),
                    "pending": missing,
                    "analysis": True,
                }
        if review := next((r for r in models if r.state == "REVIEW"), None):
            decides = bpm.may_approve_model(user, review)
            return result | {
                "action": _("Review %(model)s") % {"model": labels[review.pk]},
                "responsible": reviewer,
                "can_act": decides,
                "viewer_decides": decides,
                "decide_url": reverse("management:bpm-model", args=[review.pk]),
            }
        pending = []
        if cycle.state == "DESIGN" and not cycle.light and not cycle.deliveries.exists():
            pending.append(
                Issue(_("Choose the implementation route before design approval."), url=url + "#delivery")
            )
        if draft := next((r for r in models if r.state == "DRAFT"), None):
            action = _("Complete %(model)s and submit it for independent review") % {
                "model": labels[draft.pk]
            }
        elif models:
            # Every model was decided: a new review starts from an alternative or revision.
            draft = max(models, key=lambda r: r.created_at)
            action = _("Create an alternative or revision of %(model)s") % {"model": labels[draft.pk]}
        else:
            return result | {"action": _("Prepare a process model revision"), "pending": pending}
        open_model = Issue(
            _("Open %(model)s") % {"model": labels[draft.pk]},
            url=reverse("management:bpm-model", args=[draft.pk]),
        )
        return result | {"action": action, "pending": [open_model, *pending]}
    if cycle.state == "IMPLEMENT":
        # The decider sees what was waived, and why, beside what still blocks (R4-PROC-01).
        waived = [
            _("Waived: %(kind)s — %(reason)s")
            % {"kind": bpm.LABELS[event.metadata["kind"]], "reason": event.metadata["reason"]}
            for event in bpm.waivers(cycle).values()
        ]
        # An executable version says what it will do on its model page, which whoever reads the cycle opens.
        review = []
        if m.ProcessDeployment.objects.filter(revision=cycle.selected_id).exists():
            item = Issue(
                _("Review what this process will do before adopting it"),
                url=reverse("management:bpm-model", args=[cycle.selected_id]) + "#run-summary",
            )
            item.linked = True
            review = [item]
        if bpm.cycle_requires_change(cycle):
            # A critical process goes live when its production stage is accepted (ITIL release).
            from governance.release_models import ItemVersion

            version = ItemVersion.objects.filter(process_revision=cycle.selected_id).first()
            route = (
                Issue(
                    _("Plan its release: a pilot stage, then production under a normal change"),
                    url=reverse("management:release-record", args=["versions", version.pk]),
                )
                if version
                else Issue(_("Register the version for release"), url=url + "#decision-register_version")
            )
            return result | {
                "action": _(
                    "Release the version: its production stage, accepted by the process owner, adopts it"
                ),
                "can_act": None,
                "pending": [route, *bpm.readiness(cycle, viewer=user, released=True), *review, *waived],
            }
        if issues := bpm.readiness(cycle, viewer=user):
            return result | {
                "action": _("Complete the delivery work required before adoption"),
                "responsible": None,
                "can_act": None,
                "pending": issues + review + waived,
            }
        decides = bpm.may_adopt(user, cycle)
        return result | {
            "action": _("Accept and adopt TO BE"),
            "can_act": decides,
            "viewer_decides": decides,
            "decide_url": url + "#decision-adopt",
            "operation": "adopt",
            "pending": review + waived,
        }
    if cycle.state == "MEASURE":
        decides = bpm.may_verify(user, cycle)
        return result | {
            "action": _("Record effectiveness review"),
            "responsible": reviewer,
            "can_act": decides,
            "viewer_decides": decides,
            "decide_url": url + "#decision-verify",
            "operation": "verify",
        }
    if cycle.state == "DEFERRED":
        return result | {
            "action": _("This improvement is deferred. Resume it to return to the previous stage.")
        }
    closing = {
        "CLOSED": _("Review the outcome and evidence. Start a follow-up when further improvement is needed."),
        "CANCELLED": _(
            "This improvement is cancelled. Its models, decisions and delivery history are preserved."
        ),
    }
    return result | {"action": closing[cycle.state], "responsible": None, "can_act": None}


def model_labels(revisions):
    """Number each purpose's models in creation order: "TO BE v2"."""
    labels = {}
    for purpose, label in bpm._PURPOSE_LABELS.items():
        for number, revision in enumerate(
            sorted((r for r in revisions if r.purpose == purpose), key=lambda r: r.created_at), 1
        ):
            labels[revision.pk] = f"{label} v{number}"
    return labels


@login_required
@require_http_methods(["GET", "POST"])
def detail(request, pk):
    cycle = get_object_or_404(bpm.visible(request.user), pk=pk)
    bpm.require(request.user, cycle, "read")
    operation = request.POST.get("operation") if request.method == "POST" else None
    form = cycle_decision_form(request.user, cycle, operation, request.POST or None)
    if request.method == "POST" and form.is_valid():
        try:
            bpm.transition(request.user, cycle, request.POST.get("operation"), **form.cleaned_data)
        except ValidationError as exc:
            form.add_error(None, exc.messages)  # each blocker its own item
        else:
            messages.success(request, _("Process cycle updated."))
            return redirect(cycle_url(cycle))
    followup = bpm.visible(request.user).filter(previous_cycle=cycle).first()
    # Past implementation (and not merely deferred), a referral still unresolved will not be done.
    finished = cycle.state not in bpm.ROUTING and cycle.state != "DEFERRED"
    rows = []
    events = bpm.referral_events(cycle)
    for row in cycle.deliveries.select_related("assignee", *bpm.BPM_TARGETS):
        allowed = (
            not row.target or bpm.related(request.user, type(row.target)).filter(pk=row.target.pk).exists()
        )
        rows.append(
            {
                "row": row,
                "label": bpm.LABELS[row.kind],
                "name": str(row.target)
                if row.target and allowed
                else _("Restricted record")
                if row.target
                else referral_status(row, cycle, events),
                "declined": bool(standing_decline(row, events)),
                "waived": bool(bpm.standing(row, events, bpm.WAIVED)),
                "url": bpm.target_url(row)
                if row.target and allowed
                else reverse("management:bpm-referral-detail", args=[row.pk])
                if row.assignee_id and not finished
                else "",
                "ready": bpm.delivery_ready(row) if allowed else None,
                "pending": not row.target,
                "restricted": bool(row.target) and not allowed,
            }
        )
    actions = []
    if cycle.state == "IMPLEMENT":
        actions += [
            ("adopt", _("Accept and adopt TO BE"), "execute"),
            ("redesign", _("Return to design"), "update"),
        ]
        if (
            bpm.cycle_requires_change(cycle)
            and not ProcessModelRevision.objects.filter(
                pk=cycle.selected_id, release_version__isnull=False
            ).exists()
        ):
            actions.append(("register_version", _("Register the version for release"), "update"))
    if cycle.state == "MEASURE":
        actions.append(("verify", _("Record effectiveness review"), "review"))
    if cycle.state in {"ANALYZE", "DESIGN", "IMPLEMENT"}:
        actions.append(("defer", _("Defer"), "update"))
    if cycle.state == "DEFERRED":
        actions.append(("resume", _("Resume"), "update"))
    if cycle.state not in bpm.TERMINAL:
        actions.append(("cancel", _("Cancel cycle"), "update"))
    rules = {"adopt": bpm.may_adopt, "verify": bpm.may_verify}
    actions = [
        (op, label)
        for op, label, cap in actions
        if (rules[op](request.user, cycle) if op in rules else can_cycle_action(request.user, cycle, cap))
    ]
    origin_visible = (
        cycle.origin_measurement_id
        and bpm.related(request.user, m.IndicatorMeasurement).filter(pk=cycle.origin_measurement_id).exists()
    )
    origin_operation = (
        process_execution.origin_text(cycle.origin_snapshot)
        if cycle.origin_snapshot.get("kind") == "operational"
        else ""
    )
    stream_visible = (
        cycle.value_stream_id
        and bpm.planning_value.visible(request.user, m.ValueStream).filter(pk=cycle.value_stream_id).exists()
    )
    revisions = list(cycle.revisions.all())
    labels = model_labels(revisions)
    adopted = set(
        m.ProcessBaselineAdoption.objects.filter(
            revision__in=revisions, revision__purpose="TO_BE"
        ).values_list("revision_id", flat=True)
    )
    # The operational baseline is this cycle's adopted model once adopted, else the one it started from.
    baseline = cycle.selected if cycle.selected_id in adopted else cycle.baseline
    next_action = cycle_guidance(request.user, cycle, revisions, labels)
    action_forms = [
        {
            "operation": op,
            "label": label,
            "form": form if operation == op else cycle_decision_form(request.user, cycle, op),
            "destructive": op in {"defer", "cancel"},
        }
        for op, label in actions
    ]

    return render(
        request,
        "management/bpm_cycle.html",
        {
            "cycle": cycle,
            "origin_visible": origin_visible,
            "origin_operation": origin_operation,
            "stream_visible": stream_visible,
            "readiness_areas": ProcessDelivery.ReadinessArea.choices,
            "models": [
                {
                    "revision": revision,
                    "label": labels[revision.pk],
                    "state": _("Adopted") if revision.pk in adopted else revision.get_state_display(),
                }
                for revision in semver_order(revisions)
            ],
            "baseline": baseline,
            "baseline_label": labels.get(baseline.pk, baseline.title) if baseline else "",
            "steps": [label for _state, label in STAGES],
            "next_action": next_action,
            "action_forms": action_forms,
            "deliveries": rows,
            "readiness_rows": [item for item in rows if item["row"].readiness_area],
            "form": form,
            "actions": actions,
            "can_edit": can_cycle_action(request.user, cycle, "update"),
            "followup": followup,
            "can_followup": followup is None
            and has_action_capability(request.user, bpm.CAP, "create", unit_id=str(cycle.unit_id))
            and not bpm.visible(request.user)
            .filter(process=cycle.process)
            .exclude(state__in=bpm.TERMINAL)
            .exclude(pk=cycle.pk)
            .exists()
            and (
                cycle.state in {"CLOSED", "CANCELLED"}
                or (
                    cycle.state == "IMPLEMENT"
                    and getattr(bpm.latest_baseline(cycle.process), "pk", None) != cycle.baseline_id
                )
            ),
            "can_route": cycle.state in bpm.ROUTING,
            "finished": finished,
            "designing": cycle.state in {"ANALYZE", "DESIGN"},
            "kinds": {
                kind: label
                for kind, label in bpm.LABELS.items()
                if kind not in {"improvement", "task", "project", "change"}
            },
            "history": name_referral_steps(
                cycle_history(cycle), {str(item["row"].pk): item for item in rows}, labels
            ),
        },
    )


@login_required
@require_http_methods(["GET", "POST"])
def referral(request, pk, kind):
    cycle = get_object_or_404(bpm.visible(request.user), pk=pk)
    bpm.require(request.user, cycle)
    if kind not in bpm.BPM_TARGETS:
        raise Http404
    pending = (
        get_object_or_404(cycle.deliveries, pk=query_uuid(request, "referral"), kind=kind)
        if request.GET.get("referral")
        else None
    )
    fields = {
        "mode": forms.ChoiceField(
            label=_("Delivery route"),
            choices=[
                ("link", _("Link existing")),
                ("create", _("Create with cycle context")),
                ("pending", _("Request referral to the manager in charge")),
            ],
        ),
        "target": target_field(request.user, kind, required=False),
        "reason": forms.CharField(
            label=_("Expected contribution"),
            initial=pending.reason if pending else cycle.expected_outcome,
            widget=forms.Textarea(attrs={"rows": 3}),
        ),
        "required": forms.BooleanField(
            label=_("Required before adoption"),
            initial=pending.required if pending else kind not in bpm.CONTEXT,
            required=False,
        ),
        "referral_key": forms.CharField(
            widget=forms.HiddenInput,
            required=False,
            initial=f"{kind}:{uuid4()}"
            if request.GET.get("new")
            or cycle.deliveries.filter(key=f"{kind}:primary").exclude(**{kind: None}).exists()
            else f"{kind}:primary",
        ),
    }
    if kind in {"task", "project", "change", "stage", "transition", "handover", "improvement"}:
        area = request.GET.get("area", "")
        if area and area not in ProcessDelivery.ReadinessArea.values:
            raise Http404
        fields["readiness_area"] = forms.ChoiceField(
            label=_("Operational readiness area"),
            required=False,
            choices=[("", _("General delivery")), *ProcessDelivery.ReadinessArea.choices],
            initial=pending.readiness_area if pending else area,
            disabled=bool(pending and cycle.state == "IMPLEMENT"),
        )
        if area and not pending:
            fields["referral_key"].initial = f"{kind}:{area}:{uuid4()}"
    if kind in {"project", "program"}:
        fields["title"] = forms.CharField(
            label=_("Initiative name"), initial=cycle.title, max_length=220, required=False
        )
    can_create = kind in bpm.REFERRAL_CAPABILITIES and has_action_capability(
        request.user, bpm.REFERRAL_CAPABILITIES[kind], "create", unit_id=str(cycle.unit_id)
    )
    if not can_create:
        fields["mode"].choices = [
            ("link", _("Link existing")),
            ("pending", _("Request referral to the manager in charge")),
        ]
    if kind in bpm.REFERRAL_CAPABILITIES and kind != "improvement":
        candidates = bpm.referral_candidates(cycle, kind)
        if candidates.exists():
            fields["assignee"] = forms.ModelChoiceField(
                label=_("Destination manager"),
                queryset=candidates,
                required=False,
                initial=pending.assignee_id if pending else None,
                help_text=_("For a referral request: they get a task to create, link or decline the record."),
            )
            fields["assignee"].label_from_instance = picker_label
        else:
            fields["mode"].choices = [choice for choice in fields["mode"].choices if choice[0] != "pending"]
            fields["mode"].help_text = _(
                "No one in the cycle unit can create this record: link an existing one or create it yourself."
            )
    else:
        fields["mode"].choices = [choice for choice in fields["mode"].choices if choice[0] != "pending"]
    initial = {"mode": "create" if can_create else "link"}
    if pending and cycle.state == "IMPLEMENT":
        for field in ("reason", "required"):
            fields[field].disabled = True
    if kind == "change":
        fields.update(change_fields(required=False))
    # Each route shows only what it uses (app.js data-hides-fields, "value:name" entries).
    change = [
        name for name in ("change_type", "planned_start", "planned_end", "likelihood") if name in fields
    ]
    hidden = {
        "link": ["assignee", "title", *change],
        "create": ["target", "assignee"],
        "pending": ["target", *change],
    }
    fields["mode"].widget.attrs["data-hides-fields"] = " ".join(
        f"{mode}:{name}" for mode, names in hidden.items() for name in names if name in fields
    )
    fields["field_presentation"] = {
        "target": {"required_when": "mode=link"},
        "assignee": {"required_when": "mode=pending"},
        **{name: {"required_when": "mode=create"} for name in change},
    }
    form = type("BPMReferral", (CommandForm,), fields)(request.POST or None, initial=initial)
    if request.method == "POST" and form.is_valid():
        data = form.cleaned_data.copy()
        mode = data.pop("mode")
        key = data.pop("referral_key") or None
        values = {
            name: data.pop(name)
            for name in ("change_type", "planned_start", "planned_end", "likelihood")
            if name in data
        }
        if "title" in data:
            values["title"] = data.pop("title") or cycle.title
        if mode == "link" and not data["target"]:
            form.add_error("target", _("Select an existing record."))
        elif mode == "pending" and "assignee" in data and not data["assignee"]:
            form.add_error("assignee", _("Choose who receives the referral."))
        elif mode == "create" and kind == "change" and any(value is None for value in values.values()):
            form.add_error(None, _("Provide the change type, probability and execution window."))
        else:
            if mode != "link":
                data["target"] = None
            if mode != "pending":
                data.pop("assignee", None)
            from django.db import transaction

            try:
                with transaction.atomic():
                    delivery = bpm.refer(
                        request.user,
                        cycle,
                        kind=kind,
                        create=mode == "create",
                        values=values,
                        key=pending.key if pending else key if mode != "link" else None,
                        **data,
                    )
            except ValidationError as exc:
                form.add_error(None, "; ".join(exc.messages))
            else:
                messages.success(request, _("Referral recorded."))
                if kind == "demand" and delivery.demand_id:
                    from governance.services.planning_value import restricted_triage_blocked, visible_demands

                    if visible_demands(request.user).filter(
                        pk=delivery.demand_id
                    ).exists() and restricted_triage_blocked(delivery.demand):
                        messages.warning(
                            request,
                            _(
                                "The demand remains restricted and the planning coordination cannot read it. Open the demand to review its owner and visibility."
                            ),
                        )
                return redirect(cycle_url(cycle))
    return render(
        request,
        "management/form.html",
        {
            "title": _("Route process work: %(kind)s") % {"kind": bpm.LABELS[kind]},
            "form": form,
            "cancel_url": cycle_url(cycle),
        },
    )


def referral_forms(actor, row, data=None, operation=None):
    """The destination manager's choices: create the record, link an existing one, or decline."""
    cycle, kind = row.cycle, row.kind
    fields = {
        "create": change_fields(required=True)
        if kind == "change"
        else {
            "title": forms.CharField(
                label=_("Initiative name") if kind in {"project", "program"} else _("Title"),
                initial=row.title or (bpm.contribution_title(row.reason) if kind == "task" else cycle.title),
                max_length=220,
            )
        },
        "link": {"target": target_field(actor, kind)},
        "decline": {
            "reason": forms.CharField(
                label=_("Why you decline it"),
                help_text=_("The cycle owner reads this and chooses another route."),
                widget=forms.Textarea(attrs={"rows": 3}),
            )
        },
    }
    if not bpm.waits_for(actor, row):
        fields = {}
    elif not bpm.can_fulfil(actor, row):
        fields = {"decline": fields["decline"]}  # no longer able to create it: hand it back
    built = {}
    for op, op_fields in fields.items():
        form = type("BPMReferralFulfil", (CommandForm,), op_fields)(data if op == operation else None)
        form.auto_id = f"id_{op}_%s"
        built[op] = form
    return built


def was_referred_to(user, row):
    """The referral's task is or was this user's, though the referral may since have moved on."""
    from work.models import Task

    return Task.objects.filter(
        source_type=row._meta.label_lower, source_object_id=str(row.pk), assignee=user
    ).exists()


def stale_submit(request, row):
    """A submit from a page the referral has since moved on from: say where it stands now."""
    row.refresh_from_db()
    row.cycle.refresh_from_db(fields=["state"])
    if row.cycle.state == "DEFERRED":
        messages.info(request, _("On hold until the improvement cycle resumes."))
        return redirect("management:bpm-referral-detail", pk=row.pk)
    messages.info(request, _("This referral was already handled."))
    return redirect(bpm.target_url(row) or "management:task-list")


@login_required
@require_http_methods(["GET", "POST"])
def referral_detail(request, pk):
    bpm.architecture.require_module("processes")
    row = get_object_or_404(
        ProcessDelivery.objects.select_related("cycle__process", "cycle__owner", "created_by", "assignee"),
        pk=pk,
    )
    cycle = row.cycle
    cycle_visible = bpm.can_read_cycle(request.user, cycle)
    operation = request.POST.get("operation") if request.method == "POST" else None
    choices = referral_forms(request.user, row, request.POST or None, operation)
    form = choices.get(operation)
    if (
        operation
        and form is None
        and not bpm.waits_for(request.user, row)
        and was_referred_to(request.user, row)
    ):
        return stale_submit(request, row)  # e.g. a second submit after the first one handled it
    # Its destination manager reads the referral without managing (or seeing) the cycle,
    # and still does once they fulfilled or declined it (R3-PROC-06).
    if row.assignee_id != request.user.pk and not cycle_visible and not was_referred_to(request.user, row):
        raise Http404
    if form is not None and form.is_valid():
        try:
            if operation == "decline":
                bpm.decline_referral(request.user, row, form.cleaned_data["reason"])
            else:
                row = bpm.fulfil_referral(
                    request.user,
                    row,
                    target=form.cleaned_data.get("target"),
                    values=form.cleaned_data if operation == "create" else None,
                )
        except PermissionDenied as exc:
            row.refresh_from_db()
            row.cycle.refresh_from_db(fields=["state"])
            if not bpm.waits_for(request.user, row):
                return stale_submit(request, row)  # handled or paused meanwhile by another submit
            form.add_error(None, str(exc))  # a real refusal: the referral stays with them
        except ValidationError as exc:
            form.add_error(None, "; ".join(exc.messages))
        else:
            if operation == "decline":
                messages.success(request, _("Referral declined. The cycle owner was told why."))
                return redirect("management:task-list")
            messages.success(request, _("Referral fulfilled."))
            return redirect(bpm.target_url(row) or reverse("management:bpm-referral-detail", args=[row.pk]))
    target = row.target
    allowed = target is not None and bpm.related(request.user, type(target)).filter(pk=target.pk).exists()
    events = bpm.referral_events(cycle)
    handled = events.get(str(row.pk))
    return render(
        request,
        "management/bpm_referral.html",
        {
            "row": row,
            "cycle": cycle,
            "fulfilled_by_you": bool(
                target
                and handled
                and handled.action == "WORKFLOW_BPM_REFERRAL_FULFILLED"
                and handled.actor_id == request.user.pk
            ),
            "status": referral_status(row, cycle, events),
            "title": _("Process referral: %(kind)s") % {"kind": bpm.LABELS[row.kind]},
            "cycle_visible": cycle_visible,
            "target_name": str(target) if allowed else _("Restricted record") if target else "",
            "target_url": bpm.target_url(row) if allowed else "",
            "create_form": choices.get("create"),
            "link_form": choices.get("link"),
            "decline_form": choices.get("decline"),
        },
    )


@login_required
@require_http_methods(["POST"])
def referral_waive(request, pk):
    """The cycle accepts a decline: the delivery stops blocking adoption (R4-PROC-01)."""
    row = get_object_or_404(ProcessDelivery.objects.filter(cycle__in=bpm.visible(request.user)), pk=pk)
    try:
        bpm.waive_referral(request.user, row, request.POST.get("reason", ""))
    except ValidationError as exc:
        messages.error(request, "; ".join(exc.messages))
    else:
        messages.success(request, _("Delivery waived. It no longer blocks adoption."))
    return redirect(cycle_url(row.cycle) + "#delivery")


def model_check(revision):
    """(graph, problems) of an executable TO BE model as approval compiles it, each problem naming its
    element; (None, None) for another."""
    if revision.purpose != "TO_BE" or not bpms_compile.is_executable(revision.xml):
        return None, None
    cycle = revision.cycle
    return bpms_compile.compiled(
        revision.xml, unit=cycle.unit, owner=cycle.process.owner, process_id=cycle.process_id
    )


def model_problems(revision):
    """What approval would refuse in an executable TO BE model, each naming its element; None for another."""
    return model_check(revision)[1]


@login_required
@require_http_methods(["GET", "POST"])
def model(request, pk):
    from governance.management_views.process_steps import current_draft

    revision = get_object_or_404(
        ProcessModelRevision.objects.filter(cycle__in=bpm.visible(request.user)), pk=pk
    )
    cycle = revision.cycle
    bpm.require(request.user, cycle, "read")
    form = decision_form(request.POST or None, revision=revision)
    if revision.purpose == "TO_BE" and revision.state == "DRAFT":
        form.fields["solution"] = forms.ModelChoiceField(
            label=_("Planning alternative (optional)"),
            required=False,
            queryset=bpm.related(request.user, m.PlanningSolutionOption)
            .filter(demand__bpm_deliveries__cycle=cycle)
            .distinct(),
            initial=revision.solution_id,
        )
    if request.method == "POST" and form.is_valid():
        try:
            operation = request.POST.get("operation")
            if operation == "unlink":
                try:
                    reference_id = UUID(request.POST.get("reference", ""))
                except ValueError as exc:
                    raise Http404 from exc
                reference = get_object_or_404(revision.element_references, pk=reference_id)
                bpm.unlink_element(request.user, revision, reference.pk, form.cleaned_data["version"])
                messages.success(request, _("Element link removed."))
                return redirect("management:bpm-model", pk=pk)
            if operation == "derive":
                new = bpm.create_revision(request.user, cycle, revision.purpose, parent=revision)
                messages.success(request, _("New model revision created."))
                return redirect("management:bpm-model", pk=new.pk)
            bpm.model_decision(request.user, revision, operation, **form.cleaned_data)
        except ValidationError as exc:
            form.add_error(None, exc.messages)  # each problem its own item
        else:
            messages.success(request, _("Decision recorded."))
            return redirect(cycle_url(cycle))
    editable = (
        revision.state == "DRAFT"
        and cycle.state in {"ANALYZE", "DESIGN"}
        and can_cycle_action(request.user, cycle, "update")
    )
    authors = bpm.model_authors(revision)
    submission = (
        AuditEvent.objects.filter(
            object_type="governance.processcycle",
            object_id=str(cycle.pk),
            action="WORKFLOW_BPM_MODEL_SUBMIT",
            metadata__revision=str(revision.pk),
        )
        .select_related("actor")
        .order_by("-occurred_at")
        .first()
    )
    if submission and not (submission.metadata or {}).get("evidence", "").strip():
        submission = None
    needs_analysis = (
        cycle.state in {"ANALYZE", "DESIGN"}
        and not cycle.light
        and not (cycle.analysis.strip() and cycle.baseline_evidence.strip())
    )
    can_approve = (
        revision.state == "REVIEW"
        and cycle.state in {"ANALYZE", "DESIGN"}
        and can_cycle_action(request.user, cycle, "approve")
        and request.user.pk not in authors
    )
    can_return = (
        revision.state == "REVIEW"
        and cycle.state in {"ANALYZE", "DESIGN"}
        and can_cycle_action(request.user, cycle, "review")
        and request.user.pk not in authors
    )
    comparison = cycle.baseline if revision.purpose == "TO_BE" else None
    # What an executable TO BE will do, from its deployment once approved, else as approval would compile
    # it; a model that does not compile shows its problems instead, on the diagram and in a list.
    deployment = m.ProcessDeployment.objects.filter(revision=revision).first()
    graph, problems = (deployment.graph, None) if deployment else model_check(revision)
    run_summary = bpms_summary.describe(graph, unit=cycle.unit) if graph and not problems else None
    outline = [{**row, "kind": bpms_summary.kind_text(row["kind"])} for row in bpm.parse_xml(revision.xml)]
    element_links = []
    for link in revision.element_references.select_related("delivery"):
        target = link.delivery.target
        allowed = target and bpm.related(request.user, type(target)).filter(pk=target.pk).exists()
        element_links.append(
            {
                "id": link.pk,
                "element": bpmn_ids.display_code(cycle.process, link.element_id),
                "name": str(target) if allowed else _("Restricted or pending context"),
                "url": bpm.target_url(link.delivery) if allowed else "",
            }
        )
    return render(
        request,
        "management/bpm_model.html",
        {
            "revision": revision,
            "cycle": cycle,
            "form": form,
            "editable": editable,
            "can_export": can_cycle_action(request.user, cycle, "export"),
            "submission": submission,
            "needs_analysis": needs_analysis,
            "can_approve": can_approve,
            "can_return": can_return,
            "can_derive": cycle.state == "DESIGN"
            and revision.purpose == "TO_BE"
            and can_cycle_action(request.user, cycle, "update"),
            "outline": outline,
            "executable": bpms_compile.is_executable(revision.xml),
            "deployment": deployment,
            "editor_texts": editor_texts() if editable else {},
            "element_links": element_links,
            "problems": problems,
            "run_summary": run_summary,
            # A draft that is a list of steps can also be edited on the process's steps page.
            "steps_url": reverse("management:process-steps", args=[cycle.process_id])
            if editable
            and revision.purpose == "TO_BE"
            and current_draft(request.user, cycle.process) == revision  # the draft the steps page edits
            and not bpm_steps.steps_from_xml(revision.xml)[2]
            else "",
            "editor_config": {
                "xml": revision.xml,
                "version": revision.version,
                "semver": revision.semver,
                "editable": editable,
                "url": reverse("management:bpm-model-data", args=[pk]),
                "baseline": comparison.xml if comparison else None,
                "next_seq": cycle.process.next_element_seq,
                "process_code": cycle.process.code,
                "purpose": revision.purpose,
                "prefixes": bpmn_ids.PREFIXES,
                "choices": execution_choices(request.user, cycle.process) if editable else {},
                "problems": problems or [],
            },
        },
    )


@login_required
@require_http_methods(["GET", "POST"])
def element_link(request, pk):
    revision = get_object_or_404(
        ProcessModelRevision.objects.filter(cycle__in=bpm.visible(request.user)), pk=pk
    )
    bpm.require(request.user, revision.cycle)
    candidates = [
        row
        for row in revision.cycle.deliveries.select_related(*bpm.BPM_TARGETS)
        if row.target and bpm.related(request.user, type(row.target)).filter(pk=row.target.pk).exists()
    ]
    form = type(
        "BPMElementContext",
        (CommandForm,),
        {
            "element_id": forms.ChoiceField(
                label=_("Process element"),
                choices=[(e["id"], e["name"] or e["id"]) for e in bpm.parse_xml(revision.xml)],
            ),
            "delivery": forms.ModelChoiceField(
                label=_("Linked practice, control, indicator or delivery"),
                queryset=m.ProcessDelivery.objects.filter(pk__in=[row.pk for row in candidates]),
            ),
        },
    )(request.POST or None, initial={"element_id": request.GET.get("element")})
    form.fields["delivery"].label_from_instance = lambda row: f"{bpm.LABELS[row.kind]} · {row.target}"
    if request.method == "POST" and form.is_valid():
        try:
            bpm.link_element(request.user, revision, **form.cleaned_data)
        except ValidationError as exc:
            form.add_error(None, "; ".join(exc.messages))
        else:
            messages.success(request, _("Element linked."))
            return redirect("management:bpm-model", pk=pk)
    return render(
        request,
        "management/form.html",
        {
            "title": _("Link process element to existing context"),
            "form": form,
            "cancel_url": reverse("management:bpm-model", args=[pk]),
        },
    )


@login_required
@require_http_methods(["GET", "POST"])
def model_data(request, pk):
    revision = get_object_or_404(
        ProcessModelRevision.objects.filter(cycle__in=bpm.visible(request.user)), pk=pk
    )
    bpm.require(request.user, revision.cycle, "export" if request.method == "GET" else "update")
    if request.method == "GET":
        response = HttpResponse(revision.xml, content_type="application/xml")
        response["Content-Disposition"] = f'attachment; filename="process-{revision.pk}.bpmn"'
        response["X-Content-Type-Options"] = "nosniff"
        response["Cache-Control"] = "private, no-store"
        return response
    try:
        data = json.loads(request.body)
        if (
            not isinstance(data, dict)
            or not isinstance(data.get("version"), int)
            or isinstance(data.get("version"), bool)
        ):
            raise ValueError
        steps = revision.purpose == "TO_BE" and not bpm_steps.steps_from_xml(revision.xml)[2]
        revision = bpm.save_revision(request.user, revision, xml=data.get("xml"), version=data["version"])
    except (ValueError, UnicodeError):
        return JsonResponse({"error": _("Invalid model request.")}, status=400)
    except ValidationError as exc:
        return JsonResponse({"error": "; ".join(exc.messages)}, status=409)
    result = {
        "version": revision.version,
        "semver": revision.semver,
        "digest": revision.digest,
        "problems": model_problems(revision),  # the draft is saved with them
    }
    if steps and bpm_steps.steps_from_xml(revision.xml)[2]:  # saved all the same
        result["notice"] = _("The model is no longer a list of steps: from now on it is edited here.")
    if revision.xml != data["xml"]:
        result["xml"] = revision.xml  # the server coded new or retyped elements: the editor reloads it
    return JsonResponse(result)
