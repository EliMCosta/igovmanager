"""The processes the platform ships for the kinds of record that run flows (``work.flow_types``): one per kind,
in the root unit and owned by its head, published as a list of steps and run by default for the kind. The
institution edits the steps afterwards as on any process; a kind that already has a process gets none."""

import logging
from datetime import timedelta

from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy

from core.localization import organization_locale
from core.models import OrganizationUnit
from core.permissions import unit_tree
from governance import models as m
from work.flow_types import get_flow_type

logger = logging.getLogger(__name__)

# Per kind: (step name, planned working days, indexes of the steps before it). The steps are generic on purpose:
# each institution adapts them to its own rules.
STEPS = {
    "procurement": [
        (gettext_lazy("Define the need"), 5, []),
        (gettext_lazy("Specify the solution"), 10, [1]),
        (gettext_lazy("Research the market"), 10, [2]),
        (gettext_lazy("Select the supplier"), 15, [3]),
        (gettext_lazy("Sign the contract"), 5, [4]),
    ],
    "contract-renewal": [
        (gettext_lazy("Assess contract performance"), 5, []),
        (gettext_lazy("Confirm the supplier's interest"), 5, [1]),
        (gettext_lazy("Check prices"), 10, [1]),
        (gettext_lazy("Legal review"), 5, [2, 3]),
        (gettext_lazy("Sign the addendum"), 3, [4]),
    ],
}
MARGIN = 5


def _root():
    """The root unit the built-in processes go to: the first, by code, with an active head.
    ponytail: one root only, as a kind has one default process; records under another root get no start."""
    for unit in OrganizationUnit.objects.filter(parent__isnull=True, active=True).order_by("code"):
        head = unit.head
        if head is not None and head.is_active:
            return unit, head
    return None, None


def _code(kind, unit):
    base, code, n = kind.upper(), kind.upper(), 1
    while m.ITProcess.objects.filter(unit=unit, code=code).exists():
        n += 1
        code = f"{base}-{n}"
    return code


def _rows(flow_type):
    # Whoever starts the flow from the record (who operates the kind's flows there) carries out its steps, and
    # hands one on by reassigning it; the owner routes them to other people or pools in the steps editor.
    return [
        {
            "code": "",
            "name": str(name),
            "performer": "starter",
            "duration": days,
            "predecessors": [f"Step_{n}" for n in before],
        }
        for name, days, before in STEPS[flow_type.code]
    ]


def _install(kind, unit, head):
    from governance.services import architecture, bpm
    from work.catalog_links import lock_catalog_links
    from work.project_services import lock_graph

    flow_type = get_flow_type(kind)
    with transaction.atomic(), organization_locale():
        architecture.lock()
        lock_graph()
        lock_catalog_links()
        if m.ITProcess.objects.filter(flow_type=kind).exists():
            return None
        category = (
            m.ReferenceValue.objects.filter(kind="PROCESS_CATEGORY", active=True, code="MANAGEMENT").first()
            or m.ReferenceValue.objects.filter(kind="PROCESS_CATEGORY", active=True).first()
        )
        if category is None:
            raise ValidationError("Create a process category first.")
        purpose = _("The platform's process for this kind of record: adapt its steps to the institution.")
        process = m.ITProcess.objects.create(
            code=_code(kind, unit),
            name=str(flow_type.label),
            description=purpose,
            purpose=purpose,
            inputs=str(flow_type.label),
            outputs=str(flow_type.label),
            unit=unit,
            owner=head,
            category=category,
            next_review=timezone.localdate() + timedelta(days=365),
            flow_type=kind,
            default_for_flow_type=True,
            builtin=True,
        )
        bpm.install(
            process,
            _rows(flow_type),
            margin=MARGIN,
            evidence=_("Built-in process published by the platform."),
        )
        return process


def ensure():
    """Creates the built-in process of every kind that has no process yet, once a root unit has a head."""
    missing = [kind for kind in STEPS if not m.ITProcess.objects.filter(flow_type=kind).exists()]
    if not missing:
        return []
    unit, head = _root()
    if unit is None:
        return []
    created = []
    for kind in missing:
        try:
            process = _install(kind, unit, head)
        except ValidationError as exc:
            logger.warning("Built-in process for %s not created: %s", kind, exc)
            continue
        if process is not None:
            created.append(process)
    return created


def missing_head(flow_type, subject):
    """The root unit above ``subject`` whose head is missing when that is why the kind has no process; else None."""
    if flow_type.code not in STEPS or m.ITProcess.objects.filter(flow_type=flow_type.code).exists():
        return None
    unit_id = flow_type.unit_id(subject)
    roots = OrganizationUnit.objects.filter(parent__isnull=True, active=True).order_by("code")
    if unit_id:
        root_id = ([str(unit_id), *unit_tree().ancestor_ids(unit_id)])[-1]
        roots = roots.filter(pk=root_id)
    root = roots.first()
    if root is None or (root.head is not None and root.head.is_active):
        return None
    return root
