"""Planning commitments and their periodic management review."""

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models, transaction
from django.utils import timezone
from django.utils.translation import gettext, gettext_lazy

from core.models import TimeStampedUUIDModel
from governance.models import ICTPlanRevisionContent, PlanningMonitoringPeriod, planning_decision_upload_path
from governance.models.planning import ICTPlanKind, PlanningScope, PlanningVisibility


class PlanningAnnex(ICTPlanRevisionContent):
    title = models.CharField(gettext_lazy("Title"), max_length=220)
    purpose = models.TextField(gettext_lazy("Purpose"))

    def __str__(self):
        return self.title

    def clean(self):
        if self.pk:
            excluded = {"PUBLIC": [], "INTERNAL": ["PUBLIC"], "RESTRICTED": ["PUBLIC", "INTERNAL"]}[
                self.visibility
            ]
            if self.actions.filter(visibility__in=excluded).exists():
                raise ValidationError(
                    {
                        "visibility": gettext(
                            "Adjust the visibility of the actions before restricting the attachment."
                        )
                    }
                )

    def save(self, *args, **kwargs):
        self.full_clean()
        return super().save(*args, **kwargs)

    class Meta:
        verbose_name = gettext_lazy("Planning annex")
        verbose_name_plural = gettext_lazy("Planning annexes")


class PlanningManagementCommitment(ICTPlanRevisionContent):
    action = models.ForeignKey(
        "governance.PlanningAction",
        on_delete=models.PROTECT,
        related_name="management_commitments",
        verbose_name=gettext_lazy("Planned action"),
    )
    baseline = models.ForeignKey(
        "compliance.BaselineRevision",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="planning_commitments",
        verbose_name=gettext_lazy("Control baseline"),
    )
    continuity_plan = models.ForeignKey(
        "governance.ContinuityPlan",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="planning_commitments",
        verbose_name=gettext_lazy("Continuity plan"),
    )
    scope = models.TextField(gettext_lazy("Scope"))
    expected_result = models.TextField(gettext_lazy("Expected result"))
    verification_method = models.TextField(gettext_lazy("How to evaluate the result"))
    resources = models.TextField(gettext_lazy("Resources or justification for waiver"))

    class Meta(ICTPlanRevisionContent.Meta):
        verbose_name = gettext_lazy("Planning management commitment")
        verbose_name_plural = gettext_lazy("Planning management commitments")
        constraints = [
            models.CheckConstraint(
                condition=(
                    models.Q(baseline__isnull=False, continuity_plan__isnull=True)
                    | models.Q(baseline__isnull=True, continuity_plan__isnull=False)
                ),
                name="planning_commitment_one_target",
            ),
            models.UniqueConstraint(
                fields=["plan_revision", "baseline"], name="planning_commitment_baseline_unique"
            ),
            models.UniqueConstraint(
                fields=["plan_revision", "continuity_plan"], name="planning_commitment_continuity_unique"
            ),
        ]

    def clean(self):
        if bool(self.baseline_id) == bool(self.continuity_plan_id):
            raise ValidationError(gettext("Select a baseline or a continuity plan."))
        if not self.plan_revision_id or not self.action_id:
            return
        if self.action.plan_revision_id != self.plan_revision_id:
            raise ValidationError({"action": gettext("The action must belong to the same plan revision.")})
        if self.plan_revision.plan.kind == ICTPlanKind.STRATEGIC:
            raise ValidationError(
                gettext("Management commitments belong to the IT Tactical Plan (PDTIC) or consolidated plan.")
            )
        unit_id = self.baseline.program.unit_id if self.baseline_id else self.continuity_plan.unit_id
        cycle = self.plan_revision.plan.cycle
        if cycle.scope != PlanningScope.INSTITUTIONAL and (
            unit_id is None or not cycle.covered_units.filter(pk=unit_id).exists()
        ):
            raise ValidationError(gettext("The commitment is beyond the scope of the cycle."))
        if self.visibility == PlanningVisibility.PUBLIC:
            raise ValidationError(
                {"visibility": gettext("Control detailing and continuity should be internal or restricted.")}
            )

    def save(self, *args, **kwargs):
        self.full_clean()
        return super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.action.code} — {self.baseline or self.continuity_plan}"


class PlanningExecutionAuthorization(TimeStampedUUIDModel):
    action = models.ForeignKey(
        "governance.PlanningAction",
        on_delete=models.PROTECT,
        related_name="execution_authorizations",
        verbose_name=gettext_lazy("Plan action"),
    )
    justification = models.TextField(gettext_lazy("Justification of urgency"))
    scope = models.TextField(gettext_lazy("Authorized scope"))
    regularize_by = models.DateField(gettext_lazy("Regularize by"))
    requested_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="requested_planning_authorizations",
        verbose_name=gettext_lazy("Requested by"),
    )
    recorded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="recorded_planning_authorizations",
        verbose_name=gettext_lazy("Recorded by"),
    )
    reference = models.CharField(gettext_lazy("Decision reference"), max_length=180, blank=True)
    evidence_url = models.URLField(gettext_lazy("Evidence of deliberation"), blank=True)
    evidence = models.FileField(
        upload_to=planning_decision_upload_path,
        max_length=500,
        blank=True,
        verbose_name=gettext_lazy("Evidence"),
    )
    evidence_name = models.CharField(max_length=255, blank=True, verbose_name=gettext_lazy("Evidence name"))
    evidence_sha256 = models.CharField(
        max_length=64, blank=True, editable=False, verbose_name=gettext_lazy("Evidence sha256")
    )
    decided_on = models.DateField(null=True, blank=True, verbose_name=gettext_lazy("Date of decision"))
    opinion = models.TextField(blank=True, verbose_name=gettext_lazy("Opinion"))
    decided_at = models.DateTimeField(
        null=True, blank=True, editable=False, verbose_name=gettext_lazy("Decided at")
    )
    snapshot = models.JSONField(default=dict, editable=False, verbose_name=gettext_lazy("Snapshot"))
    decision = models.CharField(
        max_length=12,
        choices=[
            ("PENDING", gettext_lazy("Pending")),
            ("APPROVED", gettext_lazy("Authorized")),
            ("REJECTED", gettext_lazy("Denied")),
            ("EXPIRED", gettext_lazy("Expired")),
        ],
        default="PENDING",
        editable=False,
        verbose_name=gettext_lazy("Decision"),
    )

    def clean(self):
        if self.recorded_by_id and self.recorded_by_id == self.requested_by_id:
            raise ValidationError(gettext("The register must be different from the requester."))
        if self.decided_on and self.decided_on > timezone.localdate():
            raise ValidationError({"decided_on": gettext("The decision date cannot be in the future.")})
        if self._state.adding and self.regularize_by and self.regularize_by < timezone.localdate():
            raise ValidationError(
                {"regularize_by": gettext("The regularization deadline has already expired.")}
            )

    def save(self, *args, **kwargs):
        if (
            not self._state.adding
            and type(self).objects.filter(pk=self.pk).exclude(decision="PENDING").exists()
        ):
            raise ValidationError(gettext("Deliberate authorizations are immutable."))
        self.full_clean()
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError(gettext("Preserve authorization history."))

    class Meta:
        verbose_name = gettext_lazy("Planning execution authorization")
        verbose_name_plural = gettext_lazy("Planning execution authorizations")


class PlanningManagementReview(TimeStampedUUIDModel):
    period = models.ForeignKey(
        "governance.PlanningMonitoringPeriod",
        on_delete=models.PROTECT,
        related_name="management_reviews",
        verbose_name=gettext_lazy("Period"),
    )
    action = models.ForeignKey(
        "governance.PlanningAction",
        on_delete=models.PROTECT,
        related_name="management_reviews",
        verbose_name=gettext_lazy("Planned action"),
    )
    analysis = models.TextField(gettext_lazy("Analysis of results and evidence"))
    has_deviation = models.BooleanField(gettext_lazy("Deviation found"), default=False)
    disposition = models.CharField(
        gettext_lazy("Decision"),
        max_length=12,
        blank=True,
        choices=[
            ("KEEP", gettext_lazy("Keep")),
            ("CORRECT", gettext_lazy("Correct")),
            ("REPLAN", gettext_lazy("Replan")),
            ("CLOSE", gettext_lazy("Close")),
        ],
    )
    rationale = models.TextField(gettext_lazy("Justification of the decision"), blank=True)
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, verbose_name=gettext_lazy("Updated by")
    )

    class Meta:
        verbose_name = gettext_lazy("Planning management review")
        verbose_name_plural = gettext_lazy("Planning management reviews")
        constraints = [
            models.UniqueConstraint(fields=["period", "action"], name="planning_management_review_unique")
        ]

    def clean(self):
        if self.period_id and self.action_id and self.period.plan_revision_id != self.action.plan_revision_id:
            raise ValidationError(gettext("The action must be part of the accompanying review."))
        if not self._state.adding:
            previous = (
                PlanningManagementReview.objects.filter(pk=self.pk)
                .values_list("period_id", "action_id")
                .first()
            )
            if previous and previous != (self.period_id, self.action_id):
                raise ValidationError(gettext("An analysis cannot change action or period."))

    @transaction.atomic
    def save(self, *args, **kwargs):
        from work.project_services import lock_graph

        lock_graph()
        period = PlanningMonitoringPeriod.objects.select_for_update().get(pk=self.period_id)
        if period.state not in {"OPEN", "RETURNED"}:
            raise ValidationError(gettext("The analysis may only be changed in open or returned time."))
        self.full_clean()
        return super().save(*args, **kwargs)

    @transaction.atomic
    def delete(self, *args, **kwargs):
        from work.project_services import lock_graph

        lock_graph()
        period = PlanningMonitoringPeriod.objects.select_for_update().get(pk=self.period_id)
        if period.state not in {"OPEN", "RETURNED"}:
            raise ValidationError(gettext("The analysis of this period is unchangeable."))
        return super().delete(*args, **kwargs)


class PlanningImprovement(TimeStampedUUIDModel):
    review = models.ForeignKey(
        PlanningManagementReview,
        on_delete=models.PROTECT,
        related_name="improvements",
        verbose_name=gettext_lazy("Review"),
    )
    description = models.TextField(gettext_lazy("Correction or improvement proposal"))
    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="planning_improvements",
        verbose_name=gettext_lazy("Owner"),
    )
    due_date = models.DateField(gettext_lazy("Deadline"))
    task = models.ForeignKey(
        "work.Task",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="planning_improvements",
        verbose_name=gettext_lazy("Execution task"),
    )
    verification = models.TextField(gettext_lazy("Checking the result"), blank=True)
    verified_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="verified_planning_improvements",
        editable=False,
        verbose_name=gettext_lazy("Verified by"),
    )
    completed_at = models.DateTimeField(
        null=True, blank=True, editable=False, verbose_name=gettext_lazy("Completed at")
    )

    def clean(self):
        previous_owner_id = (
            None
            if self._state.adding
            else type(self).objects.filter(pk=self.pk).values_list("owner_id", flat=True).first()
        )
        if self.owner_id and self.owner_id != previous_owner_id and not self.owner.is_active:
            raise ValidationError({"owner": gettext("Select an active guardian.")})
        if self.task_id and self.review_id:
            cycle = self.review.period.plan_revision.plan.cycle
            if (
                cycle.scope != PlanningScope.INSTITUTIONAL
                and not cycle.covered_units.filter(pk=self.task.unit_id).exists()
            ):
                raise ValidationError({"task": gettext("The task is beyond the scope of the cycle.")})
        if self.completed_at and (not self.verification.strip() or not self.verified_by_id):
            raise ValidationError(gettext("The conclusion requires verification of the result."))

    @transaction.atomic
    def save(self, *args, **kwargs):
        from work.project_services import lock_graph

        lock_graph()
        period = PlanningMonitoringPeriod.objects.select_for_update().get(pk=self.review.period_id)
        previous = type(self).objects.filter(pk=self.pk).first() if not self._state.adding else None
        if period.state not in {"OPEN", "RETURNED"}:
            frozen = ("review_id", "description", "owner_id", "due_date")
            if period.state == "REVIEW":
                frozen += ("task_id",)
            if previous is None or any(getattr(previous, f) != getattr(self, f) for f in frozen):
                raise ValidationError(
                    gettext("The intended destination is immutable; register new deliberation to replan.")
                )
        if previous and previous.completed_at:
            raise ValidationError(gettext("Check complete is unchangeable."))
        self.full_clean()
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError(gettext("Preserve improvement history."))

    class Meta:
        verbose_name = gettext_lazy("Planning improvement")
        verbose_name_plural = gettext_lazy("Planning improvements")


class PlanningImprovementProposal(ICTPlanRevisionContent):
    improvement = models.ForeignKey(
        PlanningImprovement,
        on_delete=models.PROTECT,
        related_name="planning_proposals",
        verbose_name=gettext_lazy("Improvement of origin"),
    )
    description = models.TextField(gettext_lazy("Proposal received"))
    disposition = models.CharField(
        gettext_lazy("Destination"),
        max_length=12,
        choices=[
            ("PENDING", gettext_lazy("To decide")),
            ("INCLUDE", gettext_lazy("Include in plan")),
            ("DEFER", gettext_lazy("Postpone")),
            ("DISMISS", gettext_lazy("Do not include")),
        ],
        default="PENDING",
    )
    rationale = models.TextField(gettext_lazy("Reason"), blank=True)
    action = models.ForeignKey(
        "governance.PlanningAction",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="improvement_proposals",
        verbose_name=gettext_lazy("Action that will cater for improvement"),
    )

    def clean(self):
        if self.action_id and self.action.plan_revision_id != self.plan_revision_id:
            raise ValidationError(gettext("The action must belong to the same plan revision."))
        if (
            self.improvement_id
            and self.plan_revision_id
            and self.improvement.review.period.plan_revision.plan_id != self.plan_revision.plan_id
        ):
            raise ValidationError(gettext("The improvement must belong to the same plan."))
        if self.disposition == "INCLUDE" and not self.action_id:
            raise ValidationError({"action": gettext("Enter the action that will meet the improvement.")})
        if self.disposition != "PENDING" and not self.rationale.strip():
            raise ValidationError({"rationale": gettext("Justify the proposal disposition.")})

    def save(self, *args, **kwargs):
        self.full_clean()
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError(
            gettext("Preserve the proposal for improvement and register your destination with justification.")
        )

    def __str__(self):
        return self.description

    class Meta:
        verbose_name = gettext_lazy("Planning improvement proposal")
        verbose_name_plural = gettext_lazy("Planning improvement proposals")


class PlanningCoverageRequest(TimeStampedUUIDModel):
    """Someone asked the planning managers to cover a risk or a baseline; open until the plan covers it."""

    risk = models.ForeignKey(
        "governance.GovernanceRisk",
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="planning_coverage_requests",
        verbose_name=gettext_lazy("Risk"),
    )
    baseline = models.ForeignKey(
        "compliance.BaselineRevision",
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="planning_coverage_requests",
        verbose_name=gettext_lazy("Baseline"),
    )
    indicator = models.ForeignKey(
        "governance.PerformanceIndicator",
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="planning_coverage_requests",
        verbose_name=gettext_lazy("Indicator"),
    )
    project = models.ForeignKey(
        "work.Project",
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="planning_coverage_requests",
        verbose_name=gettext_lazy("Project"),
    )
    continuity_plan = models.ForeignKey(
        "governance.ContinuityPlan",
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="planning_coverage_requests",
        verbose_name=gettext_lazy("Continuity plan"),
    )
    reason = models.TextField(blank=True, verbose_name=gettext_lazy("Requested adjustment"))
    requested_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="planning_coverage_requests",
        verbose_name=gettext_lazy("Requested by"),
    )
    fulfilled_at = models.DateTimeField(null=True, blank=True, verbose_name=gettext_lazy("Fulfilled at"))

    @property
    def subject(self):
        return self.risk or self.baseline or self.indicator or self.project or self.continuity_plan

    @property
    def subject_url(self):
        from governance.services.risk_planning import subject_link

        return subject_link(self.risk, self.baseline, self.indicator, self.project, self.continuity_plan)

    class Meta:
        verbose_name = gettext_lazy("Planning coverage request")
        verbose_name_plural = gettext_lazy("Planning coverage requests")
        constraints = [
            models.CheckConstraint(
                condition=models.Q(
                    risk__isnull=False,
                    baseline__isnull=True,
                    indicator__isnull=True,
                    project__isnull=True,
                    continuity_plan__isnull=True,
                )
                | models.Q(
                    risk__isnull=True,
                    baseline__isnull=False,
                    indicator__isnull=True,
                    project__isnull=True,
                    continuity_plan__isnull=True,
                )
                | models.Q(
                    risk__isnull=True,
                    baseline__isnull=True,
                    indicator__isnull=False,
                    project__isnull=True,
                    continuity_plan__isnull=True,
                )
                | models.Q(
                    risk__isnull=True,
                    baseline__isnull=True,
                    indicator__isnull=True,
                    project__isnull=False,
                    continuity_plan__isnull=True,
                )
                | models.Q(
                    risk__isnull=True,
                    baseline__isnull=True,
                    indicator__isnull=True,
                    project__isnull=True,
                    continuity_plan__isnull=False,
                ),
                name="planning_coverage_request_one_subject",
            ),
            models.UniqueConstraint(
                fields=["risk", "requested_by"],
                condition=models.Q(fulfilled_at__isnull=True, risk__isnull=False),
                name="uniq_open_risk_coverage_request",
            ),
            models.UniqueConstraint(
                fields=["baseline", "requested_by"],
                condition=models.Q(fulfilled_at__isnull=True, baseline__isnull=False),
                name="uniq_open_baseline_coverage_request",
            ),
            models.UniqueConstraint(
                fields=["indicator", "requested_by"],
                condition=models.Q(fulfilled_at__isnull=True, indicator__isnull=False),
                name="uniq_open_indicator_coverage_request",
            ),
            models.UniqueConstraint(
                fields=["project", "requested_by"],
                condition=models.Q(fulfilled_at__isnull=True, project__isnull=False),
                name="uniq_open_project_coverage_request",
            ),
            models.UniqueConstraint(
                fields=["continuity_plan", "requested_by"],
                condition=models.Q(fulfilled_at__isnull=True, continuity_plan__isnull=False),
                name="uniq_open_continuity_coverage_request",
            ),
        ]
