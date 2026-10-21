"""Connected acquisition, service management, release and risk examples."""

from datetime import timedelta
from decimal import Decimal
from uuid import NAMESPACE_URL, uuid5

from django.core.files.uploadedfile import SimpleUploadedFile

from governance import models as m
from governance.acquisition_models import (
    AcquisitionCatalog,
    AcquisitionCatalogItem,
    AcquisitionImportProfile,
    AcquisitionItem,
)
from governance.release_models import DeploymentTarget, Release, ReleaseItem, ReleaseStage, StageItem
from governance.service_management_models import CapacityMetric, ServiceAgreement, ServiceBenefit
from governance.services import (
    acquisition_execution,
    acquisitions,
    institutional_risks,
    planning,
    releases,
    service_management,
)
from integrations.release_models import ReleaseExecutor
from tests.support.testbed_data._shared import SEED_OPERATOR_USERNAME


def prepare_acquisition(context):
    actor = context.users[SEED_OPERATOR_USERNAME]
    catalog = acquisitions.save_catalog(
        actor,
        AcquisitionCatalog(),
        {
            "identifier": "demo-servicos",
            "name": "Catálogo fictício de serviços de TIC",
            "nature": "SERVICES",
            "source": "Organização Pública de Demonstração — sem validade oficial",
        },
    )
    mapping = acquisitions.builtin_profiles()["Generic CSV"]
    mapping["levels"] = mapping["levels"][:1]
    profile = AcquisitionImportProfile.objects.create(name="CSV da demonstração fictícia", mapping=mapping)
    content = (
        "code;description;nature;active;level_1_code;level_1_name\n"
        "DEMO-NUVEM;Hospedagem mensal com suporte — fictício;SERVICES;true;TIC;Serviços de tecnologia\n"
        "DEMO-CAP;Capacitação em recuperação — fictício;SERVICES;true;TIC;Serviços de tecnologia\n"
    )
    version = acquisitions.upload(
        actor, catalog, SimpleUploadedFile("catalogo-ficticio.csv", content.encode()), profile
    )
    acquisitions.import_version(version.pk)
    version.refresh_from_db()
    acquisitions.publish(actor, version)
    acquisitions.reconcile(version.pk)
    item = acquisitions.save_item(
        context.users["bruno.governanca"],
        AcquisitionItem(),
        {
            "action": m.PlanningAction.objects.get(code="DEMO-ACAO-01"),
            "original_item": AcquisitionCatalogItem.objects.get(version=version, code="DEMO-NUVEM"),
            "reference_date": context.today,
            "description": "Competência inicial da hospedagem redundante e suporte ao atendimento digital",
            "unit": "mês",
            "minimum_state": "NONE",
            "maximum_state": "DEFINED",
            "maximum_quantity": Decimal("1"),
            "amount_state": "DEFINED",
            "maximum_amount": Decimal("100000"),
            "currency": "BRL",
            "specification": "Hospedagem redundante, backup diário e suporte 24 horas.",
            "quantity_rationale": "Uma competência inicial para implantação e validação da redundância.",
            "estimated_unit_price": Decimal("100000"),
            "delivery_terms": "Relatório e evidência mensal de disponibilidade.",
            "expense_nature": "3.3.90.40",
            "warranty_terms": "Correções e suporte incluídos.",
        },
    )
    return item


def _acquisition(context):
    actor = context.users[SEED_OPERATOR_USERNAME]
    planned = AcquisitionItem.objects.get(action__code="DEMO-ACAO-01")
    item = acquisitions.save_item(
        actor,
        AcquisitionItem(),
        {
            "contract": context.contracts["normal"],
            "original_item": planned.original_item,
            "planned_item": planned,
            "reference_date": context.today,
            "description": "Competência inicial da hospedagem redundante e suporte ao atendimento digital",
        },
    )
    instrument = item.contract.instruments.get(instrument_type="ADDENDUM", sequence=1)
    common = {
        "effective_on": context.today - timedelta(days=10),
        "reason": "Formalização fictícia do fornecimento mensal.",
    }
    acquisition_execution.supply_terms(
        actor,
        item,
        {
            **common,
            "request_key": uuid5(NAMESPACE_URL, "demo:terms"),
            "instrument": instrument,
            "unit": "mês",
            "minimum_state": "NONE",
            "maximum_state": "DEFINED",
            "maximum_quantity": Decimal("1"),
            "amount_state": "DEFINED",
            "maximum_amount": Decimal("100000"),
            "currency": "BRL",
        },
    )
    acquisition_execution.contract_ceiling(
        actor,
        item,
        {
            **common,
            "request_key": uuid5(NAMESPACE_URL, "demo:ceiling"),
            "instrument": instrument,
            "amount_state": "DEFINED",
            "maximum_amount": item.contract.current_value,
            "currency": "BRL",
        },
    )
    receipt = acquisition_execution.consume(
        actor,
        item,
        {
            "effective_on": context.today - timedelta(days=2),
            "request_key": uuid5(NAMESPACE_URL, "demo:receipt"),
            "quantity": Decimal("1"),
            "amount": Decimal("100000"),
            "currency": "BRL",
            "reason": "Recebimento fictício da competência mensal.",
            "evidence": "Relatório mensal fictício e memória de cálculo da disponibilidade.",
        },
    )
    # Receiver and acceptor differ: the contract manager accepts what the operator recorded.
    acquisition_execution.accept(
        context.users["elena.contratos"],
        item,
        receipt,
        {
            "effective_on": context.today - timedelta(days=1),
            "request_key": uuid5(NAMESPACE_URL, "demo:accept"),
            "reason": "Fiscalização conferiu a competência e registrou o aceite fictício.",
            "evidence": "Termo de aceite fictício DEMO-ACEITE-001.",
        },
    )


def _services(context):
    diego, actor = context.users["diego.arquiteto"], context.users[SEED_OPERATOR_USERNAME]
    agreement = ServiceAgreement.objects.create(
        unit=context.units["TIC"],
        owner=diego,
        title="Acordo de nível de serviço do atendimento digital",
        service=context.services["cidadao"],
        audience="Cidadãos e unidades administrativas",
        revision=1,
        valid_from=context.today - timedelta(days=90),
        valid_until=context.today + timedelta(days=275),
        calendar="24 horas por dia; manutenções comunicadas com antecedência de 48 horas.",
        availability_target=Decimal("99.90"),
        response_minutes=30,
        resolution_minutes=240,
        contract=context.contracts["normal"],
        supplier_commitment="Disponibilidade mensal de 99,9% e suporte ininterrupto.",
        supplier_availability=Decimal("99.90"),
        supplier_response_minutes=15,
        supplier_resolution_minutes=180,
        indicator=context.indicator,
    )
    service_management.approve_record(actor=actor, record=agreement)
    ServiceBenefit.objects.create(
        unit=context.units["TIC"],
        owner=diego,
        title="Redução das interrupções do atendimento",
        service=context.services["cidadao"],
        planning_action=m.PlanningAction.objects.get(code="DEMO-ACAO-01"),
        indicator=context.indicator,
        baseline_value=Decimal("99.70"),
        target_value=Decimal("99.90"),
        expected_result="Elevar a disponibilidade para 99,9% e reduzir solicitações interrompidas.",
        due_date=context.today + timedelta(days=60),
        handover_evidence="Suporte acompanhará a medição após o exercício de recuperação.",
    )

    service_management.ingest_observation(
        actor=actor,
        values={
            "unit": context.units["TIC"],
            "owner": diego,
            "title": "Medição fictícia recente do atendimento digital",
            "agreement": agreement,
            "source": "Monitoramento fictício",
            "external_id": "DEMO-OBS-001",
            "period_start": context.now - timedelta(days=1),
            "period_end": context.now - timedelta(hours=2),
            "method": "Minutos disponíveis divididos pelos minutos previstos no período.",
            "evidence": "Memória de cálculo fictícia: duas interrupções breves e atendimento acima do SLA.",
            "quality": "COMPLETE",
            "availability": Decimal("99.70"),
            "response_minutes": 40,
            "resolution_minutes": 260,
        },
    )
    CapacityMetric.objects.create(
        unit=context.units["TIC"],
        owner=diego,
        title="Capacidade de processamento do portal",
        service=context.services["cidadao"],
        component=context.services["cluster"].topology_node,
        resource_kind="TECHNICAL",
        unit_of_measure="requisições por minuto",
        capacity=Decimal("5000"),
        warning_percent=80,
        critical_percent=95,
    )


def _releases(context):
    actor = context.users[SEED_OPERATOR_USERNAME]
    version = releases.create_version(
        actor=context.users["diego.arquiteto"],
        target=m.Product.objects.get(name="iGovManager"),
        label="1.0.0",
        notes="Versão fictícia com autenticação e acompanhamento de solicitações.",
    )
    releases.approve_version(actor=actor, version=version)
    target = DeploymentTarget.objects.create(unit=context.units["TIC"], environment="TEST", audience="Geral")
    # A disabled placeholder demonstrates release preparation without contacting any executor.
    executor = ReleaseExecutor.objects.create(
        unit=context.units["TIC"],
        name="Executor fictício — desativado",
        endpoint="https://executor.example.invalid/deploy",
        secret="demo-disabled-executor-no-runtime-use-2026",
        enabled=False,
    )
    release = Release.objects.create(
        code="DEMO-REL-001",
        title="iGovManager — preparação da versão integrada",
        unit=context.units["TIC"],
        owner=context.users["diego.arquiteto"],
        justification="Disponibilizar os incrementos aceitos em ambiente de homologação.",
        notes="Demonstração fictícia. Configurar um executor real antes de executar a liberação.",
        acceptance_criteria="Autenticação, permissões e acompanhamento validados pela área usuária.",
        communication="Comunicar à equipe de testes a janela e os critérios de aceite.",
        deployment_plan="Validar backup, instalar versão e executar testes de fumaça.",
        rollback_plan="Restaurar a versão anterior e conferir a integridade dos dados.",
    )
    item = ReleaseItem.objects.create(release=release, version=version)
    stage = ReleaseStage.objects.create(
        release=release,
        position=1,
        title="Homologação com aceite funcional",
        target=target,
        executor=executor,
        planned_start=context.now + timedelta(days=7),
        planned_end=context.now + timedelta(days=7, hours=2),
        acceptance_owner=context.users["marta.projetos"],
    )
    StageItem.objects.create(stage=stage, item=item)
    release.contracts.add(context.contracts["renewing"])
    release.risks.add(context.risk)


def seed_operations(context):
    _acquisition(context)
    _services(context)
    _releases(context)
    bruno = context.users["bruno.governanca"]
    institutional_risks.institutionalize(context.risk, bruno)
    institutional_risks.add_treatment_task(
        context.risk,
        bruno,
        title="Revisar os contatos de escalonamento do fornecedor",
        description="Confirmar a cobertura 24 horas, atualizar os contatos e repetir o exercício de recuperação.",
        assignee=context.users["diego.arquiteto"],
        due_date=context.today + timedelta(days=20),
    )
    from work.models import Project
    from work.services import add_project_member, create_task, transition_task

    project = Project.objects.get(code="DEMO-PRJ-01")
    executor = context.users["rafael.execucao"]
    operator = context.users[SEED_OPERATOR_USERNAME]
    add_project_member(actor=operator, project=project, user=executor, unit=context.units["TIC"])
    task = create_task(
        actor=operator,
        project=project,
        parent=project.tasks.get(parent__isnull=True, structure_type="PACKAGE"),
        title="Validar o atendimento por teclado",
        description="Percorrer a solicitação e o acompanhamento sem utilizar o mouse.",
        acceptance_criteria="Registrar foco visível, ordem de navegação e conclusão da solicitação pelo teclado.",
        assignee=executor,
        start_date=context.today,
        due_date=context.today + timedelta(days=7),
    )
    transition_task(actor=executor, task=task, action="start")
    planning.create_plan_revision(
        context.planning_plan,
        bruno,
        presentation="Revisão em elaboração após os desvios do monitoramento mensal.",
        introduction="Reavaliar a conectividade, o orçamento e a transição assistida antes de nova deliberação.",
    )
