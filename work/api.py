from __future__ import annotations

from django.core.exceptions import ValidationError as DjangoValidationError
from django.http import FileResponse
from django.utils.http import content_disposition_header
from django.utils.translation import gettext
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import serializers, status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import MethodNotAllowed, PermissionDenied, ValidationError
from rest_framework.response import Response

from core.audit import audit_request_id, audit_source
from core.models import AuditEvent, CapabilityCode
from core.permissions import apply_active_unit_scope, has_action_capability

from . import task_query
from .models import (
    Project,
    ProjectTemplate,
    Task,
    TaskAttachment,
    TaskChecklistItem,
    TaskComment,
    TaskFieldDefinition,
    TaskPoolPolicy,
    TaskTemplate,
    with_schedule_rollups,
)
from .permissions import (
    can_configure_pools,
    can_manage_project,
    project_queryset_for_user,
    task_queryset_for_user,
)
from .project_serializers import SchedulePreviewResponseSerializer, TaskTransitionSerializer
from .serializers import (
    AssignmentInputSerializer,
    CancelProjectInputSerializer,
    ChecklistInputSerializer,
    ChecklistMoveInputSerializer,
    ChecklistNotApplicableInputSerializer,
    CommentInputSerializer,
    FollowInputSerializer,
    ProjectListSerializer,
    ProjectMemberSerializer,
    ProjectSerializer,
    ProjectTemplateSerializer,
    ReasonInputSerializer,
    TaskBatch,
    TaskPoolPolicySerializer,
    TaskSerializer,
    TaskTemplateSerializer,
    TaskTimeEntryInputSerializer,
    TaskTimeEntrySerializer,
)
from .services import (
    TaskClaimConflict,
    add_attachment,
    add_checklist_item,
    add_comment,
    add_project_member,
    assign_task,
    claim_task,
    configure_pool_policy,
    create_project,
    create_task,
    edit_checklist_item,
    follow_task,
    log_time,
    may_edit_task,
    move_checklist_item,
    remove_attachment,
    remove_checklist_item,
    remove_project_member,
    return_task_to_pool,
    set_checklist_item_not_applicable,
    toggle_checklist_item,
    transition_project,
    transition_task,
    update_project,
    update_task,
)


def _validation_detail(exc: DjangoValidationError):
    return exc.message_dict if hasattr(exc, "message_dict") else exc.messages


def _run(function, /, *args, **kwargs):
    try:
        return function(*args, **kwargs)
    except TaskClaimConflict:
        raise
    except DjangoValidationError as exc:
        from .scheduling import SchedulePreviewRequired

        if isinstance(exc, SchedulePreviewRequired):
            from rest_framework.exceptions import APIException

            error = APIException()
            error.status_code = 409
            error.detail = exc.preview
            raise error from exc

        from .project_services import ProjectConflict

        if isinstance(exc, ProjectConflict):
            from rest_framework.exceptions import APIException

            conflict = APIException(_validation_detail(exc))
            conflict.status_code = 409
            raise conflict from exc
        raise ValidationError(_validation_detail(exc)) from exc


from .ppm_api import ExecutiveMixin, ManagementRelationsMixin  # noqa: E402
from .project_api import ProjectWorkspaceMixin  # noqa: E402
from .scrum_api import ProjectScrumMixin  # noqa: E402


class ProjectViewSet(
    ManagementRelationsMixin, ExecutiveMixin, ProjectScrumMixin, ProjectWorkspaceMixin, viewsets.ModelViewSet
):
    serializer_class = ProjectSerializer
    http_method_names = ["get", "post", "put", "patch", "delete", "head", "options"]

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):
            return Project.objects.none()
        queryset = project_queryset_for_user(self.request.user).prefetch_related(
            "memberships__user", "memberships__unit", "products", "services"
        )
        if self.action == "list":
            # Health reads the project tasks; only the detail lists them with assignees.
            return with_schedule_rollups(
                apply_active_unit_scope(queryset, self.request.user)
            ).prefetch_related("tasks")
        return queryset.prefetch_related("tasks__assignee")

    def get_serializer_class(self):
        return ProjectListSerializer if self.action == "list" else ProjectSerializer

    def create(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        project = _run(create_project, actor=request.user, **serializer.validated_data)
        return Response(self.get_serializer(project).data, status=status.HTTP_201_CREATED)

    @extend_schema(
        responses={200: ProjectSerializer, 409: SchedulePreviewResponseSerializer},
        description="Schedule changes that move tasks require a preview. Resubmit the unchanged edit with preview_token from error.detail.",
    )
    def update(self, request, *args, **kwargs):
        project = self.get_object()
        if not can_manage_project(request.user, project):
            raise PermissionDenied(gettext("You can't run this project."))
        serializer = self.get_serializer(project, data=request.data, partial=kwargs.get("partial", False))
        serializer.is_valid(raise_exception=True)
        project = _run(
            update_project,
            actor=request.user,
            project=project,
            **serializer.validated_data,
        )
        return Response(self.get_serializer(project).data)

    def destroy(self, request, *args, **kwargs):
        raise MethodNotAllowed("DELETE")

    @extend_schema(request=ProjectMemberSerializer)
    @action(detail=True, methods=["post"], url_path="team")
    def add_member(self, request, pk=None):
        project = self.get_object()
        serializer = ProjectMemberSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        member = _run(
            add_project_member,
            actor=request.user,
            project=project,
            user=serializer.validated_data["user"],
            unit=serializer.validated_data.get("unit"),
            allocation_percent=serializer.validated_data.get("allocation_percent", 100),
        )
        return Response(ProjectMemberSerializer(member).data, status=status.HTTP_201_CREATED)

    @action(
        detail=True,
        methods=["delete"],
        url_path=r"team/(?P<member_pk>[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})",
    )
    def remove_member(self, request, pk=None, member_pk=None):
        project = self.get_object()
        member = project.memberships.filter(pk=member_pk).first()
        if member is None:
            return Response(status=status.HTTP_404_NOT_FOUND)
        _run(remove_project_member, actor=request.user, member=member)
        return Response(status=status.HTTP_204_NO_CONTENT)

    def _transition(self, request, target, serializer_class=ReasonInputSerializer):
        payload = serializer_class(data=request.data)
        payload.is_valid(raise_exception=True)
        extra = (
            {"cancel_open_tasks": payload.validated_data["cancel_open_tasks"]}
            if "cancel_open_tasks" in payload.validated_data
            else {}
        )
        project = _run(
            transition_project,
            actor=request.user,
            project=self.get_object(),
            target_status=target,
            justification=payload.validated_data.get("justification", ""),
            **extra,
        )
        return Response(self.get_serializer(project).data)

    @action(detail=True, methods=["post"])
    def activate(self, request, pk=None):
        return self._transition(request, "ACTIVE")

    @action(detail=True, methods=["post"])
    def pause(self, request, pk=None):
        return self._transition(request, "PAUSED")

    @action(detail=True, methods=["post"])
    def complete(self, request, pk=None):
        return self._transition(request, "COMPLETED")

    @extend_schema(request=CancelProjectInputSerializer)
    @action(detail=True, methods=["post"])
    def cancel(self, request, pk=None):
        return self._transition(request, "CANCELLED", serializer_class=CancelProjectInputSerializer)


class TaskViewSet(viewsets.ModelViewSet):
    serializer_class = TaskSerializer
    http_method_names = ["get", "post", "put", "patch", "delete", "head", "options"]

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):
            return Task.objects.none()
        queryset = task_queryset_for_user(self.request.user).select_related("routine_occurrence")
        if self.action == "list":
            queryset = apply_active_unit_scope(queryset.filter(structure_type="ACTIVITY"), self.request.user)
            text = self.request.query_params.get("query", "").strip()
            if text:
                from .task_query import compile_query

                try:
                    condition, order, _ = compile_query(text, self.request.user)
                except DjangoValidationError as exc:
                    raise ValidationError({"query": exc.messages}) from exc
                queryset = queryset.filter(condition)
                if order:
                    queryset = queryset.order_by(*order, "pk")
        return queryset.prefetch_related(
            "checklist__completed_by",
            "followers__user",
            "comments__author",
            "attachments",
        )

    @extend_schema(
        parameters=[
            OpenApiParameter(
                "query",
                str,
                description=task_query.SYNTAX,
            )
        ]
    )
    def list(self, request, *args, **kwargs):
        page = self.paginate_queryset(self.filter_queryset(self.get_queryset()))
        if page is None:
            return super().list(request, *args, **kwargs)
        context = {**self.get_serializer_context(), "task_batch": TaskBatch(request.user, page)}
        return self.get_paginated_response(TaskSerializer(page, many=True, context=context).data)

    def create(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        task = _run(create_task, actor=request.user, **serializer.validated_data)
        return Response(self.get_serializer(task).data, status=status.HTTP_201_CREATED)

    @extend_schema(
        responses={200: TaskSerializer, 409: SchedulePreviewResponseSerializer},
        description="Dependent date changes or conversion to automatic scheduling require review. Resubmit the unchanged edit with preview_token from error.detail.",
    )
    def update(self, request, *args, **kwargs):
        task = self.get_object()
        if not may_edit_task(request.user, task):
            raise PermissionDenied(gettext("You cannot edit this task."))
        serializer = self.get_serializer(task, data=request.data, partial=kwargs.get("partial", False))
        serializer.is_valid(raise_exception=True)
        task = _run(update_task, actor=request.user, task=task, **serializer.validated_data)
        return Response(self.get_serializer(task).data)

    def destroy(self, request, *args, **kwargs):
        raise MethodNotAllowed("DELETE")

    @action(detail=True, methods=["post"])
    def claim(self, request, pk=None):
        try:
            task = claim_task(actor=request.user, task=self.get_object())
        except TaskClaimConflict as exc:
            return Response(
                {"detail": _validation_detail(exc)},
                status=status.HTTP_409_CONFLICT,
            )
        except DjangoValidationError as exc:
            raise ValidationError(_validation_detail(exc)) from exc
        return Response(self.get_serializer(task).data)

    @extend_schema(request=AssignmentInputSerializer)
    @action(detail=True, methods=["post"])
    def assign(self, request, pk=None):
        payload = AssignmentInputSerializer(data=request.data)
        payload.is_valid(raise_exception=True)
        task = _run(
            assign_task,
            actor=request.user,
            task=self.get_object(),
            assignee=payload.validated_data["assignee"],
            reason=payload.validated_data.get("reason", ""),
        )
        return Response(self.get_serializer(task).data)

    @extend_schema(request=ReasonInputSerializer)
    @action(detail=True, methods=["post"], url_path="return-to-pool")
    def return_to_pool(self, request, pk=None):
        payload = ReasonInputSerializer(data=request.data)
        payload.is_valid(raise_exception=True)
        task = _run(
            return_task_to_pool,
            actor=request.user,
            task=self.get_object(),
            justification=payload.validated_data.get("justification", ""),
        )
        return Response(self.get_serializer(task).data)

    @extend_schema(request=TaskTransitionSerializer, responses=TaskSerializer)
    @action(detail=True, methods=["post"])
    def transition(self, request, pk=None):
        payload = TaskTransitionSerializer(data=request.data)
        payload.is_valid(raise_exception=True)
        task = _run(transition_task, actor=request.user, task=self.get_object(), **payload.validated_data)
        return Response(
            {**self.get_serializer(task).data, "warnings": getattr(task, "transition_warnings", [])}
        )

    def _transition(self, request, action_name):
        payload = ReasonInputSerializer(data=request.data)
        payload.is_valid(raise_exception=True)
        task = _run(
            transition_task,
            actor=request.user,
            task=self.get_object(),
            action=action_name,
            target_status=request.data.get("target_status"),
            justification=payload.validated_data.get("justification", ""),
        )
        return Response(self.get_serializer(task).data)

    @action(detail=True, methods=["post"])
    def start(self, request, pk=None):
        return self._transition(request, "start")

    @action(detail=True, methods=["post"])
    def wait(self, request, pk=None):
        return self._transition(request, "wait")

    @action(detail=True, methods=["post"])
    def block(self, request, pk=None):
        return self._transition(request, "block")

    @action(detail=True, methods=["post"])
    def done(self, request, pk=None):
        return self._transition(request, "done")

    @action(detail=True, methods=["post"])
    def cancel(self, request, pk=None):
        return self._transition(request, "cancel")

    @action(detail=True, methods=["post"])
    def reopen(self, request, pk=None):
        return self._transition(request, "reopen")

    @extend_schema(request=FollowInputSerializer)
    @action(detail=True, methods=["post"])
    def follow(self, request, pk=None):
        payload = FollowInputSerializer(data=request.data)
        payload.is_valid(raise_exception=True)
        _run(
            follow_task,
            actor=request.user,
            task=self.get_object(),
            enabled=payload.validated_data["enabled"],
        )
        return Response(status=status.HTTP_204_NO_CONTENT)

    @extend_schema(request=CommentInputSerializer)
    @action(detail=True, methods=["post"])
    def comments(self, request, pk=None):
        payload = CommentInputSerializer(data=request.data)
        payload.is_valid(raise_exception=True)
        comment = _run(
            add_comment,
            actor=request.user,
            task=self.get_object(),
            body=payload.validated_data["body"],
        )
        return Response({"id": comment.pk, "body": comment.body}, status=status.HTTP_201_CREATED)

    @extend_schema(request=ChecklistInputSerializer)
    @action(detail=True, methods=["post"], url_path="checklist")
    def checklist_add(self, request, pk=None):
        payload = ChecklistInputSerializer(data=request.data)
        payload.is_valid(raise_exception=True)
        item = _run(
            add_checklist_item,
            actor=request.user,
            task=self.get_object(),
            title=payload.validated_data["title"],
        )
        return Response({"id": item.pk, "title": item.title}, status=status.HTTP_201_CREATED)

    @action(
        detail=True,
        methods=["post"],
        url_path=r"checklist/(?P<item_pk>[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})/toggle",
    )
    def checklist_toggle(self, request, pk=None, item_pk=None):
        task = self.get_object()
        item = TaskChecklistItem.objects.filter(pk=item_pk, task=task).first()
        if item is None:
            return Response(status=status.HTTP_404_NOT_FOUND)
        item = _run(toggle_checklist_item, actor=request.user, item=item)
        return Response({"id": item.pk, "completed": item.completed})

    @extend_schema(request=ChecklistInputSerializer)
    @action(
        detail=True,
        methods=["patch", "delete"],
        url_path=r"checklist/(?P<item_pk>[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})",
    )
    def checklist_item(self, request, pk=None, item_pk=None):
        task = self.get_object()
        item = TaskChecklistItem.objects.filter(pk=item_pk, task=task).first()
        if item is None:
            return Response(status=status.HTTP_404_NOT_FOUND)
        if request.method == "DELETE":
            _run(remove_checklist_item, actor=request.user, item=item)
            return Response(status=status.HTTP_204_NO_CONTENT)
        payload = ChecklistInputSerializer(data=request.data)
        payload.is_valid(raise_exception=True)
        item = _run(edit_checklist_item, actor=request.user, item=item, title=payload.validated_data["title"])
        return Response({"id": item.pk, "title": item.title})

    @extend_schema(request=ChecklistMoveInputSerializer)
    @action(
        detail=True,
        methods=["post"],
        url_path=r"checklist/(?P<item_pk>[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})/move",
    )
    def checklist_move(self, request, pk=None, item_pk=None):
        task = self.get_object()
        item = TaskChecklistItem.objects.filter(pk=item_pk, task=task).first()
        if item is None:
            return Response(status=status.HTTP_404_NOT_FOUND)
        payload = ChecklistMoveInputSerializer(data=request.data)
        payload.is_valid(raise_exception=True)
        item = _run(
            move_checklist_item, actor=request.user, item=item, direction=payload.validated_data["direction"]
        )
        return Response({"id": item.pk, "position": item.position})

    @extend_schema(request=ChecklistNotApplicableInputSerializer)
    @action(
        detail=True,
        methods=["post"],
        url_path=r"checklist/(?P<item_pk>[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})/not-applicable",
    )
    def checklist_not_applicable(self, request, pk=None, item_pk=None):
        task = self.get_object()
        item = TaskChecklistItem.objects.filter(pk=item_pk, task=task).first()
        if item is None:
            return Response(status=status.HTTP_404_NOT_FOUND)
        payload = ChecklistNotApplicableInputSerializer(data=request.data)
        payload.is_valid(raise_exception=True)
        item = _run(
            set_checklist_item_not_applicable,
            actor=request.user,
            item=item,
            not_applicable=payload.validated_data["not_applicable"],
            reason=payload.validated_data.get("reason", ""),
        )
        return Response({"id": item.pk, "not_applicable": item.not_applicable})

    @extend_schema(request={"multipart/form-data": {"type": "object"}})
    @action(detail=True, methods=["post"], url_path="attachments")
    def attachment_add(self, request, pk=None):
        upload = request.FILES.get("file")
        if upload is None:
            raise ValidationError({"file": gettext("Send a file.")})
        comment = None
        comment_id = request.data.get("comment")
        if comment_id:
            comment_id = serializers.UUIDField().run_validation(comment_id)
            comment = TaskComment.objects.filter(
                pk=comment_id,
                task=self.get_object(),
            ).first()
            if comment is None:
                raise ValidationError({"comment": gettext("Invalid comment for this task.")})
        attachment = _run(
            add_attachment,
            actor=request.user,
            task=self.get_object(),
            upload=upload,
            comment=comment,
        )
        return Response({"id": attachment.pk}, status=status.HTTP_201_CREATED)

    @action(
        detail=True,
        methods=["get"],
        url_path=r"attachments/(?P<attachment_pk>[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})/download",
    )
    def attachment_download(self, request, pk=None, attachment_pk=None):
        # As on the task page: reading evidence follows read access to the task itself;
        # exporting a collection of tasks is a separate capability.
        task = self.get_object()
        attachment = TaskAttachment.objects.filter(
            pk=attachment_pk, task=task, removed_at__isnull=True
        ).first()
        if attachment is None or not attachment.file:
            return Response(status=status.HTTP_404_NOT_FOUND)
        AuditEvent.append(
            action="DOWNLOAD",
            object_type="work.taskattachment",
            object_id=str(attachment.pk),
            actor=request.user,
            source=audit_source.get(),
            request_id=audit_request_id.get(),
            metadata={"task_id": str(task.pk), "sha256": attachment.sha256},
        )
        response = FileResponse(attachment.file.open("rb"), content_type="application/octet-stream")
        response["Content-Disposition"] = content_disposition_header(True, attachment.original_name)
        response["X-Content-Type-Options"] = "nosniff"
        response["Cache-Control"] = "private, no-store"
        return response

    @action(
        detail=True,
        methods=["delete"],
        url_path=r"attachments/(?P<attachment_pk>[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})",
    )
    def attachment_remove(self, request, pk=None, attachment_pk=None):
        task = self.get_object()
        attachment = TaskAttachment.objects.filter(pk=attachment_pk, task=task).first()
        if attachment is None:
            return Response(status=status.HTTP_404_NOT_FOUND)
        _run(remove_attachment, actor=request.user, attachment=attachment)
        return Response(status=status.HTTP_204_NO_CONTENT)

    @extend_schema(
        methods=["GET"],
        responses={200: TaskTimeEntrySerializer(many=True)},
    )
    @extend_schema(
        methods=["POST"],
        request=TaskTimeEntryInputSerializer,
        responses={201: TaskTimeEntrySerializer},
    )
    @action(detail=True, methods=["get", "post"], url_path="time-entries")
    def time_entries(self, request, pk=None):
        task = self.get_object()
        if request.method == "GET":
            entries = task.time_entries.select_related("user").order_by("-spent_on", "-created_at")
            page = self.paginate_queryset(entries)
            data = TaskTimeEntrySerializer(page if page is not None else entries, many=True).data
            return self.get_paginated_response(data) if page is not None else Response(data)
        payload = TaskTimeEntryInputSerializer(data=request.data)
        payload.is_valid(raise_exception=True)
        entry = _run(
            log_time,
            actor=request.user,
            task=task,
            spent_on=payload.validated_data["spent_on"],
            hours=payload.validated_data["hours"],
            note=payload.validated_data.get("note", ""),
        )
        return Response(TaskTimeEntrySerializer(entry).data, status=status.HTTP_201_CREATED)


class TaskPoolPolicyViewSet(viewsets.ModelViewSet):
    serializer_class = TaskPoolPolicySerializer
    http_method_names = ["get", "post", "put", "patch", "head", "options"]

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):
            return TaskPoolPolicy.objects.none()
        policies = TaskPoolPolicy.objects.select_related(
            "unit", "required_role", "required_capability", "configured_by"
        )
        allowed = [
            policy.pk
            for policy in policies
            if can_configure_pools(self.request.user, str(policy.unit_id) if policy.unit_id else "")
        ]
        return policies.filter(pk__in=allowed)

    def create(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        policy = _run(
            configure_pool_policy,
            actor=request.user,
            **serializer.validated_data,
        )
        return Response(self.get_serializer(policy).data, status=status.HTTP_201_CREATED)

    def update(self, request, *args, **kwargs):
        policy = self.get_object()
        serializer = self.get_serializer(policy, data=request.data, partial=kwargs.get("partial", False))
        serializer.is_valid(raise_exception=True)
        policy = _run(
            configure_pool_policy,
            actor=request.user,
            unit=policy.unit,
            required_role=policy.required_role,
            required_capability=policy.required_capability,
            self_claim_enabled=serializer.validated_data.get("self_claim_enabled", policy.self_claim_enabled),
        )
        return Response(self.get_serializer(policy).data)

    def destroy(self, request, *args, **kwargs):
        raise MethodNotAllowed("DELETE")


class TaskTemplateViewSet(viewsets.ModelViewSet):
    """Task templates: task creators read the active ones; Settings flow managers maintain them."""

    serializer_class = TaskTemplateSerializer
    http_method_names = ["get", "post", "put", "patch", "head", "options"]

    def get_queryset(self):
        from .task_templates import can_manage_templates, visible_templates

        user = self.request.user
        if getattr(self, "swagger_fake_view", False) or not (
            can_manage_templates(user) or has_action_capability(user, CapabilityCode.TASKS_MANAGE, "create")
        ):
            return TaskTemplate.objects.none()
        return visible_templates(user)

    def _save(self, request, template, *, partial=False, created=False):
        from .task_templates import save_template

        serializer = self.get_serializer(template, data=request.data, partial=partial)
        serializer.is_valid(raise_exception=True)
        values = dict(serializer.validated_data)
        rows = values.pop("task_fields", [])
        for name, value in values.items():
            setattr(template, name, value)
        existing = {} if template._state.adding else {item.pk: item for item in template.task_fields.all()}
        fields = []
        for row in rows:
            row = dict(row)
            pk = row.pop("id", None)
            if pk is not None and pk not in existing:
                raise ValidationError({"custom_fields": gettext("Unknown field of this template.")})
            field = existing[pk] if pk is not None else TaskFieldDefinition()
            for name, value in row.items():
                setattr(field, name, value)
            fields.append(field)
        template = _run(save_template, actor=request.user, template=template, fields=fields)
        template = TaskTemplate.objects.get(pk=template.pk)  # drop the stale prefetched fields
        return Response(
            self.get_serializer(template).data,
            status=status.HTTP_201_CREATED if created else status.HTTP_200_OK,
        )

    def create(self, request, *args, **kwargs):
        return self._save(request, TaskTemplate(), created=True)

    def update(self, request, *args, **kwargs):
        return self._save(request, self.get_object(), partial=kwargs.get("partial", False))

    def destroy(self, request, *args, **kwargs):
        raise MethodNotAllowed("DELETE")


class ProjectTemplateViewSet(viewsets.ModelViewSet):
    """Project templates: project creators read the active ones; Settings flow managers maintain them.

    A row list sent replaces that list; lists left out are kept."""

    serializer_class = ProjectTemplateSerializer
    http_method_names = ["get", "post", "put", "patch", "head", "options"]

    def get_queryset(self):
        from .project_templates import can_manage_templates, visible_templates

        user = self.request.user
        if getattr(self, "swagger_fake_view", False) or not (
            can_manage_templates(user)
            or has_action_capability(user, CapabilityCode.PROJECTS_MANAGE, "create")
        ):
            return ProjectTemplate.objects.none()
        return visible_templates(user)

    def _save(self, request, template, *, partial=False, created=False):
        from .project_templates import rows_of, save_template, template_from_project

        serializer = self.get_serializer(template, data=request.data, partial=partial)
        serializer.is_valid(raise_exception=True)
        values = dict(serializer.validated_data)
        source = values.pop("source_project", None)
        if source is not None:
            if not created:
                raise ValidationError(
                    {"source_project": gettext("A project is mirrored only into a new template.")}
                )
            template = _run(
                template_from_project, actor=request.user, project=source, name=values.get("name")
            )
        else:
            rows = {} if created else rows_of(template)
            rows |= {name: values.pop(name) for name in ProjectTemplateSerializer.ROWS if name in values}
            for name, value in values.items():
                setattr(template, name, value)
            template = _run(save_template, actor=request.user, template=template, **rows)
        return Response(
            self.get_serializer(template).data,
            status=status.HTTP_201_CREATED if created else status.HTTP_200_OK,
        )

    def create(self, request, *args, **kwargs):
        return self._save(request, ProjectTemplate(), created=True)

    def update(self, request, *args, **kwargs):
        return self._save(request, self.get_object(), partial=kwargs.get("partial", False))
