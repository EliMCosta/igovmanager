from __future__ import annotations

from .models import Notification, RoleAssignment


def navigation_context(request):
    if not request.user.is_authenticated:
        return {"current_roles": [], "global_roles": [], "unread_notifications": 0}
    return {
        "current_roles": list(
            RoleAssignment.objects.filter(user=request.user).values_list("role", flat=True).distinct()
        ),
        "global_roles": list(
            RoleAssignment.objects.filter(user=request.user, unit=None)
            .values_list("role", flat=True)
            .distinct()
        ),
        "unread_notifications": Notification.objects.filter(recipient=request.user, read_at=None).count(),
    }
