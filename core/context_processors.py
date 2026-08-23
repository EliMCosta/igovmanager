from __future__ import annotations

from .models import Notification, Role, RoleAssignment


def navigation_context(request):
    if not request.user.is_authenticated:
        return {
            "current_roles": [],
            "global_roles": [],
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
        "show_compliance_navigation": request.user.is_superuser
        or Role.AUDITOR not in current_roles,
        "unread_notifications": Notification.objects.filter(recipient=request.user, read_at=None).count(),
    }
