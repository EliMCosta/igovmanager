from __future__ import annotations

from compliance.permissions import can_access_compliance

from .models import Notification, RoleAssignment
from .navigation import management_navigation_state


def navigation_context(request):
    management_navigation = management_navigation_state(request)
    if not request.user.is_authenticated:
        return {
            "current_roles": [],
            "global_roles": [],
            "management_navigation": management_navigation,
            "show_compliance_navigation": False,
            "unread_notifications": 0,
        }
    current_roles = list(
        RoleAssignment.objects.filter(user=request.user).values_list("role", flat=True).distinct()
    )
    return {
        "current_roles": current_roles,
        "global_roles": list(
            RoleAssignment.objects.filter(user=request.user, unit=None)
            .values_list("role", flat=True)
            .distinct()
        ),
        "management_navigation": management_navigation,
        "show_compliance_navigation": can_access_compliance(request.user, known_roles=current_roles),
        "unread_notifications": Notification.objects.filter(recipient=request.user, read_at=None).count(),
    }
