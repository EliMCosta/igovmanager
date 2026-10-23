"""Read contracts for journey projections; mutations keep their existing serializers."""

from rest_framework import serializers


class JourneyIssueSerializer(serializers.Serializer):
    message = serializers.CharField()
    url = serializers.CharField(allow_blank=True)


class NextActionSerializer(serializers.Serializer):
    action = serializers.CharField(allow_blank=True)
    responsible = serializers.CharField(allow_blank=True)
    step = serializers.IntegerField()
    deadline = serializers.DateField(allow_null=True)
    can_act = serializers.BooleanField()
    url = serializers.CharField(allow_blank=True)
    pending = JourneyIssueSerializer(many=True)


class FindingFollowupSerializer(serializers.Serializer):
    owner = serializers.ChoiceField(choices=["assigned", "pending"])
    risks = serializers.ChoiceField(choices=["linked", "pending"])
    disposition = serializers.ChoiceField(choices=["decided", "pending"])
    actions = serializers.ChoiceField(choices=["clear", "pending"])
    verification = serializers.ChoiceField(
        choices=["verified", "not_verified", "awaiting", "controls_missing"]
    )
    verification_work = serializers.ChoiceField(choices=["idle", "in_progress"])
    response = serializers.ChoiceField(choices=["not_required", "sent", "pending"])
    pending = serializers.BooleanField()


class JourneyActionSerializer(serializers.Serializer):
    code = serializers.CharField()
    label = serializers.CharField()
    url = serializers.CharField()


class JourneyCheckSerializer(serializers.Serializer):
    key = serializers.CharField()
    label = serializers.CharField()
    ready = serializers.BooleanField()
    issue_count = serializers.IntegerField()
    guidance = serializers.CharField()


class JourneyPreparationSerializer(serializers.Serializer):
    baseline = serializers.UUIDField()
    revision = serializers.IntegerField()
    can_activate = serializers.BooleanField()
    checks = JourneyCheckSerializer(many=True)
    url = serializers.CharField()


class JourneyControlSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    code = serializers.CharField()
    reason = serializers.CharField(allow_blank=True)
    message = serializers.CharField()


class JourneyOperationSerializer(serializers.Serializer):
    baseline = serializers.UUIDField()
    revision = serializers.IntegerField()
    planning = serializers.ChoiceField(
        choices=["authorized", "missing", "pending", "incompatible", "not_required"]
    )
    eligible_count = serializers.IntegerField()
    controls = JourneyControlSerializer(many=True)
    can_assess = serializers.BooleanField()
    unscheduled_count = serializers.IntegerField()
    scheduled = serializers.BooleanField()
    campaign_count = serializers.IntegerField()
    url = serializers.CharField()
    procedures_url = serializers.CharField()


class ProgramJourneySerializer(serializers.Serializer):
    program = serializers.UUIDField()
    read_only = serializers.BooleanField()
    preparation = JourneyPreparationSerializer(allow_null=True)
    operation = JourneyOperationSerializer(allow_null=True)
    actions = JourneyActionSerializer(many=True)
    decisions = JourneyActionSerializer(many=True)
