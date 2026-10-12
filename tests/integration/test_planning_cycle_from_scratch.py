from datetime import timedelta

import pytest
from django.core.exceptions import ValidationError
from django.urls import reverse
from django.utils import timezone

from governance.models import (
    GuidingDocumentRevision,
    PlanningFoundationRevision,
    PlanningFoundationState,
    PlanningGuidingDocument,
    PlanningMode,
    PlanningPrinciple,
)
from governance.services.planning import submit_work_plan
from tests.support.planning import _cycle as _cycle
from tests.support.planning import _institutional_context as _institutional_context


def _login(client, user):
    user.set_unusable_password()  # an SSO-style account: no local MFA enrollment
    user.save(update_fields=["password"])
    client.force_login(user)


def _draft_foundation(cycle, manager):
    today = timezone.localdate()
    foundation = PlanningFoundationRevision.objects.create(
        cycle=cycle,
        revision=1,
        ict_mission="Enable institutional objectives through IT.",
        ict_vision="Be a reference in digital government.",
        methodology="Participatory workshops.",
        organizational_strategies="Institutional strategy.",
        work_plan="Prepare, diagnose, plan, deliberate and publish.",
        work_start=today,
        work_end=today + timedelta(days=120),
        created_by=manager,
    )
    PlanningPrinciple.objects.create(
        foundation=foundation, code="VALUE", title="Public value", description="Prioritize results."
    )
    return foundation


@pytest.mark.django_db
def test_an_organizational_plan_starting_later_grounds_the_cycle(client, user_factory):
    manager = user_factory(superuser=True, username="future.manager")
    approver = user_factory(superuser=True, username="future.approver")
    cycle = _cycle(mode=PlanningMode.CONSOLIDATED, manager=manager, approver=approver, suffix="FUT")
    foundation = _draft_foundation(cycle, manager)
    revision, _objective = _institutional_context(foundation, manager, approver)
    PlanningGuidingDocument.objects.filter(foundation=foundation).delete()
    today = timezone.localdate()
    GuidingDocumentRevision.objects.filter(pk=revision.pk).update(effective_from=today + timedelta(days=80))
    revision.refresh_from_db()

    _login(client, manager)
    picker = client.get(
        reverse("management:planning-content-create", args=["guiding-document", foundation.pk])
    )
    assert f'value="{revision.pk}"' in picker.content.decode()
    assert "expired plans are not offered" in picker.content.decode()
    PlanningGuidingDocument.objects.create(foundation=foundation, document_revision=revision)
    submit_work_plan(foundation, manager, approver)
    foundation.refresh_from_db()
    assert foundation.state == PlanningFoundationState.PREPARATION_REVIEW

    # An expired plan is still neither offered nor accepted.
    GuidingDocumentRevision.objects.filter(pk=revision.pk).update(
        effective_from=today - timedelta(days=400), effective_to=today - timedelta(days=1)
    )
    revision.refresh_from_db()
    with pytest.raises(ValidationError):
        PlanningGuidingDocument(foundation=foundation, document_revision=revision).clean()
