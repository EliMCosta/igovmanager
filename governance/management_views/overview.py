from __future__ import annotations

from uuid import UUID

from django.contrib.auth.decorators import login_required
from django.db.models import (
    Q,
)
from django.http import Http404, HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.cache import patch_vary_headers
from django.utils.http import url_has_allowed_host_and_scheme
from django.utils.translation import gettext
from django.views.decorators.http import require_GET, require_POST, require_safe

from compliance.permissions import can_access_compliance
from compliance.services.dashboard import build_compliance_dashboard
from core.list_filters import choice_filter, list_filter_context, search_filter
from core.models import (
    Notification,
    NotificationSeverity,
)
from core.module_access import current_availability
from core.navigation import SECTIONS
from core.unit_scope import MANAGEMENT_UNIT_SCOPE_SESSION_KEY, selectable_management_units
from governance.management_views.common import (
    _page,
)
from governance.services.dashboard import (
    build_management_dashboard,
)


@login_required
@require_POST
def management_unit_scope_select(request: HttpRequest) -> HttpResponse:
    selected_id = request.POST.get("unit", "").strip()
    if selected_id:
        try:
            UUID(selected_id)
        except ValueError as exc:
            raise Http404(gettext("Unit out of range available.")) from exc
        selected = selectable_management_units(request.user).filter(pk=selected_id).first()
        if selected is None:
            raise Http404(gettext("Unit out of range available."))
        request.session[MANAGEMENT_UNIT_SCOPE_SESSION_KEY] = str(selected.pk)
    else:
        request.session.pop(MANAGEMENT_UNIT_SCOPE_SESSION_KEY, None)

    target = request.POST.get("next", "").strip()
    if not target or not url_has_allowed_host_and_scheme(
        target,
        allowed_hosts={request.get_host()},
        require_https=request.is_secure(),
    ):
        target = reverse("management:index")
    return redirect(target)


@login_required
@require_safe
def index(request: HttpRequest) -> HttpResponse:
    return redirect("management:task-list")


@login_required
@require_GET
def group_overview(request: HttpRequest, section: str) -> HttpResponse:
    selected = getattr(request, "management_unit_scope", None)
    context = build_management_dashboard(request.user, str(selected.pk) if selected else "", section=section)
    context["overview_section"] = section
    context["overview_label"] = SECTIONS[section]
    context["overview_description"] = {
        "governance": gettext("Guiding documents, architecture, decisions and governance priorities."),
        "management": gettext("IT strategy, tactical planning, risks, compliance and management priorities."),
        "portfolio": gettext("Projects, services, processes and contracts in your scope."),
        "operation": gettext("Publications and processing activity in your authorized scope."),
    }[section]
    if (
        section == "management"
        and can_access_compliance(request.user)
        and current_availability().route_enabled("compliance:program-list")
    ):
        context["compliance_dashboard"] = build_compliance_dashboard(request.user)
    return render(request, "management/dashboard.html", context)


@login_required
@require_GET
def help_center(request: HttpRequest) -> HttpResponse:
    return render(request, "management/help.html")


def _notification_drawer_context(user) -> dict:
    return {
        "notifications": Notification.objects.filter(recipient=user)[:10],
        "unread_count": Notification.objects.filter(recipient=user, read_at=None).count(),
    }


@login_required
def notification_list(request: HttpRequest) -> HttpResponse:
    if request.GET.get("_fragment") == "drawer":
        return render(
            request, "management/_notification_drawer.html", _notification_drawer_context(request.user)
        )
    notifications = Notification.objects.filter(recipient=request.user)
    query = request.GET.get("q", "").strip()
    read_state = request.GET.get("read", "").strip()
    severity = request.GET.get("severity", "").strip()
    if read_state not in {"", "unread", "read"}:
        read_state = ""
    if severity not in {"", *NotificationSeverity.values}:
        severity = ""
    if query:
        notifications = notifications.filter(Q(title__icontains=query) | Q(message__icontains=query))
    if read_state == "unread":
        notifications = notifications.filter(read_at__isnull=True)
    elif read_state == "read":
        notifications = notifications.filter(read_at__isnull=False)
    if severity:
        notifications = notifications.filter(severity=severity)
    page = _page(request, notifications)
    filters = list_filter_context(
        clear_url=reverse("management:notification-list"),
        total=page.paginator.count,
        filter_id="notification-filters",
        controls=[
            search_filter("q", gettext("Search"), query, placeholder=gettext("Title or message")),
            choice_filter(
                "read",
                gettext("Reading"),
                read_state,
                [("unread", gettext("Unread")), ("read", gettext("Read"))],
                empty_label=gettext("All"),
            ),
            choice_filter(
                "severity",
                gettext("Severity"),
                severity,
                NotificationSeverity.choices,
                empty_label=gettext("All severity"),
            ),
        ],
        active_labels=[
            gettext("search: “{value0}”").format(value0=f"{query}") if query else None,
            {"unread": gettext("unread"), "read": gettext("read")}.get(read_state),
            dict(NotificationSeverity.choices).get(severity),
        ],
    )
    return render(
        request,
        "management/notification_list.html",
        {"page": page, "query": query, "read_state": read_state, "severity": severity, **filters},
    )


@login_required
@require_POST
def notification_read_all(request: HttpRequest) -> HttpResponse:
    now = timezone.now()
    Notification.objects.filter(recipient=request.user, read_at__isnull=True).update(
        read_at=now, updated_at=now
    )
    return redirect("management:notification-list")


@login_required
@require_POST
def notification_read(request: HttpRequest, pk) -> HttpResponse:
    notification = get_object_or_404(Notification, pk=pk, recipient=request.user)
    if not notification.read_at:
        notification.read_at = timezone.now()
        notification.save(update_fields=["read_at", "updated_at"])
    if request.headers.get("HX-Request"):
        response = render(
            request, "management/_notification_drawer.html", _notification_drawer_context(request.user)
        )
        patch_vary_headers(response, ["HX-Request"])
        return response
    return redirect("management:notification-list")
