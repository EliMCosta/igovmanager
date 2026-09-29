"""Section overview cost over a unit tree; not collected by default.

Run: BENCH_LABEL=baseline uv run pytest tests/performance/bench_overview.py -n0 -s
(add --ds=tests.settings.postgres with the POSTGRES_* variables for production-like numbers)
Writes performance-results/overview-<label>.json: median/min/max ms and queries of
BENCH_REPEAT (default 5) GETs per actor, unit lens and section.
"""

import json
import os
from datetime import timedelta
from decimal import Decimal

import pytest
from django.db import connection
from django.urls import reverse
from django.utils import timezone

from core.models import OrganizationUnit, Role, RoleAssignment
from governance.models import (
    Contract,
    Criticality,
    DecisionStatus,
    GovernanceBody,
    GovernanceDecision,
    GovernanceRisk,
    IndicatorDirection,
    IndicatorPeriodicity,
    ITProcess,
    PerformanceIndicator,
    ReferenceValueKind,
    RiskResponse,
    RiskStatus,
    Service,
    ServiceType,
    Supplier,
)
from tests.performance.bench_schedule import REPEAT, RESULTS, _bulk, _timed
from tests.support.governance_oversight import reference
from tests.support.planning_helpers import planned_objective

pytestmark = pytest.mark.django_db

DIRECTORATES = 7
LEAVES_PER_DIRECTORATE = 6
SECTIONS = ("governance", "management", "portfolio")
ROLES = (Role.GOVERNANCE_MANAGER, Role.SERVICE_ARCHITECT, Role.CONTRACT_MANAGER)


def _tree():
    root = OrganizationUnit.objects.create(code="ORG", name="Organization")
    directorates = [
        OrganizationUnit.objects.create(code=f"D{index}", name=f"Directorate {index}", parent=root)
        for index in range(DIRECTORATES)
    ]
    leaves = [
        OrganizationUnit.objects.create(
            code=f"{parent.code}S{index}", name=f"Section {parent.code}.{index}", parent=parent
        )
        for parent in directorates
        for index in range(LEAVES_PER_DIRECTORATE)
    ]
    return root, directorates, leaves


def _indicator(code, unit, owner, **link):
    return PerformanceIndicator.objects.create(
        code=code,
        **link,
        name=f"Indicator {code}",
        description="Benchmark",
        unit=unit,
        owner=owner,
        management_level="STRATEGIC" if unit is None else "OPERATIONAL",
        nature="OUTPUT",
        unit_of_measure=reference(ReferenceValueKind.INDICATOR_UNIT, "PERCENT"),
        direction=IndicatorDirection.AT_LEAST,
        target_value=Decimal("99.5"),
        warning_value=Decimal("99.0"),
        periodicity=IndicatorPeriodicity.MONTHLY,
        calculation_method="Measured over the period.",
    )


def _seed(leaves, owner):
    """Records live in the leaves, as in a real tree; a few indicators are organizational."""
    today = timezone.localdate()
    risk_category = reference(ReferenceValueKind.RISK_CATEGORY, "OPERATIONAL")
    process_category = reference(ReferenceValueKind.PROCESS_CATEGORY, "OPERATION")
    body = GovernanceBody.objects.create(code="CGOV", name="Committee", mandate="Direct.", chair=owner)
    supplier = Supplier.objects.create(legal_name="Benchmark supplier")
    risks, services, processes, contracts, decisions = [], [], [], [], []
    for leaf in leaves:
        for index, (level, status) in enumerate(
            [(5, RiskStatus.OPEN), (4, RiskStatus.OPEN), (2, RiskStatus.OPEN), (5, RiskStatus.CLOSED)]
        ):
            risks.append(
                GovernanceRisk(
                    code=f"{leaf.code}-R{index}",
                    title=f"Risk {index}",
                    description="Benchmark",
                    category=risk_category,
                    unit=leaf,
                    owner=owner,
                    probability=level,
                    impact=level,
                    residual_probability=level,
                    residual_impact=level,
                    response=RiskResponse.MITIGATE,
                    treatment_plan="Treat.",
                    next_review=today + timedelta(days=30 * (index - 1)),
                    status=status,
                )
            )
        for index, criticality in enumerate((Criticality.CRITICAL, Criticality.LOW)):
            services.append(
                Service(
                    name=f"Service {leaf.code}-{index}",
                    slug=f"service-{leaf.code.lower()}-{index}",
                    service_type=ServiceType.BUSINESS,
                    description="Benchmark",
                    unit=leaf,
                    criticality=criticality,
                )
            )
            contracts.append(
                Contract(
                    number=f"{leaf.code}-{index}",
                    year=2026,
                    object="Benchmark",
                    supplier=supplier,
                    unit=leaf,
                    current_end_date=today + timedelta(days=45 * index - 1),
                    current_value=Decimal("1000.00"),
                )
            )
            decisions.append(
                GovernanceDecision(
                    reference=f"DEC-{leaf.code}-{index}",
                    title="Decision",
                    unit=leaf,
                    decision_body=body,
                    decided_on=today,
                    decision="Pending",
                    rationale="Benchmark",
                    owner=owner,
                    due_date=today + timedelta(days=10 * index - 5),
                    status=DecisionStatus.OPEN,
                )
            )
        processes.append(
            ITProcess(
                code=f"P-{leaf.code}",
                name=f"Process {leaf.code}",
                slug=f"process-{leaf.code.lower()}",
                description="Benchmark",
                purpose="Benchmark",
                category=process_category,
                unit=leaf,
                owner=owner,
                inputs="Inputs.",
                outputs="Outputs.",
                next_review=today - timedelta(days=1),
            )
        )
    for model, objs in (
        (GovernanceRisk, risks),
        (Service, services),
        (ITProcess, processes),
        (Contract, contracts),
        (GovernanceDecision, decisions),
    ):
        _bulk(model, objs)
    for service in services:
        _indicator(f"I-{service.name}", service.unit, owner, service=service)
    objective = planned_objective(code="OBJ-ORG", owner=owner)
    for index in range(5):
        _indicator(f"I-ORG-{index}", None, owner, objective=objective)


def _actor(user_factory, unit):
    user = user_factory(role=ROLES[0], unit=unit)
    for role in ROLES[1:]:
        RoleAssignment.objects.create(user=user, role=role, unit=unit)
    return user


def test_overview_benchmark(client, user_factory):
    root, directorates, leaves = _tree()
    actors = {"global": _actor(user_factory, None), "directorate": _actor(user_factory, directorates[0])}
    _seed(leaves, actors["global"])
    if connection.vendor == "postgresql":
        with connection.cursor() as cursor:
            cursor.execute("ANALYZE")
    lens = directorates[0]
    runs = []
    for actor_name, actor in actors.items():
        client.force_login(actor)
        for selected in (None, lens):
            client.post(
                reverse("management:unit-scope-select"), {"unit": str(selected.pk) if selected else ""}
            )
            for section in SECTIONS:
                url = reverse(f"management:{section}-overview")
                assert client.get(url).status_code == 200  # warm-up: templates and lazy imports
                response, stats = _timed(lambda url=url: client.get(url))
                breakdown = response.context.get("unit_breakdown")
                assert response.context["filters"]["selected_unit"] == selected
                runs.append(
                    {
                        "actor": actor_name,
                        "lens": selected.code if selected else None,
                        "section": section,
                        **stats,
                        "kpis": len(response.context["kpis"]),
                        "breakdown_rows": len(breakdown["rows"]) if breakdown else 0,
                    }
                )
                print(json.dumps(runs[-1]))
    label = os.environ.get("BENCH_LABEL", "adhoc")
    record = {
        "label": label,
        "vendor": connection.vendor,
        "units": 1 + len(directorates) + len(leaves),
        "repeat": REPEAT,
        "runs": runs,
    }
    RESULTS.mkdir(exist_ok=True)
    (RESULTS / f"overview-{label}.json").write_text(json.dumps(record, indent=1, ensure_ascii=False) + "\n")
