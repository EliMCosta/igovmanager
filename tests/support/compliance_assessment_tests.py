from datetime import timedelta

import pytest
from django.utils import timezone

from compliance.models import (
    ComplianceProgram,
    ConformityResult,
    ControlTest,
)
from compliance.services.programs import activate_baseline
from compliance.services.workflow import start_campaign
from core.models import Role
from tests.support import compliance as compliance_cases
from tests.support.compliance import configured_baseline as configured_baseline
from tests.support.planning_helpers import plan_execution as plan_execution
from tests.support.procedure_helpers import approve_test as approve_test
from tests.support.procedure_helpers import prepare_procedures as prepare_procedures

catalog_factory = compliance_cases.catalog_factory


@pytest.fixture
def assessment_setup(catalog_factory, user_factory):
    release, control, _ = catalog_factory()
    manager = user_factory(role=Role.GOVERNANCE_MANAGER)
    reviewer = user_factory(role=Role.COMPLIANCE_MANAGER)
    program = ComplianceProgram.objects.create(code="TESTS", name="Testes obrigatórios")
    baseline, item = configured_baseline(program, release, control, manager)
    plan_execution(baseline=baseline)
    activate_baseline(baseline, manager)
    prepare_procedures(program)
    campaign = start_campaign(
        program=program,
        name="Avaliar",
        starts_on=timezone.localdate(),
        due_date=timezone.localdate() + timedelta(days=5),
        actor=manager,
        reviewer=reviewer,
    )
    assessment = campaign.assessments.get()
    # Model a migrated editable evaluation with no executions yet.
    assessment.test_runs.all().delete()
    assessment.program_control.tests.update(active=False)
    assessment.result = ConformityResult.NOT_APPLICABLE
    assessment.actual_maturity = 0
    assessment.justification = "Justificativa"
    assessment.save()
    return assessment, manager, reviewer


def create_test(assessment, **kwargs):
    return approve_test(
        ControlTest.objects.create(
            program_control=assessment.program_control,
            name="Verificar acesso",
            objective="Verificar permissões",
            procedure="Inspecionar registros",
            expected_result="Acessos autorizados",
            **kwargs,
        )
    )
