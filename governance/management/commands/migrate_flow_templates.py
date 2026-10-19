"""Turns each active configurable flow template into an organizational process (a list of steps published by its
owner through the light path) and freezes the template; ``--revert`` unfreezes them. Grants nobody anything."""

from datetime import timedelta

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.management.base import BaseCommand, CommandError
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.utils import timezone, translation
from django.utils.text import slugify
from django.utils.translation import gettext as _

from core.forms import person_label
from core.models import CapabilityCode, OrganizationUnit
from core.permissions import has_action_capability
from governance import models as m
from governance.services import bpm
from work import flows
from work.flow_models import FlowTemplate
from work.permissions import eligible_users


class Command(BaseCommand):
    help = (
        "Migrate active flow templates into organizational processes published by --owner (dry run unless "
        "--apply), or unfreeze migrated templates (--revert). Idempotent; grants no access."
    )

    def add_arguments(self, parser):
        parser.add_argument("--unit", help="Code or id of the unit of the new processes.")
        parser.add_argument("--owner", help="Username of the owner who publishes them.")
        parser.add_argument("--apply", action="store_true", help="Save; without it nothing is saved.")
        parser.add_argument("--revert", action="store_true", help="Unfreeze the migrated templates.")

    def handle(self, *args, unit=None, owner=None, apply=False, revert=False, **options):
        if revert:
            return self._revert()
        if not (unit and owner):
            raise CommandError("Name the unit (--unit) and the owner (--owner).")
        lookup = Q(code=unit) | (Q(pk=unit) if _uuid(unit) else Q())
        unit = OrganizationUnit.objects.filter(lookup, active=True).first()
        if unit is None:
            raise CommandError("No active unit has this code or id.")
        owner = get_user_model().objects.filter(username=owner, is_active=True).first()
        if owner is None:
            raise CommandError("No active user has this username.")
        with translation.override(settings.LANGUAGE_CODE), transaction.atomic():
            self._migrate(unit, owner, apply)
            if not apply:
                transaction.set_rollback(True)
        if not apply:
            self.stdout.write("Dry run: nothing was saved. Run again with --apply.")

    def _migrate(self, unit, owner, apply):
        verb = "Created" if apply else "Would create"
        units = set()
        for template in FlowTemplate.objects.filter(active=True).select_related("process", "migrated_to"):
            if template.migrated_to_id:
                self.stdout.write(f"Skipped “{template}”: already migrated to {template.migrated_to.code}.")
                continue
            try:
                with transaction.atomic():
                    process, created, notes = _migrate(template, unit, owner)
            except (ValidationError, PermissionDenied, IntegrityError) as exc:
                reasons = getattr(exc, "messages", None) or [str(exc) or "Permission denied."]
                self.stdout.write(f"Not migrated “{template}”: {' '.join(map(str, reasons))}")
                continue
            units.add(process.unit)
            action = verb if created else ("Reused" if apply else "Would reuse")
            self.stdout.write(
                f"{action} process {process.code} “{process.name}” for “{template}” "
                f"({template.flow_type_label})."
            )
            for note in notes:
                self.stdout.write(f"  {note}")
        # Settings → Configurable flows edited the templates; the processes are edited with PROCESSES_MANAGE.
        administrators = eligible_users(
            set(), capability=CapabilityCode.SETTINGS_FLOWS_MANAGE, action="update"
        )
        for where in sorted(units, key=str):
            losing = [
                person_label(person)
                for person in administrators
                if not has_action_capability(
                    person, CapabilityCode.PROCESSES_MANAGE, "update", unit_id=str(where.pk)
                )
            ]
            if losing:
                self.stdout.write(
                    f"These people edit flow templates but would lose editing them, having no right to update "
                    f"processes in {where} (nothing is granted): {', '.join(losing)}."
                )

    def _revert(self):
        kinds = set()
        for template in FlowTemplate.objects.filter(migrated_to__isnull=False).select_related("migrated_to"):
            FlowTemplate.objects.filter(pk=template.pk).update(migrated_to=None)
            kinds.add(template.flow_type)
            self.stdout.write(f"Unfroze “{template}” (its process {template.migrated_to.code} stays).")
        switched = sorted(kind for kind in kinds if flows.engine(kind) == flows.BPMS)
        if switched:
            values = ", ".join(f'"{kind}": "legacy"' for kind in switched)
            self.stdout.write(
                f"Set back in FLOW_ENGINE: {values}. Open process runs end on the process engine."
            )


def _uuid(value):
    try:
        return bool(OrganizationUnit._meta.pk.to_python(value))
    except ValidationError:
        return False


def _code(name, unit):
    """A process code from the template's name, unique in the unit."""
    base = slugify(name).upper()[:34] or "FLOW"
    code, n = base, 1
    while m.ITProcess.objects.filter(unit=unit, code=code).exists():
        n += 1
        code = f"{base}-{n}"
    return code


def _process(template, unit, owner):
    """(process, created): the template's process, else a new one in ``unit`` owned by ``owner``."""
    if template.process_id:
        return template.process, False
    category = m.ReferenceValue.objects.filter(kind="PROCESS_CATEGORY", active=True).first()
    if category is None:
        raise ValidationError("Create a process category first.")
    kind = template.flow_type_label
    process = m.ITProcess(
        code=_code(template.name, unit),
        name=template.name[:180],
        description=template.description or template.name,
        purpose=_("Steps of the flow template “%(name)s”, migrated from Settings → Configurable flows.")
        % {"name": template.name},
        inputs=kind,
        outputs=kind,
        unit=unit,
        owner=owner,
        category=category,
        lifecycle=m.Lifecycle.PLANNED,
        next_review=timezone.localdate() + timedelta(days=365),
    )
    process.full_clean()
    process.save()
    return process, True


def _performer(step):
    if step.assignee_id:
        return f"user:{step.assignee_id}"
    if step.required_role_id:
        return f"role:{step.required_role_id}"
    return f"capability:{step.required_capability.code}"


def _migrate(template, unit, owner):
    """(process, created, notes): the template's steps published as the version in force of its process, which
    runs for its kind of record (by default when the template is the default); the template is frozen."""
    process, created = _process(template, unit, owner)
    steps = list(template.steps.select_related("required_capability").prefetch_related("predecessors"))
    index = {step.code: n for n, step in enumerate(steps, 1)}
    rows = [
        {
            "code": "",
            "name": step.title,
            "performer": _performer(step),
            "unit": str(step.unit_id or ""),
            "duration": step.duration_days,
            "template": str(step.task_template_id or ""),
            "presets": {key: str(value) for key, value in (step.custom_values or {}).items()},
            "predecessors": [f"Step_{index[p.code]}" for p in step.predecessors.all()],
            "description": step.description,
            "legacy_code": step.code,
        }
        for step in steps
    ]
    revision = bpm.steps_draft(owner, process)
    revision = bpm.save_steps(
        owner,
        revision,
        steps=rows,
        responsibilities=[],
        version=revision.version,
        margin=template.safety_margin_days,
    )
    bpm.publish(owner, revision, version=revision.version)
    notes = []
    default = template.is_default
    other = m.ITProcess.objects.filter(flow_type=template.flow_type, default_for_flow_type=True).exclude(
        pk=process.pk
    )
    if default and other.exists():
        notes.append(f"Not the default: {other.first().code} already runs for this kind by default.")
        default = False
    m.ITProcess.objects.filter(pk=process.pk).update(
        flow_type=template.flow_type, default_for_flow_type=default
    )
    FlowTemplate.objects.filter(pk=template.pk).update(migrated_to=process, process=process)
    if flows.engine(template.flow_type) == flows.LEGACY:
        notes.append(f'New flows start on it once FLOW_ENGINE has "{template.flow_type}": "bpms".')
    return process, created, notes
