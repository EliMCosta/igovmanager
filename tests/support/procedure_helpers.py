"""Explicitly prepare approved procedures for pre-existing workflow scenarios."""

from django.contrib.auth import get_user_model

from compliance.models import ControlTest
from compliance.services.procedures import draft_revision, review_revision, submit_revision
from core.models import Role, RoleAssignment


def approve_test(test):
    author, _ = get_user_model().objects.get_or_create(username="procedure.fixture.author")
    reviewer, _ = get_user_model().objects.get_or_create(username="procedure.fixture.reviewer")
    RoleAssignment.objects.get_or_create(user=author, role_id=Role.GOVERNANCE_MANAGER)
    RoleAssignment.objects.get_or_create(user=reviewer, role_id=Role.COMPLIANCE_MANAGER)
    if not test.approved_revision_id:
        revision = draft_revision(test, author)
        submit_revision(revision, author, reviewer)
        review_revision(revision, reviewer, approve=True)
        test.refresh_from_db()
    return test


def prepare_procedures(program):
    program.refresh_from_db()
    baseline = program.current_baseline
    if not baseline:
        return
    for item in baseline.controls.all():
        tests = list(item.tests.filter(active=True))
        if not tests:
            tests = [
                ControlTest.objects.create(
                    program_control=item,
                    name="Procedimento do cenário",
                    objective="Verificar implementação",
                    procedure="Inspecionar evidências",
                    expected_result="Implementação demonstrada",
                )
            ]
        for test in tests:
            approve_test(test)
