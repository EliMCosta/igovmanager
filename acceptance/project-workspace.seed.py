def main():
    import os

    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
    import django

    django.setup()
    from django.conf import settings

    if not settings.DATABASES["default"]["NAME"].startswith(("govtic_projects_", "test_govtic_")):
        raise RuntimeError("Use um banco de aceitação isolado para projetos")
    import json
    from datetime import timedelta
    from decimal import Decimal
    from pathlib import Path
    from uuid import uuid4

    from django.contrib.auth import get_user_model
    from django.test import Client
    from django.utils import timezone

    from core.access_control import granular_codes_for_capability
    from core.models import AccessRole, Capability, CapabilityCode, RoleAssignment
    from governance.models import ReferenceValue, ReferenceValueKind, Service
    from tests.planning_helpers import plan_execution
    from work.project_services import save_dependency, save_resource, transition_cycle
    from work.services import create_project, create_task, transition_project, transition_task

    suffix = uuid4().hex[:8]
    actor = get_user_model().objects.create_user(
        username=f"projects.browser.{suffix}", password="local-browser-test-only"
    )
    role = AccessRole.objects.create(code=f"PROJECT_BROWSER_{suffix}", name="Gestor de projetos de aceitação")
    role.capabilities.add(
        *Capability.objects.filter(
            code__in={
                *granular_codes_for_capability(CapabilityCode.PROJECTS_MANAGE),
                *granular_codes_for_capability(CapabilityCode.TASKS_MANAGE),
                *granular_codes_for_capability(CapabilityCode.PRODUCTS_MANAGE),
                *granular_codes_for_capability(CapabilityCode.SERVICES_MANAGE),
            }
        )
    )
    RoleAssignment.objects.create(user=actor, role=role)
    today = timezone.localdate()
    project = create_project(
        actor=actor,
        code=f"BROWSER-{suffix}",
        title="Modernização do atendimento",
        description="Aceitação do módulo de projetos",
        manager=actor,
        planned_start=today - timedelta(days=30),
        planned_end=today + timedelta(days=180),
        approach="TRADITIONAL",
        okr_enabled=True,
    )
    from tests import planning_helpers

    planning_helpers._counter = int(suffix, 16)
    plan_execution(project=project)
    project = transition_project(actor=actor, project=project, target_status="ACTIVE")
    start = today
    while start.weekday() != 0:
        start += timedelta(days=1)
    delivery = project.tasks.get(structure_type="PACKAGE", parent__isnull=True)
    package = create_task(
        actor=actor,
        project=project,
        title="Pacote do portal",
        parent=delivery,
        assignee=actor,
        structure_type="PACKAGE",
        acceptance_criteria="Portal homologado",
    )
    a = create_task(
        actor=actor,
        project=project,
        title="Preparar integração",
        assignee=actor,
        start_date=start,
        due_date=start + timedelta(days=1),
        parent=package,
    )
    b = create_task(
        actor=actor,
        project=project,
        title="Homologar integração",
        assignee=actor,
        start_date=start + timedelta(days=2),
        due_date=start + timedelta(days=3),
        parent=package,
    )
    c = create_task(
        actor=actor,
        project=project,
        title="Revisar documentação",
        assignee=actor,
        start_date=start,
        due_date=start + timedelta(days=1),
    )
    save_dependency(actor=actor, predecessor=a, successor=b)
    milestone = create_task(
        actor=actor,
        project=project,
        title="Publicação do portal",
        assignee=actor,
        structure_type="MILESTONE",
        start_date=start + timedelta(days=14),
        due_date=start + timedelta(days=14),
    )
    unscheduled = create_task(actor=actor, project=project, title="Planejar próxima entrega", assignee=actor)
    for index, (title, action, priority) in enumerate(
        [
            ("Mapear serviços digitais", "done", "NORMAL"),
            ("Validar acessibilidade", "start", "HIGH"),
            ("Aprovar identidade visual", "wait", "NORMAL"),
            ("Obter credenciais de produção", "block", "URGENT"),
            ("Revisar conteúdo institucional", "start", "LOW"),
            ("Preparar ambiente de homologação", "done", "HIGH"),
            ("Capacitar equipe de atendimento", "", "NORMAL"),
            ('Validar <img src=x onerror="window.ganttXss=true"> & integração', "", "LOW"),
        ]
    ):
        task = create_task(
            actor=actor,
            project=project,
            title=title,
            assignee=actor,
            priority=priority,
            start_date=today - timedelta(days=5) + timedelta(days=index),
            due_date=today - timedelta(days=2) + timedelta(days=index),
        )
        if action in {"done", "wait"}:
            task = transition_task(actor=actor, task=task, action="start")
        if action:
            transition_task(
                actor=actor, task=task, action=action, justification="Preparação do cenário de aceitação"
            )
    cycle = save_resource(
        actor=actor,
        project=project,
        kind="ciclos",
        values={
            "title": "Ciclo de melhoria",
            "start_date": today - timedelta(days=7),
            "end_date": today + timedelta(days=30),
        },
    )
    objective = save_resource(
        actor=actor,
        project=project,
        kind="objetivos",
        values={"cycle": cycle, "title": "Melhorar a experiência do cidadão", "owner": actor},
    )
    kr = save_resource(
        actor=actor,
        project=project,
        kind="resultados-chave",
        values={
            "objective": objective,
            "title": "Aumentar a satisfação",
            "owner": actor,
            "unit_of_measure": ReferenceValue.objects.get(
                kind=ReferenceValueKind.INDICATOR_UNIT, code="PERCENT"
            ),
            "initial_value": Decimal(0),
            "target_value": Decimal(100),
            "direction": "INCREASE",
            "due_date": cycle.end_date,
        },
    )
    transition_cycle(actor=actor, cycle=cycle, action="activate")
    owner = get_user_model().objects.create_user(
        username=f"portfolio.browser.{suffix}",
        first_name="Marina",
        last_name="Responsável pelo Portfólio",
    )
    reader_role = AccessRole.objects.create(code=f"PROJECT_READER_{suffix}", name="Consulta de projetos")
    reader_role.capabilities.add(
        *Capability.objects.filter(
            code__in=[
                "portfolio.projects.read",
                "management.tasks.read",
                "portfolio.products.read",
                "portfolio.services.read",
            ]
        )
    )
    RoleAssignment.objects.create(user=owner, role=reader_role)
    product = project.products.get()
    product.owner = owner
    product.name = "Portal integrado de serviços digitais e acompanhamento das solicitações institucionais"
    product.save()
    service = Service.objects.create(
        name=f"Atendimento digital {suffix}",
        description="Serviço para validação das configurações",
        service_type="BUSINESS",
        unit=product.unit,
        owner=owner,
    )
    pending_service = Service.objects.create(
        name=f"Serviço sem responsável {suffix}",
        description="Pendência de configuração",
        service_type="TECHNICAL",
        unit=product.unit,
    )
    owner_client = Client()
    owner_client.force_login(owner)
    client = Client()
    client.force_login(actor)
    Path(os.environ["PROJECT_WORKSPACE_FIXTURE"]).write_text(
        json.dumps(
            {
                "project": str(project.pk),
                "product": str(product.pk),
                "service": str(service.pk),
                "pending_service": str(pending_service.pk),
                "owner_name": owner.get_full_name(),
                "owner_session": owner_client.cookies["sessionid"].value,
                "a": str(a.pk),
                "first": str(a.pk),
                "second": str(b.pk),
                "b": str(b.pk),
                "c": str(c.pk),
                "milestone": str(milestone.pk),
                "unscheduled": str(unscheduled.pk),
                "kr": str(kr.pk),
                "start": start.isoformat(),
                "session": client.cookies["sessionid"].value,
            }
        )
    )
    print("Browser fixture created")


if __name__ == "__main__":
    main()
