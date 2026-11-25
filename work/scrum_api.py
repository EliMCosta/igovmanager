from django.http import Http404
from django.shortcuts import get_object_or_404
from django.utils.translation import gettext
from drf_spectacular.utils import extend_schema
from rest_framework import serializers
from rest_framework.decorators import action
from rest_framework.response import Response

from core.module_access import require_modules

from .models import BacklogItem, Sprint
from .project_api import run
from .project_services import require_detail, require_manager
from .scrum_services import (
    BACKLOG_OWNER_OPERATIONS,
    owns_product,
    require_delivery_access,
    save_scrum,
    scrum_action,
    scrum_data,
)


class BacklogSerializer(serializers.Serializer):
    id = serializers.UUIDField(read_only=True)
    delivery_id = serializers.UUIDField(required=False)
    title = serializers.CharField(max_length=240, required=False)
    description = serializers.CharField(required=False, allow_blank=True)
    acceptance_criteria = serializers.CharField(required=False, allow_blank=True)
    story_points = serializers.IntegerField(required=False, allow_null=True, min_value=0, max_value=1000)
    state = serializers.CharField(read_only=True)
    completed_at = serializers.DateTimeField(read_only=True, allow_null=True)
    position = serializers.IntegerField(read_only=True)


class SprintSerializer(serializers.ModelSerializer):
    class Meta:
        model = Sprint
        fields = [
            "id",
            "title",
            "goal",
            "start_date",
            "end_date",
            "state",
            "closed_at",
            "cancellation_reason",
            "capacity_points",
        ]
        read_only_fields = ["id", "state", "closed_at", "cancellation_reason"]


class ScrumActionSerializer(serializers.Serializer):
    operation = serializers.ChoiceField(
        choices=[
            "complete",
            "reopen",
            "archive",
            "order_backlog",
            "move",
            "link_task",
            "unlink_task",
            "allocate",
            "remove",
            "order_sprint",
            "start",
            "close",
            "cancel",
        ]
    )
    item = serializers.UUIDField(required=False)
    sprint = serializers.UUIDField(required=False)
    task = serializers.UUIDField(required=False)
    destination_parent = serializers.UUIDField(required=False)
    direction = serializers.ChoiceField(choices=["up", "down"], required=False)
    justification = serializers.CharField(required=False, allow_blank=True, default="")
    source = serializers.UUIDField(required=False, allow_null=True)
    destination = serializers.UUIDField(required=False, allow_null=True)
    before = serializers.UUIDField(required=False, allow_null=True)
    version = serializers.CharField(required=False)

    def validate(self, attrs):
        if attrs["operation"] == "unlink_task" and "destination_parent" not in attrs:
            raise serializers.ValidationError(
                {"destination_parent": gettext("Select the destination parent task.")}
            )
        if attrs["operation"] == "move":
            for field in ("item", "source", "destination", "version"):
                if field not in attrs:
                    raise serializers.ValidationError({field: gettext("Mandatory field for movement.")})
        return attrs


class ScrumTaskSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    title = serializers.CharField()
    status = serializers.CharField()


class BacklogDataSerializer(BacklogSerializer):
    tasks = ScrumTaskSerializer(many=True)

    execution_status = serializers.CharField(read_only=True)


class SprintEntrySerializer(serializers.Serializer):
    item = serializers.UUIDField()
    position = serializers.IntegerField()
    allocated = serializers.BooleanField()
    result = serializers.JSONField()


class SprintDataSerializer(SprintSerializer):
    items = SprintEntrySerializer(many=True)
    committed_points = serializers.IntegerField(read_only=True)
    completed_points = serializers.IntegerField(read_only=True)

    class Meta(SprintSerializer.Meta):
        fields = [*SprintSerializer.Meta.fields, "items", "committed_points", "completed_points"]


class ScrumDataSerializer(serializers.Serializer):
    scrum_enabled = serializers.BooleanField()
    backlog = BacklogDataSerializer(many=True)
    sprints = SprintDataSerializer(many=True)
    average_velocity = serializers.FloatField(allow_null=True)


class ProjectScrumMixin:
    @extend_schema(responses=ScrumDataSerializer)
    @action(detail=True, methods=["get"], url_path="scrum")
    def scrum(self, request, pk=None):
        return Response(scrum_data(self.get_object(), request.user))

    @extend_schema(request=BacklogSerializer, responses=BacklogSerializer)
    @action(detail=True, methods=["post"], url_path="scrum/backlog")
    def scrum_backlog_create(self, request, pk=None):
        return self._save_scrum(request, "backlog", BacklogSerializer)

    @extend_schema(request=BacklogSerializer, responses=BacklogSerializer)
    @action(detail=True, methods=["get", "patch"], url_path=r"scrum/backlog/(?P<item_pk>[0-9a-f-]{36})")
    def scrum_backlog_update(self, request, pk=None, item_pk=None):
        return self._save_scrum(request, "backlog", BacklogSerializer, item_pk)

    @extend_schema(request=SprintSerializer, responses=SprintSerializer)
    @action(detail=True, methods=["post"], url_path="scrum/sprints")
    def scrum_sprint_create(self, request, pk=None):
        return self._save_scrum(request, "sprints", SprintSerializer)

    @extend_schema(request=SprintSerializer, responses=SprintSerializer)
    @action(detail=True, methods=["get", "patch"], url_path=r"scrum/sprints/(?P<sprint_pk>[0-9a-f-]{36})")
    def scrum_sprint_update(self, request, pk=None, sprint_pk=None):
        return self._save_scrum(request, "sprints", SprintSerializer, sprint_pk)

    def _save_scrum(self, request, kind, serializer_class, record_pk=None):
        project = self.get_object()
        require_detail(request.user, project)
        if request.method != "GET" and not (
            kind == "backlog" and record_pk is not None and owns_product(request.user, project)
        ):
            require_manager(request.user, project)
        if record_pk is not None:
            record_pk = serializers.UUIDField().run_validation(record_pk)
        if request.method == "GET":
            if not project.scrum_visible:
                raise Http404
            obj = get_object_or_404(
                BacklogItem if kind == "backlog" else Sprint, project=project, pk=record_pk
            )
            if kind == "backlog":
                require_delivery_access(request.user, obj)
            return Response(serializer_class(obj).data)
        payload = serializer_class(data=request.data, partial=record_pk is not None)
        payload.is_valid(raise_exception=True)
        obj = run(
            save_scrum,
            actor=request.user,
            project=project,
            kind=kind,
            values=payload.validated_data,
            pk=record_pk,
        )
        return Response(serializer_class(obj).data, status=200 if record_pk else 201)

    @extend_schema(request=ScrumActionSerializer, responses=ScrumDataSerializer)
    @action(detail=True, methods=["post"], url_path="scrum/actions")
    def scrum_actions(self, request, pk=None):
        project = self.get_object()
        require_detail(request.user, project)
        operation = request.data.get("operation") if hasattr(request.data, "get") else None
        if not (
            isinstance(operation, str)
            and operation in BACKLOG_OWNER_OPERATIONS
            and owns_product(request.user, project)
        ):
            require_manager(request.user, project)
        payload = ScrumActionSerializer(data=request.data)
        payload.is_valid(raise_exception=True)
        if payload.validated_data["operation"] in {"link_task", "unlink_task"}:
            require_modules(request, "tasks")
        run(scrum_action, actor=request.user, project=project, **payload.validated_data)
        return Response(scrum_data(project, request.user))
