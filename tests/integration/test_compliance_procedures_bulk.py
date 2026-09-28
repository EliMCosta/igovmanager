from datetime import timedelta

import pytest
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.urls import reverse
from django.utils import timezone

from compliance.models import ComplianceProgram, ControlTest, ControlTestRevision
from compliance.services.procedures import generate_draft_procedures
from compliance.services.programs import activate_baseline
from compliance.services.workflow import start_campaign
from core.models import Role, RoleAssignment
from tests.support import compliance as compliance_cases
from tests.support.compliance import configured_baseline
from tests.support.planning_helpers import plan_execution

catalog_factory = compliance_cases.catalog_factory
pytestmark = pytest.mark.django_db


def _baseline(catalog_factory, user_factory, unit):
    release, control, _ = catalog_factory()
    manager = user_factory(role=Role.GOVERNANCE_MANAGER)
    program = ComplianceProgram.objects.create(code="PROC", name="Procedures", unit=unit)
    baseline, item = configured_baseline(program, release, control, manager)
    return manager, program, baseline, item


def test_drafts_start_from_scf_and_are_approved_in_bulk(client, catalog_factory, user_factory, unit):
    manager, program, baseline, item = _baseline(catalog_factory, user_factory, unit)
    created = generate_draft_procedures(baseline, manager)
    assert [test.program_control_id for test in created] == [item.pk]
    test = created[0]
    assert item.control.code in test.name
    assert test.revisions.get().state == "DRAFT"
    assert generate_draft_procedures(baseline, manager) == []

    reviewer = get_user_model().objects.create(username="procedure.bulk.reviewer")
    RoleAssignment.objects.create(user=reviewer, role_id=Role.COMPLIANCE_MANAGER)
    client.force_login(manager)
    url = reverse("compliance:baseline-procedures", args=[baseline.pk])
    page = client.get(url)
    assert page.status_code == 200
    [revision] = page.context["drafts"]
    client.post(url, {"action": "submit", "ids": [revision.pk], "reviewer": reviewer.pk})
    revision.refresh_from_db()
    assert revision.state == "REVIEW"

    client.force_login(reviewer)
    assert list(client.get(url).context["reviews"]) == [revision]
    client.post(url, {"action": "approve", "ids": [revision.pk]})
    test.refresh_from_db()
    assert test.approved_revision_id == revision.pk


def test_campaign_lists_every_control_without_an_approved_procedure(catalog_factory, user_factory, unit):
    manager, program, baseline, item = _baseline(catalog_factory, user_factory, unit)
    plan_execution(baseline=baseline)
    activate_baseline(baseline, manager)
    ControlTest.objects.create(
        program_control=item, name="Unapproved", objective="o", procedure="p", expected_result="e"
    )
    today = timezone.localdate()
    with pytest.raises(ValidationError) as error:
        start_campaign(
            program=program, name="C", starts_on=today, due_date=today + timedelta(days=5), actor=manager
        )
    assert item.control.code in " ".join(error.value.messages)
    assert not ControlTestRevision.objects.exists()


def test_new_test_form_is_prefilled_from_scf(client, catalog_factory, user_factory, unit):
    manager, program, baseline, item = _baseline(catalog_factory, user_factory, unit)
    client.force_login(manager)
    response = client.get(reverse("compliance:control-test-create", args=[item.pk]))
    assert response.status_code == 200
    assert item.control.code in response.context["form"].initial["name"]


def test_bulk_page_rejects_bad_input_and_replaced_baselines(client, catalog_factory, user_factory, unit):
    from compliance.models import BaselineRevision

    manager, program, baseline, item = _baseline(catalog_factory, user_factory, unit)
    [test] = generate_draft_procedures(baseline, manager)
    client.force_login(manager)
    url = reverse("compliance:baseline-procedures", args=[baseline.pk])
    revision = test.revisions.get()
    response = client.post(url, {"action": "submit", "ids": [revision.pk], "reviewer": "abc"})
    assert response.status_code == 302
    revision.refresh_from_db()
    assert revision.state == "DRAFT"

    ControlTest.objects.filter(pk=test.pk).update(active=False)
    BaselineRevision.objects.filter(pk=baseline.pk).update(state="SUPERSEDED")
    with pytest.raises(ValidationError):
        generate_draft_procedures(baseline, manager)
    assert client.get(url).context["untested_count"] == 0
