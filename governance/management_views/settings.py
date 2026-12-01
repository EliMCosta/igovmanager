from __future__ import annotations

from django.conf import settings as django_settings
from django.contrib import messages
from django.contrib.auth import get_user_model
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import (
    Count,
    Prefetch,
    Q,
)
from django.http import HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import translation
from django.utils.html import format_html
from django.utils.translation import gettext, gettext_lazy
from django.views.decorators.debug import sensitive_post_parameters
from django.views.decorators.http import require_http_methods, require_POST

from core.email_transport import EmailDeliveryError, send_test_email
from core.forms import person_label
from core.list_filters import (
    apply_sort,
    choice_filter,
    filter_field,
    filter_options,
    list_filter_context,
    search_filter,
)
from core.local_accounts import PasswordExceptionReporterFilter
from core.models import (
    EMAIL_API_DEFAULT_ENDPOINTS,
    AccessRole,
    AssignmentSource,
    AuditEvent,
    CapabilityCode,
    EmailServiceConfiguration,
    EmailTransport,
    GovernanceSettings,
    JobPosition,
    JobPositionKind,
    ModuleConfiguration,
    OrganizationUnit,
    Position,
    RoleAssignment,
    SegregationRule,
    UserIdentity,
    UserIdentitySource,
)
from core.module_access import MODULES, availability_for_request, default_disabled_module_keys
from core.module_forms import ModuleConfigurationForm
from core.permissions import (
    has_action_capability,
    is_access_administrator,
)
from core.positions import delete_position, save_position
from core.sod import lock_access_changes
from governance.forms import (
    AccessRoleForm,
    EmailServiceConfigurationForm,
    EmailServiceTestForm,
    JobPositionForm,
    OrganizationUnitForm,
    PositionForm,
    ReferenceValueForm,
    ResponsibleForm,
    RoleAssignmentForm,
    SegregationRuleForm,
)
from governance.management_views.common import (
    _is_valid_uuid,
    _page,
    global_capabilities_required,
)
from governance.models import (
    ReferenceValue,
    ReferenceValueKind,
)
from integrations.models import GLPIConnection
from work.flow_models import CalendarDay


def _require_config_action(request, capability: str, action: str) -> None:
    if not has_action_capability(request.user, capability, action, unit_id=""):
        raise PermissionDenied


@global_capabilities_required(CapabilityCode.SETTINGS_ACCESS_ROLES_MANAGE)
@require_http_methods(["GET", "POST"])
def module_settings(request: HttpRequest) -> HttpResponse:
    if request.method == "POST":
        _require_config_action(request, CapabilityCode.SETTINGS_ACCESS_ROLES_MANAGE, "update")
    availability = availability_for_request(request)
    form = ModuleConfigurationForm(
        request.POST if request.method == "POST" else None,
        initial={"enabled_keys": [key for key in MODULES if key not in availability.disabled]},
    )
    if request.method == "POST" and form.is_valid():
        disabled = sorted(set(MODULES) - set(form.cleaned_data["enabled_keys"]))
        with transaction.atomic():
            ModuleConfiguration.objects.get_or_create(
                pk=1, defaults={"disabled_keys": default_disabled_module_keys()}
            )
            configuration = ModuleConfiguration.objects.select_for_update().get(pk=1)
            before = list(configuration.disabled_keys)
            configuration.disabled_keys = disabled
            configuration.save(update_fields=["disabled_keys"])
            AuditEvent.append(
                action="settings.modules.saved",
                object_type="ModuleConfiguration",
                object_id="1",
                actor=request.user,
                before={"disabled_keys": before},
                after={"disabled_keys": disabled},
            )
        messages.success(request, gettext("Updated modules and menus."))
        return redirect("management:module-settings")
    enabled = set(form["enabled_keys"].value() or ())
    tree = {}
    for module in MODULES.values():
        parent = tree.get(module.parent)
        tree[module.key] = node = {
            "key": module.key,
            "label": module.label,
            "ancestors": (*parent["ancestors"], module.parent) if parent else (),
            "checked": module.key in enabled,
            "saved": module.key not in availability.disabled,
            "children": [],
        }
        if parent:
            parent["children"].append(node)
    return render(
        request,
        "management/module_settings.html",
        {
            "form": form,
            "sections": [node for node in tree.values() if not node["ancestors"]],
            "can_update": has_action_capability(
                request.user, CapabilityCode.SETTINGS_ACCESS_ROLES_MANAGE, "update", unit_id=""
            ),
        },
    )


def _setup_steps(user) -> list[dict]:
    """What a new installation still needs, shown to whoever can do each step; empty once all are done."""

    def can(capability, action):
        return has_action_capability(user, capability, action, unit_id="")

    steps = []
    if can(CapabilityCode.SETTINGS_REFERENCE_DATA_MANAGE, "update"):
        profile = GovernanceSettings.load()
        # The stored default name is "Organization" in the language that created the settings.
        default_names = {""}
        for code, _label in django_settings.LANGUAGES:
            with translation.override(code):
                default_names.add(gettext("Organization"))
        steps.append(
            {
                "label": gettext("Complete the organization profile"),
                "hint": gettext("Name the organization, choose its currency and check the time zone."),
                "done": bool(profile.currency) and profile.organization_name.strip() not in default_names,
                "url": reverse("management:governance-profile-edit"),
            }
        )
    if can(CapabilityCode.SETTINGS_UNITS_MANAGE, "create"):
        steps.append(
            {
                "label": gettext("Create the organizational units"),
                "hint": gettext("Units scope records, responsibilities and access."),
                "done": OrganizationUnit.objects.filter(active=True).exists(),
                "url": reverse("management:unit-list"),
            }
        )
    if can(CapabilityCode.SETTINGS_ACCESS_ROLES_MANAGE, "update"):
        steps.append(
            {
                "label": gettext("Choose the modules"),
                "hint": gettext("Turn off the modules the organization will not use."),
                "done": ModuleConfiguration.objects.filter(pk=1).exists(),
                "url": reverse("management:module-settings"),
            }
        )
    if can(CapabilityCode.SETTINGS_ACCESS_ASSIGNMENTS_MANAGE, "create"):
        steps.append(
            {
                "label": gettext("Assign roles to people"),
                "hint": gettext("People see and change only what their roles allow."),
                "done": RoleAssignment.objects.exists(),
                "url": reverse("management:role-assignment-create"),
            }
        )
    if all(step["done"] for step in steps):
        return []
    # Directory sign-in is set in the server environment and some organizations never use it.
    steps.append(
        {
            "label": gettext("Directory sign-in (optional)"),
            "hint": gettext(
                "Set LDAP_URI in the server environment to sign people in with directory accounts."
            ),
            "done": bool(django_settings.LDAP_URI),
            "optional": True,
        }
    )
    return steps


@login_required
def settings_overview(request: HttpRequest) -> HttpResponse:
    from governance.services.releases import can_configure_executors

    settings_capabilities = (
        CapabilityCode.SETTINGS_ACCESS_CATALOG_VIEW,
        CapabilityCode.SETTINGS_ACCESS_ROLES_MANAGE,
        CapabilityCode.SETTINGS_ACCESS_ASSIGNMENTS_MANAGE,
        CapabilityCode.SETTINGS_SOD_MANAGE,
        CapabilityCode.SETTINGS_USERS_MANAGE,
        CapabilityCode.SETTINGS_UNITS_MANAGE,
        CapabilityCode.SETTINGS_REFERENCE_DATA_MANAGE,
        CapabilityCode.SETTINGS_FLOWS_MANAGE,
        CapabilityCode.SETTINGS_INTEGRATIONS_VIEW,
        CapabilityCode.SETTINGS_INTEGRATIONS_MANAGE,
    )
    if not (
        is_access_administrator(request.user)
        or any(
            has_action_capability(request.user, capability, "read", unit_id="")
            for capability in settings_capabilities
        )
    ):
        raise PermissionDenied
    setup_steps = _setup_steps(request.user)
    return render(
        request,
        "management/settings_overview.html",
        {
            "setup_steps": [step for step in setup_steps if not step["done"]],
            "setup_completed": [step for step in setup_steps if step["done"]],
            "setup_pending": sum(not step["done"] and not step.get("optional") for step in setup_steps),
            "can_manage_organization": has_action_capability(
                request.user, CapabilityCode.SETTINGS_REFERENCE_DATA_MANAGE, "update", unit_id=""
            ),
            "user_count": get_user_model().objects.count(),
            "role_count": AccessRole.objects.filter(active=True).count(),
            "unit_count": OrganizationUnit.objects.filter(active=True).count(),
            "integration_count": GLPIConnection.objects.filter(enabled=True).count(),
            "reference_count": ReferenceValue.objects.filter(active=True).count(),
            "can_view_units": has_action_capability(
                request.user, CapabilityCode.SETTINGS_UNITS_MANAGE, "read", unit_id=""
            ),
            "can_view_integrations": has_action_capability(
                request.user, CapabilityCode.SETTINGS_INTEGRATIONS_VIEW, "read", unit_id=""
            )
            or has_action_capability(
                request.user, CapabilityCode.SETTINGS_INTEGRATIONS_MANAGE, "read", unit_id=""
            ),
            "can_manage_flows": has_action_capability(
                request.user, CapabilityCode.SETTINGS_FLOWS_MANAGE, "update", unit_id=""
            ),
            "calendar_day_count": CalendarDay.objects.count(),
            "can_view_reference_data": has_action_capability(
                request.user, CapabilityCode.SETTINGS_REFERENCE_DATA_MANAGE, "read", unit_id=""
            ),
            # Integration configuration maintains release executors too: reach them here (XCUT-05).
            "can_configure_executors": can_configure_executors(request.user),
            "email_service_label": EmailServiceConfiguration.load().summary_label,
        },
    )


def _email_settings_context(request, config, form, test_form):
    can_update = has_action_capability(
        request.user, CapabilityCode.SETTINGS_INTEGRATIONS_MANAGE, "update", unit_id=""
    )
    can_test = has_action_capability(
        request.user, CapabilityCode.SETTINGS_INTEGRATIONS_MANAGE, "execute", unit_id=""
    )
    allowed_origins = sorted(getattr(django_settings, "EMAIL_API_ALLOWED_ORIGINS", ()))
    private_origins = sorted(getattr(django_settings, "EMAIL_API_ALLOWED_PRIVATE_ORIGINS", ()))
    persisted = not config._state.adding
    return {
        "config": config,
        "form": form,
        "test_form": test_form,
        "can_update": can_update,
        "can_test": can_test,
        "has_smtp_password": bool(persisted and config.smtp_password),
        "has_api_secret": bool(persisted and config.api_secret),
        "provider_endpoints": EMAIL_API_DEFAULT_ENDPOINTS,
        "allowed_origins": allowed_origins,
        "private_origins": private_origins,
        "env_email_backend": django_settings.EMAIL_BACKEND,
        "env_from_email": django_settings.DEFAULT_FROM_EMAIL,
        "transport_disabled": config.transport == EmailTransport.DISABLED,
    }


@global_capabilities_required(
    CapabilityCode.SETTINGS_INTEGRATIONS_VIEW,
    CapabilityCode.SETTINGS_INTEGRATIONS_MANAGE,
)
@require_http_methods(["GET", "POST"])
@transaction.atomic
def email_settings(request: HttpRequest) -> HttpResponse:
    if request.method == "POST":
        _require_config_action(request, CapabilityCode.SETTINGS_INTEGRATIONS_MANAGE, "update")
    config = EmailServiceConfiguration.load(for_update=request.method == "POST")
    form = EmailServiceConfigurationForm(request.POST or None, instance=config)
    test_form = EmailServiceTestForm(initial={"recipient_email": request.user.email or ""})
    if request.method == "POST" and form.is_valid():
        instance = form.save(commit=False)
        instance.updated_by = request.user
        instance.save()
        messages.success(request, gettext("E-mail service configuration saved."))
        return redirect("management:email-settings")
    if not has_action_capability(
        request.user, CapabilityCode.SETTINGS_INTEGRATIONS_MANAGE, "update", unit_id=""
    ):
        for field in form.fields.values():
            field.disabled = True
    return render(
        request,
        "management/email_settings.html",
        _email_settings_context(request, config, form, test_form),
    )


@global_capabilities_required(CapabilityCode.SETTINGS_INTEGRATIONS_MANAGE)
@require_POST
def email_settings_test(request: HttpRequest) -> HttpResponse:
    _require_config_action(request, CapabilityCode.SETTINGS_INTEGRATIONS_MANAGE, "execute")
    config = EmailServiceConfiguration.load()
    test_form = EmailServiceTestForm(request.POST)
    if not test_form.is_valid():
        messages.error(request, gettext("Enter a valid recipient e-mail address to send a test message."))
        return redirect("management:email-settings")
    recipient_email = test_form.cleaned_data["recipient_email"]
    try:
        send_test_email(recipient_email=recipient_email, actor=request.user, config=config)
    except (EmailDeliveryError, ValidationError, OSError) as exc:
        detail = "; ".join(exc.messages) if isinstance(exc, ValidationError) else str(exc)
        messages.error(
            request,
            gettext("Test e-mail failed: %(error)s") % {"error": detail[:300]},
        )
    else:
        messages.success(
            request,
            gettext("Test e-mail sent to %(recipient)s.") % {"recipient": recipient_email},
        )
    return redirect("management:email-settings")


UNIT_SORT_FIELDS = {"code": "code", "name": "name", "parent": "parent__name", "status": "active"}


@global_capabilities_required(CapabilityCode.SETTINGS_UNITS_MANAGE)
def unit_list(request: HttpRequest) -> HttpResponse:
    units = (
        OrganizationUnit.objects.select_related("parent")
        .prefetch_related(Prefetch("positions", queryset=Position.objects.select_related("occupant")))
        .annotate(
            position_total=Count("positions", distinct=True),
            position_filled=Count("positions", filter=Q(positions__occupant__isnull=False), distinct=True),
        )
    )
    query = request.GET.get("q", "").strip()
    active = request.GET.get("active", "").strip()
    if active not in {"", "yes", "no"}:
        active = ""
    if query:
        units = units.filter(
            Q(code__icontains=query)
            | Q(name__icontains=query)
            | Q(parent__code__icontains=query)
            | Q(parent__name__icontains=query)
        )

    units = filter_field(
        units, request.GET, "active", "active", default=active, allowed={"", "yes", "no"}, true_value="yes"
    )
    parent_choices = [("root", gettext("Top-level units"))]
    parent_choices += [(str(unit.pk), str(unit)) for unit in OrganizationUnit.objects.order_by("code")]
    parent = request.GET.get("parent", "")
    if parent == "root":
        units = units.filter(parent__isnull=True)
    elif parent in dict(parent_choices):
        units = units.filter(parent_id=parent)
    else:
        parent = ""
    page = _page(request, apply_sort(units, request, UNIT_SORT_FIELDS, default=("code", "pk")))
    filters = list_filter_context(
        clear_url=reverse("management:unit-list"),
        total=page.paginator.count,
        filter_id="unit-filters",
        controls=[
            search_filter(
                "q",
                gettext("Search"),
                query,
                placeholder=gettext("Code, unit or higher unit"),
            ),
            choice_filter("parent", gettext("Upper unit"), parent, parent_choices),
            choice_filter(
                "active",
                gettext("Status"),
                active,
                [("yes", gettext("Active")), ("no", gettext("Inactive"))],
                empty_label=gettext("All statuses"),
            ),
        ],
        active_labels=[
            gettext("search: “{value0}”").format(value0=f"{query}") if query else None,
            {"yes": gettext("Active units"), "no": gettext("inactive units")}.get(active),
            dict(parent_choices).get(parent),
        ],
    )
    return render(
        request,
        "management/unit_list.html",
        {"units": page, "page": page, "query": query, "active": active, **filters},
    )


@global_capabilities_required(CapabilityCode.SETTINGS_UNITS_MANAGE)
def unit_edit(request: HttpRequest, pk=None) -> HttpResponse:
    _require_config_action(
        request,
        CapabilityCode.SETTINGS_UNITS_MANAGE,
        "update" if pk else "create",
    )
    unit = get_object_or_404(OrganizationUnit, pk=pk) if pk else None
    form = OrganizationUnitForm(request.POST or None, instance=unit)
    if request.method == "POST" and form.is_valid():
        _require_config_action(
            request,
            CapabilityCode.SETTINGS_UNITS_MANAGE,
            "update" if unit else "create",
        )
        with transaction.atomic():
            form.save()
            AuditEvent.append(
                action="settings.unit.saved",
                object_type="OrganizationUnit",
                object_id=str(form.instance.pk),
                actor=request.user,
                after={"code": form.instance.code, "active": form.instance.active},
            )
        messages.success(request, gettext("Unit saved."))
        return redirect("management:unit-list")
    return render(
        request,
        "management/form.html",
        {
            "form": form,
            "title": gettext_lazy("Organizational unit"),
            "cancel_url": reverse("management:unit-list"),
        },
    )


@global_capabilities_required(CapabilityCode.SETTINGS_UNITS_MANAGE)
def job_position_list(request: HttpRequest) -> HttpResponse:
    items = JobPosition.objects.annotate(
        seat_total=Count("career_seats", distinct=True) + Count("function_seats", distinct=True)
    )
    query = request.GET.get("q", "").strip()
    kind = request.GET.get("kind", "").strip()
    active = request.GET.get("active", "").strip()
    if kind not in JobPositionKind.values:
        kind = ""
    if active not in {"", "yes", "no"}:
        active = ""
    if query:
        items = items.filter(Q(code__icontains=query) | Q(name__icontains=query))

    items = filter_field(items, request.GET, "kind", "kind", default=kind, allowed=JobPositionKind.values)

    items = filter_field(
        items, request.GET, "active", "active", default=active, allowed={"", "yes", "no"}, true_value="yes"
    )
    page = _page(request, items.order_by(*(JobPosition._meta.ordering or ("code",)), "pk"))
    filters = list_filter_context(
        clear_url=reverse("management:job-position-list"),
        total=page.paginator.count,
        filter_id="job-position-filters",
        controls=[
            search_filter("q", gettext("Search"), query, placeholder=gettext("Code or name")),
            choice_filter(
                "kind", gettext("Kind"), kind, JobPositionKind.choices, empty_label=gettext("All kinds")
            ),
            choice_filter(
                "active",
                gettext("Status"),
                active,
                [("yes", gettext("Active")), ("no", gettext("Inactive"))],
                empty_label=gettext("All statuses"),
            ),
        ],
        active_labels=[
            gettext("search: “{value0}”").format(value0=f"{query}") if query else None,
            JobPositionKind(kind).label if kind else None,
            {"yes": gettext("Active"), "no": gettext("Inactive")}.get(active),
        ],
    )
    return render(
        request,
        "management/job_position_list.html",
        {
            "items": page,
            "page": page,
            "can_create": has_action_capability(
                request.user, CapabilityCode.SETTINGS_UNITS_MANAGE, "create", unit_id=""
            ),
            "can_update": has_action_capability(
                request.user, CapabilityCode.SETTINGS_UNITS_MANAGE, "update", unit_id=""
            ),
            **filters,
        },
    )


@global_capabilities_required(CapabilityCode.SETTINGS_UNITS_MANAGE)
def job_position_edit(request: HttpRequest, pk=None) -> HttpResponse:
    action = "update" if pk else "create"
    _require_config_action(request, CapabilityCode.SETTINGS_UNITS_MANAGE, action)
    item = get_object_or_404(JobPosition, pk=pk) if pk else None
    form = JobPositionForm(request.POST or None, instance=item)
    if request.method == "POST" and form.is_valid():
        with transaction.atomic():
            form.save()
            AuditEvent.append(
                action="settings.job-position.saved",
                object_type="JobPosition",
                object_id=str(form.instance.pk),
                actor=request.user,
                after={
                    "kind": form.instance.kind,
                    "code": form.instance.code,
                    "active": form.instance.active,
                },
            )
        messages.success(request, gettext("Career position or function saved."))
        return redirect("management:job-position-list")
    return render(
        request,
        "management/form.html",
        {
            "form": form,
            "title": gettext_lazy("Career position or function"),
            "cancel_url": reverse("management:job-position-list"),
        },
    )


def _can_manage_positions(user, action: str) -> bool:
    # A seat grants access, so managing it needs both the unit and the assignment capability.
    return has_action_capability(
        user, CapabilityCode.SETTINGS_UNITS_MANAGE, action, unit_id=""
    ) and has_action_capability(user, CapabilityCode.SETTINGS_ACCESS_ASSIGNMENTS_MANAGE, action, unit_id="")


def _require_position_action(request, action: str) -> None:
    if not _can_manage_positions(request.user, action):
        raise PermissionDenied


def _position_audit(position: Position) -> dict:
    return {
        "unit": str(position.unit_id),
        "career_position": str(position.career_position_id),
        "function": str(position.function_id) if position.function_id else None,
        "leadership": position.leadership,
        "temporarily_absent": position.temporarily_absent,
        "occupant": position.occupant_id,
        "default_roles": sorted(position.default_roles.values_list("code", flat=True)),
        "active": position.active,
    }


@global_capabilities_required(CapabilityCode.SETTINGS_UNITS_MANAGE)
def unit_positions(request: HttpRequest, pk) -> HttpResponse:
    unit = get_object_or_404(OrganizationUnit, pk=pk)
    positions = (
        unit.positions.select_related("career_position", "function", "occupant")
        .prefetch_related("default_roles")
        .order_by("leadership", "career_position__code", "function__code", "created_at")
    )
    # Staffing table: seats per career position and function, filled and vacant.
    staffing = (
        unit.positions.filter(active=True)
        .values("career_position__code", "career_position__name", "function__code", "function__name")
        .annotate(total=Count("pk"), filled=Count("occupant"))
        .order_by("career_position__code", "function__code")
    )
    for row in staffing:
        row["vacant"] = row["total"] - row["filled"]
    return render(
        request,
        "management/unit_positions.html",
        {
            "unit": unit,
            "positions": positions,
            "staffing": staffing,
            "can_create": _can_manage_positions(request.user, "create"),
            "can_update": _can_manage_positions(request.user, "update"),
            "can_delete": _can_manage_positions(request.user, "delete"),
        },
    )


@global_capabilities_required(CapabilityCode.SETTINGS_UNITS_MANAGE)
def position_edit(request: HttpRequest, unit_pk, pk=None) -> HttpResponse:
    action = "update" if pk else "create"
    _require_position_action(request, action)
    unit = get_object_or_404(OrganizationUnit, pk=unit_pk)
    position = get_object_or_404(Position, pk=pk, unit=unit) if pk else None
    form = PositionForm(request.POST or None, instance=position, unit=unit)
    if request.method == "POST" and form.is_valid():
        try:
            with transaction.atomic():
                item = form.save(commit=False)
                roles = list(form.cleaned_data["default_roles"])
                seats = [item]
                for _index in range(form.cleaned_data.get("quantity", 1) - 1):
                    seats.append(
                        Position(
                            unit=unit,
                            career_position=item.career_position,
                            function=item.function,
                            active=item.active,
                        )
                    )
                for seat in seats:
                    save_position(seat, roles)
                    AuditEvent.append(
                        action="settings.position.saved",
                        object_type="Position",
                        object_id=str(seat.pk),
                        actor=request.user,
                        after=_position_audit(seat),
                    )
        except ValidationError as exc:
            if hasattr(exc, "error_dict"):
                for field, errors in exc.message_dict.items():
                    form.add_error(field if field in form.fields else None, errors)
            else:
                form.add_error(None, " ".join(exc.messages))
        else:
            messages.success(request, gettext("Position saved."))
            return redirect("management:unit-positions", pk=unit.pk)
    return render(
        request,
        "management/form.html",
        {
            "form": form,
            "title": gettext("Position · {value0}").format(value0=unit.code),
            "cancel_url": reverse("management:unit-positions", args=[unit.pk]),
        },
    )


@global_capabilities_required(CapabilityCode.SETTINGS_UNITS_MANAGE, action="update")
@require_POST
def position_vacate(request: HttpRequest, unit_pk, pk) -> HttpResponse:
    _require_position_action(request, "update")
    position = get_object_or_404(Position, pk=pk, unit_id=unit_pk)
    try:
        with transaction.atomic():
            position.occupant = None
            save_position(position)
            AuditEvent.append(
                action="settings.position.vacated",
                object_type="Position",
                object_id=str(position.pk),
                actor=request.user,
                after=_position_audit(position),
            )
    except ValidationError as exc:
        messages.error(request, " ".join(exc.messages))
    else:
        messages.success(request, gettext("Position vacated."))
    return redirect("management:unit-positions", pk=unit_pk)


@global_capabilities_required(CapabilityCode.SETTINGS_UNITS_MANAGE, action="delete")
@require_POST
def position_delete(request: HttpRequest, unit_pk, pk) -> HttpResponse:
    _require_position_action(request, "delete")
    position = get_object_or_404(Position, pk=pk, unit_id=unit_pk)
    before = _position_audit(position)
    try:
        with transaction.atomic():
            delete_position(position)
            AuditEvent.append(
                action="settings.position.removed",
                object_type="Position",
                object_id=str(pk),
                actor=request.user,
                before=before,
            )
    except ValidationError as exc:
        messages.error(request, " ".join(exc.messages))
    else:
        messages.success(request, gettext("Position removed."))
    return redirect("management:unit-positions", pk=unit_pk)


USER_SORT_FIELDS = {"name": ("first_name", "last_name", "username"), "status": "is_active"}


@global_capabilities_required(CapabilityCode.SETTINGS_USERS_MANAGE)
def user_list(request: HttpRequest) -> HttpResponse:
    queryset = (
        get_user_model()
        .objects.select_related(
            "identity_metadata",
            "position__unit",
            "position__career_position",
            "position__function",
        )
        .prefetch_related("role_assignments")
        .order_by("first_name", "last_name", "username")
    )
    query = request.GET.get("q", "").strip()
    state = request.GET.get("state", "").strip()
    source = request.GET.get("source", "").strip()
    role = request.GET.get("role", "").strip()
    unit = request.GET.get("unit", "").strip()
    home_unit = request.GET.get("home_unit", "").strip()
    if query:
        queryset = queryset.filter(
            Q(username__icontains=query)
            | Q(first_name__icontains=query)
            | Q(last_name__icontains=query)
            | Q(email__icontains=query)
        )

    queryset = filter_field(
        queryset,
        request.GET,
        "state",
        "is_active",
        default=state,
        allowed=("active", "inactive"),
        true_value="active",
    )

    queryset = filter_field(
        queryset,
        request.GET,
        "source",
        "identity_metadata__source",
        default=source,
        allowed=UserIdentitySource.values,
    )

    queryset = filter_field(queryset, request.GET, "role", "role_assignments__role_id", default=role)

    def _filter_unit(queryset, unit):
        if unit == "global":
            return queryset.filter(role_assignments__unit__isnull=True)
        if unit:
            if not _is_valid_uuid(unit):
                return queryset.none()
            return queryset.filter(role_assignments__unit_id=unit)
        return queryset

    queryset = filter_options(queryset, request.GET, "unit", unit, _filter_unit)

    def _filter_home_unit(queryset, home_unit):
        if home_unit == "none":
            return queryset.filter(position__isnull=True)
        if home_unit:
            if not _is_valid_uuid(home_unit):
                return queryset.none()
            return queryset.filter(position__unit_id=home_unit)
        return queryset

    queryset = filter_options(queryset, request.GET, "home_unit", home_unit, _filter_home_unit)
    return render(
        request,
        "management/user_list.html",
        {
            "page": _page(
                request,
                apply_sort(
                    queryset.distinct(),
                    request,
                    USER_SORT_FIELDS,
                    default=("first_name", "last_name", "username", "pk"),
                ),
            ),
            "query": query,
            "state_filter": state,
            "source_filter": source,
            "role_filter": role,
            "unit_filter": unit,
            "home_unit_filter": home_unit,
            "roles": AccessRole.objects.all(),
            "units": OrganizationUnit.objects.all(),
            "identity_sources": UserIdentitySource.choices,
        },
    )


@global_capabilities_required(CapabilityCode.SETTINGS_USERS_MANAGE)
def user_detail(request: HttpRequest, pk) -> HttpResponse:
    user = get_object_or_404(
        get_user_model().objects.select_related(
            "identity_metadata",
            "position__unit",
            "position__career_position",
            "position__function",
        ),
        pk=pk,
    )
    assignments = user.role_assignments.select_related("role", "unit")
    assignment_scopes = {"global": gettext("Global scope (all units)")}
    assignment_scopes.update((str(item.unit_id), str(item.unit)) for item in assignments if item.unit_id)
    assignment_scope = request.GET.get("assignment_scope", "")
    return render(
        request,
        "management/user_detail.html",
        {
            "managed_user": user,
            "assignments": [
                item
                for item in assignments
                if assignment_scope not in assignment_scopes
                or assignment_scope == (str(item.unit_id) if item.unit_id else "global")
            ],
            "assignment_scopes": assignment_scopes,
            "assignment_scope": assignment_scope,
            "updated_assignment": request.GET.get("updated", ""),
            "can_edit_user": has_action_capability(
                request.user, CapabilityCode.SETTINGS_USERS_MANAGE, "update", unit_id=""
            ),
            "can_manage_assignments": has_action_capability(
                request.user,
                CapabilityCode.SETTINGS_ACCESS_ASSIGNMENTS_MANAGE,
                "read",
                unit_id="",
            ),
            "can_create_assignment": has_action_capability(
                request.user,
                CapabilityCode.SETTINGS_ACCESS_ASSIGNMENTS_MANAGE,
                "create",
                unit_id="",
            ),
            "can_update_assignment": has_action_capability(
                request.user,
                CapabilityCode.SETTINGS_ACCESS_ASSIGNMENTS_MANAGE,
                "update",
                unit_id="",
            ),
            "can_delete_assignment": has_action_capability(
                request.user,
                CapabilityCode.SETTINGS_ACCESS_ASSIGNMENTS_MANAGE,
                "delete",
                unit_id="",
            ),
        },
    )


@sensitive_post_parameters("password", "password_confirm")
@global_capabilities_required(CapabilityCode.SETTINGS_USERS_MANAGE)
@transaction.atomic
def responsible_edit(request: HttpRequest, pk=None) -> HttpResponse:
    if request.method == "POST":
        request.exception_reporter_filter = PasswordExceptionReporterFilter()
    _require_config_action(
        request,
        CapabilityCode.SETTINGS_USERS_MANAGE,
        "update" if pk else "create",
    )
    if request.method == "POST":
        # Serialize username validation with other management creates and renames.
        lock_access_changes()
    responsible = get_object_or_404(get_user_model(), pk=pk) if pk else None
    if responsible and responsible.is_superuser:
        raise PermissionDenied(gettext("The contingency administrative account cannot be changed here."))
    form = ResponsibleForm(request.POST or None, instance=responsible)
    if request.method == "POST" and form.is_valid():
        _require_config_action(
            request,
            CapabilityCode.SETTINGS_USERS_MANAGE,
            "update" if responsible else "create",
        )
        creating = responsible is None
        try:
            with transaction.atomic():
                saved_user = form.save()
                identity, _created = UserIdentity.objects.get_or_create(user=saved_user)
                AuditEvent.append(
                    action="settings.user.saved",
                    object_type="auth.user",
                    object_id=str(saved_user.pk),
                    actor=request.user,
                    after={
                        "username": saved_user.username,
                        "active": saved_user.is_active,
                        "technical_account": form.cleaned_data["technical_account"],
                        "identity_source": identity.source,
                        "password_change_required": identity.must_change_password,
                    },
                )
        except ValidationError as exc:
            # Deactivation guards (work.signals) refuse the save; show why instead of a 500.
            error = " ".join(exc.messages)
            if getattr(exc, "code", None) == "open_tasks":
                error = format_html(
                    '{} <a href="{}">{}</a>',
                    error,
                    f"{reverse('management:task-list')}?tab=managed&assignee={form.instance.pk}",
                    gettext("View this user's open tasks"),
                )
            elif getattr(exc, "code", None) == "occupied_position":
                position = form.instance.position
                error = format_html(
                    '{} <a href="{}">{}</a>',
                    error,
                    reverse("management:position-edit", args=[position.unit_id, position.pk]),
                    gettext("Open the position"),
                )
            form.add_error(None, error)
        else:
            if creating and identity.source == UserIdentitySource.LOCAL:
                messages.success(
                    request,
                    gettext(
                        "Local user created. They will be asked to change their password on first sign-in."
                    ),
                )
            else:
                messages.success(request, gettext("Responsible saved and available in the selection fields."))
            return redirect("management:user-detail", pk=saved_user.pk)
    return render(
        request,
        "management/form.html",
        {
            "form": form,
            "title": gettext_lazy("User"),
            "cancel_url": (
                reverse("management:user-detail", args=[responsible.pk])
                if responsible
                else reverse("management:user-list")
            ),
        },
    )


@global_capabilities_required(CapabilityCode.SETTINGS_ACCESS_ROLES_MANAGE)
def access_role_list(request: HttpRequest) -> HttpResponse:
    roles = AccessRole.objects.annotate(
        assignment_count=Count("assignments", distinct=True),
        has_global_assignment=Count("assignments", filter=Q(assignments__unit__isnull=True), distinct=True),
        scoped_unit_count=Count("assignments__unit", distinct=True),
    ).prefetch_related("capabilities")
    query = request.GET.get("q", "").strip()
    role_type = request.GET.get("type", "").strip()
    active = request.GET.get("active", "").strip()
    if role_type not in {"", "protected", "custom"}:
        role_type = ""
    if active not in {"", "yes", "no"}:
        active = ""
    if query:
        roles = roles.filter(
            Q(code__icontains=query)
            | Q(name__icontains=query)
            | Q(description__icontains=query)
            | Q(capabilities__name__icontains=query)
        ).distinct()

    roles = filter_field(
        roles,
        request.GET,
        "type",
        "protected",
        default=role_type,
        allowed={"", "protected", "custom"},
        true_value="protected",
    )

    roles = filter_field(
        roles, request.GET, "active", "active", default=active, allowed={"", "yes", "no"}, true_value="yes"
    )
    roles = roles.order_by("name", "code")
    page = _page(request, roles)
    filters = list_filter_context(
        clear_url=reverse("management:access-role-list"),
        total=page.paginator.count,
        filter_id="access-role-filters",
        controls=[
            search_filter(
                "q",
                gettext("Search"),
                query,
                placeholder=gettext("Code, role, description or permission"),
            ),
            choice_filter(
                "type",
                gettext("Type"),
                role_type,
                [("protected", gettext("Protected pattern")), ("custom", gettext("Custom"))],
                empty_label=gettext("All types"),
            ),
            choice_filter(
                "active",
                gettext("Status"),
                active,
                [("yes", gettext("Active")), ("no", gettext("Inactive"))],
                empty_label=gettext("All statuses"),
            ),
        ],
        active_labels=[
            gettext("search: “{value0}”").format(value0=f"{query}") if query else None,
            {"protected": gettext("default protected roles"), "custom": gettext("custom roles")}.get(
                role_type
            ),
            {"yes": gettext("active roles"), "no": gettext("inactive roles")}.get(active),
        ],
    )
    return render(
        request,
        "management/access_role_list.html",
        {
            "roles": page,
            "page": page,
            "query": query,
            "role_type": role_type,
            "active": active,
            "can_create_role": has_action_capability(
                request.user, CapabilityCode.SETTINGS_ACCESS_ROLES_MANAGE, "create", unit_id=""
            ),
            **filters,
        },
    )


@global_capabilities_required(CapabilityCode.SETTINGS_ACCESS_ROLES_MANAGE)
def access_role_detail(request: HttpRequest, code: str) -> HttpResponse:
    role = get_object_or_404(
        AccessRole.objects.prefetch_related("capabilities", "assignments__user", "assignments__unit"),
        pk=code,
    )
    grouped = {}
    for capability in role.capabilities.all():
        grouped.setdefault(capability.get_category_display(), []).append(capability)
    return render(
        request,
        "management/access_role_detail.html",
        {
            "access_role": role,
            "grouped_capabilities": grouped.items(),
            "can_update_role": has_action_capability(
                request.user, CapabilityCode.SETTINGS_ACCESS_ROLES_MANAGE, "update", unit_id=""
            ),
            "can_clone_role": has_action_capability(
                request.user, CapabilityCode.SETTINGS_ACCESS_ROLES_MANAGE, "create", unit_id=""
            ),
            "can_deactivate_role": not role.protected
            and has_action_capability(
                request.user, CapabilityCode.SETTINGS_ACCESS_ROLES_MANAGE, "update", unit_id=""
            ),
        },
    )


@global_capabilities_required(CapabilityCode.SETTINGS_SOD_MANAGE)
def segregation_rule_list(request: HttpRequest) -> HttpResponse:
    roles = list(AccessRole.objects.order_by("name", "code"))
    query = request.GET.get("q", "").strip()
    selected_role = request.GET.get("role", "").strip()
    role_names = {role.pk: role.display_name for role in roles}
    if selected_role not in role_names:
        selected_role = ""
    active = request.GET.get("active", "").strip()
    if active not in {"", "yes", "no"}:
        active = ""
    rules = SegregationRule.objects.select_related("role_a", "role_b").order_by(
        "role_a__name", "role_b__name"
    )
    if query:
        rules = rules.filter(
            Q(role_a__name__icontains=query)
            | Q(role_a__code__icontains=query)
            | Q(role_b__name__icontains=query)
            | Q(role_b__code__icontains=query)
            | Q(reason__icontains=query)
        )

    if selected_role:
        rules = rules.filter(Q(role_a_id=selected_role) | Q(role_b_id=selected_role))
    rules = filter_field(
        rules, request.GET, "active", "active", default=active, allowed={"", "yes", "no"}, true_value="yes"
    )
    filtered_rules = list(rules)
    incompatible = {
        tuple(sorted((rule.role_a_id, rule.role_b_id)))
        for rule in SegregationRule.objects.filter(active=True)
        if rule.active
    }
    matrix = [
        {
            "role": row,
            "cells": [
                {
                    "role": column,
                    "diagonal": row.pk == column.pk,
                    "incompatible": tuple(sorted((row.pk, column.pk))) in incompatible,
                }
                for column in roles
            ],
        }
        for row in roles
    ]
    filters = list_filter_context(
        clear_url=reverse("management:segregation-rule-list"),
        total=len(filtered_rules),
        filter_id="segregation-rule-filters",
        controls=[
            search_filter(
                "q",
                gettext("Search"),
                query,
                placeholder=gettext("role, code or justification"),
            ),
            choice_filter(
                "active",
                gettext("Status"),
                active,
                [("yes", gettext("Active")), ("no", gettext("Inactive"))],
                empty_label=gettext("All statuses"),
            ),
            choice_filter("role", gettext("Role"), selected_role, list(role_names.items())),
        ],
        active_labels=[
            gettext("search: “{value0}”").format(value0=f"{query}") if query else None,
            {"yes": gettext("active rules"), "no": gettext("inactive rules")}.get(active),
            role_names.get(selected_role),
        ],
    )
    return render(
        request,
        "management/segregation_rule_list.html",
        {
            "rules": filtered_rules,
            "roles": roles,
            "matrix": matrix,
            "query": query,
            "active": active,
            "can_create": has_action_capability(
                request.user, CapabilityCode.SETTINGS_SOD_MANAGE, "create", unit_id=""
            ),
            "can_update": has_action_capability(
                request.user, CapabilityCode.SETTINGS_SOD_MANAGE, "update", unit_id=""
            ),
            "can_delete": has_action_capability(
                request.user, CapabilityCode.SETTINGS_SOD_MANAGE, "delete", unit_id=""
            ),
            **filters,
        },
    )


@global_capabilities_required(CapabilityCode.SETTINGS_SOD_MANAGE)
@require_http_methods(["GET", "POST"])
def segregation_rule_edit(request: HttpRequest, pk=None) -> HttpResponse:
    _require_config_action(
        request,
        CapabilityCode.SETTINGS_SOD_MANAGE,
        "update" if pk else "create",
    )
    rule = get_object_or_404(SegregationRule, pk=pk) if pk else None
    form = SegregationRuleForm(request.POST or None, instance=rule)
    if request.method == "POST" and form.is_valid():
        _require_config_action(
            request,
            CapabilityCode.SETTINGS_SOD_MANAGE,
            "update" if rule else "create",
        )
        try:
            with transaction.atomic():
                item = form.save()
                AuditEvent.append(
                    action="settings.segregation.saved",
                    object_type="SegregationRule",
                    object_id=str(item.pk),
                    actor=request.user,
                    after={
                        "role_a": item.role_a_id,
                        "role_b": item.role_b_id,
                        "reason": item.reason,
                        "active": item.active,
                    },
                )
        except ValidationError as exc:
            form.add_error(None, " ".join(exc.messages))
        else:
            messages.success(request, gettext("Segregation rule saved."))
            return redirect("management:segregation-rule-list")
    return render(
        request,
        "management/form.html",
        {
            "form": form,
            "title": gettext_lazy("Segregation matrix"),
            "description": gettext("Incompatible roles cannot be attributed to the same person in any unit."),
            "cancel_url": reverse("management:segregation-rule-list"),
        },
    )


@global_capabilities_required(CapabilityCode.SETTINGS_SOD_MANAGE, action="delete")
@require_POST
def segregation_rule_delete(request: HttpRequest, pk) -> HttpResponse:
    _require_config_action(request, CapabilityCode.SETTINGS_SOD_MANAGE, "delete")
    rule = get_object_or_404(SegregationRule, pk=pk)
    with transaction.atomic():
        rule.delete()
        AuditEvent.append(
            action="settings.segregation.removed",
            object_type="SegregationRule",
            object_id=str(pk),
            actor=request.user,
        )
    messages.success(request, gettext("Segregation rule removed."))
    return redirect("management:segregation-rule-list")


@global_capabilities_required(CapabilityCode.SETTINGS_ACCESS_ROLES_MANAGE)
def access_role_edit(request: HttpRequest, code: str | None = None) -> HttpResponse:
    _require_config_action(
        request,
        CapabilityCode.SETTINGS_ACCESS_ROLES_MANAGE,
        "update" if code else "create",
    )
    role = get_object_or_404(AccessRole, pk=code) if code else None
    form = AccessRoleForm(request.POST or None, instance=role)
    if request.method == "POST" and form.is_valid():
        _require_config_action(
            request,
            CapabilityCode.SETTINGS_ACCESS_ROLES_MANAGE,
            "update" if role else "create",
        )
        try:
            with transaction.atomic():
                before = {
                    "name": role.name if role else None,
                    "active": role.active if role else None,
                    "capabilities": (list(role.capabilities.values_list("code", flat=True)) if role else []),
                }
                saved = form.save()
                AuditEvent.append(
                    action="settings.role.saved",
                    object_type="AccessRole",
                    object_id=saved.code,
                    actor=request.user,
                    before=before,
                    after={
                        "name": saved.name,
                        "active": saved.active,
                        "capabilities": list(saved.capabilities.values_list("code", flat=True)),
                    },
                )
        except ValidationError as exc:
            form.add_error(None, " ".join(exc.messages))
        else:
            messages.success(request, gettext("Role saved."))
            return redirect("management:access-role-detail", code=saved.code)
    return render(
        request,
        "management/form.html",
        {
            "form": form,
            "title": gettext_lazy("Access role"),
            "description": gettext("Combine access permissions and apply the role by scope."),
            "cancel_url": (
                reverse("management:access-role-detail", args=[role.code])
                if role
                else reverse("management:access-role-list")
            ),
        },
    )


@global_capabilities_required(
    CapabilityCode.SETTINGS_ACCESS_ROLES_MANAGE,
    action="create",
)
def access_role_clone(request: HttpRequest, code: str) -> HttpResponse:
    source = get_object_or_404(AccessRole.objects.prefetch_related("capabilities"), pk=code)
    initial = {
        "code": f"{source.code}_COPY",
        "name": gettext("Copy {value0}").format(value0=f"{source.name}"),
        "description": source.description,
        "active": True,
        "capabilities": source.capabilities.all(),
    }
    form = AccessRoleForm(request.POST or None, initial=initial)
    if request.method == "POST" and form.is_valid():
        _require_config_action(request, CapabilityCode.SETTINGS_ACCESS_ROLES_MANAGE, "create")
        with transaction.atomic():
            saved = form.save()
            AuditEvent.append(
                action="settings.role.cloned",
                object_type="AccessRole",
                object_id=saved.code,
                actor=request.user,
                metadata={"source_role": source.code},
            )
        messages.success(request, gettext("Cloned role."))
        return redirect("management:access-role-detail", code=saved.code)
    return render(
        request,
        "management/form.html",
        {
            "form": form,
            "title": gettext_lazy("Clone role"),
            "cancel_url": reverse("management:access-role-detail", args=[source.code]),
        },
    )


@global_capabilities_required(
    CapabilityCode.SETTINGS_ACCESS_ROLES_MANAGE,
    action="update",
)
@require_POST
def access_role_deactivate(request: HttpRequest, code: str) -> HttpResponse:
    _require_config_action(request, CapabilityCode.SETTINGS_ACCESS_ROLES_MANAGE, "update")
    role = get_object_or_404(AccessRole, pk=code)
    with transaction.atomic():
        role.active = False
        role.save(update_fields=["active", "updated_at"])
        AuditEvent.append(
            action="settings.role.deactivated",
            object_type="AccessRole",
            object_id=role.code,
            actor=request.user,
        )
    messages.success(request, gettext("Role disabled; assignments and history were preserved."))
    return redirect("management:access-role-detail", code=role.code)


@global_capabilities_required(CapabilityCode.SETTINGS_ACCESS_ASSIGNMENTS_MANAGE)
def role_assignment_edit(request: HttpRequest, pk=None) -> HttpResponse:
    _require_config_action(
        request,
        CapabilityCode.SETTINGS_ACCESS_ASSIGNMENTS_MANAGE,
        "update" if pk else "create",
    )
    assignment = get_object_or_404(RoleAssignment, pk=pk) if pk else None
    if assignment and assignment.source == AssignmentSource.LDAP:
        raise PermissionDenied(gettext("Roles synchronized by LDAP should be changed in the directory."))
    if assignment and assignment.source == AssignmentSource.POSITION:
        raise PermissionDenied(gettext("Roles granted by a position should be changed on the position."))
    # "Add assignment" on a user's page arrives with ?user=<pk>: start from that person.
    user_id = "" if assignment else request.GET.get("user", "")
    user_id = user_id if user_id.isascii() and user_id.isdigit() else ""
    initial = {"user": user_id} if not assignment and user_id else {}
    form = RoleAssignmentForm(request.POST or None, instance=assignment, initial=initial)
    if request.method == "POST" and form.is_valid():
        _require_config_action(
            request,
            CapabilityCode.SETTINGS_ACCESS_ASSIGNMENTS_MANAGE,
            "update" if assignment else "create",
        )
        try:
            with transaction.atomic():
                item = form.save(commit=False)
                item.source = AssignmentSource.LOCAL
                item.full_clean()
                item.save()
                AuditEvent.append(
                    action="settings.role-assignment.saved",
                    object_type="RoleAssignment",
                    object_id=str(item.pk),
                    actor=request.user,
                    after={
                        "user": item.user_id,
                        "role": item.role_id,
                        "unit": str(item.unit_id) if item.unit_id else None,
                    },
                )
        except ValidationError as exc:
            form.add_error(None, " ".join(exc.messages))
        else:
            messages.success(
                request,
                gettext("%(role)s assigned to %(person)s · %(scope)s.")
                % {
                    "role": item.role,
                    "person": person_label(item.user),
                    "scope": item.unit or gettext("Global scope (all units)"),
                },
            )
            return redirect(
                reverse(
                    "management:user-detail",
                    args=[item.user_id],
                    query={"updated": item.pk},
                    fragment=f"assignment-{item.pk}",
                )
            )
    return render(
        request,
        "management/form.html",
        {
            "form": form,
            "title": gettext_lazy("role assignment"),
            "cancel_url": (
                reverse("management:user-detail", args=[assignment.user_id if assignment else user_id])
                if assignment or user_id
                else reverse("management:user-list")
            ),
        },
    )


@global_capabilities_required(
    CapabilityCode.SETTINGS_ACCESS_ASSIGNMENTS_MANAGE,
    action="delete",
)
@require_POST
def role_assignment_delete(request: HttpRequest, pk) -> HttpResponse:
    _require_config_action(request, CapabilityCode.SETTINGS_ACCESS_ASSIGNMENTS_MANAGE, "delete")
    assignment = get_object_or_404(RoleAssignment, pk=pk)
    if assignment.source == AssignmentSource.LDAP:
        raise PermissionDenied(gettext("Roles synchronized by LDAP should be changed in the directory."))
    if assignment.source == AssignmentSource.POSITION:
        raise PermissionDenied(gettext("Roles granted by a position should be changed on the position."))
    user_id = assignment.user_id
    before = {
        "user": user_id,
        "role": assignment.role_id,
        "unit": str(assignment.unit_id) if assignment.unit_id else None,
    }
    try:
        with transaction.atomic():
            assignment.delete()
            AuditEvent.append(
                action="settings.role-assignment.removed",
                object_type="RoleAssignment",
                object_id=str(pk),
                actor=request.user,
                before=before,
            )
    except ValidationError as exc:
        messages.error(request, " ".join(exc.messages))
        return redirect("management:user-detail", pk=user_id)
    messages.success(request, gettext("Local assignment removed."))
    return redirect("management:user-detail", pk=user_id)


@global_capabilities_required(CapabilityCode.SETTINGS_REFERENCE_DATA_MANAGE)
def reference_value_list(request: HttpRequest) -> HttpResponse:
    query = request.GET.get("q", "").strip()
    kind = request.GET.get("kind", "").strip()
    active = request.GET.get("active", "").strip()
    if kind not in {"", *ReferenceValueKind.values}:
        kind = ""
    if active not in {"", "yes", "no"}:
        active = ""
    queryset = ReferenceValue.objects.all()
    if query:
        queryset = queryset.filter(
            Q(code__icontains=query) | Q(label__icontains=query) | Q(description__icontains=query)
        )

    queryset = filter_field(
        queryset, request.GET, "kind", "kind", default=kind, allowed={"", *ReferenceValueKind.values}
    )

    queryset = filter_field(
        queryset, request.GET, "active", "active", default=active, allowed={"", "yes", "no"}, true_value="yes"
    )
    page = _page(
        request,
        queryset.order_by(*(ReferenceValue._meta.ordering or ("kind", "sort_order", "label")), "pk"),
    )
    filters = list_filter_context(
        clear_url=reverse("management:reference-value-list"),
        total=page.paginator.count,
        filter_id="reference-value-filters",
        controls=[
            search_filter(
                "q",
                gettext("Search"),
                query,
                placeholder=gettext("Code, label or description"),
            ),
            choice_filter(
                "kind",
                gettext("List"),
                kind,
                ReferenceValueKind.choices,
                empty_label=gettext("All lists"),
            ),
            choice_filter(
                "active",
                gettext("Status"),
                active,
                [("yes", gettext("Active")), ("no", gettext("Inactive"))],
                empty_label=gettext("All statuses"),
            ),
        ],
        active_labels=[
            gettext("search: “{value0}”").format(value0=f"{query}") if query else None,
            dict(ReferenceValueKind.choices).get(kind),
            {"yes": gettext("active values"), "no": gettext("inactive values")}.get(active),
        ],
    )
    return render(
        request,
        "management/reference_value_list.html",
        {"page": page, "query": query, "kind": kind, "active": active, **filters},
    )


@global_capabilities_required(CapabilityCode.SETTINGS_REFERENCE_DATA_MANAGE)
def reference_value_edit(request: HttpRequest, pk=None) -> HttpResponse:
    _require_config_action(
        request,
        CapabilityCode.SETTINGS_REFERENCE_DATA_MANAGE,
        "update" if pk else "create",
    )
    value = get_object_or_404(ReferenceValue, pk=pk) if pk else None
    form = ReferenceValueForm(request.POST or None, instance=value)
    if request.method == "POST" and form.is_valid():
        _require_config_action(
            request,
            CapabilityCode.SETTINGS_REFERENCE_DATA_MANAGE,
            "update" if value else "create",
        )
        with transaction.atomic():
            form.save()
            AuditEvent.append(
                action="settings.reference-value.saved",
                object_type="ReferenceValue",
                object_id=str(form.instance.pk),
                actor=request.user,
                after={"code": form.instance.code, "active": form.instance.active},
            )
        messages.success(request, gettext("Selection value saved."))
        return redirect("management:reference-value-list")
    return render(
        request,
        "management/form.html",
        {
            "form": form,
            "title": gettext_lazy("Selection value"),
            "cancel_url": reverse("management:reference-value-list"),
        },
    )
