from datetime import timedelta

import pytest
from django.core.exceptions import PermissionDenied, ValidationError
from django.http import Http404
from django.urls import reverse
from django.utils import timezone

from core.access_control import granular_codes_for_capability
from core.models import AccessRole, Capability, CapabilityCode, RoleAssignment
from governance.models import (
    PlanningBudgetItem,
    PlanningNeed,
    PlanningNeedAlignment,
    PlanningNeedCampaign,
    PlanningPersonnelAction,
)
from governance.services.planning import (
    close_need_campaign,
    consolidate_need_campaign,
    decide_plan_revision,
    ensure_need_alignment_editor,
    ensure_need_campaign_collecting,
    plan_content_issues,
    set_need_disposition,
    submit_need,
    submit_plan_revision,
    triage_need,
)
from tests.test_planning import (
    _approved_foundation,
    _cycle,
    _decision,
    _revision,
    _strategic_content,
    _tactical_content,
)
from work.models import PlanningActionProjectLink
from work.planning import create_linked_project, link_project


def _grant_work_management(user) -> None:
    role, _ = AccessRole.objects.get_or_create(
        code="PLANNING_WORK_MANAGER_TEST",
        defaults={"name": "Gestor de execução do planejamento"},
    )
    role.capabilities.add(
        *Capability.objects.filter(
            code__in={
                *granular_codes_for_capability(CapabilityCode.PROJECTS_MANAGE),
                *granular_codes_for_capability(CapabilityCode.TASKS_MANAGE),
            }
        )
    )
    RoleAssignment.objects.get_or_create(user=user, role=role, unit=None)


@pytest.fixture
def planning_case(unit, user_factory):
    from governance.models import PlanningTemplate

    PlanningTemplate.objects.get_or_create(
        code="SISP", defaults={"name": "SISP — PETI/PDTI", "is_default": True}
    )
    manager = user_factory(superuser=True)
    approver = user_factory(superuser=True)
    _grant_work_management(manager)
    manager.set_unusable_password()
    manager.save(update_fields=["password"])
    approver.set_unusable_password()
    approver.save(update_fields=["password"])
    cycle = _cycle(mode="CONSOLIDATED", manager=manager, approver=approver)
    foundation, need = _approved_foundation(cycle, manager, approver, unit)
    revision = _revision(cycle.plans.get(), foundation, manager)
    objective, indicator = _strategic_content(revision, manager)
    action, budget, risk = _tactical_content(revision, objective, indicator, need, manager)
    return manager, approver, cycle, foundation, need, revision, action


@pytest.mark.django_db
def test_collection_closes_with_drafts_and_triage_continues(planning_case):
    manager, _, _, foundation, need, _, _ = planning_case
    # Reconstruct a collecting campaign for this transition test without replaying unrelated gates.
    type(foundation).objects.filter(pk=foundation.pk).update(state="DIAGNOSIS_DRAFT")
    campaign = need.campaign
    PlanningNeedCampaign.objects.filter(pk=campaign.pk).update(state="OPEN")
    campaign.refresh_from_db()
    draft = PlanningNeed.objects.create(
        campaign=campaign,
        code="DRAFT",
        unit=need.unit,
        requester=manager,
        category=need.category,
        title="Não enviada",
        description="Descrição",
        justification="Justificativa",
        expected_outcome="Resultado",
    )
    sent = PlanningNeed.objects.create(
        campaign=campaign,
        code="SENT",
        unit=need.unit,
        requester=manager,
        category=need.category,
        title="Enviada sem OEI",
        description="Descrição",
        justification="Justificativa",
        expected_outcome="Resultado",
    )
    submit_need(sent, manager)
    sent.refresh_from_db()
    assert sent.state == "SUBMITTED"
    first_submission = sent.submitted_at
    close_need_campaign(campaign, manager)
    campaign.refresh_from_db()
    with pytest.raises(ValidationError):
        ensure_need_campaign_collecting(campaign, need=draft)
    with pytest.raises(ValidationError, match="pendentes"):
        consolidate_need_campaign(campaign, manager)
    sent.refresh_from_db()
    ensure_need_alignment_editor(manager, sent)
    source = need.institutional_alignments.first()
    PlanningNeedAlignment.objects.create(
        need=sent,
        institutional_objective_version=source.institutional_objective_version,
        rationale="Contribuição institucional",
    )
    triage_need(sent, manager, outcome="RETURNED", reason="Completar benefício")
    sent.refresh_from_db()
    ensure_need_campaign_collecting(campaign, need=sent)
    submit_need(sent, manager)
    triage_need(sent, manager, outcome="ACCEPTED")
    sent.refresh_from_db()
    assert sent.submitted_at == first_submission
    from core.models import Notification

    assert (
        Notification.objects.filter(dedup_key__startswith=f"planning-need-submitted:{sent.pk}:").count() == 2
    )
    draft.refresh_from_db()
    assert draft.state == "DRAFT"


@pytest.mark.django_db
def test_dispositions_resource_declarations_and_frozen_snapshot(planning_case):
    manager, approver, _, _, need, revision, action = planning_case
    set_need_disposition(revision, need, manager, state="PENDING")
    assert any("destinação" in x for x in plan_content_issues(revision))
    with pytest.raises(ValidationError, match="Justifique"):
        set_need_disposition(revision, need, manager, state="DEFERRED")
    set_need_disposition(revision, need, manager, state="DEFERRED", reason="Sem capacidade neste exercício")
    assert any("adiada" in x for x in plan_content_issues(revision))
    set_need_disposition(revision, need, manager, state="INCLUDED")
    PlanningPersonnelAction.objects.filter(plan_revision=revision).delete()
    PlanningBudgetItem.objects.filter(plan_revision=revision).delete()
    revision.no_personnel_reason = "Equipe existente suficiente"
    revision.no_budget_reason = "Execução com recursos existentes"
    revision.save()
    assert plan_content_issues(revision) == []
    submit_plan_revision(revision, manager, approver)
    decide_plan_revision(revision, approver, **_decision("ATA-WORKSPACE"))
    revision.refresh_from_db()
    assert revision.snapshot["restricted"]["need_dispositions"][0]["state"] == "INCLUDED"
    assert (
        revision.snapshot["restricted"]["resource_declarations"]["personnel"] == revision.no_personnel_reason
    )
    with pytest.raises(ValidationError):
        set_need_disposition(revision, need, manager, state="DEFERRED", reason="Mudança posterior")
    revision.no_budget_reason = "Alteração indevida"
    with pytest.raises(ValidationError):
        revision.save()


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("foundation_state", "revision_state", "phase", "label"),
    [
        ("PREPARATION_DRAFT", "DRAFT", "preparation", "Preparação"),
        ("PREPARATION_REVIEW", "DRAFT", "preparation", "Preparação"),
        ("PREPARATION_RETURNED", "DRAFT", "preparation", "Preparação"),
        ("DIAGNOSIS_DRAFT", "DRAFT", "needs", "Necessidades"),
        ("INVENTORY_REVIEW", "DRAFT", "needs", "Necessidades"),
        ("INVENTORY_RETURNED", "DRAFT", "needs", "Necessidades"),
        ("READY", "DRAFT", "plan", "Plano"),
        ("READY", "REVIEW", "plan", "Plano"),
        ("READY", "RETURNED", "plan", "Plano"),
        ("READY", "APPROVED", "execution", "Acompanhamento"),
    ],
)
def test_workspace_opens_current_phase_and_keeps_it_bold(
    client, planning_case, foundation_state, revision_state, phase, label
):
    manager, _, cycle, foundation, _, revision, _ = planning_case
    type(foundation).objects.filter(pk=foundation.pk).update(state=foundation_state)
    type(revision).objects.filter(pk=revision.pk).update(state=revision_state)
    if revision_state == "APPROVED":
        type(revision.plan).objects.filter(pk=revision.plan_id).update(current_revision=revision)
    client.force_login(manager)
    url = reverse("management:planning-cycle-detail", args=[cycle.pk])
    for params in ({}, {"revision": revision.pk}, {"tab": "overview"}):
        response = client.get(url, params)
        assert response.status_code == 200
        assert response.context["tab"] == params.get("tab", phase)
        assert f"<strong>{label}</strong>" in response.content.decode()


@pytest.mark.django_db
def test_workspace_six_tabs_and_every_content_group_is_reachable(client, planning_case):
    manager, _, cycle, _, _, revision, action = planning_case
    client.force_login(manager)
    for tab in ("overview", "preparation", "needs", "execution", "versions"):
        result = client.get(
            reverse("management:planning-cycle-detail", args=[cycle.pk]),
            {"tab": tab, "revision": revision.pk},
        )
        assert result.status_code == 200
        assert len(result.context["phase_links"]) == 6
        assert result.context["revision"].pk == revision.pk
    for section in ("strategy", "actions", "resources", "approvals"):
        result = client.get(
            reverse("management:planning-cycle-detail", args=[cycle.pk]),
            {"tab": "plan", "section": section, "revision": revision.pk},
        )
        assert result.status_code == 200
        if section == "actions":
            assert "Projetos e execução" in result.content.decode()
    response = client.get(
        reverse("management:planning-content-create", args=["acao", revision.pk]), {"goal": action.goal_id}
    )
    assert str(response.context["form"]["goal"].value()) == str(action.goal_id)


@pytest.mark.django_db
def test_disposition_form_limits_needs_and_rejects_out_of_scope_posts(client, planning_case):
    manager, approver, _, _, need, revision, _ = planning_case
    other_cycle = _cycle(mode="CONSOLIDATED", manager=manager, approver=approver, suffix="OTHER")
    _, other_need = _approved_foundation(other_cycle, manager, approver, need.unit)
    PlanningNeed.objects.filter(pk=other_need.pk).update(visibility="RESTRICTED")
    draft = PlanningNeed.objects.create(
        campaign=need.campaign,
        unit=need.unit,
        requester=manager,
        code="UNSUBMITTED",
        category=need.category,
        title="Ainda não enviada",
        description="Descrição",
        justification="Justificativa",
        expected_outcome="Resultado",
    )
    client.force_login(manager)
    endpoint = reverse("management:planning-content-create", args=["destinacao", revision.pk])
    response = client.get(endpoint)
    assert response.status_code == 200
    assert list(response.context["form"].fields["need"].queryset) == [need]
    for invalid_need in (other_need, draft):
        response = client.post(
            endpoint,
            {"need": invalid_need.pk, "state": "INCLUDED", "visibility": "INTERNAL", "sort_order": 100},
        )
        assert response.status_code == 200
        assert "need" in response.context["form"].errors
        assert not invalid_need.dispositions.filter(plan_revision=revision).exists()


@pytest.mark.django_db
def test_content_need_choices_hide_restricted_needs(planning_case, user_factory, rf):
    from django.forms import modelform_factory

    from governance.management_views.planning import _limit_planning_content_form
    from governance.models import PlanningAction, PlanningNeedDisposition

    _, _, _, _, need, revision, _ = planning_case
    PlanningNeed.objects.filter(pk=need.pk).update(visibility="RESTRICTED")
    request = rf.get("/")
    request.user = user_factory(role=None)
    for model, field in ((PlanningNeedDisposition, "need"), (PlanningAction, "needs")):
        form = modelform_factory(model, fields=[field])()
        _limit_planning_content_form(form, revision, "plan_revision", request)
        assert not form.fields[field].queryset.exists()


@pytest.mark.django_db
def test_default_legacy_workspace_preserves_approved_foundation(client, planning_case):
    manager, _, cycle, foundation, _, revision, _ = planning_case
    type(revision).objects.filter(pk=revision.pk).update(origin="LEGACY", state="APPROVED", foundation=None)
    type(revision.plan).objects.filter(pk=revision.plan_id).update(current_revision=revision)
    client.force_login(manager)
    endpoint = reverse("management:planning-cycle-detail", args=[cycle.pk])
    response = client.get(endpoint, {"tab": "overview"})
    assert response.status_code == 200
    assert response.context["foundation"] == foundation
    assert (
        reverse("management:planning-plan-revision-create", args=[revision.plan_id])
        in response.content.decode()
    )
    assert "Iniciar preparação" not in response.content.decode()
    # Explicit historical selection must not attach a newer foundation to the legacy document.
    response = client.get(endpoint, {"tab": "overview", "revision": revision.pk})
    assert response.status_code == 200
    assert response.context["foundation"] is None


@pytest.mark.django_db
def test_linked_projects_are_operational_idempotent_and_scope_checked(client, planning_case, user_factory):
    manager, approver, _, _, _, revision, action = planning_case
    submit_plan_revision(revision, manager, approver)
    decide_plan_revision(revision, approver, **_decision("ATA-LINK"))
    revision.refresh_from_db()
    snapshot = revision.snapshot
    project = create_linked_project(
        actor=manager,
        action=action,
        code="EXEC",
        title=action.title,
        description=action.description,
        manager=manager,
        planned_start=action.planned_start,
        planned_end=action.planned_end,
    )
    link_project(actor=manager, action=action, project=project)
    assert PlanningActionProjectLink.objects.filter(action=action, project=project).count() == 1
    revision.refresh_from_db()
    assert revision.snapshot == snapshot
    outsider = user_factory(role=None)
    with pytest.raises((PermissionDenied, Http404)):
        link_project(actor=outsider, action=action, project=project)
    client.force_login(manager)
    assert client.get(reverse("management:planning-action-projects", args=[action.pk])).status_code == 200
    assert (
        client.get(reverse("management:planning-action-project-create", args=[action.pk])).status_code == 200
    )
    assert (
        "Vínculos com o planejamento"
        in client.get(reverse("management:project-detail", args=[project.pk])).content.decode()
    )
    link_project(actor=manager, action=action, project=project, remove=True)
    assert not PlanningActionProjectLink.objects.filter(action=action).exists()


@pytest.mark.django_db
def test_monitoring_lists_pending_items_and_edits_existing_updates(client, planning_case):
    manager, approver, _, _, _, revision, action = planning_case
    submit_plan_revision(revision, manager, approver)
    decide_plan_revision(revision, approver, **_decision("ATA-MONITOR"))
    period = revision.monitoring_periods.first()
    client.force_login(manager)
    result = client.get(reverse("management:planning-monitoring-detail", args=[period.pk]))
    assert result.status_code == 200
    assert "Atualização pendente" in result.content.decode()
    assert len(result.context["monitoring_groups"]) == 5
    url = reverse("management:planning-monitoring-update-create", args=[period.pk, "action"])
    result = client.get(url, {"target": action.pk})
    assert str(result.context["form"]["action"].value()) == str(action.pk)


@pytest.mark.django_db(transaction=True)
def test_project_link_concurrency_is_idempotent(planning_case):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from django.contrib.auth import get_user_model
    from django.db import close_old_connections, connection

    if connection.vendor != "postgresql":
        pytest.skip("Locks concorrentes exigem PostgreSQL.")
    manager, _, _, _, _, _, action = planning_case
    project = create_linked_project(
        actor=manager,
        action=action,
        code="RACE",
        title="Execução concorrente",
        description="Projeto",
        manager=manager,
        planned_start=action.planned_start,
        planned_end=action.planned_end,
    )
    link_project(actor=manager, action=action, project=project, remove=True)
    barrier = Barrier(2)

    def connect():
        close_old_connections()
        try:
            actor = get_user_model().objects.get(pk=manager.pk)
            barrier.wait(timeout=10)
            link_project(actor=actor, action=action, project=project)
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(connect) for _ in range(2)]
        for future in futures:
            future.result(timeout=20)
    assert PlanningActionProjectLink.objects.filter(action=action, project=project).count() == 1


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("mode", ["CONSOLIDATED", "SEPARATE"])
def test_browser_planning_complete_journey(mode, planning_case, live_server, client, tmp_path):
    import json
    import os
    import subprocess
    from pathlib import Path

    if os.environ.get("GOVTIC_PLANNING_BROWSER") != "1":
        pytest.skip("Ative GOVTIC_PLANNING_BROWSER=1 para o navegador em Podman.")
    from governance.models import ICTPlanRevision, PlanningCycle
    from governance.services.planning import generate_plan_artifacts

    manager, approver, source_cycle, foundation, _, source_revision, source_action = planning_case
    client.force_login(manager)
    manager_session = client.session.session_key
    from django.test import Client

    approver_client = Client()
    approver_client.force_login(approver)
    approver_session = approver_client.session.session_key
    from governance.models import PlanningGuidingDocument

    document_source = PlanningGuidingDocument.objects.get(foundation=foundation)
    today = timezone.localdate()
    payload = {
        "base": live_server.url,
        "managerSession": manager_session,
        "approverSession": approver_session,
        "manager": str(manager.pk),
        "approver": str(approver.pk),
        "body": str(source_cycle.final_body_id),
        "template": str(source_cycle.template_id),
        "source": str(document_source.document_revision_id),
        "oei": str(document_source.document_revision.institutional_objective_versions.first().pk),
        "indicator": str(source_revision.planningindicatorcommitments.first().indicator_id),
        "unit": str(foundation.need_campaign.needs.first().unit_id),
        "today": today.isoformat(),
        "collectionEnd": (today + timedelta(days=30)).isoformat(),
        "review": (today + timedelta(days=300)).isoformat(),
        "end": (today + timedelta(days=1095)).isoformat(),
        "code": "BROWSER-" + mode,
        "mode": mode,
        "createCycleUrl": reverse("management:planning-cycle-create"),
        "mobileEditUrl": reverse(
            "management:planning-content-edit", args=["acao", source_revision.pk, source_action.pk]
        ),
    }
    root = Path(__file__).resolve().parents[1]
    artifacts = Path(os.environ.get("GOVTIC_TEST_ARTIFACTS", root / "test-results")) / (
        "planning-workspace-" + mode.lower()
    )
    artifacts.mkdir(parents=True, exist_ok=True)
    command = [
        "podman",
        "run",
        "--rm",
        "-i",
        "--security-opt",
        "label=disable",
        "--network",
        "host",
        "-v",
        f"{root}:/app:ro",
        "-v",
        f"{artifacts}:/artifacts",
        "-w",
        "/app",
        "-e",
        "NODE_PATH=/work/node_modules",
        os.environ.get("GOVTIC_PLAYWRIGHT_IMAGE", "localhost/govtic-playwright:1.62.1"),
        "node",
        "acceptance/planning-workspace.browser.cjs",
    ]
    result = subprocess.run(command, input=json.dumps(payload), text=True, capture_output=True, timeout=300)
    assert result.returncode == 0, result.stdout + result.stderr
    cycle = PlanningCycle.objects.get(code=payload["code"])
    approved = ICTPlanRevision.objects.get(
        plan__cycle=cycle, plan__kind="PDTI" if mode == "SEPARATE" else "CONSOLIDATED"
    )
    assert approved.state == "APPROVED"
    assert approved.monitoring_periods.filter(state="APPROVED").exists()
    generate_plan_artifacts(approved)
    payload.update(
        stage="publication",
        publicationPlan=str(approved.plan_id),
        historyUrl=reverse("management:planning-cycle-detail", args=[cycle.pk]) + "?tab=versions",
    )
    result = subprocess.run(command, input=json.dumps(payload), text=True, capture_output=True, timeout=90)
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.django_db
def test_api_disposition_validation_and_project_links(planning_case):
    from rest_framework.test import APIClient

    from governance.models import PlanningNeedDisposition

    manager, _, _, _, need, revision, action = planning_case
    api = APIClient()
    api.force_authenticate(manager)
    disposition = PlanningNeedDisposition.objects.get(plan_revision=revision, need=need)
    endpoint = f"/api/v1/governanca/planejamento/destinacoes/{disposition.pk}/"
    assert api.patch(endpoint, {"state": "DEFERRED", "reason": ""}, format="json").status_code == 400
    assert (
        api.patch(endpoint, {"state": "DEFERRED", "reason": "Aguardar capacidade"}, format="json").status_code
        == 200
    )
    creation = api.post(
        f"/api/v1/governanca/planejamento/acoes/{action.pk}/criar-projeto/",
        {
            "code": "API-EXEC",
            "title": action.title,
            "description": action.description,
            "manager": manager.pk,
            "planned_start": action.planned_start.isoformat(),
            "planned_end": action.planned_end.isoformat(),
        },
        format="json",
    )
    assert creation.status_code == 201, creation.data
    links = f"/api/v1/governanca/planejamento/acoes/{action.pk}/projetos/"
    assert len(api.get(links).data) == 1
    assert api.post(links, {"project": creation.data["id"]}, format="json").status_code == 200
    assert PlanningActionProjectLink.objects.filter(action=action).count() == 1


@pytest.mark.django_db
def test_annual_revision_carries_deferred_needs_and_explicit_project_reuse(planning_case):
    from governance.models import PlanningAction, PlanningNeedDisposition
    from governance.services.planning import clone_annual_cycle

    manager, approver, cycle, foundation, need, revision, action = planning_case
    # A second accepted need can stay in the portfolio without becoming an execution commitment.
    deferred = PlanningNeed.objects.create(
        campaign=need.campaign,
        unit=need.unit,
        requester=manager,
        code="NEXT",
        category=need.category,
        title="Próximo exercício",
        description="Necessidade válida",
        justification="Benefício futuro",
        expected_outcome="Resultado",
    )
    PlanningNeedAlignment.objects.bulk_create(
        [
            PlanningNeedAlignment(
                need=deferred,
                institutional_objective_version=need.institutional_alignments.first().institutional_objective_version,
                rationale="Continuidade",
            )
        ]
    )
    PlanningNeed.objects.filter(pk=deferred.pk).update(state="ACCEPTED")
    deferred.refresh_from_db()
    set_need_disposition(
        revision, deferred, manager, state="DEFERRED", reason="Reavaliar no próximo exercício"
    )
    PlanningPersonnelAction.objects.filter(plan_revision=revision).delete()
    revision.no_personnel_reason = "Equipe atual suficiente"
    revision.save()
    project = create_linked_project(
        actor=manager,
        action=action,
        code="ANNUAL",
        title=action.title,
        description=action.description,
        manager=manager,
        planned_start=action.planned_start,
        planned_end=action.planned_end,
    )
    submit_plan_revision(revision, manager, approver)
    decide_plan_revision(revision, approver, **_decision("ANUAL"))
    revision.refresh_from_db()
    frozen_hash = revision.content_hash
    _, revisions = clone_annual_cycle(cycle, manager)
    successor = revisions[0]
    decision = PlanningNeedDisposition.objects.get(plan_revision=successor, need__code="NEXT")
    assert decision.state == "DEFERRED"
    assert decision.reason == "Reavaliar no próximo exercício"
    assert successor.no_personnel_reason == "Equipe atual suficiente"
    next_action = PlanningAction.objects.get(plan_revision=successor, predecessor_action=action)
    assert not PlanningActionProjectLink.objects.filter(action=next_action).exists()
    link_project(actor=manager, action=next_action, project=project)
    assert PlanningActionProjectLink.objects.filter(project=project).count() == 2
    action.title = "Alteração com objeto desatualizado"
    with pytest.raises(ValidationError, match="não pode ser alterado"):
        action.save()
    revision.refresh_from_db()
    assert revision.content_hash == frozen_hash


@pytest.mark.django_db
def test_project_link_rejects_outside_cycle_units_and_restricted_action(unit, other_unit, user_factory):
    from core.models import Role
    from work.planning import action_for_user
    from work.services import create_project

    manager = user_factory(superuser=True)
    approver = user_factory(superuser=True)
    _grant_work_management(manager)
    cycle = _cycle(mode="CONSOLIDATED", manager=manager, approver=approver, unit=unit)
    foundation, need = _approved_foundation(cycle, manager, approver, unit)
    revision = _revision(cycle.plans.get(), foundation, manager)
    objective, indicator = _strategic_content(revision, manager)
    action, _, _ = _tactical_content(revision, objective, indicator, need, manager)
    outside = create_project(
        actor=manager,
        code="OUTSIDE",
        title="Outro escopo",
        description="Projeto",
        unit=other_unit,
        manager=manager,
        planned_start=action.planned_start,
        planned_end=action.planned_end,
    )
    with pytest.raises(PermissionDenied):
        link_project(actor=manager, action=action, project=outside)
    viewer = user_factory(role=Role.VIEWER, unit=need.unit)
    action.visibility = "RESTRICTED"
    action.save()
    with pytest.raises((PermissionDenied, Http404)):
        action_for_user(viewer, action.pk)


@pytest.mark.django_db(transaction=True)
def test_collection_close_and_submission_serialize(planning_case):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from django.db import close_old_connections, connection

    if connection.vendor != "postgresql":
        pytest.skip("Transições concorrentes exigem PostgreSQL.")
    manager, _, _, foundation, need, _, _ = planning_case
    type(foundation).objects.filter(pk=foundation.pk).update(state="DIAGNOSIS_DRAFT")
    campaign = need.campaign
    PlanningNeedCampaign.objects.filter(pk=campaign.pk).update(state="OPEN")
    pending = PlanningNeed.objects.create(
        campaign=campaign,
        unit=need.unit,
        requester=manager,
        code="RACE-SEND",
        category=need.category,
        title="Envio concorrente",
        description="Descrição",
        justification="Justificativa",
        expected_outcome="Resultado",
    )
    barrier = Barrier(2)

    def perform(operation):
        close_old_connections()
        try:
            barrier.wait(timeout=10)
            try:
                operation()
                return "ok"
            except ValidationError:
                return "closed"
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=2) as pool:
        sending = pool.submit(perform, lambda: submit_need(pending, manager))
        closing = pool.submit(perform, lambda: close_need_campaign(campaign, manager))
        outcome = sending.result(timeout=20)
        assert closing.result(timeout=20) == "ok"
    pending.refresh_from_db()
    campaign.refresh_from_db()
    assert campaign.state == "CLOSED"
    assert pending.state == ("SUBMITTED" if outcome == "ok" else "DRAFT")


@pytest.mark.django_db
def test_diagnosis_sections_and_review_sources_preserve_context(client, planning_case):
    from governance.models import PlanningFoundationSection, PlanningTemplateSection

    manager, _, cycle, foundation, _, revision, _ = planning_case
    type(foundation).objects.filter(pk=foundation.pk).update(state="DIAGNOSIS_DRAFT")
    section = PlanningTemplateSection.objects.create(
        template=cycle.template, code="DIAG-TEXT", title="Levantamento complementar", phase="DIAGNOSIS"
    )
    client.force_login(manager)
    endpoint = (
        reverse("management:planning-content-create", args=["secao-base", foundation.pk]) + "?phase=diagnosis"
    )
    form_page = client.get(endpoint)
    assert list(form_page.context["form"].fields["template_section"].queryset) == [section]
    response = client.post(
        endpoint,
        {
            "template_section": section.pk,
            "title": "Diagnóstico complementar",
            "body": "Situação dos serviços",
            "visibility": "PUBLIC",
            "sort_order": 100,
        },
    )
    assert response.status_code == 302
    assert "tab=needs" in response.url
    assert str(foundation.pk) in response.url
    item = PlanningFoundationSection.objects.get(foundation=foundation, template_section=section)
    response = client.get(response.url)
    assert item.title in response.content.decode()
    source = foundation.planningguidingdocuments.first()
    source_page = client.get(
        reverse("management:guiding-document-detail", args=[source.document_revision.document_id]),
        {"revision": source.document_revision_id},
    )
    assert source_page.context["selected_revision"].pk == source.document_revision_id
    assert len(source_page.context["revisions"]) == 1


@pytest.mark.django_db
def test_decision_file_download_requires_full_cycle_access(
    client, planning_case, user_factory, tmp_path, settings
):
    from django.core.files.uploadedfile import SimpleUploadedFile

    from governance.models import PlanningDecision

    manager, approver, _, foundation, _, _, _ = planning_case
    settings.MEDIA_ROOT = tmp_path
    decision = PlanningDecision.objects.create(
        foundation=foundation,
        gate="WORK_PLAN",
        body=foundation.cycle.preparation_body,
        outcome="APPROVED",
        reference="EVIDENCIA",
        decided_on=timezone.localdate(),
        opinion="Aprovação registrada",
        submitted_by=manager,
        recorded_by=approver,
        snapshot_hash="abc",
        evidence=SimpleUploadedFile("ata.pdf", b"%PDF-1.4\nconteudo"),
        evidence_name="ata.pdf",
    )
    url = reverse("management:planning-decision-evidence", args=[decision.pk])
    client.force_login(manager)
    response = client.get(url)
    assert response.status_code == 200
    assert response["Cache-Control"] == "private, no-store"
    assert b"".join(response.streaming_content).startswith(b"%PDF")
    outsider = user_factory(role=None)
    client.force_login(outsider)
    assert client.get(url).status_code == 403
