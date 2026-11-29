from django.contrib import admin
from django.core.exceptions import PermissionDenied
from django.shortcuts import redirect
from django.utils.translation import gettext

from core.models import (
    AccessRole,
    AuditEvent,
    BackgroundJob,
    Capability,
    CapabilityCode,
    EmailServiceConfiguration,
    JobPosition,
    Notification,
    NotificationEventPreference,
    NotificationUserSettings,
    OrganizationUnit,
    Position,
    RoleAssignment,
    SegregationRule,
)
from core.permissions import authorized_queryset, direction_read_scope, has_action_capability


class CapabilityAdminMixin:
    def formfield_for_dbfield(self, db_field, request, **kwargs):
        from core.semver import validator
        from core.semver_forms import SemVerWidget

        if validator in db_field.validators:
            kwargs["widget"] = SemVerWidget
        return super().formfield_for_dbfield(db_field, request, **kwargs)

    """Apply the same action permissions to Django admin as to APIs."""

    configuration_capability = None
    read_capabilities = None
    admin_unit_fields = ()

    def _permission_unit_ids(self, obj=None):
        if not self.admin_unit_fields:
            return ("",)
        if obj is None:
            return (None,)
        unit_ids = []
        for field in self.admin_unit_fields:
            value = obj
            for part in field.split("__"):
                value = getattr(value, part, None)
            unit_ids.append(str(getattr(value, "pk", value) or ""))
        return unit_ids

    def _has_permission(self, request, action, obj=None):
        if not self.configuration_capability:
            return False
        return all(
            has_action_capability(request.user, self.configuration_capability, action, unit_id=unit_id)
            for unit_id in self._permission_unit_ids(obj)
        )

    def _has_read_permission(self, request, obj=None):
        capabilities = self.read_capabilities or (self.configuration_capability,)
        label = self.model._meta.label_lower
        return all(
            any(
                has_action_capability(
                    request.user,
                    capability,
                    "read",
                    # None (no object) accepts any unit; a unit-less direction record reads at any unit.
                    unit_id=unit_id if unit_id is None else direction_read_scope(label, unit_id),
                )
                for capability in capabilities
            )
            for unit_id in self._permission_unit_ids(obj)
        )

    def get_queryset(self, request):
        queryset = super().get_queryset(request)
        if self.admin_unit_fields and (self.read_capabilities or self.configuration_capability):
            from core.permissions import action_capability_candidates

            roles = tuple(
                candidate
                for capability in (self.read_capabilities or (self.configuration_capability,))
                for candidate in action_capability_candidates(capability, "read")
            )
            for field in self.admin_unit_fields:
                queryset = authorized_queryset(queryset, request.user, field, roles=roles)
        return queryset

    def save_model(self, request, obj, form, change):
        action = "update" if change else "create"
        if change:
            original = self.model.objects.get(pk=obj.pk)
            if not self._has_permission(request, action, original):
                raise PermissionDenied(gettext("The record is outside the scope of your unit."))
        if not self._has_permission(request, action, obj):
            raise PermissionDenied(gettext("The record is outside the scope of your unit."))
        super().save_model(request, obj, form, change)

    def has_module_permission(self, request):
        return self._has_read_permission(request)

    def has_view_permission(self, request, obj=None):
        return self._has_read_permission(request, obj)

    def has_add_permission(self, request, obj=None):
        return self._has_permission(request, "create", obj)

    def has_change_permission(self, request, obj=None):
        return self._has_permission(request, "update", obj)

    def has_delete_permission(self, request, obj=None):
        return self._has_permission(request, "delete", obj)


class AccessConfigurationAdmin(CapabilityAdminMixin, admin.ModelAdmin):
    configuration_capability = CapabilityCode.SETTINGS_ACCESS_ROLES_MANAGE

    def has_module_permission(self, request):
        return self._has_permission(request, "read")

    def has_view_permission(self, request, obj=None):
        return self._has_permission(request, "read", obj)

    def has_add_permission(self, request):
        return self._has_permission(request, "create")

    def has_change_permission(self, request, obj=None):
        return self._has_permission(request, "update", obj)

    def has_delete_permission(self, request, obj=None):
        return self._has_permission(request, "delete", obj)


@admin.register(AccessRole)
class AccessRoleAdmin(AccessConfigurationAdmin):
    list_display = ["code", "name", "active", "protected"]
    list_filter = ["active", "protected"]
    search_fields = ["code", "name", "description"]

    def get_readonly_fields(self, request, obj=None):
        fields = ["protected"]
        if obj is not None:
            fields.append("code")
        return fields

    def has_delete_permission(self, request, obj=None):
        # Role identity and assignment history are retained.  Administrators
        # deactivate a role instead of deleting it.
        return False


@admin.register(Capability)
class CapabilityAdmin(AccessConfigurationAdmin):
    configuration_capability = CapabilityCode.SETTINGS_ACCESS_CATALOG_VIEW
    list_display = ["code", "name", "category"]
    list_filter = ["category"]
    search_fields = ["code", "name", "description"]

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(OrganizationUnit)
class OrganizationUnitAdmin(AccessConfigurationAdmin):
    configuration_capability = CapabilityCode.SETTINGS_UNITS_MANAGE
    list_display = ["code", "name", "parent", "active"]
    search_fields = ["code", "name"]
    list_filter = ["active"]


@admin.register(JobPosition)
class JobPositionAdmin(AccessConfigurationAdmin):
    configuration_capability = CapabilityCode.SETTINGS_UNITS_MANAGE
    list_display = ["kind", "code", "name", "active"]
    search_fields = ["code", "name"]
    list_filter = ["kind", "active"]


@admin.register(Position)
class PositionAdmin(AccessConfigurationAdmin):
    """Read-only: saving a seat must resync its occupant's roles (core.positions)."""

    configuration_capability = CapabilityCode.SETTINGS_UNITS_MANAGE
    list_display = ["unit", "career_position", "function", "leadership", "occupant", "active"]
    list_filter = ["leadership", "active"]
    search_fields = ["unit__code", "occupant__username", "career_position__name", "function__name"]

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(RoleAssignment)
class RoleAssignmentAdmin(AccessConfigurationAdmin):
    configuration_capability = CapabilityCode.SETTINGS_ACCESS_ASSIGNMENTS_MANAGE
    list_display = ["user", "role", "unit", "source"]
    list_filter = ["role", "source"]
    search_fields = ["user__username", "unit__code"]


@admin.register(SegregationRule)
class SegregationRuleAdmin(AccessConfigurationAdmin):
    configuration_capability = CapabilityCode.SETTINGS_SOD_MANAGE
    list_display = ["role_a", "role_b", "active", "updated_at"]
    list_filter = ["active"]
    search_fields = ["role_a__name", "role_b__name", "reason"]


@admin.register(AuditEvent)
class AuditEventAdmin(CapabilityAdminMixin, admin.ModelAdmin):
    configuration_capability = CapabilityCode.AUDIT_VIEW
    list_display = ["id", "occurred_at", "actor_identifier", "action", "object_type", "object_id"]
    list_filter = ["action", "source"]
    search_fields = ["actor_identifier", "object_type", "object_id", "request_id"]
    readonly_fields = [field.name for field in AuditEvent._meta.fields]

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(BackgroundJob)
class BackgroundJobAdmin(CapabilityAdminMixin, admin.ModelAdmin):
    configuration_capability = CapabilityCode.JOBS_VIEW
    list_display = ["id", "job_type", "status", "priority", "attempts", "run_at", "locked_by"]
    list_filter = ["status", "job_type"]
    search_fields = ["id", "unique_key"]
    exclude = ["payload", "result", "last_error"]
    readonly_fields = [
        *[
            field.name
            for field in BackgroundJob._meta.fields
            if field.name not in {"payload", "result", "last_error"}
        ],
        "sanitized_payload",
        "sanitized_result",
        "sanitized_last_error",
    ]

    @admin.display(description="Payload")
    def sanitized_payload(self, obj):
        from .audit import redact

        return redact(obj.payload)

    @admin.display(description="Result")
    def sanitized_result(self, obj):
        from .audit import redact

        return redact(obj.result)

    @admin.display(description="Last error")
    def sanitized_last_error(self, obj):
        from governance.management_views.operations import _sanitize_job_error

        return _sanitize_job_error(obj)

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(Notification)
class NotificationAdmin(CapabilityAdminMixin, admin.ModelAdmin):
    configuration_capability = CapabilityCode.AUDIT_VIEW
    list_display = [
        "recipient",
        "title",
        "category",
        "event_type",
        "severity",
        "email_state",
        "created_at",
        "read_at",
    ]
    list_filter = ["severity", "category", "event_type", "email_state"]
    search_fields = ["recipient__username", "title", "dedup_key"]


@admin.register(NotificationEventPreference)
class NotificationEventPreferenceAdmin(CapabilityAdminMixin, admin.ModelAdmin):
    configuration_capability = CapabilityCode.SETTINGS_USERS_MANAGE
    list_display = ["user", "event_type", "delivery", "updated_at"]
    list_filter = ["event_type", "delivery"]
    search_fields = ["user__username", "user__email"]


@admin.register(NotificationUserSettings)
class NotificationUserSettingsAdmin(CapabilityAdminMixin, admin.ModelAdmin):
    configuration_capability = CapabilityCode.SETTINGS_USERS_MANAGE
    list_display = ["user", "task_due_soon_days", "updated_at"]
    search_fields = ["user__username", "user__email"]


@admin.register(EmailServiceConfiguration)
class EmailServiceConfigurationAdmin(CapabilityAdminMixin, admin.ModelAdmin):
    configuration_capability = CapabilityCode.SETTINGS_INTEGRATIONS_MANAGE
    list_display = ["transport", "api_provider", "from_email", "last_test_ok", "last_tested_at", "updated_at"]
    exclude = ["smtp_password", "api_secret"]
    readonly_fields = ["last_tested_at", "last_test_ok", "last_test_error", "updated_at", "updated_by"]

    # Route all edits through the same credential-aware form, including the first configuration.
    def add_view(self, request, form_url="", extra_context=None):
        return redirect("management:email-settings")

    def change_view(self, request, object_id, form_url="", extra_context=None):
        return redirect("management:email-settings")

    def has_add_permission(self, request):
        return not EmailServiceConfiguration.objects.exists() and super().has_add_permission(request)

    def has_delete_permission(self, request, obj=None):
        return False
