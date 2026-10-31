from __future__ import annotations

from urllib.parse import parse_qs, urlsplit, urlunsplit

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.db.models import (
    F,
    Q,
)
from django.http import HttpRequest, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.cache import patch_vary_headers
from django.utils.http import url_has_allowed_host_and_scheme
from django.utils.translation import gettext
from django.views.decorators.http import require_GET, require_POST, require_safe

from compliance.permissions import can_access_compliance
from compliance.services.dashboard import build_compliance_dashboard
from core.list_filters import choice_filter, filter_field, filter_options, list_filter_context, search_filter
from core.models import (
    CapabilityCode,
    EmailDelivery,
    Notification,
    NotificationCategory,
    NotificationPreference,
    NotificationSeverity,
)
from core.module_access import current_availability
from core.navigation import SECTIONS, settings_first_navigation
from core.permissions import has_action_capability
from core.unit_scope import (
    MANAGEMENT_UNIT_SCOPE_SESSION_KEY,
    SCOPE_MODE_SESSION_KEY,
    parse_scope,
    scope_label,
    scope_url,
)
from governance.management_views.common import (
    _page,
)
from governance.services.dashboard import (
    build_management_dashboard,
)


@login_required
@require_POST
def management_unit_scope_select(request: HttpRequest) -> HttpResponse:
    parameters = {
        "scope_unit": request.POST.get("scope_unit", request.POST.get("unit", "")) or "all",
        "scope_mode": request.POST.get("scope_mode", "subtree"),
    }
    try:
        scope, selected = parse_scope(request.user, parameters)
    except ValidationError:
        return render(request, "management/invalid_scope.html", status=400)
    request.session[MANAGEMENT_UNIT_SCOPE_SESSION_KEY] = str(selected.pk) if selected else ""
    request.session[SCOPE_MODE_SESSION_KEY] = scope.mode
    target = request.POST.get("next", "").strip()
    if not target or not url_has_allowed_host_and_scheme(
        target,
        allowed_hosts={request.get_host()},
        require_https=request.is_secure(),
    ):
        target = reverse("management:index")

    parts = urlsplit(target)
    target = urlunsplit(("", "", parts.path, parts.query, parts.fragment))
    previous = parse_qs(parts.query)
    destination = scope_url(request, target, scope=scope, reset=True)
    retained = parse_qs(urlsplit(destination).query)
    if any(
        key not in retained
        for key in previous
        if key.startswith("page") or key in {"unit", "project", "contract", "program", "portfolio"}
    ):
        messages.info(request, gettext("Pagination and dependent filters were reset for the new scope."))
    if request.POST.get("scope_inactive") == "1":
        from django.http import QueryDict

        parts = urlsplit(destination)
        query = QueryDict(parts.query, mutable=True)
        query["scope_inactive"] = "1"
        destination = urlunsplit(("", "", parts.path, query.urlencode(), parts.fragment))
    return redirect(destination)


@login_required
@require_safe
def index(request: HttpRequest) -> HttpResponse:
    from core.models import CapabilityCode
    from core.module_access import availability_for_request
    from core.navigation import OVERVIEW_SECTIONS, management_navigation_state, sidebar_navigation
    from core.permissions import CapabilityGrants
    from work.models import TERMINAL_TASK_STATUSES, Task

    grants = CapabilityGrants(request.user)
    if settings_first_navigation(request.user, grants=grants):
        return redirect("management:settings-overview")
    # People who work tasks start at their tasks; readers start at the first area they can read.
    if grants.allows(CapabilityCode.TASKS_MANAGE, "execute") or (
        Task.objects.filter(assignee=request.user).exclude(status__in=TERMINAL_TASK_STATUSES).exists()
    ):
        return redirect("management:task-list")
    sections = sidebar_navigation(
        management_navigation_state(request),
        compliance_access=can_access_compliance(request.user),
        allows=grants.allows,
        availability=availability_for_request(request),
    )
    for section in sections:
        if section["key"] in OVERVIEW_SECTIONS:
            return redirect(f"management:{section['key']}-overview")
    return redirect("management:task-list")


@login_required
@require_GET
def group_overview(request: HttpRequest, section: str) -> HttpResponse:
    selected = getattr(request, "management_unit_scope", None)
    context = build_management_dashboard(request.user, str(selected.pk) if selected else "", section=section)

    context["filters"]["scope_label"] = scope_label(request)
    context["overview_section"] = section
    context["overview_label"] = SECTIONS[section]
    context["overview_description"] = {
        "governance": gettext(
            "How governance decisions are progressing, which guiding documents need review "
            "and what to address first."
        ),
        "grc": gettext(
            "Residual risk exposure, compliance posture and the risk and compliance decisions waiting for you."
        ),
        "management": gettext(
            "Progress of IT strategy and tactical plans, objectives and indicators in attention."
        ),
        "portfolio": gettext(
            "Contracts by status and renewal, critical services and projects, "
            "and the processes and suppliers that need action."
        ),
        "operation": gettext("Publications by state and processing queue health in your authorized scope."),
    }[section]
    # A count at zero that would flag attention when raised leaves the strip for one "Nothing pending in" line;
    # a figure in a tone (indicators without a measurement), a percentage or an inventory keeps its place.
    # The key is not "clear": on an item without it, a template lookup would call dict.clear().
    for item in context["kpis"]:
        item["nothing_pending"] = (
            item.get("format") == "number" and item["value"] == 0 and item.get("tone") == "default"
        )
    for item in context["planning_overview"]:
        item["nothing_pending"] = item.get("attention") is False
    context["kpis_clear"] = [item for item in context["kpis"] if item["nothing_pending"]]
    context["planning_clear"] = [item for item in context["planning_overview"] if item["nothing_pending"]]
    # Distribution charts shown for this group, in reading order.
    context["donuts"] = [
        (key, context["charts"][key])
        for key in {
            "governance": ("decisions",),
            "portfolio": ("contract_status", "renewals"),
            "operation": ("publications", "jobs"),
        }.get(section, ())
        if key in context["charts"]
    ]
    if (
        section == "grc"
        and can_access_compliance(request.user)
        and current_availability().route_enabled("compliance:program-list")
    ):
        context["compliance_dashboard"] = build_compliance_dashboard(request.user)
        # Readers keep the details folded; people who work compliance or audit it see them open.
        context["compliance_open"] = any(
            has_action_capability(request.user, capability, action)
            for capability, action in (
                (CapabilityCode.COMPLIANCE_ASSURANCE_READ, "read"),
                (CapabilityCode.COMPLIANCE_PROGRAMS_MANAGE, "update"),
                (CapabilityCode.COMPLIANCE_PROGRAMS_REVIEW, "review"),
                (CapabilityCode.COMPLIANCE_EXTERNAL_AUDIT_MANAGE, "update"),
                (CapabilityCode.COMPLIANCE_FINDINGS_MANAGE, "update"),
            )
        )
    return render(request, "management/dashboard.html", context)


@login_required
@require_GET
def global_search(request: HttpRequest) -> HttpResponse:
    """Records matching the quick navigation query, limited to what the user may open."""
    from governance.services.global_search import search_records

    response = JsonResponse({"results": search_records(request, request.GET.get("q", ""))})
    response["Cache-Control"] = "private, no-store"
    return response


@login_required
@require_GET
def help_center(request: HttpRequest) -> HttpResponse:
    return render(request, "management/help.html")


@login_required
@require_GET
def my_access(request: HttpRequest) -> HttpResponse:
    """The signed-in user's own role assignments, read-only."""
    assignments = request.user.role_assignments.select_related("role", "unit")
    return render(request, "management/my_access.html", {"assignments": assignments, "read_only": True})


def _notification_severity_query(severity: str) -> Q:
    if severity == NotificationSeverity.ACTION:
        # Unread returns ask for corrections while keeping their warning tone.
        return Q(severity=severity) | (
            Q(severity=NotificationSeverity.WARNING, read_at__isnull=True) & ~Q(about="")
        )
    return Q(severity=severity) if severity else Q()


def _notification_drawer_context(user) -> dict:
    return {
        # Unread first: the pill counts them, so the drawer must not hide them behind read ones.
        "notifications": Notification.objects.filter(recipient=user)
        .annotate(action_required=_notification_severity_query(NotificationSeverity.ACTION))
        .order_by(F("read_at").desc(nulls_first=True), "-created_at")[:10],
        "unread_count": Notification.objects.filter(recipient=user, read_at=None).count(),
    }


def filter_notifications(user, params) -> tuple:
    """The user's own notifications as their page lists them; invalid filter values are dropped.

    The page and the API share it; returns the queryset, query, reading state, severity and category.
    """
    notifications = Notification.objects.filter(recipient=user)
    query = params.get("q", "").strip()
    read_state = params.get("read", "").strip()
    severity = params.get("severity", "").strip()
    category = params.get("category", "").strip()
    if category not in {"", *NotificationCategory.values}:
        category = ""
    if read_state not in {"", "unread", "read"}:
        read_state = ""
    if severity not in {"", *NotificationSeverity.values}:
        severity = ""
    if query:
        notifications = notifications.filter(Q(title__icontains=query) | Q(message__icontains=query))

    def _filter_read_state(notifications, read_state):
        if read_state == "unread":
            notifications = notifications.filter(read_at__isnull=True)
        elif read_state == "read":
            notifications = notifications.filter(read_at__isnull=False)
        return notifications

    notifications = filter_options(
        notifications, params, "read", read_state, _filter_read_state, allowed=("read", "unread")
    )

    notifications = filter_options(
        notifications,
        params,
        "severity",
        severity,
        lambda rows, value: rows.filter(_notification_severity_query(value)),
        allowed=NotificationSeverity.values,
    )

    notifications = filter_field(
        notifications, params, "category", "category", default=category, allowed=NotificationCategory.values
    )
    return notifications, query, read_state, severity, category


def mark_notification_read(notification) -> None:
    if not notification.read_at:
        notification.read_at = timezone.now()
        notification.save(update_fields=["read_at", "updated_at"])


def mark_all_notifications_read(user, severity: str = "") -> int:
    now = timezone.now()
    unread = Notification.objects.filter(recipient=user, read_at__isnull=True)
    if severity in NotificationSeverity.values:
        unread = unread.filter(_notification_severity_query(severity))
    return unread.update(read_at=now, updated_at=now)


@login_required
def notification_list(request: HttpRequest) -> HttpResponse:
    if request.GET.get("_fragment") == "drawer":
        return render(
            request, "management/_notification_drawer.html", _notification_drawer_context(request.user)
        )
    notifications, query, read_state, severity, category = filter_notifications(request.user, request.GET)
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
            choice_filter(
                "category",
                gettext("Category"),
                category,
                NotificationCategory.choices,
                empty_label=gettext("All categories"),
            ),
        ],
        active_labels=[
            gettext("search: “{value0}”").format(value0=f"{query}") if query else None,
            {"unread": gettext("unread"), "read": gettext("read")}.get(read_state),
            dict(NotificationSeverity.choices).get(severity),
            dict(NotificationCategory.choices).get(category),
        ],
    )
    return render(
        request,
        "management/notification_list.html",
        {"page": page, "query": query, "read_state": read_state, "severity": severity, **filters},
    )


@login_required
def notification_settings(request: HttpRequest) -> HttpResponse:
    """How each kind of notification reaches the user's inbox: each one, a daily digest, or not at all."""
    stored = dict(
        NotificationPreference.objects.filter(user=request.user).values_list("category", "delivery")
    )
    if request.method == "POST":
        for category in NotificationCategory.values:
            delivery = request.POST.get(category, EmailDelivery.IMMEDIATE)
            if delivery not in EmailDelivery.values:
                delivery = EmailDelivery.IMMEDIATE
            if stored.get(category, EmailDelivery.IMMEDIATE) != delivery:
                NotificationPreference.objects.update_or_create(
                    user=request.user, category=category, defaults={"delivery": delivery}
                )
        messages.success(request, gettext("Notification settings saved."))
        return redirect("management:notification-settings")
    return render(
        request,
        "management/notification_settings.html",
        {
            "rows": [
                (value, label, stored.get(value, EmailDelivery.IMMEDIATE))
                for value, label in NotificationCategory.choices
            ],
            "deliveries": EmailDelivery.choices,
        },
    )


@login_required
@require_POST
def notification_read_all(request: HttpRequest) -> HttpResponse:
    # The drawer may scope this to the severity being triaged; anything else marks all.
    mark_all_notifications_read(request.user, request.POST.get("severity", ""))
    return _notification_read_response(request)


@login_required
@require_GET
def notification_open(request: HttpRequest, pk) -> HttpResponse:
    notification = get_object_or_404(Notification, pk=pk, recipient=request.user)
    mark_notification_read(notification)
    link = notification.link
    if link and url_has_allowed_host_and_scheme(
        link, allowed_hosts={request.get_host()}, require_https=request.is_secure()
    ):
        return redirect(link)
    return redirect("management:notification-list")


@login_required
@require_POST
def notification_read(request: HttpRequest, pk) -> HttpResponse:
    notification = get_object_or_404(Notification, pk=pk, recipient=request.user)
    mark_notification_read(notification)
    return _notification_read_response(request)


def _notification_read_response(request: HttpRequest) -> HttpResponse:
    """The drawer refreshed in place, or back to the list page the person was on (its filters and page)."""
    if request.headers.get("HX-Request"):
        response = render(
            request, "management/_notification_drawer.html", _notification_drawer_context(request.user)
        )
        patch_vary_headers(response, ["HX-Request"])
        return response
    target = request.POST.get("next", "")
    if target.startswith(reverse("management:notification-list")) and url_has_allowed_host_and_scheme(
        target, allowed_hosts={request.get_host()}, require_https=request.is_secure()
    ):
        return redirect(target)
    return redirect("management:notification-list")
