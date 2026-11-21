"""HTTP API for the same scoped needs and outcomes services used by forms."""

from functools import cache

from django.core.exceptions import ObjectDoesNotExist
from django.core.exceptions import ValidationError as DjangoValidationError
from drf_spectacular.utils import extend_schema, inline_serializer
from rest_framework import decorators, mixins, permissions, response, serializers, viewsets

from governance import models as m
from governance.scoped_serializers import redact_relations, scope_relation_fields
from governance.services import planning_value as services
from governance.services.planning_access import scoped_planning_cycles


def run(fn, *args, **kwargs):
    try:
        return fn(*args, **kwargs)
    except DjangoValidationError as exc:
        raise serializers.ValidationError(exc.messages) from exc
    except ObjectDoesNotExist as exc:
        raise serializers.ValidationError("The referenced record is unavailable.") from exc


class ValueSerializer(serializers.ModelSerializer):
    def get_fields(self):
        request = self.context.get("request")
        return scope_relation_fields(
            super().get_fields(), request.user if request else None, services.related
        )

    def to_representation(self, instance):
        data = super().to_representation(instance)
        actor = self.context["request"].user
        redact_relations(data, instance, actor, services.related)
        return data

    def create(self, values):
        return run(services.save_record, self.context["request"].user, self.Meta.model(), values)

    def update(self, instance, values):
        return run(services.save_record, self.context["request"].user, instance, values)


class ValueViewSet(
    mixins.ListModelMixin,
    mixins.RetrieveModelMixin,
    mixins.CreateModelMixin,
    mixins.UpdateModelMixin,
    viewsets.GenericViewSet,
):
    permission_classes = [permissions.IsAuthenticated]

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):
            return self.model.objects.none()
        return services.visible(self.request.user, self.model)

    def get_serializer_class(self):
        return value_serializer(self.model)


@cache
def value_serializer(model):
    readonly = [f.name for f in model._meta.fields if not f.editable] + [
        "id",
        "created_at",
        "updated_at",
    ]
    return type(
        model.__name__ + "ValueSerializer",
        (ValueSerializer,),
        {
            "Meta": type(
                "Meta",
                (),
                {
                    "model": model,
                    "exclude": ["selected_option", "decision_reason", "decided_by", "decided_at"]
                    if model is m.PlanningDemand
                    else ["demand"]
                    if model is m.PlanningSolutionOption
                    else [],
                    "read_only_fields": readonly,
                },
            )
        },
    )


class DemandViewSet(ValueViewSet):
    model = m.PlanningDemand

    @decorators.action(detail=True, methods=["post"])
    def triage(self, request, pk=None):
        from governance.services import planning_assurance
        from work.models import Project

        class Triage(serializers.Serializer):
            disposition = serializers.ChoiceField(
                choices=[
                    row for row in m.PlanningDemand._meta.get_field("triage").choices if row[0] != "PENDING"
                ]
            )
            reason = serializers.CharField()
            service = serializers.PrimaryKeyRelatedField(
                queryset=services.related(request.user, m.Service), required=False, allow_null=True
            )
            project = serializers.PrimaryKeyRelatedField(
                queryset=planning_assurance.related(request.user, Project), required=False, allow_null=True
            )

        command = Triage(data=request.data)
        command.is_valid(raise_exception=True)
        item = run(planning_assurance.triage, request.user, self.get_object(), **command.validated_data)
        return response.Response(self.get_serializer(item).data)

    @decorators.action(detail=True, methods=["post"])
    def adopt(self, request, pk=None):
        class Adoption(serializers.Serializer):
            campaign = serializers.PrimaryKeyRelatedField(
                queryset=m.PlanningNeedCampaign.objects.filter(
                    foundation__cycle__in=scoped_planning_cycles(request.user)
                )
            )
            code = serializers.CharField(max_length=60)

        command = Adoption(data=request.data)
        command.is_valid(raise_exception=True)
        need = run(services.adopt_demand, request.user, self.get_object(), **command.validated_data)
        return response.Response({"need": str(need.pk)}, status=201)

    @decorators.action(detail=True, methods=["post"])
    def transition(self, request, pk=None):
        class Transition(serializers.Serializer):
            state = serializers.ChoiceField(choices=["OPEN", "VERIFY", "WITHDRAWN"])
            reason = serializers.CharField()

        command = Transition(data=request.data)
        command.is_valid(raise_exception=True)
        demand = run(services.transition_demand, request.user, self.get_object(), **command.validated_data)
        return response.Response(self.get_serializer(demand).data)

    @decorators.action(detail=True, methods=["post"])
    def review(self, request, pk=None):
        class Review(serializers.Serializer):
            measurement = serializers.PrimaryKeyRelatedField(
                queryset=services.related(request.user, m.IndicatorMeasurement)
            )
            outcome = serializers.ChoiceField(choices=["MET", "PARTIAL", "MISSED"])
            analysis = serializers.CharField()
            next_review = serializers.DateField(required=False, allow_null=True)

        command = Review(data=request.data)
        command.is_valid(raise_exception=True)
        review = run(services.review_result, request.user, self.get_object(), **command.validated_data)
        return response.Response(
            {"id": str(review.pk), "outcome": review.outcome, "snapshot": review.snapshot}, status=201
        )

    @decorators.action(detail=True, methods=["get"])
    def trace(self, request, pk=None):
        demand = self.get_object()
        rows = services.traceability(request.user, demand, grouped=False)
        return response.Response(
            {
                "state": demand.state,
                "commitments": [
                    {
                        "action": str(row["action"].pk),
                        "plan": str(row["action"].plan_revision.plan_id),
                        "plan_revision": str(row["action"].plan_revision_id),
                        "goal": str(row["goal"].pk) if row["goal"] else None,
                        "projects": [str(p.pk) for p in row["projects"]],
                        "official_progress": row["official"].progress_percent if row["official"] else None,
                    }
                    for row in rows
                ],
                "reviews": list(
                    services.visible(request.user, m.PlanningResultReview)
                    .filter(demand=demand)
                    .values("id", "outcome", "snapshot", "analysis", "next_review")
                ),
            }
        )


class LotViewSet(ValueViewSet):
    model = m.ProcurementLot

    def get_queryset(self):
        lots = super().get_queryset()
        if self.action != "award" or getattr(self, "swagger_fake_view", False):
            return lots
        # The contracts area awards lots of its units without access to the procurement itself.
        return (lots | services.awardable_lots(self.request.user)).distinct()

    @decorators.action(detail=True, methods=["post"])
    def award(self, request, pk=None):
        from core.models import CapabilityCode
        from core.permissions import action_capability_candidates, scope_queryset

        class Award(serializers.Serializer):
            # Awarding updates the contract, so only contracts the user may update are valid.
            contract = serializers.PrimaryKeyRelatedField(
                queryset=scope_queryset(
                    m.Contract.objects.all(),
                    request.user,
                    roles=action_capability_candidates(CapabilityCode.CONTRACTS_MANAGE, "update"),
                )
            )
            reason = serializers.CharField()
            awarded_on = serializers.DateField(required=False, allow_null=True)

        command = Award(data=request.data)
        command.is_valid(raise_exception=True)
        lot = run(services.award_lot, request.user, self.get_object(), **command.validated_data)
        return response.Response(self.get_serializer(lot).data)

    @decorators.action(detail=True, methods=["post"])
    def close(self, request, pk=None):
        class Close(serializers.Serializer):
            state = serializers.ChoiceField(choices=m.ProcurementLot.State.choices[2:])
            reason = serializers.CharField()

        command = Close(data=request.data)
        command.is_valid(raise_exception=True)
        lot = run(services.close_lot, request.user, self.get_object(), **command.validated_data)
        return response.Response(self.get_serializer(lot).data)


class SolutionViewSet(ValueViewSet):
    model = m.PlanningSolution

    @extend_schema(
        request=inline_serializer(
            name="PlanningSolutionSelection",
            fields={
                "option": serializers.UUIDField(),
                "reason": serializers.CharField(),
            },
        )
    )
    @decorators.action(detail=True, methods=["post"])
    def select(self, request, pk=None):
        from governance.services import planning_solutions

        solution = self.get_object()

        class Selection(serializers.Serializer):
            option = serializers.PrimaryKeyRelatedField(queryset=solution.options.all())
            reason = serializers.CharField()

        command = Selection(data=request.data)
        command.is_valid(raise_exception=True)
        solution = run(planning_solutions.select_option, request.user, solution, **command.validated_data)
        return response.Response(self.get_serializer(solution).data)

    @decorators.action(detail=True, methods=["get"])
    def pending(self, request, pk=None):
        from governance.services import planning_solutions

        solution = self.get_object()
        issues = (
            planning_solutions.choice_issues(solution, solution.selected_option)
            if solution.state == "SELECTED" and solution.selected_option_id
            else ["Select an alternative."]
        )
        return response.Response({"issues": issues})


SPECIAL = {"needs": DemandViewSet, "lots": LotViewSet, "solutions": SolutionViewSet}
VIEWSETS = {
    kind: SPECIAL.get(kind) or type(model.__name__ + "ValueViewSet", (ValueViewSet,), {"model": model})
    for kind, (model, _) in services.RESOURCES.items()
}
