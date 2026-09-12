from django.utils.translation import gettext
from rest_framework import serializers

from .models import TaskDependency
from .project_serializers import WorkspaceSerializer


class GanttOperationSerializer(serializers.Serializer):
    type = serializers.ChoiceField(
        choices=["create", "update", "dates", "assign", "transition", "dependency", "remove_dependency"]
    )
    ref = serializers.CharField(max_length=80)
    title = serializers.CharField(max_length=240, required=False)
    start = serializers.DateField(required=False)
    end = serializers.DateField(required=False)
    assignee = serializers.IntegerField(required=False, allow_null=True)
    required_role = serializers.CharField(required=False, allow_null=True, max_length=32)
    required_capability = serializers.CharField(required=False, allow_null=True, max_length=80)
    parent = serializers.UUIDField(required=False, allow_null=True)
    structure_type = serializers.ChoiceField(choices=["ACTIVITY", "MILESTONE"], required=False)
    acceptance_criteria = serializers.CharField(required=False, allow_blank=True)
    action = serializers.ChoiceField(
        choices=["start", "wait", "block", "done", "cancel", "reopen"], required=False
    )
    justification = serializers.CharField(required=False, allow_blank=True, max_length=4000)
    predecessor = serializers.CharField(required=False, max_length=80)
    successor = serializers.CharField(required=False, max_length=80)
    dependency_type = serializers.ChoiceField(choices=TaskDependency.Type.choices, required=False)
    lag = serializers.IntegerField(required=False, min_value=0, max_value=3650)

    def validate(self, attrs):
        fields = {
            "create": (
                {"title", "start", "end", "structure_type"},
                {"assignee", "required_role", "required_capability", "parent", "acceptance_criteria"},
            ),
            "update": ({"title"}, set()),
            "dates": ({"start", "end"}, set()),
            "assign": ({"assignee"}, {"justification"}),
            "transition": ({"action"}, {"justification"}),
            "dependency": ({"predecessor", "successor", "lag"}, {"justification", "dependency_type"}),
            "remove_dependency": ({"justification"}, set()),
        }
        required, optional = fields[attrs["type"]]
        supplied = set(attrs)
        if required - set(attrs) or supplied - required - optional - {"type", "ref"}:
            raise serializers.ValidationError(gettext("Fields incompatible with the operation."))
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
    version = serializers.CharField()
    can_edit = serializers.BooleanField()
    can_create = serializers.BooleanField()
    new_task_capabilities = serializers.DictField()
    dependency_graph = serializers.ListField(child=serializers.DictField())
    reason = serializers.CharField(allow_blank=True)
    actor = serializers.IntegerField()
    start = serializers.DateField()
    end = serializers.DateField()
    users = serializers.ListField(child=serializers.DictField())
    roles = serializers.ListField(child=serializers.DictField())
    capabilities = serializers.ListField(child=serializers.DictField())


class GanttResultSerializer(serializers.Serializer):
    changes = serializers.ListField(child=serializers.DictField())
    conflicts = serializers.ListField(child=serializers.CharField())
    token = serializers.CharField(allow_null=True)
    version = serializers.CharField()
    ids = serializers.DictField(child=serializers.CharField(), required=False)
    workspace = GanttEditorSerializer(required=False)
