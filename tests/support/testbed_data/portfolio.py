"""Valores de referência e portfólio da organização fictícia."""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

from core.models import AccessRole, Capability, RoleAssignment
from governance.models import (
    Application,
    ConfigurationItem,
    Criticality,
    ITProcess,
    Lifecycle,
    Product,
    ReferenceValue,
    ReferenceValueKind,
    RelationKind,
    Service,
    ServiceType,
    TopologyEdge,
)
from tests.support.testbed_data._shared import SEED_OPERATOR_USERNAME, SyntheticContext, _checked


def _seed_references() -> dict[tuple[str, str], ReferenceValue]:
    definitions = {
        (ReferenceValueKind.SERVICE_CATEGORY, "DIGITAL"): "Serviços digitais",
        (ReferenceValueKind.PROCESS_CATEGORY, "OPERACAO"): "Operação e suporte",
        (ReferenceValueKind.BUSINESS_CAPABILITY, "ATENDIMENTO"): "Atendimento ao cidadão",
        (ReferenceValueKind.SUPPLIER_CATEGORY, "NUVEM"): "Computação em nuvem",
        (ReferenceValueKind.RISK_CATEGORY, "CIBER"): "Segurança cibernética",
        (ReferenceValueKind.RISK_CATEGORY, "CONTINUIDADE"): "Continuidade dos serviços de TIC",
        (ReferenceValueKind.CONTINUITY_STRATEGY, "ALTA_DISP"): "Alta disponibilidade",
    }
    # Reuse the built-in values (governance/migrations/0003) instead of seeding English duplicates.
    result = {
        (kind, code): ReferenceValue.objects.get(kind=kind, code=code)
        for kind, code in (
            (ReferenceValueKind.CHANGE_TYPE, "NORMAL"),
            (ReferenceValueKind.INDICATOR_UNIT, "PERCENT"),
            (ReferenceValueKind.EXERCISE_TYPE, "TABLETOP"),
        )
    }
    for (kind, code), label in definitions.items():
        value, _ = ReferenceValue.objects.update_or_create(
            kind=kind,
            code=code,
            defaults={
                "label": label,
                "description": "Valor de referência da organização fictícia de demonstração.",
                "sort_order": 10,
                "active": True,
            },
        )
        result[(kind, code)] = value
    return result


def _seed_portfolio(context: SyntheticContext) -> None:
    tic = context.units["TIC"]
    diego = context.users["diego.arquiteto"]
    category = context.references[(ReferenceValueKind.SERVICE_CATEGORY, "DIGITAL")]
    capability = context.references[(ReferenceValueKind.BUSINESS_CAPABILITY, "ATENDIMENTO")]
    process_category = context.references[(ReferenceValueKind.PROCESS_CATEGORY, "OPERACAO")]
    # Stable seed keys form stored slugs; retain their historical spellings.
    service_definitions = (
        (
            "cidadao",
            "Portal de Atendimento Digital",
            ServiceType.BUSINESS,
            Criticality.CRITICAL,
            Lifecycle.ACTIVE,
            4,
            1,
        ),
        (
            "integracao",
            "Barramento de Integração",
            ServiceType.TECHNICAL,
            Criticality.HIGH,
            Lifecycle.ACTIVE,
            8,
            2,
        ),
        (
            "protocolo",
            "Aplicação de Protocolo Digital",
            "APPLICATION",
            Criticality.HIGH,
            Lifecycle.ACTIVE,
            4,
            1,
        ),
        (
            "cluster",
            "Cluster de Aplicações",
            "COMPONENT",
            Criticality.HIGH,
            Lifecycle.RETIRING,
            4,
            1,
        ),
    )
    for key, name, service_type, criticality, lifecycle, rto, rpo in service_definitions:
        model = {"APPLICATION": Application, "COMPONENT": ConfigurationItem}.get(service_type, Service)
        context.services[key] = _checked(
            model,
            name=name,
            slug=f"demo-{key}",
            **({"service_type": service_type} if model is Service else {}),
            description=f"Cenário demonstrativo de {name.lower()}.",
            unit=tic,
            owner=diego,
            category=category,
            business_capability=capability,
            criticality=criticality,
            lifecycle=lifecycle,
            audience="Cidadãos, servidores e unidades administrativas",
            request_instructions="Solicitar pelo catálogo institucional e acompanhar o protocolo recebido.",
            request_url="https://servicos.example.invalid/solicitar",
            service_hours="24 horas, com suporte assistido em horário comercial",
            availability_target=Decimal("99.90"),
            rto_hours=rto,
            rpo_hours=rpo,
            support_contact="central.tic@govtic.local",
        )
    context.product = _checked(
        Product,
        name="Portal de Serviços Digitais",
        description="Produto institucional para atendimento e acompanhamento de solicitações digitais.",
        purpose="Simplificar as solicitações dos cidadãos e o acompanhamento dos protocolos.",
        expected_results="Reduzir o tempo de resposta e ampliar a adoção dos serviços digitais.",
        audience="Cidadãos e servidores",
        unit=tic,
        owner=context.users["katia.tic"],
        lifecycle=Lifecycle.ACTIVE,
    )
    product_role, _ = AccessRole.objects.get_or_create(
        code="DEMO-PROD", defaults={"name": "Gestão de produtos da demonstração"}
    )
    product_role.capabilities.set(Capability.objects.filter(code__startswith="portfolio.products."))
    for user in (diego, context.users["katia.tic"], context.users[SEED_OPERATOR_USERNAME]):
        RoleAssignment.objects.get_or_create(user=user, role=product_role, unit=tic)
    TopologyEdge.objects.create(
        source=context.services["cidadao"].topology_node,
        target=context.product.topology_node,
        relation=RelationKind.DEPENDS_ON,
    )
    TopologyEdge.objects.create(
        source=context.product.topology_node,
        target=context.services["protocolo"].topology_node,
        relation=RelationKind.COMPOSED_OF,
    )
    parent = _checked(
        ITProcess,
        code="DEMO-OPS",
        name="Gerenciar Operações de TIC",
        slug="demo-gerenciar-operacoes-tic",
        description="Processo de operação dos serviços digitais, da detecção ao restabelecimento.",
        purpose="Assegurar disponibilidade, capacidade e tratamento de eventos.",
        category=process_category,
        unit=tic,
        owner=diego,
        criticality=Criticality.CRITICAL,
        lifecycle=Lifecycle.ACTIVE,
        inputs="Eventos, incidentes, solicitações e mudanças aprovadas",
        outputs="Serviços restabelecidos, registros auditáveis e melhorias",
        document_url="https://processos.example.invalid/demo-ops",
        last_review=context.today - timedelta(days=400),
        next_review=context.today - timedelta(days=35),
        rto_hours=4,
        rpo_hours=1,
    )
    child = _checked(
        ITProcess,
        code="DEMO-OPS-MON",
        name="Monitorar Serviços e Componentes",
        slug="demo-monitorar-servicos-componentes",
        description="Monitoramento de disponibilidade e desempenho dos serviços.",
        purpose="Detectar degradações antes que afetem os usuários.",
        category=process_category,
        unit=tic,
        owner=diego,
        parent=parent,
        criticality=Criticality.HIGH,
        lifecycle=Lifecycle.ACTIVE,
        inputs="Telemetria e alertas",
        outputs="Eventos classificados e escalonamentos",
        next_review=context.today + timedelta(days=90),
        rto_hours=2,
        rpo_hours=1,
    )
    context.processes.update(parent=parent, monitoring=child)
    TopologyEdge.objects.create(
        source=parent.topology_node,
        target=context.services["cidadao"].topology_node,
        relation=RelationKind.DEPENDS_ON,
        notes="O processo coordena a operação dos serviços de atendimento.",
    )
    TopologyEdge.objects.create(
        source=context.services["cidadao"].topology_node,
        target=context.services["protocolo"].topology_node,
        relation=RelationKind.COMPOSED_OF,
    )
    TopologyEdge.objects.create(
        source=context.services["protocolo"].topology_node,
        target=context.services["integracao"].topology_node,
        relation=RelationKind.DEPENDS_ON,
    )
    TopologyEdge.objects.create(
        source=context.services["integracao"].topology_node,
        target=context.services["cluster"].topology_node,
        relation=RelationKind.DEPENDS_ON,
    )
