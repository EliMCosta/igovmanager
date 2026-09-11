"""Durable HTTP execution of authorized release stages."""

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models
from django.db.models import Q

from governance.release_models import ValidatedRecord


class ReleaseExecutor(ValidatedRecord):
    name = models.CharField("Nome", max_length=120)
    unit = models.ForeignKey("core.OrganizationUnit", on_delete=models.PROTECT)
    endpoint = models.URLField("Endpoint HTTPS")
    secret = models.CharField(max_length=255)
    enabled = models.BooleanField("Ativo", default=True)
    timeout_minutes = models.PositiveIntegerField("Prazo de confirmação (minutos)", default=60)

    class Meta:
        ordering = ["name"]
        constraints = [
            models.UniqueConstraint(fields=["unit", "name"], name="release_executor_name"),
            models.CheckConstraint(condition=Q(timeout_minutes__gte=1), name="release_executor_timeout"),
        ]

    def clean(self):
        from integrations.release_transport import validate_endpoint

        validate_endpoint(self.endpoint, resolve=False)
        if len(self.secret) < 32:
            raise ValidationError({"secret": "Use um segredo com pelo menos 32 caracteres."})
        old = type(self).objects.filter(pk=self.pk).first()
        if (
            old
            and any(getattr(old, f) != getattr(self, f) for f in ("endpoint", "secret", "unit_id"))
            and self.executions.filter(state__in=["QUEUED", "RUNNING", "VERIFYING"]).exists()
        ):
            raise ValidationError("Não altere a conexão enquanto houver execuções pendentes.")

    def __str__(self):
        return self.name


class ReleaseExecution(ValidatedRecord):
    class State(models.TextChoices):
        QUEUED = "QUEUED", "Na fila"
        RUNNING = "RUNNING", "Em execução"
        VERIFYING = "VERIFYING", "Aguardando confirmação"
        SUCCEEDED = "SUCCEEDED", "Concluída"
        FAILED = "FAILED", "Falhou"
        CANCELLED = "CANCELLED", "Cancelada antes do envio"

    stage = models.ForeignKey("governance.ReleaseStage", on_delete=models.PROTECT, related_name="executions")
    executor = models.ForeignKey(ReleaseExecutor, on_delete=models.PROTECT, related_name="executions")
    action = models.CharField(max_length=12, choices=[("DEPLOY", "Implantar"), ("ROLLBACK", "Reverter")])
    state = models.CharField(max_length=12, choices=State.choices, default=State.QUEUED)
    requested_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    payload = models.JSONField(default=dict, blank=True)
    before = models.JSONField(default=dict, blank=True)
    bindings = models.JSONField(default=dict, blank=True)
    result = models.JSONField(default=dict, blank=True)
    dispatched_at = models.DateTimeField(null=True, blank=True)
    deadline = models.DateTimeField(null=True, blank=True)
    completed_at = models.DateTimeField(null=True, blank=True)
    last_sequence = models.PositiveBigIntegerField(default=0)
    error = models.TextField(blank=True)

    class Meta:
        ordering = ["-created_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["stage"],
                condition=Q(state__in=["QUEUED", "RUNNING", "VERIFYING"]),
                name="one_active_release_execution",
            )
        ]


class ReleaseCallback(ValidatedRecord):
    execution = models.ForeignKey(ReleaseExecution, on_delete=models.PROTECT, related_name="callbacks")
    event_id = models.CharField(max_length=120)
    sequence = models.PositiveBigIntegerField()
    digest = models.CharField(max_length=64)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["execution", "event_id"], name="release_callback_unique"),
            models.UniqueConstraint(fields=["execution", "sequence"], name="release_callback_sequence"),
        ]
