from django.utils.translation import gettext
from rest_framework import serializers

from .models import SchedulingMode, TaskDependency
from .project_serializers import WorkspaceSerializer


class GanttOperationSerializer(serializers.Serializer):
    type = serializers.ChoiceField(
        choices=[
            "create",
            "update",
            "dates",
            "assign",
            "transition",
            "dependency",
            "remove_dependency",
            "scheduling",
            "calendar",
            "remove_calendar",
            "recalculate",
        ]
    )
    ref = serializers.CharField(max_length=80)
    scheduling_mode = serializers.ChoiceField(choices=SchedulingMode.choices, required=False)
    working_duration = serializers.IntegerField(min_value=0, max_value=36500, required=False, allow_null=True)
    earliest_start = serializers.DateField(required=False, allow_null=True)
    deadline = serializers.DateField(required=False, allow_null=True)
    date = serializers.DateField(required=False)
    working = serializers.BooleanField(required=False)
    label = serializers.CharField(required=False, max_length=160)
    title = serializers.CharField(max_length=240, required=False)
    start = serializers.DateField(required=False)
    end = serializers.DateField(required=False)
    assignee = serializers.IntegerField(required=False, allow_null=True)
    required_role = serializers.CharField(required=False, allow_null=True, max_length=32)
    required_capability = serializers.CharField(required=False, allow_null=True, max_length=80)
    parent = serializers.UUIDField(required=False, allow_null=True)
    structure_type = serializers.ChoiceField(choices=["ACTIVITY", "MILESTONE"], required=False)
    acceptance_criteria = serializers.CharField(required=False, allow_blank=True)
    custom_values = serializers.DictField(child=serializers.JSONField(), required=False)
    template = serializers.UUIDField(required=False, allow_null=True)
    from .models import TaskStatus

    target_status = serializers.ChoiceField(choices=TaskStatus.choices, required=False)
    action = serializers.ChoiceField(
        choices=["start", "wait", "block", "done", "cancel", "reopen"], required=False
    )
    justification = serializers.CharField(required=False, allow_blank=True, max_length=4000)
    predecessor = serializers.CharField(required=False, max_length=80)
    successor = serializers.CharField(required=False, max_length=80)
    dependency_type = serializers.ChoiceField(choices=TaskDependency.Type.choices, required=False)
    lag = serializers.IntegerField(required=False, min_value=-3650, max_value=3650)

    def validate(self, attrs):
        fields = {
            "create": (
                {"title", "start", "end", "structure_type"},
                {
                    "assignee",
                    "required_role",
                    "required_capability",
                    "parent",
                    "acceptance_criteria",
                    "custom_values",
                    "template",
                    "scheduling_mode",
                    "working_duration",
                    "earliest_start",
                    "deadline",
                },
            ),
            "scheduling": (set(), {"scheduling_mode", "working_duration", "earliest_start", "deadline"}),
            "calendar": ({"date", "working", "label"}, {"justification"}),
            "remove_calendar": ({"justification"}, set()),
            "recalculate": (set(), set()),
            "update": ({"title"}, {"custom_values"}),
            "dates": ({"start", "end"}, set()),
            "assign": ({"assignee"}, {"justification"}),
            "transition": (set(), {"action", "target_status", "justification"}),
            "dependency": ({"predecessor", "successor", "lag"}, {"justification", "dependency_type"}),
            "remove_dependency": ({"justification"}, set()),
        }
        required, optional = fields[attrs["type"]]
        supplied = set(attrs)
        if required - set(attrs) or supplied - required - optional - {"type", "ref"}:
            raise serializers.ValidationError(gettext("Fields incompatible with the operation."))
        if attrs["type"] == "transition":
            from .project_serializers import TaskTransitionSerializer

            payload = TaskTransitionSerializer(
                data={key: attrs[key] for key in ("action", "target_status", "justification") if key in attrs}
            )
            payload.is_valid(raise_exception=True)
        return attrs

    def to_representation(self, instance):
        return {key: value for key, value in super().to_representation(instance).items() if key in instance}

    def to_internal_value(self, data):
        if isinstance(data, dict) and set(data) - set(self.fields):
            raise serializers.ValidationError(gettext("Unknown field in operation."))
        return super().to_internal_value(data)


class GanttSimulationSerializer(serializers.Serializer):
    version = serializers.CharField(max_length=64)
    operations = GanttOperationSerializer(many=True, allow_empty=False, max_length=200)


class GanttEditorSerializer(WorkspaceSerializer):
    default_scheduling_mode = serializers.CharField()
    version = serializers.CharField()
    can_edit = serializers.BooleanField()
    can_create = serializers.BooleanField()
    new_task_capabilities = serializers.DictField()
    dependency_graph = serializers.ListField(child=serializers.DictField())
    reason = serializers.CharField(allow_blank=True)
    actor = serializers.IntegerField()
    start = serializers.DateField()
    end = serializers.DateField()
    today = serializers.DateField()
    users = serializers.ListField(child=serializers.DictField())
    users_by_unit = serializers.DictField(child=serializers.ListField(child=serializers.DictField()))
    assignment_groups = serializers.ListField(child=serializers.ListField(child=serializers.DictField()))
    roles = serializers.ListField(child=serializers.DictField())
    capabilities = serializers.ListField(child=serializers.DictField())
    custom_fields = serializers.ListField(child=serializers.DictField())
    task_templates = serializers.ListField(child=serializers.DictField())


class GanttResultSerializer(serializers.Serializer):
    transitions = serializers.DictField(
        child=serializers.ListField(child=serializers.DictField()), required=False
    )
    warnings = serializers.ListField(child=serializers.CharField(), required=False)
    changes = serializers.ListField(child=serializers.DictField())
    conflicts = serializers.ListField(child=serializers.CharField())
    token = serializers.CharField(allow_null=True)
    version = serializers.CharField()
    ids = serializers.DictField(child=serializers.CharField(), required=False)
    workspace = GanttEditorSerializer(required=False)
