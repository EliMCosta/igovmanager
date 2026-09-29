from datetime import timedelta

import pytest
from django.core.exceptions import ValidationError
from django.urls import reverse
from django.utils import timezone

from compliance.models import BaselineRevision, ComplianceProgram
from compliance.services.programs import activate_baseline
from compliance.services.workflow import start_campaign
from core.models import AccessRole, CapabilityCode, RoleAssignment
from governance import models as m
from governance.services import pdca
from tests.support import compliance as compliance_cases
from tests.support import planning_workspace as planning_cases
from tests.support.client import institutional_url, without_analysis_html
from tests.support.compliance import configured_baseline as configured_baseline
from tests.support.paths import REPO_ROOT as REPO_ROOT
from tests.support.pdca import _dashboard_authorization as _dashboard_authorization
from tests.support.pdca import _executive_metrics as _executive_metrics
from tests.support.pdca import approve as approve
from tests.support.pdca import commitment_case as commitment_case
from tests.support.planning import _blank_pdf as _blank_pdf
from tests.support.planning import _decision as _decision
from tests.support.planning import _grant_legacy_capability as _grant_legacy_capability
from tests.support.procedure_helpers import prepare_procedures as prepare_procedures

catalog_factory = compliance_cases.catalog_factory
planning_case = planning_cases.planning_case

pytestmark = pytest.mark.django_db


def test_baseline_requires_approved_plan_and_internal_campaign_is_covered(planning_case, catalog_factory):
    manager, approver, revision, action, baseline, item, _ = commitment_case(planning_case, catalog_factory)
    with pytest.raises(ValidationError, match="planejamento"):
        activate_baseline(baseline, manager)
    baseline.refresh_from_db()
    assert baseline.state == "DRAFT"
    approve(revision, manager, approver)
    frozen = revision.snapshot["restricted"]["management"]["commitments"][0]["baseline"]
    assert frozen["controls"][0]["code"] == item.control.code
    assert not revision.snapshot["public"]["management"]["commitments"]
    activate_baseline(baseline, manager)
    prepare_procedures(baseline.program)
    campaign = start_campaign(
        program=baseline.program,
        name="Avaliação interna planejada",
        starts_on=timezone.localdate(),
        due_date=timezone.localdate() + timedelta(days=20),
        actor=manager,
    )
    assert campaign.assessments.count() == 1
    assert pdca.require_baseline(baseline).action_id == action.pk


def test_catalog_copy_is_atomic_idempotent_and_keeps_local_configuration(planning_case, catalog_factory):
    manager, _, revision, _, baseline, item, _ = commitment_case(planning_case, catalog_factory)
    item.local_title = "Controle institucional"
    item.save()
    control = item.control
    source_hash = control.content_hash
    result = pdca.copy_catalog_controls(
        actor=manager,
        revision=revision,
        baseline=baseline,
        control_ids=[control.pk, control.pk],
        rationale="Prioridade do ciclo",
    )
    assert result == {"selected": 1, "created": 0}
    item.refresh_from_db()
    assert item.local_title == "Controle institucional"
    assert item.owner == manager
    control.refresh_from_db()
    assert control.content_hash == source_hash
    _, other_control, _ = catalog_factory()
    with pytest.raises(ValidationError, match="mesma versão"):
        pdca.copy_catalog_controls(
            actor=manager,
            revision=revision,
            baseline=baseline,
            control_ids=[control.pk, other_control.pk],
            rationale="Lote inválido",
        )
    assert baseline.controls.count() == 1
    second = type(control).objects.create(
        release=control.release,
        domain=control.domain,
        code="GOV-02",
        title="Responsabilidades",
        description="Definir responsabilidades",
        weight=control.weight,
        cadence=control.cadence,
        content_hash="a" * 64,
    )
    result = pdca.copy_catalog_controls(
        actor=manager,
        revision=revision,
        baseline=baseline,
        control_ids=[control.pk, second.pk],
        rationale="Seleção múltipla do ciclo",
    )
    assert result == {"selected": 2, "created": 1}
    assert baseline.controls.count() == 2
    assert baseline.controls.get(control=second).classification == "DSR"
    item.refresh_from_db()
    assert item.local_title == "Controle institucional"


def test_changed_baseline_cannot_use_old_approval(planning_case, catalog_factory):
    manager, approver, revision, _, baseline, item, _ = commitment_case(planning_case, catalog_factory)
    approve(revision, manager, approver)
    item.target_maturity = 5
    item.save()
    with pytest.raises(ValidationError, match="configuração correspondente"):
        activate_baseline(baseline, manager)
    revision.refresh_from_db()
    assert (
        revision.snapshot["restricted"]["management"]["commitments"][0]["baseline"]["controls"][0][
            "target_maturity"
        ]
        == 3
    )


def test_authorization_reason_explains_each_cause_and_links_to_the_fix(planning_case):
    manager, approver, cycle, _, _, revision, action = planning_case

    # Cause 1: the action's own date window.
    outside = action.planned_end + timedelta(days=1)
    window_issue = pdca.authorization_reason(action, on_date=outside)
    assert action.code in window_issue
    assert window_issue.url == reverse(
        "management:planning-content-edit", args=["action", revision.pk, action.pk]
    )

    # Cause 2: no valid urgent authorization (revision still in draft, none requested).
    urgent_issue = pdca.authorization_reason(action)
    assert "autorização urgente" in urgent_issue
    assert urgent_issue.url == reverse("management:planning-pdca", args=[revision.pk])

    # Authorized once the plan revision is approved and current: no reason left to explain.
    approve(revision, manager, approver)
    action.refresh_from_db()
    assert pdca.authorization_reason(action) is None


def test_authorization_reason_flags_a_plan_revision_that_is_not_approved_and_current(planning_case):
    from governance.services.planning_workspace import cycle_url

    manager, _, cycle, _, _, revision, action = planning_case
    m.ICTPlanRevision.objects.filter(pk=revision.pk).update(state="SUPERSEDED")
    action = m.PlanningAction.objects.get(pk=action.pk)
    revision.refresh_from_db()
    stale_issue = pdca.authorization_reason(action)
    assert "regulariz" in stale_issue.lower()
    assert stale_issue.url == cycle_url(cycle, "plan", revision=revision, section="approvals")


def test_require_actions_lists_the_specific_reason_per_action(planning_case):
    manager, _, _, _, _, revision, action = planning_case
    with pytest.raises(ValidationError) as excinfo:
        pdca.require_actions(m.PlanningAction.objects.filter(pk=action.pk))
    assert any(action.code in message for message in excinfo.value.messages)
    assert any("autorização urgente" in message for message in excinfo.value.messages)


def test_require_actions_flags_a_missing_link_when_no_action_exists(planning_case):
    with pytest.raises(ValidationError, match="ação planejada"):
        pdca.require_actions(m.PlanningAction.objects.none())


def test_action_coverage_reports_the_specific_reason(planning_case):
    _, _, _, _, _, _, action = planning_case
    coverage = pdca.action_coverage(action)
    assert coverage["authorized"] is False
    assert action.code in coverage["reason"]


def test_urgent_authorization_is_segregated_bounded_and_definition_specific(planning_case, catalog_factory):
    manager, approver, revision, action, baseline, _, _ = commitment_case(planning_case, catalog_factory)
    auth = pdca.request_authorization(
        actor=manager,
        action=action,
        justification="Urgência demonstrada",
        scope="Executar o compromisso definido",
        regularize_by=timezone.localdate() + timedelta(days=5),
    )
    with pytest.raises(ValidationError, match="diferente"):
        pdca.decide_authorization(
            actor=manager,
            authorization=auth,
            approve=True,
            reference="URG-1",
            evidence_url="https://atas.example.invalid/urgencia",
        )
    pdca.decide_authorization(
        actor=approver,
        authorization=auth,
        approve=True,
        reference="URG-1",
        evidence_url="https://atas.example.invalid/urgencia",
    )
    activate_baseline(baseline, manager)
    prepare_procedures(baseline.program)
    campaign = start_campaign(
        program=baseline.program,
        name="Urgente",
        starts_on=timezone.localdate(),
        due_date=timezone.localdate() + timedelta(days=2),
        actor=manager,
    )
    assert campaign.assessments.exists()
    with pytest.raises(ValidationError, match="autorização urgente"):
        prepare_procedures(baseline.program)
        start_campaign(
            program=baseline.program,
            name="Após prazo",
            starts_on=timezone.localdate() + timedelta(days=6),
            due_date=timezone.localdate() + timedelta(days=8),
            actor=manager,
        )
    action.description = "Escopo ampliado"
    action.save()
    assert not pdca.action_authorized(action)


def test_urgent_authorization_decision_accepts_pdf_only_evidence(planning_case, catalog_factory, client):
    manager, approver, revision, action, _, _, _ = commitment_case(planning_case, catalog_factory)
    auth = pdca.request_authorization(
        actor=manager,
        action=action,
        justification="Urgência demonstrada",
        scope="Executar o compromisso definido",
        regularize_by=timezone.localdate() + timedelta(days=5),
    )
    decided_on = timezone.localdate()
    client.force_login(approver)
    response = client.post(
        reverse("management:planning-authorization-decide", args=[revision.pk, auth.pk]),
        {
            "outcome": "yes",
            "reference": "URG-PDF",
            "decided_on": decided_on.isoformat(),
            "opinion": "Aprovado em reunião extraordinária.",
            "evidence": _blank_pdf("ata-urgencia.pdf"),
        },
    )
    assert response.status_code == 302, (
        response.context["form"].errors if response.status_code == 200 else None
    )
    auth.refresh_from_db()
    assert auth.decision == "APPROVED"
    assert auth.decided_on == decided_on
    assert auth.opinion == "Aprovado em reunião extraordinária."
    assert auth.evidence
    assert auth.evidence_name == "ata-urgencia.pdf"
    assert auth.evidence_sha256
    assert not auth.evidence_url


def test_urgent_authorization_evidence_download_is_protected(
    planning_case, catalog_factory, client, user_factory
):
    manager, approver, revision, action, _, _, _ = commitment_case(planning_case, catalog_factory)
    auth = pdca.request_authorization(
        actor=manager,
        action=action,
        justification="Urgência demonstrada",
        scope="Executar o compromisso definido",
        regularize_by=timezone.localdate() + timedelta(days=5),
    )
    pdca.decide_authorization(
        actor=approver,
        authorization=auth,
        approve=True,
        reference="URG-DOWNLOAD",
        decided_on=timezone.localdate(),
        opinion="Aprovado.",
        evidence=_blank_pdf("ata-download.pdf"),
    )
    url = reverse("management:planning-authorization-evidence", args=[revision.pk, auth.pk])

    outsider = user_factory(role=None)
    client.force_login(outsider)
    assert client.get(url).status_code in {403, 404}

    client.force_login(manager)
    response = client.get(url)
    assert response.status_code == 200
    assert response["Content-Disposition"].endswith('ata-download.pdf"')
    assert b"".join(response.streaming_content).startswith(b"%PDF")


def test_annex_is_part_of_plan_and_frozen_with_approval(planning_case, catalog_factory):
    manager, approver, revision, action, _, _, _ = commitment_case(planning_case, catalog_factory)
    annex = m.PlanningAnnex.objects.create(
        plan_revision=revision, title="Plano de controles", purpose="Governar controles"
    )
    action.annex = annex
    with pytest.raises(ValidationError, match="visibilidade"):
        action.save()
    action.visibility = "INTERNAL"
    action.save()
    approve(revision, manager, approver)
    assert revision.snapshot["restricted"]["management"]["annexes"][0]["title"] == annex.title
    annex.title = "Mudança indevida"
    with pytest.raises(ValidationError, match="não pode ser alterado"):
        annex.save()


def test_pdca_deviation_requires_disposition_and_verification(planning_case, catalog_factory):
    manager, approver, revision, action, _, _, _ = commitment_case(planning_case, catalog_factory)
    # approver is not the cycle owner; make it a team member (before the plan revision
    # locks the foundation) so it can act as an independent verifier below
    # (ensure_cycle_monitor requires owner or team membership).
    planning_cases.add_team_member(revision.plan.cycle, approver)
    approve(revision, manager, approver)
    period = revision.monitoring_periods.order_by("period_start").first()
    with pytest.raises(ValidationError, match="análise PDCA"):
        pdca.validate_monitoring(period)
    review = m.PlanningManagementReview.objects.create(
        period=period,
        action=action,
        analysis="Eficácia insuficiente",
        has_deviation=True,
        disposition="CORRECT",
        rationale="Corrigir configuração",
        updated_by=manager,
    )
    with pytest.raises(ValidationError, match="providência"):
        pdca.validate_monitoring(period)
    improvement = m.PlanningImprovement.objects.create(
        review=review,
        description="Corrigir configuração e testar",
        owner=manager,
        due_date=timezone.localdate() + timedelta(days=10),
    )
    pdca.validate_monitoring(period)
    with pytest.raises(ValidationError, match="deliberação aprovada"):
        pdca.verify_improvement(actor=approver, improvement=improvement, verification="Teste eficaz")
    m.PlanningMonitoringPeriod.objects.filter(pk=period.pk).update(state="APPROVED")
    # The owner cannot verify their own improvement; independence is enforced like BPM/service management.
    with pytest.raises(ValidationError, match="avaliador independente"):
        pdca.verify_improvement(
            actor=manager, improvement=improvement, verification="Reexecução comprovou eficácia"
        )
    with pytest.raises(ValidationError, match="verificação"):
        pdca.verify_improvement(actor=approver, improvement=improvement, verification="")
    pdca.verify_improvement(
        actor=approver, improvement=improvement, verification="Reexecução comprovou eficácia"
    )
    improvement.refresh_from_db()
    assert improvement.completed_at
    review.analysis = "Reescrever histórico"
    with pytest.raises(ValidationError, match="período aberto"):
        review.save()


def test_create_improvement_creates_owner_task_with_due_date(planning_case, catalog_factory):
    manager, approver, revision, action, _, _, _ = commitment_case(planning_case, catalog_factory)
    approve(revision, manager, approver)
    period = revision.monitoring_periods.order_by("period_start").first()
    review = m.PlanningManagementReview.objects.create(
        period=period,
        action=action,
        analysis="Eficácia insuficiente",
        has_deviation=True,
        disposition="CORRECT",
        rationale="Corrigir configuração",
        updated_by=manager,
    )
    due_date = timezone.localdate() + timedelta(days=10)
    improvement = pdca.create_improvement(
        actor=manager,
        review=review,
        description="Corrigir configuração e testar",
        owner=manager,
        due_date=due_date,
    )
    assert improvement.task_id is not None
    assert improvement.task.assignee_id == manager.pk
    assert improvement.task.due_date == due_date


def test_create_improvement_rolls_back_orphan_task_when_scope_rejects_it(unit, user_factory):
    from tests.support.planning import (
        _approved_foundation,
        _cycle,
        _revision,
        _strategic_content,
        _tactical_content,
    )
    from tests.support.planning_workspace import _grant_work_management
    from work.models import Task

    # covered_units is immutable once a cycle has plans, so the cycle must be built as
    # SELECTED_UNITS (covering `unit`) from the start rather than mutated afterwards.
    manager = user_factory(superuser=True)
    approver = user_factory(superuser=True)
    _grant_work_management(manager)
    cycle = _cycle(mode="CONSOLIDATED", manager=manager, approver=approver, unit=unit, suffix="SCOPE")
    foundation, need = _approved_foundation(cycle, manager, approver, unit)
    revision = _revision(cycle.plans.get(), foundation, manager)
    objective, indicator = _strategic_content(revision, manager)
    action, _budget, _risk = _tactical_content(revision, objective, need, manager)
    approve(revision, manager, approver)
    period = revision.monitoring_periods.order_by("period_start").first()
    review = m.PlanningManagementReview.objects.create(
        period=period,
        action=action,
        analysis="Eficácia insuficiente",
        has_deviation=True,
        disposition="CORRECT",
        rationale="Corrigir configuração",
        updated_by=manager,
    )
    # Strip the action's execution unit so the auto-created task has no unit, which
    # PlanningImprovement.clean() rejects since the cycle scope is not INSTITUTIONAL.
    m.PlanningAction.objects.filter(pk=action.pk).update(execution_unit=None)
    action.refresh_from_db()
    due_date = timezone.localdate() + timedelta(days=10)
    tasks_before = Task.objects.filter(assignee=approver).count()
    notifications_before = approver.notifications.count()

    improvement = pdca.create_improvement(
        actor=manager,
        review=review,
        description="Corrigir configuração e testar",
        owner=approver,
        due_date=due_date,
    )

    assert improvement.task_id is None
    assert Task.objects.filter(assignee=approver).count() == tasks_before
    assert approver.notifications.count() == notifications_before + 1
    assert not approver.notifications.filter(dedup_key__startswith="work:task:").exists()
    assert approver.notifications.filter(dedup_key=f"planning-improvement:{improvement.pk}").exists()


def test_create_improvement_falls_back_without_task_when_actor_lacks_task_rights(
    planning_case, catalog_factory, user_factory
):
    from work.models import Task

    manager, approver, revision, action, _, _, _ = commitment_case(planning_case, catalog_factory)
    monitor_role = AccessRole.objects.create(
        code="PDCA_MONITOR_NO_TASKS_TEST", name="Monitor sem gestão de tarefas"
    )
    _grant_legacy_capability(monitor_role, CapabilityCode.PLANNING_MONITOR)
    monitor = user_factory(role=None, username="pdca.monitor.no.tasks")
    RoleAssignment.objects.create(user=monitor, role=monitor_role, unit=None)
    # Team membership must be granted before the foundation leaves prep; it locks after.
    planning_cases.add_team_member(revision.plan.cycle, monitor)
    approve(revision, manager, approver)
    period = revision.monitoring_periods.order_by("period_start").first()
    review = m.PlanningManagementReview.objects.create(
        period=period,
        action=action,
        analysis="Eficácia insuficiente",
        has_deviation=True,
        disposition="CORRECT",
        rationale="Corrigir configuração",
        updated_by=manager,
    )
    due_date = timezone.localdate() + timedelta(days=10)
    tasks_before = Task.objects.filter(assignee=approver).count()
    notifications_before = approver.notifications.count()

    # ensure_cycle_monitor passes (team member + monitor capability) but create_task
    # itself requires TASKS_MANAGE, which this monitor lacks, so it raises PermissionDenied
    # internally; create_improvement must fall back to no task rather than propagate it.
    improvement = pdca.create_improvement(
        actor=monitor,
        review=review,
        description="Corrigir configuração e testar",
        owner=approver,
        due_date=due_date,
    )

    assert improvement.task_id is None
    assert Task.objects.filter(assignee=approver).count() == tasks_before
    assert approver.notifications.count() == notifications_before + 1
    assert not approver.notifications.filter(dedup_key__startswith="work:task:").exists()
    assert approver.notifications.filter(dedup_key=f"planning-improvement:{improvement.pk}").exists()


def test_create_improvement_rejects_an_explicit_task_outside_cycle_scope(unit, other_unit, user_factory):
    from tests.support.planning import (
        _approved_foundation,
        _cycle,
        _revision,
        _strategic_content,
        _tactical_content,
    )
    from tests.support.planning_workspace import _grant_work_management
    from work.services import create_task

    # Same non-institutional cycle shape as the auto-create regression above, built from
    # scratch because it must cover `unit` and stay a SELECTED_UNITS scope throughout.
    manager = user_factory(superuser=True)
    approver = user_factory(superuser=True)
    _grant_work_management(manager)
    cycle = _cycle(mode="CONSOLIDATED", manager=manager, approver=approver, unit=unit, suffix="PICKED")
    foundation, need = _approved_foundation(cycle, manager, approver, unit)
    revision = _revision(cycle.plans.get(), foundation, manager)
    objective, indicator = _strategic_content(revision, manager)
    action, _budget, _risk = _tactical_content(revision, objective, need, manager)
    approve(revision, manager, approver)
    period = revision.monitoring_periods.order_by("period_start").first()
    review = m.PlanningManagementReview.objects.create(
        period=period,
        action=action,
        analysis="Eficácia insuficiente",
        has_deviation=True,
        disposition="CORRECT",
        rationale="Corrigir configuração",
        updated_by=manager,
    )
    # A picked task whose unit is outside the cycle's covered units (`other_unit`, not `unit`).
    picked_task = create_task(
        actor=manager, title="Tarefa fora do escopo", assignee=approver, unit=other_unit
    )
    due_date = timezone.localdate() + timedelta(days=10)

    with pytest.raises(ValidationError, match="fora da abrangência"):
        pdca.create_improvement(
            actor=manager,
            review=review,
            description="Corrigir configuração e testar",
            owner=approver,
            due_date=due_date,
            task=picked_task,
        )

    assert not m.PlanningImprovement.objects.filter(review=review).exists()


def test_verify_improvement_rejects_owner_and_requires_task_done(planning_case, catalog_factory):
    from work.models import TaskStatus
    from work.services import transition_task

    manager, approver, revision, action, _, _, _ = commitment_case(planning_case, catalog_factory)
    # approver is not the cycle owner; make it a team member (before the plan revision
    # locks the foundation) so it can act as an independent verifier below
    # (ensure_cycle_monitor requires owner or team membership).
    planning_cases.add_team_member(revision.plan.cycle, approver)
    approve(revision, manager, approver)
    period = revision.monitoring_periods.order_by("period_start").first()
    review = m.PlanningManagementReview.objects.create(
        period=period,
        action=action,
        analysis="Eficácia insuficiente",
        has_deviation=True,
        disposition="CORRECT",
        rationale="Corrigir configuração",
        updated_by=manager,
    )
    improvement = pdca.create_improvement(
        actor=manager,
        review=review,
        description="Corrigir configuração e testar",
        owner=manager,
        due_date=timezone.localdate() + timedelta(days=10),
    )
    m.PlanningMonitoringPeriod.objects.filter(pk=period.pk).update(state="APPROVED")
    with pytest.raises(ValidationError, match="avaliador independente"):
        pdca.verify_improvement(
            actor=manager, improvement=improvement, verification="Reexecução comprovou eficácia"
        )
    with pytest.raises(ValidationError, match="Conclua a tarefa vinculada"):
        pdca.verify_improvement(
            actor=approver, improvement=improvement, verification="Reexecução comprovou eficácia"
        )
    from work.execution import link_execution

    link_execution(actor=manager, action=action, target=improvement.task, kind="tasks")
    transition_task(actor=manager, task=improvement.task, action="start")
    transition_task(actor=manager, task=improvement.task, action="done")
    improvement.task.refresh_from_db()
    assert improvement.task.status == TaskStatus.DONE
    pdca.verify_improvement(
        actor=approver, improvement=improvement, verification="Reexecução comprovou eficácia"
    )
    improvement.refresh_from_db()
    assert improvement.completed_at


def test_planning_pdca_web_and_api(planning_case, catalog_factory, client):
    manager, _, revision, _, baseline, item, commitment = commitment_case(planning_case, catalog_factory)
    client.force_login(manager)
    response = client.get(reverse("management:planning-pdca", args=[revision.pk]))
    assert response.status_code == 200
    assert "Copiar controles do catálogo SCF" in without_analysis_html(response.content.decode())
    response = client.get(
        reverse("management:planning-copy-controls", args=[revision.pk, baseline.pk]),
        {"q": item.control.code},
    )
    assert response.status_code == 200
    assert item.control.title in without_analysis_html(response.content.decode())
    response = client.post(
        f"/api/v1/management/planning/management-commitments/{commitment.pk}/copy-controls/",
        {"controls": [str(item.control_id)], "rationale": "Seleção do ciclo"},
        content_type="application/json",
    )
    assert response.status_code == 200, response.content
    response = client.get(f"/api/v1/management/planning/pdca/{revision.pk}/")
    assert response.status_code == 200, response.content
    assert response.json()["coverage"][0]["authorized"] is False


def test_external_audit_does_not_require_planning(user_factory):
    from compliance.services.diligences import create_external_audit_engagement
    from core.models import Role

    manager = user_factory(role=Role.COMPLIANCE_MANAGER)
    program = ComplianceProgram.objects.create(code="EXTERNO", name="Atendimento externo")
    from compliance.services.diligences import (
        create_external_audit_diligence,
        review_diligence_response,
        submit_diligence_response,
    )

    today = timezone.localdate()
    engagement = create_external_audit_engagement(
        program=program,
        actor=manager,
        reference="AUD-1",
        title="Fiscalização externa",
        audit_firm="Órgão de controle",
        scope="TI",
        starts_on=today,
    )
    diligence = create_external_audit_diligence(
        engagement=engagement,
        actor=manager,
        reference="DIL-1",
        title="Informações",
        request_text="Apresentar documentos",
        received_on=today,
        response_due_date=today + timedelta(days=10),
        owner=manager,
    )
    response = submit_diligence_response(diligence, manager, response_text="Documentação apresentada")
    reviewer = user_factory(role=Role.COMPLIANCE_MANAGER)
    response = review_diligence_response(response, reviewer, approve=True)
    assert response.status == "APPROVED"
    assert not BaselineRevision.objects.filter(program=program).exists()


def test_expired_urgency_blocks_new_tasks_but_allows_existing_work(planning_case, monkeypatch):
    from core.models import AccessRole, Capability
    from work.models import ProjectStatus, TaskStatus
    from work.planning import create_linked_project
    from work.services import create_task, transition_project, transition_task

    manager, approver, _, _, _, _, action = planning_case
    AccessRole.objects.get(code="PLANNING_WORK_MANAGER_TEST").capabilities.add(
        Capability.objects.get(code="portfolio.products.read")
    )
    today = timezone.localdate()
    action.products.add(
        m.Product.objects.create(
            name="Produto da entrega urgente",
            unit=action.execution_unit,
            owner=manager,
            description="Produto existente",
            purpose="Entrega urgente",
            expected_results="Continuidade",
        )
    )
    project = create_linked_project(
        actor=manager,
        action=action,
        code="URG-PROJECT",
        title="Iniciativa urgente",
        description="Entrega urgente",
        manager=manager,
        planned_start=today,
        planned_end=today + timedelta(days=20),
        products=list(action.products.all()),
    )
    authorization = pdca.request_authorization(
        actor=manager,
        action=action,
        justification="Necessidade imediata",
        scope="Entrega definida",
        regularize_by=today + timedelta(days=2),
    )
    pdca.decide_authorization(
        actor=approver,
        authorization=authorization,
        approve=True,
        reference="URG-2",
        evidence_url="https://atas.example.invalid/urgencia-2",
    )
    transition_project(actor=manager, project=project, target_status=ProjectStatus.ACTIVE)
    running = create_task(actor=manager, project=project, title="Em execução", assignee=manager)
    pending = create_task(actor=manager, project=project, title="Não iniciada", assignee=manager)
    transition_task(actor=manager, task=running, action="start")
    transition_task(actor=manager, task=running, action="block", justification="Dependência")
    transition_task(actor=manager, task=pending, action="block", justification="Aguardando início")
    monkeypatch.setattr(pdca.timezone, "localdate", lambda: today + timedelta(days=3))
    assert pdca.schedule_authorization_alerts() == 1
    transition_project(
        actor=manager, project=project, target_status=ProjectStatus.PAUSED, justification="Dependência"
    )
    transition_project(actor=manager, project=project, target_status=ProjectStatus.ACTIVE)
    for operation in ("start", "done"):
        with pytest.raises(ValidationError, match="autorização urgente"):
            transition_task(actor=manager, task=pending, action=operation)
    transition_task(actor=manager, task=running, action="start")
    transition_task(actor=manager, task=running, action="done")
    running.refresh_from_db()
    assert running.status == TaskStatus.DONE


def test_authorization_expiry_alert_notifies_each_recipient_individually(planning_case, monkeypatch):
    from core.models import Notification

    manager, approver, _, _, _, _, action = planning_case
    today = timezone.localdate()
    authorization = pdca.request_authorization(
        actor=manager,
        action=action,
        justification="Necessidade imediata",
        scope="Executar o compromisso definido",
        regularize_by=today + timedelta(days=2),
    )
    pdca.decide_authorization(
        actor=approver,
        authorization=authorization,
        approve=True,
        reference="URG-3",
        evidence_url="https://atas.example.invalid/urgencia-3",
    )
    monkeypatch.setattr(pdca.timezone, "localdate", lambda: today + timedelta(days=3))
    assert pdca.schedule_authorization_alerts() == 1
    # Cycle owner, action owner and requester all resolve to manager; recorder and chair to approver.
    # Both distinct recipients must land their own row, not share one dedup key.
    for recipient in (manager, approver):
        assert (
            Notification.objects.filter(
                recipient=recipient, dedup_key__startswith=f"planning-urgency-expired:{authorization.pk}:"
            ).count()
            == 1
        )


def test_authorization_request_notifies_and_tasks_the_recorder_decision_closes_it_lapse_expires_it(
    planning_case, monkeypatch
):
    from core.models import Notification
    from work.models import Task, TaskStatus

    manager, approver, _, _, _, _, action = planning_case
    today = timezone.localdate()
    due = today + timedelta(days=5)

    item = pdca.request_authorization(
        actor=manager,
        action=action,
        justification="Necessidade imediata",
        scope="Executar o compromisso definido",
        regularize_by=due,
    )
    # cycle.final_body has a single eligible recorder (the chair, approver) in this fixture.
    assert Notification.objects.filter(
        recipient=approver, dedup_key=f"planning-urgency-request:{item.pk}:{approver.pk}"
    ).exists()
    task = Task.objects.get(source_key=f"governance.planningexecutionauthorization:{item.pk}:grc-pending")
    assert task.assignee == approver
    assert task.due_date == due

    pdca.decide_authorization(
        actor=approver,
        authorization=item,
        approve=True,
        reference="URG-4",
        evidence_url="https://atas.example.invalid/urgencia-4",
    )
    task.refresh_from_db()
    assert task.status == TaskStatus.DONE

    lapsed = pdca.request_authorization(
        actor=manager,
        action=action,
        justification="Necessidade imediata",
        scope="Executar o compromisso definido",
        regularize_by=today + timedelta(days=2),
    )
    lapsed_task = Task.objects.get(
        source_key=f"governance.planningexecutionauthorization:{lapsed.pk}:grc-pending"
    )
    monkeypatch.setattr(pdca.timezone, "localdate", lambda: today + timedelta(days=3))
    pdca.schedule_authorization_alerts()
    lapsed.refresh_from_db()
    lapsed_task.refresh_from_db()
    assert lapsed.decision == "EXPIRED"
    assert lapsed_task.status == TaskStatus.DONE
    assert Notification.objects.filter(
        recipient=manager, dedup_key=f"planning-urgency-request-expired:{lapsed.pk}"
    ).exists()


def test_next_revision_receives_improvements_for_new_decision(planning_case, catalog_factory, client):
    from governance.services.planning import clone_annual_cycle

    manager, approver, revision, action, _, _, commitment = commitment_case(planning_case, catalog_factory)
    commitment.visibility = "RESTRICTED"
    commitment.save()
    approve(revision, manager, approver)
    snapshot = revision.snapshot
    period = revision.monitoring_periods.order_by("period_start").first()
    review = m.PlanningManagementReview.objects.create(
        period=period,
        action=action,
        analysis="Replanejar a implantação",
        has_deviation=True,
        disposition="REPLAN",
        rationale="Capacidade insuficiente",
        updated_by=manager,
    )
    improvement = m.PlanningImprovement.objects.create(
        review=review,
        description="Reavaliar recursos",
        owner=manager,
        due_date=timezone.localdate() + timedelta(days=60),
    )
    _, revisions = clone_annual_cycle(revision.plan.cycle, manager)
    next_revision = revisions[0]
    proposal = m.PlanningImprovementProposal.objects.get(plan_revision=next_revision)
    assert proposal.improvement_id == improvement.pk
    assert proposal.disposition == "PENDING"
    assert proposal.visibility == "RESTRICTED"
    assert next_revision.state == "DRAFT"
    assert any("Reavalie" in issue for issue in pdca.planning_issues(next_revision))
    assert not pdca.management_payload(next_revision, restricted=False)["previous_improvements"]
    with pytest.raises(ValidationError, match="destinação com justificativa"):
        proposal.delete()
    client.force_login(manager)
    delete_url = reverse("management:planning-content-delete", args=["improvement-proposal", proposal.pk])
    response = client.get(
        reverse("management:planning-cycle-detail", args=[revision.plan.cycle_id]),
        {"revision": str(next_revision.pk), "tab": "plan", "section": "actions"},
    )
    assert response.status_code == 200
    assert f'id="item-{proposal.pk}"' in without_analysis_html(response.content.decode())
    assert delete_url not in without_analysis_html(response.content.decode())
    response = client.post(delete_url)
    assert response.status_code == 302
    proposal.refresh_from_db()
    assert proposal.disposition == "PENDING"
    assert any("Reavalie" in issue for issue in pdca.planning_issues(next_revision))
    proposal.disposition = "INCLUDE"
    proposal.rationale = "Capacidade prevista na revisão"
    with pytest.raises(ValidationError, match="ação"):
        proposal.save()
    proposal.action = m.PlanningAction.objects.get(plan_revision=next_revision, code=action.code)
    proposal.save()
    assert not any("Reavalie" in issue for issue in pdca.planning_issues(next_revision))
    revision.refresh_from_db()
    assert revision.snapshot == snapshot
    action.refresh_from_db()
    assert pdca.action_authorized(action)


def test_commitment_scope_and_pdca_api_isolate_units(
    planning_case, catalog_factory, unit, user_factory, client
):
    from core.models import OrganizationUnit, Role
    from tests.support.planning import (
        _approved_foundation,
        _cycle,
        _revision,
        _strategic_content,
        _tactical_content,
    )

    manager, approver, _, _, _, _, commitment = commitment_case(planning_case, catalog_factory)
    cycle = _cycle(mode="CONSOLIDATED", manager=manager, approver=approver, unit=unit, suffix="SCOPED")
    foundation, need = _approved_foundation(cycle, manager, approver, unit)
    revision = _revision(cycle.plans.get(), foundation, manager)
    objective, indicator = _strategic_content(revision, manager)
    action, _, _ = _tactical_content(revision, objective, need, manager)
    commitment.plan_revision = revision
    commitment.action = action
    with pytest.raises(ValidationError, match="abrangência"):
        commitment.full_clean()
    another = OrganizationUnit.objects.create(code="OUTSIDE", name="Outra unidade")
    outsider = user_factory(role=Role.GOVERNANCE_MANAGER, unit=another)
    client.force_login(outsider)
    response = client.get(f"/api/v1/management/planning/pdca/{revision.pk}/")
    assert response.status_code == 404


def test_monitoring_requires_disposition_for_approved_nonconformity(planning_case, catalog_factory):
    from compliance.models import AssessmentState, ConformityResult, ControlAssessment

    manager, approver, revision, action, baseline, _, _ = commitment_case(planning_case, catalog_factory)
    approve(revision, manager, approver)
    activate_baseline(baseline, manager)
    today = timezone.localdate()
    prepare_procedures(baseline.program)
    campaign = start_campaign(
        program=baseline.program,
        name="Verificação PDCA",
        starts_on=today,
        due_date=today + timedelta(days=5),
        actor=manager,
    )
    period = revision.monitoring_periods.get(period_start__lte=today, period_end__gte=today)
    review = m.PlanningManagementReview.objects.create(
        period=period,
        action=action,
        analysis="Resultados em análise",
        disposition="KEEP",
        rationale="Monitorar a eficácia",
        updated_by=manager,
    )
    assessment = campaign.assessments.get()
    ControlAssessment.objects.filter(pk=assessment.pk).update(result=ConformityResult.NONCONFORMING)
    pdca.validate_monitoring(period)  # Provisional results do not imply an approved deviation.
    ControlAssessment.objects.filter(pk=assessment.pk).update(state=AssessmentState.APPROVED)
    with pytest.raises(ValidationError, match="resultados insatisfatórios"):
        pdca.validate_monitoring(period)
    review.has_deviation = True
    review.rationale = "Manter temporariamente, sob acompanhamento da instância"
    review.save()
    pdca.validate_monitoring(period)


def test_workspace_hides_commitments_of_restricted_actions(
    planning_case, catalog_factory, user_factory, client
):
    from core.models import Role
    from governance.services.planning import can_view_cycle

    manager, _, revision, action, _, _, commitment = commitment_case(planning_case, catalog_factory)
    viewer = user_factory(role=Role.GOVERNANCE_MANAGER)
    assert not can_view_cycle(viewer, revision.plan.cycle, restricted=True)
    url = reverse("management:planning-cycle-detail", args=[revision.plan.cycle_id])
    params = {"revision": str(revision.pk), "tab": "plan", "section": "actions"}
    marker = f'id="item-{commitment.pk}"'
    client.force_login(viewer)
    response = client.get(url, params)
    assert response.status_code == 200
    assert marker in without_analysis_html(response.content.decode())

    action.visibility = "RESTRICTED"
    action.save()
    response = client.get(url, params)
    assert response.status_code == 200
    assert marker not in without_analysis_html(response.content.decode())
    assert commitment.scope not in without_analysis_html(response.content.decode())

    client.force_login(manager)
    response = client.get(url, params)
    assert response.status_code == 200
    assert marker in without_analysis_html(response.content.decode())
    assert commitment.scope in without_analysis_html(response.content.decode())


@pytest.mark.parametrize("relation", ["governance_risks", "plan_risks"])
def test_urgent_authorization_requires_new_decision_for_added_risk(planning_case, relation):
    manager, approver, _, _, need, _, action = planning_case
    today = timezone.localdate()
    risk = m.GovernanceRisk.objects.create(
        code="URG-RISK",
        title="Risco a tratar",
        description="Novo risco operacional",
        category=m.ReferenceValue.objects.create(
            kind=m.ReferenceValueKind.RISK_CATEGORY, code="URG-RISK", label="Operacional"
        ),
        unit=need.unit,
        owner=manager,
        probability=3,
        impact=3,
        residual_probability=2,
        residual_impact=2,
        response="MITIGATE",
        treatment_plan="Implantar controles",
        next_review=today + timedelta(days=30),
    )

    def authorize():
        authorization = pdca.request_authorization(
            actor=manager,
            action=action,
            justification="Necessidade imediata",
            scope="Executar o compromisso definido",
            regularize_by=today + timedelta(days=5),
        )
        return pdca.decide_authorization(
            actor=approver,
            authorization=authorization,
            approve=True,
            reference="URG-RISK",
            evidence_url="https://atas.example.invalid/urgencia-risco",
        )

    authorize()
    assert pdca.action_authorized(action)
    if relation == "governance_risks":
        action.governance_risks.add(risk)
    else:
        planned_risk = action.plan_risks.get()
        planned_risk.linked_risk = risk
        planned_risk.save()
    with pytest.raises(ValidationError, match="autorização urgente"):
        pdca.require_risk(risk)

    authorization = authorize()
    assert authorization.snapshot["risks"] == [str(risk.pk)]
    assert pdca.require_risk(risk).pk == action.pk
    # The same risk linked through both paths does not expand the authorized scope.
    action.governance_risks.add(risk)
    planned_risk = action.plan_risks.get()
    planned_risk.linked_risk = risk
    planned_risk.save()
    assert pdca.require_risk(risk).pk == action.pk


@pytest.mark.parametrize("outcome", ["APPROVED", "RETURNED"])
@pytest.mark.parametrize("after_expiry", [False, True])
def test_monitoring_deliberates_frozen_evidence_after_operational_changes(
    planning_case, catalog_factory, outcome, after_expiry, monkeypatch, client
):
    from governance.services.planning import (
        decide_monitoring_period,
        monitoring_payload,
        set_planning_indicator_measurement,
        submit_monitoring_period,
    )

    manager, approver, revision, action, baseline, _, _ = commitment_case(planning_case, catalog_factory)
    approve(revision, manager, approver)
    activate_baseline(baseline, manager)
    today = timezone.localdate()
    prepare_procedures(baseline.program)
    campaign = start_campaign(
        program=baseline.program,
        name="Avaliações durante a deliberação",
        starts_on=today,
        due_date=today + timedelta(days=1),
        actor=manager,
    )
    period = revision.monitoring_periods.get(period_start__lte=today, period_end__gte=today)
    review = m.PlanningManagementReview.objects.create(
        period=period,
        action=action,
        analysis="Avaliações em andamento",
        disposition="KEEP",
        rationale="Continuar acompanhando os resultados",
        updated_by=manager,
    )
    improvement = m.PlanningImprovement.objects.create(
        review=review,
        description="Acompanhar a implantação",
        owner=manager,
        due_date=today + timedelta(days=10),
    )
    for objective in m.ICTStrategicObjectiveVersion.objects.filter(plan_revision=revision):
        m.PlanningObjectiveUpdate.objects.create(
            period=period,
            objective_version=objective,
            status="ACTIVE",
            progress_percent=25,
            narrative="Objetivo em andamento",
            deviation_reason="Resultados-chave ainda sem apuração no período",
            updated_by=manager,
        )
    update = m.PlanningActionUpdate.objects.create(
        period=period,
        action=action,
        status="ACTIVE",
        progress_percent=25,
        narrative="Ação em andamento",
        updated_by=manager,
    )
    for commitment in m.PlanningIndicatorCommitment.objects.filter(plan_revision=revision):
        set_planning_indicator_measurement(
            period,
            manager,
            commitment=commitment,
            actual_value=99,
            narrative="Indicador apurado no período",
        )
    if after_expiry:
        monkeypatch.setattr(timezone, "localdate", lambda: revision.end_date + timedelta(days=1))
        with pytest.raises(ValidationError, match="ação planejada"):
            pdca.require_indicator(commitment.indicator)
    submit_monitoring_period(period, manager, approver)
    period.refresh_from_db()
    frozen_snapshot = period.snapshot
    from work.services import create_task

    task = create_task(actor=manager, title="Acompanhar a implantação", assignee=manager)
    client.force_login(manager)
    improvement_url = reverse("planningimprovement-detail", args=[improvement.pk])
    response = client.patch(improvement_url, {"task": str(task.pk)}, content_type="application/json")
    assert response.status_code == 400
    improvement.refresh_from_db()
    assert improvement.task_id is None
    assessment = campaign.assessments.get()
    assessment.actual_maturity = 2
    assessment.save()
    assert pdca.monitoring_evidence(period) != frozen_snapshot["restricted"]["management_evidence"]
    for restricted, audience in [(True, "restricted"), (False, "internal")]:
        assert (
            monitoring_payload(period, restricted=restricted)["management_evidence"]
            == (frozen_snapshot[audience]["management_evidence"])
        )

    decision = {**_decision("PDCA-EVIDENCE"), "outcome": outcome}
    # Evidence may evolve, but changes to the report itself must still be rejected.
    m.PlanningActionUpdate.objects.filter(pk=update.pk).update(narrative="Alteração indevida")
    with pytest.raises(ValidationError, match="alterado após a submissão"):
        decide_monitoring_period(period, approver, **decision)
    m.PlanningActionUpdate.objects.filter(pk=update.pk).update(narrative=update.narrative)
    decide_monitoring_period(period, approver, **decision)
    period.refresh_from_db()
    assert period.state == outcome
    assert period.snapshot == frozen_snapshot
    response = client.patch(improvement_url, {"task": str(task.pk)}, content_type="application/json")
    assert response.status_code == 200
    improvement.refresh_from_db()
    assert improvement.task_id == task.pk
    if outcome == "RETURNED":
        submit_monitoring_period(period, manager, approver)
        period.refresh_from_db()
        assert period.snapshot["restricted"]["management_evidence"] == pdca.monitoring_evidence(period)
        assert period.snapshot != frozen_snapshot
    else:
        assert (
            monitoring_payload(period)["management_evidence"]
            == (frozen_snapshot["restricted"]["management_evidence"])
        )


def test_executive_planning_totals_match_cycle_lists(planning_case, client):
    manager, _, cycle, foundation, _, revision, _ = planning_case
    client.force_login(manager)
    m.PlanningFoundationRevision.objects.filter(pk=foundation.pk).update(state="INVENTORY_RETURNED")
    m.ICTPlanRevision.objects.filter(pk=revision.pk).update(state="REVIEW")
    response = client.get(institutional_url(reverse("management:management-overview")))
    metrics = _executive_metrics(response)
    assert metrics["Ciclos acessíveis"]["value"] == 1
    assert metrics["Ciclos que requerem atenção"]["value"] == 1
    assert metrics["Planos aprovados"]["value"] == 0
    for label in ["Ciclos acessíveis", "Ciclos que requerem atenção", "Planos aprovados"]:
        listing = client.get(institutional_url(metrics[label]["url"]))
        assert listing.context["page"].paginator.count == metrics[label]["value"]
    m.PlanningFoundationRevision.objects.filter(pk=foundation.pk).update(state="APPROVED")
    m.ICTPlanRevision.objects.filter(pk=revision.pk).update(
        state="APPROVED", next_review=timezone.localdate()
    )
    m.ICTPlan.objects.filter(pk=revision.plan_id).update(current_revision=revision)
    metrics = _executive_metrics(client.get(institutional_url(reverse("management:management-overview"))))
    assert metrics["Planos aprovados"]["value"] == metrics["Ciclos que requerem atenção"]["value"] == 1
    assert (
        client.get(institutional_url(metrics["Planos aprovados"]["url"])).context["page"].paginator.count == 1
    )
    m.ICTPlanRevision.objects.filter(pk=revision.pk).update(
        next_review=timezone.localdate() + timedelta(days=31)
    )
    assert (
        _executive_metrics(client.get(institutional_url(reverse("management:management-overview"))))[
            "Ciclos que requerem atenção"
        ]["value"]
        == 0
    )


def test_executive_pdca_groups_pending_work_and_earliest_deadline(planning_case, client):
    manager, _, _, _, _, revision, action = planning_case
    today = timezone.localdate()
    _dashboard_authorization(action, manager)
    _dashboard_authorization(action, manager, decision="APPROVED", days=-2)
    _dashboard_authorization(action, manager, decision="REJECTED", days=-10)
    # Seed the monitoring history directly; this test exercises aggregation, not approval gates.
    period = m.PlanningMonitoringPeriod(
        plan_revision=revision,
        period_start=today,
        period_end=today + timedelta(days=30),
        due_date=today + timedelta(days=35),
    )
    m.PlanningMonitoringPeriod.objects.bulk_create([period])
    review = m.PlanningManagementReview.objects.create(
        period=period,
        action=action,
        analysis="Acompanhamento",
        updated_by=manager,
    )
    for completed in [False, True]:
        improvement = m.PlanningImprovement.objects.create(
            review=review,
            description="Melhoria",
            owner=manager,
            due_date=today - timedelta(days=3),
        )
        if completed:
            m.PlanningImprovement.objects.filter(pk=improvement.pk).update(completed_at=timezone.now())
    client.force_login(manager)
    response = client.get(institutional_url(reverse("management:management-overview")))
    metrics = _executive_metrics(response)
    for label in ["Autorizações pendentes", "Regularizações de planejamento atrasadas", "Melhorias abertas"]:
        assert metrics[label]["value"] == 1
    priorities = [item for item in response.context["priorities"] if item["domain"] == "PDCA"]
    assert len(priorities) == 1
    assert len(response.context["priorities"]) <= 12
    assert priorities[0]["due_date"] == today - timedelta(days=3)
    assert priorities[0]["urgency"] == 0
    assert priorities[0]["url"] == reverse("management:planning-pdca", args=[revision.pk])
    assert client.get(institutional_url(priorities[0]["url"])).status_code == 200
    m.ICTPlanRevision.objects.filter(pk=revision.pk).update(state="APPROVED")
    metrics = _executive_metrics(client.get(institutional_url(reverse("management:management-overview"))))
    assert metrics["Regularizações de planejamento atrasadas"]["value"] == 0
    assert metrics["Melhorias abertas"]["value"] == 1
    m.ICTPlanRevision.objects.filter(pk=revision.pk).update(state="SUPERSEDED")
    response = client.get(institutional_url(reverse("management:management-overview")))
    assert all(
        _executive_metrics(response)[label]["value"] == 0
        for label in [
            "Autorizações pendentes",
            "Regularizações de planejamento atrasadas",
            "Melhorias abertas",
        ]
    )
    assert not any(item["domain"] == "PDCA" for item in response.context["priorities"])


@pytest.mark.parametrize("hidden_by", ["action", "annex", "commitment"])
def test_executive_pdca_does_not_disclose_restricted_work(
    planning_case, catalog_factory, user_factory, unit, client, hidden_by
):
    from core.models import Role

    manager, _, revision, action, _, _, commitment = commitment_case(planning_case, catalog_factory)
    viewer = user_factory(role=Role.VIEWER, unit=unit)
    _dashboard_authorization(action, manager)
    if hidden_by == "action":
        m.PlanningAction.objects.filter(pk=action.pk).update(visibility="RESTRICTED")
    elif hidden_by == "commitment":
        m.PlanningManagementCommitment.objects.filter(pk=commitment.pk).update(visibility="RESTRICTED")
    else:
        annex = m.PlanningAnnex.objects.create(
            plan_revision=revision,
            title="Anexo restrito",
            purpose="Detalhamento reservado",
            visibility="RESTRICTED",
        )
        m.PlanningAction.objects.filter(pk=action.pk).update(annex=annex)
    client.force_login(viewer)
    response = client.get(institutional_url(reverse("management:management-overview")))
    assert _executive_metrics(response)["Autorizações pendentes"]["value"] == 0
    assert not any(item["domain"] == "PDCA" for item in response.context["priorities"])
    client.force_login(manager)
    assert (
        _executive_metrics(client.get(institutional_url(reverse("management:management-overview"))))[
            "Autorizações pendentes"
        ]["value"]
        == 1
    )


def test_executive_planning_and_pdca_respect_selected_subtree_and_authorization(
    planning_case, unit, other_unit, client, user_factory
):
    from core.models import OrganizationUnit, Role
    from core.unit_scope import MANAGEMENT_UNIT_SCOPE_SESSION_KEY

    manager, _, cycle, _, _, _, action = planning_case
    parent = OrganizationUnit.objects.create(code="PARENT", name="Unidade superior")
    unit.parent = parent
    unit.save()
    m.PlanningCycle.objects.filter(pk=cycle.pk).update(scope="SELECTED_UNITS")
    # Re-scope the fixture without replaying the initialization workflow.
    cycle.covered_units.through.objects.create(planningcycle_id=cycle.pk, organizationunit_id=unit.pk)
    _dashboard_authorization(action, manager)
    client.force_login(manager)
    for selected, expected in [(parent, 1), (unit, 1), (other_unit, 0)]:
        session = client.session
        session[MANAGEMENT_UNIT_SCOPE_SESSION_KEY] = str(selected.pk)
        session.save()
        metrics = _executive_metrics(client.get(reverse("management:management-overview")))
        assert metrics["Ciclos acessíveis"]["value"] == expected
        assert metrics["Autorizações pendentes"]["value"] == expected
        assert client.get(metrics["Ciclos acessíveis"]["url"]).context["page"].paginator.count == expected
    outsider = user_factory(role=Role.VIEWER, unit=other_unit)
    client.force_login(outsider)
    metrics = _executive_metrics(client.get(reverse("management:management-overview")))
    assert metrics["Ciclos acessíveis"]["value"] == metrics["Autorizações pendentes"]["value"] == 0
