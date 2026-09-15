from datetime import timedelta

import pytest
from django.utils import timezone

from compliance.models import (
    AssessmentState,
    ComplianceProgram,
    ControlTest,
)
from compliance.services.programs import (
    activate_baseline,
)
from compliance.services.workflow import (
    start_campaign,
)
from core.models import AccessRole, Capability, Role, RoleAssignment
from tests.support import compliance as compliance_cases
from tests.support import planning_workspace as planning_cases
from tests.support.compliance import configured_baseline as configured_baseline
from tests.support.grc_governance import _draft_revision as _draft_revision
from tests.support.planning_helpers import plan_execution as plan_execution
from tests.support.procedure_helpers import prepare_procedures as prepare_procedures
from tests.support.risk_governance import create_risk as create_risk

catalog_factory = compliance_cases.catalog_factory


planning_case = planning_cases.planning_case


@pytest.fixture
def local_baseline(catalog_factory, user_factory, unit):
    release, control, _ = catalog_factory()
    manager = user_factory(role=Role.GOVERNANCE_MANAGER)
    institutional = ComplianceProgram.objects.create(code="INST", name="Institucional")
    parent, _ = configured_baseline(institutional, release, control, manager)
    plan_execution(baseline=parent)
    activate_baseline(parent, manager)
    program = ComplianceProgram.objects.create(code="LOCAL", name="Local", unit=unit, parent=institutional)
    baseline, item = configured_baseline(program, release, control, manager, parent_revision=parent)
    return manager, baseline, item


def activate(baseline, manager):
    plan_execution(baseline=baseline)
    activate_baseline(baseline, manager)


@pytest.fixture
def finding_case(local_baseline, user_factory):
    manager, baseline, item = local_baseline
    ControlTest.objects.create(
        program_control=item,
        name="Verificar controle",
        objective="Verificar operação",
        procedure="Inspecionar amostra",
        expected_result="Operação comprovada",
    )
    reviewer = user_factory(role=Role.COMPLIANCE_MANAGER)
    risk_reader = AccessRole.objects.create(
        code="FINDING_RISK_READER",
        name="Leitor de riscos para achados",
    )
    risk_reader.capabilities.add(Capability.objects.get(pk="governance.strategy.read"))
    RoleAssignment.objects.create(
        user=reviewer,
        role=risk_reader,
        unit=baseline.program.unit,
    )
    activate(baseline, manager)
    prepare_procedures(baseline.program)
    campaign = start_campaign(
        program=baseline.program,
        name="Avaliação de conformidade",
        starts_on=timezone.localdate(),
        due_date=timezone.localdate() + timedelta(days=5),
        actor=manager,
    )
    assessment = campaign.assessments.get()
    run = assessment.test_runs.get()
    run.result = "FAIL"
    run.save()
    assessment.result = "NAO_CONFORME"
    assessment.actual_maturity = 1
    assessment.justification = "Controle sem evidência de operação."
    assessment.save()
    # Historical approved finding awaiting risk triage, predating mandatory links.
    from compliance.models import CampaignStatus, ComplianceFinding

    type(assessment).objects.filter(pk=assessment.pk).update(
        state=AssessmentState.APPROVED,
        approved_by=reviewer,
        approved_at=timezone.now(),
    )
    type(campaign).objects.filter(pk=campaign.pk).update(status=CampaignStatus.COMPLETED)
    assessment.refresh_from_db()
    finding = ComplianceFinding.objects.create(
        assessment=assessment,
        program=baseline.program,
        title="Falha no controle",
        description=assessment.justification,
    )
    finding.owner = manager
    finding.severity = "HIGH"
    finding.remediation_due_date = timezone.localdate() + timedelta(days=20)
    finding.save()
    return finding, manager, reviewer
