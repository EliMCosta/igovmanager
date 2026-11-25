from django.core.exceptions import ValidationError as DjangoValidationError
from django.utils.translation import gettext as _
from drf_spectacular.utils import extend_schema
from rest_framework import permissions, serializers, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied
from rest_framework.response import Response

from core.models import CapabilityCode
from core.permissions import (
    action_capability_candidates,
    globally_scoped,
    permitted_unit_ids,
    scope_queryset,
)

from . import routines
from .execution_serializers import RoutinePreviewSerializer
from .models import Routine, RoutineSchedule
from .serializers import TaskBatch, TaskSerializer


class ScheduleSerializer(serializers.ModelSerializer):
    class Meta:
        model = RoutineSchedule
        fields = [
            "effective_from",
            "start_date",
            "end_date",
            "frequency",
            "interval",
            "weekdays",
            "due_after_days",
        ]

    def validate(self, data):
        schedule = RoutineSchedule(**data)
        try:
            # PATCH creates a whole new immutable version, never a partial calendar.
            schedule.full_clean(
                exclude=["routine", "created_by"], validate_unique=False, validate_constraints=False
            )
        except DjangoValidationError as exc:
            raise serializers.ValidationError(
                exc.message_dict if hasattr(exc, "message_dict") else exc.messages
            ) from exc
        return data


class RoutineSerializer(serializers.ModelSerializer):
    schedule = ScheduleSerializer(write_only=True, required=False)
    schedules = ScheduleSerializer(many=True, read_only=True)

    class Meta:
        model = Routine
        fields = [
            "id",
            "title",
            "description",
            "unit",
            "owner",
            "assignee",
            "required_role",
            "required_capability",
            "priority",
            "estimated_hours",
            "template",
            "custom_values",
            "time_zone",
            "state",
            "services",
            "processes",
            "schedule",
            "schedules",
            "activated_at",
            "closed_on",
            "processed_through",
            "last_success_at",
            "last_error",
            "created_at",
        ]
        read_only_fields = [
            "id",
            "state",
            "activated_at",
            "closed_on",
            "processed_through",
            "last_success_at",
            "last_error",
            "created_at",
        ]

    def get_fields(self):
        fields = super().get_fields()
        request = self.context.get("request")
        if request is None or not request.user.is_authenticated:
            return fields
        actor = request.user
        instance = self.instance if isinstance(self.instance, Routine) else None
        action_name = "update" if instance is not None else "create"
        unit_caps = action_capability_candidates(CapabilityCode.TASKS_MANAGE, action_name)
        units_qs = fields["unit"].queryset.filter(active=True)
        if not globally_scoped(actor, unit_caps):
            allowed_units = set(permitted_unit_ids(actor, unit_caps))
            if instance is not None and instance.unit_id:
                allowed_units.add(str(instance.unit_id))
            units_qs = units_qs.filter(pk__in=allowed_units)
        fields["unit"].queryset = units_qs
        for name in ("services", "processes"):
            field = fields[name].child_relation
            field.queryset = scope_queryset(field.queryset, actor)
        for name in ("owner", "assignee"):
            fields[name].queryset = fields[name].queryset.filter(is_active=True)
        return fields

    def to_representation(self, instance):
        data = super().to_representation(instance)
        request = self.context.get("request")
        if request and request.user.is_authenticated:
            for name in ("services", "processes"):
                data[name] = [
                    str(pk)
                    for pk in scope_queryset(getattr(instance, name).all(), request.user).values_list(
                        "pk", flat=True
                    )
                ]
        return data

    def validate(self, data):
        if self.instance is None and "schedule" not in data:
            raise serializers.ValidationError({"schedule": _("Define a schedule before activation.")})
        template = data.get("template")
        if template and not template.active and template.pk != getattr(self.instance, "template_id", None):
            raise serializers.ValidationError({"template": _("This task template is inactive.")})
        return data

    def _save(self, data, routine=None):
        schedule = data.pop("schedule", None)
        try:
            return routines.save_routine(
                self.context["request"].user, data, routine=routine, schedule_values=schedule
            )
        except DjangoValidationError as exc:
            raise serializers.ValidationError(
                exc.message_dict if hasattr(exc, "message_dict") else exc.messages
            ) from exc

    def create(self, validated_data):
        if template := validated_data.get("template"):
            # As the routine form pre-fills them: what the client leaves out starts from the template.
            defaults = template.task_defaults()
            validated_data = {
                name: defaults[name] for name in ("description", "priority", "estimated_hours")
            } | validated_data
        return self._save(validated_data)

    def update(self, instance, validated_data):
        return self._save(validated_data, instance)


class RoutineCommandSerializer(serializers.Serializer):
    reason = serializers.CharField(required=False, allow_blank=True, default="")


class RoutineGenerateResponseSerializer(serializers.Serializer):
    generated = serializers.IntegerField()
    pending = serializers.IntegerField()
    last_error = serializers.CharField(allow_blank=True)


class RoutineViewSet(viewsets.ModelViewSet):
    queryset = Routine.objects.all()
    serializer_class = RoutineSerializer
    permission_classes = [permissions.IsAuthenticated]
    http_method_names = ["get", "post", "put", "patch", "head", "options"]

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):
            return Routine.objects.none()
        return routines.visible_routines(self.request.user).prefetch_related(
            "schedules", "services", "processes"
        )

    def update(self, request, *args, **kwargs):
        routines.require(request.user, self.get_object())
        return super().update(request, *args, **kwargs)

    @extend_schema(responses=RoutinePreviewSerializer)
    @action(detail=True, methods=["get"])
    def preview(self, request, pk=None):
        return Response(routines.preview(self.get_object()))

    @extend_schema(responses=TaskSerializer(many=True))
    @action(detail=True, methods=["get"])
    def occurrences(self, request, pk=None):
        from .permissions import task_queryset_for_user

        tasks = (
            task_queryset_for_user(request.user)
            .filter(routine_occurrence__routine=self.get_object())
            .order_by("routine_occurrence__nominal_date")
        )
        page = self.paginate_queryset(tasks)
        items = list(page) if page is not None else list(tasks)
        data = TaskSerializer(
            items,
            many=True,
            context={"request": request, "task_batch": TaskBatch(request.user, items)},
        ).data
        return self.get_paginated_response(data) if page is not None else Response(data)

    def command(self, request, operation):
        payload = RoutineCommandSerializer(data=request.data)
        payload.is_valid(raise_exception=True)
        try:
            routine = routines.change_state(
                request.user, self.get_object(), operation, **payload.validated_data
            )
        except DjangoValidationError as exc:
            raise serializers.ValidationError(exc.messages) from exc
        return Response(self.get_serializer(routine).data)

    @extend_schema(request=RoutineCommandSerializer)
    @action(detail=True, methods=["post"])
    def activate(self, request, pk=None):
        return self.command(request, "activate")

    @extend_schema(request=RoutineCommandSerializer)
    @action(detail=True, methods=["post"])
    def pause(self, request, pk=None):
        return self.command(request, "pause")

    @extend_schema(request=RoutineCommandSerializer)
    @action(detail=True, methods=["post"])
    def resume(self, request, pk=None):
        return self.command(request, "resume")

    @extend_schema(request=RoutineCommandSerializer)
    @action(detail=True, methods=["post"])
    def close(self, request, pk=None):
        return self.command(request, "close")

    @extend_schema(request=None, responses=RoutineGenerateResponseSerializer)
    @action(detail=True, methods=["post"])
    def generate(self, request, pk=None):
        routine = self.get_object()
        if routine.owner_id != request.user.pk:
            raise PermissionDenied
        if routine.state != "ACTIVE":
            raise serializers.ValidationError(_("Invalid routine transition."))
        result = routines.generate_all(routine.pk)
        routine.refresh_from_db()
        return Response(
            {
                "generated": result["generated"],
                "pending": result["pending"],
                "last_error": routine.display_last_error,
            }
        )
