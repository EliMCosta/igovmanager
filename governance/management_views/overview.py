from __future__ import annotations

from urllib.parse import parse_qs, urlsplit, urlunsplit

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.db import transaction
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
    DEFAULT_TASK_DUE_SOON_DAYS,
    MAX_TASK_DUE_SOON_DAYS,
    MIN_TASK_DUE_SOON_DAYS,
    NOTIFICATION_EVENT_METADATA,
    CapabilityCode,
    EmailDelivery,
    EmailServiceConfiguration,
    EmailTransport,
    Notification,
    NotificationCategory,
    NotificationEventPreference,
    NotificationEventType,
    NotificationPreference,
    NotificationSeverity,
    NotificationUserSettings,
    event_delivery_by_category,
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
    availability = availability_for_request(request)
    sections = sidebar_navigation(
        management_navigation_state(request),
        compliance_access=can_access_compliance(request.user),
        allows=grants.allows,
        availability=availability,
    )
    for section in sections:
        if section["key"] in OVERVIEW_SECTIONS:
            overview_route = f"management:{section['key']}-overview"
            if availability.route_enabled(overview_route):
                return redirect(overview_route)
            if section["items"]:
                return redirect(section["items"][0]["url"])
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
            "How governance decisions are progressing, which guiding documents and enterprise architecture "
            "records need review and what to address first."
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
        "transparency": gettext("Publications by state and those awaiting review in your authorized scope."),
        "operation": gettext("Processing queue health in your authorized scope."),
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
            "governance": ("decisions", "architecture_layers"),
            "portfolio": ("contract_status", "renewals"),
            "transparency": ("publications",),
            "operation": ("jobs",),
        }.get(section, ())
        if key in context["charts"]
    ]
    if (
        section == "grc"
        and can_access_compliance(request.user)
        and current_availability().route_enabled("compliance:program-list")
    ):
        context["compliance_dashboard"] = build_compliance_dashboard(
            request.user,
            posture=context.pop("_compliance_posture", None),
        )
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

    The page and the API share it; returns queryset, query, reading state, severity, category and event_type.
    """
    notifications = Notification.objects.filter(recipient=user)
    query = params.get("q", "").strip()
    read_state = params.get("read", "").strip()
    severity = params.get("severity", "").strip()
    category = params.get("category", "").strip()
    event_type = params.get("event_type", "").strip()
    if category not in {"", *NotificationCategory.values}:
        category = ""
    if event_type not in {"", *NotificationEventType.values}:
        event_type = ""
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
    notifications = filter_field(
        notifications,
        params,
        "event_type",
        "event_type",
        default=event_type,
        allowed=NotificationEventType.values,
    )
    return notifications, query, read_state, severity, category, event_type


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
    notifications, query, read_state, severity, category, event_type = filter_notifications(
        request.user, request.GET
    )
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
            choice_filter(
                "event_type",
                gettext("Event type"),
                event_type,
                NotificationEventType.choices,
                empty_label=gettext("All events"),
            ),
        ],
        active_labels=[
            gettext("search: “{value0}”").format(value0=f"{query}") if query else None,
            {"unread": gettext("unread"), "read": gettext("read")}.get(read_state),
            dict(NotificationSeverity.choices).get(severity),
            dict(NotificationCategory.choices).get(category),
            dict(NotificationEventType.choices).get(event_type),
        ],
    )
    return render(
        request,
        "management/notification_list.html",
        {"page": page, "query": query, "read_state": read_state, "severity": severity, **filters},
    )


def _notification_preference_groups(stored_categories: dict[str, str], stored_events: dict[str, str]):
    delivery_labels = dict(EmailDelivery.choices)
    groups = []
    for category_value, category_label in [*NotificationCategory.choices, (None, gettext("Discussion"))]:
        category_delivery = stored_categories.get(category_value, EmailDelivery.IMMEDIATE)
        events = []
        for event_value, event_label in NotificationEventType.choices:
            meta_category, description = NOTIFICATION_EVENT_METADATA[event_value]
            if meta_category != category_value:
                continue
            override = stored_events.get(event_value, "")
            inherited = event_delivery_by_category(event_value, stored_categories)
            default_label = (
                ", ".join(
                    f"{NotificationCategory(area).label}: {delivery_labels[value]}"
                    for area, value in inherited.items()
                )
                if meta_category is None
                else delivery_labels[category_delivery]
            )
            events.append(
                {
                    "value": event_value,
                    "field_name": f"event:{event_value}",
                    "label": event_label,
                    "description": description,
                    "delivery": override,
                    "default_label": default_label,
                    "customized": bool(override),
                }
            )
        groups.append(
            {
                "category": category_value,
                "label": category_label,
                "delivery": category_delivery,
                "delivery_label": delivery_labels.get(category_delivery, category_delivery),
                "events": events,
                "customized_count": sum(1 for item in events if item["customized"]),
            }
        )
    return groups


@login_required
def notification_settings(request: HttpRequest) -> HttpResponse:
    """How each domain and event type reaches the user's inbox: immediate, daily digest, or in-app only."""
    stored = dict(
        NotificationPreference.objects.filter(user=request.user).values_list("category", "delivery")
    )
    stored_events = dict(
        NotificationEventPreference.objects.filter(user=request.user).values_list("event_type", "delivery")
    )
    user_settings = NotificationUserSettings.objects.filter(user=request.user).first()
    due_soon_days = user_settings.task_due_soon_days if user_settings else DEFAULT_TASK_DUE_SOON_DAYS
    due_soon_error = ""

    if request.method == "POST":
        if "task_due_soon_days" in request.POST:
            raw_days = request.POST.get("task_due_soon_days", "").strip()
            try:
                parsed_days = int(raw_days)
                if not MIN_TASK_DUE_SOON_DAYS <= parsed_days <= MAX_TASK_DUE_SOON_DAYS:
                    raise ValueError
            except ValueError:
                due_soon_error = gettext("Choose between {min} and {max} days before the due date.").format(
                    min=MIN_TASK_DUE_SOON_DAYS, max=MAX_TASK_DUE_SOON_DAYS
                )
            else:
                due_soon_days = parsed_days
        categories = {key: request.POST[key] for key in NotificationCategory.values if key in request.POST}
        events = {
            key: request.POST[f"event:{key}"]
            for key in NotificationEventType.values
            if f"event:{key}" in request.POST
        }
        invalid_delivery = any(value not in EmailDelivery.values for value in categories.values()) or any(
            value not in {*EmailDelivery.values, "", "INHERIT"} for value in events.values()
        )
        if not due_soon_error and not invalid_delivery:
            with transaction.atomic():
                if "task_due_soon_days" in request.POST and (
                    user_settings or due_soon_days != DEFAULT_TASK_DUE_SOON_DAYS
                ):
                    NotificationUserSettings.objects.update_or_create(
                        user=request.user, defaults={"task_due_soon_days": due_soon_days}
                    )
                for category, delivery in categories.items():
                    if stored.get(category, EmailDelivery.IMMEDIATE) != delivery:
                        NotificationPreference.objects.update_or_create(
                            user=request.user, category=category, defaults={"delivery": delivery}
                        )
                for event_type, delivery in events.items():
                    if delivery in {"", "INHERIT"}:
                        NotificationEventPreference.objects.filter(
                            user=request.user, event_type=event_type
                        ).delete()
                    elif stored_events.get(event_type) != delivery:
                        NotificationEventPreference.objects.update_or_create(
                            user=request.user, event_type=event_type, defaults={"delivery": delivery}
                        )
            messages.success(request, gettext("Notification settings saved."))
            return redirect("management:notification-settings")
        if invalid_delivery:
            messages.error(request, gettext("Select a valid e-mail delivery preference."))

    email_config = EmailServiceConfiguration.load()
    groups = _notification_preference_groups(stored, stored_events)
    return render(
        request,
        "management/notification_settings.html",
        {
            "rows": [
                (value, label, stored.get(value, EmailDelivery.IMMEDIATE))
                for value, label in NotificationCategory.choices
            ],
            "groups": groups,
            "deliveries": EmailDelivery.choices,
            "due_soon_days": due_soon_days,
            "due_soon_min": MIN_TASK_DUE_SOON_DAYS,
            "due_soon_max": MAX_TASK_DUE_SOON_DAYS,
            "due_soon_error": due_soon_error,
            "user_has_email": bool(request.user.email),
            "email_service_disabled": email_config.transport == EmailTransport.DISABLED,
        },
        status=400 if request.method == "POST" else 200,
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
