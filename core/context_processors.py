from __future__ import annotations

from django.conf import settings
from django.urls import reverse
from django.utils.functional import SimpleLazyObject
from django.utils.translation import gettext

from compliance.permissions import can_access_compliance

from .access_control import granular_codes_for_capability
from .local_accounts import can_change_local_password
from .models import CONFIGURATION_CAPABILITIES, AccessRole, CapabilityCode, Notification, Role, RoleAssignment
from .navigation import (
    command_palette_actions,
    command_palette_destinations,
    management_navigation_state,
    pinned_navigation,
    settings_first_navigation,
    sidebar_navigation,
)
from .permissions import CapabilityGrants, action_capability_candidates, is_configuration_capability
from .unit_scope import analysis_context, management_unit_options, scope_url, unit_scope_exempt


def navigation_context(request):
    from core.journeys import guidance, shortcuts
    from core.module_access import availability_for_request

    if not request.user.is_authenticated:
        return {
            "current_roles": [],
            "global_roles": [],
            "capabilities": [],
            "global_capabilities": [],
            "can_administer_access": False,
            "can_change_password": False,
            "show_settings_navigation": False,
            "management_navigation": management_navigation_state(request),
            "show_compliance_navigation": False,
            "command_palette_entries": [],
            "command_palette_actions": [],
            "unread_notifications": 0,
        }
    from core.permissions import read_snapshot_assignment_rows

    availability = availability_for_request(request)
    assignment_rows = read_snapshot_assignment_rows(request.user)
    if assignment_rows is None:
        assignment_rows = list(
            RoleAssignment.objects.filter(user=request.user, role__active=True)
            .values_list("role_id", "unit_id", "role__capabilities__code")
            .distinct()
        )
    assigned_roles = {role_id for role_id, _, _ in assignment_rows}
    capabilities = {
        capability
        for role_id, _, capability in assignment_rows
        if capability and not (role_id == Role.ADMIN and not is_configuration_capability(capability))
    }
    global_capabilities = {
        capability
        for role_id, unit_id, capability in assignment_rows
        if unit_id is None
        and capability
        and not (role_id == Role.ADMIN and not is_configuration_capability(capability))
    }
    if request.user.is_superuser:
        # Superuser status grants configuration navigation only. Explicitly
        # assigned business roles still contribute their own capabilities.
        capabilities.update(CONFIGURATION_CAPABILITIES)
        global_capabilities.update(CONFIGURATION_CAPABILITIES)

    # Templates and navigation still use the stable legacy labels. Expose
    # them only when every action represented by that legacy capability is
    # present in the granular assignment set; a read-only role therefore
    # cannot make an edit/import/approval control appear in the UI.
    def aliases(*, global_only: bool) -> set[str]:
        rows = assignment_rows if not global_only else [row for row in assignment_rows if row[1] is None]
        available = {
            capability
            for role_id, _, capability in rows
            if capability and not (role_id == Role.ADMIN and not is_configuration_capability(capability))
        }
        result = set()
        for capability in CapabilityCode.values:
            actions = tuple(code.rsplit(".", 1)[-1] for code in granular_codes_for_capability(capability))
            if all(
                any(candidate in available for candidate in action_capability_candidates(capability, action))
                for action in actions
            ):
                result.add(capability)
        return result

    capabilities.update(aliases(global_only=False))
    global_capabilities.update(aliases(global_only=True))

    def has_global_configuration(capability: str) -> bool:
        if request.user.is_superuser:
            return True
        return any(
            candidate in global_capabilities for candidate in action_capability_candidates(capability, "read")
        )

    access_configuration = {
        "roles": has_global_configuration(CapabilityCode.SETTINGS_ACCESS_ROLES_MANAGE),
        "assignments": has_global_configuration(CapabilityCode.SETTINGS_ACCESS_ASSIGNMENTS_MANAGE),
        "sod": has_global_configuration(CapabilityCode.SETTINGS_SOD_MANAGE),
        "users": has_global_configuration(CapabilityCode.SETTINGS_USERS_MANAGE),
        "catalog": has_global_configuration(CapabilityCode.SETTINGS_ACCESS_CATALOG_VIEW),
    }
    current_roles = assigned_roles
    global_assigned_roles = {role_id for role_id, unit_id, _ in assignment_rows if unit_id is None}
    can_administer_access = bool(request.user.is_superuser or any(access_configuration.values()))
    compliance_access = can_access_compliance(
        request.user,
        known_roles=current_roles,
        known_capabilities=capabilities,
    )
    grants = CapabilityGrants(request.user, rows=assignment_rows)
    allows = grants.allows
    selected_unit = getattr(request, "management_unit_scope", None)
    management_navigation = management_navigation_state(
        request, compliance_access=compliance_access, allows=allows
    )
    show_settings_navigation = bool(
        can_administer_access
        or any(
            has_global_configuration(capability)
            for capability in (
                CapabilityCode.SETTINGS_UNITS_MANAGE,
                CapabilityCode.SETTINGS_REFERENCE_DATA_MANAGE,
                CapabilityCode.SETTINGS_FLOWS_MANAGE,
                CapabilityCode.SETTINGS_INTEGRATIONS_VIEW,
                CapabilityCode.SETTINGS_INTEGRATIONS_MANAGE,
            )
        )
    )
    sidebar_pinned = pinned_navigation(
        management_navigation,
        compliance_access=compliance_access,
        availability=availability,
    )
    sidebar_sections = sidebar_navigation(
        management_navigation,
        compliance_access=compliance_access,
        allows=allows,
        availability=availability,
    )
    settings_first = show_settings_navigation and settings_first_navigation(request.user, grants=grants)
    if settings_first:
        sidebar_sections = []
        sidebar_pinned.insert(
            0,
            {
                "key": "settings",
                "label": gettext("Settings"),
                "url": reverse("management:settings-overview"),
                "icon": "settings",
                "active": management_navigation["section"] == "settings",
                "aria_current": "page"
                if management_navigation["item"] == "settings-overview"
                else "location",
            },
        )
    palette_destinations = command_palette_destinations(
        sidebar_sections,
        show_settings=show_settings_navigation and not settings_first,
        pinned=sidebar_pinned,
        allows=allows,
        availability=availability,
    )
    return {
        "current_roles": current_roles,
        "account_roles": AccessRole.objects.filter(code__in=current_roles),
        "global_roles": list(global_assigned_roles),
        "capabilities": list(capabilities),
        "global_capabilities": list(global_capabilities),
        "can_administer_access": can_administer_access,
        "can_manage_access_roles": access_configuration["roles"],
        "can_manage_access_assignments": access_configuration["assignments"],
        "can_manage_sod": access_configuration["sod"],
        "can_manage_users": access_configuration["users"],
        "can_view_access_catalog": access_configuration["catalog"],
        "can_change_password": can_change_local_password(request.user, request=request),
        "show_settings_navigation": show_settings_navigation,
        "settings_first_navigation": settings_first,
        "management_navigation": management_navigation,
        "journey_guidance": guidance(management_navigation),
        "journey_shortcuts": SimpleLazyObject(
            lambda: shortcuts(
                destinations=palette_destinations,
                section=None if management_navigation["item"] == "help" else management_navigation["section"],
            )
        ),
        "show_compliance_navigation": compliance_access and availability.enabled("compliance"),
        "management_sidebar": sidebar_sections,
        "management_pinned": sidebar_pinned,
        "command_palette_actions": _scope_palette(
            request, command_palette_actions(allows=allows, availability=availability)
        ),
        "command_palette_entries": _scope_palette(
            request,
            palette_destinations,
        ),
        "unread_notifications": Notification.objects.filter(recipient=request.user, read_at=None).count(),
        "analysis": SimpleLazyObject(lambda: analysis_context(request, assignment_rows)),
        "management_unit_scope": {
            "units": SimpleLazyObject(
                lambda: management_unit_options(assignment_rows, selected_unit, include_inactive=True)
            ),
            "selected_id": str(selected_unit.pk) if selected_unit else "",
            "exempt": unit_scope_exempt(request, management_navigation),
        },
    }


def localization_context(request):
    from core.localization import organization_settings

    profile = getattr(request, "organization_settings", None) or organization_settings()
    return {
        "organization_profile": profile,
        "locale_config": {
            "language": getattr(request, "LANGUAGE_CODE", profile.default_language),
            "currency": profile.currency,
            "timeZone": profile.time_zone,
        },
        "available_languages": settings.LANGUAGES,
        "locale_preference": getattr(request, "locale_preference", ""),
        "display_preference": getattr(request, "display_preference", {}),
    }


def _scope_palette(request, entries):
    for entry in entries:
        if "url" in entry:
            entry["url"] = scope_url(request, entry["url"])
    return entries
