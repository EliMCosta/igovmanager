"""REST API for BPM improvement cycles, process model revisions, and delivery referrals."""

from collections.abc import Mapping
from uuid import UUID

from django.apps import apps
from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import Q
from django.http import Http404
from django.shortcuts import get_object_or_404
from django.utils.translation import gettext
from drf_spectacular.utils import extend_schema
from rest_framework import decorators, response, serializers, status, viewsets
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.permissions import IsAuthenticated

from core.api import QueryFilter, navigation_read
from core.people import people
from core.permissions import apply_active_unit_scope
from core.semver_api import SemVerSerializerMixin
from governance import models as m
from governance.bpm_models import BPM_TARGETS, ProcessCycle, ProcessDelivery, ProcessModelRevision
from governance.services import bpm, planning_value


class StrictSerializer(serializers.ModelSerializer):
    def to_internal_value(self, data):
        if isinstance(data, Mapping):
            unknown = set(data) - {k for k, f in self.fields.items() if not f.read_only}
            if unknown:
                raise ValidationError({key: gettext("Unknown field or read only.") for key in unknown})
        return super().to_internal_value(data)


class StrictSemVerSerializer(SemVerSerializerMixin, StrictSerializer):
    pass


class ProcessCycleSerializer(StrictSerializer):
    origin_measurement = serializers.PrimaryKeyRelatedField(
        queryset=m.IndicatorMeasurement.objects.all(), required=False, allow_null=True, default=None
    )
    previous_cycle = serializers.PrimaryKeyRelatedField(
        queryset=ProcessCycle.objects.all(), required=False, allow_null=True, default=None
    )

    def get_fields(self):
        fields = super().get_fields()
        request = self.context.get("request")
        if request and request.user.is_authenticated:
            creatable_processes = bpm.processes(request.user, action="create")
            if "process" in fields and not fields["process"].read_only:
                fields["process"].queryset = creatable_processes
            if "participants" in fields and not fields["participants"].read_only:
                fields["participants"].child_relation.queryset = creatable_processes
            if "indicator" in fields and not fields["indicator"].read_only:
                fields["indicator"].queryset = bpm.related(request.user, m.PerformanceIndicator)
            if "value_stream" in fields and not fields["value_stream"].read_only:
                fields["value_stream"].queryset = planning_value.visible(request.user, m.ValueStream)
            if "origin_measurement" in fields and not fields["origin_measurement"].read_only:
                fields["origin_measurement"].queryset = bpm.related(request.user, m.IndicatorMeasurement)
            if "previous_cycle" in fields and not fields["previous_cycle"].read_only:
                fields["previous_cycle"].queryset = bpm.visible(request.user)
        return fields

    class Meta:
        model = ProcessCycle
        fields = [
            "id",
            "process",
            "unit",
            "owner",
            "created_by",
            "title",
            "problem",
            "expected_outcome",
            "analysis",
            "baseline_evidence",
            "due_date",
            "state",
            "light",
            "resume_state",
            "version",
            "priority",
            "priority_reason",
            "value_stream",
            "baseline",
            "selected",
            "previous_cycle",
            "indicator",
            "target_value",
            "measurement",
            "outcome",
            "verification",
            "reviewed_by",
            "reviewed_at",
            "participants",
            "origin_measurement",
            "origin_snapshot",
            "created_at",
            "updated_at",
        ]
        read_only_fields = [
            "id",
            "unit",
            "owner",
            "created_by",
            "state",
            "light",
            "resume_state",
            "version",
            "baseline",
            "selected",
            "measurement",
            "outcome",
            "verification",
            "reviewed_by",
            "reviewed_at",
            "origin_snapshot",
            "created_at",
            "updated_at",
        ]


class ProcessCycleUpdateSerializer(StrictSerializer):
    version = serializers.IntegerField(min_value=1, required=False)

    def get_fields(self):
        fields = super().get_fields()
        request = self.context.get("request")
        if request and request.user.is_authenticated:
            if "participants" in fields:
                fields["participants"].child_relation.queryset = bpm.processes(request.user, action="update")
            if "indicator" in fields:
                fields["indicator"].queryset = bpm.related(request.user, m.PerformanceIndicator)
            if "value_stream" in fields:
                fields["value_stream"].queryset = planning_value.visible(request.user, m.ValueStream)
        return fields

    class Meta:
        model = ProcessCycle
        fields = [
            "version",
            "title",
            "problem",
            "expected_outcome",
            "analysis",
            "baseline_evidence",
            "due_date",
            "indicator",
            "target_value",
            "priority",
            "priority_reason",
            "value_stream",
            "participants",
        ]


class ProcessCycleTransitionInputSerializer(serializers.Serializer):
    evidence = serializers.CharField()
    version = serializers.IntegerField(min_value=1, required=False)


class ProcessCycleVerifyInputSerializer(serializers.Serializer):
    outcome = serializers.ChoiceField(choices=["EFFECTIVE", "PARTIAL", "INEFFECTIVE"])
    evidence = serializers.CharField()
    measurement = serializers.PrimaryKeyRelatedField(
        queryset=m.IndicatorMeasurement.objects.all(), required=False, allow_null=True, default=None
    )
    version = serializers.IntegerField(min_value=1, required=False)

    def get_fields(self):
        fields = super().get_fields()
        request = self.context.get("request")
        if request and request.user.is_authenticated:
            fields["measurement"].queryset = bpm.related(request.user, m.IndicatorMeasurement)
        return fields


def _validate_referral_values(user, kind: str, raw_values: dict | None, *, creating: bool) -> dict | None:
    if not raw_values and not (creating and kind == "change"):
        return None
    data = raw_values or {}
    field_specs: dict[str, serializers.Field] = {}
    if not (creating and kind == "change"):
        field_specs["title"] = serializers.CharField(max_length=220, required=False, allow_blank=True)
    if creating:
        if kind == "task":
            project_model = apps.get_model("work.Project")
            field_specs["project"] = serializers.PrimaryKeyRelatedField(
                queryset=bpm.related(user, project_model),
                required=False,
                allow_null=True,
            )
        elif kind == "project":
            from work.models import ProjectApproach

            field_specs["code"] = serializers.CharField(max_length=60, required=False, allow_blank=True)
            field_specs["approach"] = serializers.ChoiceField(choices=ProjectApproach.choices, required=False)
        elif kind == "change":
            field_specs["change_type"] = serializers.PrimaryKeyRelatedField(
                queryset=m.ReferenceValue.objects.filter(kind="CHANGE_TYPE", active=True),
                required=True,
            )
            field_specs["planned_start"] = serializers.DateTimeField(required=True)
            field_specs["planned_end"] = serializers.DateTimeField(required=True)
            field_specs["likelihood"] = serializers.IntegerField(min_value=1, max_value=5, required=True)
    unknown = set(data) - set(field_specs)
    if unknown:
        raise ValidationError({"values": {key: gettext("Unknown field or read only.") for key in unknown}})
    validator_cls = type("ReferralValuesValidator", (serializers.Serializer,), field_specs)
    validator = validator_cls(data=data)
    if not validator.is_valid():
        raise ValidationError({"values": validator.errors})
    return dict(validator.validated_data) or None


class ProcessCycleReferInputSerializer(serializers.Serializer):
    kind = serializers.ChoiceField(choices=list(BPM_TARGETS))
    reason = serializers.CharField()
    target = serializers.UUIDField(required=False, allow_null=True, default=None)
    required = serializers.BooleanField(required=False, default=True)
    create = serializers.BooleanField(required=False, default=False)
    values = serializers.DictField(required=False, default=dict)
    key = serializers.CharField(max_length=100, required=False, allow_blank=True, default="")
    readiness_area = serializers.ChoiceField(
        choices=[("", ""), *ProcessDelivery.ReadinessArea.choices], required=False, default=""
    )
    assignee = serializers.PrimaryKeyRelatedField(
        queryset=people(get_user_model().objects.filter(is_active=True)),
        required=False,
        allow_null=True,
        default=None,
    )

    def get_fields(self):
        fields = super().get_fields()
        fields["assignee"].queryset = people(get_user_model().objects.filter(is_active=True))
        return fields

    def validate(self, attrs):
        create = bool(attrs.get("create"))
        has_target = attrs.get("target") is not None
        has_assignee = attrs.get("assignee") is not None
        if create and has_target:
            raise ValidationError(gettext("Choose either create or an existing target, not both."))
        if create and has_assignee:
            raise ValidationError(gettext("Choose either create or a destination manager, not both."))
        if has_target and has_assignee:
            raise ValidationError(
                gettext("Choose either an existing target or a destination manager, not both.")
            )
        return attrs


class ProcessDeliverySerializer(StrictSerializer):
    target_id = serializers.SerializerMethodField()
    target_name = serializers.SerializerMethodField()
    target_url = serializers.SerializerMethodField()

    class Meta:
        model = ProcessDelivery
        fields = [
            "id",
            "cycle",
            "kind",
            "key",
            "required",
            "readiness_area",
            "reason",
            "title",
            "assignee",
            "created_by",
            "target_id",
            "target_name",
            "target_url",
            "created_at",
            "updated_at",
        ]
        read_only_fields = fields

    def _allowed_target(self, row):
        cache = getattr(self, "_target_access_cache", None)
        if cache is None:
            cache = self._target_access_cache = {}
        if row.pk in cache:
            return cache[row.pk]
        target = row.target
        if target is None:
            result = (None, False)
        else:
            request = self.context.get("request")
            allowed = bool(
                request
                and request.user.is_authenticated
                and bpm.related(request.user, type(target)).filter(pk=target.pk).exists()
            )
            result = (target, allowed)
        cache[row.pk] = result
        return result

    def get_target_id(self, row) -> str | None:
        target, allowed = self._allowed_target(row)
        return str(target.pk) if target and allowed else None

    def get_target_name(self, row) -> str:
        target, allowed = self._allowed_target(row)
        if target is None:
            return ""
        return str(target) if allowed else gettext("Restricted record")

    def get_target_url(self, row) -> str:
        target, allowed = self._allowed_target(row)
        return bpm.target_url(row) if target and allowed else ""


class ProcessCycleViewSet(viewsets.ModelViewSet):
    """BPM improvement cycles (`GOVTIC-6.2.1`) in the caller's authorized process scope."""

    permission_classes = [navigation_read("processes")]
    serializer_class = ProcessCycleSerializer
    http_method_names = ["get", "post", "patch", "head", "options"]
    query_filters = {
        "process": QueryFilter(
            serializers.UUIDField(),
            lambda qs, value: qs.filter(process_id=value),
            "Filter by organizational process UUID.",
        ),
        "unit": QueryFilter(
            serializers.UUIDField(),
            lambda qs, value: qs.filter(unit_id=value),
            "Filter by responsible unit UUID.",
        ),
        "state": QueryFilter(
            serializers.ChoiceField(choices=ProcessCycle.State.values),
            lambda qs, value: qs.filter(state=value),
            "Filter by cycle stage.",
        ),
        "light": QueryFilter(
            serializers.BooleanField(),
            lambda qs, value: qs.filter(light=value),
            "Filter simplified step edits (`true`) or full improvements (`false`).",
        ),
    }

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):
            return ProcessCycle.objects.none()
        return (
            bpm.visible(self.request.user)
            .select_related(
                "process",
                "unit",
                "owner",
                "created_by",
                "baseline",
                "selected",
                "indicator",
                "measurement",
                "value_stream",
            )
            .prefetch_related("participants")
            .order_by("-created_at", "pk")
        )

    def create(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        values = dict(serializer.validated_data)
        process = values.pop("process")
        participants = values.pop("participants", ())
        previous = values.pop("previous_cycle", None)
        analysis = values.pop("analysis", "")
        baseline_evidence = values.pop("baseline_evidence", "")
        with transaction.atomic():
            cycle = bpm.start(
                request.user,
                process,
                participants=participants,
                previous=previous,
                analysis=analysis,
                baseline_evidence=baseline_evidence,
                **values,
            )
            cycle.refresh_from_db()
        output = self.get_serializer(cycle)
        return response.Response(output.data, status=status.HTTP_201_CREATED)

    @extend_schema(request=ProcessCycleUpdateSerializer, responses={200: ProcessCycleSerializer})
    def partial_update(self, request, *args, **kwargs):
        cycle = self.get_object()
        bpm.require(request.user, cycle, "update")
        payload = ProcessCycleUpdateSerializer(
            cycle, data=request.data, partial=True, context=self.get_serializer_context()
        )
        payload.is_valid(raise_exception=True)
        values = dict(payload.validated_data)
        version = values.pop("version", cycle.version)
        updated = bpm.update_analysis(request.user, cycle, version=version, values=values)
        return response.Response(self.get_serializer(updated).data)

    def _run_transition(self, request, operation: str):
        cycle = self.get_object()
        action = "review" if operation == "verify" else "execute" if operation == "adopt" else "update"
        bpm.require(request.user, cycle, action)
        payload = ProcessCycleTransitionInputSerializer(data=request.data)
        payload.is_valid(raise_exception=True)
        values = payload.validated_data
        updated = bpm.transition(
            request.user,
            cycle,
            operation,
            evidence=values["evidence"],
            version=values.get("version", cycle.version),
        )
        return response.Response(self.get_serializer(updated).data)

    @extend_schema(request=ProcessCycleTransitionInputSerializer, responses={200: ProcessCycleSerializer})
    @decorators.action(detail=True, methods=["post"])
    def adopt(self, request, pk=None):
        """Adopt the approved TO BE model on a non-critical process (records an implemented standard change)."""
        return self._run_transition(request, "adopt")

    @extend_schema(request=ProcessCycleVerifyInputSerializer, responses={200: ProcessCycleSerializer})
    @decorators.action(detail=True, methods=["post"])
    def verify(self, request, pk=None):
        """Verify post-adoption effectiveness as an independent reviewer."""
        cycle = self.get_object()
        bpm.require(request.user, cycle, "review")
        payload = ProcessCycleVerifyInputSerializer(data=request.data, context=self.get_serializer_context())
        payload.is_valid(raise_exception=True)
        values = payload.validated_data
        updated = bpm.transition(
            request.user,
            cycle,
            "verify",
            evidence=values["evidence"],
            version=values.get("version", cycle.version),
            measurement=values.get("measurement"),
            outcome=values["outcome"],
        )
        return response.Response(self.get_serializer(updated).data)

    @extend_schema(request=ProcessCycleTransitionInputSerializer, responses={200: ProcessCycleSerializer})
    @decorators.action(
        detail=True, methods=["post"], url_path="register-version", url_name="register-version"
    )
    def register_version(self, request, pk=None):
        """Register the approved TO BE model for release when the process became critical after approval."""
        return self._run_transition(request, "register_version")

    @extend_schema(request=ProcessCycleTransitionInputSerializer, responses={200: ProcessCycleSerializer})
    @decorators.action(detail=True, methods=["post"])
    def redesign(self, request, pk=None):
        """Return an implementing cycle back to TO BE design."""
        return self._run_transition(request, "redesign")

    @extend_schema(request=ProcessCycleTransitionInputSerializer, responses={200: ProcessCycleSerializer})
    @decorators.action(detail=True, methods=["post"])
    def defer(self, request, pk=None):
        """Defer an open cycle and reset pending reviews."""
        return self._run_transition(request, "defer")

    @extend_schema(request=ProcessCycleTransitionInputSerializer, responses={200: ProcessCycleSerializer})
    @decorators.action(detail=True, methods=["post"])
    def resume(self, request, pk=None):
        """Resume a deferred cycle at its previous stage."""
        return self._run_transition(request, "resume")

    @extend_schema(request=ProcessCycleTransitionInputSerializer, responses={200: ProcessCycleSerializer})
    @decorators.action(detail=True, methods=["post"])
    def cancel(self, request, pk=None):
        """Cancel a non-terminal cycle."""
        return self._run_transition(request, "cancel")

    @extend_schema(request=ProcessCycleReferInputSerializer, responses={201: ProcessDeliverySerializer})
    @decorators.action(detail=True, methods=["post"])
    def refer(self, request, pk=None):
        """Create, link, or assign a cross-module delivery referral on this cycle."""
        cycle = self.get_object()
        bpm.require(request.user, cycle, "update")
        payload = ProcessCycleReferInputSerializer(data=request.data, context=self.get_serializer_context())
        payload.is_valid(raise_exception=True)
        values = payload.validated_data
        kind = values["kind"]
        target = None
        if values["target"] is not None:
            target_model = apps.get_model(BPM_TARGETS[kind])
            target = target_model.objects.filter(pk=values["target"]).first()
            if target is None or not bpm.related(request.user, target_model).filter(pk=target.pk).exists():
                raise PermissionDenied(gettext("This destination is outside your access."))
        coerced_values = _validate_referral_values(
            request.user, kind, values["values"], creating=bool(values["create"])
        )
        delivery = bpm.refer(
            request.user,
            cycle,
            kind=kind,
            reason=values["reason"],
            target=target,
            required=values["required"],
            create=values["create"],
            values=coerced_values,
            key=values["key"] or None,
            readiness_area=values["readiness_area"] or None,
            assignee=values["assignee"],
        )
        return response.Response(
            ProcessDeliverySerializer(delivery, context=self.get_serializer_context()).data,
            status=status.HTTP_201_CREATED,
        )


class ProcessModelRevisionSerializer(StrictSemVerSerializer):
    class Meta:
        model = ProcessModelRevision
        fields = [
            "semver",
            "id",
            "cycle",
            "parent",
            "purpose",
            "title",
            "xml",
            "digest",
            "version",
            "state",
            "created_by",
            "edited_by",
            "submitted_by",
            "approved_by",
            "approved_at",
            "evidence",
            "solution",
            "created_at",
            "updated_at",
        ]
        read_only_fields = fields


class ProcessModelCreateInputSerializer(serializers.Serializer):
    cycle = serializers.PrimaryKeyRelatedField(queryset=ProcessCycle.objects.all())
    purpose = serializers.ChoiceField(choices=["AS_IS", "TO_BE"])
    parent = serializers.PrimaryKeyRelatedField(
        queryset=ProcessModelRevision.objects.all(), required=False, allow_null=True, default=None
    )
    semver = serializers.CharField(max_length=32, required=False, allow_blank=True, default="")

    def get_fields(self):
        fields = super().get_fields()
        request = self.context.get("request")
        if request and request.user.is_authenticated:
            visible = bpm.visible(request.user)
            fields["cycle"].queryset = visible
            fields["parent"].queryset = ProcessModelRevision.objects.filter(cycle__in=visible)
        return fields


class ProcessModelUpdateInputSerializer(serializers.Serializer):
    xml = serializers.CharField()
    title = serializers.CharField(max_length=220, required=False, allow_blank=True)
    version = serializers.IntegerField(min_value=1, required=False)


class ProcessModelSubmitInputSerializer(serializers.Serializer):
    evidence = serializers.CharField(required=False, allow_blank=True, default="")
    version = serializers.IntegerField(min_value=1, required=False)
    solution = serializers.PrimaryKeyRelatedField(
        queryset=m.PlanningSolutionOption.objects.all(), required=False, allow_null=True, default=None
    )

    def get_fields(self):
        fields = super().get_fields()
        request = self.context.get("request")
        if request and request.user.is_authenticated:
            fields["solution"].queryset = bpm.related(request.user, m.PlanningSolutionOption)
        return fields


class ProcessModelDecisionInputSerializer(serializers.Serializer):
    evidence = serializers.CharField()
    version = serializers.IntegerField(min_value=1, required=False)


class ProcessModelRevisionViewSet(viewsets.ModelViewSet):
    """AS IS and TO BE BPMN 2.0 model revisions and independent review actions."""

    permission_classes = [navigation_read("processes")]
    serializer_class = ProcessModelRevisionSerializer
    http_method_names = ["get", "post", "patch", "head", "options"]
    analysis_scoped = True
    query_filters = {
        "cycle": QueryFilter(
            serializers.UUIDField(),
            lambda qs, value: qs.filter(cycle_id=value),
            "Filter by BPM improvement cycle UUID.",
        ),
        "process": QueryFilter(
            serializers.UUIDField(),
            lambda qs, value: qs.filter(cycle__process_id=value),
            "Filter by organizational process UUID.",
        ),
        "purpose": QueryFilter(
            serializers.ChoiceField(choices=["AS_IS", "TO_BE"]),
            lambda qs, value: qs.filter(purpose=value),
            "Filter by model purpose (`AS_IS` or `TO_BE`).",
        ),
        "state": QueryFilter(
            serializers.ChoiceField(choices=["DRAFT", "REVIEW", "APPROVED"]),
            lambda qs, value: qs.filter(state=value),
            "Filter by review state.",
        ),
    }

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):
            return ProcessModelRevision.objects.none()
        qs = (
            ProcessModelRevision.objects.filter(cycle__in=bpm.visible(self.request.user))
            .select_related(
                "cycle", "parent", "created_by", "edited_by", "submitted_by", "approved_by", "solution"
            )
            .order_by("-created_at", "pk")
        )
        if not getattr(self, "detail", False):
            qs = apply_active_unit_scope(qs, self.request.user, "cycle__unit_id")
        return qs

    @extend_schema(request=ProcessModelCreateInputSerializer, responses={201: ProcessModelRevisionSerializer})
    def create(self, request, *args, **kwargs):
        payload = ProcessModelCreateInputSerializer(data=request.data, context=self.get_serializer_context())
        payload.is_valid(raise_exception=True)
        values = payload.validated_data
        revision = bpm.create_revision(
            request.user,
            values["cycle"],
            values["purpose"],
            parent=values.get("parent"),
            semver=values.get("semver") or None,
        )
        return response.Response(self.get_serializer(revision).data, status=status.HTTP_201_CREATED)

    @extend_schema(request=ProcessModelUpdateInputSerializer, responses={200: ProcessModelRevisionSerializer})
    def partial_update(self, request, *args, **kwargs):
        revision = self.get_object()
        bpm.require(request.user, revision.cycle, "update")
        payload = ProcessModelUpdateInputSerializer(data=request.data)
        payload.is_valid(raise_exception=True)
        values = payload.validated_data
        updated = bpm.save_revision(
            request.user,
            revision,
            xml=values["xml"],
            version=values.get("version", revision.version),
            title=values.get("title") or None,
        )
        return response.Response(self.get_serializer(updated).data)

    @extend_schema(request=ProcessModelSubmitInputSerializer, responses={200: ProcessModelRevisionSerializer})
    @decorators.action(detail=True, methods=["post"])
    def submit(self, request, pk=None):
        """Submit a draft AS IS or TO BE model revision for independent review."""
        revision = self.get_object()
        bpm.require(request.user, revision.cycle, "update")
        payload = ProcessModelSubmitInputSerializer(data=request.data, context=self.get_serializer_context())
        payload.is_valid(raise_exception=True)
        values = payload.validated_data
        updated = bpm.model_decision(
            request.user,
            revision,
            "submit",
            values["evidence"],
            values.get("version", revision.version),
            solution=values.get("solution"),
        )
        return response.Response(self.get_serializer(updated).data)

    @extend_schema(
        request=ProcessModelDecisionInputSerializer, responses={200: ProcessModelRevisionSerializer}
    )
    @decorators.action(detail=True, methods=["post"])
    def approve(self, request, pk=None):
        """Approve a submitted model revision as an independent reviewer."""
        revision = self.get_object()
        bpm.require(request.user, revision.cycle, "approve")
        payload = ProcessModelDecisionInputSerializer(data=request.data)
        payload.is_valid(raise_exception=True)
        values = payload.validated_data
        updated = bpm.model_decision(
            request.user,
            revision,
            "approve",
            values["evidence"],
            values.get("version", revision.version),
        )
        return response.Response(self.get_serializer(updated).data)

    @extend_schema(
        request=ProcessModelDecisionInputSerializer, responses={200: ProcessModelRevisionSerializer}
    )
    @decorators.action(detail=True, methods=["post"], url_path="return", url_name="return")
    def return_model(self, request, pk=None):
        """Return a submitted model revision to draft with review feedback."""
        revision = self.get_object()
        bpm.require(request.user, revision.cycle, "review")
        payload = ProcessModelDecisionInputSerializer(data=request.data)
        payload.is_valid(raise_exception=True)
        values = payload.validated_data
        updated = bpm.model_decision(
            request.user,
            revision,
            "return",
            values["evidence"],
            values.get("version", revision.version),
        )
        return response.Response(self.get_serializer(updated).data)


class ProcessReferralFulfilInputSerializer(serializers.Serializer):
    target = serializers.UUIDField(required=False, allow_null=True, default=None)
    values = serializers.DictField(required=False, default=dict)

    def validate(self, attrs):
        if attrs.get("target") is not None and attrs.get("values"):
            raise ValidationError(gettext("Do not send creation values when linking an existing record."))
        return attrs


class ProcessReferralReasonInputSerializer(serializers.Serializer):
    reason = serializers.CharField()


class ProcessDeliveryViewSet(viewsets.ReadOnlyModelViewSet):
    """BPM cross-module delivery referrals, readable by cycle readers and assigned destination managers."""

    permission_classes = [IsAuthenticated]
    serializer_class = ProcessDeliverySerializer
    analysis_scoped = True
    query_filters = {
        "cycle": QueryFilter(
            serializers.UUIDField(),
            lambda qs, value: qs.filter(cycle_id=value),
            "Filter by BPM improvement cycle UUID.",
        ),
        "kind": QueryFilter(
            serializers.ChoiceField(choices=list(BPM_TARGETS)),
            lambda qs, value: qs.filter(kind=value),
            "Filter by destination record type.",
        ),
        "mine": QueryFilter(
            serializers.BooleanField(),
            lambda qs, value: qs,
            "Filter referrals currently waiting on the caller (`true`).",
        ),
    }

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):
            return ProcessDelivery.objects.none()
        from work.models import Task

        user = self.request.user
        past_ids = [
            row_id
            for row_id in Task.objects.filter(
                source_type=ProcessDelivery._meta.label_lower,
                assignee=user,
            ).values_list("source_object_id", flat=True)
            if row_id
        ]
        qs = (
            ProcessDelivery.objects.filter(
                Q(cycle__in=bpm.visible(user)) | Q(assignee=user) | Q(pk__in=past_ids)
            )
            .select_related("cycle__process", "cycle__owner", "created_by", "assignee", *BPM_TARGETS)
            .order_by("created_at", "pk")
        )
        if not getattr(self, "detail", False):
            qs = apply_active_unit_scope(qs, user, "cycle__unit_id")
        return qs

    def filter_queryset(self, queryset):
        queryset = super().filter_queryset(queryset)
        if getattr(self, "action", None) == "list":
            raw_mine = self.request.query_params.get("mine", "").strip()
            if raw_mine and serializers.BooleanField().run_validation(raw_mine):
                unfulfilled_q = Q(**{f"{name}__isnull": True for name in BPM_TARGETS})
                queryset = queryset.filter(
                    unfulfilled_q,
                    assignee_id=self.request.user.pk,
                    cycle__state__in=bpm.ROUTING,
                )
        return queryset

    @extend_schema(request=ProcessReferralFulfilInputSerializer, responses={200: ProcessDeliverySerializer})
    @decorators.action(detail=True, methods=["post"])
    def fulfil(self, request, pk=None):
        """Fulfil a pending referral as its destination manager by linking an existing record or creating one."""
        row = self.get_object()
        if not bpm.can_fulfil(request.user, row):
            raise PermissionDenied(gettext("This referral is not waiting for you."))
        payload = ProcessReferralFulfilInputSerializer(data=request.data)
        payload.is_valid(raise_exception=True)
        values = payload.validated_data
        target = None
        if values["target"] is not None:
            target_model = apps.get_model(BPM_TARGETS[row.kind])
            target = target_model.objects.filter(pk=values["target"]).first()
            if target is None or not bpm.related(request.user, target_model).filter(pk=target.pk).exists():
                raise PermissionDenied(gettext("This destination is outside your access."))
        coerced_values = _validate_referral_values(
            request.user, row.kind, values["values"], creating=target is None
        )
        updated = bpm.fulfil_referral(
            request.user,
            row,
            target=target,
            values=coerced_values,
        )
        return response.Response(self.get_serializer(updated).data)

    @extend_schema(request=ProcessReferralReasonInputSerializer, responses={200: ProcessDeliverySerializer})
    @decorators.action(detail=True, methods=["post"])
    def decline(self, request, pk=None):
        """Decline a pending referral with a reason returned to the cycle owner."""
        row = self.get_object()
        if not bpm.waits_for(request.user, row):
            raise PermissionDenied(gettext("This referral is not waiting for you."))
        payload = ProcessReferralReasonInputSerializer(data=request.data)
        payload.is_valid(raise_exception=True)
        updated = bpm.decline_referral(request.user, row, payload.validated_data["reason"])
        return response.Response(self.get_serializer(updated).data)

    @extend_schema(request=ProcessReferralReasonInputSerializer, responses={200: ProcessDeliverySerializer})
    @decorators.action(detail=True, methods=["post"])
    def waive(self, request, pk=None):
        """Accept a declined referral so it no longer blocks operational adoption."""
        try:
            row_id = UUID(str(pk))
        except ValueError as exc:
            raise Http404 from exc
        row = get_object_or_404(
            ProcessDelivery.objects.filter(cycle__in=bpm.visible(request.user)), pk=row_id
        )
        bpm.require(request.user, row.cycle, "update")
        payload = ProcessReferralReasonInputSerializer(data=request.data)
        payload.is_valid(raise_exception=True)
        updated = bpm.waive_referral(request.user, row, payload.validated_data["reason"])
        return response.Response(self.get_serializer(updated).data)
