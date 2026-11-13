"""Read APIs of the Tasks pages that had none: each answers whoever reads its page, with the page's filters."""

from __future__ import annotations

from drf_spectacular.utils import OpenApiParameter, extend_schema, extend_schema_view
from rest_framework import serializers, viewsets

from core.forms import picker_label

from . import flows
from .flow_models import FlowRunState, ScheduleStatus
from .flow_views import filter_flow_runs
from .views import assignee_options


class FlowRunSerializer(serializers.Serializer):
    """A row of the Flows page: the record, the process it runs, its unit, dates and schedule."""

    id = serializers.UUIDField(source="pk")
    record = serializers.CharField(source="subject_label")
    record_id = serializers.CharField(source="subject_id")
    record_url = serializers.CharField(source="url")
    flow_type = serializers.CharField(source="flow_type_code")
    flow_type_label = serializers.SerializerMethodField()
    template = serializers.CharField(source="label")
    unit = serializers.SerializerMethodField()
    target_date = serializers.DateField(allow_null=True)
    projected_end = serializers.DateField(allow_null=True)
    state = serializers.ChoiceField(FlowRunState.choices)
    state_label = serializers.CharField(source="get_state_display")
    schedule_status = serializers.ChoiceField(ScheduleStatus.choices)
    schedule_label = serializers.CharField(source="get_schedule_status_display")
    safety_margin_days = serializers.IntegerField()

    def get_flow_type_label(self, run) -> str:
        return str(run.flow.label) if run.flow else run.flow_type_code

    def get_unit(self, run) -> str:
        return str(run.unit) if run.unit else ""


def overdue_start_rows(user) -> list[dict]:
    """The page's "Flows that should already have started" panel."""
    return [
        {
            "flow_type": row["flow_type"].code,
            "flow_type_label": str(row["flow_type"].label),
            "record": str(row["subject"]),
            "record_id": str(row["subject"].pk),
            "record_url": row["url"],
            "latest_start": row["deadline"],
            "target_date": row["target"],
        }
        for row in flows.overdue_starts(user, limit=20)
    ]


@extend_schema_view(
    list=extend_schema(
        description="The record flow runs the Flows page lists to this person, in its order, with "
        "`overdue_starts`, the flows that should already have started.",
        parameters=[
            OpenApiParameter("flow_type", str, description="Flow type code, e.g. contract-renewal"),
            OpenApiParameter(
                "state",
                str,
                enum=[*FlowRunState.values, ""],
                description="RUNNING (the default), COMPLETED or CANCELLED; empty for every state",
            ),
            OpenApiParameter("schedule", str, enum=ScheduleStatus.values),
        ],
    )
)
class FlowRunViewSet(viewsets.GenericViewSet):
    serializer_class = FlowRunSerializer

    def list(self, request, *args, **kwargs):
        instances, _selected = filter_flow_runs(request.user, request.query_params)
        page = self.paginate_queryset(instances)
        response = self.get_paginated_response(self.get_serializer(flows.views(page), many=True).data)
        response.data["overdue_starts"] = overdue_start_rows(request.user)
        return response


class AssigneeSerializer(serializers.Serializer):
    id = serializers.IntegerField(source="pk", read_only=True)
    username = serializers.CharField()
    name = serializers.CharField(source="get_full_name")
    label = serializers.SerializerMethodField(help_text="How the assignee picker names the person.")

    def get_label(self, user) -> str:
        return picker_label(user)


@extend_schema_view(
    list=extend_schema(
        description="The people this person may assign a new task for these choices, as the task form offers "
        "them; refused to who may not create tasks.",
        parameters=[
            OpenApiParameter("unit", str, description="Organization unit id; blank uses the project's unit"),
            OpenApiParameter("required_role", str, description="Access role id the assignee must hold"),
            OpenApiParameter("required_capability", str, description="Capability id the assignee must hold"),
            OpenApiParameter("project", str, description="Project id: only its team is offered"),
        ],
    )
)
class TaskAssigneeViewSet(viewsets.GenericViewSet):
    serializer_class = AssigneeSerializer
    filter_backends = []  # the options follow the task's unit, not the analysis scope

    def list(self, request, *args, **kwargs):
        page = self.paginate_queryset(assignee_options(request.user, request.query_params))
        return self.get_paginated_response(self.get_serializer(page, many=True).data)
