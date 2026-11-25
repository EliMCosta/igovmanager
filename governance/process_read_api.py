"""Read APIs of the Processes pages that had none: each answers whoever reads its page, with the page's filters."""

from __future__ import annotations

from django.core.exceptions import PermissionDenied
from django.utils.translation import gettext_lazy as _
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, extend_schema, extend_schema_view
from rest_framework import decorators, serializers, viewsets
from rest_framework.permissions import BasePermission, IsAuthenticated
from rest_framework.response import Response

from governance import process_reference as reference
from governance.bpms_models import ProcessConnector
from governance.execution_models import (
    ExecutionCoverage,
    ExecutionState,
    OperationalMeasure,
    ProcessExecution,
)
from governance.management_views.process_execution import (
    HEALTH,
    can_read_monitoring,
    execution_detail_data,
    execution_list_data,
    overview_data,
    process_data,
    with_current_activity,
)
from governance.management_views.process_instances import can_manage_connectors, filter_connectors
from governance.process_catalog import platform_process_groups
from governance.process_reference_views import (
    can_read_reference,
    catalog_groups,
    catalog_reader,
    detail_context,
)

# As the monitoring page labels how each workflow is observed.
OBSERVED_AS = {
    "INSTRUMENTED": _("Executions"),
    "VOLUME": _("Counted by volume"),
    "PARTIAL": _("Partially covered"),
    "PENDING": _("Pending"),
}


PERIOD_PARAMETERS = [
    OpenApiParameter("start", OpenApiTypes.DATE, description="Start of the period (default: 90 days ago)"),
    OpenApiParameter("end", OpenApiTypes.DATE, description="End of the period (default: today)"),
]
ENGINE_PARAMETERS = [
    OpenApiParameter("project", str, description="Executable processes: runs of this project"),
    OpenApiParameter("context", str, description="Executable processes: runs for this kind of record"),
]
SCOPE_PARAMETERS = [
    OpenApiParameter("scope_unit", str, description="Optional organizational analysis: all or a unit id"),
    OpenApiParameter("scope_mode", str, enum=["own", "subtree"]),
]


class MonitoringRead(BasePermission):
    """The monitoring page's rule: catalog readers, or readers of an instrumented workflow's records."""

    def has_permission(self, request, view):
        return bool(request.user and request.user.is_authenticated and can_read_monitoring(request.user))


class ConnectorRead(BasePermission):
    """The connector pages' rule: process managers with institution-wide reach."""

    def has_permission(self, request, view):
        return bool(request.user and request.user.is_authenticated and can_manage_connectors(request.user))


@extend_schema_view(
    list=extend_schema(
        operation_id="api_v1_portfolio_processes_monitoring_list",
        description="Every iGovManager workflow (and executable process) the monitoring page shows this person: how "
        "it is observed and, where they may see it, its health and figures for the period.",
        parameters=[
            OpenApiParameter(
                "start", OpenApiTypes.DATE, description="Start of the period (default: 90 days ago)"
            ),
            OpenApiParameter("end", OpenApiTypes.DATE, description="End of the period (default: today)"),
            OpenApiParameter("category", str, description="Category key, e.g. direction or executable"),
            OpenApiParameter("health", str, enum=list(HEALTH)),
            OpenApiParameter("mine", str, enum=["1"], description="1: only processes this person owns"),
            # The page's figures follow the analysis scope (services.process_execution.panel).
            OpenApiParameter(
                "scope_unit", str, description="Optional organizational analysis: all or a unit id"
            ),
            OpenApiParameter("scope_mode", str, enum=["own", "subtree"]),
        ],
        responses=OpenApiTypes.OBJECT,
    )
)
class ProcessMonitoringViewSet(viewsets.GenericViewSet):
    permission_classes = [MonitoringRead]
    lookup_field = "key"
    lookup_value_regex = r"[-a-zA-Z0-9_:]+"  # catalog keys, and itprocess:<id> for executable processes

    def list(self, request, *args, **kwargs):
        data = overview_data(request)
        rows = [
            {
                "key": row["entry"]["key"],
                "code": row["entry"]["code"],
                "name": row["entry"]["name"],
                "category": group["category"]["key"],
                "category_name": group["category"]["name"],
                "observed_as": row["status"],
                "observed_as_label": OBSERVED_AS[row["status"]],
                "note": row["note"],
                "owners": row["owners"],
                "mine": row["mine"],
                "health": row["health"],
                "health_label": HEALTH.get(row["health"], ""),
                "figures": row["figures"],
                **({"process_id": row["process_id"]} if "process_id" in row else {}),
            }
            for group in data["groups"]
            for row in group["rows"]
        ]
        return Response(
            {
                "start": data["start"],
                "end": data["end"],
                "maintained_at": data["maintained_at"],
                "stale": data["stale"],
                "attention": data["attention"],
                "observed_as_counts": data["matrix_counts"],
                "categories": data["categories"],
                "count": len(rows),
                "results": rows,
            }
        )

    @extend_schema(
        description="A monitored workflow's page: for executions, the headline figures and measures of the "
        "period, the stays and queues per activity, the monthly series, the institutional indicators, the "
        "targets and the definition in force; for a workflow counted by volume, its operations per task and "
        "month. No diagram.",
        parameters=[*PERIOD_PARAMETERS, *ENGINE_PARAMETERS, *SCOPE_PARAMETERS],
        responses=OpenApiTypes.OBJECT,
    )
    def retrieve(self, request, key=None, **kwargs):
        _found, data = process_data(request, key)
        head = {
            "key": key,
            "code": data["entry"]["code"],
            "name": data["entry"]["name"],
            "counted_by_volume": data["counted_by_volume"],
            "start": data["start"],
            "end": data["end"],
            "maintained_at": data["maintained_at"],
            "stale": data["stale"],
        }
        if data["counted_by_volume"]:
            return Response({**head, "volume": data["volume"], "tasks": data["tasks"]})
        summary, improvement, definition = data["summary"], data["improvement"], data["definition"]
        return Response(
            {
                **head,
                "unobserved": data["unobserved"],
                "summary": {
                    **{name: value for name, value in summary.items() if name != "measures"},
                    "measures": [_measure(row) for row in summary["measures"].values()],
                },
                "engine_scope": _engine_scope(data["engine_scope"]),
                "stays": data["stays"],
                "waiting": [
                    {"activity": row["activity"], "name": row["name"], "queue": row["queue"]}
                    for row in data["waiting"]
                ],
                "series": data["series"],
                "cycle_target": data["cycle_chart"]["target"],
                "institutional": [_indicator_row(row) for row in data["institutional"]],
                "targets": data["target_fields"],
                "can_set_targets": data["can_set_targets"],
                "rework_definition": data["rework_definition"],
                "improvement": improvement
                and {
                    "processes": [
                        {"id": process.pk, "code": process.code, "name": process.name}
                        for process in improvement["processes"]
                    ],
                    "measures": [
                        {"measure": value, "label": label} for value, label in improvement["measures"]
                    ],
                    "selected": improvement["selected"],
                },
                "definition": definition
                and {
                    "name": definition.name,
                    "catalog_version": definition.catalog_version,
                    "mapping_version": definition.mapping_version,
                },
            }
        )

    @extend_schema(
        description="A workflow's executions as its executions page lists them, newest activity first, each "
        "with the activity it is in now; `measure` with `start`/`end` lists the population of that measure.",
        parameters=[
            OpenApiParameter("q", str, description="Record"),
            OpenApiParameter("state", str, enum=ExecutionState.values),
            OpenApiParameter("activity", str, description="Running executions waiting in this activity"),
            OpenApiParameter("coverage", str, enum=ExecutionCoverage.values),
            OpenApiParameter("attention", str, enum=["rework", "divergent", "overdue"]),
            OpenApiParameter("measure", str, enum=OperationalMeasure.values),
            *PERIOD_PARAMETERS,
            *ENGINE_PARAMETERS,
            OpenApiParameter("page", int),
            *SCOPE_PARAMETERS,
        ],
        responses=OpenApiTypes.OBJECT,
    )
    @decorators.action(detail=True, methods=["get"])
    def executions(self, request, key=None):
        data = execution_list_data(request, key)
        page = self.paginate_queryset(data["executions"])
        response = self.get_paginated_response(
            ExecutionSerializer(
                with_current_activity(page, data["names"], mask_code=data["mask_code"]), many=True
            ).data
        )
        response.data.update(
            {
                "filters": data["filters"],
                "activities": [{"activity": value, "name": name} for value, name in data["waiting"].items()],
                "engine_scope": _engine_scope(data["engine_scope"]),
                "drill": data["drill"] and _measure(data["drill"]),
            }
        )
        return response


def _measure(row) -> dict:
    """A computed measure as the page shows it, without the ids it counts."""
    return {name: value for name, value in row.items() if name != "population"}


def _engine_scope(scope) -> dict | None:
    if scope is None:
        return None
    return {
        "projects": [{"id": value, "label": label} for value, label in scope["projects"]],
        "contexts": [{"code": value, "label": label} for value, label in scope["contexts"]],
        "selected": scope["values"],
        "schedule": [{"label": label, "count": count} for label, count in scope["schedule_rows"]],
        "paused": scope["paused"],
        "open_incidents": scope["incidents"],
    }


def _indicator_row(row) -> dict:
    indicator, source = row["indicator"], row["source"]
    return {
        "indicator": {
            "id": indicator.pk,
            "code": indicator.code,
            "name": indicator.name,
            "process": indicator.process.code,
            "direction": indicator.get_direction_display(),
            "target_value": indicator.target_value,
            "unit_of_measure": indicator.unit_of_measure.display_label if indicator.unit_of_measure else "",
        },
        "measure": source.measure if source else "",
        "measure_label": source.get_measure_display() if source else "",
        "other_workflow": row["other_workflow"],
        "approved": [
            {"period_end": measurement.period_end, "actual_value": measurement.actual_value}
            for measurement in row["approved"]
        ],
        "recomputed": row["check"] and {"value": row["check"]["value"], "differs": row["check"]["differs"]},
        "can_measure": row["can_measure"],
        "can_link": row["can_link"],
    }


def _person(user) -> str:
    return (user.get_full_name() or user.get_username()) if user else ""


class ExecutionSerializer(serializers.ModelSerializer):
    """A row of a workflow's executions page."""

    record = serializers.CharField(source="subject_label")
    unit = serializers.SerializerMethodField()
    state_label = serializers.CharField(source="get_state_display")
    current_activity = serializers.SerializerMethodField()

    class Meta:
        model = ProcessExecution
        fields = [
            "id",
            "record",
            "unit",
            "state",
            "state_label",
            "coverage",
            "started_at",
            "ended_at",
            "last_event_at",
            "rework_count",
            "current_activity",
        ]

    def get_unit(self, execution) -> str:
        return str(execution.unit) if execution.unit_id else ""

    def get_current_activity(self, execution) -> str:
        return getattr(execution, "current", "")


@extend_schema_view(
    retrieve=extend_schema(
        description="An execution as its page shows it: its record, dates, path, returns, divergence, its stays "
        "per activity and its events with their evidence and corrections.",
        responses=OpenApiTypes.OBJECT,
    )
)
class ProcessExecutionViewSet(viewsets.GenericViewSet):
    """Only the execution page: executions are listed under their workflow's monitoring."""

    permission_classes = [MonitoringRead]
    lookup_value_regex = r"[0-9a-fA-F-]{36}"

    def retrieve(self, request, pk=None, **kwargs):
        data = execution_detail_data(request, pk)
        execution = data["execution"]
        return Response(
            {
                **ExecutionSerializer(execution).data,
                "process_key": execution.process_key,
                "process_name": data["entry"]["name"],
                "subject_type": execution.subject_type,
                "subject_id": execution.subject_id,
                "source_url": data["source_url"],
                "outcome": execution.outcome,
                "path": execution.path,
                "cycle_days": execution.cycle_days,
                "withdrawal_count": execution.withdrawal_count,
                "divergence": execution.divergence_display,
                "needs_rebuild": execution.needs_rebuild,
                "predecessor": execution.predecessor_id,
                "definition": {
                    "catalog_version": execution.definition.catalog_version,
                    "mapping_version": execution.definition.mapping_version,
                },
                "definition_changed": data["definition_changed"],
                "can_correct": data["can_correct"],
                "can_read_audit": data["can_read_audit"],
                "occurrences": [
                    {
                        "activity": occurrence.activity,
                        "name": occurrence.name,
                        "attempt": occurrence.attempt,
                        "entered_at": occurrence.entered_at,
                        "exited_at": occurrence.exited_at,
                        "stay_days": occurrence.stay_days,
                        "responsible": _person(occurrence.responsible),
                    }
                    for occurrence in data["occurrences"]
                ],
                "events": [
                    {
                        "id": event.pk,
                        "label": event.label,
                        "occurred_at": event.occurred_at,
                        "recorded_at": event.recorded_at,
                        "late": event.late,
                        "original_occurred_at": event.original_occurred_at,
                        # The page shows a correction's reason only, never the other attributes.
                        "reason": event.attributes.get("reason", "") if event.original_occurred_at else "",
                        "decided_on": event.decided_on,
                        "superseded": event.superseded,
                        "corrects": event.corrects_id,
                        "source": event.source,
                        "ingestion": event.get_ingestion_display(),
                        "actor": _person(event.actor),
                        "responsible": _person(event.responsible),
                        "audit_event": event.audit_event_id,
                        "audit_entry_hash": event.audit_event.entry_hash[:16] if event.audit_event_id else "",
                        "definition": f"{event.definition.catalog_version}/{event.definition.mapping_version}",
                    }
                    for event in data["events"]
                ],
            }
        )


class ProcessConnectorSerializer(serializers.ModelSerializer):
    """What the connector pages show; the secret is never returned."""

    unit_name = serializers.CharField(source="unit.name", read_only=True)

    class Meta:
        model = ProcessConnector
        fields = [
            "id",
            "code",
            "name",
            "unit",
            "unit_name",
            "base_url",
            "enabled",
            "created_at",
            "updated_at",
        ]


@extend_schema_view(
    list=extend_schema(
        parameters=[
            OpenApiParameter("q", str, description="Code or name"),
            OpenApiParameter("status", str, enum=["enabled", "disabled"]),
        ]
    )
)
class ProcessConnectorViewSet(viewsets.ReadOnlyModelViewSet):
    permission_classes = [ConnectorRead]
    serializer_class = ProcessConnectorSerializer
    filter_backends = []  # the connector pages list every connector, whatever the analysis scope

    def get_queryset(self):
        if self.action == "list":
            return filter_connectors(self.request.query_params)[0]
        return ProcessConnector.objects.select_related("unit")


def _ref(row) -> dict:
    return {"key": row["key"], "code": row["code"], "name": row["name"], "level": row["level"]}


@extend_schema_view(
    list=extend_schema(
        operation_id="api_v1_portfolio_processes_reference_list",
        description="The iGovManager workflows (platform processes) this person may consult, with their group and "
        "category. Readers of the process catalog get its platform section, which has no category filter.",
        parameters=[
            OpenApiParameter("q", str, description="Search workflows"),
            OpenApiParameter("category", str, description="Category key"),
        ],
        responses=OpenApiTypes.OBJECT,
    ),
    retrieve=extend_schema(
        description="An iGovManager workflow's documentation as its page shows it: purpose, inputs and outputs, "
        "activities and tasks, rules, decisions, measures, related processes, the screens where the work is "
        "done, and the organizational processes it supports.",
        responses=OpenApiTypes.OBJECT,
    ),
)
class ProcessReferenceViewSet(viewsets.GenericViewSet):
    lookup_field = "key"
    lookup_value_regex = r"[-a-zA-Z0-9_]+"

    def list(self, request, *args, **kwargs):
        if not can_read_reference(request.user):
            raise PermissionDenied
        if catalog_reader(request.user):  # the page sends them to the platform section of the process list
            groups = platform_process_groups({"q": request.query_params.get("q", "")}, lifecycle="", focus="")
        else:
            groups = catalog_groups(request.user, request.query_params)[0]
        rows = [
            {
                **_ref(process),
                "description": process["description"],
                "group": _ref(group["group"]),
                "category": _ref(group["category"]),
            }
            for group in groups
            for process in group["processes"]
        ]
        return Response({"version": reference.catalog()["version"], "count": len(rows), "results": rows})

    @extend_schema(responses={200: OpenApiTypes.STR})
    @decorators.action(
        detail=True, methods=["get"], url_path=r"diagram", permission_classes=[IsAuthenticated]
    )
    def diagram(self, request, key=None):
        """The page's own download: its checks and its file."""
        from governance.process_reference_views import diagram_response

        return diagram_response(request.user, key)

    def retrieve(self, request, key=None, **kwargs):
        legacy_key = None
        if legacy := reference.catalog().get("legacy_references", {}).get(key):
            # The page redirects a former composite task to the activity that documents it now.
            key, legacy_key = legacy["activity"], key
        context = detail_context(request, key, legacy_key)
        document = {
            name: value
            for name, value in context["reference_document"].items()
            if name not in {"xml", "sources"}
        }
        return Response(
            {
                **document,
                "destinations": [
                    {name: row[name] for name in ("label", "url", "enabled", "allowed")}
                    for row in context["reference_destinations"]
                ],
                "has_diagram": bool(reference.diagram(key)),
                "legacy_reference": context["legacy_reference"],
                "ancestors": [_ref(row) for row in context["ancestors"]],
                "children": [_ref(row) for row in context["children"]],
                "linked_processes": [
                    {"id": process.pk, "code": process.code, "name": process.name, "unit": str(process.unit)}
                    for process in context["linked_processes"]
                ],
                "execution_monitoring_key": context["execution_monitoring_key"],
                "counted_by_volume": context["counted_by_volume"],
            }
        )
