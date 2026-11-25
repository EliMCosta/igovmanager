from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import transaction
from django.db.models import Q
from django.utils.translation import gettext
from drf_spectacular.utils import extend_schema
from rest_framework import permissions, serializers, viewsets
from rest_framework.decorators import action
from rest_framework.response import Response

from compliance.permissions import scoped_programs
from core.permissions import authorized_queryset
from governance import models as m
from governance.api import PlanningPlanContentViewSet
from governance.pdca_views import visible_actions
from governance.serializers import PlanningContentSerializer
from governance.services import pdca
from governance.services.planning import ensure_cycle_monitor
from governance.services.planning_access import can_view_cycle, scoped_planning_cycles


class AnnexSerializer(PlanningContentSerializer):
    class Meta(PlanningContentSerializer.Meta):
        model = m.PlanningAnnex


class CommitmentSerializer(PlanningContentSerializer):
    class Meta(PlanningContentSerializer.Meta):
        model = m.PlanningManagementCommitment

    def validate(self, attrs):
        attrs = super().validate(attrs)
        user = self.context["request"].user
        revision = attrs.get("plan_revision") or self.instance.plan_revision
        action_item = attrs.get("action") or getattr(self.instance, "action", None)
        if action_item and not visible_actions(revision, user).filter(pk=action_item.pk).exists():
            raise serializers.ValidationError(
                {"action": gettext("The action is not available in this review.")}
            )
        baseline = attrs.get("baseline")
        if baseline and not scoped_programs(user).filter(pk=baseline.program_id).exists():
            raise serializers.ValidationError({"baseline": gettext("The baseline is out of your reach.")})
        continuity = attrs.get("continuity_plan")
        if (
            continuity
            and not authorized_queryset(m.ContinuityPlan.objects.all(), user)
            .filter(pk=continuity.pk)
            .exists()
        ):
            raise serializers.ValidationError({"continuity_plan": gettext("The plan is out of your reach.")})
        return attrs


def _visible_actions_for_user(user):
    cycles = scoped_planning_cycles(user)
    actions = m.PlanningAction.objects.filter(plan_revision__plan__cycle__in=cycles)
    restricted_ids = [cycle.pk for cycle in cycles if can_view_cycle(user, cycle, restricted=True)]
    return actions.filter(
        Q(plan_revision__plan__cycle_id__in=restricted_ids)
        | (
            ~Q(visibility="RESTRICTED")
            & ~Q(annex__visibility="RESTRICTED")
            & ~Q(management_commitments__visibility="RESTRICTED")
        )
    )


class PlanningAnnexViewSet(PlanningPlanContentViewSet):
    queryset = m.PlanningAnnex.objects.select_related("plan_revision__plan__cycle").order_by(
        "sort_order", "created_at", "pk"
    )
    serializer_class = AnnexSerializer

    def get_queryset(self):
        return super().get_queryset().order_by("sort_order", "created_at", "pk")


class ProposalSerializer(PlanningContentSerializer):
    class Meta(PlanningContentSerializer.Meta):
        model = m.PlanningImprovementProposal
        read_only_fields = [*PlanningContentSerializer.Meta.read_only_fields, "improvement", "description"]


class PlanningProposalViewSet(PlanningPlanContentViewSet):
    queryset = m.PlanningImprovementProposal.objects.select_related("plan_revision__plan__cycle").order_by(
        "sort_order", "created_at", "pk"
    )
    serializer_class = ProposalSerializer
    http_method_names = ["get", "patch", "head", "options"]

    def get_queryset(self):
        return super().get_queryset().order_by("sort_order", "created_at", "pk")


class CopySerializer(serializers.Serializer):
    controls = serializers.ListField(child=serializers.UUIDField(), allow_empty=False)
    rationale = serializers.CharField()


class CopyResultSerializer(serializers.Serializer):
    selected = serializers.IntegerField()
    created = serializers.IntegerField()


class PlanningCommitmentViewSet(PlanningPlanContentViewSet):
    queryset = m.PlanningManagementCommitment.objects.select_related(
        "plan_revision__plan__cycle", "action", "baseline"
    ).order_by("sort_order", "created_at", "pk")
    serializer_class = CommitmentSerializer

    def get_queryset(self):
        queryset = super().get_queryset()
        user = self.request.user
        restricted_ids = [
            cycle.pk for cycle in scoped_planning_cycles(user) if can_view_cycle(user, cycle, restricted=True)
        ]

        return queryset.filter(
            Q(plan_revision__plan__cycle_id__in=restricted_ids)
            | (~Q(action__visibility="RESTRICTED") & ~Q(action__annex__visibility="RESTRICTED"))
        ).order_by("sort_order", "created_at", "pk")

    @extend_schema(request=CopySerializer, responses=CopyResultSerializer)
    @action(detail=True, methods=["post"], url_path="copy-controls")
    def copy_controls(self, request, pk=None):
        item = self.get_object()
        values = CopySerializer(data=request.data)
        values.is_valid(raise_exception=True)
        if not item.baseline_id:
            raise serializers.ValidationError(gettext("The commitment has no baseline."))
        try:
            result = pdca.copy_catalog_controls(
                actor=request.user,
                revision=item.plan_revision,
                baseline=item.baseline,
                control_ids=values.validated_data["controls"],
                rationale=values.validated_data["rationale"],
            )
        except DjangoValidationError as exc:
            raise serializers.ValidationError(exc.messages) from exc
        return Response(result)


class AuthorizationSerializer(serializers.ModelSerializer):
    def get_fields(self):
        fields = super().get_fields()
        request = self.context.get("request")
        if request and request.user.is_authenticated and "action" in fields:
            fields["action"].queryset = _visible_actions_for_user(request.user)
        return fields

    class Meta:
        model = m.PlanningExecutionAuthorization
        fields = "__all__"
        read_only_fields = [
            "requested_by",
            "recorded_by",
            "reference",
            "evidence_url",
            "evidence",
            "evidence_name",
            "decided_on",
            "opinion",
            "decision",
            "decided_at",
            "snapshot",
        ]


class AuthorizationDecisionSerializer(serializers.Serializer):
    approve = serializers.BooleanField()
    reference = serializers.CharField()
    evidence_url = serializers.URLField(required=False, allow_blank=True, default="")
    decided_on = serializers.DateField(required=False, allow_null=True, default=None)
    opinion = serializers.CharField(required=False, allow_blank=True, default="")
    evidence = serializers.FileField(required=False, allow_null=True, default=None)


class PlanningActionAccessMixin:
    permission_classes = [permissions.IsAuthenticated]
    action_path = "action"

    def get_queryset(self):
        actions = _visible_actions_for_user(self.request.user)
        return self.queryset.filter(**{f"{self.action_path}__in": actions}).order_by("-created_at", "pk")

    def check_action(self, action_item):
        revision = action_item.plan_revision
        if (
            not scoped_planning_cycles(self.request.user).filter(pk=revision.plan.cycle_id).exists()
            or not visible_actions(revision, self.request.user).filter(pk=action_item.pk).exists()
        ):
            raise serializers.ValidationError(gettext("The commitment is beyond your access."))


class PlanningAuthorizationViewSet(PlanningActionAccessMixin, viewsets.ModelViewSet):
    queryset = m.PlanningExecutionAuthorization.objects.select_related(
        "action__plan_revision__plan__cycle"
    ).order_by("-created_at", "pk")
    serializer_class = AuthorizationSerializer
    http_method_names = ["get", "post", "head", "options"]

    def perform_create(self, serializer):
        self.check_action(serializer.validated_data["action"])
        try:
            serializer.instance = pdca.request_authorization(
                actor=self.request.user, **serializer.validated_data
            )
        except DjangoValidationError as exc:
            raise serializers.ValidationError(exc.messages) from exc

    @extend_schema(request=AuthorizationDecisionSerializer, responses=AuthorizationSerializer)
    @action(detail=True, methods=["post"], url_path="decide")
    def decide(self, request, pk=None):
        authorization = self.get_object()
        values = AuthorizationDecisionSerializer(data=request.data)
        values.is_valid(raise_exception=True)
        try:
            item = pdca.decide_authorization(
                actor=request.user, authorization=authorization, **values.validated_data
            )
        except DjangoValidationError as exc:
            raise serializers.ValidationError(exc.messages) from exc
        return Response(self.get_serializer(item).data)


class ReviewSerializer(serializers.ModelSerializer):
    def get_fields(self):
        fields = super().get_fields()
        request = self.context.get("request")
        if request and request.user.is_authenticated:
            if "action" in fields:
                fields["action"].queryset = _visible_actions_for_user(request.user)
            if "period" in fields:
                fields["period"].queryset = m.PlanningMonitoringPeriod.objects.filter(
                    plan_revision__plan__cycle__in=scoped_planning_cycles(request.user)
                )
        return fields

    class Meta:
        model = m.PlanningManagementReview
        fields = "__all__"
        read_only_fields = ["updated_by"]


class PlanningReviewViewSet(PlanningActionAccessMixin, viewsets.ModelViewSet):
    queryset = m.PlanningManagementReview.objects.select_related(
        "period__plan_revision__plan__cycle", "action"
    ).order_by("-created_at", "pk")
    serializer_class = ReviewSerializer

    @transaction.atomic
    def _save(self, serializer):
        from work.project_services import lock_graph

        lock_graph()
        if serializer.instance is not None:
            period_id = m.PlanningManagementReview.objects.values_list("period_id", flat=True).get(
                pk=serializer.instance.pk
            )
            m.PlanningMonitoringPeriod.objects.select_for_update().get(pk=period_id)
            serializer.instance = (
                m.PlanningManagementReview.objects.select_for_update(of=("self",))
                .select_related("period__plan_revision__plan__cycle", "action")
                .get(pk=serializer.instance.pk)
            )
        action_item = serializer.validated_data.get("action") or serializer.instance.action
        period = serializer.validated_data.get("period") or serializer.instance.period
        self.check_action(action_item)
        if period.plan_revision_id != action_item.plan_revision_id:
            raise serializers.ValidationError(
                {"period": gettext("The monitoring period does not belong to this plan review.")}
            )
        ensure_cycle_monitor(self.request.user, action_item.plan_revision.plan.cycle)
        if serializer.instance and (
            serializer.instance.action_id != action_item.pk or serializer.instance.period_id != period.pk
        ):
            raise serializers.ValidationError(gettext("An analysis cannot change action or period."))
        try:
            serializer.save(updated_by=self.request.user)
        except DjangoValidationError as exc:
            raise serializers.ValidationError(exc.messages) from exc

    def perform_create(self, serializer):
        self._save(serializer)

    def perform_update(self, serializer):
        self._save(serializer)

    def perform_destroy(self, instance):
        ensure_cycle_monitor(self.request.user, instance.action.plan_revision.plan.cycle)
        try:
            instance.delete()
        except DjangoValidationError as exc:
            raise serializers.ValidationError(exc.messages) from exc


class ImprovementSerializer(serializers.ModelSerializer):
    def get_fields(self):
        from work.permissions import task_queryset_for_user

        fields = super().get_fields()
        request = self.context.get("request")
        if request and request.user.is_authenticated:
            if "review" in fields:
                fields["review"].queryset = m.PlanningManagementReview.objects.filter(
                    action__in=_visible_actions_for_user(request.user)
                )
            if "task" in fields:
                fields["task"].queryset = task_queryset_for_user(request.user)
        return fields

    class Meta:
        model = m.PlanningImprovement
        fields = "__all__"
        read_only_fields = ["verified_by", "verification", "completed_at"]


class VerificationSerializer(serializers.Serializer):
    verification = serializers.CharField()


class PlanningImprovementViewSet(PlanningActionAccessMixin, viewsets.ModelViewSet):
    queryset = m.PlanningImprovement.objects.select_related(
        "review__action__plan_revision__plan__cycle"
    ).order_by("-created_at", "pk")
    action_path = "review__action"
    serializer_class = ImprovementSerializer
    http_method_names = ["get", "post", "patch", "head", "options"]

    @transaction.atomic
    def _save(self, serializer):
        from work.permissions import task_queryset_for_user
        from work.project_services import lock_graph

        lock_graph()
        if serializer.instance is not None:
            period_id = m.PlanningImprovement.objects.values_list("review__period_id", flat=True).get(
                pk=serializer.instance.pk
            )
            m.PlanningMonitoringPeriod.objects.select_for_update().get(pk=period_id)
            serializer.instance = (
                m.PlanningImprovement.objects.select_for_update(of=("self",))
                .select_related("review__action__plan_revision__plan__cycle", "task", "owner")
                .get(pk=serializer.instance.pk)
            )
        review = serializer.validated_data.get("review") or serializer.instance.review
        self.check_action(review.action)
        ensure_cycle_monitor(self.request.user, review.action.plan_revision.plan.cycle)
        if serializer.instance and serializer.instance.review_id != review.pk:
            raise serializers.ValidationError(gettext("The improvement cannot change analysis."))
        data = serializer.validated_data
        task = data.get("task")
        if task and not task_queryset_for_user(self.request.user).filter(pk=task.pk).exists():
            raise serializers.ValidationError({"task": gettext("The task is beyond your access.")})
        try:
            if serializer.instance is None:
                # As the page: the owner gets a task of their own, or at least a notice.
                serializer.instance = pdca.create_improvement(
                    actor=self.request.user,
                    review=review,
                    description=data["description"],
                    owner=data["owner"],
                    due_date=data["due_date"],
                    task=task,
                )
                return
            if "task" in data and task != serializer.instance.task:
                # Its task is what verification waits for: swapping it would skip the work.
                if serializer.instance.task_id:
                    raise serializers.ValidationError(
                        {"task": gettext("The improvement cannot change task.")}
                    )
            task = data.get("task", serializer.instance.task)
            owner = data.get("owner", serializer.instance.owner)
            # A new owner keeps the task only if it is theirs, as a new task must be.
            if task != serializer.instance.task or owner != serializer.instance.owner:
                if task and task.assignee_id != owner.pk:
                    raise serializers.ValidationError(
                        {
                            "task": gettext(
                                "Choose a task assigned to the improvement owner, or leave it empty to create one."
                            )
                        }
                    )
            serializer.save()
        except DjangoValidationError as exc:
            raise serializers.ValidationError(exc.messages) from exc

    def perform_create(self, serializer):
        self._save(serializer)

    def perform_update(self, serializer):
        self._save(serializer)

    @extend_schema(request=VerificationSerializer, responses=ImprovementSerializer)
    @action(detail=True, methods=["post"], url_path="verify")
    def verify(self, request, pk=None):
        improvement = self.get_object()
        values = VerificationSerializer(data=request.data)
        values.is_valid(raise_exception=True)
        try:
            item = pdca.verify_improvement(
                actor=request.user, improvement=improvement, **values.validated_data
            )
        except DjangoValidationError as exc:
            raise serializers.ValidationError(exc.messages) from exc
        return Response(self.get_serializer(item).data)


class PDCASerializer(serializers.Serializer):
    id = serializers.UUIDField()
    management = serializers.JSONField()
    coverage = serializers.JSONField()


class PlanningPDCAViewSet(viewsets.ReadOnlyModelViewSet):
    queryset = m.ICTPlanRevision.objects.select_related("plan__cycle").order_by("-created_at", "pk")
    permission_classes = [permissions.IsAuthenticated]
    serializer_class = PDCASerializer
    http_method_names = ["get", "head", "options"]

    def get_queryset(self):
        return self.queryset.filter(plan__cycle__in=scoped_planning_cycles(self.request.user)).order_by(
            "-created_at", "pk"
        )

    def get_serializer(self, instance=None, *args, **kwargs):
        if instance is not None:
            many = kwargs.get("many", False)
            items = instance if many else [instance]
            payloads = []
            for revision in items:
                restricted = can_view_cycle(self.request.user, revision.plan.cycle, restricted=True)
                management = (
                    revision.snapshot.get("restricted" if restricted else "internal", {}).get(
                        "management", {}
                    )
                    if revision.state in {"APPROVED", "SUPERSEDED"}
                    else pdca.management_payload(revision, restricted=restricted)
                )
                lineage = (
                    m.revision_lineage_map(revision)
                    if revision.plan.kind == m.ICTPlanKind.STRATEGIC
                    else None
                )
                payloads.append(
                    {
                        "id": revision.pk,
                        "management": management,
                        "coverage": [
                            pdca.action_coverage(item, lineage)
                            for item in visible_actions(revision, self.request.user)
                        ],
                    }
                )
            instance = payloads if many else payloads[0]
        return super().get_serializer(instance, *args, **kwargs)
