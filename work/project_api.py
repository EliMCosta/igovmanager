from django.core.exceptions import ValidationError as DjangoValidationError
from django.db.models import Case, IntegerField, OuterRef, Prefetch, Q, Subquery, Value, When
from django.http import Http404
from django.shortcuts import get_object_or_404
from django.utils.translation import gettext, gettext_lazy
from drf_spectacular.utils import extend_schema
from rest_framework import serializers, status
from rest_framework.decorators import action
from rest_framework.exceptions import APIException, PermissionDenied, ValidationError
from rest_framework.response import Response

from .gantt_serializers import GanttEditorSerializer, GanttResultSerializer, GanttSimulationSerializer
from .gantt_services import apply_gantt, editor_data, simulate_gantt
from .models import ProjectChange, Task, TaskDependency
from .permissions import (
    can_view_project_changes,
    can_view_task,
    can_view_tasks,
    is_project_manager,
    task_queryset_for_user,
)
from .project_queries import outcomes, workspace_data
from .project_serializers import (
    RECORD_SERIALIZERS,
    ApplyScheduleSerializer,
    BaselineInputSerializer,
    DecisionSerializer,
    DependencySerializer,
    JustificationSerializer,
    MoveCardSerializer,
    ProjectOutcomeSerializer,
    ProjectProcessCancelSerializer,
    ProjectProcessResponsibilitySerializer,
    ProjectProcessSerializer,
    ProjectProcessStartSerializer,
    ScheduleBaselineSerializer,
    SchedulePreviewResponseSerializer,
    SimulationResultSerializer,
    SimulationSerializer,
    WorkspaceSerializer,
)
from .project_services import (
    RESOURCE_FIELDS,
    ProjectConflict,
    apply_schedule,
    create_baseline,
    decide_change,
    move_card,
    remove_resource,
    require_detail,
    require_manager,
    resource_queryset,
    save_dependency,
    save_resource,
    simulate_schedule,
    visible_baselines,
)


class Conflict(APIException):
    status_code = 409
    default_detail = gettext_lazy("Registration changed; update the page.")


class EarnedValueSerializer(serializers.Serializer):
    status_date = serializers.DateField()
    baseline = serializers.UUIDField(allow_null=True)
    budget = serializers.DecimalField(max_digits=24, decimal_places=2)
    planned_value = serializers.DecimalField(max_digits=24, decimal_places=2)
    earned_value = serializers.DecimalField(max_digits=24, decimal_places=2)
    actual_cost = serializers.DecimalField(max_digits=24, decimal_places=2)
    schedule_variance = serializers.DecimalField(max_digits=24, decimal_places=2)
    cost_variance = serializers.DecimalField(max_digits=24, decimal_places=2)
    spi = serializers.DecimalField(max_digits=10, decimal_places=2, allow_null=True)
    cpi = serializers.DecimalField(max_digits=10, decimal_places=2, allow_null=True)
    estimate_at_completion = serializers.DecimalField(max_digits=24, decimal_places=2, allow_null=True)
    variance_at_completion = serializers.DecimalField(max_digits=24, decimal_places=2, allow_null=True)


def run(function, **kwargs):
    try:
        return function(**kwargs)
    except ProjectConflict as exc:
        raise Conflict(exc.messages) from exc
    except DjangoValidationError as exc:
        from .scheduling import SchedulePreviewRequired

        if isinstance(exc, SchedulePreviewRequired):
            error = APIException()
            error.status_code = 409
            error.detail = exc.preview
            raise error from exc
        raise ValidationError(exc.message_dict if hasattr(exc, "message_dict") else exc.messages) from exc


class ProjectWorkspaceMixin:
    def _view_project(self, view):
        from .project_configuration import require_project_view

        project = self.get_object()
        require_project_view(project, view)
        return project

    @extend_schema(responses=GanttEditorSerializer)
    @action(detail=True, pagination_class=None, methods=["get"], url_path="gantt/data")
    def gantt_data(self, request, pk=None):
        return Response(editor_data(actor=request.user, project=self._view_project("gantt")))

    @extend_schema(request=GanttSimulationSerializer, responses=GanttResultSerializer)
    @action(detail=True, pagination_class=None, methods=["post"], url_path="gantt/simulate")
    def gantt_simulate(self, request, pk=None):
        project = self._view_project("gantt")
        payload = GanttSimulationSerializer(data=request.data)
        payload.is_valid(raise_exception=True)
        return Response(run(simulate_gantt, actor=request.user, project=project, **payload.validated_data))

    @extend_schema(request=ApplyScheduleSerializer, responses=GanttResultSerializer)
    @action(detail=True, pagination_class=None, methods=["post"], url_path="gantt/apply")
    def gantt_apply(self, request, pk=None):
        project = self._view_project("gantt")
        payload = ApplyScheduleSerializer(data=request.data)
        payload.is_valid(raise_exception=True)
        return Response(run(apply_gantt, actor=request.user, project=project, **payload.validated_data))

    @extend_schema(responses=WorkspaceSerializer)
    @action(detail=True, pagination_class=None, methods=["get"], url_path="work")
    def workspace(self, request, pk=None):
        return Response(workspace_data(self.get_object(), request.user))

    @extend_schema(responses=ProjectOutcomeSerializer)
    @action(detail=True, pagination_class=None, methods=["get"], url_path="results")
    def outcomes(self, request, pk=None):
        return Response(outcomes(self.get_object(), request.user))

    @extend_schema(responses={200: EarnedValueSerializer, 204: None})
    @action(detail=True, pagination_class=None, methods=["get"], url_path="earned-value")
    def earned_value(self, request, pk=None):
        from .evm import earned_value

        project = self.get_object()
        result = earned_value(project, request.user, workspace_data(project, request.user)["tasks"])
        if result is None:
            return Response(status=204)
        return Response(
            EarnedValueSerializer({**result, "baseline": result["baseline"] and result["baseline"].pk}).data
        )

    @extend_schema(request=MoveCardSerializer, responses=WorkspaceSerializer)
    @action(detail=True, pagination_class=None, methods=["post"], url_path="kanban/move")
    def move(self, request, pk=None):
        project = self._view_project("kanban")
        payload = MoveCardSerializer(data=request.data, context={"request": request, "project": project})
        payload.is_valid(raise_exception=True)
        if payload.validated_data["task"].project_id != project.pk:
            raise PermissionDenied(gettext("This task belongs to another project."))
        task = run(move_card, actor=request.user, **payload.validated_data)
        return Response(
            {**workspace_data(project, request.user), "warnings": getattr(task, "transition_warnings", [])}
        )

    @extend_schema(request=SimulationSerializer, responses=SimulationResultSerializer)
    @action(detail=True, pagination_class=None, methods=["post"], url_path="schedule/simulate")
    def simulate(self, request, pk=None):
        payload = SimulationSerializer(data=request.data)
        payload.is_valid(raise_exception=True)
        return Response(
            run(simulate_schedule, actor=request.user, project=self.get_object(), **payload.validated_data)
        )

    @extend_schema(request=ApplyScheduleSerializer, responses=SimulationResultSerializer)
    @action(detail=True, pagination_class=None, methods=["post"], url_path="schedule/apply")
    def apply(self, request, pk=None):
        payload = ApplyScheduleSerializer(data=request.data)
        payload.is_valid(raise_exception=True)
        return Response(
            run(apply_schedule, actor=request.user, project=self.get_object(), **payload.validated_data)
        )

    @extend_schema(request=BaselineInputSerializer, responses=ScheduleBaselineSerializer(many=True))
    @action(detail=True, pagination_class=None, methods=["get", "post"], url_path="baselines")
    def baselines(self, request, pk=None):
        project = self.get_object()
        require_detail(request.user, project)
        # Snapshots retain historical access-sensitive titles, so only expose to viewers of every task.
        if not can_view_tasks(request.user, project.tasks.all()):
            raise PermissionDenied(gettext("The baseline contains restricted tasks."))
        if request.method == "POST":
            payload = BaselineInputSerializer(data=request.data)
            payload.is_valid(raise_exception=True)
            run(create_baseline, actor=request.user, project=project, **payload.validated_data)
        visible = visible_baselines(request.user, project.schedule_baselines.all())
        return Response(ScheduleBaselineSerializer(visible, many=True).data)

    @extend_schema(
        request=DependencySerializer,
        responses={200: DependencySerializer(many=True), 409: SchedulePreviewResponseSerializer},
    )
    @action(detail=True, pagination_class=None, methods=["get", "post"], url_path="dependencies")
    def dependencies(self, request, pk=None):
        project = self.get_object()
        require_detail(request.user, project)
        if request.method == "POST":
            payload = DependencySerializer(
                data=request.data, context={"request": request, "project": project}
            )
            payload.is_valid(raise_exception=True)
            if payload.validated_data["successor"].project_id != project.pk:
                raise ValidationError(gettext("The successor must belong to the project."))
            run(save_dependency, actor=request.user, **payload.validated_data)
        dependencies = list(
            TaskDependency.objects.filter(successor__project=project)
            .select_related("predecessor", "successor__project")
            .prefetch_related(
                "predecessor__activities", "successor__activities", "successor__project__calendar_exceptions"
            )
        )
        endpoint_ids = {pk for d in dependencies for pk in (d.predecessor_id, d.successor_id)}
        visible = set(
            task_queryset_for_user(request.user, Task.objects.filter(pk__in=endpoint_ids)).values_list(
                "pk", flat=True
            )
        )
        records = [d for d in dependencies if d.predecessor_id in visible and d.successor_id in visible]
        return Response(DependencySerializer(records, many=True).data)

    @extend_schema(
        methods=["PATCH"],
        request=DependencySerializer,
        responses={200: DependencySerializer, 409: SchedulePreviewResponseSerializer},
    )
    @extend_schema(
        methods=["DELETE"],
        request=JustificationSerializer,
        responses={204: None, 409: SchedulePreviewResponseSerializer},
    )
    @action(
        detail=True,
        pagination_class=None,
        methods=["patch", "delete"],
        url_path=r"dependencies/(?P<dependency_pk>[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})",
    )
    def dependency_edit(self, request, pk=None, dependency_pk=None):
        project = self.get_object()
        require_detail(request.user, project)
        require_manager(request.user, project)
        instance = get_object_or_404(
            TaskDependency.objects.select_related("predecessor", "successor"),
            pk=dependency_pk,
            successor__project=project,
        )
        if not (
            can_view_task(request.user, instance.predecessor)
            and can_view_task(request.user, instance.successor)
        ):
            raise Http404
        remove = request.method == "DELETE"
        # Removal only carries its justification; the endpoints are always the stored ones.
        payload = (
            JustificationSerializer(data=request.data)
            if remove
            else DependencySerializer(
                instance, data=request.data, partial=True, context={"request": request, "project": project}
            )
        )
        payload.is_valid(raise_exception=True)
        values = {
            "predecessor": instance.predecessor,
            "successor": instance.successor,
            "lag": instance.lag,
            "dependency_type": instance.dependency_type,
            **payload.validated_data,
        }
        if values["successor"].project_id != instance.successor.project_id:
            raise ValidationError(gettext("The successor must remain in this project."))
        obj = run(
            save_dependency,
            actor=request.user,
            instance=instance,
            remove=remove,
            **values,
        )
        return Response(DependencySerializer(obj).data) if not remove else Response(status=204)

    @extend_schema(request=DecisionSerializer, responses=RECORD_SERIALIZERS["changes"])
    @action(
        detail=True,
        pagination_class=None,
        methods=["post"],
        url_path=r"changes/(?P<change_pk>[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})/decide",
    )
    def decide(self, request, pk=None, change_pk=None):
        project = self.get_object()
        changes = ProjectChange.objects.filter(project=project).filter(
            Q(cost__isnull=True)
            | Q(cost__delivery__isnull=True)
            | Q(cost__delivery__in=task_queryset_for_user(request.user))
        )
        change = get_object_or_404(changes, pk=change_pk)
        payload = DecisionSerializer(data=request.data)
        payload.is_valid(raise_exception=True)
        obj = run(decide_change, actor=request.user, change=change, **payload.validated_data)
        return Response(
            RECORD_SERIALIZERS["changes"](obj, context={"request": request, "project": project}).data
        )

    # Processes in projects ----------------------------------------------------------------------

    def _process_instances(self, project):
        """The project's instances as its Processes tab lists them: running first, then the latest."""
        from governance.bpm_models import ProcessBaselineAdoption
        from governance.bpms_models import OPEN_STATES, ProcessIncident, ProcessInstance, listed

        in_force = ProcessBaselineAdoption.objects.filter(process=OuterRef("process")).order_by(
            "-created_at", "pk"
        )
        return (
            listed(ProcessInstance.objects.filter(project=project))
            .select_related("project")
            .defer(None)  # the rows readable to the caller show their variables: no query per row
            .defer("deployment__revision__xml")
            .annotate(
                in_force_version=Subquery(in_force.values("revision__semver")[:1]),
                ended=Case(
                    When(state__in=OPEN_STATES, then=Value(0)),
                    default=Value(1),
                    output_field=IntegerField(),
                ),
            )
            .prefetch_related(
                Prefetch(
                    "incidents",
                    queryset=ProcessIncident.objects.filter(state=ProcessIncident.State.OPEN),
                    to_attr="open_incident_rows",
                )
            )
            .order_by("ended", "-started_at", "pk")
        )

    def _process_instance(self, request, instance_pk):
        project = self.get_object()
        require_detail(request.user, project)
        return get_object_or_404(self._process_instances(project), pk=instance_pk)

    def _process_response(self, request, instance, code=status.HTTP_200_OK):
        instance = self._process_instances(instance.project).get(pk=instance.pk)
        return Response(ProjectProcessSerializer(instance, context={"request": request}).data, status=code)

    @extend_schema(
        methods=["GET"],
        operation_id="api_v1_portfolio_projects_processes_list",
        responses=ProjectProcessSerializer(many=True),
    )
    @extend_schema(
        methods=["POST"],
        request=ProjectProcessStartSerializer,
        responses={200: ProjectProcessSerializer, 201: ProjectProcessSerializer},
        description="Starts a process in the project; a start_key already used returns its instance with 200.",
    )
    @action(detail=True, pagination_class=None, methods=["get", "post"], url_path="processes")
    def processes(self, request, pk=None):
        project = self.get_object()
        require_detail(request.user, project)
        if request.method == "GET":
            rows = self._process_instances(project)
            return Response(ProjectProcessSerializer(rows, many=True, context={"request": request}).data)
        from governance.services import bpms_engine

        if not is_project_manager(request.user, project):  # 403 before any 400
            raise PermissionDenied(gettext("Only the project manager can start processes in this project."))
        payload = ProjectProcessStartSerializer(
            data=request.data, context={"request": request, "project": project}
        )
        payload.is_valid(raise_exception=True)
        data = payload.validated_data
        # ponytail: two simultaneous first sends both answer 201 with the same instance; the service keeps one.
        repeated = (
            bool(data["start_key"]) and data["process"].instances.filter(start_key=data["start_key"]).exists()
        )
        instance = run(
            bpms_engine.start_in_project,
            actor=request.user,
            process=data["process"],
            project=project,
            business_key=data["reference"],
            parent=data["delivery"],
            responsibilities=data["responsibilities"],
            variables=data["variables"],
            start_key=data["start_key"],
        )
        return self._process_response(
            request, instance, status.HTTP_200_OK if repeated else status.HTTP_201_CREATED
        )

    @extend_schema(request=ProjectProcessCancelSerializer, responses=ProjectProcessSerializer)
    @action(
        detail=True,
        pagination_class=None,
        methods=["post"],
        url_path=r"processes/(?P<instance_pk>[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})/cancel",
    )
    def process_cancel(self, request, pk=None, instance_pk=None):
        from governance.services import bpms_engine

        instance = self._process_instance(request, instance_pk)
        if not bpms_engine.operates_context(request.user, instance):  # 403 before any 400
            bpms_engine.require_operator_or_manager(request.user, instance)
        payload = ProjectProcessCancelSerializer(data=request.data)
        payload.is_valid(raise_exception=True)
        run(
            bpms_engine.cancel, actor=request.user, instance=instance, reason=payload.validated_data["reason"]
        )
        return self._process_response(request, instance)

    @extend_schema(request=ProjectProcessResponsibilitySerializer, responses=ProjectProcessSerializer)
    @action(
        detail=True,
        pagination_class=None,
        methods=["post"],
        url_path=r"processes/(?P<instance_pk>[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})/responsibilities",
    )
    def process_responsibility(self, request, pk=None, instance_pk=None):
        from governance.services import bpms_engine

        instance = self._process_instance(request, instance_pk)
        bpms_engine.require_operator_or_manager(request.user, instance)  # 403 before any 400
        payload = ProjectProcessResponsibilitySerializer(data=request.data)
        payload.is_valid(raise_exception=True)
        run(
            bpms_engine.change_responsibility, actor=request.user, instance=instance, **payload.validated_data
        )
        return self._process_response(request, instance)


def record_endpoint(kind, *, detail=False):
    """Register the concrete project records with their own OpenAPI input/output types."""
    serializer_class = RECORD_SERIALIZERS[kind]

    def endpoint(self, request, pk=None, record_pk=None):
        project = self.get_object()
        if kind == "changes" and request.method == "GET":
            if not can_view_project_changes(request.user, project):
                raise PermissionDenied
        else:
            require_detail(request.user, project)
        queryset = resource_queryset(kind, project)
        if kind == "costs":
            # Same visibility as the HTML record list: costs of restricted deliveries stay hidden.
            queryset = queryset.filter(
                Q(delivery__isnull=True) | Q(delivery__in=task_queryset_for_user(request.user))
            ).select_related("delivery")
        elif kind == "risks":
            queryset = queryset.select_related("project__manager", "institutional_risk")
        elif kind == "changes":
            queryset = queryset.filter(
                Q(cost__isnull=True)
                | Q(cost__delivery__isnull=True)
                | Q(cost__delivery__in=task_queryset_for_user(request.user))
            ).select_related("cost")
        instance = get_object_or_404(queryset, pk=record_pk) if detail else None
        if request.method == "DELETE":
            payload = JustificationSerializer(data=request.data)
            payload.is_valid(raise_exception=True)
            run(
                remove_resource,
                actor=request.user,
                project=project,
                kind=kind,
                instance=instance,
                **payload.validated_data,
            )
            return Response(status=204)
        context = {"request": request, "project": project}
        if request.method != "GET":
            payload = serializer_class(instance, data=request.data, partial=detail, context=context)
            payload.is_valid(raise_exception=True)
            values = dict(payload.validated_data)
            reason = values.get("justification", "")
            preview_token = values.get("preview_token")
            values = {k: v for k, v in values.items() if k in RESOURCE_FIELDS[kind]}
            instance = run(
                save_resource,
                actor=request.user,
                project=project,
                kind=kind,
                values=values,
                instance=instance,
                justification=reason,
                preview_token=preview_token,
            )
            return Response(serializer_class(instance, context=context).data, status=200 if detail else 201)
        return Response(serializer_class(list(queryset), many=True, context=context).data)

    name = kind.replace("-", "_") + ("_edit" if detail else "_records")
    endpoint.__name__ = name
    path = kind + (
        r"/(?P<record_pk>[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})"
        if detail
        else ""
    )
    if detail:
        endpoint = extend_schema(
            methods=["PATCH"],
            request=serializer_class,
            responses={200: serializer_class, 409: SchedulePreviewResponseSerializer},
        )(endpoint)
        endpoint = extend_schema(
            methods=["DELETE"],
            request=JustificationSerializer,
            responses={204: None, 409: SchedulePreviewResponseSerializer},
        )(endpoint)
    else:
        endpoint = extend_schema(methods=["GET"], responses=serializer_class(many=True))(endpoint)
        endpoint = extend_schema(
            methods=["POST"],
            request=serializer_class,
            responses={201: serializer_class, 409: SchedulePreviewResponseSerializer},
        )(endpoint)
    return action(
        detail=True,
        pagination_class=None,
        methods=(["patch", "delete"] if kind == "calendar" else ["patch"]) if detail else ["get", "post"],
        url_path=path,
    )(endpoint)


for kind in RECORD_SERIALIZERS:
    for detail in (False, True):
        if detail and kind == "changes":
            continue
        endpoint = record_endpoint(kind, detail=detail)
        setattr(ProjectWorkspaceMixin, endpoint.__name__, endpoint)
