"""The deliberately small SemVer profile used by business revisions."""

import re
from contextlib import contextmanager
from hashlib import blake2b

from django.core.exceptions import ValidationError
from django.core.validators import RegexValidator
from django.db import IntegrityError, connections, models, router, transaction
from django.utils.translation import gettext, gettext_lazy

INITIAL_VERSION = "0.1.0-alpha.1"
PATTERN = r"(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)(-(alpha|beta|rc)\.[1-9][0-9]*)?"
REGEX = rf"^{PATTERN}$"
MESSAGE = gettext_lazy(
    "Use MAJOR.MINOR.PATCH, optionally followed by -alpha.N, -beta.N or -rc.N (N starts at 1)."
)
validator = RegexValidator(rf"\A{PATTERN}\Z", MESSAGE)
PHASES = {"alpha": 0, "beta": 1, "rc": 2, "": 3}


def parse(value):
    if not isinstance(value, str) or len(value) > 80 or not re.fullmatch(PATTERN, value):
        raise ValidationError(MESSAGE, code="invalid_semver")
    base, separator, suffix = value.partition("-")
    phase, _, sequence = suffix.partition(".")
    return (*map(int, base.split(".")), PHASES[phase], int(sequence) if separator else 0)


def validate(value):
    parse(value)


def suggest(origin=None, *, change="patch", phase=None, existing=()):
    """Suggest against the selected origin, not an unrelated newer release line."""
    used = set(existing)
    if not origin:
        candidate = INITIAL_VERSION
    else:
        major, minor, patch, phase_index, sequence = parse(origin)
        current_phase = next(name for name, index in PHASES.items() if index == phase_index)
        if change not in {"major", "minor", "patch", "phase"}:
            raise ValidationError(gettext("Select a valid change type."))
        if phase is not None and phase not in PHASES:
            raise ValidationError(gettext("Select a valid release phase."))
        if change == "major":
            major, minor, patch = major + 1, 0, 0
        elif change == "minor":
            minor, patch = minor + 1, 0
        elif change == "patch":
            patch += 1
        selected = current_phase if phase is None else phase
        base = f"{major}.{minor}.{patch}"
        counter = max((parse(v)[4] for v in used if v.startswith(f"{base}-{selected}.")), default=0) + 1
        if change == "phase" and selected == current_phase:
            counter = max(counter, sequence + 1)
        candidate = f"{base}-{selected}.{counter}" if selected else base
        if parse(candidate) <= parse(origin):
            raise ValidationError(gettext("The new version must follow its origin."))
    while candidate in used:
        major, minor, patch, phase_index, sequence = parse(candidate)
        selected = next(name for name, index in PHASES.items() if index == phase_index)
        candidate = (
            f"{major}.{minor}.{patch}-{selected}.{sequence + 1}"
            if selected
            else f"{major}.{minor}.{patch + 1}"
        )
    return candidate


def automatic(existing):
    values = list(existing)
    if not values:
        return INITIAL_VERSION
    origin = max(values, key=parse)
    return suggest(origin, change="phase" if "-" in origin else "patch", existing=values)


def version_field():
    return models.CharField(gettext_lazy("Semantic version"), max_length=80, validators=[validator])


def constraints(name, scope, field="semver"):
    return [
        models.CheckConstraint(
            condition=models.Q(**{f"{field}__regex": REGEX}) & ~models.Q(**{f"{field}__contains": "\n"}),
            name=f"{name}_semver_format",
        ),
        models.UniqueConstraint(fields=[*scope, field], name=f"{name}_semver_unique"),
    ]


@contextmanager
def lock_scope(model, scope, using):
    """A stable advisory lock also covers the first revision of a global series."""
    with transaction.atomic(using=using):
        connection = connections[using]
        if connection.vendor == "postgresql":
            from core.models import TASK_GRAPH_LOCK

            identity = f"{model._meta.label_lower}:{sorted((k, str(v)) for k, v in scope.items())}"
            key = int.from_bytes(blake2b(identity.encode(), digest_size=8).digest(), "big", signed=True)
            with connection.cursor() as cursor:
                # Graph first: a version save audits under the graph lock (AuditEvent.lock_trail).
                cursor.execute("SELECT pg_advisory_xact_lock(%s)", [TASK_GRAPH_LOCK])
                cursor.execute("SELECT pg_advisory_xact_lock(%s)", [key])
        yield


class BusinessVersionMixin:
    """Shared identity validation; domain approval and content rules stay in each model."""

    def get_semver_phase_display(self):
        phase = self.semver.partition("-")[2].partition(".")[0]
        return {
            "": gettext("Stable"),
            "alpha": gettext("Alpha"),
            "beta": gettext("Beta"),
            "rc": gettext("Release candidate"),
        }[phase]

    semver_scope = ()
    semver_origin = None

    def version_scope(self):
        return {name: self._meta.get_field(name).to_python(getattr(self, name)) for name in self.semver_scope}

    def prepare_semver(self, using=None, *, allocate=False):
        using = using or self._state.db or router.db_for_write(type(self), instance=self)
        if getattr(self, "_automatic_semver", False) and self.semver != self._automatic_semver_value:
            self._automatic_semver = False
        if not self.semver or (allocate and getattr(self, "_automatic_semver", False)):
            self.semver = automatic(
                type(self)
                .objects.using(using)
                .filter(**self.version_scope())
                .exclude(pk=self.pk)
                .values_list("semver", flat=True)
            )
            self._automatic_semver = True
            self._automatic_semver_value = self.semver
        try:
            validate(self.semver)
        except ValidationError as exc:
            raise ValidationError({"semver": exc.messages}) from exc
        if not self._state.adding:
            old = type(self).objects.using(using).get(pk=self.pk)
            if old.semver != self.semver or old.version_scope() != self.version_scope():
                raise ValidationError({"semver": gettext("Version item and identifier are immutable.")})
        if self.semver_origin and getattr(self, f"{self.semver_origin}_id", None):
            origin = getattr(self, self.semver_origin)
            if parse(self.semver) <= parse(origin.semver):
                raise ValidationError({"semver": gettext("The new version must follow its origin.")})

    def full_clean(self, exclude=None, validate_unique=True, validate_constraints=True):
        self.prepare_semver()
        excluded = set(exclude or ())
        if self._state.adding and getattr(self, "_automatic_semver", False):
            # This is an unreserved suggestion. Its uniqueness is checked again
            # under the scope lock in save(), after any domain-level validation.
            excluded.add("semver")
        return super().full_clean(
            exclude=excluded, validate_unique=validate_unique, validate_constraints=validate_constraints
        )

    def save(self, *args, **kwargs):
        using = kwargs.get("using") or router.db_for_write(type(self), instance=self)
        self.prepare_semver(using)
        with lock_scope(type(self), self.version_scope(), using):
            self.prepare_semver(using, allocate=self._state.adding)
            if (
                type(self)
                .objects.using(using)
                .filter(**self.version_scope(), semver=self.semver)
                .exclude(pk=self.pk)
                .exists()
            ):
                raise ValidationError({"semver": gettext("This version already exists for this item.")})
            try:
                with transaction.atomic(using=using):
                    result = super().save(*args, **kwargs)
            except IntegrityError as exc:
                if "semver_unique" not in str(exc) and "semver" not in str(exc):
                    raise
                raise ValidationError(
                    {"semver": gettext("This version already exists for this item.")}
                ) from exc
            self._automatic_semver = False
            return result
