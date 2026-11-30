from collections import defaultdict
from decimal import Decimal

from django.db import transaction
from django.db.models import F, Q
from django.http import Http404
from django.shortcuts import get_object_or_404
from django.utils.translation import gettext
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, extend_schema, extend_schema_view
from rest_framework import decorators, mixins, permissions, response, serializers, viewsets

from core.permissions import has_action_capability
from governance.acquisition_models import (
    BOUND_FIELDS,
    QUALIFICATION_FIELDS,
    AcquisitionAcceptance,
    AcquisitionCatalog,
    AcquisitionCatalogItem,
    AcquisitionCatalogVersion,
    AcquisitionClassification,
    AcquisitionCompatibility,
    AcquisitionConsumption,
    AcquisitionContractCeiling,
    AcquisitionImportProfile,
    AcquisitionItem,
    AcquisitionItemSource,
    AcquisitionNature,
    AcquisitionOperation,
    AcquisitionSupplyTerms,
    AcquisitionVersionState,
)
from governance.models import ContractInstrument
from governance.planning_value_api import run
from governance.services import acquisition_execution as execution
from governance.services import acquisitions as service


def _can_read_draft_versions(user):
    return has_action_capability(user, service.CAPABILITY, "import", unit_id="") or has_action_capability(
        user, service.CAPABILITY, "publish", unit_id=""
    )


class AcquisitionCatalogSerializer(serializers.ModelSerializer):
    class Meta:
        model = AcquisitionCatalog
        fields = ["id", "identifier", "name", "source", "nature", "history_years", "current_version"]
        read_only_fields = ["current_version"]

    def create(self, values):
        return run(service.save_catalog, self.context["request"].user, AcquisitionCatalog(), values)

    def update(self, instance, values):
        return run(service.save_catalog, self.context["request"].user, instance, values)


class AcquisitionProfileSerializer(serializers.ModelSerializer):
    class Meta:
        model = AcquisitionImportProfile
        fields = ["id", "name", "mapping"]

    def create(self, values):
        return run(service.save_profile, self.context["request"].user, AcquisitionImportProfile(), values)

    def update(self, instance, values):
        return run(
            service.save_profile,
            self.context["request"].user,
            instance,
            {**{"name": instance.name, "mapping": instance.mapping}, **values},
        )


class AcquisitionVersionSerializer(serializers.ModelSerializer):
    class Meta:
        model = AcquisitionCatalogVersion
        fields = [
            "id",
            "catalog",
            "source_name",
            "source_hash",
            "profile_snapshot",
            "created_by",
            "state",
            "processed_rows",
            "report",
            "published_at",
            "cutoff_date",
            "compatibility_running",
            "compatibility_count",
            "created_at",
        ]
        read_only_fields = fields


class AcquisitionCatalogItemSerializer(serializers.ModelSerializer):
    class Meta:
        model = AcquisitionCatalogItem
        fields = [
            "id",
            "version",
            "classification",
            "code",
            "description",
            "nature",
            "selectable",
            "metadata",
        ]
        read_only_fields = fields


class AcquisitionClassificationSerializer(serializers.ModelSerializer):
    class Meta:
        model = AcquisitionClassification
        fields = ["id", "version", "parent", "code", "name", "label", "depth", "path"]
        read_only_fields = fields


class AcquisitionCompatibilitySerializer(serializers.ModelSerializer):
    class Meta:
        model = AcquisitionCompatibility
        fields = [
            "id",
            "acquisition",
            "version",
            "source",
            "target",
            "result",
            "reason",
            "decided_by",
            "updated_at",
        ]
        read_only_fields = fields


class AcquisitionUploadCommand(serializers.Serializer):
    file = serializers.FileField()
    profile = serializers.PrimaryKeyRelatedField(queryset=AcquisitionImportProfile.objects.all())


class AcquisitionPreviewSerializer(serializers.Serializer):
    new = serializers.IntegerField()
    removed = serializers.IntegerField()
    changed = serializers.IntegerField()
    inactivated = serializers.IntegerField()
    reclassified = serializers.IntegerField()
    affected = serializers.IntegerField()
    automatic = serializers.IntegerField()
    pending = serializers.IntegerField()


class AcquisitionResolveCommand(serializers.Serializer):
    acquisitions = serializers.ListField(child=serializers.UUIDField(), min_length=1, max_length=1000)
    target = serializers.PrimaryKeyRelatedField(
        queryset=AcquisitionCatalogItem.objects.all(), allow_null=True
    )
    reason = serializers.CharField()


class ReadViewSet(viewsets.ReadOnlyModelViewSet):
    permission_classes = [permissions.IsAuthenticated]

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):
            return self.queryset.none()
        service.require(self.request.user)
        return self.queryset.all()


@extend_schema_view(
    list=extend_schema(
        parameters=[
            OpenApiParameter("q", str, description="Catalog name contains"),
            OpenApiParameter("nature", str, description="GOODS, SERVICES or MIXED"),
        ]
    )
)
class CatalogViewSet(mixins.CreateModelMixin, mixins.UpdateModelMixin, ReadViewSet):
    queryset = AcquisitionCatalog.objects.all()
    serializer_class = AcquisitionCatalogSerializer

    def get_queryset(self):
        queryset = super().get_queryset()
        if self.action == "list":
            params = self.request.query_params
            if params.get("q"):
                queryset = queryset.filter(name__icontains=params["q"])
            if params.get("nature"):
                nature = params["nature"]
                if nature not in AcquisitionNature.values:
                    raise serializers.ValidationError({"nature": gettext("Invalid catalog nature.")})
                queryset = queryset.filter(nature=nature)
        return queryset

    def create(self, request, *args, **kwargs):
        run(service.require, request.user, "import", shared=True)
        return super().create(request, *args, **kwargs)

    def update(self, request, *args, **kwargs):
        run(service.require, request.user, "import", shared=True)
        return super().update(request, *args, **kwargs)

    @extend_schema(request=AcquisitionUploadCommand, responses=AcquisitionVersionSerializer)
    @decorators.action(detail=True, methods=["post"])
    def upload(self, request, pk=None):
        run(service.require, request.user, "import", shared=True)
        catalog = self.get_object()
        form = AcquisitionUploadCommand(data=request.data)
        form.is_valid(raise_exception=True)
        version = run(
            service.upload,
            request.user,
            catalog,
            form.validated_data["file"],
            form.validated_data["profile"],
        )
        return response.Response(
            AcquisitionVersionSerializer(version).data,
            status=200 if getattr(version, "_reused", False) else 202,
        )


class ProfileViewSet(mixins.CreateModelMixin, mixins.UpdateModelMixin, ReadViewSet):
    queryset = AcquisitionImportProfile.objects.order_by("name")
    serializer_class = AcquisitionProfileSerializer

    def create(self, request, *args, **kwargs):
        run(service.require, request.user, "import", shared=True)
        return super().create(request, *args, **kwargs)

    def update(self, request, *args, **kwargs):
        run(service.require, request.user, "import", shared=True)
        return super().update(request, *args, **kwargs)


@extend_schema_view(list=extend_schema(parameters=[OpenApiParameter("catalog", OpenApiTypes.UUID)]))
class VersionViewSet(ReadViewSet):
    queryset = AcquisitionCatalogVersion.objects.select_related("catalog")
    serializer_class = AcquisitionVersionSerializer

    def get_queryset(self):
        queryset = super().get_queryset()
        if self.request.query_params.get("catalog"):
            queryset = queryset.filter(
                catalog_id=serializers.UUIDField().run_validation(self.request.query_params["catalog"])
            )
        return queryset

    @extend_schema(responses={(200, "text/csv"): bytes})
    @decorators.action(detail=True)
    def download(self, request, pk=None):
        run(service.require, request.user, "import", shared=True)
        version = self.get_object()
        from core.media_response import serve_private_file

        if not version.source_file:
            raise Http404(gettext("The source file is no longer available."))
        try:
            return serve_private_file(
                request,
                version.source_file,
                filename=version.source_name,
                content_type="text/csv",
            )
        except (FileNotFoundError, ValueError, Http404) as exc:
            raise Http404(gettext("The source file is no longer available.")) from exc

    @extend_schema(responses=AcquisitionPreviewSerializer)
    @decorators.action(detail=True)
    def preview(self, request, pk=None):
        return response.Response(run(service.preview, request.user, self.get_object()))

    @extend_schema(request=None, responses=AcquisitionVersionSerializer)
    @decorators.action(detail=True, methods=["post"])
    def publish(self, request, pk=None):
        version = run(service.publish, request.user, self.get_object())
        return response.Response(AcquisitionVersionSerializer(version).data, status=202)

    @extend_schema(request=AcquisitionResolveCommand, responses=AcquisitionCompatibilitySerializer(many=True))
    @decorators.action(detail=True, methods=["post"])
    def resolve(self, request, pk=None):
        run(service.require, request.user, "execute")
        version = self.get_object()
        form = AcquisitionResolveCommand(data=request.data)
        form.is_valid(raise_exception=True)
        rows = run(
            service.resolve,
            request.user,
            version,
            form.validated_data["acquisitions"],
            form.validated_data["target"],
            form.validated_data["reason"],
        )
        return response.Response(AcquisitionCompatibilitySerializer(rows, many=True).data)


class CatalogItemViewSet(ReadViewSet):
    queryset = AcquisitionCatalogItem.objects.select_related("classification")
    serializer_class = AcquisitionCatalogItemSerializer

    def get_queryset(self):
        queryset = super().get_queryset()
        if not _can_read_draft_versions(self.request.user):
            queryset = queryset.filter(version__state=AcquisitionVersionState.PUBLISHED)
        if self.action == "retrieve":
            return queryset
        params = self.request.query_params
        version_id = None
        if params.get("version"):
            version_id = serializers.UUIDField().run_validation(params["version"])
            queryset = queryset.filter(version_id=version_id)
        else:
            queryset = queryset.filter(version_id=F("version__catalog__current_version_id"))
        if params.get("classification"):
            node = get_object_or_404(
                AcquisitionClassification.objects.select_related("version__catalog"),
                pk=serializers.UUIDField().run_validation(params["classification"]),
            )
            if version_id is not None and node.version_id != version_id:
                raise serializers.ValidationError(
                    {"classification": gettext("Classification does not belong to the requested version.")}
                )
            if version_id is None and node.version_id != node.version.catalog.current_version_id:
                raise serializers.ValidationError(
                    {
                        "classification": gettext(
                            "Classification does not belong to the current catalog version."
                        )
                    }
                )
            queryset = service.in_classification(queryset, node)
        if "selectable" in params and params["selectable"] != "":
            raw = params["selectable"].lower()
            if raw == "true":
                queryset = queryset.filter(selectable=True)
            elif raw == "false":
                queryset = queryset.filter(selectable=False)
            else:
                raise serializers.ValidationError({"selectable": gettext("Use true or false.")})
        if params.get("q"):
            queryset = queryset.filter(
                Q(normalized_code__icontains=params["q"]) | Q(description__icontains=params["q"])
            )
        return queryset


class ClassificationViewSet(ReadViewSet):
    queryset = AcquisitionClassification.objects.order_by("path_hash")
    serializer_class = AcquisitionClassificationSerializer

    def get_queryset(self):
        queryset = super().get_queryset()
        if not _can_read_draft_versions(self.request.user):
            queryset = queryset.filter(version__state=AcquisitionVersionState.PUBLISHED)
        if self.action == "retrieve":
            return queryset
        params = self.request.query_params
        if params.get("version"):
            queryset = queryset.filter(version_id=serializers.UUIDField().run_validation(params["version"]))
        else:
            queryset = queryset.filter(version_id=F("version__catalog__current_version_id"))
        return queryset.filter(
            parent_id=serializers.UUIDField().run_validation(params["parent"])
            if params.get("parent")
            else None
        )


class AcquisitionItemSourceSerializer(serializers.Serializer):
    source = serializers.UUIDField()
    quantity = serializers.DecimalField(max_digits=24, decimal_places=6)


class _ItemListSerializer(serializers.ListSerializer):
    def to_representation(self, data):
        records = service.attach_current(data.all() if hasattr(data, "all") else data)
        if records and "request" in self.context:
            visible = self.context.setdefault(
                "visible_items", service.scoped_items(self.context["request"].user)
            )
            sources_by_item = defaultdict(list)
            for row in AcquisitionItemSource.objects.filter(item__in=records, source__in=visible).values(
                "item_id", "source_id", "quantity"
            ):
                sources_by_item[row["item_id"]].append(
                    {"source": str(row["source_id"]), "quantity": str(row["quantity"])}
                )
            self.context["sources_by_item"] = sources_by_item
            link_ids = {
                pk
                for inst in records
                for pk in (inst.planned_item_id, inst.predecessor_id, inst.source_item_id)
                if pk
            }
            self.context["readable_link_ids"] = (
                set(visible.filter(pk__in=link_ids).values_list("pk", flat=True)) if link_ids else set()
            )
        return super().to_representation(records)


class AcquisitionItemSerializer(serializers.ModelSerializer):
    need = serializers.UUIDField(required=False, allow_null=True)
    source_item = serializers.UUIDField(required=False, allow_null=True)
    execution = serializers.SerializerMethodField()
    contract = serializers.UUIDField(required=False, allow_null=True)
    action = serializers.UUIDField(required=False, allow_null=True)
    lot = serializers.UUIDField(required=False, allow_null=True)
    planned_item = serializers.UUIDField(required=False, allow_null=True)
    sources = AcquisitionItemSourceSerializer(many=True, required=False)
    current_classification = serializers.SerializerMethodField()
    original_classification = AcquisitionCatalogItemSerializer(source="original_item", read_only=True)

    class Meta:
        model = AcquisitionItem
        fields = [
            "id",
            "contract",
            "action",
            "lot",
            "planned_item",
            "need",
            "source_item",
            "sources",
            "execution",
            *BOUND_FIELDS,
            "predecessor",
            "original_item",
            "description",
            "reference_date",
            *QUALIFICATION_FIELDS,
            "original_classification",
            "current_classification",
        ]
        read_only_fields = ["predecessor"]
        list_serializer_class = _ItemListSerializer

    def _visible_items(self):
        if "visible_items" not in self.context:
            self.context["visible_items"] = service.scoped_items(self.context["request"].user)
        return self.context["visible_items"]

    def get_execution(self, instance) -> dict:
        return {
            **execution.summary(instance),
            "coverage": execution.coverage(
                self.context["request"].user, instance, scope=self._visible_items()
            ),
        }

    def get_current_classification(self, instance) -> dict:
        if not hasattr(instance, "compatibility_label"):
            service.attach_current([instance])
        return {
            "status": str(instance.compatibility_label),
            "item": AcquisitionCatalogItemSerializer(instance.current_item).data
            if instance.current_item
            else None,
        }

    def to_representation(self, instance):
        # UUID command fields read their IDs, without serializing scoped parent objects.
        data = super().to_representation(instance)
        for name in ("contract", "action", "lot", "need", "source_item", "planned_item"):
            value = getattr(instance, name + "_id")
            data[name] = str(value) if value else None
        visible = self._visible_items()
        if "sources_by_item" in self.context:
            data["sources"] = self.context["sources_by_item"].get(instance.pk, [])
        else:
            data["sources"] = [
                {"source": str(row.source_id), "quantity": str(row.quantity)}
                for row in instance.sources.filter(source__in=visible)
            ]
        linked = {
            name: getattr(instance, name + "_id") for name in ("planned_item", "predecessor", "source_item")
        }
        if "readable_link_ids" in self.context:
            readable = self.context["readable_link_ids"]
        else:
            ids = {pk for pk in linked.values() if pk}
            readable = set(visible.filter(pk__in=ids).values_list("pk", flat=True)) if ids else set()
        for name, pk in linked.items():
            if pk and pk not in readable:
                data[name] = None
        return data

    def validate(self, values):
        actor = self.context["request"].user
        for name in ("contract", "action", "need", "lot"):
            if values.get(name):
                values[name] = run(service.parent_for, actor, name, values[name])
        if "sources" in values:
            values["sources"] = [
                (run(service.scoped_items(actor).get, pk=row["source"]), row["quantity"])
                for row in values["sources"]
            ]
        if values.get("planned_item"):
            values["planned_item"] = run(service.scoped_items(actor).get, pk=values["planned_item"])
        if values.get("source_item"):
            values["source_item"] = run(service.scoped_items(actor).get, pk=values["source_item"])
        if (
            self.instance is None
            and sum(bool(values.get(k)) for k in ("contract", "action", "need", "lot")) != 1
        ):
            raise serializers.ValidationError(gettext("Select exactly one need, action, lot or contract."))
        return values

    def create(self, values):
        return run(service.save_item, self.context["request"].user, AcquisitionItem(), values)

    def update(self, instance, values):
        return run(service.save_item, self.context["request"].user, instance, values)


class _ScopedInstrumentCommandMixin:
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        item = self.context.get("item")
        if item and item.contract_id:
            self.fields["instrument"].queryset = ContractInstrument.objects.filter(
                contract_id=item.contract_id
            )
        else:
            self.fields["instrument"].queryset = ContractInstrument.objects.none()


class AcquisitionTermsCommand(_ScopedInstrumentCommandMixin, serializers.ModelSerializer):
    class Meta:
        model = AcquisitionSupplyTerms
        fields = [*BOUND_FIELDS, "instrument", "effective_on", "reason", "request_key"]
        extra_kwargs = {"request_key": {"validators": []}}


class AcquisitionCeilingCommand(_ScopedInstrumentCommandMixin, serializers.ModelSerializer):
    class Meta:
        model = AcquisitionContractCeiling
        fields = [
            "amount_state",
            "maximum_amount",
            "currency",
            "instrument",
            "effective_on",
            "reason",
            "request_key",
        ]
        extra_kwargs = {"request_key": {"validators": []}}


class AcquisitionOperationCommand(serializers.ModelSerializer):
    class Meta:
        model = AcquisitionOperation
        fields = ["status", "effective_on", "reason", "request_key"]
        extra_kwargs = {"request_key": {"validators": []}}


class AcquisitionConsumptionCommand(serializers.ModelSerializer):
    accept = serializers.BooleanField(required=False, default=False)

    class Meta:
        model = AcquisitionConsumption
        fields = [
            "quantity",
            "amount",
            "currency",
            "evidence",
            "effective_on",
            "reason",
            "request_key",
            "accept",
        ]
        extra_kwargs = {"request_key": {"validators": []}}


class AcquisitionAcceptanceCommand(serializers.ModelSerializer):
    receipt = serializers.UUIDField()

    class Meta:
        model = AcquisitionAcceptance
        fields = ["receipt", "evidence", "effective_on", "reason", "request_key"]
        extra_kwargs = {"request_key": {"validators": []}}


class AcquisitionReversalCommand(serializers.Serializer):
    original = serializers.UUIDField()
    effective_on = serializers.DateField()
    reason = serializers.CharField()
    request_key = serializers.UUIDField()


@extend_schema_view(
    list=extend_schema(
        parameters=[
            OpenApiParameter("q", str, description="Description or original item contains"),
            *(OpenApiParameter(key, OpenApiTypes.UUID) for key in ("contract", "action", "need", "lot")),
            OpenApiParameter("view", str),
            OpenApiParameter("history", str, description="1 includes past versions"),
        ]
    )
)
class ItemViewSet(mixins.CreateModelMixin, mixins.UpdateModelMixin, ReadViewSet):
    queryset = AcquisitionItem.objects.all()
    serializer_class = AcquisitionItemSerializer
    analysis_scoped = True  # scoped_items applies the analysis through each item's parent record

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):
            return self.queryset.none()
        queryset = service.scoped_items(self.request.user)
        query = self.request.query_params.get("q", "")
        if query:
            queryset = queryset.filter(
                Q(description__icontains=query)
                | Q(original_item__code__icontains=query)
                | Q(original_item__description__icontains=query)
            )
        for key in ("contract", "action", "need", "lot"):
            if self.request.query_params.get(key):
                queryset = queryset.filter(
                    **{key + "_id": serializers.UUIDField().run_validation(self.request.query_params[key])}
                )
        return (
            run(
                execution.portfolio,
                queryset,
                self.request.query_params.get("view", ""),
                self.request.query_params.get("history") == "1",
                scope=service.scoped_items(self.request.user),
            )
            if self.action == "list"
            else queryset
        )

    @extend_schema(
        responses=dict,
        parameters=[
            OpenApiParameter("view", str),
            OpenApiParameter("history", str, description="1 includes past versions"),
        ],
    )
    @decorators.action(detail=False, methods=["get"], url_path="totals")
    def totals(self, request):
        scoped = run(
            execution.portfolio,
            self.get_queryset(),
            request.query_params.get("view", ""),
            request.query_params.get("history") == "1",
            scope=service.scoped_items(request.user),
        )
        return response.Response(run(execution.totals, scoped))

    def command(self, serializer_type, function, operation):
        item = self.get_object()
        with transaction.atomic():
            run(execution.authorize, self.request.user, item, operation)
        command = serializer_type(data=self.request.data, context={"item": item, "request": self.request})
        command.is_valid(raise_exception=True)
        result = run(function, self.request.user, item, command.validated_data)
        return response.Response({"id": str(result.pk)}, status=201)

    @extend_schema(request=AcquisitionTermsCommand, responses=dict)
    @decorators.action(detail=True, methods=["post"], url_path="supply-terms")
    def supply_terms(self, request, pk=None):
        return self.command(AcquisitionTermsCommand, execution.supply_terms, "terms")

    @extend_schema(request=AcquisitionCeilingCommand, responses=dict)
    @decorators.action(detail=True, methods=["post"], url_path="contract-ceiling")
    def contract_ceiling(self, request, pk=None):
        return self.command(AcquisitionCeilingCommand, execution.contract_ceiling, "terms")

    @extend_schema(request=AcquisitionOperationCommand, responses=dict)
    @decorators.action(detail=True, methods=["post"], url_path="operations")
    def operations(self, request, pk=None):
        return self.command(AcquisitionOperationCommand, execution.operate, "operate")

    @extend_schema(request=AcquisitionConsumptionCommand, responses=dict)
    @decorators.action(detail=True, methods=["post"], url_path="consumptions")
    def consumptions(self, request, pk=None):
        return self.command(AcquisitionConsumptionCommand, execution.consume, "consume")

    @extend_schema(request=AcquisitionAcceptanceCommand, responses=dict)
    @decorators.action(detail=True, methods=["post"], url_path="acceptances")
    def acceptances(self, request, pk=None):
        item = self.get_object()
        with transaction.atomic():
            run(execution.authorize, request.user, item, "accept")
        command = AcquisitionAcceptanceCommand(data=request.data)
        command.is_valid(raise_exception=True)
        values = dict(command.validated_data)
        receipt = get_object_or_404(item.consumptions, pk=values.pop("receipt"))
        result = run(execution.accept, request.user, item, receipt, values)
        return response.Response({"id": str(result.pk)}, status=201)

    @extend_schema(request=AcquisitionReversalCommand, responses=dict)
    @decorators.action(detail=True, methods=["post"], url_path="reversals")
    def reversals(self, request, pk=None):
        item = self.get_object()
        with transaction.atomic():
            run(execution.authorize, request.user, item, "reverse")
        command = AcquisitionReversalCommand(data=request.data)
        command.is_valid(raise_exception=True)
        values = dict(command.validated_data)
        original = get_object_or_404(item.consumptions, pk=values.pop("original"))
        result = run(execution.reverse, request.user, item, original, values)
        return response.Response({"id": str(result.pk)}, status=201)

    @extend_schema(
        responses=dict, parameters=[OpenApiParameter("kind", str, description="consumptions by default")]
    )
    @decorators.action(detail=True, methods=["get"], url_path="execution-history")
    def execution_history(self, request, pk=None):
        item = self.get_object()
        kind = request.query_params.get("kind", "consumptions")
        sources = {
            "consumptions": item.consumptions,
            "acceptances": AcquisitionAcceptance.objects.filter(receipt__item=item),
            "operations": item.operations,
            "supply-terms": item.supply_terms,
        }
        if item.contract_id:
            sources["contract-ceiling"] = item.contract.acquisition_ceilings
        if kind not in sources:
            raise serializers.ValidationError(gettext("Unknown history kind."))
        rows = self.paginate_queryset(sources[kind].order_by("-effective_on", "-created_at", "-pk").values())
        return self.get_paginated_response(
            [
                {key: str(value) if isinstance(value, Decimal) else value for key, value in row.items()}
                for row in rows
            ]
        )


@extend_schema_view(
    list=extend_schema(
        parameters=[
            OpenApiParameter("version", OpenApiTypes.UUID),
            OpenApiParameter("acquisition", OpenApiTypes.UUID),
            OpenApiParameter("result", str),
        ]
    )
)
class CompatibilityViewSet(ReadViewSet):
    queryset = AcquisitionCompatibility.objects.order_by("-updated_at", "pk")
    serializer_class = AcquisitionCompatibilitySerializer

    def get_queryset(self):
        queryset = super().get_queryset().filter(acquisition__in=service.scoped_items(self.request.user))
        for key in ("version", "acquisition", "result"):
            if self.request.query_params.get(key):
                if key == "result":
                    value = self.request.query_params[key]
                    if value not in AcquisitionCompatibility.Result.values:
                        raise serializers.ValidationError(
                            {"result": gettext("Invalid compatibility result.")}
                        )
                    queryset = queryset.filter(result=value)
                else:
                    queryset = queryset.filter(
                        **{key: serializers.UUIDField().run_validation(self.request.query_params[key])}
                    )
        return queryset
