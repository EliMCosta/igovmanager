"""REST interfaces shared with the release management screens."""

import hashlib
from pathlib import Path

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import transaction
from django.db.models import Q
from django.http import FileResponse
from django.shortcuts import get_object_or_404
from django.utils.translation import gettext
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import mixins, serializers, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from core.models import OrganizationUnit, RoleAssignment
from core.semver_api import SemVerSerializerMixin
from governance.release_models import (
    TARGET_FIELDS,
    DeploymentState,
    DeploymentTarget,
    ItemVersion,
    Release,
    ReleaseItem,
    ReleaseStage,
    StageItem,
    TechnicalDocument,
    VersionDependency,
)
from governance.services import releases as services
from integrations.release_models import ReleaseExecution, ReleaseExecutor
from work.release_models import ReleaseDelivery, VersionProject
from work.serializers import ProjectSerializer

MODEL_CAPABILITIES = {
    ItemVersion: services.VERSION_CAP,
    VersionDependency: services.VERSION_CAP,
    TechnicalDocument: services.DOCUMENT_CAP,
    Release: services.RELEASE_CAP,
    ReleaseItem: services.RELEASE_CAP,
    ReleaseStage: services.RELEASE_CAP,
    StageItem: services.RELEASE_CAP,
    DeploymentTarget: services.RELEASE_CAP,
    DeploymentState: services.EXECUTE_CAP,
    ReleaseExecutor: services.EXECUTOR_CAP,
    ReleaseExecution: services.EXECUTE_CAP,
    VersionProject: services.VERSION_CAP,
    ReleaseDelivery: services.VERSION_CAP,
}


def authorized(actor, model):
    from core.unit_scope import authorization_only

    with authorization_only(actor):
        return scoped(actor, model)


def scoped(actor, model):
    from core.permissions import (
        apply_active_unit_scope,
        authorized_queryset,
        has_action_capability,
    )
    from governance.models import (
        GuidingDocument,
        GuidingDocumentRevision,
        InstitutionalObjective,
        TopologyNode,
    )
    from governance.services.topology import scoped_topology_nodes
    from work.models import Project, Task
    from work.permissions import project_queryset_for_user, task_queryset_for_user

    if model is ReleaseExecutor:
        # Pickers follow the read grant; integration administrators also list what they configure.
        readable = (
            services.visible(actor, model, services.EXECUTOR_CAP)
            if has_action_capability(actor, services.EXECUTOR_CAP, "read")
            else model.objects.none()
        )
        configurable = services.configurable_executor_units_q(actor, "update", "unit_id")
        return apply_active_unit_scope(
            model.objects.filter(Q(pk__in=readable.values("pk")) | configurable), actor
        )
    if model in MODEL_CAPABILITIES and not has_action_capability(actor, MODEL_CAPABILITIES[model], "read"):
        return model.objects.none()
    if model is get_user_model():
        return model.objects.filter(is_active=True, pk__in=RoleAssignment.objects.values("user_id"))
    if model is OrganizationUnit:
        from core.permissions import globally_scoped, permitted_unit_ids

        caps = tuple(cap.rsplit(".", 1)[0] + ".read" for cap in MODEL_CAPABILITIES.values())
        return (
            model.objects.all()
            if globally_scoped(actor, caps)
            else model.objects.filter(pk__in=permitted_unit_ids(actor, caps))
        )
    if model is ItemVersion:
        return services.visible_versions(actor)
    if model is Release:
        visible = services.visible(actor, model, services.RELEASE_CAP)
        return visible.exclude(
            items__version__in=ItemVersion.objects.exclude(pk__in=authorized(actor, ItemVersion))
        )
    if model is ReleaseItem:
        return model.objects.filter(release__in=scoped(actor, Release))
    if model is ReleaseStage:
        return model.objects.filter(release__in=scoped(actor, Release))
    if model is StageItem:
        return model.objects.filter(stage__in=scoped(actor, ReleaseStage))
    if model is VersionDependency:
        return model.objects.filter(
            source__in=scoped(actor, ItemVersion), accepted_version__in=authorized(actor, ItemVersion)
        )
    if model is VersionProject:
        return model.objects.filter(
            version__in=scoped(actor, ItemVersion), project__in=project_queryset_for_user(actor)
        )
    if model is ReleaseDelivery:
        return model.objects.filter(
            contribution__in=scoped(actor, VersionProject), task__in=task_queryset_for_user(actor)
        ).filter(Q(stage__isnull=True) | Q(stage__in=scoped(actor, ReleaseStage)))
    if model is DeploymentState:
        return (
            services.visible(actor, model, services.EXECUTE_CAP, field="target_environment__unit_id")
            .filter(target_environment__in=scoped(actor, DeploymentTarget))
            .filter(Q(installed__isnull=True) | Q(installed__in=authorized(actor, ItemVersion)))
            .filter(Q(available__isnull=True) | Q(available__in=authorized(actor, ItemVersion)))
        )
    if model is ReleaseExecution:
        return services.visible(actor, model, services.EXECUTE_CAP, field="stage__release__unit_id").filter(
            stage__in=scoped(actor, ReleaseStage)
        )
    if model is Project:
        return project_queryset_for_user(actor)
    if model is TopologyNode:
        return scoped_topology_nodes(actor)
    if model is Task:
        return task_queryset_for_user(actor)
    if model is GuidingDocument:
        from governance.services.scoped_records import scoped_governance_records

        return scoped_governance_records(model.objects.all(), actor)
    if model in {GuidingDocumentRevision, InstitutionalObjective}:
        return model.objects.filter(document__in=scoped(actor, GuidingDocument))
    if model in MODEL_CAPABILITIES:
        return services.visible(actor, model, MODEL_CAPABILITIES[model])
    if model._meta.label_lower == "compliance.evidenceartifact":
        from compliance.permissions import scoped_evidence

        return scoped_evidence(actor)
    if model._meta.label_lower == "compliance.programcontrol":
        from compliance.permissions import scoped_programs

        return model.objects.filter(baseline__program__in=scoped_programs(actor))
    return authorized_queryset(model.objects.all(), actor)


def run(fn, **kwargs):
    try:
        return fn(**kwargs)
    except DjangoValidationError as exc:
        raise ValidationError(exc.message_dict if hasattr(exc, "message_dict") else exc.messages) from exc


class ScopedSerializer(SemVerSerializerMixin, serializers.ModelSerializer):
    def get_fields(self):
        fields = super().get_fields()
        request = self.context.get("request")
        for name, field in fields.items():
            relation = getattr(field, "child_relation", field)
            if getattr(relation, "queryset", None) is not None:
                relation.queryset = (
                    authorized(request.user, relation.queryset.model)
                    if request and request.user.is_authenticated
                    else relation.queryset.none()
                )
                if (
                    name == "unit"
                    and self.Meta.model is ReleaseExecutor
                    and request
                    and request.user.is_authenticated
                ):
                    # Integration administrators also place executors in the units they configure.
                    relation.queryset |= relation.queryset.model.objects.filter(
                        services.configurable_executor_units_q(request.user, "update", "pk")
                    )
        return fields

    def to_representation(self, instance):
        data = super().to_representation(instance)
        request = self.context.get("request")
        if not request:
            return data
        for field in instance._meta.get_fields():
            if not field.is_relation or field.name not in data:
                continue
            related = getattr(instance, field.name)
            permitted = authorized(request.user, field.related_model)
            if field.many_to_many:
                data[field.name] = [
                    str(pk)
                    for pk in related.filter(pk__in=permitted.values("pk")).values_list("pk", flat=True)
                ]
            elif related is not None and not permitted.filter(pk=related.pk).exists():
                data[field.name] = None
        return data


def model_serializer(name, model, fields, readonly=()):
    meta = type(
        "Meta",
        (),
        {
            "model": model,
            "fields": fields,
            "read_only_fields": ["id", "created_at", "updated_at", *readonly],
            "extra_kwargs": {"secret": {"write_only": True}} if model is ReleaseExecutor else {},
        },
    )
    return type(name, (ScopedSerializer,), {"Meta": meta, "__module__": __name__})


_BaseVersionSerializer = model_serializer(
    "VersionSerializer",
    ItemVersion,
    [
        "id",
        *TARGET_FIELDS,
        "label",
        "legacy_label",
        "unit",
        "owner",
        "origin",
        "content",
        "notes",
        "state",
        "guiding_revision",
        "url",
        "original_name",
        "sha256",
        "size",
        "approved_by",
        "approved_at",
        "created_by",
        "created_at",
    ],
    [
        "legacy_label",
        "unit",
        "owner",
        "state",
        "original_name",
        "sha256",
        "size",
        "approved_by",
        "approved_at",
        "created_by",
    ],
)


class VersionCreateSerializer(_BaseVersionSerializer):
    def validate(self, attrs):
        from governance.models import GuidingDocumentRevisionState

        attrs = super().validate(attrs)
        targets = [
            field
            for field in TARGET_FIELDS
            if (attrs.get(field) if field in attrs else getattr(self.instance, field, None)) is not None
        ]
        if len(targets) != 1:
            raise ValidationError(gettext("Select exactly one item from the catalog."))
        if self.instance is not None:
            for field in TARGET_FIELDS:
                if field in attrs and attrs[field] != getattr(self.instance, field, None):
                    raise ValidationError({field: gettext("Version item and identifier are immutable.")})
        if self.instance is None and attrs.get("process") is not None:
            raise ValidationError(
                {"process": gettext("A process version comes from the approval of its TO BE model.")}
            )
        doc = (
            attrs.get("guiding_document")
            if "guiding_document" in attrs
            else getattr(self.instance, "guiding_document", None)
        )
        rev = (
            attrs.get("guiding_revision")
            if "guiding_revision" in attrs
            else getattr(self.instance, "guiding_revision", None)
        )
        if bool(doc) != bool(rev):
            raise ValidationError(
                {"guiding_revision": gettext("Guiding document requires the original revision.")}
            )
        if doc is not None and rev is not None:
            if rev.document_id != doc.pk:
                raise ValidationError(
                    {"guiding_revision": gettext("The revision belongs to another document.")}
                )
            if (
                self.instance is None or "guiding_revision" in attrs
            ) and rev.state != GuidingDocumentRevisionState.APPROVED:
                raise ValidationError(
                    {
                        "guiding_revision": gettext(
                            "The guiding review must be approved and correspond to the content."
                        )
                    }
                )
        return attrs


VersionSerializer = VersionCreateSerializer
DependencySerializer = model_serializer(
    "VersionDependencySerializer", VersionDependency, ["id", "source", "accepted_version", "relation"]
)
DocumentSerializer = model_serializer(
    "DocumentSerializer", TechnicalDocument, ["id", "code", "title", "description", "unit", "owner"]
)
ReleaseSerializer = model_serializer(
    "ReleaseSerializer",
    Release,
    [
        "id",
        "code",
        "title",
        "unit",
        "owner",
        "justification",
        "notes",
        "acceptance_criteria",
        "communication",
        "deployment_plan",
        "rollback_plan",
        "state",
        "risks",
        "contracts",
        "continuity_plans",
        "evidence",
        "approved_by",
        "approved_at",
        "completed_at",
        "created_at",
    ],
    ["state", "approved_by", "approved_at", "completed_at"],
)
ReleaseItemSerializer = model_serializer("ReleaseItemSerializer", ReleaseItem, ["id", "release", "version"])
StageSerializer = model_serializer(
    "StageSerializer",
    ReleaseStage,
    [
        "id",
        "release",
        "position",
        "title",
        "target",
        "executor",
        "change",
        "planned_start",
        "planned_end",
        "required",
        "acceptance_owner",
        "activation_required",
        "support_changed",
        "support_instructions",
        "functional_accepted_at",
        "state",
        "actual_start",
        "actual_end",
        "accepted_by",
        "accepted_at",
        "acceptance_notes",
        "blocker",
    ],
    [
        "state",
        "actual_start",
        "actual_end",
        "accepted_by",
        "accepted_at",
        "acceptance_notes",
        "blocker",
        "functional_accepted_at",
    ],
)
StageItemSerializer = model_serializer("StageItemSerializer", StageItem, ["id", "stage", "item"])
TargetSerializer = model_serializer(
    "TargetSerializer", DeploymentTarget, ["id", "unit", "environment", "audience"]
)
StateSerializer = model_serializer(
    "StateSerializer",
    DeploymentState,
    [
        "id",
        *TARGET_FIELDS,
        "target_environment",
        "installed",
        "available",
        "confirmed_at",
        "confirmed_by",
        "confirmation_notes",
    ],
    [
        *TARGET_FIELDS,
        "target_environment",
        "installed",
        "available",
        "confirmed_at",
        "confirmed_by",
        "confirmation_notes",
    ],
)
ExecutorSerializer = model_serializer(
    "ExecutorSerializer",
    ReleaseExecutor,
    [
        "id",
        "name",
        "unit",
        "manual",
        "endpoint",
        "secret",
        "enabled",
        "timeout_minutes",
        "protocol_version",
        "supports_activation",
    ],
)
ExecutionSerializer = model_serializer(
    "ExecutionSerializer",
    ReleaseExecution,
    [
        "id",
        "stage",
        "executor",
        "action",
        "state",
        "requested_by",
        "result",
        "dispatched_at",
        "deadline",
        "completed_at",
        "error",
    ],
    [
        "stage",
        "executor",
        "action",
        "state",
        "requested_by",
        "result",
        "dispatched_at",
        "deadline",
        "completed_at",
        "error",
    ],
)
ContributionSerializer = model_serializer(
    "ContributionSerializer", VersionProject, ["id", "version", "project"]
)
DeliverySerializer = model_serializer(
    "DeliverySerializer",
    ReleaseDelivery,
    ["id", "contribution", "task", "stage", "required", "accepted_by", "accepted_at", "acceptance_notes"],
    ["accepted_by", "accepted_at", "acceptance_notes"],
)


class NotesSerializer(serializers.Serializer):
    notes = serializers.CharField()


class ReassignOwnerSerializer(serializers.Serializer):
    assignee = serializers.PrimaryKeyRelatedField(queryset=get_user_model().objects.filter(is_active=True))
    reason = serializers.CharField(allow_blank=True, default="")


class ConfirmResultSerializer(serializers.Serializer):
    status = serializers.ChoiceField(choices=["SUCCEEDED", "FAILED"])
    notes = serializers.CharField(required=False, allow_blank=True, default="")
    performed_by = serializers.CharField(required=False, allow_blank=True, default="", max_length=200)
    performed_at = serializers.DateTimeField(required=False, allow_null=True)


class ObjectNotesSerializer(NotesSerializer):
    version = serializers.UUIDField()


class ArtifactSerializer(serializers.Serializer):
    file = serializers.FileField()


class ReadinessSerializer(serializers.Serializer):
    ready = serializers.BooleanField()
    blockers = serializers.ListField(child=serializers.CharField())


class GraphSerializer(serializers.Serializer):
    nodes = serializers.ListField(child=serializers.DictField())
    edges = serializers.ListField(child=serializers.DictField())


class VersionComparisonSerializer(serializers.Serializer):
    content = serializers.DictField()
    dependencies = serializers.DictField()


def unit_of(record):
    if hasattr(record, "unit_id"):
        return record.unit_id
    for name in ("release", "stage", "source", "version", "contribution", "target_environment"):
        if (parent := getattr(record, name, None)) is not None:
            return unit_of(parent)
    raise ValidationError(gettext("Could not determine the scope of the record."))


class ReleaseResourceViewSet(
    mixins.ListModelMixin,
    mixins.RetrieveModelMixin,
    mixins.CreateModelMixin,
    mixins.UpdateModelMixin,
    viewsets.GenericViewSet,
):
    permission_classes = [IsAuthenticated]

    def get_queryset(self):
        model = self.serializer_class.Meta.model
        if getattr(self, "swagger_fake_view", False):
            return model.objects.none()
        return scoped(self.request.user, model).order_by(*(model._meta.ordering or ["-created_at"]), "pk")

    @transaction.atomic
    def save_record(self, serializer, *, creating):
        from work.catalog_links import lock_catalog_links

        lock_catalog_links()
        model = serializer.Meta.model
        values = serializer.validated_data.copy()
        relations = {key: values.pop(key) for key in list(values) if model._meta.get_field(key).many_to_many}
        instance = model(**values) if creating else self.get_object()
        old_unit = unit_of(instance)
        old_project = None
        if not creating and model in {VersionProject, ReleaseDelivery}:
            old_project = instance.project if model is VersionProject else instance.contribution.project
        if not creating and model is ReleaseExecutor:
            will_be_manual = values.get("manual", instance.manual)
            endpoint_changed = "endpoint" in values and values["endpoint"] != instance.endpoint
            switching_to_automated = instance.manual and not will_be_manual
            if not will_be_manual and not values.get("secret"):
                if endpoint_changed or switching_to_automated:
                    raise ValidationError(
                        {"secret": gettext("Provide a new secret when changing the executor endpoint.")}
                    )
                values["secret"] = instance.secret
        if not creating and model is ReleaseStage and instance.change_id:
            from governance.models import ChangeAssessment

            if not authorized(self.request.user, ChangeAssessment).filter(pk=instance.change_id).exists():
                if (
                    "change" in values
                    and values["change"] is not None
                    and values["change"].pk != instance.change_id
                ):
                    raise PermissionDenied(gettext("The linked change is outside your scope."))
                values["change"] = instance.change
        for key, value in values.items():
            setattr(instance, key, value)
        if (
            model is ItemVersion
            and not creating
            and "guiding_revision" in values
            and "content" not in values
            and instance.guiding_revision is not None
        ):
            from core.audit import json_value

            instance.content = json_value(
                {
                    "title": instance.guiding_revision.title,
                    "summary": instance.guiding_revision.summary,
                }
            )
        capability = MODEL_CAPABILITIES[model]
        for unit_id in {old_unit, unit_of(instance)}:
            services.require(self.request.user, capability, "create" if creating else "update", unit_id)
        if model in {VersionProject, ReleaseDelivery}:
            from work.permissions import can_manage_project

            project = instance.project if model is VersionProject else instance.contribution.project
            for target_project in {p for p in (old_project, project) if p is not None}:
                if not can_manage_project(self.request.user, target_project):
                    raise PermissionDenied(gettext("It is necessary to manage the contributing project."))
        if model is VersionProject and creating:
            from work.catalog_links import link_version

            instance = link_version(
                actor=self.request.user, project=instance.project, version=instance.version
            )
        else:
            instance.save()
        for key, rows in relations.items():
            manager = getattr(instance, key)
            if not creating:
                permitted = authorized(self.request.user, model._meta.get_field(key).related_model)
                hidden = list(manager.exclude(pk__in=permitted.values("pk")))
                rows = [*rows, *hidden]
            manager.set(rows)
        serializer.instance = instance
        if model in {Release, ReleaseStage}:
            services.hand_off_release_approval(
                instance if model is Release else instance.release, self.request.user
            )

    def perform_create(self, serializer):
        run(self.save_record, serializer=serializer, creating=True)

    def perform_update(self, serializer):
        run(self.save_record, serializer=serializer, creating=False)


class VersionViewSet(ReleaseResourceViewSet):
    serializer_class = VersionSerializer

    def perform_create(self, serializer):
        values = serializer.validated_data.copy()
        targets = [values.pop(field) for field in TARGET_FIELDS if values.get(field)]
        if len(targets) != 1:
            raise ValidationError(gettext("Select exactly one item from the catalog."))
        values = {key: value for key, value in values.items() if key not in TARGET_FIELDS}
        url = values.pop("url", "")
        with transaction.atomic():
            version = run(services.create_version, actor=self.request.user, target=targets[0], **values)
            version.url = url
            run(version.save)
            serializer.instance = version

    @extend_schema(request=ProjectSerializer, responses={201: ProjectSerializer})
    @action(detail=True, methods=["post"], url_path="create-project")
    def create_project(self, request, pk=None):
        from work.services import create_project

        version = self.get_object()
        services.require_version(request.user, version, "update")
        serializer = ProjectSerializer(data=request.data, context={"request": request})
        serializer.is_valid(raise_exception=True)
        with transaction.atomic():
            project = run(create_project, actor=request.user, **serializer.validated_data)
            from work.catalog_links import link_version

            link_version(actor=request.user, version=version, project=project)
        return Response(ProjectSerializer(project, context={"request": request}).data, status=201)

    @extend_schema(request=None, responses=VersionSerializer)
    @action(detail=True, methods=["post"])
    def approve(self, request, pk=None):
        version = run(services.approve_version, actor=request.user, version=self.get_object())
        return Response(self.get_serializer(version).data)

    @extend_schema(request=None, responses=VersionSerializer)
    @action(detail=True, methods=["post"])
    def retire(self, request, pk=None):
        version = run(services.retire_version, actor=request.user, version=self.get_object())
        return Response(self.get_serializer(version).data)

    @extend_schema(request=ArtifactSerializer, responses=VersionSerializer)
    @action(detail=True, methods=["post"])
    def artifact(self, request, pk=None):
        version = self.get_object()
        upload = ArtifactSerializer(data=request.data)
        upload.is_valid(raise_exception=True)
        version = run(
            upload_artifact, actor=request.user, version=version, upload=upload.validated_data["file"]
        )
        return Response(self.get_serializer(version).data)

    @extend_schema(responses={(200, "application/octet-stream"): bytes})
    @action(detail=True, methods=["get"])
    def download(self, request, pk=None):
        version = self.get_object()
        services.require_version(request.user, version, "export")
        if not version.file:
            raise ValidationError(gettext("This version has no file."))
        from governance.services.artifacts import verified_artifact

        response = FileResponse(
            run(verified_artifact, version=version, actor=request.user, request=request),
            as_attachment=True,
            filename=version.original_name or Path(version.file.name).name or "artifact",
            content_type="application/octet-stream",
        )
        response["X-Content-Type-Options"] = "nosniff"
        response["Cache-Control"] = "private, no-store"
        return response

    @extend_schema(responses=GraphSerializer)
    @action(detail=True, methods=["get"])
    def graph(self, request, pk=None):
        return Response(services.version_graph(actor=request.user, version=self.get_object()))

    @extend_schema(
        responses=VersionComparisonSerializer, parameters=[OpenApiParameter("other", OpenApiTypes.UUID)]
    )
    @action(detail=True, methods=["get"])
    def compare(self, request, pk=None):
        current = self.get_object()
        other = get_object_or_404(self.get_queryset(), pk=request.query_params.get("other"))
        if current.target_key != other.target_key:
            raise ValidationError(gettext("Compare versions of the same item."))
        context = self.get_serializer_context()
        return Response(
            {
                "content": {
                    key: {"before": other.content[key], "after": value}
                    for key, value in current.content.items()
                    if value != other.content[key]
                },
                "dependencies": {
                    "before": DependencySerializer(
                        scoped(request.user, VersionDependency).filter(source=other),
                        many=True,
                        context=context,
                    ).data,
                    "after": DependencySerializer(
                        scoped(request.user, VersionDependency).filter(source=current),
                        many=True,
                        context=context,
                    ).data,
                },
            }
        )


@transaction.atomic
def upload_artifact(*, actor, version, upload):
    services.lock_releases()
    version = ItemVersion.objects.select_for_update().get(pk=version.pk)
    services.require_version(actor, version, "update")
    if version.state != "DRAFT" or version.guiding_document_id:
        raise DjangoValidationError(
            gettext("Attach files only to editable versions; guiding documents use their document module.")
        )
    if not 0 < upload.size <= 25 * 1024 * 1024:
        raise DjangoValidationError(gettext("The file must be up to 25 MB and not empty."))
    digest = hashlib.sha256()
    for chunk in upload.chunks():
        digest.update(chunk)
    upload.seek(0)
    version.file, version.url = upload, ""
    version.original_name = Path(upload.name).name
    version.size, version.sha256 = upload.size, digest.hexdigest()
    version.save()
    return version


class DependencyViewSet(ReleaseResourceViewSet, mixins.DestroyModelMixin):
    serializer_class = DependencySerializer

    @transaction.atomic
    def perform_destroy(self, instance):
        services.lock_releases()
        services.require_version(self.request.user, instance.source, "update")
        run(instance.delete)


class TechnicalDocumentViewSet(ReleaseResourceViewSet):
    serializer_class = DocumentSerializer


class ReleaseViewSet(ReleaseResourceViewSet):
    serializer_class = ReleaseSerializer

    @extend_schema(request=NotesSerializer, responses=ReleaseSerializer)
    @action(detail=True, methods=["post"])
    def close(self, request, pk=None):
        data = NotesSerializer(data=request.data)
        data.is_valid(raise_exception=True)
        record = run(
            services.close_release, actor=request.user, release=self.get_object(), **data.validated_data
        )
        return Response(self.get_serializer(record).data)

    @extend_schema(request=None, responses=ReleaseSerializer)
    @action(detail=True, methods=["post"])
    def approve(self, request, pk=None):
        record = run(services.approve_release, actor=request.user, release=self.get_object())
        return Response(self.get_serializer(record).data)

    @extend_schema(request=NotesSerializer, responses=ReleaseSerializer)
    @action(detail=True, methods=["post"])
    def replan(self, request, pk=None):
        data = NotesSerializer(data=request.data)
        data.is_valid(raise_exception=True)
        record = run(
            services.replan_release, actor=request.user, release=self.get_object(), **data.validated_data
        )
        return Response(self.get_serializer(record).data)

    @extend_schema(request=NotesSerializer, responses=ReleaseSerializer)
    @action(detail=True, methods=["post"])
    def cancel(self, request, pk=None):
        data = NotesSerializer(data=request.data)
        data.is_valid(raise_exception=True)
        record = run(
            services.cancel_release, actor=request.user, release=self.get_object(), **data.validated_data
        )
        return Response(self.get_serializer(record).data)

    @extend_schema(request=ReassignOwnerSerializer, responses=ReleaseSerializer)
    @action(detail=True, methods=["post"], url_path="reassign-owner")
    def reassign_owner(self, request, pk=None):
        release = self.get_object()
        services.require(request.user, services.RELEASE_CAP, "reassign", release.unit_id)
        data = ReassignOwnerSerializer(data=request.data)
        data.is_valid(raise_exception=True)
        record = run(
            services.reassign_release_owner,
            release=release,
            actor=request.user,
            assignee=data.validated_data["assignee"],
            reason=data.validated_data.get("reason", ""),
        )
        return Response(self.get_serializer(record).data)


class ReleaseItemViewSet(ReleaseResourceViewSet):
    serializer_class = ReleaseItemSerializer


class ReleaseStageViewSet(ReleaseResourceViewSet):
    serializer_class = StageSerializer

    @extend_schema(responses=ReadinessSerializer)
    @action(detail=True, methods=["get"])
    def readiness(self, request, pk=None):
        report = run(services.readiness, stage=self.get_object(), actor=request.user)
        return Response({"ready": report["ready"], "blockers": report["blockers"]})

    @extend_schema(responses=GraphSerializer)
    @action(detail=True, methods=["get"])
    def graph(self, request, pk=None):
        return Response(services.version_graph(actor=request.user, stage=self.get_object()))

    @extend_schema(request=None, responses=ExecutionSerializer)
    @action(detail=True, methods=["post"])
    def execute(self, request, pk=None):
        result = run(services.start_execution, actor=request.user, stage=self.get_object())
        return Response(ExecutionSerializer(result, context=self.get_serializer_context()).data, status=202)

    @extend_schema(request=NotesSerializer, responses=ExecutionSerializer)
    @action(detail=True, methods=["post"])
    def activate(self, request, pk=None):
        data = NotesSerializer(data=request.data)
        data.is_valid(raise_exception=True)
        result = run(
            services.start_execution,
            actor=request.user,
            stage=self.get_object(),
            action="ACTIVATE",
            **data.validated_data,
        )
        return Response(ExecutionSerializer(result, context=self.get_serializer_context()).data, status=202)

    @extend_schema(request=NotesSerializer, responses=ExecutionSerializer)
    @action(detail=True, methods=["post"])
    def deactivate(self, request, pk=None):
        data = NotesSerializer(data=request.data)
        data.is_valid(raise_exception=True)
        result = run(
            services.start_execution,
            actor=request.user,
            stage=self.get_object(),
            action="DEACTIVATE",
            **data.validated_data,
        )
        return Response(ExecutionSerializer(result, context=self.get_serializer_context()).data, status=202)

    @extend_schema(request=NotesSerializer, responses=ExecutionSerializer)
    @action(detail=True, methods=["post"])
    def rollback(self, request, pk=None):
        data = NotesSerializer(data=request.data)
        data.is_valid(raise_exception=True)
        result = run(
            services.start_execution,
            actor=request.user,
            stage=self.get_object(),
            action="ROLLBACK",
            **data.validated_data,
        )
        return Response(ExecutionSerializer(result, context=self.get_serializer_context()).data, status=202)

    @extend_schema(request=NotesSerializer, responses=StageSerializer)
    @action(detail=True, methods=["post"])
    def accept(self, request, pk=None):
        data = NotesSerializer(data=request.data)
        data.is_valid(raise_exception=True)
        result = run(
            services.accept_stage, actor=request.user, stage=self.get_object(), **data.validated_data
        )
        return Response(self.get_serializer(result).data)

    @extend_schema(request=ConfirmResultSerializer, responses=StageSerializer)
    @action(detail=True, methods=["post"], url_path="confirm-result")
    def confirm_result(self, request, pk=None):
        from core.permissions import has_action_capability
        from integrations.release_transport import resolve_execution

        stage = self.get_object()
        unit_id = str(stage.release.unit_id)
        if not (
            has_action_capability(request.user, services.EXECUTE_CAP, "execute", unit_id=unit_id)
            or has_action_capability(request.user, services.ROLLBACK_CAP, "execute", unit_id=unit_id)
        ):
            raise PermissionDenied
        data = ConfirmResultSerializer(data=request.data)
        data.is_valid(raise_exception=True)
        run(resolve_execution, actor=request.user, stage=stage, **data.validated_data)
        stage.refresh_from_db()
        return Response(self.get_serializer(stage).data)


class StageItemViewSet(ReleaseResourceViewSet):
    serializer_class = StageItemSerializer


class DeploymentTargetViewSet(ReleaseResourceViewSet):
    serializer_class = TargetSerializer

    @extend_schema(request=ObjectNotesSerializer, responses=StateSerializer)
    @action(detail=True, methods=["post"])
    def confirm(self, request, pk=None):
        target = self.get_object()
        services.require(request.user, services.EXECUTE_CAP, "execute", target.unit_id)
        data = ObjectNotesSerializer(data=request.data)
        data.is_valid(raise_exception=True)
        version = get_object_or_404(scoped(request.user, ItemVersion), pk=data.validated_data["version"])
        result = run(
            services.confirm_baseline,
            actor=request.user,
            target=target,
            version=version,
            notes=data.validated_data["notes"],
        )
        return Response(StateSerializer(result, context=self.get_serializer_context()).data)

    @extend_schema(responses=GraphSerializer)
    @action(detail=True, methods=["get"])
    def graph(self, request, pk=None):
        return Response(services.version_graph(actor=request.user, target=self.get_object()))


class DestinationFilterSerializer(serializers.Serializer):
    environment = serializers.ChoiceField(choices=DeploymentTarget.Environment.choices, default="PRODUCTION")
    audience = serializers.CharField(default="General", max_length=120)
    all_destinations = serializers.BooleanField(default=False)


class DeploymentStateViewSet(viewsets.ReadOnlyModelViewSet):
    permission_classes = [IsAuthenticated]
    serializer_class = StateSerializer

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):
            return self.serializer_class.Meta.model.objects.none()
        rows = scoped(self.request.user, self.serializer_class.Meta.model).order_by("-created_at", "pk")
        if self.serializer_class is StateSerializer and self.action == "list":
            filters = DestinationFilterSerializer(data=self.request.query_params)
            filters.is_valid(raise_exception=True)
            values = filters.validated_data
            if not values["all_destinations"]:
                rows = rows.filter(
                    target_environment__environment=values["environment"],
                )
                if "audience" in self.request.query_params:
                    rows = rows.filter(target_environment__audience=values["audience"])
                else:
                    rows = rows.filter(target_environment__audience__in=DeploymentTarget.GENERAL_AUDIENCES)
        return rows

    @extend_schema(parameters=[DestinationFilterSerializer])
    def list(self, request, *args, **kwargs):
        return super().list(request, *args, **kwargs)


class ReleaseExecutionViewSet(DeploymentStateViewSet):
    serializer_class = ExecutionSerializer

    @extend_schema(parameters=[])
    def list(self, request, *args, **kwargs):
        return super().list(request, *args, **kwargs)


class ReleaseExecutorViewSet(ReleaseResourceViewSet):
    serializer_class = ExecutorSerializer


class VersionProjectViewSet(ReleaseResourceViewSet):
    serializer_class = ContributionSerializer


class ReleaseDeliveryViewSet(ReleaseResourceViewSet):
    serializer_class = DeliverySerializer

    @extend_schema(request=NotesSerializer, responses=DeliverySerializer)
    @action(detail=True, methods=["post"])
    def accept(self, request, pk=None):
        data = NotesSerializer(data=request.data)
        data.is_valid(raise_exception=True)
        record = run(
            services.accept_delivery, actor=request.user, delivery=self.get_object(), **data.validated_data
        )
        return Response(self.get_serializer(record).data)
