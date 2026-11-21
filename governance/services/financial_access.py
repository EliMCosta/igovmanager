"""Financial writes are scoped separately from inspection and budget administration."""

from django.core.exceptions import PermissionDenied
from django.utils.translation import gettext

from core.models import CapabilityCode
from core.permissions import has_action_capability
from governance.models import FinancialEntryType

WRITE_ROLES = (CapabilityCode.FINANCIAL_EXECUTE, CapabilityCode.FINANCIAL_PAY)


def entry_capability(entry):
    kind = entry.entry_type
    if kind == FinancialEntryType.REVERSAL and entry.reversal_of_id:
        kind = entry.reversal_of.entry_type
    return (
        CapabilityCode.FINANCIAL_PAY
        if kind == FinancialEntryType.PAYMENT
        else CapabilityCode.FINANCIAL_EXECUTE
    )


def has_entry_target(entry) -> bool:
    """Whether ``entry`` identifies both its capability source and a unit to authorize against."""
    if entry.entry_type == FinancialEntryType.REVERSAL and not entry.reversal_of_id:
        return False
    original = entry.reversal_of if entry.reversal_of_id else entry
    return bool(
        original.contract_id
        or original.appropriation_id
        or (original.budget_item_id and original.budget_item.appropriation_id)
    )


def can_write_entry(user, entry, action="create"):
    original = entry.reversal_of if entry.reversal_of_id else entry
    unit_id = (
        original.contract.unit_id
        if original.contract_id
        else (
            original.appropriation.unit_id
            if original.appropriation_id
            else (
                original.budget_item.appropriation.unit_id
                if original.budget_item_id and original.budget_item.appropriation_id
                else None
            )
        )
    )
    return unit_id is not None and has_action_capability(
        user, entry_capability(entry), action, unit_id=str(unit_id)
    )


def require_entry_permission(user, entry, action="create"):
    if not can_write_entry(user, entry, action):
        raise PermissionDenied(gettext("You do not have permission for this financial entry in this unit."))


def permitted_types(user, action="create", unit_id=None):
    execute, pay = [
        has_action_capability(user, c, action, unit_id=str(unit_id) if unit_id else None) for c in WRITE_ROLES
    ]
    return {
        *(
            [FinancialEntryType.COMMITMENT, FinancialEntryType.SETTLEMENT, FinancialEntryType.ADJUSTMENT]
            if execute
            else []
        ),
        *([FinancialEntryType.PAYMENT] if pay else []),
        *([FinancialEntryType.REVERSAL] if execute or pay else []),
    }
