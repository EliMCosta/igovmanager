"""Projetos, tarefas, Scrum, fluxos e filas da organização fictícia."""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

from core.models import AccessRole, AssignmentSource, Capability, Role, RoleAssignment
from governance.models import PlanningAction, Product
from governance.services.planning_solutions import execution_scope_snapshot
from tests.support.testbed_data._shared import SEED_OPERATOR_USERNAME, SyntheticContext, _text_upload
from work.flow_models import FlowTemplate, FlowTemplateStep
from work.flows import save_template
from work.models import PlanningActionProjectLink
from work.project_services import create_baseline, save_dependency, save_resource
from work.scheduling import SchedulePreviewRequired
from work.scrum_services import save_scrum, scrum_action
from work.services import (
    add_attachment,
    add_checklist_item,
    add_comment,
    add_project_member,
    configure_pool_policy,
    create_project,
    create_task,
    follow_task,
    toggle_checklist_item,
    transition_project,
    transition_task,
    update_task,
)


def _save_reviewed_dependency(**kwargs):
    try:
        return save_dependency(**kwargs)
    except SchedulePreviewRequired as exc:
        return save_dependency(**kwargs, preview_token=exc.preview["token"])


def _seed_work(context: SyntheticContext) -> None:
    admin = context.users[SEED_OPERATOR_USERNAME]
    bruno = context.users["bruno.governanca"]
    diego = context.users["diego.arquiteto"]
    katia = context.users["katia.tic"]
    work_role, _ = AccessRole.objects.update_or_create(
        code="TESTBED_WORK_MANAGER",
        defaults={
            "name": "Gestor de execução da demonstração",
            "description": "Permitir a operação dos projetos e tarefas fictícios atribuídos à equipe.",
            "active": True,
            "protected": False,
        },
    )
    work_role.capabilities.set(
        Capability.objects.filter(code__startswith="portfolio.projects.")
        | Capability.objects.filter(code__startswith="management.tasks.")
    )
    for user in (bruno, diego, katia):
        RoleAssignment.objects.update_or_create(
            user=user,
            role=work_role,
            unit=context.units["TIC"],
            defaults={"source": AssignmentSource.LOCAL},
        )
    action = PlanningAction.objects.get(code="DEMO-ACAO-01")
    project = create_project(
        actor=admin,
        code="DEMO-PRJ-01",
        products=[context.product],
        title="Modernização do Atendimento Digital",
        description="Executar a ação DEMO-ACAO-01: redundância, recuperação e validação do portal.",
        manager=bruno,
        unit=context.units["TIC"],
        priority="HIGH",
        planned_start=action.planned_start,
        planned_end=action.planned_end,
        institutional_objective=context.institutional_objective_version.objective,
    )
    PlanningActionProjectLink.objects.create(
        action=action,
        project=project,
        created_by=admin,
        scope_snapshot=execution_scope_snapshot(action, project),
    )
    for user in (diego, katia):
        add_project_member(actor=admin, project=project, user=user, unit=context.units["TIC"])
    project = transition_project(actor=admin, project=project, target_status="ACTIVE")
    project_delivery = update_task(
        actor=admin,
        task=project.tasks.get(structure_type="PACKAGE", parent__isnull=True),
        title="Ambiente redundante do portal",
        acceptance_criteria="Infraestrutura aceita, recuperação validada e transição concluída.",
    )
    infrastructure = create_task(
        actor=admin,
        project=project,
        assignee=bruno,
        structure_type="PACKAGE",
        parent=project_delivery,
        title="Implantação da infraestrutura redundante",
        position=1,
        description="Inventário, conectividade e replicação do ambiente do portal.",
        acceptance_criteria="Segundo nó disponível, replicação validada e inventário atualizado.",
    )
    validation = create_task(
        actor=admin,
        project=project,
        assignee=katia,
        structure_type="PACKAGE",
        parent=project_delivery,
        title="Testes de aceite e transição operacional",
        position=2,
        description="Exercício de recuperação, aceite da área usuária e transferência ao suporte.",
        acceptance_criteria="RTO e RPO do DEMO-PCN-01 demonstrados e operação orientada sobre reversão.",
    )
    recovery = create_task(
        actor=admin,
        project=project,
        assignee=diego,
        parent=project_delivery,
        structure_type="PACKAGE",
        title="Validação da recuperação",
        position=1,
        description="Preparar a janela e demonstrar a recuperação do serviço.",
        acceptance_criteria="Ata do exercício com tempos medidos e validação da área usuária.",
    )
    tasks = []
    scenarios = (
        (
            "Validar o inventário de dependências do portal",
            diego,
            0,
            "done",
            "Inventário conferido com a topologia do catálogo.",
        ),
        (
            "Configurar a replicação do cluster",
            diego,
            14,
            "start",
            "Configuração em homologação; validação de comutação pendente.",
        ),
        (
            "Habilitar a conectividade do segundo nó",
            katia,
            -3,
            "block",
            "Aguardando autorização de firewall do fornecedor de nuvem.",
        ),
        (
            "Validar a janela de recuperação com as áreas usuárias",
            katia,
            7,
            "wait",
            "Aguardando confirmação da janela pelas áreas usuárias.",
        ),
        (
            "Repetir o exercício de recuperação do portal",
            diego,
            30,
            "",
            "Repetir o exercício após corrigir o escalonamento ao fornecedor; cumprir RTO e RPO do DEMO-PCN-01.",
        ),
        (
            "Adquirir equipamentos dedicados ao portal",
            bruno,
            20,
            "cancel",
            "Aquisição substituída pelo uso da infraestrutura de nuvem já contratada.",
        ),
    )
    for position, (title, assignee, offset, transition, note) in enumerate(scenarios, start=1):
        task = create_task(
            actor=admin,
            project=project,
            title=title,
            description=note,
            parent=recovery if position in {4, 5} else infrastructure,
            position=position,
            acceptance_criteria="Validação técnica registrada no checklist e evidência anexada à tarefa.",
            assignee=assignee,
            start_date=context.today - timedelta(days=14),
            due_date=context.today + timedelta(days=offset),
            priority="HIGH" if offset < 0 else "NORMAL",
        )
        tasks.append(task)
        follow_task(actor=bruno, task=task)
        item = add_checklist_item(actor=assignee, task=task, title="Registrar a validação técnica")
        if transition == "done":
            toggle_checklist_item(actor=assignee, item=item)
            comment = add_comment(actor=assignee, task=task, body=note)
            add_attachment(
                actor=assignee,
                task=task,
                comment=comment,
                upload=_text_upload(
                    "inventario-dependencias.txt",
                    "Portal de Atendimento → Protocolo → Barramento → Cluster de Aplicações.\nConferir as relações na topologia do catálogo. Documento fictício.\n",
                ),
            )
        if transition in {"done", "wait", "block"}:
            task = transition_task(actor=assignee, task=task, action="start")
        if transition:
            task = transition_task(actor=assignee, task=task, action=transition, justification=note)
        if transition != "done":
            add_comment(actor=assignee, task=task, body=note)
    create_task(
        actor=admin,
        project=project,
        parent=validation,
        position=2,
        acceptance_criteria="Procedimento revisado por arquiteto e vinculado à mudança CHG-DEMO-001.",
        title="Revisar o procedimento de reversão do cluster",
        description="Revisão da arquitetura antes da janela da mudança CHG-DEMO-001.",
        required_role=AccessRole.objects.get(pk="SERVICE_ARCHITECT"),
        start_date=context.today,
        due_date=context.today + timedelta(days=5),
    )
    handover = create_task(
        actor=admin,
        project=project,
        assignee=bruno,
        parent=project_delivery,
        title="Preparar a transição assistida",
        position=4,
        acceptance_criteria="Equipe de suporte preparada para receber o ambiente.",
    )
    handover_task = create_task(
        actor=admin,
        project=project,
        assignee=bruno,
        parent=handover,
        title="Revisar as orientações com o suporte",
        position=1,
        start_date=context.today,
        due_date=context.today + timedelta(days=10),
        acceptance_criteria="Orientações revisadas e dúvidas registradas.",
    )
    add_checklist_item(actor=bruno, task=handover_task, title="Confirmar acesso ao procedimento operacional")
    portal_acceptance = create_task(
        actor=admin,
        project=project,
        assignee=bruno,
        parent=validation,
        title="Aceite da redundância do portal",
        structure_type="MILESTONE",
        position=3,
        start_date=context.today + timedelta(days=35),
        due_date=context.today + timedelta(days=35),
        description="Decisão de entrada em operação após o exercício de recuperação.",
        acceptance_criteria="Áreas usuárias e TIC aprovam ata com resultados de RTO e RPO.",
    )
    _save_reviewed_dependency(actor=admin, predecessor=tasks[1], successor=tasks[4], lag=1)
    _save_reviewed_dependency(actor=admin, predecessor=tasks[2], successor=tasks[4])
    _save_reviewed_dependency(actor=admin, predecessor=tasks[4], successor=portal_acceptance)
    _seed_project_records(
        context,
        project,
        delivery=infrastructure,
        estimated="80000.00",
        actual="32000.00",
        scope="Implantar segundo nó, replicação e conectividade e validar a recuperação do portal.",
        risk_title="Atraso na autorização de conectividade pelo fornecedor",
        risk_response="Escalonar a autorização pela fiscalização contratual e testar a rota antes do aceite.",
    )
    training = create_project(
        actor=admin,
        code="DEMO-PRJ-02",
        kanban_enabled=True,
        products=[context.product],
        title="Capacitação e Transição do Atendimento Digital",
        description="Preparar a capacitação prevista em DEMO-PESSOAL-01 para operar o ambiente redundante.",
        manager=bruno,
        unit=context.units["TIC"],
        planned_start=context.today + timedelta(days=15),
        planned_end=context.today + timedelta(days=60),
        institutional_objective=context.institutional_objective_version.objective,
    )

    PlanningActionProjectLink.objects.create(
        action=action,
        project=training,
        created_by=admin,
        scope_snapshot=execution_scope_snapshot(action, training),
    )
    training_delivery = update_task(
        actor=admin,
        task=training.tasks.get(structure_type="PACKAGE", parent__isnull=True),
        title="Equipe capacitada em recuperação de serviços",
        acceptance_criteria="Oficina concluída e autonomia dos operadores avaliada.",
    )
    preparation = create_task(
        actor=admin,
        project=training,
        assignee=bruno,
        structure_type="PACKAGE",
        position=1,
        parent=training_delivery,
        title="Preparação da capacitação",
        description="Organizar instrutor, laboratório, materiais e participantes.",
        acceptance_criteria="Laboratório testado e materiais aprovados pela operação.",
    )
    execution = create_task(
        actor=admin,
        project=training,
        assignee=bruno,
        structure_type="PACKAGE",
        position=2,
        parent=training_delivery,
        title="Execução e avaliação da capacitação",
        description="Realizar oficina prática e avaliar a autonomia dos operadores.",
        acceptance_criteria="Participantes executam o procedimento de recuperação e registram a avaliação.",
    )
    organization = create_task(
        actor=admin,
        project=training,
        parent=preparation,
        position=1,
        acceptance_criteria="Instrutor confirmado, participantes convidados e laboratório reservado.",
        assignee=bruno,
        title="Organizar a capacitação em recuperação de serviços",
        description="Definir instrutor, participantes e laboratório para a ação DEMO-PESSOAL-01.",
        start_date=training.planned_start,
        due_date=training.planned_start + timedelta(days=7),
    )

    material = create_task(
        actor=admin,
        project=training,
        assignee=bruno,
        parent=preparation,
        position=2,
        title="Preparar o laboratório e o procedimento de recuperação",
        description="Reproduzir o ambiente redundante em laboratório e revisar os procedimentos do exercício.",
        acceptance_criteria="Procedimento executado integralmente no laboratório sem acesso à produção.",
        start_date=training.planned_start,
        due_date=training.planned_start + timedelta(days=12),
    )
    ready = create_task(
        actor=admin,
        project=training,
        assignee=bruno,
        parent=preparation,
        position=3,
        title="Prontidão da capacitação aprovada",
        structure_type="MILESTONE",
        start_date=training.planned_start + timedelta(days=15),
        due_date=training.planned_start + timedelta(days=15),
        description="Verificar infraestrutura, conteúdo e disponibilidade dos participantes.",
        acceptance_criteria="Gestor aprova materiais, laboratório e lista de participantes.",
    )
    workshop = create_task(
        actor=admin,
        project=training,
        assignee=bruno,
        parent=execution,
        position=1,
        title="Realizar a oficina de recuperação de serviços",
        description="Simular falha do nó principal, comutação e restauração no laboratório.",
        acceptance_criteria="Presença registrada e exercício prático concluído por cada participante.",
        start_date=training.planned_start + timedelta(days=18),
        due_date=training.planned_start + timedelta(days=22),
    )
    evaluation = create_task(
        actor=admin,
        project=training,
        assignee=bruno,
        parent=execution,
        position=2,
        title="Consolidar as avaliações dos operadores",
        description="Consolidar resultados dos exercícios e identificar necessidades adicionais de capacitação.",
        acceptance_criteria="Ao menos 80% dos participantes recuperam o serviço sem assistência.",
        start_date=training.planned_start + timedelta(days=25),
        due_date=training.planned_start + timedelta(days=30),
    )
    finished = create_task(
        actor=admin,
        project=training,
        assignee=bruno,
        parent=execution,
        position=3,
        title="Equipe habilitada para recuperação",
        structure_type="MILESTONE",
        description="Capacitação aceita pelo gestor e pela operação.",
        acceptance_criteria="Relatório de avaliação aprovado e materiais entregues ao suporte.",
        start_date=training.planned_end,
        due_date=training.planned_end,
    )
    _save_reviewed_dependency(actor=admin, predecessor=organization, successor=material, dependency_type="SS")
    for predecessor, successor in (
        (organization, ready),
        (material, ready),
        (ready, workshop),
        (workshop, evaluation),
        (evaluation, finished),
    ):
        _save_reviewed_dependency(actor=admin, predecessor=predecessor, successor=successor)
    _seed_project_records(
        context,
        training,
        delivery=preparation,
        estimated="12000.00",
        actual="0.00",
        scope="Preparar o laboratório, capacitar operadores e avaliar a recuperação em oficina prática.",
        risk_title="Indisponibilidade dos operadores durante a oficina",
        risk_response="Reservar agendas e dividir os participantes em turmas com cobertura operacional.",
    )

    _seed_scrum_software(context)


def _seed_scrum_software(context: SyntheticContext) -> None:
    admin = context.users[SEED_OPERATOR_USERNAME]
    bruno = context.users["bruno.governanca"]
    diego = context.users["diego.arquiteto"]
    katia = context.users["katia.tic"]
    govtic = Product.objects.create(
        name="GovTIC",
        description="Plataforma integrada de governança, planejamento, gestão e conformidade.",
        purpose="Dar rastreabilidade às decisões e à execução das iniciativas públicas.",
        expected_results="Projetos, contratos, riscos e controles acompanhados em fluxos auditáveis.",
        unit=context.units["TIC"],
        owner=context.users["katia.tic"],
        lifecycle="ACTIVE",
    )
    project = create_project(
        actor=admin,
        code="GOVTIC-DEV",
        title="Desenvolvimento do GovTIC",
        description="Desenvolver o GovTIC incrementalmente: autenticação, fluxos de solicitações, notificações e acompanhamento de serviços.",
        manager=bruno,
        manager_role="SCRUM_MASTER",
        products=[govtic],
        approach="SCRUM",
        scrum_enabled=True,
        unit=context.units["TIC"],
        priority="HIGH",
        planned_start=context.today - timedelta(days=28),
        planned_end=context.today + timedelta(days=90),
        institutional_objective=context.institutional_objective_version.objective,
    )
    PlanningActionProjectLink.objects.create(
        action=PlanningAction.objects.get(code="DEMO-ACAO-01"),
        scope_snapshot=execution_scope_snapshot(PlanningAction.objects.get(code="DEMO-ACAO-01"), project),
        project=project,
        created_by=admin,
    )
    add_project_member(actor=admin, project=project, user=diego, unit=context.units["TIC"])
    add_project_member(actor=admin, project=project, user=katia, unit=context.units["TIC"])
    project = transition_project(actor=admin, project=project, target_status="ACTIVE")
    sprints = []
    for title, goal, start, end in (
        (
            "Sprint 1 — Fundamentos da plataforma",
            "Entregar autenticação e uma base de software testada.",
            -28,
            -15,
        ),
        (
            "Sprint 2 — Solicitações digitais",
            "Permitir o registro e acompanhamento de solicitações.",
            -7,
            6,
        ),
        ("Sprint 3 — Gestão dos serviços", "Disponibilizar indicadores para a equipe gestora.", 7, 20),
        (
            "Sprint 4 — Integração com o protocolo",
            "Integrar solicitações ao protocolo institucional.",
            21,
            34,
        ),
    ):
        sprints.append(
            save_scrum(
                actor=admin,
                project=project,
                kind="sprints",
                values={
                    "title": title,
                    "goal": goal,
                    "start_date": context.today + timedelta(days=start),
                    "end_date": context.today + timedelta(days=end),
                },
            )
        )
    story_points = {
        "Autenticação do cidadão": 5,
        "Solicitações de serviços digitais": 8,
        "Notificações de andamento": 5,
        "Controle de acesso da equipe": 3,
        "Painel dos serviços": 8,
        "Integração com o protocolo": 13,
        "Portal acessível em dispositivos móveis": 5,
        "Busca no catálogo de serviços": 3,
    }
    # Each delivery has implementation and validation work, using the same lifecycle as the UI.
    stories = (
        (
            "Autenticação do cidadão",
            "Cidadãos entram e saem com segurança; sessões expiradas exigem nova autenticação.",
            "Implementar autenticação e sessões",
            "Testar entrada, saída e expiração de sessão",
            0,
            ("done", "done"),
        ),
        (
            "Solicitações de serviços digitais",
            "Cidadãos enviam solicitações válidas e recebem números para acompanhamento.",
            "Implementar o formulário e a API de solicitações",
            "Validar o fluxo de solicitação",
            1,
            ("start", "wait"),
        ),
        (
            "Notificações de andamento",
            "Mudanças de situação notificam os cidadãos sem mensagens duplicadas.",
            "Integrar o envio de notificações",
            "Testar novas tentativas e eliminação de duplicações",
            1,
            ("block", ""),
        ),
        (
            "Controle de acesso da equipe",
            "Atendentes acessam apenas as solicitações autorizadas por seus perfis.",
            "Implementar permissões por perfil",
            "Validar o isolamento entre perfis",
            1,
            ("done", "done"),
        ),
        (
            "Painel dos serviços",
            "Gestores consultam volume e tempo de resposta por serviço.",
            "Implementar os indicadores de serviço",
            "Validar filtros e totais do painel",
            2,
            ("", ""),
        ),
        (
            "Integração com o protocolo",
            "Solicitações geram números de protocolo e permitem consultar sua situação.",
            "Implementar o cliente da API de protocolo",
            "Testar o contrato da integração",
            3,
            ("", ""),
        ),
        (
            "Portal acessível em dispositivos móveis",
            "Fluxos principais funcionam por teclado e em telas de 390 pixels.",
            "Adaptar os formulários para dispositivos móveis",
            "Criar um aplicativo nativo separado",
            None,
            ("", "cancel"),
        ),
        (
            "Busca no catálogo de serviços",
            "Cidadãos encontram serviços por nome e categoria, com orientação quando não há resultados.",
            "Implementar busca e filtros de serviços",
            "Validar relevância e ausência de resultados",
            None,
            ("", ""),
        ),
    )
    deliveries = []
    future_tasks = []
    for title, criteria, implementation, validation, sprint_index, actions in stories:
        item = save_scrum(
            actor=admin,
            project=project,
            kind="backlog",
            values={
                "title": title,
                "description": f"Incremento do GovTIC: {title.lower()}.",
                "acceptance_criteria": criteria,
                # Estimates feed Sprint commitment, burndown and velocity.
                "story_points": story_points[title],
            },
        )
        deliveries.append(item)
        start = (
            sprints[sprint_index].start_date
            if sprint_index is not None
            else context.today + timedelta(days=35)
        )
        end = (
            sprints[sprint_index].end_date if sprint_index is not None else context.today + timedelta(days=48)
        )
        for index, (task_title, action) in enumerate(zip((implementation, validation), actions, strict=True)):
            assignee = diego if index == 0 else katia
            task = create_task(
                actor=admin,
                project=project,
                parent=item.delivery,
                position=index,
                title=task_title,
                description=criteria,
                acceptance_criteria=criteria,
                assignee=assignee,
                start_date=start,
                due_date=end,
                priority="HIGH" if sprint_index == 1 else "NORMAL",
            )
            checklist = add_checklist_item(
                actor=assignee, task=task, title="Registrar a validação dos critérios de aceite"
            )
            if action == "done":
                toggle_checklist_item(actor=assignee, item=checklist)
            if action in {"done", "wait"}:
                task = transition_task(actor=assignee, task=task, action="start")
            if action:
                note = {
                    "done": "Implementação revisada e critérios de aceite validados em homologação.",
                    "start": "Desenvolvimento em andamento com revisão de código pela equipe.",
                    "wait": "Aguardando validação do formulário pela área de atendimento.",
                    "block": "Aguardando credenciais do serviço de mensageria em homologação.",
                    "cancel": "Aplicativo nativo substituído pelo portal responsivo sem instalação adicional.",
                }[action]
                task = transition_task(actor=assignee, task=task, action=action, justification=note)
                add_comment(actor=assignee, task=task, body=note)
            if sprint_index in {2, 3}:
                future_tasks.append(task)
        if sprint_index is not None:
            scrum_action(
                actor=admin,
                project=project,
                operation="allocate",
                item=item.pk,
                sprint=sprints[sprint_index].pk,
            )
        if actions == ("done", "done"):
            scrum_action(actor=admin, project=project, operation="complete", item=item.pk)
    # Sprint 1 is history: run it as of its last day.
    with patch("work.scrum_services.timezone.localdate", return_value=sprints[0].end_date):
        scrum_action(actor=admin, project=project, operation="start", sprint=sprints[0].pk)
        scrum_action(actor=admin, project=project, operation="close", sprint=sprints[0].pk)
    scrum_action(actor=admin, project=project, operation="start", sprint=sprints[1].pk)
    milestone = create_task(
        actor=admin,
        project=project,
        assignee=bruno,
        structure_type="MILESTONE",
        parent=deliveries[-1].delivery,
        title="Aceite da versão integrada do GovTIC",
        start_date=context.today + timedelta(days=40),
        due_date=context.today + timedelta(days=40),
        description="Revisão do incremento com o responsável pelo produto.",
        acceptance_criteria="Solicitações, permissões, painel e protocolo demonstrados e aceitos em homologação.",
    )
    _save_reviewed_dependency(
        actor=admin,
        predecessor=future_tasks[0],
        successor=future_tasks[1],
        dependency_type="SS",
    )
    _save_reviewed_dependency(
        actor=admin,
        predecessor=future_tasks[2],
        successor=future_tasks[3],
        dependency_type="SS",
    )
    _save_reviewed_dependency(actor=admin, predecessor=future_tasks[3], successor=milestone)
    _seed_project_records(
        context,
        project,
        delivery=deliveries[1].delivery,
        estimated="60000.00",
        actual="18000.00",
        scope="Desenvolver e validar incrementos do GovTIC priorizados no backlog, com sprints de duas semanas.",
        risk_title="API de protocolo indisponível na homologação",
        risk_response="Validar o contrato da API na Sprint 3 e reservar apoio da equipe de integração antes da Sprint 4.",
    )


def _seed_project_records(context, project, *, delivery, estimated, actual, scope, risk_title, risk_response):
    admin = context.users[SEED_OPERATOR_USERNAME]
    save_resource(
        actor=admin,
        project=project,
        kind="charter",
        values={
            "justification": project.description,
            "scope": scope,
            "sponsor": "Diretoria de Tecnologia da Informação e Comunicação",
            "success_criteria": delivery.acceptance_criteria,
        },
    )
    for name, role, expectations in (
        ("Coordenação de TIC", "Patrocinador", "Entregas aceitas dentro do prazo e orçamento aprovados."),
        (
            "Equipe de operação",
            "Responsável pelo suporte",
            "Procedimentos testados e conhecimento transferido.",
        ),
        (
            "Áreas usuárias do portal",
            "Validador do serviço",
            "Continuidade do atendimento durante a transição.",
        ),
    ):
        save_resource(
            actor=admin,
            project=project,
            kind="stakeholders",
            values={
                "name": name,
                "role": role,
                "expectations": expectations,
            },
        )
    cost = save_resource(
        actor=admin,
        project=project,
        kind="costs",
        values={
            "delivery": delivery,
            "description": delivery.title,
            "estimated": Decimal(estimated),
            "actual": Decimal(actual),
        },
    )
    save_resource(
        actor=admin,
        project=project,
        kind="risks",
        values={
            "title": risk_title,
            "assessment": "Probabilidade média e impacto alto: pode atrasar o aceite das entregas.",
            "response": risk_response,
        },
    )
    save_resource(
        actor=admin,
        project=project,
        kind="changes",
        values={
            "title": "Reserva adicional de apoio especializado",
            "justification": "Solicitar apoio técnico para validar as entregas.",
            "scope_impact": "Apoio especializado durante a validação, preservando as entregas planejadas.",
            "schedule_impact": "Sem alteração de datas; decisão necessária antes do exercício.",
            "cost_impact": "Acréscimo proposto de R$ 2.000,00, sujeito à aprovação do gestor.",
            "cost": cost,
            "proposed_estimated": Decimal(estimated) + Decimal("2000.00"),
        },
    )
    create_baseline(
        actor=admin,
        project=project,
        title="Cronograma de referência da demonstração",
        justification="Registrar EAP, marcos e dependências para comparar com a execução do projeto.",
    )


# Default templates let contract managers start renewal and procurement flows from the record.
FLOW_TEMPLATES = {
    "contract-renewal": (
        "Renovação contratual padrão",
        (
            ("ASSESS", "Avaliar a necessidade de renovação e o desempenho do fornecedor", 5),
            ("PRICES", "Coletar pesquisa de preços", 10),
            ("LEGAL", "Obter parecer jurídico", 5),
            ("SIGN", "Assinar o termo aditivo", 3),
        ),
    ),
    "procurement": (
        "Contratação padrão",
        (
            ("STUDY", "Preparar o estudo técnico preliminar", 10),
            ("TERMS", "Aprovar o termo de referência", 5),
            ("NOTICE", "Publicar o edital e receber propostas", 15),
            ("AWARD", "Adjudicar e assinar o contrato", 10),
        ),
    ),
}


def _seed_flows_and_pools(context: SyntheticContext) -> None:
    admin = context.users[SEED_OPERATOR_USERNAME]
    contract_manager = AccessRole.objects.get(code=Role.CONTRACT_MANAGER)
    for flow_type, (name, steps) in FLOW_TEMPLATES.items():
        template = FlowTemplate(
            flow_type=flow_type,
            name=name,
            description="Modelo fictício de demonstração; cada etapa é assumida por um gestor de contratos.",
            safety_margin_days=5,
            is_default=True,
            active=True,
        )
        rows = [
            {
                "instance": FlowTemplateStep(
                    position=position,
                    code=code,
                    title=title,
                    required_role=contract_manager,
                    duration_days=days,
                ),
                "predecessors": steps[position - 2][0] if position > 1 else "",
            }
            for position, (code, title, days) in enumerate(steps, start=1)
        ]
        save_template(template, rows)
    # Unassigned work with a functional requirement can be claimed from the task pools.
    # Policies match the task unit exactly (work.permissions.task_pool_policy).
    for unit_code in ("TIC", "ADM"):
        for role in (Role.SERVICE_ARCHITECT, Role.CONTRACT_MANAGER):
            configure_pool_policy(
                actor=admin,
                unit=context.units[unit_code],
                required_role=AccessRole.objects.get(code=role),
                self_claim_enabled=True,
            )
