from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import transaction
from django.shortcuts import get_object_or_404
from django.utils.translation import gettext
from drf_spectacular.utils import extend_schema
from rest_framework import mixins, serializers, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import ValidationError
from rest_framework.permissions import BasePermission
from rest_framework.response import Response

from core.permissions import has_action_capability

from .models import ExecutiveReport, ManagementMembership, ManagementPortfolio, Program
from .permissions import can_view_ppm
from .ppm_queries import ManagementData, dashboard_data
from .ppm_services import (
    CAPABILITIES,
    add_relation,
    associate,
    dissociate,
    kind_of,
    publish_report,
    relation_rows,
    remove_relation,
    resolve,
    save_group,
    transition_group,
    visible,
)


def run(function, **kwargs):
    try:
        return function(**kwargs)
    except DjangoValidationError as exc:
        raise ValidationError(exc.message_dict if hasattr(exc, "message_dict") else exc.messages) from exc


class PPMAccessPermission(BasePermission):
    def has_permission(self, request, view) -> bool:
        user = request.user
        if not user or not user.is_authenticated or not can_view_ppm(user):
            return False
        kind = getattr(view, "kind", None)
        if kind in CAPABILITIES:
            action_name = "create" if getattr(view, "action", None) == "create" else "read"
            return has_action_capability(user, CAPABILITIES[kind], action_name)
        return True


class ManagementProgramSerializer(serializers.ModelSerializer):
    def get_fields(self):
        fields = super().get_fields()
        if isinstance(self.parent, serializers.ListSerializer):
            return fields
        request = self.context.get("request")
        if request and request.user.is_authenticated:
            from django.db.models import Q

            from core.models import OrganizationUnit
            from core.permissions import authorized_queryset

            from .permissions import eligible_users
            from .ppm_services import group_creation_units

            user = request.user
            kind = "portfolio" if self.Meta.model is ManagementPortfolio else "program"
            capability = CAPABILITIES[kind]
            record = self.instance if isinstance(self.instance, self.Meta.model) else None
            if record is None:
                units, _ = group_creation_units(user, kind)
            else:
                units = authorized_queryset(
                    OrganizationUnit.objects.all(), user, field="pk", capability=capability
                )
                if record.unit_id:
                    units = OrganizationUnit.objects.filter(
                        Q(pk__in=units.values("pk")) | Q(pk=record.unit_id)
                    )
            fields["unit"].queryset = units
            fields["manager"].queryset = eligible_users(
                {record.unit_id} if record is not None else units.values("pk"),
                capability=capability,
                include=[record.manager_id] if record is not None else (),
            )
        return fields

    class Meta:
        model = Program
        fields = [
            "id",
            "code",
            "title",
            "description",
            "objective",
            "unit",
            "manager",
            "planned_start",
            "planned_end",
            "status",
            "created_by",
            "created_at",
            "updated_at",
        ]
        read_only_fields = ["id", "status", "created_by", "created_at", "updated_at"]
        extra_kwargs = {"code": {"required": False, "allow_blank": True}, "manager": {"required": False}}


class ManagementPortfolioSerializer(ManagementProgramSerializer):
    class Meta(ManagementProgramSerializer.Meta):
        model = ManagementPortfolio


class ExecutiveReportSerializer(serializers.ModelSerializer):
    class Meta:
        model = ExecutiveReport
        fields = ["id", "comment", "health", "next_steps", "created_by", "created_at"]
        read_only_fields = ["id", "created_by", "created_at"]


class AssociationSerializer(serializers.Serializer):
    child_kind = serializers.ChoiceField(choices=["project", "program"])
    child_id = serializers.UUIDField()


class RelationSerializer(serializers.Serializer):
    target_kind = serializers.ChoiceField(choices=["project", "program"])
    target_id = serializers.UUIDField()
    kind = serializers.ChoiceField(choices=["RELATED", "DEPENDS"])
    justification = serializers.CharField()


class RecordIDSerializer(serializers.Serializer):
    id = serializers.UUIDField()


class GroupTransitionSerializer(serializers.Serializer):
    target_status = serializers.ChoiceField(choices=["ACTIVE", "PAUSED", "COMPLETED", "CANCELLED"])
    justification = serializers.CharField(required=False, allow_blank=True, default="")


class ManagementFilterSerializer(serializers.Serializer):
    q = serializers.CharField(required=False)
    portfolio = serializers.ListField(
        child=serializers.UUIDField(),
        required=False,
        help_text="Repeat this query parameter for multiple values (OR within the field).",
    )
    program = serializers.ListField(
        child=serializers.UUIDField(),
        required=False,
        help_text="Repeat this query parameter for multiple values (OR within the field).",
    )
    unit = serializers.ListField(
        child=serializers.UUIDField(),
        required=False,
        help_text="Repeat this query parameter for multiple values (OR within the field).",
    )
    manager = serializers.ListField(
        child=serializers.IntegerField(),
        required=False,
        help_text="Repeat this query parameter for multiple values (OR within the field).",
    )
    status = serializers.ListField(
        child=serializers.CharField(),
        required=False,
        help_text="Repeat this query parameter for multiple values (OR within the field).",
    )
    health = serializers.ListField(
        child=serializers.CharField(),
        required=False,
        help_text="Repeat this query parameter for multiple values (OR within the field).",
    )
    automatic_health = serializers.ListField(
        child=serializers.CharField(),
        required=False,
        help_text="Repeat this query parameter for multiple values (OR within the field).",
    )
    start = serializers.DateField(required=False)
    end = serializers.DateField(required=False)
    unassigned = serializers.BooleanField(required=False)
    page = serializers.IntegerField(required=False)
    groups = serializers.IntegerField(required=False)


class ConsolidatedSerializer(serializers.Serializer):
    summary = serializers.DictField()
    rows = serializers.ListField(child=serializers.DictField())
    gantt = serializers.ListField(child=serializers.DictField())
    relations = serializers.ListField(child=serializers.DictField())
    page = serializers.IntegerField()
    pages = serializers.IntegerField()
    groups_page = serializers.IntegerField()
    groups_pages = serializers.IntegerField()
    scope = serializers.CharField()


class ExecutiveMixin:
    @extend_schema(methods=["GET"], responses=ExecutiveReportSerializer(many=True))
    @extend_schema(
        methods=["POST"], request=ExecutiveReportSerializer, responses={201: ExecutiveReportSerializer}
    )
    @action(detail=True, methods=["get", "post"], url_path="status-reports")
    def executive_reports(self, request, pk=None):
        subject = resolve(request.user, kind_of(self.get_object()), pk)
        if request.method == "POST":
            serializer = ExecutiveReportSerializer(data=request.data)
            serializer.is_valid(raise_exception=True)
            report = run(publish_report, actor=request.user, subject=subject, **serializer.validated_data)
            return Response(ExecutiveReportSerializer(report).data, status=201)
        page = self.paginate_queryset(subject.executive_reports.all())
        if page is not None:
            return self.get_paginated_response(ExecutiveReportSerializer(page, many=True).data)
        return Response(ExecutiveReportSerializer(subject.executive_reports.all(), many=True).data)

    @extend_schema(parameters=[ManagementFilterSerializer], responses=ConsolidatedSerializer)
    @action(detail=True, methods=["get"], url_path="executive-summary")
    def executive_summary(self, request, pk=None):
        result = run(
            dashboard_data, actor=request.user, params=request.query_params, subject=self.get_object()
        )
        return Response(result[-1])


class ManagementRelationsMixin:
    @extend_schema(
        request=RelationSerializer,
        responses={200: {"type": "array", "items": {"type": "object"}}, 201: RecordIDSerializer},
    )
    @action(detail=True, methods=["get", "post"], url_path="management-relationships")
    def management_relations(self, request, pk=None):
        subject = self.get_object()
        if request.method == "POST":
            serializer = RelationSerializer(data=request.data)
            serializer.is_valid(raise_exception=True)
            values = serializer.validated_data
            target = resolve(request.user, values.pop("target_kind"), values.pop("target_id"))
            relation = run(add_relation, actor=request.user, source=subject, target=target, **values)
            return Response({"id": str(relation.pk)}, status=201)
        from .ppm_services import graph_key

        key = graph_key(subject)
        data = ManagementData(request.user, defer_task_facts=True)
        return Response([row for row in data.relations if key in (row["source"], row["target"])])

    @extend_schema(request=RecordIDSerializer, responses=None)
    @action(detail=True, methods=["post"], url_path="management-relationships/remove")
    def delete_management_relation(self, request, pk=None):
        subject = self.get_object()
        serializer = RecordIDSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        relation = get_object_or_404(relation_rows(), pk=serializer.validated_data["id"])
        if subject not in (relation.source, relation.target):
            raise ValidationError(gettext("Relationship doesn't belong to the record."))
        run(remove_relation, actor=request.user, relation=relation)
        return Response(status=204)


class GroupViewSet(
    ExecutiveMixin,
    mixins.ListModelMixin,
    mixins.RetrieveModelMixin,
    mixins.CreateModelMixin,
    mixins.UpdateModelMixin,
    viewsets.GenericViewSet,
):
    permission_classes = [PPMAccessPermission]
    kind = "program"
    serializer_class = ManagementProgramSerializer

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):
            return self.serializer_class.Meta.model.objects.none()
        return visible(self.request.user, self.kind)

    def perform_create(self, serializer):
        serializer.instance = run(
            save_group, actor=self.request.user, kind=self.kind, values=serializer.validated_data
        )

    def perform_update(self, serializer):
        serializer.instance = run(
            save_group,
            actor=self.request.user,
            kind=self.kind,
            values=serializer.validated_data,
            instance=self.get_object(),
        )

    @extend_schema(
        request=AssociationSerializer,
        responses={200: {"type": "array", "items": {"type": "object"}}, 201: RecordIDSerializer},
    )
    @action(detail=True, methods=["get", "post"], url_path="associations")
    def associations(self, request, pk=None):
        subject = self.get_object()
        if request.method == "POST":
            serializer = AssociationSerializer(data=request.data)
            serializer.is_valid(raise_exception=True)
            values = serializer.validated_data
            child = resolve(request.user, values["child_kind"], values["child_id"])
            link = run(associate, actor=request.user, parent=subject, child=child)
            return Response({"id": str(link.pk)}, status=201)
        data = ManagementData(request.user, defer_task_facts=True)
        return Response(
            [
                {"id": str(link.pk), "child_kind": kind_of(link.child), "child_id": str(link.child.pk)}
                for link in data.memberships
                if link.parent == subject
            ]
        )

    @extend_schema(request=RecordIDSerializer, responses=None)
    @action(detail=True, methods=["post"], url_path="associations/remove")
    def remove_association(self, request, pk=None):
        subject = self.get_object()
        serializer = RecordIDSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        link = get_object_or_404(ManagementMembership, pk=serializer.validated_data["id"])
        if link.parent != subject:
            raise ValidationError(gettext("Association doesn't belong to the record."))
        run(dissociate, actor=request.user, membership=link)
        return Response(status=204)

    @extend_schema(request=GroupTransitionSerializer)
    @action(detail=True, methods=["post"])
    def transition(self, request, pk=None):
        from .project_services import lock_graph

        serializer = GroupTransitionSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        group_obj = self.get_object()
        with transaction.atomic():
            lock_graph()
            group = run(
                transition_group,
                actor=request.user,
                group=group_obj,
                **serializer.validated_data,
            )
        return Response(self.get_serializer(group).data)


class ProgramViewSet(ManagementRelationsMixin, GroupViewSet):
    pass


class PortfolioViewSet(GroupViewSet):
    kind = "portfolio"
    serializer_class = ManagementPortfolioSerializer


class ConsolidatedViewSet(viewsets.GenericViewSet):
    permission_classes = [PPMAccessPermission]
    serializer_class = ConsolidatedSerializer

    @extend_schema(parameters=[ManagementFilterSerializer], responses=ConsolidatedSerializer)
    def list(self, request, **kwargs):
        return Response(run(dashboard_data, actor=request.user, params=request.query_params)[-1])

    @extend_schema(parameters=[ManagementFilterSerializer], responses=ConsolidatedSerializer)
    @action(detail=False, methods=["get"], url_path="gantt")
    def gantt(self, request):
        return self.list(request)
