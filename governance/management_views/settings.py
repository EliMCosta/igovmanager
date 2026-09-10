from __future__ import annotations

from django.contrib import messages
from django.contrib.auth import get_user_model
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import (
    Count,
    Q,
)
from django.http import HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.http import require_http_methods, require_POST

from core.list_filters import choice_filter, list_filter_context, search_filter
from core.models import (
    AccessRole,
    AssignmentSource,
    AuditEvent,
    CapabilityCode,
    ModuleConfiguration,
    OrganizationUnit,
    Role,
    RoleAssignment,
    UserIdentitySource,
)
from core.module_access import MODULES, availability_for_request
from core.module_forms import ModuleConfigurationForm
from core.permissions import (
    capabilities_for_user,
    is_access_administrator,
)
from governance.forms import (
    AccessRoleForm,
    OrganizationUnitForm,
    ReferenceValueForm,
    ResponsibleForm,
    RoleAssignmentForm,
)
from governance.management_views.common import (
    _page,
    global_capabilities_required,
    global_roles_required,
)
from governance.models import (
    ReferenceValue,
    ReferenceValueKind,
)
from integrations.models import GLPIConnection


@global_roles_required(Role.ADMIN)
@require_http_methods(["GET", "POST"])
def module_settings(request: HttpRequest) -> HttpResponse:
    availability = availability_for_request(request)
    form = ModuleConfigurationForm(
        request.POST if request.method == "POST" else None,
        initial={"enabled_keys": [key for key in MODULES if key not in availability.disabled]},
    )
    if request.method == "POST" and form.is_valid():
        disabled = sorted(set(MODULES) - set(form.cleaned_data["enabled_keys"]))
        with transaction.atomic():
            ModuleConfiguration.objects.get_or_create(pk=1)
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
        messages.success(request, "Módulos e menus atualizados.")
        return redirect("management:module-settings")
    enabled = set(form["enabled_keys"].value() or ())
    sections = []
    for module in MODULES.values():
        ancestors = []
        parent = module.parent
        while parent:
            ancestors.append(parent)
            parent = MODULES[parent].parent
        if not module.parent:
            sections.append({"label": module.label, "items": []})
        sections[-1]["items"].append(
            {
                "key": module.key,
                "label": module.label,
                "ancestors": " ".join(ancestors),
                "depth": len(ancestors),
                "checked": module.key in enabled,
            }
        )
    return render(request, "management/module_settings.html", {"form": form, "sections": sections})


@login_required
def settings_overview(request: HttpRequest) -> HttpResponse:
    available = capabilities_for_user(request.user, global_only=True)
    settings_capabilities = {
        CapabilityCode.SETTINGS_UNITS_MANAGE,
        CapabilityCode.SETTINGS_REFERENCE_DATA_MANAGE,
        CapabilityCode.SETTINGS_INTEGRATIONS_VIEW,
        CapabilityCode.SETTINGS_INTEGRATIONS_MANAGE,
    }
    if not (is_access_administrator(request.user) or available & settings_capabilities):
        raise PermissionDenied
    return render(
        request,
        "management/settings_overview.html",
        {
            "user_count": get_user_model().objects.count(),
            "role_count": AccessRole.objects.filter(active=True).count(),
            "unit_count": OrganizationUnit.objects.filter(active=True).count(),
            "integration_count": GLPIConnection.objects.filter(enabled=True).count(),
            "reference_count": ReferenceValue.objects.filter(active=True).count(),
        },
    )


@global_capabilities_required(CapabilityCode.SETTINGS_UNITS_MANAGE)
def unit_list(request: HttpRequest) -> HttpResponse:
    units = OrganizationUnit.objects.select_related("parent")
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
    if active:
        units = units.filter(active=active == "yes")
    page = _page(request, units)
    filters = list_filter_context(
        clear_url=reverse("management:unit-list"),
        total=page.paginator.count,
        filter_id="unit-filters",
        controls=[
            search_filter(
                "q",
                "Pesquisar",
                query,
                placeholder="Código, unidade ou unidade superior",
            ),
            choice_filter(
                "active",
                "Situação",
                active,
                [("yes", "Ativas"), ("no", "Inativas")],
                empty_label="Todas as situações",
            ),
        ],
        active_labels=[
            f"busca: “{query}”" if query else None,
            {"yes": "unidades ativas", "no": "unidades inativas"}.get(active),
        ],
    )
    return render(
        request,
        "management/unit_list.html",
        {"units": page, "page": page, "query": query, "active": active, **filters},
    )


@global_capabilities_required(CapabilityCode.SETTINGS_UNITS_MANAGE)
def unit_edit(request: HttpRequest, pk=None) -> HttpResponse:
    unit = get_object_or_404(OrganizationUnit, pk=pk) if pk else None
    form = OrganizationUnitForm(request.POST or None, instance=unit)
    if request.method == "POST" and form.is_valid():
        with transaction.atomic():
            form.save()
            AuditEvent.append(
                action="settings.unit.saved",
                object_type="OrganizationUnit",
                object_id=str(form.instance.pk),
                actor=request.user,
                after={"code": form.instance.code, "active": form.instance.active},
            )
        messages.success(request, "Unidade salva.")
        return redirect("management:unit-list")
    return render(
        request,
        "management/form.html",
        {
            "form": form,
            "title": "Unidade organizacional",
            "cancel_url": reverse("management:unit-list"),
        },
    )


@global_roles_required(Role.ADMIN)
def user_list(request: HttpRequest) -> HttpResponse:
    queryset = (
        get_user_model()
        .objects.select_related("identity_metadata")
        .prefetch_related("role_assignments__role", "role_assignments__unit")
        .order_by("first_name", "last_name", "username")
    )
    query = request.GET.get("q", "").strip()
    state = request.GET.get("state", "").strip()
    source = request.GET.get("source", "").strip()
    role = request.GET.get("role", "").strip()
    unit = request.GET.get("unit", "").strip()
    if query:
        queryset = queryset.filter(
            Q(username__icontains=query)
            | Q(first_name__icontains=query)
            | Q(last_name__icontains=query)
            | Q(email__icontains=query)
        )
    if state in {"active", "inactive"}:
        queryset = queryset.filter(is_active=state == "active")
    if source in UserIdentitySource.values:
        queryset = queryset.filter(identity_metadata__source=source)
    if role:
        queryset = queryset.filter(role_assignments__role_id=role)
    if unit == "global":
        queryset = queryset.filter(role_assignments__unit__isnull=True)
    elif unit:
        queryset = queryset.filter(role_assignments__unit_id=unit)
    return render(
        request,
        "management/user_list.html",
        {
            "page": _page(request, queryset.distinct()),
            "query": query,
            "state_filter": state,
            "source_filter": source,
            "role_filter": role,
            "unit_filter": unit,
            "roles": AccessRole.objects.all(),
            "units": OrganizationUnit.objects.all(),
            "identity_sources": UserIdentitySource.choices,
        },
    )


@global_roles_required(Role.ADMIN)
def user_detail(request: HttpRequest, pk) -> HttpResponse:
    user = get_object_or_404(get_user_model().objects.select_related("identity_metadata"), pk=pk)
    assignments = user.role_assignments.select_related("role", "unit")
    return render(
        request,
        "management/user_detail.html",
        {"managed_user": user, "assignments": assignments},
    )


@global_roles_required(Role.ADMIN)
def responsible_edit(request: HttpRequest, pk=None) -> HttpResponse:
    responsible = get_object_or_404(get_user_model(), pk=pk) if pk else None
    if responsible and responsible.is_superuser:
        raise PermissionDenied("A conta administrativa de contingência não pode ser alterada aqui.")
    form = ResponsibleForm(request.POST or None, instance=responsible)
    if request.method == "POST" and form.is_valid():
        with transaction.atomic():
            form.save()
            AuditEvent.append(
                action="settings.user.saved",
                object_type="User",
                object_id=str(form.instance.pk),
                actor=request.user,
                after={"username": form.instance.username, "active": form.instance.is_active},
            )
        messages.success(request, "Responsável salvo e disponível nos campos de seleção.")
        return redirect("management:user-detail", pk=form.instance.pk)
    return render(
        request,
        "management/form.html",
        {
            "form": form,
            "title": "Usuário",
            "cancel_url": (
                reverse("management:user-detail", args=[responsible.pk])
                if responsible
                else reverse("management:user-list")
            ),
        },
    )


@global_roles_required(Role.ADMIN)
def access_role_list(request: HttpRequest) -> HttpResponse:
    roles = AccessRole.objects.annotate(assignment_count=Count("assignments")).prefetch_related(
        "capabilities"
    )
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
    if role_type:
        roles = roles.filter(protected=role_type == "protected")
    if active:
        roles = roles.filter(active=active == "yes")
    roles = roles.order_by("name", "code")
    page = _page(request, roles)
    filters = list_filter_context(
        clear_url=reverse("management:access-role-list"),
        total=page.paginator.count,
        filter_id="access-role-filters",
        controls=[
            search_filter(
                "q",
                "Pesquisar",
                query,
                placeholder="Código, papel, descrição ou capacidade",
            ),
            choice_filter(
                "type",
                "Tipo",
                role_type,
                [("protected", "Padrão protegido"), ("custom", "Personalizado")],
                empty_label="Todos os tipos",
            ),
            choice_filter(
                "active",
                "Situação",
                active,
                [("yes", "Ativos"), ("no", "Inativos")],
                empty_label="Todas as situações",
            ),
        ],
        active_labels=[
            f"busca: “{query}”" if query else None,
            {"protected": "papéis padrão protegidos", "custom": "papéis personalizados"}.get(role_type),
            {"yes": "papéis ativos", "no": "papéis inativos"}.get(active),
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
            **filters,
        },
    )


@global_roles_required(Role.ADMIN)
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
        {"access_role": role, "grouped_capabilities": grouped.items()},
    )


@global_roles_required(Role.ADMIN)
def access_role_edit(request: HttpRequest, code: str | None = None) -> HttpResponse:
    role = get_object_or_404(AccessRole, pk=code) if code else None
    if role and role.protected:
        raise PermissionDenied("Papéis padrão protegidos não podem ser editados.")
    form = AccessRoleForm(request.POST or None, instance=role)
    if request.method == "POST" and form.is_valid():
        with transaction.atomic():
            saved = form.save()
            AuditEvent.append(
                action="settings.role.saved",
                object_type="AccessRole",
                object_id=saved.code,
                actor=request.user,
                after={
                    "name": saved.name,
                    "active": saved.active,
                    "capabilities": list(saved.capabilities.values_list("code", flat=True)),
                },
            )
        messages.success(request, "Papel salvo.")
        return redirect("management:access-role-detail", code=saved.code)
    return render(
        request,
        "management/form.html",
        {
            "form": form,
            "title": "Papel de acesso",
            "description": "Combine capacidades de negócio e aplique o papel por escopo.",
            "cancel_url": (
                reverse("management:access-role-detail", args=[role.code])
                if role
                else reverse("management:access-role-list")
            ),
        },
    )


@global_roles_required(Role.ADMIN)
def access_role_clone(request: HttpRequest, code: str) -> HttpResponse:
    source = get_object_or_404(AccessRole.objects.prefetch_related("capabilities"), pk=code)
    initial = {
        "code": f"{source.code}_COPY",
        "name": f"Cópia de {source.name}",
        "description": source.description,
        "active": True,
        "capabilities": source.capabilities.all(),
    }
    form = AccessRoleForm(request.POST or None, initial=initial)
    if request.method == "POST" and form.is_valid():
        with transaction.atomic():
            saved = form.save()
            AuditEvent.append(
                action="settings.role.cloned",
                object_type="AccessRole",
                object_id=saved.code,
                actor=request.user,
                metadata={"source_role": source.code},
            )
        messages.success(request, "Papel clonado.")
        return redirect("management:access-role-detail", code=saved.code)
    return render(
        request,
        "management/form.html",
        {
            "form": form,
            "title": "Clonar papel",
            "cancel_url": reverse("management:access-role-detail", args=[source.code]),
        },
    )


@global_roles_required(Role.ADMIN)
@require_POST
def access_role_deactivate(request: HttpRequest, code: str) -> HttpResponse:
    role = get_object_or_404(AccessRole, pk=code)
    if role.protected:
        raise PermissionDenied("Papéis padrão protegidos não podem ser desativados.")
    with transaction.atomic():
        role.active = False
        role.save(update_fields=["active", "updated_at"])
        AuditEvent.append(
            action="settings.role.deactivated",
            object_type="AccessRole",
            object_id=role.code,
            actor=request.user,
        )
    messages.success(request, "Papel desativado; atribuições e histórico foram preservados.")
    return redirect("management:access-role-detail", code=role.code)


@global_roles_required(Role.ADMIN)
def role_assignment_edit(request: HttpRequest, pk=None) -> HttpResponse:
    assignment = get_object_or_404(RoleAssignment, pk=pk) if pk else None
    if assignment and assignment.source == AssignmentSource.LDAP:
        raise PermissionDenied("Papéis sincronizados pelo LDAP devem ser alterados no diretório.")
    form = RoleAssignmentForm(request.POST or None, instance=assignment)
    if request.method == "POST" and form.is_valid():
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
        messages.success(request, "Papel atribuído.")
        return redirect("management:user-detail", pk=item.user_id)
    return render(
        request,
        "management/form.html",
        {
            "form": form,
            "title": "Atribuição de papel",
            "cancel_url": (
                reverse("management:user-detail", args=[assignment.user_id])
                if assignment
                else reverse("management:user-list")
            ),
        },
    )


@global_roles_required(Role.ADMIN)
@require_POST
def role_assignment_delete(request: HttpRequest, pk) -> HttpResponse:
    assignment = get_object_or_404(RoleAssignment, pk=pk)
    if assignment.source == AssignmentSource.LDAP:
        raise PermissionDenied("Papéis sincronizados pelo LDAP devem ser alterados no diretório.")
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
    messages.success(request, "Atribuição local removida.")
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
    if kind:
        queryset = queryset.filter(kind=kind)
    if active:
        queryset = queryset.filter(active=active == "yes")
    page = _page(request, queryset)
    filters = list_filter_context(
        clear_url=reverse("management:reference-value-list"),
        total=page.paginator.count,
        filter_id="reference-value-filters",
        controls=[
            search_filter(
                "q",
                "Pesquisar",
                query,
                placeholder="Código, rótulo ou descrição",
            ),
            choice_filter(
                "kind",
                "Lista",
                kind,
                ReferenceValueKind.choices,
                empty_label="Todas as listas",
            ),
            choice_filter(
                "active",
                "Situação",
                active,
                [("yes", "Ativos"), ("no", "Inativos")],
                empty_label="Todas as situações",
            ),
        ],
        active_labels=[
            f"busca: “{query}”" if query else None,
            dict(ReferenceValueKind.choices).get(kind),
            {"yes": "valores ativos", "no": "valores inativos"}.get(active),
        ],
    )
    return render(
        request,
        "management/reference_value_list.html",
        {"page": page, "query": query, "kind": kind, "active": active, **filters},
    )


@global_capabilities_required(CapabilityCode.SETTINGS_REFERENCE_DATA_MANAGE)
def reference_value_edit(request: HttpRequest, pk=None) -> HttpResponse:
    value = get_object_or_404(ReferenceValue, pk=pk) if pk else None
    form = ReferenceValueForm(request.POST or None, instance=value)
    if request.method == "POST" and form.is_valid():
        with transaction.atomic():
            form.save()
            AuditEvent.append(
                action="settings.reference-value.saved",
                object_type="ReferenceValue",
                object_id=str(form.instance.pk),
                actor=request.user,
                after={"code": form.instance.code, "active": form.instance.active},
            )
        messages.success(request, "Valor de seleção salvo.")
        return redirect("management:reference-value-list")
    return render(
        request,
        "management/form.html",
        {
            "form": form,
            "title": "Valor de seleção",
            "cancel_url": reverse("management:reference-value-list"),
        },
    )
