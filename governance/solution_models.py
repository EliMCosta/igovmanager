"""Revision-owned solution decisions, shared by the needs they address."""

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models
from django.utils.translation import gettext_lazy as _

from governance.models import ICTPlanRevisionContent
from governance.models.planning import PlanningScope


class PlanningSolution(ICTPlanRevisionContent):
    code = models.CharField(_("Code"), max_length=60)
    title = models.CharField(_("Solution"), max_length=220)
    description = models.TextField(_("Proposed response and boundaries"))
    owner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    unit = models.ForeignKey("core.OrganizationUnit", on_delete=models.PROTECT)
    needs = models.ManyToManyField("governance.PlanningNeed", related_name="solutions")
    goals = models.ManyToManyField("governance.PlanningGoal", blank=True, related_name="solutions")
    predecessor = models.ForeignKey("self", on_delete=models.PROTECT, null=True, blank=True, editable=False)
    analysis_level = models.CharField(
        _("Analysis depth"),
        max_length=12,
        default="SIMPLIFIED",
        choices=[("SIMPLIFIED", _("Simplified")), ("COMPLETE", _("Complete"))],
    )
    analysis_reason = models.TextField(_("Reason for the analysis depth"))
    significant_change = models.BooleanField(_("Significant architecture change"), default=False)
    high_risk = models.BooleanField(_("High risk"), default=False)
    single_option_reason = models.TextField(
        _("Why other alternatives are not viable"),
        blank=True,
        help_text=_("Required for a complete analysis with a single alternative."),
    )
    reconciliation = models.TextField(_("Estimate and action budget reconciliation"), blank=True)
    selected_option = models.ForeignKey(
        "governance.PlanningSolutionOption",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        editable=False,
        related_name="selected_solutions",
    )
    decision_reason = models.TextField(blank=True, editable=False)
    decided_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        editable=False,
        related_name="solution_decisions",
    )
    decided_at = models.DateTimeField(null=True, blank=True, editable=False)
    state = models.CharField(
        max_length=12,
        default="DRAFT",
        editable=False,
        choices=[("DRAFT", _("Draft")), ("SELECTED", _("Selected"))],
    )

    class Meta(ICTPlanRevisionContent.Meta):
        constraints = [
            models.UniqueConstraint(fields=["plan_revision", "code"], name="solution_revision_code")
        ]

    def __str__(self):
        return f"{self.code} — {self.title}"

    def clean(self):
        if self.selected_option_id and self.selected_option.solution_id != self.pk:
            raise ValidationError(_("Select an alternative belonging to this solution."))
        if not self._state.adding:
            old = type(self).objects.get(pk=self.pk)
            if old.plan_revision_id != self.plan_revision_id:
                raise ValidationError(_("The solution revision is immutable."))
        if self.unit_id and self.plan_revision_id:
            cycle = self.plan_revision.plan.cycle
            if (
                cycle.scope != PlanningScope.INSTITUTIONAL
                and not cycle.covered_units.filter(pk=self.unit_id).exists()
            ):
                raise ValidationError(_("The coordinating unit must belong to the planning scope."))

    def save(self, *args, **kwargs):
        self.full_clean()
        return super().save(*args, **kwargs)
