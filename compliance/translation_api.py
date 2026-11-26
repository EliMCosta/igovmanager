"""REST API and MCP-exposed endpoints for local per-instance SCF catalog translations."""

from __future__ import annotations

from django.core.exceptions import ValidationError as DjangoValidationError
from django.db.models import Q, TextField
from django.db.models.functions import Cast
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, extend_schema, extend_schema_view, inline_serializer
from rest_framework import mixins, serializers, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import ValidationError
from rest_framework.pagination import PageNumberPagination
from rest_framework.response import Response

from compliance.models import (
    SCFCatalogTranslation,
    SCFCatalogTranslationKind,
    SCFCatalogTranslationStatus,
)
from compliance.permissions import CatalogTranslationAccessPermission
from compliance.services.scf_translations import (
    MAX_BULK_UPDATE_ITEMS,
    bulk_update_translations,
    filter_translations_for_edition,
    initialize_language_translations,
    json_text_search_q,
    normalize_language_code,
    reset_translation,
    translatable_languages,
    translation_summary,
    update_translation,
)
from core.models import AccessTokenKind


def _translate_validation(exc: DjangoValidationError):
    if hasattr(exc, "message_dict"):
        raise ValidationError(exc.message_dict) from exc
    raise ValidationError(exc.messages) from exc


def _audit_source(request) -> str:
    token = getattr(request, "access_token", None)
    if token is not None and getattr(token, "kind", None) == AccessTokenKind.MCP:
        return "MCP"
    return "API"


class CatalogTranslationPagination(PageNumberPagination):
    page_size = 25
    page_size_query_param = "page_size"
    max_page_size = 100


class CatalogTranslationSerializer(serializers.ModelSerializer):
    updated_by_username = serializers.CharField(source="updated_by.username", read_only=True, allow_null=True)
    source_fields = serializers.JSONField(
        read_only=True,
        help_text="Immutable official SCF English fields for reference.",
    )
    translated_fields = serializers.JSONField(
        required=False,
        help_text=(
            "Editable translated fields matching the keys of source_fields. "
            "Partial updates merge into existing translated_fields."
        ),
    )

    class Meta:
        model = SCFCatalogTranslation
        fields = [
            "id",
            "entity_kind",
            "content_hash",
            "language",
            "status",
            "reference_code",
            "domain_code",
            "latest_edition",
            "source_fields",
            "translated_fields",
            "updated_by",
            "updated_by_username",
            "translated_at",
            "created_at",
            "updated_at",
        ]
        read_only_fields = [
            "id",
            "entity_kind",
            "content_hash",
            "language",
            "reference_code",
            "domain_code",
            "latest_edition",
            "source_fields",
            "updated_by",
            "updated_by_username",
            "translated_at",
            "created_at",
            "updated_at",
        ]


class CatalogTranslationInitializeSerializer(serializers.Serializer):
    language = serializers.CharField(
        help_text="Target non-English system language code (e.g. 'pt-br', 'es')."
    )
    edition = serializers.CharField(
        required=False,
        allow_blank=True,
        default="",
        help_text="Optional SCF edition version (defaults to the active installed edition).",
    )


class CatalogTranslationBulkItemSerializer(serializers.Serializer):
    id = serializers.UUIDField(help_text="UUID of the SCFCatalogTranslation record to update.")
    translated_fields = serializers.JSONField(
        required=False,
        help_text="Partial or full object of translated fields matching source_fields.",
    )
    status = serializers.ChoiceField(
        choices=SCFCatalogTranslationStatus.choices,
        required=False,
        help_text="Optional explicit status ('TRANSLATED' or 'ORIGINAL').",
    )


class CatalogTranslationBulkUpdateSerializer(serializers.Serializer):
    items = CatalogTranslationBulkItemSerializer(
        many=True,
        min_length=1,
        max_length=MAX_BULK_UPDATE_ITEMS,
        help_text=f"List of 1 to {MAX_BULK_UPDATE_ITEMS} translation updates applied atomically.",
    )


@extend_schema_view(
    list=extend_schema(
        summary="List local SCF catalog translations",
        description=(
            "Lists per-instance SCF catalog translation entries. Entries start with the original "
            "English text (status=ORIGINAL) after calling POST initialize/ and can be translated "
            "in place via PATCH /{id}/ or POST bulk-update/."
        ),
        parameters=[
            OpenApiParameter(
                "language",
                OpenApiTypes.STR,
                description="Target language code (e.g. 'pt-br', 'es').",
            ),
            OpenApiParameter(
                "edition",
                OpenApiTypes.STR,
                description="Filter by latest SCF edition version (e.g. '2026.3').",
            ),
            OpenApiParameter(
                "entity_kind",
                OpenApiTypes.STR,
                enum=list(SCFCatalogTranslationKind.values),
                description="Catalog entity type: DOMAIN, CONTROL, OBJECTIVE, RISK, or THREAT.",
            ),
            OpenApiParameter(
                "status",
                OpenApiTypes.STR,
                enum=list(SCFCatalogTranslationStatus.values),
                description="Filter by translation status: ORIGINAL (pending) or TRANSLATED.",
            ),
            OpenApiParameter(
                "domain",
                OpenApiTypes.STR,
                description="Filter by SCF domain code (e.g. 'GOV', 'IAC').",
            ),
            OpenApiParameter(
                "code",
                OpenApiTypes.STR,
                description="Filter by reference code substring (e.g. 'GOV-01', 'R-AC-1').",
            ),
            OpenApiParameter(
                "q",
                OpenApiTypes.STR,
                description="Search across reference code, original English text, and translated text.",
            ),
            OpenApiParameter(
                "page",
                OpenApiTypes.INT,
                description="Page number (1-indexed).",
            ),
            OpenApiParameter(
                "page_size",
                OpenApiTypes.INT,
                description="Items per page (default 25, max 100).",
            ),
        ],
    ),
    retrieve=extend_schema(summary="Retrieve one SCF catalog translation entry"),
    partial_update=extend_schema(summary="Update translated fields for one SCF catalog entry"),
    update=extend_schema(summary="Replace translated fields for one SCF catalog entry"),
)
class CatalogTranslationViewSet(
    mixins.ListModelMixin,
    mixins.RetrieveModelMixin,
    mixins.UpdateModelMixin,
    viewsets.GenericViewSet,
):
    queryset = SCFCatalogTranslation.objects.select_related("updated_by")
    serializer_class = CatalogTranslationSerializer
    permission_classes = [CatalogTranslationAccessPermission]
    pagination_class = CatalogTranslationPagination
    analysis_scoped = True

    def get_queryset(self):
        queryset = SCFCatalogTranslation.objects.select_related("updated_by")
        params = self.request.query_params
        if language := params.get("language"):
            queryset = queryset.filter(language=normalize_language_code(language))
        if edition := params.get("edition"):
            queryset = filter_translations_for_edition(queryset, edition.strip())
        if entity_kind := params.get("entity_kind"):
            queryset = queryset.filter(entity_kind=entity_kind.strip().upper())
        if status_val := params.get("status"):
            queryset = queryset.filter(status=status_val.strip().upper())
        if domain := params.get("domain"):
            queryset = queryset.filter(domain_code=domain.strip().upper())
        if code := params.get("code"):
            queryset = queryset.filter(reference_code__icontains=code.strip())
        if query := (params.get("q") or "").strip():
            queryset = queryset.annotate(
                _source_text=Cast("source_fields", output_field=TextField()),
                _translated_text=Cast("translated_fields", output_field=TextField()),
            ).filter(
                Q(reference_code__icontains=query)
                | Q(domain_code__icontains=query)
                | json_text_search_q("_source_text", query)
                | json_text_search_q("_translated_text", query)
            )
        return queryset

    def perform_update(self, serializer):
        entry = self.get_object()
        try:
            updated = update_translation(
                entry,
                translated_fields=serializer.validated_data.get("translated_fields"),
                status=serializer.validated_data.get("status"),
                actor=self.request.user,
                source=_audit_source(self.request),
            )
        except DjangoValidationError as exc:
            _translate_validation(exc)
        serializer.instance = updated

    @extend_schema(
        summary="Summarize SCF catalog translation coverage",
        parameters=[
            OpenApiParameter("language", OpenApiTypes.STR, description="Optional target language code."),
            OpenApiParameter("edition", OpenApiTypes.STR, description="Optional SCF edition version."),
        ],
        responses=inline_serializer(
            "CatalogTranslationSummaryResponse",
            fields={
                "languages": serializers.ListField(child=serializers.DictField()),
                "available_languages": serializers.ListField(child=serializers.DictField()),
            },
        ),
    )
    @action(detail=False, methods=["get"])
    def summary(self, request):
        language = request.query_params.get("language") or None
        edition = request.query_params.get("edition") or None
        return Response(
            {
                "languages": translation_summary(language=language, edition=edition),
                "available_languages": [
                    {"code": code, "label": label} for code, label in translatable_languages()
                ],
            }
        )

    @extend_schema(
        summary="Initialize translation entries with original English SCF text",
        request=CatalogTranslationInitializeSerializer,
        responses=inline_serializer(
            "CatalogTranslationInitializeResponse",
            fields={
                "language": serializers.CharField(),
                "edition": serializers.CharField(),
                "created": serializers.IntegerField(),
                "refreshed": serializers.IntegerField(),
                "preserved_translated": serializers.IntegerField(),
                "preserved_original": serializers.IntegerField(),
                "total": serializers.IntegerField(),
            },
        ),
    )
    @action(detail=False, methods=["post"])
    def initialize(self, request):
        serializer = CatalogTranslationInitializeSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            result = initialize_language_translations(
                serializer.validated_data["language"],
                edition=serializer.validated_data.get("edition") or None,
                actor=request.user,
                source=_audit_source(request),
            )
        except DjangoValidationError as exc:
            _translate_validation(exc)
        return Response(result)

    @extend_schema(
        summary="Batch-update up to 50 SCF catalog translations",
        request=CatalogTranslationBulkUpdateSerializer,
        responses=inline_serializer(
            "CatalogTranslationBulkUpdateResponse",
            fields={
                "updated": serializers.IntegerField(),
                "ids": serializers.ListField(child=serializers.CharField()),
            },
        ),
    )
    @action(detail=False, methods=["post"], url_path="bulk-update")
    def bulk_update(self, request):
        serializer = CatalogTranslationBulkUpdateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        raw_items = [
            {
                "id": str(item["id"]),
                **({"translated_fields": item["translated_fields"]} if "translated_fields" in item else {}),
                **({"status": item["status"]} if "status" in item else {}),
            }
            for item in serializer.validated_data["items"]
        ]
        try:
            result = bulk_update_translations(
                raw_items,
                actor=request.user,
                source=_audit_source(request),
            )
        except DjangoValidationError as exc:
            _translate_validation(exc)
        return Response(result)

    @extend_schema(
        summary="Restore one SCF catalog translation back to original English",
        request=None,
        responses=CatalogTranslationSerializer,
    )
    @action(detail=True, methods=["post"])
    def reset(self, request, pk=None):
        entry = self.get_object()
        updated = reset_translation(
            entry,
            actor=request.user,
            source=_audit_source(request),
        )
        return Response(self.get_serializer(updated).data)
