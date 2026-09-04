"""Fábricas de apoio para criar OETICs sempre vinculados a uma revisão de plano.

Todo objetivo de teste nasce dentro de um ciclo/plano consolidado com revisão
aprovada, espelhando a regra real da plataforma: não existem objetivos fora
de plano.
"""

from __future__ import annotations

from datetime import timedelta

from django.contrib.auth import get_user_model
from django.utils import timezone

from core.models import Role, RoleAssignment
from governance.models import (
    GovernanceBody,
    ICTPlan,
    ICTPlanKind,
    ICTPlanRevision,
    ICTPlanRevisionState,
    ICTStrategicObjective,
    ICTStrategicObjectiveVersion,
    ObjectiveStatus,
    PlanningCycle,
    PlanningFoundationRevision,
    PlanningMode,
    PlanningScope,
    PlanningTemplate,
    PlanningVisibility,
)

_counter = 0


def _unique(prefix: str) -> str:
    global _counter
    _counter += 1
    return f"{prefix}-{_counter}"


def planned_objective(
    *,
    code: str,
    owner,
    unit=None,
    title: str | None = None,
    description: str = "Definição de objetivo vinculada a plano.",
    target_description: str = "Resultado esperado do objetivo.",
    start_date=None,
    target_date=None,
    status: str = ObjectiveStatus.ACTIVE,
    progress_percent: int = 0,
    visibility: str = PlanningVisibility.INTERNAL,
    processes=(),
    services=(),
) -> ICTStrategicObjective:
    """Cria identidade e definição de OETIC em uma revisão aprovada de plano.

    Quando ``unit`` é informada, o ciclo usa abrangência por unidades
    selecionadas cobrindo essa unidade; sem unidade, o ciclo é institucional.
    """
    today = timezone.localdate()
    start_date = start_date or today
    target_date = target_date or today + timedelta(days=365)
    rev_start = min(today, start_date) - timedelta(days=90)
    rev_end = max(today, target_date) + timedelta(days=90)
    next_review = min(rev_start + timedelta(days=170), rev_end)
    chair = get_user_model().objects.create_user(
        username=_unique("presidente-obj"),
        password="correct-horse-battery-staple",
    )
    RoleAssignment.objects.create(user=chair, role=Role.GOVERNANCE_MANAGER)
    body = GovernanceBody.objects.create(
        code=_unique("CORPO-OBJ"),
        name="Colegiado de planejamento do teste",
        mandate="Deliberar o planejamento nos testes.",
        chair=chair,
    )
    cycle = PlanningCycle.objects.create(
        code=_unique("CICLO-OBJ"),
        title="Ciclo de planejamento do teste",
        mode=PlanningMode.CONSOLIDATED,
        scope=PlanningScope.SELECTED_UNITS if unit else PlanningScope.INSTITUTIONAL,
        template=PlanningTemplate.objects.get(code="SISP"),
        owner=owner,
        preparation_body=body,
        inventory_body=body,
        final_body=body,
        created_by=owner,
    )
    if unit:
        cycle.covered_units.add(unit)
    plan = ICTPlan.objects.create(
        cycle=cycle,
        kind=ICTPlanKind.CONSOLIDATED,
        code=_unique("PLANO-OBJ"),
        title="Plano consolidado do teste",
    )
    foundation = PlanningFoundationRevision.objects.create(
        cycle=cycle,
        revision=1,
        methodology="Metodologia sintética para testes.",
        organizational_strategies="Estratégias institucionais de teste.",
        work_plan="Executar o ciclo nos testes.",
        work_start=today - timedelta(days=30),
        work_end=today + timedelta(days=30),
        previous_plan_results="Resultados do ciclo anterior registrados.",
        ict_organization="Unidade central de TIC.",
        execution_capacity="Capacidade dimensionada para os testes.",
        created_by=owner,
    )
    revision = ICTPlanRevision.objects.create(
        plan=plan,
        foundation=foundation,
        revision=1,
        start_date=rev_start,
        end_date=rev_end,
        next_review=next_review,
        presentation="Planejamento consolidado para testes.",
        introduction="O plano organiza objetivos, ações e recursos.",
        created_by=owner,
    )
    objective = ICTStrategicObjective.objects.create(
        code=code,
        unit=unit,
        status=status,
        progress_percent=progress_percent,
    )
    version = ICTStrategicObjectiveVersion.objects.create(
        objective=objective,
        plan_revision=revision,
        title=title or f"Objetivo {code}",
        description=description,
        target_description=target_description,
        start_date=start_date,
        target_date=target_date,
        owner=owner,
        visibility=visibility,
    )
    if processes:
        version.processes.set(processes)
    if services:
        version.services.set(services)
    ICTPlan.objects.filter(pk=plan.pk).update(current_revision=revision)
    ICTPlanRevision.objects.filter(pk=revision.pk).update(
        state=ICTPlanRevisionState.APPROVED,
        approved_by=owner,
        approved_at=timezone.now(),
    )
    version.refresh_from_db()
    # Na aprovação real, o serviço salva a revisão e o sinal de domínio dispara a
    # sincronização de responsabilidades; o atalho de teste precisa replicar isso.
    from work.reconciliation import reconcile_responsibilities

    reconcile_responsibilities({owner.pk})
    return objective
