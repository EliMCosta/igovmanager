"""Authenticated commands sharing architecture and investment service rules."""

from functools import cache

from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import extend_schema
from rest_framework import decorators, mixins, permissions, response, serializers, viewsets

from core.unit_scope import authorization_only
from governance import models as m
from governance.architecture_views import check_read, graph_data, matrices_data
from governance.planning_value_api import run
from governance.scoped_serializers import redact_relations, scope_relation_fields
from governance.services import architecture as arch
from governance.services import planning_assurance as assurance


class ArchitectureVerificationCommand(serializers.Serializer):
    evidence = serializers.CharField()


class ArchitectureImportCommand(serializers.Serializer):
    unit = serializers.UUIDField()
    content = serializers.CharField(trim_whitespace=False)


class ArchitectureImportConfirmation(ArchitectureImportCommand):
    digest = serializers.CharField()


class ArchitectureCaptureCommand(serializers.Serializer):
    unit = serializers.UUIDField()
    title = serializers.CharField()


class ArchitectureRealizationCommand(ArchitectureVerificationCommand):
    stage = serializers.UUIDField(required=False)
    change = serializers.UUIDField(required=False)


class RecordSerializer(serializers.ModelSerializer):
    def relation_lookup(self):
        return (
            arch.related
            if self.Meta.model in {row[0] for row in arch.RESOURCES.values()}
            else assurance.related
        )

    def read_relation_lookup(self):
        return (
            arch.readable_related
            if self.Meta.model in {row[0] for row in arch.RESOURCES.values()}
            else assurance.related
        )

    def get_fields(self):
        request = self.context.get("request")
        return scope_relation_fields(
            super().get_fields(), request.user if request else None, self.relation_lookup()
        )

    def to_representation(self, instance):
        data = super().to_representation(instance)
        actor = self.context["request"].user
        hidden = redact_relations(data, instance, actor, self.read_relation_lookup())
        if (
            isinstance(instance, (m.ArchitectureElement, m.ArchitectureRelation))
            and instance.current_snapshot
        ):
            hidden |= not arch.snapshot_accessible(
                actor, {"record": str(instance.pk), **instance.current_snapshot}
            )
        if hidden:
            for name in ("snapshot", "current_snapshot", "content"):
                if name in data:
                    data[name] = {"omitted": True}
        return data

    def create(self, values):
        return run(self.context["view"].save, self.context["request"].user, self.Meta.model(), values)

    def update(self, instance, values):
        return run(self.context["view"].save, self.context["request"].user, instance, values)


class RecordViewSet(
    mixins.ListModelMixin,
    mixins.RetrieveModelMixin,
    mixins.CreateModelMixin,
    mixins.UpdateModelMixin,
    viewsets.GenericViewSet,
):
    permission_classes = [permissions.IsAuthenticated]
    save = staticmethod(arch.save_record)

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):
            return self.model.objects.none()
        arch.require_module(
            "planning-cycles"
            if self.model
            in {m.PlanningSolutionAssessment, m.PlanningProcurementAllocation, m.PlanningOperationalHandover}
            else "architecture"
        )
        if self.model is m.PlanningSolutionAssessment:
            return assurance.visible_assessments(self.request.user).order_by("-created_at", "pk")
        if self.model is m.PlanningOperationalHandover:
            return assurance.related(self.request.user, self.model).order_by("-created_at", "pk")
        if self.model is m.PlanningProcurementAllocation:
            return self.model.objects.filter(
                procurement__in=assurance.related(self.request.user, m.PlanningProcurement),
                assessment__in=assurance.visible_assessments(self.request.user),
                action__in=assurance.related(self.request.user, m.PlanningAction),
            ).order_by("-created_at", "pk")
        return arch.visible(self.request.user, self.model).order_by("title", "pk")

    def get_serializer_class(self):
        return record_serializer(self.model)


@cache
def record_serializer(model):
    return type(
        model.__name__ + "Serializer",
        (RecordSerializer,),
        {
            "Meta": type(
                "Meta",
                (),
                {
                    "model": model,
                    "fields": "__all__",
                    "read_only_fields": [f.name for f in model._meta.fields if not f.editable]
                    + ["id", "created_at", "updated_at"],
                },
            )
        },
    )


class VerifiableViewSet(RecordViewSet):
    @extend_schema(request=ArchitectureVerificationCommand)
    @decorators.action(detail=True, methods=["post"])
    def verify(self, request, pk=None):
        class Verification(serializers.Serializer):
            evidence = serializers.CharField()

        form = Verification(data=request.data)
        form.is_valid(raise_exception=True)
        item = run(arch.verify, request.user, self.get_object(), **form.validated_data)
        return response.Response(self.get_serializer(item).data)


class ArchitectureElementViewSet(VerifiableViewSet):
    model = m.ArchitectureElement

    @decorators.action(detail=True, methods=["get"])
    def impact(self, request, pk=None):
        return response.Response(arch.impact(request.user, self.get_object()))

    @extend_schema(request=ArchitectureImportCommand, responses={200: OpenApiTypes.OBJECT})
    @decorators.action(detail=False, methods=["post"], url_path="import-preview")
    def preview(self, request):
        return self._import(request, False)

    @extend_schema(request=ArchitectureImportConfirmation, responses={201: OpenApiTypes.OBJECT})
    @decorators.action(detail=False, methods=["post"], url_path="import-confirm")
    def confirm(self, request):
        return self._import(request, True)

    def _import(self, request, confirm):
        class Import(serializers.Serializer):
            unit = serializers.PrimaryKeyRelatedField(queryset=arch.related(request.user, m.OrganizationUnit))
            content = serializers.CharField(trim_whitespace=False)
            digest = serializers.CharField(required=confirm)

        command = Import(data=request.data)
        command.is_valid(raise_exception=True)
        data = command.validated_data
        if confirm:
            records = run(arch.import_csv, request.user, data["unit"], data["content"], data["digest"])
            return response.Response({"created": [str(r.pk) for r in records]}, status=201)
        return response.Response(
            {
                "rows": run(arch.preview_csv, request.user, data["unit"], data["content"]),
                "digest": arch.digest(data["content"]),
            }
        )


class ArchitectureRelationViewSet(VerifiableViewSet):
    model = m.ArchitectureRelation

    @extend_schema(request=ArchitectureVerificationCommand)
    @decorators.action(detail=True, methods=["post"])
    def retire(self, request, pk=None):
        command = ArchitectureVerificationCommand(data=request.data)
        command.is_valid(raise_exception=True)
        item = run(arch.retire_relation, request.user, self.get_object(), **command.validated_data)
        return response.Response(self.get_serializer(item).data)


class ArchitectureSnapshotViewSet(mixins.ListModelMixin, mixins.RetrieveModelMixin, viewsets.GenericViewSet):
    permission_classes = [permissions.IsAuthenticated]
    model = m.ArchitectureSnapshot
    get_queryset = RecordViewSet.get_queryset
    get_serializer_class = RecordViewSet.get_serializer_class

    @extend_schema(request=ArchitectureCaptureCommand)
    @decorators.action(detail=False, methods=["post"])
    def capture(self, request):
        class Capture(serializers.Serializer):
            unit = serializers.PrimaryKeyRelatedField(queryset=arch.related(request.user, m.OrganizationUnit))
            title = serializers.CharField()

        command = Capture(data=request.data)
        command.is_valid(raise_exception=True)
        item = run(arch.capture, request.user, **command.validated_data)
        return response.Response(self.get_serializer(item).data, status=201)


class ArchitectureScenarioViewSet(RecordViewSet):
    model = m.ArchitectureScenario


class ArchitectureTransitionViewSet(RecordViewSet):
    model = m.ArchitectureTransition

    @extend_schema(request=ArchitectureRealizationCommand)
    @decorators.action(detail=True, methods=["post"])
    def realize(self, request, pk=None):
        class Realization(serializers.Serializer):
            evidence = serializers.CharField()
            stage = serializers.PrimaryKeyRelatedField(
                queryset=arch.related(request.user, m.ReleaseStage), required=False
            )
            change = serializers.PrimaryKeyRelatedField(
                queryset=arch.related(request.user, m.ChangeAssessment), required=False
            )

        command = Realization(data=request.data)
        command.is_valid(raise_exception=True)
        item = run(arch.realize, request.user, self.get_object(), **command.validated_data)
        return response.Response(self.get_serializer(item).data)


class PlanningSolutionAssessmentViewSet(RecordViewSet):
    model = m.PlanningSolutionAssessment
    save = staticmethod(assurance.save_assessment)

    @extend_schema(request=None)
    @decorators.action(detail=True, methods=["post"])
    def consolidate(self, request, pk=None):
        item = run(assurance.complete_assessment, request.user, self.get_object())
        return response.Response(self.get_serializer(item).data)

    @decorators.action(detail=True, methods=["get"])
    def pending(self, request, pk=None):
        return response.Response({"issues": assurance.assessment_issues(self.get_object(), current=True)})


class PlanningProcurementAllocationViewSet(mixins.DestroyModelMixin, RecordViewSet):
    model = m.PlanningProcurementAllocation
    save = staticmethod(assurance.save_allocation)

    def perform_destroy(self, instance):
        run(assurance.delete_allocation, self.request.user, instance)


class PlanningOperationalHandoverViewSet(RecordViewSet):
    model = m.PlanningOperationalHandover
    save = staticmethod(assurance.save_handover)

    @extend_schema(request=None)
    @decorators.action(detail=True, methods=["post"])
    def accept(self, request, pk=None):
        item = run(assurance.accept_handover, request.user, self.get_object())
        return response.Response(self.get_serializer(item).data)


class ArchitectureRead(permissions.BasePermission):
    """The read check of the architecture graph and matrices pages (architecture_views.check_read)."""

    def has_permission(self, request, view):
        if not (request.user and request.user.is_authenticated):
            return False
        check_read(request.user)
        return True


def element_ref(element):
    return {"id": str(element.pk), "title": element.title, "kind": element.kind}


def relation_row(relation):
    return {
        "id": str(relation.pk),
        "source": element_ref(relation.source),
        "kind": relation.kind,
        "kind_label": relation.get_kind_display(),
        "target": element_ref(relation.target),
    }


class ArchitectureGraphViewSet(viewsets.ViewSet):
    """The verified enterprise graph of the matrices page: nodes and edges, as the page draws them."""

    permission_classes = [ArchitectureRead]

    @extend_schema(responses={200: OpenApiTypes.OBJECT})
    def list(self, request, *args, **kwargs):
        # The page applies no analysis scope, only the reader's authorization.
        with authorization_only(request.user):
            return response.Response(graph_data(request.user))


class ArchitectureMatricesViewSet(viewsets.ViewSet):
    """The tables of the matrices page: hierarchy, coverage, data flows, overlaps and relationships."""

    permission_classes = [ArchitectureRead]

    @extend_schema(responses={200: OpenApiTypes.OBJECT})
    def list(self, request, *args, **kwargs):
        with authorization_only(request.user):
            data = matrices_data(request.user)
            relations = list(data["relations"])
        coverage = {
            key: [
                {
                    "capability": {
                        **element_ref(row["capability"]),
                        "authoritative_source": row["capability"].authoritative_source,
                    },
                    "process": element_ref(row["process"]),
                    "resources": [element_ref(item) for item in row["resources"]],
                }
                for row in data[key]
            ]
            for key in ("coverage", "public_services")
        }
        return response.Response(
            {
                "pending": data["repository"]["pending"],
                "elements": [
                    {
                        **element_ref(element),
                        "kind_label": element.get_kind_display(),
                        "parent": (
                            element_ref(element.visible_parent)
                            if isinstance(element.visible_parent, m.ArchitectureElement)
                            else None
                        ),
                        # The page names a parent outside the reader's scope only as "Restricted".
                        "parent_restricted": bool(element.parent_id)
                        and not isinstance(element.visible_parent, m.ArchitectureElement),
                    }
                    for element in data["elements"]
                ],
                **coverage,
                "data_flows": [relation_row(row) for row in data["data_flows"]],
                "duplicates": [
                    {
                        "process": element_ref(row["process"]),
                        "resources": [element_ref(item) for item in row["resources"]],
                    }
                    for row in data["duplicates"]
                ],
                "relations": [
                    {
                        **relation_row(row),
                        "rationale": row.rationale,
                        "state": row.state,
                        "state_label": row.get_state_display(),
                    }
                    for row in relations
                ],
            }
        )
