from django.core.exceptions import ValidationError as DjangoValidationError
from django.shortcuts import get_object_or_404
from django.utils.translation import gettext, gettext_lazy
from drf_spectacular.utils import extend_schema
from rest_framework.decorators import action
from rest_framework.exceptions import APIException, PermissionDenied, ValidationError
from rest_framework.response import Response

from .gantt_serializers import GanttEditorSerializer, GanttResultSerializer, GanttSimulationSerializer
from .gantt_services import apply_gantt, editor_data, simulate_gantt
from .models import OKRCycle, OKRObjective, ProjectChange, TaskDependency
from .permissions import can_view_task
from .project_queries import outcomes, workspace_data
from .project_serializers import (
    RECORD_SERIALIZERS,
    ApplyScheduleSerializer,
    BaselineInputSerializer,
    CarrySerializer,
    CycleActionSerializer,
    DecisionSerializer,
    DependencySerializer,
    JustificationSerializer,
    MoveCardSerializer,
    ProjectOutcomeSerializer,
    ScheduleBaselineSerializer,
    SimulationResultSerializer,
    SimulationSerializer,
    WorkspaceSerializer,
)
from .project_services import (
    RESOURCE_FIELDS,
    ProjectConflict,
    apply_schedule,
    baseline_visible,
    carry_objective,
    create_baseline,
    decide_change,
    move_card,
    remove_resource,
    require_detail,
    resource_queryset,
    save_dependency,
    save_resource,
    simulate_schedule,
    transition_cycle,
)


class Conflict(APIException):
    status_code = 409
    default_detail = gettext_lazy("Registration changed; update the page.")


def run(function, **kwargs):
    try:
        return function(**kwargs)
    except ProjectConflict as exc:
        raise Conflict(exc.messages) from exc
    except DjangoValidationError as exc:
        raise ValidationError(exc.message_dict if hasattr(exc, "message_dict") else exc.messages) from exc


class ProjectWorkspaceMixin:
    @extend_schema(responses=GanttEditorSerializer)
    @action(detail=True, pagination_class=None, methods=["get"], url_path="gantt/dados")
    def gantt_data(self, request, pk=None):
        return Response(editor_data(actor=request.user, project=self.get_object()))

    @extend_schema(request=GanttSimulationSerializer, responses=GanttResultSerializer)
    @action(detail=True, pagination_class=None, methods=["post"], url_path="gantt/simular")
    def gantt_simulate(self, request, pk=None):
        payload = GanttSimulationSerializer(data=request.data)
        payload.is_valid(raise_exception=True)
        return Response(
            run(simulate_gantt, actor=request.user, project=self.get_object(), **payload.validated_data)
        )

    @extend_schema(request=ApplyScheduleSerializer, responses=GanttResultSerializer)
    @action(detail=True, pagination_class=None, methods=["post"], url_path="gantt/aplicar")
    def gantt_apply(self, request, pk=None):
        payload = ApplyScheduleSerializer(data=request.data)
        payload.is_valid(raise_exception=True)
        return Response(
            run(apply_gantt, actor=request.user, project=self.get_object(), **payload.validated_data)
        )

    @extend_schema(responses=WorkspaceSerializer)
    @action(detail=True, pagination_class=None, methods=["get"], url_path="trabalho")
    def workspace(self, request, pk=None):
        return Response(workspace_data(self.get_object(), request.user))

    @extend_schema(responses=ProjectOutcomeSerializer)
    @action(detail=True, pagination_class=None, methods=["get"], url_path="resultados")
    def outcomes(self, request, pk=None):
        return Response(outcomes(self.get_object(), request.user))

    @extend_schema(request=MoveCardSerializer, responses=WorkspaceSerializer)
    @action(detail=True, pagination_class=None, methods=["post"], url_path="kanban/mover")
    def move(self, request, pk=None):
        project = self.get_object()
        payload = MoveCardSerializer(data=request.data)
        payload.is_valid(raise_exception=True)
        if payload.validated_data["task"].project_id != project.pk:
            raise PermissionDenied(gettext("Job of another project."))
        run(move_card, actor=request.user, **payload.validated_data)
        return Response(workspace_data(project, request.user))

    @extend_schema(request=SimulationSerializer, responses=SimulationResultSerializer)
    @action(detail=True, pagination_class=None, methods=["post"], url_path="cronograma/simular")
    def simulate(self, request, pk=None):
        payload = SimulationSerializer(data=request.data)
        payload.is_valid(raise_exception=True)
        return Response(
            run(simulate_schedule, actor=request.user, project=self.get_object(), **payload.validated_data)
        )

    @extend_schema(request=ApplyScheduleSerializer, responses=SimulationResultSerializer)
    @action(detail=True, pagination_class=None, methods=["post"], url_path="cronograma/aplicar")
    def apply(self, request, pk=None):
        payload = ApplyScheduleSerializer(data=request.data)
        payload.is_valid(raise_exception=True)
        return Response(
            run(apply_schedule, actor=request.user, project=self.get_object(), **payload.validated_data)
        )

    @extend_schema(request=BaselineInputSerializer, responses=ScheduleBaselineSerializer(many=True))
    @action(detail=True, pagination_class=None, methods=["get", "post"], url_path="linhas-base")
    def baselines(self, request, pk=None):
        project = self.get_object()
        require_detail(request.user, project)
        # Snapshots retain historical access-sensitive titles, so only expose to viewers of every task.
        if any(not can_view_task(request.user, task) for task in project.tasks.all()):
            raise PermissionDenied(gettext("The baseline contains restricted tasks."))
        if request.method == "POST":
            payload = BaselineInputSerializer(data=request.data)
            payload.is_valid(raise_exception=True)
            run(create_baseline, actor=request.user, project=project, **payload.validated_data)
        visible = [
            baseline
            for baseline in project.schedule_baselines.all()
            if baseline_visible(request.user, baseline)
        ]
        return Response(ScheduleBaselineSerializer(visible, many=True).data)

    @extend_schema(request=DependencySerializer, responses=DependencySerializer(many=True))
    @action(detail=True, pagination_class=None, methods=["get", "post"], url_path="dependencias")
    def dependencies(self, request, pk=None):
        project = self.get_object()
        require_detail(request.user, project)
        if request.method == "POST":
            payload = DependencySerializer(data=request.data)
            payload.is_valid(raise_exception=True)
            if payload.validated_data["successor"].project_id != project.pk:
                raise ValidationError(gettext("The successor must belong to the project."))
            run(save_dependency, actor=request.user, **payload.validated_data)
        records = [
            d
            for d in TaskDependency.objects.filter(successor__project=project).select_related(
                "predecessor", "successor"
            )
            if can_view_task(request.user, d.predecessor) and can_view_task(request.user, d.successor)
        ]
        return Response(DependencySerializer(records, many=True).data)

    @extend_schema(methods=["PATCH"], request=DependencySerializer, responses=DependencySerializer)
    @extend_schema(methods=["DELETE"], request=JustificationSerializer, responses={204: None})
    @action(
        detail=True,
        pagination_class=None,
        methods=["patch", "delete"],
        url_path=r"dependencias/(?P<dependency_pk>[0-9a-f-]+)",
    )
    def dependency_edit(self, request, pk=None, dependency_pk=None):
        instance = get_object_or_404(TaskDependency, pk=dependency_pk, successor__project=self.get_object())
        payload = DependencySerializer(instance, data=request.data, partial=True)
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
            remove=request.method == "DELETE",
            **values,
        )
        return (
            Response(DependencySerializer(obj).data) if request.method != "DELETE" else Response(status=204)
        )

    @extend_schema(request=CycleActionSerializer, responses=RECORD_SERIALIZERS["ciclos"])
    @action(
        detail=True,
        pagination_class=None,
        methods=["post"],
        url_path=r"ciclos/(?P<cycle_pk>[0-9a-f-]+)/transicao",
    )
    def cycle_transition(self, request, pk=None, cycle_pk=None):
        cycle = get_object_or_404(OKRCycle, pk=cycle_pk, project=self.get_object())
        payload = CycleActionSerializer(data=request.data)
        payload.is_valid(raise_exception=True)
        obj = run(transition_cycle, actor=request.user, cycle=cycle, **payload.validated_data)
        return Response(RECORD_SERIALIZERS["ciclos"](obj).data)

    @extend_schema(request=CarrySerializer, responses=RECORD_SERIALIZERS["objetivos"])
    @action(
        detail=True,
        pagination_class=None,
        methods=["post"],
        url_path=r"objetivos/(?P<objective_pk>[0-9a-f-]+)/transportar",
    )
    def carry(self, request, pk=None, objective_pk=None):
        objective = get_object_or_404(OKRObjective, pk=objective_pk, cycle__project=self.get_object())
        payload = CarrySerializer(data=request.data)
        payload.is_valid(raise_exception=True)
        obj = run(carry_objective, actor=request.user, objective=objective, **payload.validated_data)
        return Response(RECORD_SERIALIZERS["objetivos"](obj).data)

    @extend_schema(request=DecisionSerializer, responses=RECORD_SERIALIZERS["mudancas"])
    @action(
        detail=True,
        pagination_class=None,
        methods=["post"],
        url_path=r"mudancas/(?P<change_pk>[0-9a-f-]+)/decidir",
    )
    def decide(self, request, pk=None, change_pk=None):
        change = get_object_or_404(ProjectChange, pk=change_pk, project=self.get_object())
        payload = DecisionSerializer(data=request.data)
        payload.is_valid(raise_exception=True)
        obj = run(decide_change, actor=request.user, change=change, **payload.validated_data)
        return Response(RECORD_SERIALIZERS["mudancas"](obj).data)


def record_endpoint(kind, *, detail=False):
    """Register the concrete project records with their own OpenAPI input/output types."""
    serializer_class = RECORD_SERIALIZERS[kind]

    def endpoint(self, request, pk=None, record_pk=None):
        project = self.get_object()
        require_detail(request.user, project)
        queryset = resource_queryset(kind, project)
        instance = get_object_or_404(queryset, pk=record_pk) if detail else None
        if request.method == "DELETE":
            reason = request.data.get("justification", "")
            if not isinstance(reason, str):
                raise ValidationError(gettext("Invalid justification."))
            run(
                remove_resource,
                actor=request.user,
                project=project,
                kind=kind,
                instance=instance,
                justification=reason,
            )
            return Response(status=204)
        if request.method != "GET":
            payload = serializer_class(instance, data=request.data, partial=detail)
            payload.is_valid(raise_exception=True)
            values = dict(payload.validated_data)
            reason = values.get("justification", "")
            values = {k: v for k, v in values.items() if k in RESOURCE_FIELDS[kind]}
            instance = run(
                save_resource,
                actor=request.user,
                project=project,
                kind=kind,
                values=values,
                instance=instance,
                justification=reason,
            )
            return Response(
                serializer_class(instance, context={"request": request}).data, status=200 if detail else 201
            )
        records = list(queryset)
        if kind == "contribuicoes":
            records = [obj for obj in records if can_view_task(request.user, obj.task)]
        if kind == "check-ins":
            records = [
                obj
                for obj in records
                if not obj.attachment_id or can_view_task(request.user, obj.attachment.task)
            ]
        return Response(serializer_class(records, many=True, context={"request": request}).data)

    name = kind.replace("-", "_") + ("_edit" if detail else "_records")
    endpoint.__name__ = name
    path = kind + (r"/(?P<record_pk>[0-9a-f-]+)" if detail else "")
    if detail:
        endpoint = extend_schema(methods=["PATCH"], request=serializer_class, responses=serializer_class)(
            endpoint
        )
        endpoint = extend_schema(methods=["DELETE"], request=JustificationSerializer, responses={204: None})(
            endpoint
        )
    else:
        endpoint = extend_schema(methods=["GET"], responses=serializer_class(many=True))(endpoint)
        endpoint = extend_schema(
            methods=["POST"], request=serializer_class, responses={201: serializer_class}
        )(endpoint)
    return action(
        detail=True,
        pagination_class=None,
        methods=(["patch", "delete"] if kind in {"calendario", "contribuicoes"} else ["patch"])
        if detail
        else ["get", "post"],
        url_path=path,
    )(endpoint)


for kind in RECORD_SERIALIZERS:
    for detail in (False, True):
        if kind == "check-ins" and detail:
            continue
        endpoint = record_endpoint(kind, detail=detail)
        setattr(ProjectWorkspaceMixin, endpoint.__name__, endpoint)
