from datetime import timedelta
from io import StringIO

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.urls import reverse
from django.utils import timezone

from compliance.models import (
    ComplianceFinding,
    ComplianceProgram,
    ControlAssessment,
    EvidenceArtifact,
    SCFControl,
)
from compliance.services.procedures import review_revision, submit_revision
from compliance.services.programs import activate_baseline
from core.models import AccessRole, AuditEvent, JobPosition, OrganizationUnit, Position, Role, SegregationRule
from tests.support.compliance import configured_baseline
from tests.support.planning_helpers import plan_execution

pytestmark = pytest.mark.django_db


@pytest.fixture
def load_inputs(user_factory):
    cotin = OrganizationUnit.objects.create(code="COTIN", name="COTIN")
    departments = {
        code: OrganizationUnit.objects.create(code=code, name=code, parent=cotin)
        for code in ("DISEG", "DIGTI", "DIRAU")
    }
    job = JobPosition.objects.create(kind="CAREER", code="TIC", name="Técnico de TIC")
    people = []
    for username, department in (
        ("d.pessoa", "DISEG"),
        ("f.tabosa", "DIGTI"),
        ("eli.triagem", "DIGTI"),
        ("d.reis", "DIRAU"),
    ):
        user = user_factory(role=None, username=username)
        Position.objects.create(occupant=user, unit=departments[department], career_position=job)
        people.append(user)
    bootstrap = user_factory(role=Role.GOVERNANCE_MANAGER)
    control = SCFControl.objects.get(code="IAC-10", release__version="2026.3", release__is_builtin=True)
    program = ComplianceProgram.objects.create(code="GRC-TIC", name="Programa institucional")
    baseline, _ = configured_baseline(program, control.release, control, bootstrap)
    plan_execution(baseline=baseline)
    activate_baseline(baseline, bootstrap)
    return baseline, bootstrap, people


def invoke(**options):
    output = StringIO()
    call_command("preparar_iac10_cotin", stdout=output, **options)
    return output.getvalue()


def test_load_is_reversible_idempotent_and_uses_normal_independent_review(load_inputs, client):
    parent, bootstrap, (owner, reviewer, coord, risk_owner) = load_inputs
    intake = {"revisao_institucional": parent.pk, "maturidade_alvo": 3}
    assert "SIMULAÇÃO REVERTIDA" in invoke(**intake)
    assert not ComplianceProgram.objects.filter(code="COTIN-TI-2026").exists()
    assert not AccessRole.objects.filter(code__startswith="COTIN_IAC10_").exists()

    assert "APLICADO" in invoke(**intake, aplicar=True)
    program = ComplianceProgram.objects.get(code="COTIN-TI-2026")
    baseline = program.baselines.get()
    assert baseline.state == "DRAFT" and baseline.parent_revision == parent
    item = baseline.controls.get(control__code="IAC-10")
    test = item.tests.get()
    revision = test.revisions.get()
    assert item.owner == owner and item.default_reviewer == reviewer and item.cadence == "QUARTERLY"
    assert set(item.responsibilities.values_list("responsibility", "user_id")) == {
        ("A", owner.pk),
        ("R", owner.pk),
    }
    assert revision.state == "DRAFT" and revision.author == coord and test.default_executor == owner
    assert all(
        user.role_assignments.get().unit == program.unit for user in (owner, reviewer, coord, risk_owner)
    )
    assert SegregationRule.objects.filter(role_a__code__startswith="COTIN_IAC10_", active=True).count() == 6
    assert AuditEvent.objects.filter(action="settings.role-assignment.created").count() == 4
    assert "Configuração já presente." in invoke(**intake, aplicar=True)
    assert "Configuração já presente." in invoke(linha_base=baseline.pk, aplicar=True)

    start = timezone.localdate()
    opening = {
        "linha_base": baseline.pk,
        "abrir_campanha": True,
        "inicio": start,
        "prazo": start + timedelta(days=5),
    }
    with pytest.raises(CommandError, match="Ative a linha de base"):
        invoke(**opening, aplicar=True)
    assert not program.campaigns.exists()
    plan_execution(baseline=baseline)
    activate_baseline(baseline, bootstrap)
    with pytest.raises(CommandError, match="conclua a revisão"):
        invoke(**opening, aplicar=True)
    submit_revision(revision, coord, reviewer)
    review_revision(revision, reviewer, approve=True)
    assert "SIMULAÇÃO REVERTIDA" in invoke(**opening)
    assert not program.campaigns.exists()

    assert "Campanha aberta para IAC-10" in invoke(**opening, aplicar=True)
    assert "Configuração já presente." in invoke(**opening, aplicar=True)
    assessment = program.campaigns.get().assessments.get()
    assert assessment.executor == owner and assessment.reviewer == reviewer and assessment.state == "DRAFT"
    assert assessment.test_runs.count() == 1 and not assessment.test_runs.get().result
    assert not EvidenceArtifact.objects.exists()
    assert not ComplianceFinding.objects.exists()
    client.force_login(owner)
    url = reverse("compliance:assessment-review", args=[assessment.pk, "approve"])
    assert client.post(url, {"notes": "Segregação de funções"}).status_code == 403


def test_role_drift_aborts_the_whole_load(load_inputs):
    parent, _, _ = load_inputs
    AccessRole.objects.create(code="COTIN_IAC10_REVISAO", name="Papel divergente")

    with pytest.raises(CommandError, match="diverge do dataset"):
        invoke(revisao_institucional=parent.pk, maturidade_alvo=3, aplicar=True)

    assert not AccessRole.objects.filter(code="COTIN_IAC10_AVALIADOR").exists()
    assert not ComplianceProgram.objects.filter(code="COTIN-TI-2026").exists()
    assert not ControlAssessment.objects.exists()


def test_wrong_department_leaves_permissions_and_program_untouched(load_inputs):
    parent, _, (owner, reviewer, _, _) = load_inputs
    seat = owner.position
    seat.unit = reviewer.position.unit
    seat.save(update_fields=["unit"])

    with pytest.raises(CommandError, match="lotação.*DISEG"):
        invoke(revisao_institucional=parent.pk, maturidade_alvo=3, aplicar=True)

    assert not AccessRole.objects.filter(code__startswith="COTIN_IAC10_").exists()
    assert not ComplianceProgram.objects.filter(code="COTIN-TI-2026").exists()


def test_each_dataset_procedure_becomes_its_own_control_test(load_inputs, tmp_path):
    import json
    from pathlib import Path

    parent, bootstrap, (_owner, reviewer, coord, _) = load_inputs
    data = json.loads(
        (Path(__file__).parents[1] / "support" / "cotin_iac10.json").read_text(encoding="utf-8")
    )
    titles = [data["procedures"][0]["title"], "Teste de controle IAC-10 — Revisão periódica dos acessos"]
    data["procedures"].append({**data["procedures"][0], "title": titles[1]})
    dataset = tmp_path / "iac10.json"
    dataset.write_text(json.dumps(data), encoding="utf-8")
    intake = {"revisao_institucional": parent.pk, "maturidade_alvo": 3, "dataset": dataset}

    assert "procedimentos DRAFT, DRAFT" in invoke(**intake, aplicar=True)
    program = ComplianceProgram.objects.get(code="COTIN-TI-2026")
    baseline = program.baselines.get()
    item = baseline.controls.get(control__code="IAC-10")
    assert sorted(item.tests.values_list("name", flat=True)) == sorted(titles)
    assert "Configuração já presente." in invoke(**intake, aplicar=True)

    plan_execution(baseline=baseline)
    activate_baseline(baseline, bootstrap)
    first, second = (test.revisions.get() for test in item.tests.all())
    submit_revision(first, coord, reviewer)
    review_revision(first, reviewer, approve=True)
    start = timezone.localdate()
    opening = {
        "linha_base": baseline.pk,
        "abrir_campanha": True,
        "inicio": start,
        "prazo": start + timedelta(days=5),
        "dataset": dataset,
    }
    with pytest.raises(CommandError, match="conclua a revisão"):
        invoke(**opening, aplicar=True)
    submit_revision(second, coord, reviewer)
    review_revision(second, reviewer, approve=True)
    invoke(**opening, aplicar=True)
    assert program.campaigns.get().assessments.get().test_runs.count() == 2

    data["procedures"] = []
    dataset.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(CommandError, match="ao menos um procedimento"):
        invoke(**intake)
