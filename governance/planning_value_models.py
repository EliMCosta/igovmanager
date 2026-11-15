"""Continuing demand and value records, alongside immutable planning commitments."""

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import MinValueValidator
from django.db import models
from django.db.models import Max
from django.utils import timezone
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy, pgettext_lazy

from core.fields import MoneyField
from core.models import GovernanceSettings, TimeStampedUUIDModel
from governance.models import ICTPlanRevisionContent, PlanningNeedCategory, PlanningVisibility
from governance.models.documents import GuidingDocumentVisibility
from governance.models.planning import PlanningScope
from governance.release_models import ValidatedRecord


class ValueStream(ValidatedRecord):
    unit = models.ForeignKey("core.OrganizationUnit", on_delete=models.PROTECT)
    owner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    title = models.CharField(gettext_lazy("Value stream"), max_length=220)
    beneficiaries = models.TextField(gettext_lazy("Beneficiaries"))
    expected_outcome = models.TextField(gettext_lazy("Public value and expected outcome"))
    description = models.TextField(gettext_lazy("Activities and handoffs"))
    processes = models.ManyToManyField("governance.ITProcess", blank=True, related_name="value_streams")
    services = models.ManyToManyField("governance.Service", blank=True, related_name="value_streams")
    capabilities = models.ManyToManyField(
        "governance.ReferenceValue",
        blank=True,
        limit_choices_to={"kind": "BUSINESS_CAPABILITY"},
        related_name="value_streams",
        verbose_name=gettext_lazy("Enabling capabilities"),
    )

    class Meta:
        ordering = ["title", "pk"]

    def __str__(self):
        return self.title

    def clean(self):
        if not self._state.adding and type(self).objects.get(pk=self.pk).unit_id != self.unit_id:
            raise ValidationError(_("The responsible unit is immutable."))


class PlanningDemand(ValidatedRecord):
    triage_task = models.ForeignKey(
        "work.Task", on_delete=models.PROTECT, null=True, blank=True, editable=False
    )
    triage_improvement = models.ForeignKey(
        "governance.ServiceImprovement",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        editable=False,
        related_name="referred_demands",
    )
    operational_benefit = models.ForeignKey(
        "governance.ServiceBenefit",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        verbose_name=gettext_lazy("Operational outcome commitment"),
    )
    source_operation = models.OneToOneField(
        "integrations.OperationalRecord", on_delete=models.PROTECT, null=True, blank=True, editable=False
    )
    source_finding = models.OneToOneField(
        "compliance.ComplianceFinding", on_delete=models.PROTECT, null=True, blank=True, editable=False
    )
    source_contract = models.ForeignKey(
        "governance.Contract", on_delete=models.PROTECT, null=True, blank=True, editable=False
    )
    source_result = models.OneToOneField(
        "governance.PlanningResultReview",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        editable=False,
        related_name="followup_need",
    )
    essential_requirements = models.TextField(gettext_lazy("Essential requirements"), blank=True)
    beneficiaries = models.TextField(gettext_lazy("Beneficiaries"), blank=True)
    triage = models.CharField(
        max_length=16,
        default="PENDING",
        editable=False,
        choices=[
            ("PENDING", gettext_lazy("Awaiting triage")),
            ("OPERATION", gettext_lazy("Existing service")),
            ("IMPROVEMENT", gettext_lazy("Service improvement")),
            ("EXISTING", gettext_lazy("Existing initiative")),
            ("PLANNING", gettext_lazy("Plan investment")),
            ("DEFERRED", gettext_lazy("Deferred")),
        ],
    )
    triage_reason = models.TextField(blank=True, editable=False)
    triage_project = models.ForeignKey(
        "work.Project", on_delete=models.PROTECT, null=True, blank=True, editable=False
    )
    triage_service = models.ForeignKey(
        "governance.Service",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        editable=False,
        related_name="triaged_demands",
    )
    unit = models.ForeignKey("core.OrganizationUnit", on_delete=models.PROTECT)
    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="owned_demands"
    )
    requester = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, editable=False, related_name="submitted_demands"
    )
    title = models.CharField(gettext_lazy("Demand"), max_length=220)
    category = models.CharField(max_length=16, choices=PlanningNeedCategory.choices)
    description = models.TextField(gettext_lazy("Problem or opportunity"))
    justification = models.TextField(gettext_lazy("Why action is needed"))
    expected_outcome = models.TextField(gettext_lazy("Expected result"))
    visibility = models.CharField(max_length=12, choices=PlanningVisibility.choices, default="INTERNAL")
    value_stream = models.ForeignKey(
        ValueStream, on_delete=models.PROTECT, null=True, blank=True, related_name="demands"
    )
    institutional_objective = models.ForeignKey(
        "governance.InstitutionalObjective", on_delete=models.PROTECT, null=True, blank=True
    )
    service = models.ForeignKey("governance.Service", on_delete=models.PROTECT, null=True, blank=True)
    process = models.ForeignKey("governance.ITProcess", on_delete=models.PROTECT, null=True, blank=True)
    source_improvement = models.OneToOneField(
        "governance.ServiceImprovement", on_delete=models.PROTECT, null=True, blank=True, editable=False
    )
    source_risk = models.OneToOneField(
        "governance.GovernanceRisk", on_delete=models.PROTECT, null=True, blank=True, editable=False
    )
    source_decision = models.OneToOneField(
        "governance.GovernanceDecision", on_delete=models.PROTECT, null=True, blank=True, editable=False
    )
    state = models.CharField(
        gettext_lazy("State"),
        max_length=16,
        default="OPEN",
        editable=False,
        choices=[
            # A demand is feminine in some languages: "Aberta" (R5-FIN-04).
            ("OPEN", pgettext_lazy("demand", "Open")),
            ("PLANNED", gettext_lazy("Committed in a plan")),
            ("VERIFY", gettext_lazy("Awaiting outcome verification")),
            ("SATISFIED", gettext_lazy("Demand satisfied")),
            ("WITHDRAWN", gettext_lazy("Withdrawn")),
        ],
    )
    selected_option = models.ForeignKey(
        "PlanningSolutionOption",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        editable=False,
        related_name="selected_for",
    )
    decision_reason = models.TextField(blank=True, editable=False)
    decided_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        editable=False,
        related_name="demand_decisions",
    )
    decided_at = models.DateTimeField(null=True, blank=True, editable=False)

    class Meta:
        verbose_name = gettext_lazy("Demand")
        verbose_name_plural = gettext_lazy("Demands")
        ordering = ["-created_at", "pk"]

    def __str__(self):
        return self.title

    def clean(self):
        if self.operational_benefit_id and self.operational_benefit.unit_id != self.unit_id:
            raise ValidationError(_("The operational outcome belongs to another unit."))
        if self.selected_option_id and self.selected_option.demand_id != self.pk:
            raise ValidationError(_("The selected solution must belong to this demand."))
        if not self._state.adding:
            old = type(self).objects.get(pk=self.pk)
            if old.unit_id != self.unit_id or old.requester_id != self.requester_id:
                raise ValidationError(_("The requesting unit and requester are immutable."))


class PlanningSolutionOption(ValidatedRecord):
    solution = models.ForeignKey(
        "governance.PlanningSolution",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="options",
        verbose_name=gettext_lazy("Solution"),
    )

    migration_cost = MoneyField(max_digits=20, decimal_places=4, default=0, validators=[MinValueValidator(0)])
    retirement_cost = MoneyField(
        max_digits=20, decimal_places=4, default=0, validators=[MinValueValidator(0)]
    )
    partner = models.CharField(gettext_lazy("Partner"), max_length=240, blank=True)
    partnership_reference = models.CharField(
        gettext_lazy("Partnership instrument or reference"), max_length=500, blank=True
    )
    partnership_commitments = models.TextField(gettext_lazy("Responsibilities and commitments"), blank=True)
    demand = models.ForeignKey(
        PlanningDemand,
        on_delete=models.PROTECT,
        related_name="options",
        null=True,
        blank=True,
        editable=False,
    )
    title = models.CharField(gettext_lazy("Solution option"), max_length=220)
    approach = models.CharField(
        max_length=16,
        choices=[
            ("REUSE", gettext_lazy("Reuse an existing solution")),
            ("IMPROVE", gettext_lazy("Improve the process or service")),
            ("BUILD", gettext_lazy("Build")),
            ("BUY", gettext_lazy("Procure")),
            ("PARTNER", gettext_lazy("Partnership")),
            ("NO_CHANGE", gettext_lazy("Maintain the current situation")),
        ],
    )
    description = models.TextField(gettext_lazy("Scope and feasibility"))
    expected_benefit = models.TextField(gettext_lazy("Expected benefit"))
    risks = models.TextField(gettext_lazy("Risks and dependencies"))
    initial_cost = MoneyField(max_digits=20, decimal_places=4, default=0, validators=[MinValueValidator(0)])
    annual_running_cost = MoneyField(
        max_digits=20, decimal_places=4, default=0, validators=[MinValueValidator(0)]
    )
    person_days = models.DecimalField(
        gettext_lazy("Estimated person-days"),
        max_digits=12,
        decimal_places=2,
        validators=[MinValueValidator(0)],
    )
    assumptions = models.TextField(gettext_lazy("Estimate assumptions and evidence"))

    class Meta:
        ordering = ["created_at", "pk"]

    def __str__(self):
        return self.title

    def clean(self):
        if self.solution_id:
            if self.solution.plan_revision.state not in {"DRAFT", "RETURNED"}:
                raise ValidationError(_("Revise the plan before changing its solution alternatives."))
            if not self._state.adding and type(self).objects.get(pk=self.pk).solution_id != self.solution_id:
                raise ValidationError(_("The parent solution is immutable."))
        if self.approach == "PARTNER" and not (
            self.partner.strip() and self.partnership_reference and self.partnership_commitments.strip()
        ):
            raise ValidationError(_("Identify the partner, instrument and commitments."))
        if not self._state.adding:
            old = type(self).objects.get(pk=self.pk)
            if old.demand_id != self.demand_id:
                raise ValidationError(_("The parent demand is immutable."))
            if old.selected_solutions.exists() or (
                old.demand_id and old.demand.selected_option_id == self.pk
            ):
                raise ValidationError(
                    _("A selected solution is immutable. Create another option and record a new decision.")
                )

    @property
    def transition_cost(self):
        return self.migration_cost + self.retirement_cost

    def total_cost_for_comparison(self, years: int = 1):
        """Total cost of ownership across the assessment comparison horizon."""
        return self.initial_cost + self.transition_cost + self.annual_running_cost * max(1, years)


class PlanningResultReview(TimeStampedUUIDModel):
    demand = models.ForeignKey(
        PlanningDemand, on_delete=models.PROTECT, null=True, blank=True, related_name="result_reviews"
    )
    benefit = models.ForeignKey(
        "governance.ServiceBenefit",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="result_reviews",
    )
    measurement = models.ForeignKey("governance.IndicatorMeasurement", on_delete=models.PROTECT)
    outcome = models.CharField(
        max_length=12,
        choices=[
            ("MET", gettext_lazy("Verified")),
            ("PARTIAL", gettext_lazy("Partially achieved")),
            ("MISSED", gettext_lazy("Not achieved")),
        ],
    )
    analysis = models.TextField(gettext_lazy("Outcome, adoption and effectiveness evidence"))
    next_review = models.DateField(gettext_lazy("Next review"), null=True, blank=True)
    snapshot = models.JSONField(default=dict, editable=False)
    reviewed_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, editable=False)

    class Meta:
        ordering = ["-created_at", "pk"]
        constraints = [
            models.CheckConstraint(
                condition=(
                    models.Q(demand__isnull=False, benefit__isnull=True)
                    | models.Q(demand__isnull=True, benefit__isnull=False)
                ),
                name="planning_result_one_subject",
            )
        ]

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise ValidationError(_("Result reviews are immutable. Record a new review."))
        self.full_clean()
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError(_("Result reviews are immutable."))


class PlanningProcurement(ValidatedRecord):
    demand = models.ForeignKey(PlanningDemand, on_delete=models.PROTECT, related_name="procurements")
    title = models.CharField(gettext_lazy("Procurement"), max_length=220)
    fiscal_year = models.PositiveSmallIntegerField()
    pca_reference = models.CharField(gettext_lazy("Procurement plan item"), max_length=160)
    dfd_url = models.URLField(gettext_lazy("Demand request document"), blank=True)
    etp_url = models.URLField(gettext_lazy("Business case or feasibility study"), blank=True)
    tr_url = models.URLField(gettext_lazy("Terms of reference or statement of work"), blank=True)
    external_url = models.URLField(gettext_lazy("Authoritative procurement record"))
    price_registration = models.BooleanField(gettext_lazy("Price registration system"), default=False)
    participating_demands = models.ManyToManyField(
        PlanningDemand,
        blank=True,
        related_name="participating_procurements",
        verbose_name=gettext_lazy("Participating demands"),
    )
    state = models.CharField(
        max_length=16,
        default="PLANNED",
        choices=[
            ("PLANNED", gettext_lazy("Planned")),
            ("PREPARATION", gettext_lazy("Preparation")),
            ("SELECTION", gettext_lazy("Supplier selection")),
            ("CONTRACTED", gettext_lazy("Contracted")),
            ("CANCELLED", gettext_lazy("Cancelled")),
        ],
    )

    # Phase dates are stamped once, on the first transition, to measure the procurement cycle time.
    preparation_started_on = models.DateField(
        gettext_lazy("Preparation started on"), null=True, blank=True, editable=False
    )
    selection_started_on = models.DateField(
        gettext_lazy("Supplier selection started on"), null=True, blank=True, editable=False
    )
    contracted_on = models.DateField(gettext_lazy("Contracted on"), null=True, blank=True, editable=False)
    cancelled_on = models.DateField(gettext_lazy("Cancelled on"), null=True, blank=True, editable=False)
    expected_start = models.DateField(
        gettext_lazy("Expected contract start"),
        null=True,
        blank=True,
        help_text=gettext_lazy("Spreads the projected disbursement over the months of the fiscal year."),
    )

    class Meta:
        ordering = ["fiscal_year", "title"]
        constraints = [
            # A cancelled procurement leaves its plan item free for a new attempt.
            models.UniqueConstraint(
                fields=["demand", "fiscal_year", "pca_reference"],
                condition=~models.Q(state="CANCELLED"),
                name="planning_procurement_reference",
                violation_error_message=gettext_lazy(
                    "This demand already has a procurement for this plan item and fiscal year."
                ),
            )
        ]

    # Forward only; cancelling is always open, and supplier selection may go back to preparation (a
    # republished notice) while no lot has an outcome. Contracting follows from the awarded lots.
    TRANSITIONS = {
        "PLANNED": {"PREPARATION", "SELECTION", "CANCELLED"},
        "PREPARATION": {"SELECTION", "CANCELLED"},
        "SELECTION": {"PREPARATION", "CONTRACTED", "CANCELLED"},
    }

    PHASE_DATES = {
        "PREPARATION": "preparation_started_on",
        "SELECTION": "selection_started_on",
        "CONTRACTED": "contracted_on",
        "CANCELLED": "cancelled_on",
    }

    def save(self, *args, **kwargs):
        field = self.PHASE_DATES.get(self.state)
        if field and not getattr(self, field):
            previous = (
                None
                if self._state.adding
                else type(self).objects.filter(pk=self.pk).values_list("state", flat=True).first()
            )
            if previous != self.state:
                day = timezone.localdate()
                if self.state == "CONTRACTED" and previous is not None:
                    day = self.lots.filter(state="AWARDED").aggregate(day=Max("awarded_on"))["day"] or day
                setattr(self, field, day)
        return super().save(*args, **kwargs)

    def cycle_days(self):
        """Days from the earliest of registration and the phase starts to contract; None while open."""
        if not self.contracted_on:
            return None
        start = min(
            day
            for day in (
                timezone.localdate(self.created_at),
                self.preparation_started_on,
                self.selection_started_on,
            )
            if day
        )
        return max((self.contracted_on - start).days, 0)

    def __str__(self):
        return self.title

    def demand_ids(self):
        """The lead need plus every need consolidated into this procurement."""
        return {self.demand_id, *self.participating_demands.values_list("pk", flat=True)}

    def clean(self):
        if not self.demand_id:
            return
        previous = (
            None
            if self._state.adding
            else type(self).objects.values_list("demand_id", "state").get(pk=self.pk)
        )
        entering_selection = self.state == "SELECTION" and (previous is None or previous[1] != "SELECTION")
        # Documents are asked at registration and on entering supplier selection, not on every later
        # save: concluding the lots must not stall on a rule switched on in the meantime.
        if GovernanceSettings.load().require_procurement_documents and (
            previous is None or entering_selection
        ):
            if not self.dfd_url:
                raise ValidationError({"dfd_url": _("Record the demand request document.")})
            if entering_selection:
                message = _("Record the business case and terms of reference before supplier selection.")
                missing = {name: message for name in ("etp_url", "tr_url") if not getattr(self, name)}
                if missing:
                    raise ValidationError(missing)
        lots = set(ProcurementLot.objects.filter(procurement_id=self.pk).values_list("state", flat=True))
        if entering_selection and not lots - {"CANCELLED"}:
            raise ValidationError(_("Register at least one lot before supplier selection."))
        if self.state == "CONTRACTED" and ("OPEN" in lots or "AWARDED" not in lots):
            raise ValidationError(_("Conclude every lot and award at least one before contracting."))
        if self.state == "CANCELLED" and "AWARDED" in lots:
            raise ValidationError(_("A procurement with an awarded lot cannot be cancelled."))
        if previous is None:
            return
        if previous[0] != self.demand_id:
            raise ValidationError(_("The parent demand is immutable."))
        if previous[1] != self.state and self.state not in self.TRANSITIONS.get(previous[1], ()):
            raise ValidationError(
                {"state": _("A procurement moves forward only; cancel it to stop or register a new one.")}
            )
        if previous[1] == "SELECTION" and self.state == "PREPARATION" and lots - {"OPEN"}:
            raise ValidationError(
                {
                    "state": _(
                        "A lot already has an outcome; cancel the procurement or register a new one for the "
                        "remaining scope."
                    )
                }
            )


class ProcurementLot(ValidatedRecord):
    class State(models.TextChoices):
        OPEN = "OPEN", gettext_lazy("Open")
        AWARDED = "AWARDED", gettext_lazy("Awarded")
        FAILED = "FAILED", gettext_lazy("No acceptable bid")
        DESERTED = "DESERTED", gettext_lazy("No bids received")
        CANCELLED = "CANCELLED", gettext_lazy("Cancelled")

    procurement = models.ForeignKey(
        PlanningProcurement,
        on_delete=models.PROTECT,
        related_name="lots",
        verbose_name=gettext_lazy("Procurement"),
    )
    number = models.PositiveSmallIntegerField(gettext_lazy("Lot number"), validators=[MinValueValidator(1)])
    title = models.CharField(gettext_lazy("Lot"), max_length=220)
    requirements = models.TextField(gettext_lazy("Lot requirements"), blank=True)
    award_criterion = models.CharField(
        gettext_lazy("Award criterion"),
        max_length=24,
        default="LOWEST_PRICE",
        choices=[
            ("LOWEST_PRICE", gettext_lazy("Lowest price")),
            ("HIGHEST_DISCOUNT", gettext_lazy("Highest discount")),
            ("BEST_TECHNIQUE", gettext_lazy("Best technique")),
            ("TECHNIQUE_AND_PRICE", gettext_lazy("Technique and price")),
        ],
    )
    small_business_treatment = models.CharField(
        gettext_lazy("Small business treatment"),
        max_length=16,
        default="NONE",
        choices=[
            ("NONE", gettext_lazy("No differentiated treatment")),
            ("EXCLUSIVE", gettext_lazy("Exclusive participation")),
            ("RESERVED_QUOTA", gettext_lazy("Reserved quota")),
        ],
    )
    state = models.CharField(max_length=12, choices=State.choices, default=State.OPEN, editable=False)
    contract = models.ForeignKey(
        "governance.Contract",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        editable=False,
        related_name="procurement_lots",
        verbose_name=gettext_lazy("Contract"),
    )
    awarded_on = models.DateField(gettext_lazy("Award date"), null=True, blank=True, editable=False)

    class Meta:
        ordering = ["procurement", "number"]
        constraints = [
            models.UniqueConstraint(fields=["procurement", "number"], name="procurement_lot_number")
        ]

    def __str__(self):
        return f"{self.number} · {self.title}"

    def clean(self):
        if (self.state == self.State.AWARDED) != bool(self.contract_id):
            raise ValidationError(_("An awarded lot must name its contract."))
        if (
            not self._state.adding
            and type(self).objects.get(pk=self.pk).procurement_id != self.procurement_id
        ):
            raise ValidationError(_("The parent procurement is immutable."))


class PlanningResourceEnvelope(ICTPlanRevisionContent):
    unit = models.ForeignKey("core.OrganizationUnit", on_delete=models.PROTECT)
    fiscal_year = models.PositiveSmallIntegerField()
    available_budget = MoneyField(max_digits=20, decimal_places=4, validators=[MinValueValidator(0)])
    available_person_days = models.DecimalField(
        max_digits=12, decimal_places=2, validators=[MinValueValidator(0)]
    )
    operating_person_days = models.DecimalField(
        gettext_lazy("Capacity reserved for ongoing operations"),
        max_digits=12,
        decimal_places=2,
        default=0,
        validators=[MinValueValidator(0)],
    )
    assumptions = models.TextField(gettext_lazy("Funding and capacity assumptions"))

    class Meta(ICTPlanRevisionContent.Meta):
        constraints = [
            models.UniqueConstraint(
                fields=["plan_revision", "unit", "fiscal_year"], name="planning_resource_envelope_unit_year"
            )
        ]

    def __str__(self):
        return f"{self.unit} · {self.fiscal_year}"

    def clean(self):
        if not self.plan_revision_id or not self.unit_id:
            return
        cycle = self.plan_revision.plan.cycle
        if (
            cycle.scope != PlanningScope.INSTITUTIONAL
            and not cycle.covered_units.filter(pk=self.unit_id).exists()
        ):
            raise ValidationError(_("The resource envelope must belong to a covered unit."))
        if (
            self.fiscal_year is not None
            and not self.plan_revision.start_date.year <= self.fiscal_year <= self.plan_revision.end_date.year
        ):
            raise ValidationError(_("The fiscal year must fall within the plan."))
        if (
            self.operating_person_days is not None
            and self.available_person_days is not None
            and self.operating_person_days > self.available_person_days
        ):
            raise ValidationError(_("Operating capacity exceeds available capacity."))

    def save(self, *args, **kwargs):
        self.full_clean()
        return super().save(*args, **kwargs)


class PlanningStrategicReference(ICTPlanRevisionContent):
    document_revision = models.ForeignKey("governance.GuidingDocumentRevision", on_delete=models.PROTECT)
    instrument = models.CharField(
        max_length=16,
        choices=[
            ("EFGD", gettext_lazy("Federal Digital Government Strategy (EFGD)")),
            ("ENGD", gettext_lazy("National Digital Government Strategy (ENGD)")),
            ("PPA", gettext_lazy("Multi-year plan (PPA)")),
            ("PTD", gettext_lazy("Digital Transformation Plan (PTD)")),
            ("PDA", gettext_lazy("Open data plan (PDA)")),
            ("OTHER", gettext_lazy("Other applicable instrument")),
        ],
    )
    reference = models.CharField(gettext_lazy("Objective or initiative identifier"), max_length=160)
    contribution = models.TextField(gettext_lazy("Applicability and contribution"))
    goal = models.ForeignKey("governance.PlanningGoal", on_delete=models.PROTECT, null=True, blank=True)

    def __str__(self):
        return f"{self.instrument} · {self.reference}"

    def clean(self):
        if not self.document_revision_id:
            return
        if self.document_revision.state not in {"APPROVED", "SUPERSEDED"}:
            raise ValidationError(_("Select an approved guiding document revision."))
        if (
            self.visibility == "PUBLIC"
            and self.document_revision.document.visibility != GuidingDocumentVisibility.PUBLISHABLE
        ):
            raise ValidationError(_("A public reference requires a publishable source document."))
        if self.goal_id and self.goal.plan_revision_id != self.plan_revision_id:
            raise ValidationError(_("Select a goal in this plan revision."))
        doc_unit_id = self.document_revision.document.unit_id
        if self.plan_revision_id and doc_unit_id:
            plan = self.plan_revision.plan
            if plan.kind == "TACTICAL" and plan.unit_id and doc_unit_id != plan.unit_id:
                raise ValidationError({"document_revision": _("The unit must be covered by the cycle.")})
            if (
                plan.cycle.scope == "SELECTED_UNITS"
                and not plan.cycle.covered_units.filter(pk=doc_unit_id).exists()
            ):
                raise ValidationError({"document_revision": _("The unit must be covered by the cycle.")})

    def save(self, *args, **kwargs):
        self.full_clean()
        return super().save(*args, **kwargs)
