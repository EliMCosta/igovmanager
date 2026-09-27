from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

import pytest
from django.urls import reverse
from django.utils import timezone

from compliance.models import (
    AssessmentCampaign,
    AssessmentState,
    BaselineRevision,
    CampaignStatus,
    ComplianceProgram,
    ControlAssessment,
    ProgramControl,
    RequirementClass,
    SCFCatalogRelease,
    SCFControl,
    SCFDomain,
)
from core.models import Notification, Role, RoleAssignment
from governance.models import (
    IndicatorDirection,
    IndicatorMeasurement,
    IndicatorPeriodicity,
    ITProcess,
    Lifecycle,
    ObjectiveStatus,
    PerformanceIndicator,
    ReferenceValue,
    ReferenceValueKind,
    Service,
    ServiceType,
)
from governance.services.oversight import return_measurement, submit_measurement
from tests.support.planning_helpers import plan_execution as plan_execution
from tests.support.planning_helpers import planned_objective as planned_objective
from tests.support.work import deferred_responsibility_sync
from tests.support.work import grant_work_management as grant_work_management


def _select_unit(client, unit, *, next_url=None):
    return client.post(
        reverse("management:unit-scope-select"),
        {
            "unit": str(unit.pk),
            "next": next_url or reverse("management:task-list"),
        },
    )


def _objective(*, code, unit, owner, due_date, status=ObjectiveStatus.AT_RISK):
    today = timezone.localdate()
    return planned_objective(
        code=code,
        unit=unit,
        owner=owner,
        status=status,
        progress_percent=100 if status == ObjectiveStatus.ACHIEVED else 25,
        start_date=min(due_date, today) - timedelta(days=30),
        target_date=due_date,
    )


@pytest.mark.django_db
def test_task_list_requires_authentication_and_marks_dedicated_menu_active(client, unit, user_factory):
    url = reverse("management:task-list")
    assert client.get(url).status_code == 302

    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    grant_work_management(owner, unit=unit)
    client.force_login(owner)

    response = client.get(url)

    assert response.status_code == 200
    body = response.content.decode()
    assert (
        '<a class="active" aria-current="page" href="/manage/tasks/?scope_unit=all&amp;scope_mode=subtree&amp;scope_content=local">'
        in body
    )
    assert "Tarefas" in body

    _select_unit(client, unit)
    dashboard = client.get(reverse("management:governance-overview"))
    assert 'href="/manage/tasks/' in dashboard.content.decode()


@pytest.mark.django_db
def test_task_list_limits_assignments_and_filters_by_domain_and_authorized_unit(
    client, unit, other_unit, user_factory
):
    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    grant_work_management(owner, unit=unit)
    grant_work_management(owner, unit=other_unit)
    RoleAssignment.objects.create(user=owner, role=Role.GOVERNANCE_MANAGER, unit=other_unit)
    RoleAssignment.objects.create(user=owner, role=Role.SERVICE_ARCHITECT, unit=other_unit)
    unrelated = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    forbidden_unit = type(unit).objects.create(code="FIN", name="Finanças")
    today = timezone.localdate()
    mine = _objective(
        code="MINE",
        unit=unit,
        owner=owner,
        due_date=today - timedelta(days=1),
    )
    _objective(
        code="OTHER",
        unit=unit,
        owner=unrelated,
        due_date=today - timedelta(days=2),
    )
    _objective(
        code="DONE",
        unit=unit,
        owner=owner,
        due_date=today - timedelta(days=3),
        status=ObjectiveStatus.ACHIEVED,
    )
    category = ReferenceValue.objects.get(kind=ReferenceValueKind.PROCESS_CATEGORY, code="OPERATION")
    process = ITProcess.objects.create(
        code="REVIEW",
        name="Processo em revisão",
        description="Processo atribuído ao usuário.",
        purpose="Validar o filtro por domínio.",
        category=category,
        unit=other_unit,
        owner=owner,
        criticality="MEDIUM",
        lifecycle=Lifecycle.ACTIVE,
        inputs="Entradas.",
        outputs="Saídas.",
        next_review=today,
    )
    client.force_login(owner)

    response = client.get(reverse("management:task-list"))
    assert [item.title for item in response.context["page"]] == [
        f"{mine.code} · {mine.title}",
        f"{process.code} · {process.name}",
    ]
    assert {item.domain for item in response.context["page"]} == {
        "estrategia",
        "processos",
    }

    process_response = client.get(reverse("management:task-list"), {"domain": "processos"})
    assert [item.domain for item in process_response.context["page"]] == ["processos"]

    _select_unit(client, unit)
    unit_response = client.get(reverse("management:task-list"))
    assert {item.domain for item in unit_response.context["page"]} == {"estrategia", "processos"}
    local = client.get(reverse("management:task-list"), {"personal_unit": str(unit.pk)})
    assert [item.domain for item in local.context["page"]] == ["estrategia"]

    assert client.get(reverse("management:task-list"), {"domain": "desconhecido"}).status_code == 200
    assert _select_unit(client, forbidden_unit).status_code == 400


@pytest.mark.django_db
def test_task_list_orders_and_paginates_all_personal_items(client, unit, user_factory):
    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    grant_work_management(owner, unit=unit)
    today = timezone.localdate()
    with deferred_responsibility_sync(owner):
        for index in range(32):
            _objective(
                code=f"TASK-{index:02d}",
                unit=unit,
                owner=owner,
                due_date=today + timedelta(days=index + 1),
            )
    client.force_login(owner)
    _select_unit(client, unit)
    filters = {"domain": "estrategia"}

    first_page = client.get(reverse("management:task-list"), filters)

    assert first_page.context["page"].paginator.count == 32
    assert len(first_page.context["page"]) == 30
    assert first_page.context["page"][0].title.startswith("TASK-00")
    body = first_page.content.decode()
    assert "domain=estrategia" in body
    assert f"&amp;unit={unit.pk}" not in body
    assert f"?unit={unit.pk}" not in body
    assert "page=2" in body

    second_page = client.get(reverse("management:task-list"), {**filters, "page": 2})
    assert len(second_page.context["page"]) == 2
    assert second_page.context["page"][0].title.startswith("TASK-30")


@pytest.mark.django_db
def test_reading_notification_does_not_change_personal_tasks(client, unit, user_factory):
    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    grant_work_management(owner, unit=unit)
    _objective(
        code="PENDING",
        unit=unit,
        owner=owner,
        due_date=timezone.localdate() - timedelta(days=1),
    )
    notification = Notification.objects.create(
        recipient=owner,
        title="Aviso independente",
        message="Esta notificação não representa a conclusão da pendência.",
        dedup_key=f"independent-task-{owner.pk}",
    )
    client.force_login(owner)

    before = client.get(reverse("management:task-list"))
    assert before.context["page"].paginator.count == 1

    response = client.post(reverse("management:notification-read", args=[notification.pk]))
    assert response.status_code == 302
    notification.refresh_from_db()
    assert notification.read_at is not None

    after = client.get(reverse("management:task-list"))
    assert after.context["page"].paginator.count == 1


@pytest.mark.django_db
def test_notification_drawer_fragment_and_htmx_mark_as_read(client, unit, user_factory):
    owner = user_factory(role=Role.VIEWER, unit=unit)
    notification = Notification.objects.create(
        recipient=owner,
        title="Contrato prestes a vencer",
        message="O contrato encerra em 30 dias.",
        dedup_key=f"drawer-{owner.pk}",
    )
    client.force_login(owner)

    fragment = client.get(reverse("management:notification-list"), {"_fragment": "drawer"})
    assert fragment.status_code == 200
    body = fragment.content.decode()
    assert 'id="notification-drawer-list"' in body
    assert "Contrato prestes a vencer" in body
    assert "notification-entry is-unread" in body
    assert 'id="notification-pill-wrap"' in body
    assert ">1</span>" in body

    response = client.post(
        reverse("management:notification-read", args=[notification.pk]),
        HTTP_HX_REQUEST="true",
    )
    assert response.status_code == 200
    body = response.content.decode()
    notification.refresh_from_db()
    assert notification.read_at is not None
    assert "notification-entry is-unread" not in body
    assert 'id="notification-drawer-list"' in body
    # The out-of-band pill update clears the topbar badge.
    assert 'id="notification-pill-wrap" hx-swap-oob="innerHTML"></span>' in body

    fallback = client.post(reverse("management:notification-read", args=[notification.pk]))
    assert fallback.status_code == 302


@pytest.mark.django_db
def test_workflow_inbox_tracks_executor_reviewer_and_follower_without_notifications(
    client, unit, user_factory
):
    author = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    reviewer = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    grant_work_management(author, unit=unit)
    grant_work_management(reviewer, unit=unit)
    service = Service.objects.create(
        name="Serviço acompanhado pela caixa de entrada",
        service_type=ServiceType.BUSINESS,
        description="Serviço",
        unit=unit,
    )
    indicator = PerformanceIndicator.objects.create(
        code="INBOX-KPI",
        name="Indicador da caixa de entrada",
        description="Indicador",
        unit=unit,
        owner=author,
        service=service,
        management_level="OPERATIONAL",
        nature="OUTPUT",
        unit_of_measure=ReferenceValue.objects.get(
            kind=ReferenceValueKind.INDICATOR_UNIT,
            code="PERCENT",
        ),
        direction=IndicatorDirection.AT_LEAST,
        target_value=Decimal("95"),
        periodicity=IndicatorPeriodicity.MONTHLY,
        calculation_method="Apuração manual.",
    )
    plan_execution(indicator=indicator)
    measurement = IndicatorMeasurement.objects.create(
        indicator=indicator,
        period_start=timezone.localdate().replace(day=1),
        period_end=timezone.localdate(),
        actual_value=Decimal("96"),
        measured_by=author,
    )

    client.force_login(author)
    draft = client.get(
        reverse("management:task-list"),
        {"domain": "indicadores", "group": "execute"},
    )
    assert [item.description for item in draft.context["page"]] == ["Completar e enviar"]

    plan_execution(indicator=measurement.indicator)
    submit_measurement(measurement, author, reviewer)
    Notification.objects.all().delete()
    following = client.get(
        reverse("management:task-list"),
        {"domain": "indicadores", "group": "follow"},
    )
    assert following.context["page"].paginator.count == 1
    assert following.context["page"][0].description == "Revisar e decidir"

    client.force_login(reviewer)
    review = client.get(
        reverse("management:task-list"),
        {"domain": "indicadores", "group": "review"},
    )
    assert review.context["page"].paginator.count == 1
    assert review.context["page"][0].description == "Revisar e decidir"

    return_measurement(measurement, reviewer, reason="Documentar a fonte do indicador.")
    reviewer_after_return = client.get(
        reverse("management:task-list"),
        {"domain": "indicadores", "group": "review"},
    )
    assert reviewer_after_return.context["page"].paginator.count == 0
    client.force_login(author)
    returned = client.get(
        reverse("management:task-list"),
        {"domain": "indicadores", "group": "execute"},
    )
    assert returned.context["page"][0].description == "Corrigir e reenviar"


@pytest.mark.django_db
def test_compliance_tasks_are_visible_only_to_the_assigned_user(client, unit, user_factory):
    manager = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    executor = user_factory(role=Role.SERVICE_ARCHITECT, unit=unit)
    unrelated = user_factory(role=Role.SERVICE_ARCHITECT, unit=unit)
    grant_work_management(executor, unit=unit)
    grant_work_management(unrelated, unit=unit)
    RoleAssignment.objects.create(user=executor, role=Role.GOVERNANCE_MANAGER, unit=unit)
    RoleAssignment.objects.create(user=unrelated, role=Role.GOVERNANCE_MANAGER, unit=unit)
    release = SCFCatalogRelease.objects.create(
        version="tasks-1",
        source_hash="a" * 64,
        source_name="scf.csv",
        imported_by=manager,
        summary={},
    )
    domain = SCFDomain.objects.create(release=release, code="GOV", name="Governança")
    control = SCFControl.objects.create(
        release=release,
        domain=domain,
        code="GOV-01",
        source_domain_name="Governance",
        title="Controle atribuído",
        description="Validar visibilidade da pendência.",
        weight=5,
        content_hash="b" * 64,
    )
    program = ComplianceProgram.objects.create(code="TASKS", name="Programa", unit=unit)
    baseline = BaselineRevision.objects.create(
        program=program,
        release=release,
        revision=1,
        created_by=manager,
    )
    program_control = ProgramControl.objects.create(
        baseline=baseline,
        control=control,
        classification=RequirementClass.MCR,
    )
    campaign = AssessmentCampaign.objects.create(
        program=program,
        baseline=baseline,
        name="Campanha ativa",
        starts_on=timezone.localdate(),
        due_date=timezone.localdate() + timedelta(days=60),
        status=CampaignStatus.ACTIVE,
        created_by=manager,
    )
    assessment = ControlAssessment.objects.create(
        campaign=campaign,
        program_control=program_control,
        executor=executor,
        due_date=campaign.due_date,
        state=AssessmentState.DRAFT,
    )

    client.force_login(executor)
    assigned_response = client.get(reverse("management:task-list"), {"domain": "conformidade"})
    assert [item.source_url for item in assigned_response.context["page"]] == [
        reverse("compliance:assessment-detail", args=[assessment.pk])
    ]

    client.force_login(unrelated)
    unrelated_response = client.get(reverse("management:task-list"), {"domain": "conformidade"})
    assert unrelated_response.context["page"].paginator.count == 0
