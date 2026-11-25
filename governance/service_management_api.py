"""Scoped service-management interfaces shared with server-rendered forms."""

from copy import copy
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import transaction
from django.utils.translation import gettext_lazy as _
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import decorators, mixins, permissions, response, serializers, viewsets

from core.models import CapabilityCode, OrganizationUnit
from core.permissions import authorized_queryset
from governance import service_management_models as m
from governance.release_api import run
from governance.release_api import scoped as release_scoped
from governance.scoped_serializers import redact_relations, scope_relation_fields
from governance.services import service_management as services
from integrations.operational_models import OperationalRecord, OperationalRule

RESOURCES = {
    "practices": (m.ProcessPractice, _("Process practices")),
    "benefits": (m.ServiceBenefit, _("Service benefits")),
    "policies": (m.ChangePolicy, _("Change policies")),
    "reviews": (m.ChangeReview, _("Post-change reviews")),
    "agreements": (m.ServiceAgreement, _("Service agreements")),
    "observations": (m.ServiceObservation, _("Service measurements")),
    "capacity-metrics": (m.CapacityMetric, _("Capacity metrics")),
    "capacity-observations": (m.CapacityObservation, _("Capacity measurements")),
    "improvements": (m.ServiceImprovement, _("Continual improvement")),
    "capability": (m.ProcessCapabilityAssessment, _("Process capability")),
    "operations": (OperationalRecord, _("GLPI operations")),
    "rules": (OperationalRule, _("Operational analysis rules")),
    "configuration-observations": (m.ConfigurationObservation, _("Configuration observations")),
    "evidence-collections": (m.ExecutionEvidenceCollection, _("Execution evidence collection")),
}


def related_queryset(actor, model):
    if not actor or not actor.is_authenticated:
        return model.objects.none()
    from governance.models import ContinuityExercise, PlanningAction
    from governance.services.planning_access import can_view_cycle, scoped_planning_cycles

    if model in services.CAPABILITIES:
        return services.visible(actor, model)
    if model._meta.label_lower == "compliance.testexecution":
        from compliance.permissions import scoped_assessments

        return model.objects.filter(assessment__in=scoped_assessments(actor))
    if model is OrganizationUnit:
        from core.permissions import globally_scoped, permitted_unit_ids

        caps = (*services.CAPABILITIES.values(), CapabilityCode.CHANGES_REVIEW)
        return (
            model.objects.all()
            if globally_scoped(actor, caps)
            else model.objects.filter(pk__in=permitted_unit_ids(actor, caps))
        )
    if model is get_user_model():
        return release_scoped(actor, model)
    if model is PlanningAction:
        from governance.pdca_views import visible_actions

        cycles = scoped_planning_cycles(actor)
        allowed = []
        for action in model.objects.filter(plan_revision__plan__cycle__in=cycles).select_related(
            "plan_revision__plan__cycle"
        ):
            if (
                can_view_cycle(actor, action.plan_revision.plan.cycle)
                and visible_actions(action.plan_revision, actor).filter(pk=action.pk).exists()
            ):
                allowed.append(action.pk)
        return model.objects.filter(pk__in=allowed)
    if model is ContinuityExercise:
        from governance.models import ContinuityPlan

        return model.objects.filter(plan__in=authorized_queryset(ContinuityPlan.objects.all(), actor))
    return release_scoped(actor, model)


class ManagementSerializer(serializers.ModelSerializer):
    def get_fields(self):
        request = self.context.get("request")
        return scope_relation_fields(
            super().get_fields(), request.user if request else None, related_queryset
        )

    def to_representation(self, instance):
        data = super().to_representation(instance)
        actor = self.context["request"].user
        redact_relations(data, instance, actor, related_queryset)
        if isinstance(instance, OperationalRecord):
            from governance.release_models import ReleaseStage
            from integrations.operational_models import OperationalUpdate
            from integrations.operations import candidate_stages

            data["candidate_stages"] = (
                [
                    str(pk)
                    for pk in candidate_stages(instance)
                    .filter(pk__in=related_queryset(request.user, ReleaseStage))
                    .values_list("pk", flat=True)
                ]
                if (request := self.context.get("request"))
                else []
            )
            data["writeback"] = list(
                OperationalUpdate.objects.filter(record=instance)
                .order_by("-created_at")
                .values("id", "state", "error", "remote_id")[:10]
            )
        return data

    def validate(self, attrs):
        actor = self.context["request"].user
        instance = copy(self.instance) if self.instance is not None else self.Meta.model()
        if self.instance is not None:
            for field in self.instance._meta.fields:
                if not field.is_relation or field.name in {"unit", "owner"}:
                    continue
                current_pk = getattr(self.instance, field.attname)
                if current_pk is None:
                    continue
                if related_queryset(actor, field.related_model).filter(pk=current_pk).exists():
                    continue
                if field.name in attrs:
                    submitted = attrs[field.name]
                    if submitted is None:
                        # Echoing a redacted null on PUT preserves the existing unreadable relation.
                        attrs.pop(field.name)
                    elif getattr(submitted, "pk", submitted) != current_pk:
                        raise serializers.ValidationError(
                            {field.name: _("You cannot change a linked record outside your access.")}
                        )
        for name, value in attrs.items():
            if not isinstance(value, list):
                setattr(instance, name, value)
        services.require(actor, instance, "update" if self.instance else "create")
        if self.instance and isinstance(
            instance,
            (
                m.ChangeReview,
                m.ServiceObservation,
                m.CapacityObservation,
                m.ProcessCapabilityAssessment,
                m.ConfigurationObservation,
            ),
        ):
            raise serializers.ValidationError(
                _("This record is immutable; use its review action or create a new assessment.")
            )
        if self.instance and getattr(instance, "approved_at", None):
            raise serializers.ValidationError(_("Approved revisions are immutable."))
        if self.instance and getattr(instance, "effective", False):
            raise serializers.ValidationError(_("Verified improvements are immutable."))
        if isinstance(instance, m.ServiceImprovement) and not instance.source_key:
            instance.source_key = f"manual:{uuid4()}"
            attrs["source_key"] = instance.source_key
        # Validate field, unit and model invariants before saving any relations.
        try:
            instance.clean()
        except DjangoValidationError as exc:
            raise serializers.ValidationError(exc.messages) from exc
        for field in instance._meta.many_to_many:
            if field.name in attrs:
                retained = list(attrs[field.name])
                if self.instance is not None:
                    visible = related_queryset(actor, field.related_model)
                    retained = [
                        *getattr(self.instance, field.name).exclude(pk__in=visible.values("pk")),
                        *retained,
                    ]
            elif self.instance is not None:
                retained = list(getattr(self.instance, field.name).all())
            else:
                retained = []
            for value in retained:
                if str(getattr(value, "unit_id", "")) != str(instance.unit_id):
                    raise serializers.ValidationError({field.name: _("Select records from the same unit.")})
        return attrs

    @transaction.atomic
    def create(self, validated_data):
        if self.Meta.model is m.ConfigurationObservation:
            return run(
                services.observe_configuration, actor=self.context["request"].user, values=validated_data
            )
        if self.Meta.model is m.ServiceObservation:
            return run(services.ingest_observation, actor=self.context["request"].user, values=validated_data)
        if self.Meta.model is m.CapacityObservation:
            return run(services.ingest_capacity, actor=self.context["request"].user, values=validated_data)
        record = run(super().create, validated_data=validated_data)
        actor = self.context["request"].user
        if isinstance(record, m.ServiceAgreement):
            services.request_agreement_approval(actor=actor, record=record)
        elif isinstance(record, m.ServiceImprovement):
            services.announce_improvement(record, actor=actor)
        return record

    @transaction.atomic
    def update(self, instance, validated_data):
        actor = self.context["request"].user
        instance = type(instance).objects.select_for_update().get(pk=instance.pk)
        if getattr(instance, "approved_at", None):
            raise serializers.ValidationError(_("Approved revisions are immutable."))
        if getattr(instance, "effective", False):
            raise serializers.ValidationError(_("Verified improvements are immutable."))
        target_unit_id = getattr(validated_data.get("unit"), "pk", instance.unit_id)
        for field in instance._meta.many_to_many:
            if field.name in validated_data:
                visible = related_queryset(actor, field.related_model)
                hidden = list(getattr(instance, field.name).exclude(pk__in=visible.values("pk")))
                if hidden:
                    validated_data[field.name] = [*hidden, *validated_data[field.name]]
                retained = validated_data[field.name]
            else:
                retained = list(getattr(instance, field.name).all())
            for value in retained:
                if str(getattr(value, "unit_id", "")) != str(target_unit_id):
                    raise serializers.ValidationError({field.name: _("Select records from the same unit.")})
        if isinstance(instance, OperationalRecord):
            from integrations.operations import evaluate_rules, import_service_measurement, refer_to_change

            change = validated_data.pop("change", instance.change)
            if instance.change_id and (not change or change.pk != instance.change_id):
                raise serializers.ValidationError(_("This source already has a linked change."))
            if any(
                field in validated_data and validated_data[field] != getattr(instance, field)
                for field in ("stage", "service", "component")
            ):
                instance.correlation_confirmed, instance.correlation_notes = False, ""
            instance = run(super().update, instance=instance, validated_data=validated_data)
            if change:
                instance = run(refer_to_change, actor=actor, record=instance, change=change)
            run(evaluate_rules, record=instance)
            run(import_service_measurement, record=instance)
            return instance
        return run(super().update, instance=instance, validated_data=validated_data)


def serializer_for(model):
    read_only = [f.name for f in model._meta.fields if not f.editable] + ["id", "created_at", "updated_at"]
    if model is m.ServiceImprovement:
        read_only += ["verification"]
    if model is OperationalRecord:
        read_only += [
            "title",
            "connection",
            "external_type",
            "external_id",
            "kind",
            "status",
            "priority",
            "opened_at",
            "resolved_at",
            "source_updated_at",
            "received_at",
            "source_responsible",
            "source_url",
        ]
    meta = {"model": model, "fields": "__all__", "read_only_fields": read_only}
    if model in {m.ServiceObservation, m.CapacityObservation, m.ConfigurationObservation}:
        meta["validators"] = []  # The ingestion service reconciles duplicate source events.
    fields = (
        {"measurement_pending": serializers.BooleanField(read_only=True)}
        if model is m.ServiceObservation
        else {}
    )
    return type(
        f"{model.__name__}Serializer",
        (ManagementSerializer,),
        {"Meta": type("Meta", (), meta), **fields},
    )


class ImprovementActionInputSerializer(serializers.Serializer):
    notes = serializers.CharField(required=False, allow_blank=True)
    action_taken = serializers.CharField(required=False, allow_blank=True)


class ManagedViewSet(
    mixins.ListModelMixin,
    mixins.RetrieveModelMixin,
    mixins.CreateModelMixin,
    mixins.UpdateModelMixin,
    viewsets.GenericViewSet,
):
    permission_classes = [permissions.IsAuthenticated]

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):
            return self.serializer_class.Meta.model.objects.none()
        return services.visible_or_owned(self.request.user, self.serializer_class.Meta.model)

    @extend_schema(
        parameters=[
            OpenApiParameter("period_start", OpenApiTypes.DATETIME, required=True),
            OpenApiParameter("period_end", OpenApiTypes.DATETIME, required=True),
        ]
    )
    @decorators.action(detail=False, methods=["get"], url_path="coverage")
    def coverage(self, request):
        from governance.services.service_outcomes import agreement_coverage

        start = serializers.DateTimeField().run_validation(request.query_params.get("period_start"))
        end = serializers.DateTimeField().run_validation(request.query_params.get("period_end"))
        if end <= start:
            raise serializers.ValidationError(_("The measurement period must have a positive duration."))
        return response.Response(agreement_coverage(request.user, start, end))

    @decorators.action(detail=False, methods=["get"])
    def outcomes(self, request):
        from governance.services.service_outcomes import outcomes

        return response.Response(outcomes(request.user))

    @decorators.action(detail=True, methods=["post"], url_path="prepare-contract-review")
    def prepare_contract_review(self, request, pk=None):
        record = self.get_object()
        if not isinstance(record, m.ServiceAgreement):
            raise serializers.ValidationError(_("Select a service agreement."))
        from governance.models import AcceptanceRecommendation

        notes = request.data.get("notes")
        review = run(
            services.prepare_contract_review,
            actor=request.user,
            agreement=record,
            reference_month=serializers.DateField().run_validation(request.data.get("reference_month")),
            gross_amount=serializers.DecimalField(
                max_digits=20, decimal_places=4, min_value=0
            ).run_validation(request.data.get("gross_amount")),
            recommendation=serializers.ChoiceField(choices=AcceptanceRecommendation.choices).run_validation(
                request.data.get("recommendation")
            ),
            notes="" if notes is None else str(notes),
        )
        return response.Response({"review": str(review.pk), "state": review.state}, status=201)

    @extend_schema(request=None)
    @decorators.action(detail=True, methods=["post"])
    def start(self, request, pk=None):
        record = self.get_object()
        if not isinstance(record, m.ServiceImprovement):
            raise serializers.ValidationError(_("Select an improvement."))
        record = run(services.start_treatment, actor=request.user, record=record)
        return response.Response(self.get_serializer(record).data)

    @extend_schema(request=ImprovementActionInputSerializer)
    @decorators.action(detail=True, methods=["post"], url_path="record-action")
    def record_action(self, request, pk=None):
        record = self.get_object()
        if not isinstance(record, m.ServiceImprovement):
            raise serializers.ValidationError(_("Select an improvement."))
        payload = ImprovementActionInputSerializer(data=request.data)
        payload.is_valid(raise_exception=True)
        data = payload.validated_data
        notes = data.get("notes") if "notes" in data else data.get("action_taken", "")
        record = run(services.record_improvement_action, actor=request.user, record=record, notes=notes)
        return response.Response(self.get_serializer(record).data)

    @extend_schema(request=None)
    @decorators.action(detail=True, methods=["post"], url_path="create-task")
    def create_task(self, request, pk=None):
        record = self.get_object()
        if not isinstance(record, m.ServiceImprovement):
            raise serializers.ValidationError(_("Select an improvement."))
        record = run(services.create_improvement_task, actor=request.user, record=record)
        return response.Response(self.get_serializer(record).data)

    def update(self, request, *args, **kwargs):
        # Authorize the stored record before validation; the serializer checks the submitted values.
        services.require(request.user, self.get_object(), "update")
        return super().update(request, *args, **kwargs)

    def perform_create(self, serializer):
        if serializer.Meta.model in {OperationalRecord, m.ChangeReview}:
            raise serializers.ValidationError(_("This record is created by its source workflow."))
        serializer.save()

    @decorators.action(detail=True, methods=["post"])
    def approve(self, request, pk=None):
        record = self.get_object()
        if not isinstance(record, (m.ChangePolicy, m.ServiceAgreement)):
            raise serializers.ValidationError(_("This record does not have an approval action."))
        record = run(services.approve_record, actor=request.user, record=record)
        return response.Response(self.get_serializer(record).data)

    @decorators.action(detail=True, methods=["post"])
    def revoke(self, request, pk=None):
        record = self.get_object()
        if not isinstance(record, m.ChangePolicy):
            raise serializers.ValidationError(_("Only policies can be revoked."))
        notes = request.data.get("notes")
        record = run(
            services.revoke_policy,
            actor=request.user,
            record=record,
            notes="" if notes is None else str(notes),
        )
        return response.Response(self.get_serializer(record).data)

    @decorators.action(detail=True, methods=["post"])
    def verify(self, request, pk=None):
        record = self.get_object()
        if not isinstance(record, (m.ServiceImprovement, m.ChangeReview)):
            raise serializers.ValidationError(_("This record does not have an effectiveness review."))
        value = serializers.BooleanField().run_validation(request.data.get("effective", True))
        notes = request.data.get("notes")
        record = run(
            services.verify_record,
            actor=request.user,
            record=record,
            notes="" if notes is None else str(notes),
            effective=value,
        )
        return response.Response(self.get_serializer(record).data)

    @decorators.action(detail=True, methods=["post"])
    def correlate(self, request, pk=None):
        from integrations.operations import confirm_correlation

        record = self.get_object()
        if not isinstance(record, OperationalRecord):
            raise serializers.ValidationError(_("Select an operational record."))
        notes = request.data.get("notes")
        record = run(
            confirm_correlation,
            actor=request.user,
            record=record,
            notes="" if notes is None else str(notes),
        )
        return response.Response(self.get_serializer(record).data)


VIEWSETS = {}
for key, (model, _title) in RESOURCES.items():
    VIEWSETS[key] = type(
        f"{model.__name__}ViewSet",
        (ManagedViewSet,),
        {"__module__": __name__, "serializer_class": serializer_for(model), "queryset": model.objects.none()},
    )
