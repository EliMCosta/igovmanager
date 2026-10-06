"""Synthetic reference values and service portfolio."""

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
from tests.support.synthetic_data._shared import SEED_OPERATOR_USERNAME, SyntheticContext, _checked


def _seed_references() -> dict[tuple[str, str], ReferenceValue]:
    definitions = {
        (ReferenceValueKind.SERVICE_CATEGORY, "DIGITAL"): "Digital services",
        (ReferenceValueKind.PROCESS_CATEGORY, "OPERACAO"): "Operations and support",
        (ReferenceValueKind.BUSINESS_CAPABILITY, "ATENDIMENTO"): "Citizen services",
        (ReferenceValueKind.SUPPLIER_CATEGORY, "NUVEM"): "Cloud computing",
        (ReferenceValueKind.RISK_CATEGORY, "CIBER"): "Cybersecurity",
        (ReferenceValueKind.RISK_CATEGORY, "CONTINUIDADE"): "ICT service continuity",
        (ReferenceValueKind.CONTINUITY_STRATEGY, "ALTA_DISP"): "High availability",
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
                "description": "Synthetic acceptance environment value.",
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
            "Citizen Service Portal",
            ServiceType.BUSINESS,
            Criticality.CRITICAL,
            Lifecycle.ACTIVE,
            4,
            1,
        ),
        (
            "integracao",
            "Integration Bus",
            ServiceType.TECHNICAL,
            Criticality.HIGH,
            Lifecycle.ACTIVE,
            8,
            2,
        ),
        (
            "protocolo",
            "Digital Protocol Application",
            "APPLICATION",
            Criticality.HIGH,
            Lifecycle.ACTIVE,
            4,
            1,
        ),
        (
            "cluster",
            "Application Cluster",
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
            slug=f"ace-{key}",
            **({"service_type": service_type} if model is Service else {}),
            description=f"Realistic synthetic scenario for {name.lower()}.",
            unit=tic,
            owner=diego,
            category=category,
            business_capability=capability,
            criticality=criticality,
            lifecycle=lifecycle,
            audience="Citizens, staff, and administrative units",
            request_instructions="Request through the institutional catalog and track the protocol.",
            request_url="https://servicos.example.invalid/solicitar",
            service_hours="24x7, with assisted support during business hours",
            availability_target=Decimal("99.90"),
            rto_hours=rto,
            rpo_hours=rpo,
            support_contact="central.tic@govtic.local",
        )
    context.product = _checked(
        Product,
        name="Digital Services Portal",
        description="Institutional product for digital services.",
        purpose="Simplify citizen requests and tracking.",
        expected_results="Reduce response time and increase digital service adoption.",
        audience="Citizens and staff",
        unit=tic,
        owner=context.users["katia.tic"],
        lifecycle=Lifecycle.ACTIVE,
    )
    product_role, _ = AccessRole.objects.get_or_create(
        code="ACE-PROD", defaults={"name": "Demonstration product management"}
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
        code="ACE-OPS",
        name="Manage ICT Operations",
        slug="ace-gerenciar-operacoes-tic",
        description="End-to-end digital service operations process.",
        purpose="Ensure availability, capacity, and event handling.",
        category=process_category,
        unit=tic,
        owner=diego,
        criticality=Criticality.CRITICAL,
        lifecycle=Lifecycle.ACTIVE,
        inputs="Events, incidents, requests, and approved changes",
        outputs="Restored services, auditable records, and improvements",
        document_url="https://processos.example.invalid/ace-ops",
        last_review=context.today - timedelta(days=400),
        next_review=context.today - timedelta(days=35),
        rto_hours=4,
        rpo_hours=1,
    )
    child = _checked(
        ITProcess,
        code="ACE-OPS-MON",
        name="Monitor Services and Components",
        slug="ace-monitorar-servicos-componentes",
        description="Availability and performance monitoring.",
        purpose="Detect degradation before it affects users.",
        category=process_category,
        unit=tic,
        owner=diego,
        parent=parent,
        criticality=Criticality.HIGH,
        lifecycle=Lifecycle.ACTIVE,
        inputs="Telemetry and alerts",
        outputs="Qualified events and escalations",
        next_review=context.today + timedelta(days=90),
        rto_hours=2,
        rpo_hours=1,
    )
    context.processes.update(parent=parent, monitoring=child)
    TopologyEdge.objects.create(
        source=parent.topology_node,
        target=context.services["cidadao"].topology_node,
        relation=RelationKind.DEPENDS_ON,
        notes="The process governs business service operations.",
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
