from rest_framework import serializers

from .models import Task, TaskDependency
from .project_services import RESOURCE_FIELDS, RESOURCE_MODELS


def visible_tasks(serializer, **filters):
    """Tasks the requester may reference, so hidden and foreign tasks both read as "does not exist"."""
    from .permissions import task_queryset_for_user

    return task_queryset_for_user(serializer.context["request"].user, Task.objects.filter(**filters))


class ProjectRecordSerializer(serializers.ModelSerializer):
    preview_token = serializers.CharField(required=False, write_only=True)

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

    justification = serializers.CharField(required=False, allow_blank=True)


RECORD_SERIALIZERS = {}
for resource, model in RESOURCE_MODELS.items():
    extras = {
        "risks": ["owner", "exposure"],
        "changes": ["state", "decision_note", "decided_by", "decided_at"],
    }.get(resource, [])
    fields = ["id", *RESOURCE_FIELDS[resource], *extras, "created_at", "updated_at", "preview_token"]
    # The charter already has a persisted justification field.
    if "justification" not in fields:
        fields.append("justification")
    RECORD_SERIALIZERS[resource] = type(
        f"{model.__name__}Serializer",
        (ProjectRecordSerializer,),
        {
            **(
                {
                    "owner": serializers.IntegerField(source="owner_id", read_only=True),
                    "exposure": serializers.IntegerField(read_only=True),
                }
                if resource == "risks"
                else {}
            ),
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
        from django.core.exceptions import ValidationError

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
        from django.core.exceptions import ValidationError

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
