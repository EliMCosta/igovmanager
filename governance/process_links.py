"""Links between organizational processes and the workflows supporting them."""

from django.core.exceptions import ValidationError
from django.utils.translation import gettext

from governance import process_reference as reference


def workflow_entries():
    return [row for row in reference.entries().values() if row["level"] == "PROCESS"]


def validate_workflow_keys(value):
    allowed = {row["key"] for row in workflow_entries()}
    if (
        not isinstance(value, list)
        or any(not isinstance(key, str) or key not in allowed for key in value)
        or len(value) != len(set(value))
    ):
        raise ValidationError(gettext("Select valid iGovManager workflows without duplicates."))


def linked_process_ids(queryset, key):
    """Processes a workflow supports, or the executable process whose own key it is."""
    # JSON containment is not available on SQLite; keep the portable catalog small
    # and limit this lookup to the caller's already authorized queryset.
    return [
        pk
        for pk, keys in queryset.values_list("pk", "workflow_keys")
        if key in keys or key == f"itprocess:{pk}"
    ]


def workflow_documents(process):
    entries = reference.entries()
    return [reference.localized(entries[key]) for key in process.workflow_keys if key in entries]


def documentation_allowed(actor, entry):
    from core.models import CapabilityCode
    from core.module_access import current_availability
    from core.permissions import has_action_capability
    from governance.process_reference_views import destination_allowed

    availability = current_availability()
    if availability.enabled("processes") and any(
        has_action_capability(actor, cap, "read")
        for cap in (CapabilityCode.PROCESSES_MANAGE, CapabilityCode.PROCESSES_REVIEW)
    ):
        return True
    destinations = list(entry.get("destinations", []))
    if entry["level"] in {"ACTIVITY", "TASK"}:
        for row in reference.ancestors(entry["key"]):
            destinations.extend(row.get("destinations", []))
    if entry["level"] in {"CATEGORY", "PROCESS_GROUP"}:
        for row in reference.branch(entry["key"]):
            destinations.extend(row.get("destinations", []))
    return any(
        availability.route_enabled(destination["route"]) and destination_allowed(actor, destination["route"])
        for destination in destinations
    )
