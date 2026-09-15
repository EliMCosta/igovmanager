from datetime import timedelta

from django.utils import timezone

from compliance.models import ComplianceProgram
from governance import models as m
from governance.services.planning import decide_plan_revision, submit_plan_revision
from tests.support import compliance as compliance_cases
from tests.support import planning_workspace as planning_cases
from tests.support.compliance import configured_baseline as configured_baseline
from tests.support.planning import _decision as _decision
from tests.support.procedure_helpers import prepare_procedures as prepare_procedures

catalog_factory = compliance_cases.catalog_factory


planning_case = planning_cases.planning_case


def commitment_case(planning_case, catalog_factory):
    manager, approver, _, _, _, revision, action = planning_case
    release, control, _ = catalog_factory()
    program = ComplianceProgram.objects.create(code="PDCA", name="Programa do ciclo")
    baseline, item = configured_baseline(program, release, control, manager)
    commitment = m.PlanningManagementCommitment.objects.create(
        plan_revision=revision,
        action=action,
        baseline=baseline,
        scope="Serviços de TI",
        expected_result="Controles eficazes",
        verification_method="Avaliações trimestrais com evidências",
        resources="Equipe existente, sem custo adicional",
    )
    return manager, approver, revision, action, baseline, item, commitment


def approve(revision, manager, approver):
    submit_plan_revision(revision, manager, approver)
    revision.refresh_from_db()
    decide_plan_revision(revision, approver, **_decision("PDCA-APROVACAO"))
    revision.refresh_from_db()
    decide_plan_revision(revision, approver, **_decision("PDCA-APROVACAO-FINAL"))
    revision.refresh_from_db()


def _executive_metrics(response):
    return {item["label"]: item for item in response.context["planning_overview"]}


def _dashboard_authorization(action, manager, *, decision="PENDING", days=5):
    authorization = m.PlanningExecutionAuthorization.objects.create(
        action=action,
        justification="Acompanhar execução",
        scope="Escopo do plano",
        regularize_by=timezone.localdate() + timedelta(days=5),
        requested_by=manager,
    )
    m.PlanningExecutionAuthorization.objects.filter(pk=authorization.pk).update(
        decision=decision, regularize_by=timezone.localdate() + timedelta(days=days)
    )
    return authorization
