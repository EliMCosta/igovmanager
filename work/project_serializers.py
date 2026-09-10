from rest_framework import serializers

from .models import Task, TaskDependency
from .project_services import RESOURCE_FIELDS, RESOURCE_MODELS


class ProjectRecordSerializer(serializers.ModelSerializer):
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
        "riscos": ["owner"],
        "ciclos": ["state", "final_assessment"],
        "objetivos": ["original"],
        "mudancas": ["state", "decision_note", "decided_by", "decided_at"],
    }.get(resource, [])
    fields = ["id", *RESOURCE_FIELDS[resource], *extras, "created_at", "updated_at"]
    # The charter already has a persisted justification field.
    if "justification" not in fields:
        fields.append("justification")
    RECORD_SERIALIZERS[resource] = type(
        f"{model.__name__}Serializer",
        (ProjectRecordSerializer,),
        {
            **(
                {"owner": serializers.IntegerField(source="project.manager_id", read_only=True)}
                if resource == "riscos"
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
    justification = serializers.CharField(write_only=True, required=False, allow_blank=True)

    class Meta:
        model = TaskDependency
        fields = [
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


class MoveCardSerializer(serializers.Serializer):
    task = serializers.PrimaryKeyRelatedField(queryset=Task.objects.all())
    version = serializers.CharField()
    action = serializers.ChoiceField(
        choices=["", "start", "wait", "block", "done", "cancel", "reopen"], required=False, default=""
    )
    justification = serializers.CharField(required=False, allow_blank=True, default="")
    before = serializers.UUIDField(required=False, allow_null=True)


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
    changes = SimulationChangeSerializer(many=True)
    conflicts = serializers.ListField(child=serializers.CharField())
    project_dates = serializers.DictField(child=DatesSerializer())
    token = serializers.CharField()


class BaselineInputSerializer(serializers.Serializer):
    title = serializers.CharField(max_length=160)
    justification = serializers.CharField()


class JustificationSerializer(serializers.Serializer):
    justification = serializers.CharField()


class ProjectOutcomeSerializer(serializers.Serializer):
    execution = serializers.IntegerField()
    okr_progress = serializers.FloatField(allow_null=True)
    measurement_coverage = serializers.IntegerField()
    dependency_conflict = serializers.BooleanField()


class CycleActionSerializer(serializers.Serializer):
    action = serializers.ChoiceField(choices=["activate", "close"])
    justification = serializers.CharField(required=False, allow_blank=True, default="")


class CarrySerializer(serializers.Serializer):
    from .models import OKRCycle

    target_cycle = serializers.PrimaryKeyRelatedField(queryset=OKRCycle.objects.all())


class DecisionSerializer(serializers.Serializer):
    approve = serializers.BooleanField()
    justification = serializers.CharField()


class WorkspaceSerializer(serializers.Serializer):
    """Read model for the three synchronized project views."""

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
