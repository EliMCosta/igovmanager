"""Durable HTTP execution of authorized release stages."""

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models
from django.db.models import Q
from django.utils.translation import gettext, gettext_lazy

from core.encryption import EncryptedTextField
from governance.release_models import ValidatedRecord


class ReleaseExecutor(ValidatedRecord):
    protocol_version = models.PositiveSmallIntegerField(
        default=1, choices=[(1, "1"), (2, "2")], verbose_name=gettext_lazy("Protocol version")
    )
    supports_activation = models.BooleanField(
        default=False, verbose_name=gettext_lazy("Supports activation and deactivation")
    )
    name = models.CharField(gettext_lazy("Name"), max_length=120)
    unit = models.ForeignKey(
        "core.OrganizationUnit", on_delete=models.PROTECT, verbose_name=gettext_lazy("Unit")
    )
    manual = models.BooleanField(
        gettext_lazy("Manual execution"),
        default=False,
        help_text=gettext_lazy(
            "People deploy outside the system and confirm the result; no endpoint is called."
        ),
    )
    endpoint = models.URLField(gettext_lazy("Endpoint HTTPS"), blank=True)
    secret = EncryptedTextField(max_length=255, blank=True, verbose_name=gettext_lazy("Secret"))
    enabled = models.BooleanField(gettext_lazy("Active"), default=True)
    timeout_minutes = models.PositiveIntegerField(gettext_lazy("Confirmation deadline (minutes)"), default=60)

    class Meta:
        verbose_name = gettext_lazy("Release executor")
        verbose_name_plural = gettext_lazy("Release executors")
        ordering = ["name"]
        constraints = [
            models.UniqueConstraint(fields=["unit", "name"], name="release_executor_name"),
            models.CheckConstraint(condition=Q(timeout_minutes__gte=1), name="release_executor_timeout"),
        ]

    def clean(self):
        from governance.release_models import ReleaseStage
        from integrations.release_transport import validate_endpoint

        old = type(self).objects.filter(pk=self.pk).first()
        if (
            old
            and any(
                getattr(old, f) != getattr(self, f)
                for f in (
                    "manual",
                    "endpoint",
                    "secret",
                    "unit_id",
                    "protocol_version",
                    "supports_activation",
                )
            )
            and self.executions.filter(state__in=["QUEUED", "RUNNING", "VERIFYING"]).exists()
        ):
            raise ValidationError(gettext("Do not change the connection while there are pending executions."))
        if (
            old
            and old.unit_id != self.unit_id
            and (ReleaseStage.objects.filter(executor_id=self.pk).exists() or self.executions.exists())
        ):
            raise ValidationError(
                {
                    "unit": gettext(
                        "The unit cannot change while stages or executions reference this executor."
                    )
                }
            )
        if self.manual:
            if self.supports_activation:
                raise ValidationError(gettext("A manual executor does not support activation."))
            self.endpoint = ""
            self.secret = ""
        else:
            if not self.endpoint:
                raise ValidationError(
                    {"endpoint": gettext("Enter the HTTPS endpoint or mark the execution as manual.")}
                )
            validate_endpoint(self.endpoint, resolve=False)
            if len(self.secret) < 32:
                raise ValidationError({"secret": gettext("Use a secret with at least 32 characters.")})
        if self.supports_activation and self.protocol_version != 2:
            raise ValidationError(gettext("Activation requires executor protocol version 2."))

    def __str__(self):
        return self.name


class ReleaseExecution(ValidatedRecord):
    class State(models.TextChoices):
        QUEUED = "QUEUED", gettext_lazy("In line")
        RUNNING = "RUNNING", gettext_lazy("Running")
        VERIFYING = "VERIFYING", gettext_lazy("Awaiting confirmation")
        SUCCEEDED = "SUCCEEDED", gettext_lazy("Completed")
        FAILED = "FAILED", gettext_lazy("Failed")
        CANCELLED = "CANCELLED", gettext_lazy("Canceled before upload")

    stage = models.ForeignKey(
        "governance.ReleaseStage",
        on_delete=models.PROTECT,
        related_name="executions",
        verbose_name=gettext_lazy("Stage"),
    )
    executor = models.ForeignKey(
        ReleaseExecutor,
        on_delete=models.PROTECT,
        related_name="executions",
        verbose_name=gettext_lazy("Executor"),
    )
    action = models.CharField(
        max_length=12,
        choices=[
            ("DEPLOY", gettext_lazy("Deploy")),
            ("ROLLBACK", gettext_lazy("Revert")),
            ("ACTIVATE", gettext_lazy("Activate")),
            ("DEACTIVATE", gettext_lazy("Deactivate")),
        ],
        verbose_name=gettext_lazy("Plan action"),
    )
    state = models.CharField(
        max_length=12, choices=State.choices, default=State.QUEUED, verbose_name=gettext_lazy("Status")
    )
    requested_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, verbose_name=gettext_lazy("Requested by")
    )
    payload = models.JSONField(default=dict, blank=True, verbose_name=gettext_lazy("Payload"))
    before = models.JSONField(default=dict, blank=True, verbose_name=gettext_lazy("Before"))
    bindings = models.JSONField(default=dict, blank=True, verbose_name=gettext_lazy("Bindings"))
    result = models.JSONField(default=dict, blank=True, verbose_name=gettext_lazy("Result"))
    dispatched_at = models.DateTimeField(null=True, blank=True, verbose_name=gettext_lazy("Dispatched at"))
    deadline = models.DateTimeField(null=True, blank=True, verbose_name=gettext_lazy("Deadline"))
    completed_at = models.DateTimeField(null=True, blank=True, verbose_name=gettext_lazy("Completed at"))
    last_sequence = models.PositiveBigIntegerField(default=0, verbose_name=gettext_lazy("Last sequence"))
    error = models.TextField(blank=True, verbose_name=gettext_lazy("Error"))

    class Meta:
        verbose_name = gettext_lazy("Release execution")
        verbose_name_plural = gettext_lazy("Release executions")
        ordering = ["-created_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["stage"],
                condition=Q(state__in=["QUEUED", "RUNNING", "VERIFYING"]),
                name="one_active_release_execution",
            )
        ]


class ReleaseCallback(ValidatedRecord):
    execution = models.ForeignKey(
        ReleaseExecution,
        on_delete=models.PROTECT,
        related_name="callbacks",
        verbose_name=gettext_lazy("Execution"),
    )
    event_id = models.CharField(max_length=120, verbose_name=gettext_lazy("Event id"))
    sequence = models.PositiveBigIntegerField(verbose_name=gettext_lazy("Sequence"))
    digest = models.CharField(max_length=64, verbose_name=gettext_lazy("Digest"))

    class Meta:
        verbose_name = gettext_lazy("Release callback")
        verbose_name_plural = gettext_lazy("Release callbacks")
        constraints = [
            models.UniqueConstraint(fields=["execution", "event_id"], name="release_callback_unique"),
            models.UniqueConstraint(fields=["execution", "sequence"], name="release_callback_sequence"),
        ]
