from rest_framework import serializers


class ExecutionProjectSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    code = serializers.CharField()
    title = serializers.CharField()
    status = serializers.CharField()
    progress_percent = serializers.IntegerField(allow_null=True)


class ExecutionTaskSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    title = serializers.CharField()
    status = serializers.CharField()
    due_date = serializers.DateField(allow_null=True)
    origin = serializers.CharField()
    kind = serializers.CharField()


class OccurrenceCountsSerializer(serializers.Serializer):
    expected = serializers.IntegerField()
    generated = serializers.IntegerField()
    completed = serializers.IntegerField()
    cancelled = serializers.IntegerField()
    overdue = serializers.IntegerField()


class ExecutionRoutineSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    title = serializers.CharField()
    state = serializers.CharField()
    occurrences = OccurrenceCountsSerializer()


class ExecutionEffortSerializer(serializers.Serializer):
    task_count = serializers.IntegerField()
    logged_hours = serializers.DecimalField(max_digits=16, decimal_places=2)


class ActionExecutionSerializer(serializers.Serializer):
    effort = ExecutionEffortSerializer()
    projects = ExecutionProjectSerializer(many=True)
    tasks = ExecutionTaskSerializer(many=True)
    routines = ExecutionRoutineSerializer(many=True)


class RoutineDateSerializer(serializers.Serializer):
    date = serializers.DateField()
    due_date = serializers.DateField()


class RoutinePreviewSerializer(serializers.Serializer):
    pending = serializers.IntegerField()
    pending_dates = serializers.ListField(child=serializers.DateField())
    next_dates = RoutineDateSerializer(many=True)
