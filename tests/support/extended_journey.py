"""Real workflow setup shared by the extended beginner journey and its browser checks."""

from datetime import date
from decimal import Decimal
from types import SimpleNamespace

from compliance.services.programs import create_next_baseline
from core.models import Role
from governance.models import ContractPerformanceReview, Service, ServiceType
from governance.services import bpms_engine as engine
from tests.support.bpmn import definitions, element, flow
from tests.support.bpms import adopt, run_jobs


def incident_model():
    bounds = {
        "SE-0601": (100, 130, 36, 36),
        "GX-0603": (210, 123, 50, 50),
        "EE-0698": (360, 210, 36, 36),
        "EE-0699": (360, 80, 36, 36),
    }
    paths = {
        "SF-06010603": ("SE-0601", "GX-0603", None),
        "SF-06030699": ("GX-0603", "EE-0699", "amount &gt; 10"),
        "SF-06030698": ("GX-0603", "EE-0698", "amount &lt; 0"),
    }
    body = (
        element("startEvent", "SE-0601")
        + element("exclusiveGateway", "GX-0603", name="Verificar valor")
        + element("endEvent", "EE-0698")
        + element("endEvent", "EE-0699")
        + "".join(flow(key, *value) for key, value in paths.items())
    )
    shapes = "".join(
        f'<bpmndi:BPMNShape id="{key}_di" bpmnElement="{key}"><dc:Bounds x="{x}" y="{y}" width="{w}" height="{h}" /></bpmndi:BPMNShape>'
        for key, (x, y, w, h) in bounds.items()
    )
    edges = ""
    for key, (source, target, _) in paths.items():
        sx, sy, sw, sh = bounds[source]
        tx, ty, _, th = bounds[target]
        edges += (
            f'<bpmndi:BPMNEdge id="{key}_di" bpmnElement="{key}">'
            f'<di:waypoint x="{sx + sw}" y="{sy + sh / 2}" /><di:waypoint x="{tx}" y="{ty + th / 2}" /></bpmndi:BPMNEdge>'
        )
    diagram = f'<bpmndi:BPMNDiagram id="D"><bpmndi:BPMNPlane id="P" bpmnElement="P-0001">{shapes}{edges}</bpmndi:BPMNPlane></bpmndi:BPMNDiagram>'
    return (
        definitions(body)
        .replace(
            'xmlns:govtic="',
            'xmlns:dc="http://www.omg.org/spec/DD/20100524/DC" xmlns:di="http://www.omg.org/spec/DD/20100524/DI" xmlns:govtic="',
        )
        .replace("</bpmn:definitions>", diagram + "</bpmn:definitions>")
    )


def extended_work(case, actors, process, contract_case, user_factory):
    baseline, _ = create_next_baseline(case.program, case.campaign.baseline.release, case.manager)
    control = baseline.controls.get(control=case.draft.program_control.control)
    services = [
        Service.objects.create(
            name=name,
            service_type=ServiceType.BUSINESS,
            description="Fictional service",
            unit=case.program.unit,
            owner=case.manager,
        )
        for name in ("SVC-ACESSO · Acesso institucional", "SVC-PROTECAO · Proteção de dados")
    ]
    foreign_service = Service.objects.create(
        name="SVC-OUTRA · Outra unidade",
        service_type=ServiceType.BUSINESS,
        description="Outside scope",
        unit=case.outsider.role_assignments.first().unit,
    )
    control.services.add(services[0])
    adopt(actors, process, incident_model())
    instance = engine.start(actors[0], process, variables={"amount": 5})
    run_jobs()
    # Five actual failed retries leave resolved history and one current, retryable incident.
    for _ in range(5):
        engine.retry(actors[0], instance.incidents.get(state="OPEN"))
        run_jobs()
    inspector, supplier, contract = contract_case
    contract_reviewer = user_factory(role=Role.CONTRACT_MANAGER, unit=contract.unit)
    history = []
    for month in range(1, 6):
        history.append(
            ContractPerformanceReview.objects.create(
                contract=contract,
                prepared_by=inspector,
                period_start=date(2026, month, 1),
                period_end=date(2026, month, 28),
                summary="Historical rejection",
                gross_amount=Decimal("100"),
                recommendation="REJECT",
                state="APPROVED",
                approved_by=contract_reviewer,
            )
        )
    review = ContractPerformanceReview.objects.create(
        contract=contract,
        prepared_by=inspector,
        period_start=date(2026, 6, 1),
        period_end=date(2026, 6, 28),
        summary="Conferir o serviço entregue",
        gross_amount=Decimal("100"),
        recommendation="ACCEPT",
    )
    return SimpleNamespace(
        control=control,
        services=services,
        foreign_service=foreign_service,
        operator=actors[0],
        instance=instance,
        incident=instance.incidents.get(state="OPEN"),
        inspector=inspector,
        contract_reviewer=contract_reviewer,
        contract=contract,
        review=review,
        history=history,
    )
