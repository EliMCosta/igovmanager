"""Adopt reference documentation without manufacturing operational approvals."""

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.utils import timezone
from django.utils.translation import gettext as _

from core.models import CapabilityCode, OrganizationUnit
from core.permissions import has_action_capability
from core.review import record_transition
from governance import process_reference as reference
from governance.models import ITProcess, ReferenceValue, ReferenceValueKind
from governance.services import architecture, bpm


@transaction.atomic
def adopt(actor, key, *, unit, owner, next_review):
    architecture.require_module("processes")
    if not actor.is_active or not has_action_capability(
        actor, CapabilityCode.PROCESSES_MANAGE, "create", unit_id=str(unit.pk)
    ):
        raise PermissionDenied
    try:
        entry = reference.get(key)
    except KeyError as exc:
        raise ValidationError(_("Select a valid reference process.")) from exc
    if entry["level"] != "PROCESS":
        raise ValidationError(_("Select a process to adopt."))
    # Serialize adoption before checking missing ancestors, including the first adoption.
    unit = OrganizationUnit.objects.select_for_update().get(pk=unit.pk)
    if not unit.active:
        raise ValidationError(_("Select an active organization unit."))
    existing = ITProcess.objects.filter(unit=unit, reference_key=key).first()
    if existing:
        if not bpm.processes(actor).filter(pk=existing.pk).exists():
            raise PermissionDenied
        return existing, False
    if owner is None or not owner.is_active:
        raise ValidationError(_("Select an active process owner."))
    if next_review <= timezone.localdate():
        raise ValidationError(_("Choose a future process review date."))
    rows = [*reference.ancestors(key), *reference.branch(key)]
    categories = {
        value.code: value
        for value in ReferenceValue.objects.filter(kind=ReferenceValueKind.PROCESS_CATEGORY, active=True)
    }
    adopted = {}
    for row in rows:
        parent = adopted.get(row["parent"])
        record = ITProcess.objects.filter(unit=unit, reference_key=row["key"]).first()
        if record:
            if record.classification_level != row["level"] or record.parent_id != (
                parent.pk if parent else None
            ):
                raise ValidationError(
                    _(
                        "An adopted ancestor has a different hierarchy. Restore its classification before adopting this process."
                    )
                )
        else:
            if ITProcess.objects.filter(unit=unit, code=row["code"]).exists():
                raise ValidationError(
                    _(
                        "Process code %(code)s already exists in this unit. Change the conflicting local code before adoption."
                    )
                    % {"code": row["code"]}
                )
            category = categories.get(row["operational_category"])
            if category is None:
                raise ValidationError(_("The operational process category is unavailable."))
            record = ITProcess(
                unit=unit,
                owner=owner,
                parent=parent,
                code=row["code"],
                name=row["name"],
                classification_level=row["level"],
                category=category,
                description=row["description"],
                purpose=row["purpose"],
                inputs=row["inputs"],
                outputs=row["outputs"],
                next_review=next_review,
                reference_key=row["key"],
                reference_version=reference.catalog()["version"],
                reference_snapshot=reference.snapshot(row["key"]),
                workflow_keys=[row["key"]] if row["level"] == "PROCESS" else [],
            )
            record.full_clean()
            record.save()
        adopted[row["key"]] = record
    result = adopted[key]
    record_transition(
        result,
        actor,
        "PROCESS_REFERENCE_ADOPTED",
        metadata={
            "reference": key,
            "version": result.reference_version,
            "hierarchy": [str(row.pk) for row in adopted.values()],
        },
    )
    return result, True
