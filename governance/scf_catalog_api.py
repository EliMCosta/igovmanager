from django.utils.translation import gettext
from drf_spectacular.utils import OpenApiParameter, extend_schema, extend_schema_view
from rest_framework import decorators, response, serializers, viewsets

from compliance.models import SCFRiskCatalogEntry, SCFThreatCatalogEntry
from compliance.services.scf_references import RATINGS, entries, entry_controls, link_controls
from core.api import navigation_read


class SCFReferenceSerializer(serializers.ModelSerializer):
    edition = serializers.CharField(source="edition.version", read_only=True)
    source = serializers.SerializerMethodField()

    def get_source(self, entry) -> dict[str, str]:
        return {
            "copyright": "Secure Controls Framework Council, LLC",
            "url": "https://securecontrolsframework.com/",
            "license": "CC BY-ND 4.0",
            "license_url": "https://creativecommons.org/licenses/by-nd/4.0/",
            "sha256": entry.edition.source_hash,
        }

    class Meta:
        model = SCFRiskCatalogEntry
        fields = [
            "id",
            "edition",
            "code",
            "grouping",
            "title",
            "description",
            "old_code",
            "nist_function",
            "materiality",
            "source_row",
            "source",
        ]
        read_only_fields = fields


class SCFThreatReferenceSerializer(SCFReferenceSerializer):
    class Meta(SCFReferenceSerializer.Meta):
        model = SCFThreatCatalogEntry


class SourceControlSerializer(serializers.Serializer):
    code = serializers.CharField()
    title = serializers.CharField()
    likelihood = serializers.ChoiceField(choices=RATINGS)
    control_id = serializers.UUIDField(allow_null=True)
    url = serializers.CharField(allow_blank=True)


@extend_schema_view(
    list=extend_schema(
        parameters=[
            OpenApiParameter("edition", str),
            OpenApiParameter("grouping", str),
            OpenApiParameter("q", str),
        ]
    )
)
class SCFRiskCatalogViewSet(viewsets.ReadOnlyModelViewSet):
    permission_classes = [navigation_read("risks")]
    serializer_class = SCFReferenceSerializer
    queryset = SCFRiskCatalogEntry.objects.all()
    kind = "risks"

    def get_queryset(self):
        return entries(self.kind, self.request.query_params)

    @extend_schema(
        parameters=[OpenApiParameter("likelihood", str, enum=RATINGS)],
        responses=SourceControlSerializer(many=True),
    )
    @decorators.action(detail=True, methods=["get"])
    def controls(self, request, pk=None):
        entry = self.get_object()
        likelihood = request.query_params.get("likelihood", "")
        if likelihood and likelihood not in RATINGS:
            raise serializers.ValidationError({"likelihood": gettext("Choose Likely, Possible or Unlikely.")})
        rows = entry_controls(entry, likelihood)
        page = self.paginate_queryset(rows)
        rows = link_controls(page if page is not None else rows, entry.edition, request)
        data = SourceControlSerializer(rows, many=True).data
        return self.get_paginated_response(data) if page is not None else response.Response(data)


class SCFThreatCatalogViewSet(SCFRiskCatalogViewSet):
    queryset = SCFThreatCatalogEntry.objects.all()
    serializer_class = SCFThreatReferenceSerializer
    kind = "threats"
