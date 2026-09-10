from __future__ import annotations

from compliance.permissions import can_access_compliance

from .models import CapabilityCode, Notification, Role, RoleAssignment
from .navigation import management_navigation_state, sidebar_navigation
from .unit_scope import available_management_units


def navigation_context(request):
    from core.module_access import availability_for_request

    if not request.user.is_authenticated:
        return {
            "current_roles": [],
            "global_roles": [],
            "capabilities": [],
            "global_capabilities": [],
            "can_administer_access": False,
            "show_settings_navigation": False,
            "management_navigation": management_navigation_state(request),
            "show_compliance_navigation": False,
            "unread_notifications": 0,
        }
    availability = availability_for_request(request)
    assignment_rows = list(
        RoleAssignment.objects.filter(user=request.user, role__active=True)
        .values_list("role_id", "unit_id", "role__capabilities__code")
        .distinct()
    )
    assigned_roles = {role_id for role_id, _, _ in assignment_rows}
    capabilities = {capability for _, _, capability in assignment_rows if capability}
    global_capabilities = {
        capability for _, unit_id, capability in assignment_rows if unit_id is None and capability
    }
    if request.user.is_superuser:
        capabilities = set(CapabilityCode.values)
        global_capabilities = set(CapabilityCode.values)
    current_roles = assigned_roles
    global_assigned_roles = {role_id for role_id, unit_id, _ in assignment_rows if unit_id is None}
    can_administer_access = bool(request.user.is_superuser or Role.ADMIN in global_assigned_roles)
    compliance_access = can_access_compliance(
        request.user,
        known_roles=current_roles,
        known_capabilities=capabilities,
    )
    management_navigation = management_navigation_state(request, compliance_access=compliance_access)
    return {
        "current_roles": current_roles,
        "global_roles": list(global_assigned_roles),
        "capabilities": list(capabilities),
        "global_capabilities": list(global_capabilities),
        "can_administer_access": can_administer_access,
        "show_settings_navigation": bool(
            can_administer_access
            or global_capabilities.intersection(
                {
                    CapabilityCode.SETTINGS_UNITS_MANAGE,
                    CapabilityCode.SETTINGS_REFERENCE_DATA_MANAGE,
                    CapabilityCode.SETTINGS_INTEGRATIONS_VIEW,
                    CapabilityCode.SETTINGS_INTEGRATIONS_MANAGE,
                }
            )
        ),
        "management_navigation": management_navigation,
        "show_compliance_navigation": compliance_access and availability.enabled("compliance"),
        "management_sidebar": sidebar_navigation(
            management_navigation,
            global_capabilities=global_capabilities,
            compliance_access=compliance_access,
            availability=availability,
        ),
        "unread_notifications": Notification.objects.filter(recipient=request.user, read_at=None).count(),
        "management_unit_scope": {
            "units": available_management_units(request.user),
            "selected": getattr(request, "management_unit_scope", None),
        },
    }
