"""Programas, rotinas, execução de fluxos e melhoria de processos conectados."""

from datetime import timedelta
from decimal import Decimal

from django.db.models import Q

from core.models import AccessRole, Capability, RoleAssignment
from governance import models as m
from governance.services import bpm
from work import ppm_services, routines
from work.execution import link_execution
from work.flows import start_run
from work.models import Project
from work.services import transition_task


def seed_execution_examples(context):
    marta = context.users["marta.projetos"]
    bruno = context.users["bruno.governanca"]
    diego = context.users["diego.arquiteto"]
    tic = context.units["TIC"]
    coordination = AccessRole.objects.create(code="DEMO-PPM", name="Coordenação de programas da TIC")
    coordination.capabilities.set(
        Capability.objects.filter(
            Q(code__startswith="portfolio.programs.") | Q(code__startswith="portfolio.management_portfolios.")
        )
    )
    RoleAssignment.objects.create(user=marta, role=coordination, unit=tic)
    RoleAssignment.objects.create(user=bruno, role=coordination)
    review = AccessRole.objects.create(code="DEMO-PROCESSOS", name="Revisão de processos da TIC")
    review.capabilities.set(Capability.objects.filter(code__startswith="portfolio.processes."))
    RoleAssignment.objects.create(user=bruno, role=review, unit=tic)
    common = {
        "unit": tic,
        "manager": marta,
        "planned_start": context.today - timedelta(days=90),
        "planned_end": context.today + timedelta(days=180),
    }
    portfolio = ppm_services.save_group(
        actor=bruno,
        kind="portfolio",
        planning_plan=context.planning_plan,
        values={
            **common,
            "unit": None,
            "manager": bruno,
            "code": "DEMO-PORTFOLIO",
            "title": "Portfólio de transformação dos serviços públicos",
            "description": "Carteira fictícia de investimentos, produtos e entregas digitais.",
            "objective": "Ampliar a confiabilidade do atendimento e a rastreabilidade da gestão.",
        },
    )
    program = ppm_services.save_group(
        actor=marta,
        kind="program",
        values={
            **common,
            "code": "DEMO-PROGRAMA",
            "title": "Programa de atendimento digital e governança",
            "description": "Coordena a modernização, a capacitação e o desenvolvimento do GovTIC.",
            "objective": "Entregar atendimento simples e gestão pública com evidências.",
        },
    )
    ppm_services.associate(actor=bruno, parent=portfolio, child=program)
    for project in Project.objects.filter(code__in=["DEMO-PRJ-01", "DEMO-PRJ-02", "GOVTIC-DEV"]):
        ppm_services.associate(actor=marta, parent=program, child=project)
    for group, actor in ((program, marta), (portfolio, bruno)):
        ppm_services.transition_group(actor=actor, group=group, target_status="ACTIVE")
        ppm_services.publish_report(
            actor=actor,
            subject=group,
            health="ATTENTION",
            comment="Entregas em execução; a conectividade exige atenção e a capacitação está preparada.",
            next_steps="Concluir a revisão de acessos, deliberar a contratação substitutiva e acompanhar o SLA.",
        )
    routine = routines.save_routine(
        marta,
        {
            "title": "Conferir semanalmente a disponibilidade do atendimento digital",
            "description": "Consultar o painel, validar o acesso por teclado e registrar desvios para a TIC.",
            "unit": tic,
            "owner": marta,
            "assignee": context.users["rafael.execucao"],
            "estimated_hours": Decimal("1.00"),
            "time_zone": "America/Sao_Paulo",
            "services": [context.services["cidadao"]],
            "processes": [context.processes["monitoring"]],
        },
        schedule_values={
            "effective_from": context.today - timedelta(days=7),
            "start_date": context.today - timedelta(days=7),
            "end_date": context.today + timedelta(days=180),
            "frequency": "WEEKLY",
            "weekdays": [context.today.weekday()],
            "due_after_days": 2,
        },
    )
    action = m.PlanningAction.objects.get(code="DEMO-ACAO-01", plan_revision__state="APPROVED")
    link_execution(actor=bruno, action=action, target=routine, kind="routines")
    routine = routines.change_state(marta, routine, "activate")
    routines.generate(routine.pk)
    previous = routine.occurrences.order_by("nominal_date").first()
    transition_task(
        actor=context.users["rafael.execucao"],
        task=previous.task,
        action="done",
        justification="Conferência fictícia concluída: painel acessível e atendimento disponível.",
    )
    start_run(
        actor=context.users["elena.contratos"],
        flow_type_code="contract-renewal",
        subject=context.contracts["renewing"],
        today=context.today,
    )
    cycle = bpm.start(
        diego,
        context.processes["monitoring"],
        title="Reduzir o tempo de escalonamento dos alertas do atendimento",
        problem="Alertas chegam ao suporte sem classificação e precisam ser reencaminhados.",
        expected_outcome="Alertas críticos classificados e enviados ao responsável em até quinze minutos.",
        due_date=context.today + timedelta(days=30),
    )
    cycle.refresh_from_db()
    cycle = bpm.update_analysis(
        diego,
        cycle,
        version=cycle.version,
        values={
            "analysis": "A oficina fictícia identificou duplicação da triagem e contatos desatualizados.",
            "baseline_evidence": "Amostra fictícia de vinte alertas: tempo médio de quarenta minutos.",
        },
    )
    revision = cycle.revisions.get(purpose="AS_IS")
    revision = bpm.model_decision(diego, revision, "submit", "", revision.version)
    bpm.model_decision(
        bruno,
        revision,
        "approve",
        "Modelo atual conferido com os participantes do processo.",
        revision.version,
    )
