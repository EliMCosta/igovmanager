"""Enterprise architecture, versioned solution assessments and investment allocations."""

from copy import copy

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import MinValueValidator
from django.db import models
from django.utils.translation import gettext_lazy as _

from core.fields import MoneyField
from governance.models.catalog import ReferenceValueKind
from governance.models.planning import PlanningScope
from governance.release_models import ValidatedRecord
from governance.topology_models import NodeKind


class ArchitectureLayer(models.TextChoices):
    MOTIVATION = "MOTIVATION", _("Motivation and governance")
    BUSINESS = "BUSINESS", _("Business")
    DATA = "DATA", _("Data")
    APPLICATION = "APPLICATION", _("Application")
    TECHNOLOGY = "TECHNOLOGY", _("Technology")


APPLICATION_RESOURCE_NODE_KINDS = frozenset(
    {NodeKind.APPLICATION, NodeKind.PRODUCT, NodeKind.BUSINESS_SERVICE}
)
MOTIVATION_ELEMENT_KINDS = frozenset({"PRINCIPLE", "REQUIREMENT", "DECISION", "GAP"})
BUSINESS_ELEMENT_KINDS = frozenset({"VALUE_STREAM", "CAPABILITY", "PUBLIC_SERVICE", "PROCESS"})


class ArchitectureRecord(ValidatedRecord):
    unit = models.ForeignKey("core.OrganizationUnit", on_delete=models.PROTECT)
    owner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    title = models.CharField(_("Title"), max_length=240)
    visibility = models.CharField(
        max_length=12,
        choices=[("INTERNAL", _("Internal")), ("RESTRICTED", _("Restricted"))],
        default="INTERNAL",
    )

    class Meta:
        abstract = True
        ordering = ["title", "pk"]

    def __str__(self):
        return self.title

    def clean(self):
        if not self._state.adding and type(self).objects.get(pk=self.pk).unit_id != self.unit_id:
            raise ValidationError(_("The responsible unit is immutable."))


class ArchitectureElement(ArchitectureRecord):
    class Kind(models.TextChoices):
        CAPABILITY = "CAPABILITY", _("Organizational capability")
        PROCESS = "PROCESS", _("Business process")
        PUBLIC_SERVICE = "PUBLIC_SERVICE", _("Public service (Service charter)")
        DATA = "DATA", _("Data entity or dataset")
        INTERFACE = "INTERFACE", _("Application interface")
        PRINCIPLE = "PRINCIPLE", _("Architecture principle")
        RESOURCE = "RESOURCE", _("Catalog resource")
        VALUE_STREAM = "VALUE_STREAM", _("Value stream")
        REQUIREMENT = "REQUIREMENT", _("Architecture requirement")
        DECISION = "DECISION", _("Architecture decision")
        GAP = "GAP", _("Architecture gap")

    kind = models.CharField(max_length=16, choices=Kind.choices)
    code = models.CharField(max_length=80)
    description = models.TextField(_("Purpose and scope"))
    beneficiaries = models.TextField(blank=True)
    inputs = models.TextField(blank=True)
    outputs = models.TextField(blank=True)
    classification = models.CharField(_("Information classification"), max_length=120, blank=True)
    authoritative_source = models.URLField(_("Authoritative source"), blank=True)
    source_evidence = models.TextField(_("Source and evidence"))
    next_review = models.DateField()
    parent = models.ForeignKey(
        "self", on_delete=models.PROTECT, null=True, blank=True, related_name="children"
    )
    capability = models.OneToOneField(
        "governance.ReferenceValue", on_delete=models.PROTECT, null=True, blank=True
    )
    resource = models.OneToOneField(
        "governance.TopologyNode", on_delete=models.PROTECT, null=True, blank=True
    )
    value_stream = models.OneToOneField(
        "governance.ValueStream", on_delete=models.PROTECT, null=True, blank=True
    )
    guiding_revision = models.ForeignKey(
        "governance.GuidingDocumentRevision", on_delete=models.PROTECT, null=True, blank=True
    )
    decision = models.OneToOneField(
        "governance.GovernanceDecision", on_delete=models.PROTECT, null=True, blank=True
    )
    objectives = models.ManyToManyField("governance.InstitutionalObjective", blank=True)
    state = models.CharField(
        max_length=12,
        default="DRAFT",
        editable=False,
        choices=[
            ("DRAFT", _("Pending verification")),
            ("VERIFIED", _("Verified")),
            ("RETIRED", _("Retired")),
        ],
    )
    current_snapshot = models.JSONField(default=dict, blank=True, editable=False)
    verified_at = models.DateTimeField(null=True, editable=False)
    verified_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        editable=False,
        related_name="verified_architecture_elements",
    )

    class Meta(ArchitectureRecord.Meta):
        constraints = [models.UniqueConstraint(fields=["unit", "code"], name="architecture_element_code")]

    @property
    def togaf_layer(self) -> str:
        if self.kind in MOTIVATION_ELEMENT_KINDS:
            return ArchitectureLayer.MOTIVATION
        if self.kind in BUSINESS_ELEMENT_KINDS:
            return ArchitectureLayer.BUSINESS
        if self.kind == self.Kind.DATA:
            return ArchitectureLayer.DATA
        if self.kind == self.Kind.INTERFACE:
            return ArchitectureLayer.APPLICATION
        if self.kind == self.Kind.RESOURCE:
            if self.resource_id and self.resource.kind in APPLICATION_RESOURCE_NODE_KINDS:
                return ArchitectureLayer.APPLICATION
            return ArchitectureLayer.TECHNOLOGY
        return ArchitectureLayer.MOTIVATION

    def get_togaf_layer_display(self):
        return ArchitectureLayer(self.togaf_layer).label

    def clean(self):
        super().clean()
        expected = {
            "CAPABILITY": "capability",
            "RESOURCE": "resource",
            "VALUE_STREAM": "value_stream",
            "DECISION": "decision",
        }
        for field in ("capability", "resource", "value_stream", "decision"):
            if bool(getattr(self, f"{field}_id")) != (expected.get(self.kind) == field):
                raise ValidationError(
                    {field: _("Select exactly the canonical identity required by this element type.")}
                )
        if self.capability_id and self.capability.kind != ReferenceValueKind.BUSINESS_CAPABILITY:
            raise ValidationError(_("Select an organizational capability reference."))
        if self.resource_id and self.resource.unit_id and self.resource.unit_id != self.unit_id:
            raise ValidationError(_("The catalog resource belongs to another unit."))
        if self.value_stream_id and self.value_stream.unit_id != self.unit_id:
            raise ValidationError(_("The value stream belongs to another unit."))
        if self.kind == "DATA" and (not self.classification or not self.authoritative_source):
            raise ValidationError(_("Data records require classification and an authoritative source."))
        if self.kind == "PUBLIC_SERVICE" and not self.authoritative_source:
            raise ValidationError(
                {"authoritative_source": _("Link the Service Charter entry for this public service.")}
            )
        if self.kind == "PRINCIPLE" and not self.guiding_revision_id:
            raise ValidationError(_("Link the guiding document for this principle."))
        # A retired principle may keep a revoked source: retiring it is how the stale link is resolved.
        if (
            self.guiding_revision_id
            and self.state != "RETIRED"
            and self.guiding_revision.state not in {"APPROVED", "SUPERSEDED"}
        ):
            raise ValidationError(_("Select an approved guiding document revision."))
        if self.parent_id:
            if self.kind not in {"CAPABILITY", "PROCESS"} or self.parent.kind != self.kind:
                raise ValidationError(
                    _("Only capabilities and business processes have same-type hierarchies.")
                )
            seen = {self.pk}
            cursor = self.parent
            while cursor:
                if cursor.pk in seen:
                    raise ValidationError(_("An architecture hierarchy cannot contain cycles."))
                seen.add(cursor.pk)
                cursor = cursor.parent
        if not self._state.adding:
            old = type(self).objects.get(pk=self.pk)
            if any(
                getattr(old, f) != getattr(self, f)
                for f in ("kind", "capability_id", "resource_id", "value_stream_id", "decision_id")
            ):
                raise ValidationError(_("The canonical architecture identity is immutable."))


class ArchitectureRelation(ArchitectureRecord):
    source = models.ForeignKey(
        ArchitectureElement, on_delete=models.PROTECT, related_name="outgoing_relations"
    )
    target = models.ForeignKey(
        ArchitectureElement, on_delete=models.PROTECT, related_name="incoming_relations"
    )
    kind = models.CharField(
        max_length=16,
        choices=[
            ("REALIZED_BY", _("Realized by process")),
            ("SUPPORTED_BY", _("Process supported by resource")),
            ("PRODUCES", _("Produces data")),
            ("USES", _("Uses data")),
            ("INTEGRATES", _("Integrates with")),
            ("CONTAINS", _("Value stream includes process")),
            ("ENABLED_BY", _("Enabled by capability")),
            ("GOVERNED_BY", _("Governed by principle")),
            ("SATISFIES", _("Satisfies requirement")),
            ("DECIDED_BY", _("Governed by decision")),
            ("ALIGNED_WITH", _("Aligned with IT process")),
            ("AFFECTS", _("Gap affects element")),
        ],
    )
    rationale = models.TextField(_("Meaning and evidence"))
    state = models.CharField(
        max_length=12,
        default="DRAFT",
        editable=False,
        choices=[
            ("DRAFT", _("Pending verification")),
            ("VERIFIED", _("Verified")),
            ("RETIRED", _("Retired")),
        ],
    )
    current_snapshot = models.JSONField(default=dict, blank=True, editable=False)

    class Meta(ArchitectureRecord.Meta):
        constraints = [
            models.UniqueConstraint(
                fields=["source", "target", "kind"], name="architecture_relation_identity"
            )
        ]

    ALLOWED_ENDPOINTS = {
        "REALIZED_BY": (frozenset({"CAPABILITY", "PUBLIC_SERVICE"}), frozenset({"PROCESS"})),
        "SUPPORTED_BY": (frozenset({"PROCESS"}), frozenset({"RESOURCE"})),
        "PRODUCES": (frozenset({"RESOURCE", "PROCESS", "INTERFACE"}), frozenset({"DATA"})),
        "USES": (frozenset({"RESOURCE", "PROCESS", "INTERFACE"}), frozenset({"DATA"})),
        "INTEGRATES": (frozenset({"RESOURCE", "INTERFACE"}), frozenset({"RESOURCE", "INTERFACE"})),
        "CONTAINS": (frozenset({"VALUE_STREAM"}), frozenset({"PROCESS"})),
        "ENABLED_BY": (frozenset({"VALUE_STREAM"}), frozenset({"CAPABILITY"})),
        "GOVERNED_BY": (frozenset(ArchitectureElement.Kind.values), frozenset({"PRINCIPLE"})),
        "SATISFIES": (frozenset({"PROCESS", "RESOURCE", "INTERFACE"}), frozenset({"REQUIREMENT"})),
        "DECIDED_BY": (frozenset(ArchitectureElement.Kind.values), frozenset({"DECISION"})),
        "ALIGNED_WITH": (frozenset({"PROCESS"}), frozenset({"RESOURCE"})),
        "AFFECTS": (frozenset({"GAP"}), frozenset(ArchitectureElement.Kind.values) - {"GAP"}),
    }

    def clean(self):
        super().clean()
        if not self.source_id or not self.target_id:
            return
        pair = self.ALLOWED_ENDPOINTS.get(self.kind)
        if (
            self.source_id == self.target_id
            or not pair
            or self.source.kind not in pair[0]
            or self.target.kind not in pair[1]
        ):
            raise ValidationError(_("Invalid enterprise relationship endpoints."))
        resource_types = {
            "SUPPORTED_BY": {"APPLICATION", "PRODUCT", "BUSINESS_SERVICE", "TECHNICAL_SERVICE"},
            "ALIGNED_WITH": {"IT_PROCESS"},
        }
        if self.kind in resource_types and self.target.resource.kind not in resource_types[self.kind]:
            raise ValidationError(_("Invalid enterprise relationship endpoints."))
        if self.kind in {"PRODUCES", "USES", "INTEGRATES"}:
            endpoints = (self.source, self.target) if self.kind == "INTEGRATES" else (self.source,)
            for endpoint in endpoints:
                if endpoint.resource_id and endpoint.resource.kind not in {
                    NodeKind.APPLICATION,
                    NodeKind.PRODUCT,
                    NodeKind.BUSINESS_SERVICE,
                    NodeKind.TECHNICAL_SERVICE,
                }:
                    raise ValidationError(_("Invalid enterprise relationship endpoints."))
        if self.source.unit_id != self.unit_id:
            raise ValidationError(_("The relationship is maintained by the source unit."))
        if (
            self.source.visibility == "RESTRICTED" or self.target.visibility == "RESTRICTED"
        ) and self.visibility != "RESTRICTED":
            raise ValidationError(_("The relationship must preserve restricted visibility."))


class ArchitectureSnapshot(ArchitectureRecord):
    content = models.JSONField(editable=False)
    digest = models.CharField(max_length=64, editable=False)
    captured_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        editable=False,
        related_name="architecture_snapshots",
    )

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise ValidationError(_("Architecture snapshots are immutable."))
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError(_("Preserve the architecture snapshot history."))


class ArchitectureScenario(ArchitectureRecord):
    baseline = models.ForeignKey(ArchitectureSnapshot, on_delete=models.PROTECT)
    plan_revision = models.ForeignKey(
        "governance.ICTPlanRevision", on_delete=models.PROTECT, related_name="architecture_scenarios"
    )
    target_description = models.TextField(_("Target architecture"))
    gaps = models.TextField(_("Gaps and justification"))
    transition_strategy = models.TextField(_("Migration, coexistence and retirement"))

    def clean(self):
        super().clean()
        if (
            not self._state.adding
            and type(self).objects.get(pk=self.pk).plan_revision_id != self.plan_revision_id
        ):
            raise ValidationError(_("The canonical architecture identity is immutable."))
        if self.plan_revision_id and self.unit_id:
            cycle = self.plan_revision.plan.cycle
            if (
                cycle.scope != PlanningScope.INSTITUTIONAL
                and not cycle.covered_units.filter(pk=self.unit_id).exists()
            ):
                raise ValidationError(_("The catalog resource belongs to another unit."))
        if self.plan_revision_id and self.plan_revision.state not in {"DRAFT", "RETURNED"}:
            raise ValidationError(_("Architecture proposals belong to an editable plan revision."))
        if self.baseline_id and self.baseline.unit_id != self.unit_id:
            raise ValidationError(_("Select a baseline from this unit."))
        if self.baseline_id and "elements" not in (self.baseline.content or {}):
            raise ValidationError(_("Select an architecture baseline snapshot."))


class ArchitectureTransition(ArchitectureRecord):
    scenario = models.ForeignKey(ArchitectureScenario, on_delete=models.PROTECT, related_name="transitions")
    element = models.ForeignKey(ArchitectureElement, on_delete=models.PROTECT)
    action = models.ForeignKey(
        "governance.PlanningAction", on_delete=models.PROTECT, related_name="architecture_transitions"
    )
    kind = models.CharField(
        max_length=12,
        choices=[
            (code, label)
            for code, label in (
                ("CREATE", _("Create")),
                ("CHANGE", _("Change")),
                ("INTEGRATE", _("Integrate")),
                ("REPLACE", _("Replace")),
                ("CONSOLIDATE", _("Consolidate")),
                ("RETIRE", _("Retire")),
            )
        ],
    )
    target_definition = models.TextField(_("Expected change and acceptance criteria"))
    addressed_gaps = models.ManyToManyField(
        ArchitectureElement,
        blank=True,
        related_name="addressing_transitions",
        verbose_name=_("Addressed gaps"),
    )
    target_attributes = models.JSONField(
        _("Target metadata"),
        default=dict,
        blank=True,
        help_text=_(
            "Approved metadata changes: title, description, beneficiaries, inputs, outputs, classification, authoritative_source."
        ),
    )
    realization_evidence = models.TextField(blank=True, editable=False)
    realized_at = models.DateTimeField(null=True, editable=False)
    realized_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        editable=False,
        related_name="realized_architecture_transitions",
    )
    release_stage = models.ForeignKey(
        "governance.ReleaseStage", on_delete=models.PROTECT, null=True, blank=True, editable=False
    )
    change = models.ForeignKey(
        "governance.ChangeAssessment", on_delete=models.PROTECT, null=True, blank=True, editable=False
    )

    def clean(self):
        super().clean()
        if not self._state.adding:
            old = type(self).objects.get(pk=self.pk)
            if old.scenario_id != self.scenario_id:
                raise ValidationError(_("The canonical architecture identity is immutable."))
            if old.realized_at and any(
                getattr(old, field.attname) != getattr(self, field.attname)
                for field in self._meta.fields
                if field.name != "updated_at"
            ):
                raise ValidationError(_("Preserve the architecture snapshot history."))
        allowed = {
            "title",
            "description",
            "beneficiaries",
            "inputs",
            "outputs",
            "classification",
            "authoritative_source",
        }
        if (
            not isinstance(self.target_attributes, dict)
            or set(self.target_attributes) - allowed
            or any(not isinstance(value, str) for value in self.target_attributes.values())
        ):
            raise ValidationError(_("Target metadata contains unsupported fields or values."))
        if self.element_id and self.target_attributes:
            proposed = copy(self.element)
            for field, value in self.target_attributes.items():
                setattr(proposed, field, value)
            try:
                proposed.full_clean()
            except ValidationError as exc:
                raise ValidationError(exc.messages) from exc
        if (
            self.scenario_id
            and self.action_id
            and self.action.plan_revision_id != self.scenario.plan_revision_id
        ):
            raise ValidationError(_("The transition action must belong to the scenario's plan revision."))
        if self.element_id and self.element.unit_id != self.unit_id:
            raise ValidationError(_("The transition element belongs to another unit."))


class PlanningSolutionAssessment(ValidatedRecord):
    solution = models.OneToOneField(
        "governance.PlanningSolution",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="assessment",
    )

    plan_revision = models.ForeignKey(
        "governance.ICTPlanRevision", on_delete=models.PROTECT, related_name="solution_assessments"
    )
    demand = models.ForeignKey(
        "governance.PlanningDemand",
        on_delete=models.PROTECT,
        related_name="solution_assessments",
        null=True,
        blank=True,
        editable=False,
    )
    option = models.ForeignKey("governance.PlanningSolutionOption", on_delete=models.PROTECT)
    scenario = models.ForeignKey(ArchitectureScenario, on_delete=models.PROTECT, null=True, blank=True)
    requirements = models.TextField(_("Essential requirements and acceptance criteria"))
    catalog_analysis = models.TextField(_("Catalog and existing initiatives examined"))
    conclusion = models.CharField(
        max_length=16,
        choices=[
            ("EXISTING", _("Existing solution meets the need")),
            ("ADAPT", _("Viable adaptation")),
            ("GAP", _("Existing alternatives are insufficient")),
        ],
    )
    complementary_scope = models.TextField(_("Additional spending strictly required"), blank=True)
    procurement_scope = models.TextField(_("Authorized acquisition scope"), blank=True)
    comparison_years = models.PositiveSmallIntegerField(default=1, validators=[MinValueValidator(1)])
    dimensions = models.JSONField(
        default=dict, help_text=_("For each dimension: applicable, conclusion, evidence.")
    )
    elements = models.ManyToManyField(ArchitectureElement, blank=True)
    contracts = models.ManyToManyField("governance.Contract", blank=True)
    risks = models.ManyToManyField("governance.GovernanceRisk", blank=True)
    controls = models.ManyToManyField("compliance.ProgramControl", blank=True)
    continuity_plans = models.ManyToManyField("governance.ContinuityPlan", blank=True)
    projects = models.ManyToManyField("work.Project", blank=True)
    state = models.CharField(
        max_length=12,
        default="DRAFT",
        editable=False,
        choices=[("DRAFT", _("Draft")), ("COMPLETE", _("Consolidated"))],
    )
    snapshot = models.JSONField(default=dict, blank=True, editable=False)
    completed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, editable=False
    )
    completed_at = models.DateTimeField(null=True, editable=False)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["plan_revision", "demand"], name="planning_assessment_need_revision"
            )
        ]

    def __str__(self):
        return str(self.solution or self.demand)

    def clean(self):
        if self.solution_id and (
            self.solution.plan_revision_id != self.plan_revision_id
            or self.option_id
            and self.option.solution_id != self.solution_id
        ):
            raise ValidationError(_("The assessment and alternative must belong to this solution revision."))
        if (
            not self.solution_id
            and self.option_id
            and self.demand_id
            and self.option.demand_id != self.demand_id
        ):
            raise ValidationError(_("Select an alternative belonging to this need."))
        if self.scenario_id and self.scenario.plan_revision_id != self.plan_revision_id:
            raise ValidationError(_("The scenario must belong to this plan revision."))
        if not self._state.adding:
            old = type(self).objects.get(pk=self.pk)
            if (old.plan_revision_id, old.solution_id, old.demand_id) != (
                self.plan_revision_id,
                self.solution_id,
                self.demand_id,
            ):
                raise ValidationError(_("The assessment identity is immutable."))


class PlanningProcurementAllocation(ValidatedRecord):
    procurement = models.ForeignKey(
        "governance.PlanningProcurement", on_delete=models.PROTECT, related_name="allocations"
    )
    assessment = models.ForeignKey(PlanningSolutionAssessment, on_delete=models.PROTECT)
    # Projected disbursement of the procurement on one budget item: an action, fiscal year and category.
    # Blank only on allocations recorded per action and year, pending their distribution among items.
    budget_item = models.ForeignKey(
        "governance.PlanningBudgetItem",
        on_delete=models.PROTECT,
        null=True,
        related_name="procurement_allocations",
        verbose_name=_("Budget item"),
    )
    action = models.ForeignKey(
        "governance.PlanningAction",
        on_delete=models.PROTECT,
        related_name="procurement_allocations",
        editable=False,
    )
    fiscal_year = models.PositiveSmallIntegerField(editable=False)
    amount = MoneyField(
        _("Projected amount"), max_digits=20, decimal_places=4, validators=[MinValueValidator(0)]
    )
    scope = models.TextField(_("Authorized procurement scope"))

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["procurement", "budget_item"], name="procurement_budget_item")
        ]

    def __str__(self):
        return f"{self.procurement} · {self.fiscal_year}"

    def _follow_budget_item(self):
        if self.budget_item_id:
            self.action_id, self.fiscal_year = self.budget_item.action_id, self.budget_item.fiscal_year

    def save(self, *args, **kwargs):
        self._follow_budget_item()
        return super().save(*args, **kwargs)

    def clean(self):
        self._follow_budget_item()
        if self.budget_item_id and not self.budget_item.action_id:
            raise ValidationError(_("Select a budget item of a plan action."))
        if (
            self.assessment_id
            and self.action_id
            and self.assessment.plan_revision_id != self.action.plan_revision_id
        ):
            raise ValidationError(_("The assessment and action must belong to the same revision."))
        if (
            self.assessment_id
            and self.procurement_id
            and not (
                self.assessment.solution.needs.filter(
                    inventory_item_id__in=self.procurement.demand_ids()
                ).exists()
                if self.assessment.solution_id
                else self.assessment.demand_id in self.procurement.demand_ids()
            )
        ):
            raise ValidationError(_("The authorization must cover the procurement need."))
        if (
            self.action_id
            and self.fiscal_year is not None
            and not self.action.plan_revision.start_date.year
            <= self.fiscal_year
            <= self.action.plan_revision.end_date.year
        ):
            raise ValidationError(_("The allocation year is outside the authorized plan."))


class PlanningOperationalHandover(ValidatedRecord):
    action = models.OneToOneField(
        "governance.PlanningAction", on_delete=models.PROTECT, related_name="operational_handover"
    )
    owner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    service = models.ForeignKey("governance.Service", on_delete=models.PROTECT, null=True, blank=True)
    support = models.TextField(_("Support responsibility and escalation"))
    knowledge = models.TextField(_("Knowledge, training and migration evidence"))
    service_levels = models.TextField(_("Service agreements or justified non-applicability"))
    monitoring = models.TextField(_("Monitoring and observability"))
    recovery = models.TextField(_("Recovery plans and exercises or justified non-applicability"))
    acceptance = models.TextField(_("Delivery acceptance evidence"))
    task = models.ForeignKey("work.Task", on_delete=models.PROTECT, null=True, blank=True)
    release_stage = models.ForeignKey(
        "governance.ReleaseStage", on_delete=models.PROTECT, null=True, blank=True
    )
    accepted_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        editable=False,
        related_name="accepted_planning_handovers",
    )
    accepted_at = models.DateTimeField(null=True, editable=False)
    snapshot = models.JSONField(default=dict, blank=True, editable=False)

    def __str__(self):
        return str(self.action)

    def clean(self):
        if not self._state.adding:
            old = type(self).objects.get(pk=self.pk)
            if old.accepted_at or old.action_id != self.action_id:
                raise ValidationError(_("An accepted handover and its action identity are immutable."))
