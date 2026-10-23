"""Mixed campaign states and scoped people for beginner workflow regression checks."""

from datetime import timedelta
from types import SimpleNamespace

from django.utils import timezone

from compliance.models import (
    BaselineDirectControl,
    ComplianceFinding,
    ComplianceProgram,
    ControlAssessment,
    SCFControl,
)
from compliance.services.programs import activate_baseline, rebuild_baseline_controls
from compliance.services.workflow import start_campaign
from core.models import OrganizationUnit, Role
from governance.models import ReferenceValue, ReferenceValueKind
from tests.support.compliance import configured_baseline
from tests.support.planning_helpers import plan_execution
from tests.support.procedure_helpers import prepare_procedures
from tests.support.risk_governance import create_risk


def beginner_campaign(catalog_factory, user_factory, unit):
    manager = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    reviewer = user_factory(role=Role.COMPLIANCE_MANAGER, unit=unit)
    auditor = user_factory(role=Role.AUDITOR, unit=unit)
    other_reviewer = user_factory(role=Role.COMPLIANCE_MANAGER, unit=unit)
    release, control, _ = catalog_factory()
    program = ComplianceProgram.objects.create(code="BEGINNER", name="Controles de acesso", unit=unit)
    baseline, _ = configured_baseline(program, release, control, manager)
    for number in range(2, 5):
        values = {
            field.attname: getattr(control, field.attname)
            for field in control._meta.concrete_fields
            if field.name not in {"id", "created_at", "updated_at"}
        }
        values.update(code=f"GOV-0{number}", title=f"Controle {number}", content_hash=f"{number + 500:064x}")
        extra = SCFControl.objects.create(**values)
        BaselineDirectControl.objects.create(baseline=baseline, control=extra, rationale="Test scope")
    rebuild_baseline_controls(baseline)
    for item in baseline.controls.all():
        item.owner = manager
        item.target_maturity = 3
        item.save()
    plan_execution(baseline=baseline)
    activate_baseline(baseline, manager)
    prepare_procedures(program)
    today = timezone.localdate()
    campaign = start_campaign(
        program=program,
        name="Revisão dos acessos",
        starts_on=today,
        due_date=today + timedelta(days=5),
        actor=manager,
    )
    draft, submitted, approved, removed = list(
        campaign.assessments.order_by("program_control__control__code")
    )
    # Represent pre-existing states; subsequent browser transitions use real forms and services.
    ControlAssessment.objects.filter(pk=submitted.pk).update(
        state="SUBMITTED",
        reviewer=reviewer,
        submitted_by=manager,
        submitted_at=timezone.now(),
        result="CONFORMS",
        actual_maturity=3,
        justification="Evidence checked",
    )
    submitted.test_runs.update(result="PASS")
    ControlAssessment.objects.filter(pk=approved.pk).update(
        state="APPROVED",
        reviewer=reviewer,
        submitted_by=manager,
        submitted_at=timezone.now(),
        approved_by=reviewer,
        approved_at=timezone.now(),
        result="CONFORMS",
        actual_maturity=3,
    )
    ControlAssessment.objects.filter(pk=removed.pk).update(
        state="REMOVED",
        removed_by=manager,
        removed_at=timezone.now(),
        removal_reason="Scope updated",
    )
    for item in (draft, submitted, approved, removed):
        item.refresh_from_db()
    ReferenceValue.objects.get_or_create(
        kind=ReferenceValueKind.RISK_CATEGORY,
        code="CONTINUITY",
        defaults={"label": "Continuidade"},
    )
    first = create_risk(unit, manager, code="R-ACESSO", title="Acesso indevido")
    second = create_risk(unit, manager, code="R-PROTECAO", title="Proteção de dados")
    closed = create_risk(unit, manager, code="R-ANTIGO", title="Risco histórico")
    type(closed).objects.filter(pk=closed.pk).update(status="CLOSED")
    foreign_unit = OrganizationUnit.objects.create(code="OTHER", name="Outra unidade")
    outsider = user_factory(role=Role.GOVERNANCE_MANAGER, unit=foreign_unit)
    for person, first_name, last_name in (
        (manager, "Bruno", "Governança"),
        (reviewer, "Carla", "Conformidade"),
        (auditor, "Hugo", "Auditoria"),
        (other_reviewer, "Elisa", "Revisão"),
        (outsider, "Lia", "Outra unidade"),
    ):
        person.first_name, person.last_name = first_name, last_name
        person.save(update_fields=["first_name", "last_name"])
    foreign = create_risk(foreign_unit, outsider, code="R-FORA", title="Risco de outra unidade")
    finding = ComplianceFinding.objects.create(
        program=program,
        assessment=draft,
        title="Rever acessos privilegiados",
        description="Ajustar as permissões conforme as funções.",
        owner=manager,
    )
    finding.risks.add(first)
    return SimpleNamespace(
        manager=manager,
        reviewer=reviewer,
        auditor=auditor,
        other_reviewer=other_reviewer,
        outsider=outsider,
        program=program,
        campaign=campaign,
        finding=finding,
        draft=draft,
        submitted=submitted,
        approved=approved,
        removed=removed,
        first=first,
        second=second,
        closed=closed,
        foreign=foreign,
    )
