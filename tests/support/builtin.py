"""The built-in processes of contract renewals and procurements, as a root unit's head gets them."""

from core.models import JobPosition, JobPositionKind, Position
from governance.models import ITProcess
from governance.services import builtin_processes


def builtin(unit, head):
    """{kind: its built-in process}, in ``unit`` (a root) owned by ``head``, who becomes the unit's head."""
    career = JobPosition.objects.get_or_create(
        kind=JobPositionKind.CAREER, code="HEAD", defaults={"name": "Head of unit"}
    )[0]
    Position.objects.create(unit=unit, career_position=career, leadership="HEAD", occupant=head)
    builtin_processes.ensure()
    return {p.flow_type: p for p in ITProcess.objects.filter(flow_type__in=builtin_processes.STEPS)}
