from django.core.exceptions import ValidationError
from django.utils.translation import gettext_lazy
from rest_framework import serializers

from governance.bpms_models import ProcessInstance, ProcessToken
from governance.models import ITProcess

from .models import Task, TaskDependency
from .project_services import RESOURCE_FIELDS, RESOURCE_MODELS


def visible_tasks(serializer, **filters):
    """Tasks the requester may reference, so hidden and foreign tasks both read as "does not exist"."""
    from .permissions import task_queryset_for_user

    return task_queryset_for_user(serializer.context["request"].user, Task.objects.filter(**filters))


class ProjectRecordSerializer(serializers.ModelSerializer):
    preview_token = serializers.CharField(required=False, write_only=True)

    def get_fields(self):
        fields = super().get_fields()
        if isinstance(self.parent, serializers.ListSerializer):
            return fields
        request = self.context.get("request")
        if request and request.user.is_authenticated:
            from django.db.models import Q

            from core.permissions import authorized_queryset
            from governance.models import GovernanceRisk

            from .models import ProjectCost
            from .permissions import task_queryset_for_user

            user = request.user
            project = self.context.get("project")
            visible_deliveries = task_queryset_for_user(user)
            if "delivery" in fields:
                filters = {"structure_type": "PACKAGE"}
                if project is not None:
                    filters["project"] = project
                fields["delivery"].queryset = visible_tasks(self, **filters)
            if "cost" in fields:
                costs = (
                    ProjectCost.objects.filter(project=project)
                    if project is not None
                    else ProjectCost.objects.all()
                )
                fields["cost"].queryset = costs.filter(
                    Q(delivery__isnull=True) | Q(delivery__in=visible_deliveries)
                )
            if "institutional_risk" in fields:
                fields["institutional_risk"].queryset = authorized_queryset(
                    GovernanceRisk.objects.all(), user
                )
        return fields

    def to_representation(self, instance):
        data = super().to_representation(instance)
        request = self.context.get("request")
        if request:
            from .project_services import can_reference

            for field in ("indicator", "institutional_risk"):
                linked = getattr(instance, field, None)
                if linked and not can_reference(request.user, linked):
                    data[field] = None
        return data


RECORD_SERIALIZERS = {}
for resource, model in RESOURCE_MODELS.items():
    extras = {
        "risks": ["owner", "exposure"],
        "changes": ["state", "decision_note", "decided_by", "decided_at"],
    }.get(resource, [])
    fields = ["id", *RESOURCE_FIELDS[resource], *extras, "created_at", "updated_at", "preview_token"]
    extra_fields = {}
    if resource == "risks":
        extra_fields.update(
            {
                "owner": serializers.IntegerField(source="owner_id", read_only=True),
                "exposure": serializers.IntegerField(read_only=True),
            }
        )
    # Charter and changes already carry a required persisted justification field; other records only
    # take an optional write-only audit note.
    if "justification" not in fields:
        fields.append("justification")
        extra_fields["justification"] = serializers.CharField(
            required=False, allow_blank=True, write_only=True
        )
    RECORD_SERIALIZERS[resource] = type(
        f"{model.__name__}Serializer",
        (ProjectRecordSerializer,),
        {
            **extra_fields,
            "Meta": type(
                "Meta",
                (),
                {
                    "model": model,
                    "fields": fields,
                    "read_only_fields": ["id", "created_at", "updated_at", *extras],
                },
            ),
        },
    )


class DependencySerializer(serializers.ModelSerializer):
    preview_token = serializers.CharField(required=False, write_only=True)

    warnings = serializers.SerializerMethodField()

    def get_warnings(self, obj) -> list[str]:
        from .project_services import validate_executed_dependency

        try:
            return validate_executed_dependency(obj) or []
        except ValidationError as exc:
            return exc.messages

    justification = serializers.CharField(write_only=True, required=False, allow_blank=True)

    def get_fields(self):
        fields = super().get_fields()
        # Only writes look tasks up; skip the permission query when just rendering.
        if hasattr(self, "initial_data") and "request" in self.context:
            # Predecessors may live in connected projects; the successor stays in this one.
            fields["predecessor"].queryset = visible_tasks(self)
            fields["successor"].queryset = visible_tasks(self, project=self.context["project"])
        return fields

    class Meta:
        model = TaskDependency
        fields = [
            "warnings",
            "preview_token",
            "id",
            "predecessor",
            "successor",
            "lag",
            "dependency_type",
            "justification",
            "created_at",
            "updated_at",
        ]
        read_only_fields = ["id", "created_at", "updated_at"]
        validators = []


class TaskTransitionSerializer(serializers.Serializer):
    from .models import TaskStatus

    target_status = serializers.ChoiceField(choices=TaskStatus.choices, required=False)
    action = serializers.ChoiceField(
        choices=["", "start", "wait", "block", "done", "cancel", "reopen"], required=False, default=""
    )
    justification = serializers.CharField(required=False, allow_blank=True, default="")

    def validate(self, attrs):
        from .task_workflow import resolve_target

        try:
            resolve_target(attrs.get("action", ""), attrs.get("target_status"))
        except ValidationError as exc:
            raise serializers.ValidationError(exc.messages) from exc
        return attrs


class MoveCardSerializer(serializers.Serializer):
    from .models import TaskStatus

    target_status = serializers.ChoiceField(choices=TaskStatus.choices, required=False)
    task = serializers.PrimaryKeyRelatedField(queryset=Task.objects.all())
    version = serializers.CharField()
    action = serializers.ChoiceField(
        choices=["", "start", "wait", "block", "done", "cancel", "reopen"], required=False, default=""
    )
    justification = serializers.CharField(required=False, allow_blank=True, default="")
    before = serializers.UUIDField(required=False, allow_null=True)

    def get_fields(self):
        fields = super().get_fields()
        # Schema generation builds the serializer without a project.
        if "request" in self.context and "project" in self.context:
            fields["task"].queryset = visible_tasks(self, project=self.context["project"])
        return fields


class DatesSerializer(serializers.Serializer):
    start = serializers.DateField()
    end = serializers.DateField()


class SimulationSerializer(serializers.Serializer):
    changes = serializers.DictField(child=DatesSerializer())
    project_dates = serializers.DictField(child=DatesSerializer(), required=False)


class ApplyScheduleSerializer(serializers.Serializer):
    token = serializers.CharField()


class SimulationChangeSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    title = serializers.CharField()
    before_start = serializers.DateField(allow_null=True)
    before_end = serializers.DateField(allow_null=True)
    start = serializers.DateField(allow_null=True)
    end = serializers.DateField(allow_null=True)


class SimulationResultSerializer(serializers.Serializer):
    warnings = serializers.ListField(child=serializers.CharField())
    changes = SimulationChangeSerializer(many=True)
    conflicts = serializers.ListField(child=serializers.CharField())
    project_dates = serializers.DictField(child=DatesSerializer())
    token = serializers.CharField()


class BaselineInputSerializer(serializers.Serializer):
    title = serializers.CharField(max_length=160)
    justification = serializers.CharField()


class JustificationSerializer(serializers.Serializer):
    preview_token = serializers.CharField(required=False, write_only=True)
    justification = serializers.CharField()


class ProjectOutcomeSerializer(serializers.Serializer):
    execution = serializers.IntegerField()
    dependency_conflict = serializers.BooleanField()


class DecisionSerializer(serializers.Serializer):
    preview_token = serializers.CharField(required=False, write_only=True)
    approve = serializers.BooleanField()
    justification = serializers.CharField()


class WorkspaceSerializer(serializers.Serializer):
    """Read model for the three synchronized project views."""

    warnings = serializers.ListField(child=serializers.CharField(), required=False)

    project = serializers.UUIDField()
    approach = serializers.CharField()
    tasks = serializers.ListField(child=serializers.DictField())
    dependencies = serializers.ListField(child=serializers.DictField())
    outcomes = ProjectOutcomeSerializer()


class ScheduleBaselineSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    title = serializers.CharField()
    justification = serializers.CharField()
    created_at = serializers.DateTimeField()
    snapshot = serializers.SerializerMethodField()

    def get_snapshot(self, instance) -> dict:
        return {
            **instance.snapshot,
            "dependencies": [
                {**dep, "dependency_type": dep.get("dependency_type", "FS")}
                for dep in instance.snapshot.get("dependencies", [])
            ],
        }


class SchedulePreviewDetailSerializer(serializers.Serializer):
    code = serializers.ChoiceField(choices=["schedule_preview_required"])
    changes = serializers.ListField(child=serializers.DictField())
    projects = serializers.ListField(child=serializers.UUIDField())
    warnings = serializers.ListField(child=serializers.CharField())
    conflicts = serializers.ListField(child=serializers.CharField())
    token = serializers.CharField(
        help_text="Resubmit the unchanged mutation with this value as preview_token."
    )


class SchedulePreviewErrorSerializer(serializers.Serializer):
    status = serializers.IntegerField()
    detail = SchedulePreviewDetailSerializer()
    request_id = serializers.CharField()


class SchedulePreviewResponseSerializer(serializers.Serializer):
    error = SchedulePreviewErrorSerializer()


class ProjectProcessSerializer(serializers.ModelSerializer):
    """A process instance of a project as its Processes tab lists it; ``variables`` only for whoever reads them."""

    process_name = serializers.CharField(source="process.name", read_only=True)
    process_code = serializers.CharField(source="process.code", read_only=True)
    reference = serializers.CharField(source="business_key", read_only=True)
    version = serializers.CharField(source="deployment.revision.semver", read_only=True)
    in_force_version = serializers.CharField(read_only=True, allow_null=True)
    delivery = serializers.UUIDField(source="project_parent_id", read_only=True, allow_null=True)
    current_elements = serializers.ListField(child=serializers.CharField(), read_only=True)
    open_tasks = serializers.SerializerMethodField()
    incidents = serializers.SerializerMethodField()
    variables = serializers.SerializerMethodField()

    class Meta:
        model = ProcessInstance
        fields = (
            "id",
            "process",
            "process_name",
            "process_code",
            "reference",
            "version",
            "in_force_version",
            "state",
            "delivery",
            "responsibilities",
            "current_elements",
            "open_tasks",
            "incidents",
            "started_at",
            "started_by",
            "ended_at",
            "variables",
        )
        read_only_fields = fields

    def get_open_tasks(self, instance) -> int:
        return sum(token.wait == ProcessToken.Wait.TASK for token in instance.live_tokens)

    def get_incidents(self, instance) -> list[str]:
        """The kinds of its open incidents; their messages are for the operators."""
        return [incident.kind for incident in instance.open_incident_rows]

    def get_variables(self, instance) -> dict | None:
        """Within one project the answer depends on the process alone, so it is asked once per process."""
        from core.audit import redact
        from governance.services.bpms_engine import can_read_data

        reads = self.context.setdefault("reads_data", {})
        if instance.process_id not in reads:
            reads[instance.process_id] = can_read_data(self.context["request"].user, instance)
        return redact(instance.variables) if reads[instance.process_id] else None


class ProjectProcessStartSerializer(serializers.Serializer):
    process = serializers.PrimaryKeyRelatedField(queryset=ITProcess.objects.all())
    reference = serializers.CharField(max_length=120, allow_blank=True)
    delivery = serializers.PrimaryKeyRelatedField(
        queryset=Task.objects.all(), required=False, allow_null=True, default=None
    )
    responsibilities = serializers.DictField(child=serializers.CharField(), required=False, default=dict)
    variables = serializers.DictField(required=False, default=dict)
    start_key = serializers.CharField(max_length=64, required=False, allow_blank=True, default="")

    def get_fields(self):
        fields = super().get_fields()
        if "request" in self.context and "project" in self.context:
            from governance.services.bpms_engine import project_processes

            project = self.context["project"]
            fields["process"].queryset = project_processes(self.context["request"].user, project)
            fields["delivery"].queryset = visible_tasks(
                self, project=project, structure_type="PACKAGE"
            ).exclude(status="CANCELLED")
        return fields


class ProjectProcessResponsibilitySerializer(serializers.Serializer):
    key = serializers.CharField()
    value = serializers.CharField()


class ProjectProcessCancelSerializer(serializers.Serializer):
    reason = serializers.CharField(
        error_messages=dict.fromkeys(
            ("required", "null", "blank"), gettext_lazy("Please state a justification.")
        )
    )
