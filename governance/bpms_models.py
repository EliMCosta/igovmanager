"""Executable process models: a compiled, immutable deployment of an approved TO BE and how it starts."""

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models
from django.db.models.fields.json import KT
from django.utils import timezone
from django.utils.translation import gettext, pgettext_lazy
from django.utils.translation import gettext_lazy as _

from core.encryption import EncryptedTextField
from core.models import TimeStampedUUIDModel
from core.outbound import normalized_origin
from core.permissions import unit_tree
from work.flow_models import ScheduleStatus


class ProcessDeployment(TimeStampedUUIDModel):
    """The graph an approved executable TO BE compiled to; it runs while its revision is the baseline."""

    revision = models.OneToOneField(
        "governance.ProcessModelRevision", on_delete=models.PROTECT, related_name="deployment"
    )
    process = models.ForeignKey("governance.ITProcess", on_delete=models.PROTECT, related_name="deployments")
    graph = models.JSONField()
    digest = models.CharField(max_length=64)
    # Set by the process owner on this version; a later deployment starts without it.
    project_use = models.BooleanField(_("Available for projects"), default=False)

    class Meta:
        verbose_name = _("Process deployment")
        verbose_name_plural = _("Process deployments")
        ordering = ["-created_at", "pk"]

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise ValidationError(gettext("Process deployments are immutable; approve a new model instead."))
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError(gettext("Process deployments cannot be deleted."))

    @property
    def is_live(self):
        from governance.services.bpm import latest_baseline

        return latest_baseline(self.process) == self.revision

    @property
    def adopted_at(self):
        """When its version went live, or None before its adoption."""
        from governance.bpm_models import ProcessBaselineAdoption

        return (
            ProcessBaselineAdoption.objects.filter(revision_id=self.revision_id)
            .values_list("created_at", flat=True)
            .first()
        )


class ProcessStartTrigger(TimeStampedUUIDModel):
    class Kind(models.TextChoices):
        NONE = "none", _("Started by a person")
        MESSAGE = "message", _("Message")
        TIMER = "timer", _("Timer")
        EVENT = "event", _("Record event")

    deployment = models.ForeignKey(ProcessDeployment, on_delete=models.PROTECT, related_name="triggers")
    element_id = models.CharField(max_length=255)
    kind = models.CharField(max_length=20, choices=Kind.choices)
    object_type = models.CharField(max_length=100, blank=True)
    filter = models.JSONField(default=dict, blank=True)
    condition = models.TextField(blank=True)
    # A message start's message; a record event's event text (``bpms_events``), its type in ``object_type``.
    message_name = models.CharField(max_length=255, blank=True)
    # First due time of a timer start; the runtime moves it forward.
    next_due = models.DateTimeField(null=True, blank=True)

    class Meta:
        verbose_name = _("Process start trigger")
        verbose_name_plural = _("Process start triggers")
        ordering = ["deployment", "element_id"]
        indexes = [models.Index(fields=["kind", "object_type"], name="bpms_trigger_kind_type")]
        constraints = [
            models.UniqueConstraint(fields=["deployment", "element_id"], name="uniq_bpms_trigger_element")
        ]


class ProcessInstance(TimeStampedUUIDModel):
    """One run of a deployment; it keeps running on that deployment whatever version is adopted later."""

    class State(models.TextChoices):
        RUNNING = "RUNNING", _("Running")
        # Paused: its steps wait, and what reaches it meanwhile (``deferred``) applies when it resumes.
        SUSPENDED = "SUSPENDED", pgettext_lazy("process instance", "Suspended")
        COMPLETED = "COMPLETED", _("Completed")
        TERMINATED = "TERMINATED", _("Terminated")
        FAILED = "FAILED", _("Failed")

    deployment = models.ForeignKey(ProcessDeployment, on_delete=models.PROTECT, related_name="instances")
    process = models.ForeignKey("governance.ITProcess", on_delete=models.PROTECT, related_name="instances")
    unit = models.ForeignKey("core.OrganizationUnit", on_delete=models.PROTECT, related_name="+")
    parent = models.ForeignKey(
        "self", on_delete=models.PROTECT, null=True, blank=True, related_name="children"
    )
    parent_token = models.ForeignKey(
        "governance.ProcessToken", on_delete=models.PROTECT, null=True, blank=True, related_name="+"
    )
    business_key = models.CharField(max_length=120, blank=True)
    # A project instance: its tasks belong to ``project``, under the delivery ``project_parent``.
    project = models.ForeignKey(
        "work.Project", on_delete=models.PROTECT, null=True, blank=True, related_name="process_instances"
    )
    project_parent = models.ForeignKey(
        "work.Task", on_delete=models.PROTECT, null=True, blank=True, related_name="+"
    )
    # Who holds each declared responsibility: {key: "user:<pk>" | "role:<id>" | "capability:<code>"}.
    responsibilities = models.JSONField(default=dict, blank=True)
    # The start form's idempotency key: one instance per key and process.
    start_key = models.CharField(max_length=64, blank=True)
    # The kind of record (a ``work.flow_types`` code) it runs for, its subject: one open instance per record.
    context = models.CharField(max_length=40, blank=True, default="")
    # The record's cycle at start; target_date may be an operator-chosen scheduling deadline.
    subject_target_date = models.DateField(null=True, blank=True)
    subject_type = models.CharField(max_length=100, blank=True)
    subject_id = models.CharField(max_length=80, blank=True)
    variables = models.JSONField(default=dict, blank=True)
    is_test = models.BooleanField(default=False)
    # How many internal sends in a row led to this instance through message starts.
    hops = models.PositiveSmallIntegerField(default=0)
    state = models.CharField(max_length=12, choices=State.choices, default=State.RUNNING)
    end_element = models.CharField(max_length=255, blank=True)
    error_code = models.CharField(max_length=255, blank=True)
    started_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, blank=True, related_name="+"
    )
    started_at = models.DateTimeField(default=timezone.now)
    ended_at = models.DateTimeField(null=True, blank=True)
    # A list of steps (``bpms_compile.profile``) plans every step's task at its start (``bpms_plan``).
    planned = models.BooleanField(default=False)
    # The engine signals that reached it while suspended, in order; and whether its project's pause did it.
    deferred = models.JSONField(default=list, blank=True)
    paused_with_project = models.BooleanField(default=False)
    target_date = models.DateField(null=True, blank=True)
    baseline_end = models.DateField(null=True, blank=True)
    projected_end = models.DateField(null=True, blank=True)
    schedule_status = models.CharField(max_length=10, choices=ScheduleStatus.choices, blank=True)

    # The audit trail can never be erased, so it keeps a keyed digest of the data, never the data: a
    # business key is a reference typed by people and may identify a person.
    audit_digest_fields = {"variables", "business_key", "deferred"}  # a deferred message holds its payload

    class Meta:
        verbose_name = _("Process instance")
        verbose_name_plural = _("Process instances")
        ordering = ["-started_at", "pk"]
        indexes = [models.Index(fields=["process", "state"], name="bpms_instance_process_state")]
        constraints = [
            models.UniqueConstraint(
                fields=["process", "start_key"],
                condition=~models.Q(start_key=""),
                name="uniq_bpms_instance_start_key",
            ),
            models.UniqueConstraint(
                fields=["context", "subject_id"],
                condition=models.Q(state__in=["RUNNING", "SUSPENDED"]) & ~models.Q(context=""),
                name="uniq_bpms_instance_open_context",
            ),
        ]

    def element_name(self, element_id):
        from governance.services.bpmn_ids import display_code

        node = self.deployment.graph["nodes"].get(element_id) or {}
        return node.get("name") or display_code(self.process, element_id)

    @property
    def started_on(self):
        """Its start day: the flow types' hooks read it (and ``subject_id``) as they read a flow run's."""
        return timezone.localdate(self.started_at)

    @property
    def title(self):
        """What the instance is about: the label of its record event, else its business key (``listed`` reads
        the label alone)."""
        if hasattr(self, "record_label"):
            return self.record_label or self.business_key
        record = self.variables.get("record")
        return (isinstance(record, dict) and record.get("label")) or self.business_key

    @property
    def current_elements(self):
        """Names of the elements its live tokens are at (``listed`` prefetches the tokens)."""
        tokens = getattr(self, "live_tokens", None)
        if tokens is None:
            tokens = self.tokens.filter(state__in=LIVE_STATES)
        return [self.element_name(token.element_id) for token in tokens]


# Instances not ended: a suspended one is running, paused.
OPEN_STATES = (ProcessInstance.State.RUNNING, ProcessInstance.State.SUSPENDED)


class ProcessToken(TimeStampedUUIDModel):
    """Where an instance is: one token per path; finished tokens stay as its history."""

    class State(models.TextChoices):
        ACTIVE = "ACTIVE", _("Active")
        WAITING = "WAITING", _("Waiting")
        DONE = "DONE", _("Done")
        CANCELLED = "CANCELLED", _("Cancelled")

    class Wait(models.TextChoices):
        TASK = "TASK", _("Task")
        JOIN = "JOIN", _("Parallel paths")
        SCOPE = "SCOPE", _("Subprocess")
        INCIDENT = "INCIDENT", _("Incident")
        EVENT = "EVENT", _("Event")
        CHILD = "CHILD", _("Called process")
        HTTP = "HTTP", _("HTTP call")

    instance = models.ForeignKey(ProcessInstance, on_delete=models.PROTECT, related_name="tokens")
    element_id = models.CharField(max_length=255)
    # The token of the enclosing subprocess.
    scope = models.ForeignKey("self", on_delete=models.PROTECT, null=True, blank=True, related_name="+")
    via_flow = models.CharField(max_length=255, blank=True)
    state = models.CharField(max_length=10, choices=State.choices, default=State.ACTIVE)
    wait = models.CharField(max_length=10, choices=Wait.choices, blank=True)
    child = models.ForeignKey(
        ProcessInstance, on_delete=models.PROTECT, null=True, blank=True, related_name="+"
    )
    entered_at = models.DateTimeField(default=timezone.now)
    left_at = models.DateTimeField(null=True, blank=True)
    # What happened that the state does not say, e.g. a message recorded but delivered outside.
    note = models.CharField(max_length=255, blank=True)
    # Who closed its task and the decision field's value then: kept when the variables are purged.
    performed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )
    outcome = models.CharField(max_length=120, blank=True)

    class Meta:
        verbose_name = _("Process token")
        verbose_name_plural = _("Process tokens")
        ordering = ["created_at", "pk"]
        indexes = [models.Index(fields=["instance", "state"], name="bpms_token_instance_state")]


LIVE_STATES = (ProcessToken.State.ACTIVE, ProcessToken.State.WAITING)


def listed(instances):
    """Instances as lists show them: process, version, current elements, open incidents and title."""
    return (
        instances.select_related("process", "deployment__revision", "started_by")
        .annotate(
            open_incidents=models.Count("incidents", filter=models.Q(incidents__state="OPEN")),
            record_label=KT("variables__record__label"),
        )
        .order_by("-started_at", "pk")
        .defer("deployment__revision__xml", "variables")  # lists never draw the diagram, nor read the data
        .prefetch_related(
            models.Prefetch(
                "tokens", queryset=ProcessToken.objects.filter(state__in=LIVE_STATES), to_attr="live_tokens"
            )
        )
    )


class ProcessIncident(TimeStampedUUIDModel):
    """A step the engine could not take; the token waits until someone retries or resolves it."""

    class Kind(models.TextChoices):
        EXPRESSION = "EXPRESSION", _("Expression")
        NO_PATH = "NO_PATH", _("No path")
        SERVICE = "SERVICE", _("Service")
        HTTP = "HTTP", _("HTTP call")
        CALL = "CALL", _("Called process")
        LOOP = "LOOP", _("Loop")
        UNHANDLED_ERROR = "UNHANDLED_ERROR", _("Unhandled error")
        TASK_CANCELLED = "TASK_CANCELLED", _("Task cancelled")
        VARIABLES = "VARIABLES", _("Variables")
        INTERNAL = "INTERNAL", _("Internal error")

    class State(models.TextChoices):
        OPEN = "OPEN", _("Open")
        RESOLVED = "RESOLVED", _("Resolved")

    instance = models.ForeignKey(ProcessInstance, on_delete=models.PROTECT, related_name="incidents")
    token = models.ForeignKey(
        ProcessToken, on_delete=models.PROTECT, null=True, blank=True, related_name="incidents"
    )
    element_id = models.CharField(max_length=255)
    kind = models.CharField(max_length=16, choices=Kind.choices)
    message = models.TextField()
    details = models.JSONField(default=dict, blank=True)
    state = models.CharField(max_length=10, choices=State.choices, default=State.OPEN)
    resolved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, blank=True, related_name="+"
    )
    resolved_at = models.DateTimeField(null=True, blank=True)

    audit_digest_fields = {"details"}  # a call's answer excerpt and the operator's note

    class Meta:
        verbose_name = _("Process incident")
        verbose_name_plural = _("Process incidents")
        ordering = ["-created_at", "pk"]


class ProcessSubscription(TimeStampedUUIDModel):
    """A token waiting for a timer or a message: at a catch event, or at a boundary of its activity."""

    class Kind(models.TextChoices):
        MESSAGE = "MESSAGE", _("Message")
        TIMER = "TIMER", _("Timer")
        EVENT = "EVENT", _("Record event")

    instance = models.ForeignKey(ProcessInstance, on_delete=models.PROTECT, related_name="subscriptions")
    # The waiting token of a catch event, or the host's token of a boundary.
    token = models.ForeignKey(ProcessToken, on_delete=models.PROTECT, related_name="subscriptions")
    element_id = models.CharField(max_length=255)
    kind = models.CharField(max_length=10, choices=Kind.choices)
    message_name = models.CharField(max_length=255, blank=True)
    correlation = models.CharField(max_length=255, blank=True)
    due_at = models.DateTimeField(null=True, blank=True)
    repeats_left = models.PositiveIntegerField(null=True, blank=True)
    active = models.BooleanField(default=True)

    class Meta:
        verbose_name = _("Process subscription")
        verbose_name_plural = _("Process subscriptions")
        ordering = ["created_at", "pk"]
        indexes = [
            models.Index(fields=["kind", "active", "due_at"], name="bpms_sub_kind_active_due"),
            models.Index(
                fields=["kind", "message_name", "correlation"],
                condition=models.Q(active=True),
                name="bpms_sub_message",
            ),
        ]


class ProcessConnector(TimeStampedUUIDModel):
    """An allowlisted HTTPS destination of service tasks and sends; models name it by code, never
    holding its URL or secret. Disabled instead of deleted: deployments keep naming it."""

    code = models.SlugField(_("Code"), unique=True)
    name = models.CharField(_("Name"), max_length=120)
    unit = models.ForeignKey(
        "core.OrganizationUnit", on_delete=models.PROTECT, related_name="+", verbose_name=_("Unit")
    )
    base_url = models.URLField(_("Base URL"))
    secret = EncryptedTextField(_("Secret"))
    enabled = models.BooleanField(_("Enabled"), default=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, blank=True, related_name="+"
    )

    class Meta:
        verbose_name = _("Process connector")
        verbose_name_plural = _("Process connectors")
        ordering = ["code"]

    def __str__(self):
        return self.name

    def clean(self):
        # The origin is vetted for a new destination only: each call checks it again, so a connector whose
        # origin was withdrawn can still be disabled or have its secret rotated.
        stored = (
            None
            if self._state.adding
            else type(self).objects.filter(pk=self.pk).values_list("base_url", flat=True).first()
        )
        if self.base_url != stored:
            self._check_origin()
        if len(self.secret or "") < 32:
            raise ValidationError({"secret": gettext("Use a secret with at least 32 characters.")})

    def _check_origin(self):
        try:
            origin = normalized_origin(self.base_url)
        except ValidationError as exc:
            raise ValidationError({"base_url": exc.messages}) from exc
        allowed = settings.BPMS_ALLOWED_ORIGINS | settings.BPMS_ALLOWED_PRIVATE_ORIGINS
        if origin not in {normalized_origin(value) for value in allowed}:
            raise ValidationError(  # the docs name the settings for the administrators
                {
                    "base_url": gettext(
                        "Calls to this address are not allowed; ask the platform administrator to allow it."
                    )
                }
            )


# What the platform provides to expressions (the trigger's record, the business key, the starter): clients,
# messages, calls and models never write these variables.
RESERVED_VARIABLES = frozenset({"record", "business_key", "starter"})


def reserved_problem(names):
    """Why variables named ``names`` may not be written, or None when none of them is reserved."""
    if reserved := RESERVED_VARIABLES.intersection(names):
        return gettext("These variable names are reserved by the platform: %(names)s.") % {
            "names": ", ".join(sorted(reserved))
        }
    return None


def usable_connectors(unit_id):
    """The enabled connectors a process of ``unit_id`` may call: those of its own unit, so that separate
    units hold separate secrets and a receiver can tell them apart."""
    return ProcessConnector.objects.filter(enabled=True, unit_id=unit_id)


def unit_line(unit_id):
    """What a process of ``unit_id`` reaches: its unit, the units above it and the units below it."""
    tree = unit_tree()
    return {str(unit_id), *tree.ancestor_ids(unit_id), *tree.descendant_ids([unit_id])}
