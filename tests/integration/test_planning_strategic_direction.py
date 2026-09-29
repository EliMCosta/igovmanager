from datetime import date, timedelta
from decimal import Decimal

import pytest
from django.core.exceptions import ValidationError
from django.utils import timezone

from compliance.models import ComplianceProgram
from governance.models import (
    ICTPlanRevision,
    PlanningCapabilityAssessment,
    PlanningFoundationRevision,
    PlanningMaturityAssessment,
    PlanningStakeholder,
    PlanningVisibility,
    Service,
)
from governance.services.planning import (
    _clone_foundation,
    _preparation_hash,
    create_plan_revision,
    diagnosis_payload,
    preparation_issues,
    preparation_payload,
)
from tests.support.planning import _approved_foundation, _cycle

pytestmark = pytest.mark.django_db


@pytest.fixture
def foundation(user_factory):
    manager = user_factory(superuser=True)
    approver = user_factory(superuser=True)
    cycle = _cycle(mode="SEPARATE", manager=manager, approver=approver)
    today = timezone.localdate()
    return PlanningFoundationRevision.objects.create(
        cycle=cycle,
        revision=1,
        methodology="Oficinas",
        organizational_strategies="Estratégia",
        work_plan="Plano",
        work_start=today,
        work_end=today + timedelta(days=90),
        previous_plan_results="Resultados",
        ict_organization="Organização",
        created_by=manager,
    )


def test_preparation_requires_it_mission_and_vision(foundation):
    message = "Registre a missão e a visão de TI."
    assert message in preparation_issues(foundation)
    old_hash = _preparation_hash(foundation)
    assert "ict_mission" not in preparation_payload(foundation)
    assert "maturity" not in diagnosis_payload(foundation)

    foundation.ict_mission = "Viabilizar a estratégia institucional."
    foundation.ict_vision = "Ser referência em governo digital."
    foundation.save()
    assert message not in preparation_issues(foundation)
    assert _preparation_hash(foundation) != old_hash


def test_direction_and_diagnosis_are_snapshotted_and_cloned(foundation, unit):
    service = Service.objects.create(name="Portal", service_type="BUSINESS", description="Portal", unit=unit)
    PlanningStakeholder.objects.create(
        foundation=foundation,
        name="Comitê de Governança Digital",
        category="GOVERNANCE",
        influence="HIGH",
        interest="HIGH",
        expectations="Resultados mensuráveis.",
        visibility=PlanningVisibility.PUBLIC,
    )
    PlanningMaturityAssessment.objects.create(
        foundation=foundation,
        dimension="Governança de TI",
        framework="COBIT 2019",
        current_level=Decimal("2.5"),
        target_level=Decimal("4"),
        assessed_on=date(2026, 1, 15),
        visibility=PlanningVisibility.PUBLIC,
    )
    capability = PlanningCapabilityAssessment.objects.create(
        foundation=foundation,
        title="Atendimento digital",
        category="DIGITAL_SERVICES",
        condition="CRITICAL",
        assessment="Serviços sem redundância.",
        constraints="Equipe reduzida.",
        visibility=PlanningVisibility.PUBLIC,
    )
    capability.services.add(service)

    preparation = preparation_payload(foundation, public=True)
    assert preparation["stakeholders"][0]["category"] == "GOVERNANCE"
    diagnosis = diagnosis_payload(foundation, public=True)
    assert diagnosis["maturity"][0]["current_level"] == "2.5"
    assert diagnosis["capabilities"][0]["services"] == ["Portal"]
    assert "risks" not in diagnosis["capabilities"][0]
    assert "risks" in diagnosis_payload(foundation)["capabilities"][0]

    foundation.ict_mission = "Missão"
    foundation.save()
    PlanningFoundationRevision.objects.filter(pk=foundation.pk).update(state="READY")
    clone = _clone_foundation(
        foundation,
        foundation.created_by,
        campaign_starts_on=timezone.localdate(),
        campaign_ends_on=timezone.localdate() + timedelta(days=30),
    )
    assert clone.ict_mission == "Missão"
    assert clone.planningstakeholders.count() == 1
    assert clone.planningmaturityassessments.get().target_level == Decimal("4")
    assert list(clone.planningcapabilityassessments.get().services.all()) == [service]


def test_maturity_levels_come_from_compliance_program(foundation, monkeypatch):
    program = ComplianceProgram.objects.create(code="SEG", name="Segurança")
    monkeypatch.setattr(
        "compliance.services.dashboard.compliance_posture",
        lambda programs: {"maturity": {"current": 2.25, "target": 4.0}},
    )
    item = PlanningMaturityAssessment(
        foundation=foundation,
        dimension="Segurança cibernética",
        compliance_program=program,
        assessed_on=date(2026, 1, 15),
    )
    item.full_clean()
    item.save()
    assert (item.current_level, item.target_level) == (Decimal("2.3"), Decimal("4.0"))

    # A deliberately blank target is kept on later saves and clones.
    item.target_level = None
    item.save()
    item.refresh_from_db()
    assert item.target_level is None

    monkeypatch.setattr(
        "compliance.services.dashboard.compliance_posture",
        lambda programs: {"maturity": {"current": None, "target": None}},
    )
    with pytest.raises(ValidationError):
        PlanningMaturityAssessment(
            foundation=foundation,
            dimension="Sem avaliações",
            compliance_program=program,
            assessed_on=date(2026, 1, 1),
        ).full_clean()


def test_strategic_plan_horizon_follows_template(user_factory, unit):
    manager = user_factory(superuser=True)
    approver = user_factory(superuser=True)
    cycle = _cycle(mode="SEPARATE", manager=manager, approver=approver)
    _approved_foundation(cycle, manager, approver, unit)
    cycle.template.minimum_strategic_months = 36
    cycle.template.maximum_strategic_months = 60
    cycle.template.save()
    plan = cycle.plans.get(kind="STRATEGIC")
    for end_date in (date(2027, 12, 31), date(2031, 12, 31)):
        with pytest.raises(ValidationError):
            create_plan_revision(
                plan,
                manager,
                start_date=date(2026, 1, 1),
                end_date=end_date,
                presentation="P",
                introduction="I",
            )
    revision = create_plan_revision(
        plan, manager, start_date=date(2026, 1, 1), presentation="Estratégia", introduction="Direção"
    )
    assert isinstance(revision, ICTPlanRevision)
    assert revision.end_date == date(2030, 12, 31)
