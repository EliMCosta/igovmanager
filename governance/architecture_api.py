"""Authenticated commands sharing architecture and investment service rules."""

from functools import cache

from django.core.exceptions import PermissionDenied
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import extend_schema
from rest_framework import decorators, mixins, permissions, response, serializers, viewsets

from core.unit_scope import authorization_only
from governance import models as m
from governance.architecture_views import action_units, check_read, graph_data, matrices_data
from governance.planning_value_api import run
from governance.scoped_serializers import redact_relations, scope_relation_fields
from governance.services import architecture as arch
from governance.services import planning_assurance as assurance


class ArchitectureVerificationCommand(serializers.Serializer):
    evidence = serializers.CharField()


class ArchitectureBulkVerifyCommand(serializers.Serializer):
    pks = serializers.ListField(child=serializers.UUIDField(), allow_empty=False)
    evidence = serializers.CharField()


class ArchitectureCatalogSyncCommand(serializers.Serializer):
    unit = serializers.UUIDField()
    keys = serializers.ListField(child=serializers.CharField(), allow_empty=False)
    next_review = serializers.DateField(required=False)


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


class ArchitectureRecordViewSet(mixins.DestroyModelMixin, RecordViewSet):
    def perform_destroy(self, instance):
        run(arch.delete_draft, self.request.user, instance)


class VerifiableViewSet(ArchitectureRecordViewSet):
    @extend_schema(request=ArchitectureVerificationCommand)
    @decorators.action(detail=True, methods=["post"])
    def verify(self, request, pk=None):
        class Verification(serializers.Serializer):
            evidence = serializers.CharField()

        form = Verification(data=request.data)
        form.is_valid(raise_exception=True)
        item = run(arch.verify, request.user, self.get_object(), **form.validated_data)
        return response.Response(self.get_serializer(item).data)

    @extend_schema(request=ArchitectureBulkVerifyCommand, responses={200: OpenApiTypes.OBJECT})
    @decorators.action(detail=False, methods=["post"], url_path="bulk-verify")
    def bulk_verify(self, request):
        arch.require_module()
        command = ArchitectureBulkVerifyCommand(data=request.data)
        command.is_valid(raise_exception=True)
        verified = run(
            arch.bulk_verify,
            request.user,
            self.model,
            command.validated_data["pks"],
            command.validated_data["evidence"],
        )
        return response.Response({"verified": [str(item.pk) for item in verified]})


class ArchitectureElementViewSet(VerifiableViewSet):
    model = m.ArchitectureElement

    @decorators.action(detail=True, methods=["get"])
    def impact(self, request, pk=None):
        return response.Response(arch.impact(request.user, self.get_object()))

    @extend_schema(request=ArchitectureVerificationCommand)
    @decorators.action(detail=True, methods=["post"])
    def retire(self, request, pk=None):
        command = ArchitectureVerificationCommand(data=request.data)
        command.is_valid(raise_exception=True)
        item = run(arch.retire_element, request.user, self.get_object(), **command.validated_data)
        return response.Response(self.get_serializer(item).data)

    @extend_schema(responses={200: OpenApiTypes.OBJECT})
    @decorators.action(detail=False, methods=["get"])
    def health(self, request):
        check_read(request.user)
        data = arch.architecture_health(request.user)
        return response.Response(
            {
                **data,
                "unmapped_capabilities": [element_ref(e) for e in data["unmapped_capabilities"]],
                "unmapped_processes": [element_ref(e) for e in data["unmapped_processes"]],
                "unaddressed_gaps": [element_ref(e) for e in data["unaddressed_gaps"]],
            }
        )

    @extend_schema(
        request=ArchitectureCatalogSyncCommand,
        responses={200: OpenApiTypes.OBJECT, 201: OpenApiTypes.OBJECT},
    )
    @decorators.action(detail=False, methods=["get", "post"], url_path="catalog-sync")
    def catalog_sync(self, request):
        arch.require_module()
        if request.method == "GET":
            check_read(request.user)
            unit_id = serializers.UUIDField(allow_null=True).run_validation(
                request.query_params.get("unit") or None
            )
            units = action_units(request.user, "create")
            if not units.exists():
                raise PermissionDenied
            unit = units.filter(pk=unit_id).first() if unit_id else units.first()
            if unit_id and not unit:
                raise PermissionDenied
            rows = run(arch.catalog_sync_candidates, request.user, unit)
            return response.Response(
                {
                    "unit": str(unit.pk),
                    "candidates": [
                        {
                            "key": row["key"],
                            "kind": row["kind"],
                            "kind_label": str(row["kind_label"]),
                            "layer": row["layer"],
                            "layer_label": str(row["layer_label"]),
                            "code": row["code"],
                            "title": row["title"],
                        }
                        for row in rows
                    ],
                }
            )

        class SyncInput(serializers.Serializer):
            unit = serializers.PrimaryKeyRelatedField(queryset=arch.related(request.user, m.OrganizationUnit))
            keys = serializers.ListField(child=serializers.CharField(), allow_empty=False)
            next_review = serializers.DateField(required=False)

        command = SyncInput(data=request.data)
        command.is_valid(raise_exception=True)
        created = run(
            arch.sync_from_catalog,
            request.user,
            command.validated_data["unit"],
            command.validated_data["keys"],
            next_review=command.validated_data.get("next_review"),
        )
        return response.Response({"created": [str(item.pk) for item in created]}, status=201)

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


class ArchitectureScenarioViewSet(ArchitectureRecordViewSet):
    model = m.ArchitectureScenario


class ArchitectureTransitionViewSet(ArchitectureRecordViewSet):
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
                "health": {
                    "total_active": data["health"]["total_active"],
                    "verified_current": data["health"]["verified_current"],
                    "pending_total": data["health"]["pending_total"],
                    "overdue_reviews": data["health"]["overdue_reviews"],
                    "due_soon_reviews": data["health"]["due_soon_reviews"],
                    "stale_principles": data["health"]["stale_principles"],
                    "approved_pending_transitions": data["health"]["approved_pending_transitions"],
                    "layers": [{**row, "label": str(row["label"])} for row in data["health"]["layers"]],
                },
                "unmapped_capabilities": [
                    element_ref(item) for item in data["health"]["unmapped_capabilities"]
                ],
                "unmapped_processes": [element_ref(item) for item in data["health"]["unmapped_processes"]],
                "unaddressed_gaps": [element_ref(item) for item in data["health"]["unaddressed_gaps"]],
                "elements": [
                    {
                        **element_ref(element),
                        "kind_label": element.get_kind_display(),
                        "layer": element.togaf_layer,
                        "layer_label": str(element.get_togaf_layer_display()),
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
                "integrations": [relation_row(row) for row in data["integrations"]],
                "governance_traceability": [
                    {
                        **relation_row(row),
                        "rationale": row.rationale,
                    }
                    for row in data["governance_traceability"]
                ],
                "roadmap": [
                    {
                        "id": str(row["scenario"].pk),
                        "title": row["scenario"].title,
                        "plan_revision": str(row["scenario"].plan_revision),
                        "realized_count": row["realized_count"],
                        "total_count": row["total_count"],
                        "progress_percent": row["progress_percent"],
                        "addressed_gaps": [element_ref(gap) for gap in row["addressed_gaps"]],
                    }
                    for row in data["roadmap"]
                ],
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
