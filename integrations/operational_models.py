"""Scoped projections of GLPI operational records, never a second service desk."""

from django.core.validators import MinValueValidator
from django.db import models
from django.utils.translation import gettext_lazy as _

from governance.service_management_models import ManagedRecord
from integrations.identifiers import ExternalNumber


class OperationalRecord(ManagedRecord):
    connection = models.ForeignKey("integrations.GLPIConnection", on_delete=models.PROTECT)
    external_type = models.CharField(
        max_length=16, choices=[("Ticket", _("Ticket")), ("Problem", _("Problem")), ("Change", _("Change"))]
    )
    external_id = models.CharField(max_length=120)
    kind = models.CharField(
        _("Kind"),
        max_length=12,
        choices=[
            ("INCIDENT", _("Incident")),
            ("REQUEST", _("Request")),
            ("PROBLEM", _("Problem")),
            ("CHANGE", _("Change")),
        ],
    )
    status = models.CharField(max_length=80)
    priority = models.PositiveSmallIntegerField(default=3)
    opened_at = models.DateTimeField(null=True, blank=True)
    resolved_at = models.DateTimeField(null=True, blank=True)
    source_updated_at = models.DateTimeField(null=True, blank=True)
    received_at = models.DateTimeField(auto_now=True)
    source_responsible = models.CharField(max_length=240, blank=True)
    source_url = models.URLField(blank=True)
    service = models.ForeignKey("governance.Service", on_delete=models.PROTECT, null=True, blank=True)
    agreement = models.ForeignKey(
        "governance.ServiceAgreement", on_delete=models.PROTECT, null=True, blank=True
    )
    component = models.ForeignKey("governance.TopologyNode", on_delete=models.PROTECT, null=True, blank=True)
    problem = models.ForeignKey("self", on_delete=models.PROTECT, null=True, blank=True)
    change = models.ForeignKey("governance.ChangeAssessment", on_delete=models.PROTECT, null=True, blank=True)
    stage = models.ForeignKey("governance.ReleaseStage", on_delete=models.PROTECT, null=True, blank=True)
    correlation_confirmed = models.BooleanField(default=False, editable=False)
    correlation_notes = models.TextField(blank=True, editable=False)
    knowledge_url = models.URLField(_("Knowledge or known error URL"), blank=True)
    observation_digest = models.CharField(max_length=64, editable=False)
    response_minutes = models.PositiveIntegerField(null=True, blank=True, editable=False)
    resolution_minutes = models.PositiveIntegerField(null=True, blank=True, editable=False)

    class Meta(ManagedRecord.Meta):
        indexes = [
            models.Index("connection", "external_type", ExternalNumber(), name="glpi_record_number_idx")
        ]
        constraints = [
            models.UniqueConstraint(
                fields=["connection", "external_type", "external_id"], name="operational_external_identity"
            )
        ]

    def clean(self):
        super().clean()
        if self.agreement_id and self.agreement.service_id != self.service_id:
            from django.core.exceptions import ValidationError

            raise ValidationError(_("Select an agreement for the linked service."))
        if self.problem_id and (
            self.problem.kind != "PROBLEM"
            or self.problem.connection_id != self.connection_id
            or self.kind not in {"INCIDENT", "REQUEST"}
        ):
            from django.core.exceptions import ValidationError

            raise ValidationError(_("Select a problem from the same GLPI connection."))


class OperationalRule(ManagedRecord):
    service = models.ForeignKey("governance.Service", on_delete=models.PROTECT)
    kind = models.CharField(
        max_length=12,
        choices=[("INCIDENT", _("Incident")), ("REQUEST", _("Request")), ("PROBLEM", _("Problem"))],
    )
    minimum_priority = models.PositiveSmallIntegerField(default=4)
    occurrences = models.PositiveIntegerField(default=3, validators=[MinValueValidator(1)])
    period_days = models.PositiveIntegerField(default=30, validators=[MinValueValidator(1)])
    due_days = models.PositiveIntegerField(default=7, validators=[MinValueValidator(1)])
    enabled = models.BooleanField(default=False)
    expected_result = models.TextField(_("Expected analysis result"))


class OperationalReferral(ManagedRecord):
    record = models.ForeignKey(OperationalRecord, on_delete=models.PROTECT)
    rule = models.ForeignKey(OperationalRule, on_delete=models.PROTECT)
    improvement = models.ForeignKey("governance.ServiceImprovement", on_delete=models.PROTECT)

    class Meta(ManagedRecord.Meta):
        constraints = [models.UniqueConstraint(fields=["record", "rule"], name="operational_referral_once")]


class OperationalUpdate(ManagedRecord):
    record = models.ForeignKey(OperationalRecord, on_delete=models.PROTECT)
    event_key = models.CharField(max_length=64, unique=True)
    content = models.TextField()
    state = models.CharField(
        max_length=12,
        choices=[
            ("QUEUED", _("Queued")),
            ("RUNNING", _("Running")),
            ("VERIFYING", _("Awaiting confirmation")),
            ("SENT", _("Sent")),
        ],
        default="QUEUED",
    )
    error = models.TextField(blank=True)
    remote_id = models.CharField(max_length=120, blank=True)
