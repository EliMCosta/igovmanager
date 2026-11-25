from __future__ import annotations

from decimal import Decimal

from django.contrib.auth import get_user_model
from django.db.models import Sum
from django.urls import reverse
from django.utils.translation import gettext
from drf_spectacular.utils import extend_schema_field
from rest_framework import serializers

from governance.portfolio_serializers import PORTFOLIO_FIELDS, PortfolioReferencesMixin

from .adapters import source_editable_fields
from .models import (
    Project,
    ProjectMember,
    ProjectTemplate,
    ProjectTemplateCost,
    ProjectTemplateItem,
    ProjectTemplateRisk,
    ProjectTemplateStakeholder,
    Task,
    TaskAttachment,
    TaskChecklistItem,
    TaskComment,
    TaskFieldDefinition,
    TaskFollower,
    TaskPoolPolicy,
    TaskTemplate,
    TaskTimeEntry,
)
from .permissions import can_view_project_detail, can_view_task, project_objective_queryset


class UserSummarySerializer(serializers.ModelSerializer):
    display_name = serializers.SerializerMethodField()

    class Meta:
        model = get_user_model()
        fields = ["id", "username", "display_name"]

    def get_display_name(self, obj) -> str:
        return obj.get_full_name() or obj.get_username()


class ProjectMemberSerializer(serializers.ModelSerializer):
    user_detail = UserSummarySerializer(source="user", read_only=True)

    class Meta:
        model = ProjectMember
        fields = ["id", "user", "user_detail", "unit", "allocation_percent", "added_by", "created_at"]
        read_only_fields = ["id", "added_by", "created_at"]


class TaskChecklistItemSerializer(serializers.ModelSerializer):
    completed = serializers.BooleanField(read_only=True)
    not_applicable = serializers.BooleanField(read_only=True)

    class Meta:
        model = TaskChecklistItem
        fields = [
            "id",
            "title",
            "position",
            "completed",
            "completed_at",
            "completed_by",
            "not_applicable",
            "not_applicable_reason",
            "created_at",
        ]
        read_only_fields = fields


class TaskAttachmentSerializer(serializers.ModelSerializer):
    download_url = serializers.SerializerMethodField()

    class Meta:
        model = TaskAttachment
        fields = [
            "id",
            "comment",
            "original_name",
            "mime_type",
            "size",
            "sha256",
            "uploaded_by",
            "created_at",
            "removed_at",
            "download_url",
        ]
        read_only_fields = fields

    def get_download_url(self, obj) -> str:
        if not obj.available:
            return ""
        request = self.context.get("request")
        path = reverse("task-attachment-download", kwargs={"pk": obj.task_id, "attachment_pk": obj.pk})
        return request.build_absolute_uri(path) if request else path


class TaskCommentSerializer(serializers.ModelSerializer):
    author_detail = UserSummarySerializer(source="author", read_only=True)
    attachments = serializers.SerializerMethodField()

    class Meta:
        model = TaskComment
        fields = ["id", "author", "author_detail", "body", "attachments", "created_at"]
        read_only_fields = fields

    @extend_schema_field(TaskAttachmentSerializer(many=True))
    def get_attachments(self, obj) -> list[dict]:
        return TaskAttachmentSerializer(
            obj.attachments.all(),
            many=True,
            context=self.context,
        ).data


class TaskFollowerSerializer(serializers.ModelSerializer):
    user_detail = UserSummarySerializer(source="user", read_only=True)

    class Meta:
        model = TaskFollower
        fields = ["id", "user", "user_detail", "created_at"]
        read_only_fields = fields


class TaskSummarySerializer(serializers.ModelSerializer):
    status_label = serializers.CharField(source="get_status_display", read_only=True)
    priority_label = serializers.CharField(source="get_priority_display", read_only=True)

    class Meta:
        model = Task
        fields = [
            "id",
            "title",
            "status",
            "status_label",
            "priority",
            "priority_label",
            "assignee",
            "due_date",
            "source_managed",
        ]


class TaskRequirementSerializer(serializers.Serializer):
    type = serializers.ChoiceField(choices=["ROLE", "CAPABILITY"])
    code = serializers.CharField()
    label = serializers.CharField()


class ProjectVersionLinkSerializer(serializers.Serializer):
    version = serializers.UUIDField()
    releases = serializers.ListField(child=serializers.UUIDField(), required=False, default=list)


@extend_schema_field(ProjectVersionLinkSerializer(many=True))
class ProjectVersionLinksField(serializers.Field):
    def get_attribute(self, instance):
        return instance

    def to_representation(self, instance):
        from .catalog_links import configuration_links

        request = self.context.get("request")
        if not self.parent._detail(instance):
            return []
        if isinstance(self.parent, ProjectListSerializer):
            from .catalog_links import configuration_links_for_projects

            cache = self.context.setdefault("_project_version_links", {})
            if not cache:
                cache.update(
                    configuration_links_for_projects(
                        [row.pk for row in self.parent.parent.instance], request.user
                    )
                )
            return cache[instance.pk]
        return configuration_links(instance, request.user)

    def to_internal_value(self, data):
        serializer = ProjectVersionLinkSerializer(data=data, many=True)
        serializer.is_valid(raise_exception=True)
        return serializer.validated_data


class ProjectSerializer(PortfolioReferencesMixin, serializers.ModelSerializer):
    preview_token = serializers.CharField(required=False, write_only=True)
    template = serializers.PrimaryKeyRelatedField(
        queryset=ProjectTemplate.objects.all(),
        required=False,
        allow_null=True,
        help_text="Project template, chosen at creation: its plan, charter, stakeholders, risks and costs "
        "seed the project, and its settings fill the fields left out.",
    )
    forecast_finish = serializers.DateField(read_only=True)
    forecast_variance = serializers.IntegerField(read_only=True, allow_null=True)
    task_workflow_version = serializers.IntegerField(required=False, min_value=1)
    version_links = ProjectVersionLinksField(required=False)

    portfolio_fields = (*PORTFOLIO_FIELDS, "services")
    product_managers = serializers.SerializerMethodField()

    def _detail(self, obj) -> bool:
        """can_view_project_detail once per project; the list context is shared by its rows."""
        cache = self.context.setdefault("_project_detail", {})
        if obj.pk not in cache:
            request = self.context.get("request")
            cache[obj.pk] = bool(request and can_view_project_detail(request.user, obj))
        return cache[obj.pk]

    def get_product_managers(self, obj) -> list[dict]:
        from .project_configuration import project_product_managers

        request = self.context.get("request")
        if not self._detail(obj):
            return []
        return [
            {"id": owner.pk, "name": owner.get_full_name() or owner.username}
            for owner in project_product_managers(obj, request.user)
        ]

    def to_internal_value(self, data):
        if "product_manager" in data:
            raise serializers.ValidationError(
                {"product_manager": gettext("Owners are now defined in the portfolio.")}
            )
        return super().to_internal_value(data)

    def get_fields(self):
        fields = super().get_fields()
        request = self.context.get("request")
        field = fields["institutional_objective"]
        field.queryset = (
            project_objective_queryset(
                request.user, current_id=getattr(self.instance, "institutional_objective_id", None)
            )
            if request and request.user.is_authenticated
            else field.queryset.none()
        )
        return fields

    release_summary = serializers.SerializerMethodField()

    def get_release_summary(self, obj) -> list[dict]:
        request = self.context.get("request")
        if not self._detail(obj):
            return []
        from .release_services import project_release_rows

        return project_release_rows(request.user, {obj.pk})

    outcomes = serializers.SerializerMethodField()

    def get_outcomes(self, obj) -> dict | None:
        request = self.context.get("request")
        if not self._detail(obj):
            return None
        from .project_queries import outcomes

        return outcomes(obj, request.user)

    progress = serializers.IntegerField(source="progress_percent", read_only=True)
    health = serializers.CharField(read_only=True)
    status_label = serializers.CharField(source="get_status_display", read_only=True)
    priority_label = serializers.CharField(source="get_priority_display", read_only=True)
    team = ProjectMemberSerializer(source="memberships", many=True, read_only=True)
    tasks = serializers.SerializerMethodField()

    class Meta:
        model = Project
        fields = [
            "id",
            "code",
            "title",
            "description",
            "unit",
            "manager",
            "manager_role",
            "product_managers",
            "task_workflow",
            "task_workflow_version",
            "default_scheduling_mode",
            "gantt_enabled",
            "kanban_enabled",
            "kanban_wip_limits",
            "preview_token",
            "schedule_needs_recalculation",
            "forecast_finish",
            "forecast_variance",
            "services",
            "products",
            "priority",
            "priority_label",
            "planned_start",
            "planned_end",
            "status",
            "status_label",
            "status_note",
            "institutional_objective",
            "approach",
            "scrum_enabled",
            "template",
            "outcomes",
            "release_summary",
            "version_links",
            "progress",
            "health",
            "team",
            "tasks",
            "created_by",
            "updated_by",
            "created_at",
            "updated_at",
        ]
        read_only_fields = [
            "id",
            "status",
            "status_note",
            "schedule_needs_recalculation",
            "created_by",
            "updated_by",
            "created_at",
            "updated_at",
        ]

    @extend_schema_field(TaskSummarySerializer(many=True))
    def get_tasks(self, obj) -> list[dict]:
        request = self.context.get("request")
        if request is None:
            return []
        visible = [task for task in obj.tasks.all() if can_view_task(request.user, task)]
        return TaskSummarySerializer(visible, many=True).data

    def to_representation(self, instance):
        data = super().to_representation(instance)
        if self.context.get("request") and not self._detail(instance):
            data["description"] = ""
            data["team"] = []
            if "tasks" in data:
                data["tasks"] = []
        return data

    def validate(self, attrs):
        template = attrs.get("template")
        if self.instance:
            if "template" in attrs and template != self.instance.template:
                raise serializers.ValidationError(
                    {"template": gettext("The template is chosen at creation.")}
                )
            attrs.pop("template", None)
        elif template is not None:
            if not template.active:
                raise serializers.ValidationError({"template": gettext("This project template is inactive.")})
            for name, value in template.project_defaults().items():
                if name not in self.initial_data:
                    attrs[name] = value
        if self.instance:
            if "code" in attrs and attrs["code"].strip().upper() != self.instance.code:
                raise serializers.ValidationError({"code": gettext("The project code is unchangeable.")})
            if "unit" in attrs and attrs["unit"] != self.instance.unit:
                raise serializers.ValidationError(
                    {"unit": gettext("The project's leading unit is immutable.")}
                )
        return attrs


class ProjectListSerializer(ProjectSerializer):
    """List rows leave out tasks, outcomes and releases; the project detail returns them."""

    def get_product_managers(self, obj) -> list[dict]:
        if not self._detail(obj):
            return []

        request = self.context["request"]
        cache = self.context.setdefault("_project_owners", {})
        if not cache:
            owner_ids = {}
            for row in self.parent.instance:
                visible = {
                    name: set(self._visible_ids(row, name, request)) for name in ("products", "services")
                }
                owner_ids[row.pk] = {
                    item.owner_id
                    for name in visible
                    for item in getattr(row, name).all()
                    if str(item.pk) in visible[name]
                }
            owners = list(
                get_user_model()
                .objects.filter(pk__in=set().union(*owner_ids.values()), is_active=True)
                .order_by("first_name", "last_name", "username")
            )
            cache.update(
                {
                    pk: [
                        {"id": owner.pk, "name": owner.get_full_name() or owner.username}
                        for owner in owners
                        if owner.pk in ids
                    ]
                    for pk, ids in owner_ids.items()
                }
            )
        return cache[obj.pk]

    class Meta(ProjectSerializer.Meta):
        fields = [
            field
            for field in ProjectSerializer.Meta.fields
            if field not in {"tasks", "outcomes", "release_summary"}
        ]


class TaskBatch:
    """What TaskSerializer would query for each row, loaded once for a list page."""

    def __init__(self, user, tasks):
        from .permissions import task_queryset_for_user
        from .workspace_facts import WorkspaceFacts

        ids = [task.pk for task in tasks]
        projects = {task.project_id: task.project for task in tasks if task.project_id}
        self.detail = {pk: can_view_project_detail(user, project) for pk, project in projects.items()}
        self.grouped = set(
            Task.objects.filter(parent_id__in=ids).order_by().values_list("parent_id", flat=True)
        )
        parents = Task.objects.filter(pk__in={task.parent_id for task in tasks if task.parent_id})
        self.visible_parents = set(task_queryset_for_user(user, parents).values_list("pk", flat=True))
        self.facts = WorkspaceFacts(projects.values(), task_ids=ids) if projects else None
        self.logged_hours = dict(
            TaskTimeEntry.objects.filter(task_id__in=ids)
            .values("task_id")
            .annotate(total=Sum("hours"))
            .values_list("task_id", "total")
        )
        for task in tasks:
            if task.project_id:
                # One project instance (with its calendar) and the loaded dependencies per row.
                task.project = projects[task.project_id]
                task._schedule_dependencies = self.facts.incoming[task.pk]


class TaskSerializer(serializers.ModelSerializer):
    preview_token = serializers.CharField(required=False, write_only=True)
    template = serializers.PrimaryKeyRelatedField(
        # Any template, so a task's own (since deactivated) can be sent back; creation takes active ones.
        queryset=TaskTemplate.objects.all(),
        required=False,
        allow_null=True,
        help_text="Task template, chosen at creation: its custom fields join the project's.",
    )
    schedule_warnings = serializers.ReadOnlyField()

    transitions = serializers.SerializerMethodField()
    warnings = serializers.SerializerMethodField()

    def get_transitions(self, obj) -> list[dict]:
        from .task_workflow import transition_options

        request = self.context.get("request")
        if not request:
            return []
        batch = self.context.get("task_batch")
        if batch is not None:
            # ponytail: a list skips tasks outside projects (~40 ms each to try every move); one task's GET has them.
            return (
                transition_options(request.user, obj, batch.grouped, facts=batch.facts)
                if obj.project_id
                else []
            )
        return transition_options(request.user, obj)

    def get_warnings(self, obj) -> list[str]:
        return getattr(obj, "transition_warnings", [])

    version = serializers.DateTimeField(source="updated_at", read_only=True)

    def to_representation(self, instance):
        data = super().to_representation(instance)
        request = self.context.get("request")
        batch = self.context.get("task_batch")
        if (
            request
            and instance.project_id
            and (instance.pk in batch.grouped if batch else instance.children.exists())
            and (
                batch.detail[instance.project_id]
                if batch
                else can_view_project_detail(request.user, instance.project)
            )
        ):
            from .project_queries import workspace_data

            row = next(
                (
                    row
                    for row in workspace_data(instance.project, request.user)["tasks"]
                    if row["id"] == str(instance.pk)
                ),
                None,
            )
            if row is not None:
                data.update(
                    start_date=row["start"],
                    due_date=row["end"],
                    status=row["status"],
                    status_label=row["status_label"],
                )
        if (
            request
            and instance.parent_id
            and not (
                instance.parent_id in batch.visible_parents
                if batch
                else can_view_task(request.user, instance.parent)
            )
        ):
            data["parent"] = None
        return data

    def get_fields(self):
        fields = super().get_fields()
        if isinstance(self.parent, serializers.ListSerializer):
            return fields
        request = self.context.get("request")
        if request and request.user.is_authenticated:
            from django.db.models import Q

            from .permissions import project_queryset_for_user, task_queryset_for_user

            user = request.user
            projects = project_queryset_for_user(user)
            record = self.instance if isinstance(self.instance, Task) else None
            if record and record.project_id:
                projects = Project.objects.filter(Q(pk__in=projects.values("pk")) | Q(pk=record.project_id))
            fields["project"].queryset = projects
            fields["parent"].queryset = task_queryset_for_user(user)
        return fields

    status_label = serializers.CharField(source="get_status_display", read_only=True)
    priority_label = serializers.CharField(source="get_priority_display", read_only=True)
    occurrence_date = serializers.DateField(
        source="routine_occurrence.nominal_date", read_only=True, default=None
    )
    routine_occurrence = serializers.PrimaryKeyRelatedField(read_only=True, allow_null=True, default=None)
    origin_label = serializers.CharField(source="get_origin_display", read_only=True)
    kind_label = serializers.CharField(source="get_kind_display", read_only=True)
    requirement = serializers.SerializerMethodField()
    overdue = serializers.BooleanField(source="is_overdue", read_only=True)
    logged_hours = serializers.SerializerMethodField()
    checklist = TaskChecklistItemSerializer(many=True, read_only=True)
    followers = TaskFollowerSerializer(many=True, read_only=True)
    comments = TaskCommentSerializer(many=True, read_only=True)
    attachments = TaskAttachmentSerializer(many=True, read_only=True)

    class Meta:
        model = Task
        fields = [
            "transitions",
            "warnings",
            "id",
            "project",
            "unit",
            "title",
            "description",
            "priority",
            "priority_label",
            "status",
            "status_label",
            "kind",
            "version",
            "structure_type",
            "parent",
            "position",
            "board_position",
            "acceptance_criteria",
            "kind_label",
            "origin",
            "origin_label",
            "routine_occurrence",
            "occurrence_date",
            "domain",
            "start_date",
            "due_date",
            "scheduling_mode",
            "working_duration",
            "earliest_start",
            "deadline",
            "estimated_hours",
            "percent_complete",
            "custom_values",
            "template",
            "preview_token",
            "schedule_warnings",
            "overdue",
            "assignee",
            "required_role",
            "required_capability",
            "requirement",
            "status_note",
            "claimed_at",
            "closed_at",
            "source_type",
            "source_object_id",
            "source_url",
            "source_managed",
            "logged_hours",
            "checklist",
            "followers",
            "comments",
            "attachments",
            "created_by",
            "updated_by",
            "created_at",
            "updated_at",
        ]
        read_only_fields = [
            "board_position",
            "id",
            "status",
            "origin",
            "domain",
            "status_note",
            "claimed_at",
            "closed_at",
            "source_type",
            "source_object_id",
            "source_url",
            "source_managed",
            "created_by",
            "updated_by",
            "created_at",
            "updated_at",
        ]

    @extend_schema_field(serializers.DecimalField(max_digits=16, decimal_places=2))
    def get_logged_hours(self, obj) -> str:
        batch = self.context.get("task_batch")
        if batch is not None:
            total = batch.logged_hours.get(obj.pk) or Decimal("0.00")
        elif hasattr(obj, "_logged_hours"):
            total = obj._logged_hours or Decimal("0.00")
        else:
            total = obj.time_entries.aggregate(total=Sum("hours"))["total"] or Decimal("0.00")
        return serializers.DecimalField(max_digits=16, decimal_places=2).to_representation(total)

    @extend_schema_field(TaskRequirementSerializer(allow_null=True))
    def get_requirement(self, obj) -> dict | None:
        if obj.required_role_id:
            return {"type": "ROLE", "code": obj.required_role_id, "label": obj.required_role.name}
        if obj.required_capability_id:
            return {
                "type": "CAPABILITY",
                "code": obj.required_capability_id,
                "label": obj.required_capability.name,
            }
        return None

    def validate(self, attrs):
        role = attrs.get("required_role", getattr(self.instance, "required_role", None))
        capability = attrs.get("required_capability", getattr(self.instance, "required_capability", None))
        assignee = attrs.get("assignee", getattr(self.instance, "assignee", None))
        if role and capability:
            raise serializers.ValidationError(gettext("Select role or permission, never both."))
        project = attrs.get("project", getattr(self.instance, "project", None))
        if not assignee and not (role or capability) and not (project and project.is_agile):
            raise serializers.ValidationError(gettext("Enter a person responsible or a required role."))
        if self.instance:
            if attrs.get("template", self.instance.template) != self.instance.template:
                raise serializers.ValidationError(
                    {"template": gettext("The task template is chosen when the task is created.")}
                )
            attrs.pop("template", None)
            # Custom values belong to whoever carries the task out, even when its origin controls the rest; the
            # origin may leave some fields to the project (a process step's dates, update_task checks who).
            unmanaged = {"custom_values", "preview_token"} | source_editable_fields(self.instance)
            if self.instance.source_managed and set(attrs) - unmanaged:
                raise serializers.ValidationError(
                    gettext("Fields controlled by origin cannot be changed by PATCH.")
                )
            controlled = {"assignee", "required_role", "required_capability"} & set(attrs)
            if controlled:
                raise serializers.ValidationError(
                    gettext("Use the claim, assign and return-to-pool actions.")
                )
        elif (template := attrs.get("template")) and not template.active:
            raise serializers.ValidationError({"template": gettext("This task template is inactive.")})
        return attrs


class TaskTemplateFieldSerializer(serializers.ModelSerializer):
    class Meta:
        model = TaskFieldDefinition
        fields = ["id", "key", "label", "field_type", "options", "required", "active"]
        # Validated by the model (key format, immutability, collisions) when the template is saved.
        extra_kwargs = {"id": {"read_only": False, "required": False}}


class TaskTemplateSerializer(serializers.ModelSerializer):
    custom_fields = TaskTemplateFieldSerializer(
        source="task_fields",
        many=True,
        required=False,
        help_text="Field definitions; listed ones are created or updated by id, others are kept.",
    )

    class Meta:
        model = TaskTemplate
        fields = [
            "id",
            "name",
            "description",
            "active",
            "task_description",
            "acceptance_criteria",
            "kind",
            "priority",
            "estimated_hours",
            "checklist",
            "custom_fields",
            "created_at",
            "updated_at",
        ]
        read_only_fields = ["created_at", "updated_at"]


class ProjectTemplateItemSerializer(serializers.ModelSerializer):
    parent = serializers.CharField(
        required=False, allow_blank=True, default="", help_text="Parent item code."
    )
    predecessors = serializers.CharField(
        required=False,
        allow_blank=True,
        default="",
        help_text='Predecessor codes, e.g. "1.1, 1.2 SS+2" (type FS, SS, FF or SF; lag in working days).',
    )

    class Meta:
        model = ProjectTemplateItem
        fields = [
            "code",
            "title",
            "structure_type",
            "parent",
            "working_duration",
            "predecessors",
            "description",
            "acceptance_criteria",
            "estimated_hours",
            "task_template",
            "required_role",
            "required_capability",
        ]


class ProjectTemplateStakeholderSerializer(serializers.ModelSerializer):
    class Meta:
        model = ProjectTemplateStakeholder
        fields = ["name", "role", "expectations"]


class ProjectTemplateRiskSerializer(serializers.ModelSerializer):
    class Meta:
        model = ProjectTemplateRisk
        fields = ["title", "probability", "impact", "assessment", "response"]


class ProjectTemplateCostSerializer(serializers.ModelSerializer):
    delivery = serializers.CharField(help_text="Code of a delivery or work package item.")

    class Meta:
        model = ProjectTemplateCost
        fields = ["delivery", "description", "estimated"]


class ProjectTemplateSerializer(serializers.ModelSerializer):
    ROWS = {
        "items": ProjectTemplateItemSerializer,
        "stakeholders": ProjectTemplateStakeholderSerializer,
        "risks": ProjectTemplateRiskSerializer,
        "costs": ProjectTemplateCostSerializer,
    }
    items = ProjectTemplateItemSerializer(
        many=True, required=False, help_text="WBS rows in order; a list sent replaces the current one."
    )
    stakeholders = ProjectTemplateStakeholderSerializer(many=True, required=False)
    risks = ProjectTemplateRiskSerializer(many=True, required=False)
    costs = ProjectTemplateCostSerializer(many=True, required=False)
    source_project = serializers.PrimaryKeyRelatedField(
        queryset=Project.objects.none(),
        required=False,
        write_only=True,
        help_text="On creation: mirror this project's plan, charter, stakeholders, risks and costs "
        "into a new inactive template instead of sending rows.",
    )

    class Meta:
        model = ProjectTemplate
        fields = [
            "id",
            "name",
            "description",
            "active",
            "project_description",
            "approach",
            "priority",
            "scrum_enabled",
            "default_scheduling_mode",
            "justification",
            "scope",
            "sponsor",
            "success_criteria",
            "items",
            "stakeholders",
            "risks",
            "costs",
            "source_project",
            "created_at",
            "updated_at",
        ]
        read_only_fields = ["created_at", "updated_at"]
        extra_kwargs = {"name": {"required": False}}

    def get_fields(self):
        from .permissions import project_queryset_for_user

        fields = super().get_fields()
        request = self.context.get("request")
        if request and request.user.is_authenticated:
            fields["source_project"].queryset = project_queryset_for_user(request.user)
        return fields

    def to_representation(self, instance):
        from .project_templates import rows_of

        data = super().to_representation(instance)
        for name, rows in rows_of(instance).items():
            data[name] = self.ROWS[name](rows, many=True).data
        return data


class TaskPoolPolicySerializer(serializers.ModelSerializer):
    requirement = serializers.SerializerMethodField()

    class Meta:
        model = TaskPoolPolicy
        fields = [
            "id",
            "unit",
            "required_role",
            "required_capability",
            "requirement",
            "self_claim_enabled",
            "configured_by",
            "created_at",
            "updated_at",
        ]
        read_only_fields = ["id", "configured_by", "created_at", "updated_at"]

    @extend_schema_field(TaskRequirementSerializer())
    def get_requirement(self, obj) -> dict:
        if obj.required_role_id:
            return {"type": "ROLE", "code": obj.required_role_id, "label": obj.required_role.name}
        return {
            "type": "CAPABILITY",
            "code": obj.required_capability_id,
            "label": obj.required_capability.name,
        }

    def validate(self, attrs):
        role = attrs.get("required_role", getattr(self.instance, "required_role", None))
        capability = attrs.get("required_capability", getattr(self.instance, "required_capability", None))
        if bool(role) == bool(capability):
            raise serializers.ValidationError(gettext("Select exactly a role or permission."))
        if self.instance:
            immutable = {"unit", "required_role", "required_capability"} & set(attrs)
            if immutable:
                raise serializers.ValidationError(
                    gettext("Scope and policy requirement are immutable; create another policy.")
                )
        return attrs


class ReasonInputSerializer(serializers.Serializer):
    justification = serializers.CharField(required=False, allow_blank=True)


class AssignmentInputSerializer(serializers.Serializer):
    assignee = serializers.PrimaryKeyRelatedField(queryset=get_user_model().objects.filter(is_active=True))
    reason = serializers.CharField(required=False, allow_blank=True, max_length=500)


class CommentInputSerializer(serializers.Serializer):
    body = serializers.CharField()


class ChecklistInputSerializer(serializers.Serializer):
    title = serializers.CharField(max_length=240)


class ChecklistMoveInputSerializer(serializers.Serializer):
    direction = serializers.ChoiceField(choices=["up", "down"])


class ChecklistNotApplicableInputSerializer(serializers.Serializer):
    not_applicable = serializers.BooleanField(default=True)
    reason = serializers.CharField(required=False, allow_blank=True)


class FollowInputSerializer(serializers.Serializer):
    enabled = serializers.BooleanField(default=True)


class CancelProjectInputSerializer(ReasonInputSerializer):
    cancel_open_tasks = serializers.BooleanField(required=False, default=False)


class TaskTimeEntrySerializer(serializers.ModelSerializer):
    user_detail = UserSummarySerializer(source="user", read_only=True)

    class Meta:
        model = TaskTimeEntry
        fields = ["id", "task", "user", "user_detail", "spent_on", "hours", "note", "created_at"]
        read_only_fields = fields


class TaskTimeEntryInputSerializer(serializers.Serializer):
    spent_on = serializers.DateField()
    hours = serializers.DecimalField(
        max_digits=5,
        decimal_places=2,
        min_value=Decimal("0.25"),
        max_value=Decimal("24"),
    )
    note = serializers.CharField(max_length=240, required=False, allow_blank=True, default="")
