"""Readable labels and before/after differences for audit events."""

from __future__ import annotations

import json
import re
from urllib.parse import urlencode

from django.apps import apps
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.db import models
from django.db.models import Q
from django.urls import NoReverseMatch, reverse
from django.utils.text import capfirst
from django.utils.translation import gettext, gettext_lazy, pgettext_lazy

# Whole codes whose last word alone would mislead.
ACTION_LABELS = {
    "WORKFLOW_CORRECTION_PROPOSAL": gettext_lazy("Proposed corrective action"),
    "WORKFLOW_SOLUTION_SELECTION_INHERITED": pgettext_lazy(
        "audit action", "Solution choice inherited unchanged from the previous version"
    ),
    "WORKFLOW_SOLUTION_DERIVED": pgettext_lazy("audit action", "Solution detailed from the strategic plan"),
    "AUTH_LOGIN": pgettext_lazy("audit action", "Signed in"),
    "LOGIN": pgettext_lazy("audit action", "Signed in"),
    "AUTH_LOGOUT": pgettext_lazy("audit action", "Signed out"),
    "LOGOUT": pgettext_lazy("audit action", "Signed out"),
    "AUTH_LOGIN_FAILED": pgettext_lazy("audit action", "Sign-in failed"),
    "EMAIL_SERVICE_TESTED": pgettext_lazy("audit action", "Test e-mail sent"),
    "COMMENT_ADDED": pgettext_lazy("audit action", "Comment added"),
    "ARTIFACT_INTEGRITY_FAILED": pgettext_lazy("audit action", "Integrity check failed"),
    "COMPLIANCE_CAMPAIGN_CLOSED_WITH_OPEN_ITEMS": pgettext_lazy("audit action", "Closed with open items"),
    "EXTERNAL_EXECUTION_WITHOUT_PLANNING": pgettext_lazy("audit action", "Executed without planning"),
    "M2M_ADD": pgettext_lazy("audit action", "Link added"),
    "M2M_REMOVE": pgettext_lazy("audit action", "Link removed"),
    "M2M_CLEAR": pgettext_lazy("audit action", "Links cleared"),
    "WORKFLOW_LINK_CONTROLS": pgettext_lazy("audit action", "Controls linked"),
    "WORKFLOW_ACTION_IN_PROGRESS": pgettext_lazy("audit action", "Started"),
    "WORKFLOW_EXTENSION_REQUEST": pgettext_lazy("audit action", "Extension requested"),
    "WORKFLOW_EXTENSION_APPROVE": pgettext_lazy("audit action", "Extension approved"),
    "WORKFLOW_EXTENSION_REJECT": pgettext_lazy("audit action", "Extension rejected"),
    "WORKFLOW_RISK_ACCEPTANCE_RETURNED": pgettext_lazy("audit action", "Acceptance returned"),
    "WORKFLOW_TREATMENT_SENT": pgettext_lazy("audit action", "Treatment sent for decision"),
    "WORKFLOW_BPM_STARTED": pgettext_lazy("audit action", "Improvement started"),
    "WORKFLOW_BPM_ANALYSIS_UPDATED": pgettext_lazy("audit action", "Analysis updated"),
    "WORKFLOW_BPM_MODEL_CREATED": pgettext_lazy("audit action", "Model created"),
    "WORKFLOW_BPM_MODEL_SAVED": pgettext_lazy("audit action", "Model saved"),
    "WORKFLOW_BPM_MODEL_SUBMIT": pgettext_lazy("audit action", "Model submitted for review"),
    "WORKFLOW_BPM_MODEL_APPROVE": pgettext_lazy("audit action", "Model approved"),
    "WORKFLOW_BPM_MODEL_RETURN": pgettext_lazy("audit action", "Model returned"),
    "WORKFLOW_BPM_REFERRED": pgettext_lazy("audit action", "Delivery routed"),
    "WORKFLOW_BPM_REFERRAL_FULFILLED": pgettext_lazy("audit action", "Referral fulfilled"),
    "WORKFLOW_BPM_REFERRAL_DECLINED": pgettext_lazy("audit action", "Referral declined"),
    "WORKFLOW_BPM_REFERRAL_WAIVED": pgettext_lazy("audit action", "Delivery waived"),
    "WORKFLOW_BPM_ELEMENT_LINKED": pgettext_lazy("audit action", "Element linked"),
    "WORKFLOW_BPM_ELEMENT_UNLINKED": pgettext_lazy("audit action", "Element link removed"),
    "WORKFLOW_BPM_ADOPT": pgettext_lazy("audit action", "Adoption accepted"),
    "WORKFLOW_BPM_VERIFY": pgettext_lazy("audit action", "Effectiveness reviewed"),
    "WORKFLOW_BPM_REDESIGN": pgettext_lazy("audit action", "Returned to design"),
    "WORKFLOW_BPM_DEFER": pgettext_lazy("audit action", "Deferred"),
    "WORKFLOW_BPM_RESUME": pgettext_lazy("audit action", "Resumed"),
    "WORKFLOW_BPM_CANCEL": pgettext_lazy("audit action", "Cycle cancelled"),
    "WORKFLOW_BPM_CREATED": pgettext_lazy("audit action", "Delivery record created"),
    "WORKFLOW_TREATMENT_RETURNED": pgettext_lazy("audit action", "External decision recorded"),
    "WORKFLOW_START_TREATMENT": pgettext_lazy("audit action", "Treatment started"),
    "WORKFLOW_RECORD_ACTION": pgettext_lazy("audit action", "Action recorded"),
    "WORKFLOW_CREATE_TASK": pgettext_lazy("audit action", "Execution task created"),
    "WORKFLOW_CONTINUITY_DEVIATION": pgettext_lazy(
        "audit action", "Opened for a continuity exercise deviation"
    ),
    "WORKFLOW_RENEWAL_PLANNING_REQUESTED": pgettext_lazy("audit action", "Renewal planning requested"),
    "WORKFLOW_BPMS_INCIDENT_RETRIED": pgettext_lazy("audit action", "Incident retried"),
    "WORKFLOW_BPMS_INCIDENT_RESOLVED": pgettext_lazy("audit action", "Incident resolved"),
    "WORKFLOW_BPMS_MESSAGE_ACCEPTED": pgettext_lazy("audit action", "Message accepted"),
    "WORKFLOW_BPMS_VARIABLE_CORRECTED": pgettext_lazy("audit action", "Variable corrected"),
    "WORKFLOW_BPMS_RESPONSIBILITY_CHANGED": pgettext_lazy("audit action", "Responsibility changed"),
    "WORKFLOW_BPMS_INSTANCE_SUSPENDED": pgettext_lazy("audit action", "Suspended"),
    "WORKFLOW_BPMS_INSTANCE_RESUMED": pgettext_lazy("audit action", "Resumed"),
    "WORKFLOW_BPMS_TASK_CREATED": pgettext_lazy("audit action", "Created by a process"),
    "WORKFLOW_BPMS_EFFECT": pgettext_lazy("audit action", "Module action run"),
    "WORKFLOW_BPMS_PROJECT_USE_CHANGED": pgettext_lazy("audit action", "Availability for projects changed"),
    "WORKFLOW_BPMS_CONNECTOR_SECRET_CHANGED": pgettext_lazy("audit action", "Connector secret changed"),
    "SETTINGS.MCP_ACCESS.TOGGLED": pgettext_lazy("audit action", "MCP access toggled"),
    "SETTINGS.USER.PASSWORD_CHANGED": pgettext_lazy("audit action", "Password changed"),
}

# The last word of a code (PLANNING_NEEDS_CLOSE, settings.user.created...) names what happened;
# the event's object type says to what.
_CREATED = pgettext_lazy("audit action", "Created")
_UPDATED = pgettext_lazy("audit action", "Updated")
_SAVED = pgettext_lazy("audit action", "Saved")
_REMOVED = pgettext_lazy("audit action", "Removed")
_APPROVED = pgettext_lazy("audit action", "Approved")
_CLOSED = pgettext_lazy("audit action", "Closed")
_ACTIVATED = pgettext_lazy("audit action", "Activated")
_DEACTIVATED = pgettext_lazy("audit action", "Deactivated")
_REVISED = pgettext_lazy("audit action", "Revised")
VERB_LABELS = {
    "CREATE": _CREATED,
    "CREATED": _CREATED,
    "INITIALIZE": _CREATED,
    "REGISTER": _CREATED,
    "UPDATE": _UPDATED,
    "UPDATED": _UPDATED,
    "SAVE": _SAVED,
    "SAVED": _SAVED,
    "DELETE": _REMOVED,
    "DELETED": _REMOVED,
    "REMOVE": _REMOVED,
    "REMOVED": _REMOVED,
    "APPROVE": _APPROVED,
    "APPROVED": _APPROVED,
    "SUBMIT": pgettext_lazy("audit action", "Submitted"),
    "RETURN": pgettext_lazy("audit action", "Returned"),
    "REJECT": pgettext_lazy("audit action", "Rejected"),
    "SEND": pgettext_lazy("audit action", "Sent"),
    "REASSIGN": pgettext_lazy("audit action", "Reassigned"),
    "EDIT": pgettext_lazy("audit action", "Edited"),
    "CANCEL": pgettext_lazy("audit action", "Cancelled"),
    "WITHDRAW": pgettext_lazy("audit action", "Withdrawn"),
    "DISCARD": pgettext_lazy("audit action", "Discarded"),
    "REVOKE": pgettext_lazy("audit action", "Revoked"),
    "VALIDATE": pgettext_lazy("audit action", "Validated"),
    "VERIFY": pgettext_lazy("audit action", "Verified"),
    "VERIFIED": pgettext_lazy("audit action", "Verified"),
    "CONFIRMED": pgettext_lazy("audit action", "Confirmed"),
    "ACCEPTED": pgettext_lazy("audit action", "Accepted"),
    "OPEN": pgettext_lazy("audit action", "Opened"),
    "CLOSE": _CLOSED,
    "CLOSED": _CLOSED,
    "COMPLETED": pgettext_lazy("audit action", "Completed"),
    "CANCELLED": pgettext_lazy("audit action", "Cancelled"),
    "REVISE": _REVISED,
    "REPLANNED": _REVISED,
    "CONSOLIDATE": pgettext_lazy("audit action", "Consolidated"),
    "CARRY": pgettext_lazy("audit action", "Carried over"),
    "SCORE": pgettext_lazy("audit action", "Scored"),
    "ASSESSED": pgettext_lazy("audit action", "Assessed"),
    "STARTED": pgettext_lazy("audit action", "Started"),
    "SCHEDULED": pgettext_lazy("audit action", "Scheduled"),
    "PUBLISH": pgettext_lazy("audit action", "Published"),
    "ARCHIVED": pgettext_lazy("audit action", "Archived"),
    "RETIRED": pgettext_lazy("audit action", "Retired"),
    "SUPERSEDED": pgettext_lazy("audit action", "Superseded"),
    "ACTIVATE": _ACTIVATED,
    "ACTIVATED": _ACTIVATED,
    "DEACTIVATE": _DEACTIVATED,
    "DEACTIVATED": _DEACTIVATED,
    "VACATED": pgettext_lazy("audit action", "Vacated"),
    "CLONED": pgettext_lazy("audit action", "Duplicated"),
    "LINKED": pgettext_lazy("audit action", "Linked"),
    "RECONCILED": pgettext_lazy("audit action", "Reconciled"),
    "APPLIED": pgettext_lazy("audit action", "Applied"),
    "CONFIGURED": pgettext_lazy("audit action", "Configured"),
    "ENROLLED": pgettext_lazy("audit action", "Enrolled"),
    "RESET": pgettext_lazy("audit action", "Reset"),
    "IMPORTED": pgettext_lazy("audit action", "Imported"),
    "UPLOAD": pgettext_lazy("audit action", "File attached"),
    "DOWNLOAD": pgettext_lazy("audit action", "Downloaded"),
    "EXPORT": pgettext_lazy("audit action", "Exported"),
    "DEPLOY": pgettext_lazy("audit action", "Deployed"),
    "ROLLBACK": pgettext_lazy("audit action", "Rolled back"),
    "RETRY": pgettext_lazy("audit action", "Retried"),
    "CONTRACTED": pgettext_lazy("audit action", "Contracted"),
}


SOURCE_LABELS = {
    "WEB": gettext_lazy("Web interface"),
    "API": "API",
    "SYSTEM": gettext_lazy("System"),
    "CONTRACTS": gettext_lazy("Contract import"),
}


def source_label(code: str) -> str:
    """Words for the channel an audited operation came from; unknown codes are shown as stored."""
    return str(SOURCE_LABELS.get(code, code))


def action_label(action: str, metadata=None) -> str:
    """Turn a stored action code (e.g. WORKFLOW_APPROVE) into words for people.

    An external decision also says its outcome, kept in the event ``metadata``.
    """
    if not action:
        return ""
    code = action.upper()
    if code in ACTION_LABELS:
        label = str(ACTION_LABELS[code])
        outcome = metadata.get("outcome") if isinstance(metadata, dict) else None
        if code == "WORKFLOW_TREATMENT_RETURNED" and outcome:
            from governance.models import RiskTreatmentReferral

            choices = dict(RiskTreatmentReferral._meta.get_field("outcome").flatchoices)
            label = f"{label} · {choices.get(outcome, outcome)}"
        return label
    verb = re.split(r"[_.]", code)[-1]
    if verb in VERB_LABELS:
        return str(VERB_LABELS[verb])
    words = code.removeprefix("WORKFLOW_").replace("_", " ").replace(".", " ").strip().lower()
    return words[:1].upper() + words[1:]


def event_action_label(event) -> str:
    """The event's action in words; a change of status names the states it moved between."""
    if event.action.upper() == "UPDATE" and isinstance(event.before, dict) and isinstance(event.after, dict):
        # Some records keep their status in a "state" field (control assessments, campaigns...).
        for name in ("status", "state"):
            old, new = event.before.get(name), event.after.get(name)
            if old and new and old != new:
                field = _field(object_model(event.object_type), name)
                return gettext("Status: {value0} → {value1}").format(
                    value0=_field_display(field, old), value1=_field_display(field, new)
                )
    return action_label(event.action, event.metadata)


def referral_link(event) -> dict | None:
    """The referral a treatment event of a risk is about: how it reads and where its own events are."""
    from governance.models import RiskTreatmentReferral

    pk = event.metadata.get("referral") if isinstance(event.metadata, dict) else None
    try:
        referral = RiskTreatmentReferral.objects.filter(pk=pk).first() if pk else None
    except (ValueError, ValidationError):
        return None
    if referral is None:
        return None
    query = urlencode({"object": referral.pk, "type": referral._meta.label_lower})
    return {"label": str(referral), "url": f"{reverse('management:audit-list')}?{query}"}


def object_model(object_type: str):
    try:
        return apps.get_model(object_type)
    except (LookupError, ValueError):
        return None


def object_label(object_type: str) -> str:
    model = object_model(object_type)
    return str(model._meta.verbose_name).capitalize() if model else object_type


# Detail pages of the records people usually trace from an audit event; a (route, field) pair
# opens the page of the parent record the field points to.
RECORD_ROUTES = {
    "auth.user": "management:user-detail",
    "compliance.baselinerevision": "compliance:baseline-detail",
    "compliance.compliancefinding": "compliance:finding-detail",
    "compliance.complianceprogram": "compliance:program-detail",
    "compliance.controlassessment": "compliance:assessment-detail",
    "compliance.externalauditdiligence": "compliance:external-audit-diligence-detail",
    "compliance.externalauditdiligenceartifact": (
        "compliance:external-audit-diligence-detail",
        "diligence_id",
    ),
    "compliance.externalauditdiligenceresponse": (
        "compliance:external-audit-diligence-detail",
        "diligence_id",
    ),
    "compliance.externalauditengagement": "compliance:external-audit-engagement-detail",
    "compliance.findingaction": ("compliance:finding-detail", "finding_id"),
    "compliance.findingresponse": ("compliance:finding-detail", "finding_id"),
    "governance.contract": "management:contract-detail",
    "governance.governancerisk": "management:risk-detail",
    "governance.planningcycle": "management:planning-cycle-detail",
    "governance.risktreatmentreferral": ("management:risk-treatment", "risk_id"),
    "governance.service": "management:service-detail",
    "governance.supplier": "management:supplier-detail",
    "work.project": "management:project-detail",
    "work.task": "management:task-detail",
}


# GRC records the trail search finds by code or title, besides the event's own columns.
NAMED_RECORDS = {
    "governance.governancerisk": ("code", "title"),
    "governance.guidingdocument": ("code",),
    # The protocol of a treatment sent for decision: its events, and the risk's event that sent it.
    "governance.risktreatmentreferral": ("reference",),
    "compliance.complianceprogram": ("code", "name"),
    "compliance.assessmentcampaign": ("name",),
    "compliance.compliancefinding": ("reference", "title"),
    "compliance.externalauditengagement": ("reference", "title"),
    "compliance.externalauditdiligence": ("reference", "title"),
    "compliance.externalauditreport": ("reference", "title"),
}
NAMED_RECORD_LIMIT = 50


def named_records(query: str) -> Q:
    """Events of the GRC records whose code or title contains ``query``.

    Bounded: at most NAMED_RECORD_LIMIT records, each found by an indexed key lookup afterwards.
    """
    condition, left = Q(pk__in=[]), NAMED_RECORD_LIMIT
    # ponytail: one shared budget in NAMED_RECORDS order, so a broad query that fills it with risks
    # leaves later models (findings, diligences...) unsearched; split it per model if that bites.
    for label, fields in NAMED_RECORDS.items():
        if left <= 0:
            break
        matches = Q()
        for field in fields:
            matches |= Q(**{f"{field}__icontains": query})
        ids = [
            str(pk)
            for pk in apps.get_model(label)
            ._default_manager.filter(matches)
            .values_list("pk", flat=True)[:left]
        ]
        if ids:
            condition |= Q(object_type=label, object_id__in=ids)
            if label == "governance.risktreatmentreferral":
                condition |= Q(object_type="governance.governancerisk", metadata__referral__in=ids)
            left -= len(ids)
    return condition


def record_url(event) -> str:
    """The audited record's page while it exists; its own page still decides who may open it."""
    route, model = RECORD_ROUTES.get(event.object_type), object_model(event.object_type)
    if not route or not event.object_id or model is None:
        return ""
    route, field = route if isinstance(route, tuple) else (route, "pk")
    try:
        target = model._default_manager.filter(pk=event.object_id).values_list(field, flat=True).first()
        return reverse(route, args=[target]) if target is not None else ""
    except (ValueError, ValidationError, NoReverseMatch):
        return ""


def _display(value) -> str:
    if value is None or value == "":
        return "—"
    if isinstance(value, dict | list):
        return json.dumps(value, ensure_ascii=False, sort_keys=True)
    return str(value)


def metadata_rows(metadata) -> list[tuple[str, str]]:
    """Event metadata as sorted ``(key, display value)`` rows; nested values render as JSON."""
    if not isinstance(metadata, dict):
        return []
    return [
        (str(key), _display(value)) for key, value in sorted(metadata.items(), key=lambda item: str(item[0]))
    ]


def _field(model, name: str):
    if model is not None:
        for field in model._meta.get_fields():
            if name in {field.name, getattr(field, "attname", None)} and hasattr(field, "verbose_name"):
                return field
    return None


def field_label(model, name: str) -> str:
    field = _field(model, name)
    if field is None:
        return name.replace("_", " ").capitalize()
    # Only the first letter: acronyms (SHA-256, PDF, IT) keep their case.
    label = str(field.verbose_name)
    return label[:1].upper() + label[1:]


def _record_label(record) -> str:
    from core.forms import picker_label

    if record._meta.label_lower == "governance.exportrequest":
        from core.localization import format_date

        return f"{record.resource_label} · {record.get_format_display()} · {format_date(record.created_at)} · {str(record.pk)[:8]}"

    # The trail is evidence: people keep their login, the stable identifier.
    if isinstance(record, get_user_model()):
        return picker_label(record)
    # A task's stored title is in the language of whoever generated it; the trail reads in the reader's.
    label = str(record.display_title) if record._meta.label_lower == "work.task" else str(record)
    if label != models.Model.__str__(record):
        return label
    # No name of its own ("TaskComment object (…)"): a naming field, else the record it belongs to.
    for name in ("title", "name", "code", "label"):
        if isinstance(value := getattr(record, name, None), str) and value.strip():
            return value.strip()[:120]
    user_model = get_user_model()
    for field in record._meta.concrete_fields:
        if field.many_to_one and field.related_model is not user_model:
            parent = getattr(record, field.name, None)
            if parent is not None:
                return f"{capfirst(record._meta.verbose_name)} · {_record_label(parent)}"
    return label


def _legacy_codes() -> dict:
    """Choice codes renamed since: older audit snapshots keep them, and still read as their label."""
    from compliance.models import LEGACY_ASSESSMENT_STATES, LEGACY_CONFORMITY_RESULTS

    return {
        ("compliance.controlassessment", "state"): LEGACY_ASSESSMENT_STATES,
        ("compliance.controlassessment", "result"): LEGACY_CONFORMITY_RESULTS,
    }


def _field_display(field, value) -> str:
    """A stored audit value as the record's page shows it: linked record, choice label, local date."""
    from core.localization import display_value, format_date

    if field is None or value is None or value == "":
        return _display(value)
    if legacy := _legacy_codes().get((field.model._meta.label_lower, field.name)):
        value = legacy.get(value, value)
    if (
        field.model._meta.label_lower == "governance.risktreatmentreferral"
        and field.name == "treatment_snapshot"
    ):
        return _treatment_snapshot(value)
    try:
        if field.is_relation and field.related_model is not None:
            ids = value if isinstance(value, list) else [value]
            records = {
                str(record.pk): _record_label(record)
                for record in field.related_model._default_manager.filter(pk__in=ids)
            }
            # A record deleted since keeps its stored identifier.
            return ", ".join(records.get(str(item), str(item)) for item in ids)
        if isinstance(field, models.DateTimeField):
            return format_date(value)
        return _display(display_value(field, field.to_python(value)))
    except (ValueError, TypeError, ValidationError):
        return _display(value)


# The treatment a referral sent (treatment_payload): snapshot key -> risk field.
_TREATMENT_SNAPSHOT_FIELDS = {
    "event": "title",
    "description": "description",
    "response": "response",
    "plan": "treatment_plan",
    "owner": "owner",
    "unit": "unit",
    "due_date": "due_date",
    "resources": "requested_resources",
}


def _treatment_snapshot(value) -> str:
    """The treatment sent for decision, one "Field: value" line each, as the risk page names them."""
    from core.forms import person_label
    from core.localization import format_date
    from governance.models import GovernanceRisk
    from work.models import Task

    if not isinstance(value, dict):
        return _display(value)
    lines = [
        f"{field_label(GovernanceRisk, name)}: {_field_display(_field(GovernanceRisk, name), value[key])}"
        for key, name in _TREATMENT_SNAPSHOT_FIELDS.items()
        if key in value
    ]
    actions = [item for item in value.get("actions") or [] if isinstance(item, dict)]
    tasks = {
        str(task.pk): task
        for task in Task.objects.filter(pk__in=[item["task_id"] for item in actions if item.get("task_id")])
    }
    people = {
        str(user.pk): user
        for user in get_user_model().objects.filter(
            pk__in=[item["task__assignee_id"] for item in actions if item.get("task__assignee_id")]
        )
    }
    for item in actions:
        # What was sent: the stored title and assignee, not the task as it reads now. The title is
        # told in the reader's language only while the task still carries it.
        task = tasks.get(str(item.get("task_id")))
        title = item.get("task__title", "")
        if task and task.title == title:
            title = task.display_title
        assignee = people.get(str(item.get("task__assignee_id")))
        lines.append(
            f"{gettext('Action')}: "
            + gettext("{value0} — {value1}, due {value2}").format(
                value0=title,
                value1=person_label(assignee) if assignee else "—",
                value2=format_date(item.get("task__due_date")),
            )
        )
    return "\n".join(lines)


def event_changes(event) -> list[dict]:
    """One row per field that appears in the event's before or after state."""
    before, after = event.before or {}, event.after or {}
    if not isinstance(before, dict) or not isinstance(after, dict):
        return []
    model = object_model(event.object_type)
    rows = []
    for name in sorted(set(before) | set(after)):
        field = _field(model, name)
        rows.append(
            {
                "field": field_label(model, name),
                "before": _field_display(field, before.get(name)),
                "after": _field_display(field, after.get(name)),
                "changed": before.get(name) != after.get(name),
            }
        )
    return rows


# Portfolio records have their own authorized reference (audit_portfolio_reference).
_PORTFOLIO_TYPES = {
    "governance.service",
    "governance.product",
    "governance.application",
    "governance.configurationitem",
}


def object_names(events) -> dict[tuple[str, str], str]:
    """The name of each event's record that still exists, one query per record type."""
    ids: dict[str, set[str]] = {}
    for event in events:
        if event.object_id and event.object_type not in _PORTFOLIO_TYPES:
            ids.setdefault(event.object_type, set()).add(event.object_id)
    names = {}
    for object_type, pks in ids.items():
        model = object_model(object_type)
        if model is None:
            continue
        try:
            # ponytail: str() may read a related row per record; fine for one page of events.
            for record in model._default_manager.filter(pk__in=pks):
                names[(object_type, str(record.pk))] = _record_label(record)
        except (ValueError, TypeError, ValidationError):
            continue
    return names
