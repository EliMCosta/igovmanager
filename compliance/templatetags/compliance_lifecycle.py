from django import template
from django.utils.translation import gettext

from compliance.lifecycle import archived, owning_program

register = template.Library()


@register.inclusion_tag("compliance/_archive_notice.html")
def archive_notice(record):
    return {"program": owning_program(record)}


@register.filter
def archive_status(record, label):
    if record._meta.model_name not in {"complianceprogram", "compliancereport"} and archived(record):
        return gettext("Status at archiving: %(status)s") % {"status": label}
    return label


@register.filter
def program_archived(record):
    return archived(record)


@register.filter
def followup_summary(followup):
    """One status for a finding: its open obligations in working order, first pending one named."""
    if not followup:
        return None
    verification = {
        "verified": gettext("Correction verified"),
        "not_verified": gettext("Not verified"),
        "controls_missing": gettext("Link the related controls"),
    }.get(
        followup["verification"],
        gettext("Reassessment in progress")
        if followup.get("verification_work") == "in_progress"
        else gettext("Awaiting verification"),
    )
    items = [
        (
            "finding_priority",
            followup.get("classification") != "pending",
            gettext("Recorded"),
            gettext("Pending"),
        ),
        ("risk_triage", followup["risks"] == "linked", gettext("Linked"), gettext("Pending")),
        ("disposition", followup["disposition"] == "decided", gettext("Recorded"), gettext("Pending")),
        ("actions", followup["actions"] == "clear", gettext("No open actions"), gettext("Open actions")),
        ("verification", followup["verification"] == "verified", verification, verification),
    ]
    if followup["owner"] == "pending":
        items.insert(0, ("finding_owner", False, "", gettext("Not allocated")))
    if followup["response"] != "not_required":
        items.append(
            ("external_response", followup["response"] == "sent", gettext("Sent"), gettext("Pending"))
        )
    rows = [
        {"key": key, "ready": ready, "state": done if ready else todo} for key, ready, done, todo in items
    ]
    return {"items": rows, "next": next((row["key"] for row in rows if not row["ready"]), None)}
