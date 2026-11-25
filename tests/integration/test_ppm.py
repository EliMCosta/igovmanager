from datetime import timedelta

import pytest
from django.core.exceptions import PermissionDenied, ValidationError
from django.urls import reverse
from django.utils import timezone
from django.utils.formats import date_format
from django.utils.translation import override

from core.access_control import granular_codes_for_capability
from core.models import AccessRole, AuditEvent, Capability, CapabilityCode
from tests.support.client import without_analysis
from work.models import ExecutiveReport, ManagementMembership, Project, Task
from work.ppm_queries import ManagementData, dashboard_data
from work.ppm_services import add_relation, associate, dissociate, publish_report, save_group
from work.services import create_project

pytestmark = pytest.mark.django_db


@pytest.fixture
def ppm(user_factory):
    role = AccessRole.objects.create(code="PPM_TEST", name="PPM manager")
    role.capabilities.add(
        *Capability.objects.filter(
            code__in={
                code
                for capability in (
                    CapabilityCode.PROJECTS_MANAGE,
                    CapabilityCode.TASKS_MANAGE,
                    CapabilityCode.PROGRAMS_MANAGE,
                    CapabilityCode.MANAGEMENT_PORTFOLIOS_MANAGE,
                )
                for code in granular_codes_for_capability(capability)
            }
        )
    )
    actor = user_factory(role=role)
    today = timezone.localdate()
    values = dict(
        title="Integrated management",
        description="Description",
        manager=actor,
        planned_start=today,
        planned_end=today + timedelta(days=90),
    )
    project = create_project(actor=actor, code="PPM-P1", **values)
    program = save_group(
        actor=actor, kind="program", values={**values, "code": "PPM-G1", "objective": "Objective"}
    )
    portfolio = save_group(
        actor=actor, kind="portfolio", values={**values, "code": "PPM-F1", "objective": "Objective"}
    )
    return actor, project, program, portfolio, values, role


def test_shared_projects_are_counted_once(ppm):
    actor, project, program, portfolio, values, _ = ppm
    second = save_group(
        actor=actor, kind="program", values={**values, "code": "PPM-G2", "objective": "Objective"}
    )
    for parent, child in [
        (program, project),
        (second, project),
        (portfolio, program),
        (portfolio, second),
        (portfolio, project),
    ]:
        associate(actor=actor, parent=parent, child=child)
    data = ManagementData(actor)
    assert data.project_ids(portfolio) == {project.pk}
    assert data.row(portfolio)["metrics"]["projects"] == 1
    assert data.row(project)["shared"]
    with pytest.raises(ValidationError):
        associate(actor=actor, parent=program, child=project)
    with pytest.raises(ValidationError):
        associate(actor=actor, parent=program, child=second)


def test_ungrouped_page_rows_include_projects_with_programs_on_other_pages(ppm):
    from core.list_filters import PAGE_SIZE
    from work.models import Program

    actor, project, program, _, values, _ = ppm
    Program.objects.bulk_create(
        [
            Program(**values, code=f"FIRST-{index:03d}", objective="Objective", created_by=actor)
            for index in range(PAGE_SIZE)
        ]
    )
    associate(actor=actor, parent=program, child=project)
    _, _, page, groups, data = dashboard_data(actor, {})
    assert page.object_list == [project.pk]
    assert groups.paginator.num_pages == 2
    assert data["summary"]["projects"] == 1
    assert [row["id"] for row in data["rows"] if row["kind"] == "project"] == [str(project.pk)]

    _, _, _, _, data = dashboard_data(actor, {"groups": 2})
    [program_row] = data["rows"]
    assert program_row["id"] == str(program.pk)
    assert [row["id"] for row in program_row["children"]] == [str(project.pk)]


def test_dependencies_cycles_membership_and_alerts(ppm):
    actor, project, program, portfolio, values, _ = ppm
    second = create_project(actor=actor, code="PPM-P2", **values)
    add_relation(actor=actor, source=project, target=second, kind="DEPENDS", justification="Required")
    assert project.status == "PLANNED"
    assert project.planned_end == values["planned_end"]
    for source, target in [(second, project), (project, project)]:
        with pytest.raises(ValidationError):
            add_relation(actor=actor, source=source, target=target, kind="DEPENDS", justification="Cycle")
    associate(actor=actor, parent=program, child=project)
    with pytest.raises(ValidationError):
        add_relation(actor=actor, source=program, target=project, kind="DEPENDS", justification="Invalid")
    add_relation(
        actor=actor, source=program, target=second, kind="DEPENDS", justification="External delivery"
    )
    with pytest.raises(ValidationError):
        associate(actor=actor, parent=program, child=second)
    data = ManagementData(actor)
    assert all(row["pending"] and row["conflict"] for row in data.relations)
    Project.objects.filter(pk=second.pk).update(status="CANCELLED")
    assert all(row["review"] for row in ManagementData(actor).relations)


def test_related_is_symmetric_and_audited(ppm):
    actor, project, program, _, _, _ = ppm
    relation = add_relation(
        actor=actor, source=project, target=program, kind="RELATED", justification="Integration"
    )
    with pytest.raises(ValidationError):
        add_relation(actor=actor, source=program, target=project, kind="RELATED", justification="Duplicate")
    assert AuditEvent.objects.filter(object_id=str(relation.pk), actor=actor).exists()


def test_reports_immutable_and_do_not_change_status_note(ppm):
    actor, project, program, portfolio, _, _ = ppm
    for subject in [project, program, portfolio]:
        report = publish_report(actor=actor, subject=subject, comment="Delivery validated", health="ON_TRACK")
        with pytest.raises(ValidationError):
            report.save()
        with pytest.raises(ValidationError):
            report.delete()
    publish_report(
        actor=actor,
        subject=project,
        comment="Waiting for supplier",
        health="ATTENTION",
        next_steps="Meeting",
    )
    project.refresh_from_db()
    assert project.status_note == ""
    assert ManagementData(actor).row(project)["report"]["comment"] == "Waiting for supplier"
    with pytest.raises(ValidationError):
        publish_report(actor=actor, subject=project, comment="   ", health="ON_TRACK")


def test_deliveries_use_rollup_and_exclude_cancelled(ppm):
    actor, project, _, _, _, _ = ppm
    delivery = project.tasks.get()
    Task.objects.create(
        project=project,
        parent=delivery,
        title="Completed activity",
        structure_type="ACTIVITY",
        status="DONE",
        assignee=actor,
        created_by=actor,
    )
    Task.objects.create(
        project=project,
        parent=delivery,
        title="Cancelled activity",
        structure_type="ACTIVITY",
        status="CANCELLED",
        assignee=actor,
        created_by=actor,
    )
    Task.objects.create(
        project=project,
        title="Cancelled delivery",
        structure_type="PACKAGE",
        status="CANCELLED",
        assignee=actor,
        created_by=actor,
    )
    metrics = ManagementData(actor).row(project)["metrics"]
    assert metrics["deliveries_done"] == metrics["deliveries_total"] == 1
    assert metrics["tasks_done"] == metrics["tasks_total"] == 1
    assert metrics["progress"] == 100


def test_empty_groups_and_empty_delivery(ppm):
    actor, project, program, portfolio, _, _ = ppm
    data = ManagementData(actor)
    assert data.row(program)["metrics"]["progress"] is None
    assert data.row(portfolio)["metrics"]["deliveries_total"] == 0
    assert data.row(project)["metrics"]["deliveries_total"] == 1
    assert data.row(project)["metrics"]["deliveries_done"] == 0


@pytest.mark.parametrize(
    "status,task_status,end_days,task_days,expected",
    [
        ("ACTIVE", "DONE", 7, None, "ON_TRACK"),
        ("ACTIVE", "TODO", 7, None, "ATTENTION"),
        ("ACTIVE", "BLOCKED", 30, None, "ATTENTION"),
        ("ACTIVE", "DONE", -1, None, "OVERDUE"),
        ("ACTIVE", "TODO", 30, -1, "OVERDUE"),
        ("ACTIVE", "DONE", 30, -1, "ON_TRACK"),
        ("COMPLETED", "DONE", -1, -1, "COMPLETED"),
        ("CANCELLED", "CANCELLED", -1, -1, "CANCELLED"),
    ],
)
def test_project_list_health_filter_matches_display(
    ppm, client, status, task_status, end_days, task_days, expected
):
    actor, project, _, _, _, _ = ppm
    today = timezone.localdate()
    Project.objects.filter(pk=project.pk).update(
        status=status, planned_start=today - timedelta(days=30), planned_end=today + timedelta(days=end_days)
    )
    project.refresh_from_db()
    Task.objects.create(
        project=project,
        parent=project.tasks.get(),
        title="Health regression activity",
        structure_type="ACTIVITY",
        status=task_status,
        due_date=today + timedelta(days=task_days) if task_days is not None else None,
        assignee=actor,
        created_by=actor,
    )
    assert project.health == expected
    # Late and Warning always say why; on-track and closed projects need no reason.
    assert bool(project.health_signal()[1]) == (expected in {"ATTENTION", "OVERDUE"})
    assert ManagementData(actor).project_metrics[project.pk]["automatic_health"] == expected
    client.force_login(actor)
    for health in ("ON_TRACK", "ATTENTION", "OVERDUE", "ACTION_REQUIRED"):
        response = client.get(
            reverse("management:project-list"), {"status": status, "automatic_health": health}
        )
        assert response.status_code == 200
        matches = expected in {"ATTENTION", "OVERDUE"} if health == "ACTION_REQUIRED" else expected == health
        assert [record.pk for record in response.context["page"]] == ([project.pk] if matches else [])
        if matches:
            assert response.context["page"][0].health == expected


def test_portfolio_project_search_has_one_visible_apply_action(ppm, client):
    actor, project, _, _, _, _ = ppm
    Project.objects.filter(pk=project.pk).update(status="ACTIVE")
    client.force_login(actor)
    response = client.get(reverse("management:project-list"), {"q": project.code, "view": "list"})
    assert response.status_code == 200
    assert response.context["filter_form"] is not None
    assert [record.pk for record in response.context["page"]] == [project.pk]
    form = response.text.split('class="filter-toolbar mb-4"', 1)[1].split("</form>", 1)[0]
    search = form.index('class="filter-search"')
    apply = form.index('class="ui-button ui-button-primary filter-apply"')
    filters = form.index('class="filter-options"')
    assert search < apply < filters
    assert form.count('class="ui-button ui-button-primary filter-apply"') == 1
    assert 'name="view" value="list"' in form
    assert 'name="page"' not in form


@pytest.mark.parametrize("kind", ["products", "services"])
def test_project_description_search_respects_portfolio_ownership(
    ppm, client, user_factory, unit, other_unit, kind
):
    from governance.models import Product, Service, ServiceType
    from work.permissions import can_view_project_detail

    actor, project, _, _, _, role = ppm
    owner = user_factory(role=role)
    summary_reader = user_factory(role=role)
    outside_reader = user_factory(role=role, unit=other_unit)
    Project.objects.filter(pk=project.pk).update(status="ACTIVE", description="unique-description-search")
    project.refresh_from_db()
    values = {"name": "Linked resource", "description": "Resource description", "unit": unit, "owner": owner}
    resource = (
        Product.objects.create(**values, purpose="Purpose", expected_results="Results")
        if kind == "products"
        else Service.objects.create(**values, service_type=ServiceType.BUSINESS)
    )
    getattr(project, kind).add(resource)
    assert can_view_project_detail(owner, project)
    for reader, expected in ((owner, [project.pk]), (summary_reader, []), (outside_reader, [])):
        client.force_login(reader)
        response = client.get(reverse("management:project-list"), {"q": "unique-description-search"})
        assert response.status_code == 200
        assert [record.pk for record in response.context["page"]] == expected
    resource.owner = actor
    resource.save(update_fields=["owner"])
    client.force_login(owner)
    response = client.get(reverse("management:project-list"), {"q": "unique-description-search"})
    assert not response.context["page"].object_list
    response = client.get(reverse("management:project-list"), {"q": project.code})
    assert [record.pk for record in response.context["page"]] == [project.pk]


def test_scope_summary_does_not_grant_task_access(ppm, user_factory, unit, other_unit):
    actor, project, program, portfolio, values, role = ppm
    reader = user_factory(role=role)
    publish_report(actor=actor, subject=project, comment="Public report for the summary", health="ON_TRACK")
    Task.objects.filter(project=project).update(title="ENTREGA_RESTRITA")
    data = ManagementData(reader)
    assert data.row(project)["report"]["comment"] == "Public report for the summary"
    gantt = data.gantt_rows([data.row(project)])
    assert len(gantt) == 1
    assert "ENTREGA_RESTRITA" not in str(gantt)
    with pytest.raises(PermissionDenied):
        publish_report(actor=reader, subject=project, comment="Not authorized", health="ON_TRACK")
    restricted_reader = user_factory(role=role, unit=other_unit)
    assert not ManagementData(restricted_reader).objects["project"]


def test_association_removal_preserves_history(ppm):
    actor, project, program, _, _, _ = ppm
    membership = associate(actor=actor, parent=program, child=project)
    pk = membership.pk
    dissociate(actor=actor, membership=membership)
    assert not ManagementMembership.objects.filter(pk=pk).exists()
    assert AuditEvent.objects.filter(object_id=str(pk), action="DELETE", actor=actor).exists()


def test_dashboard_and_forms(ppm, client):
    actor, project, program, portfolio, values, _ = ppm
    client.force_login(actor)
    associate(actor=actor, parent=program, child=project)
    associate(actor=actor, parent=portfolio, child=program)
    overview = reverse("management:ppm-dashboard")
    response = client.get(overview, {"view": "gantt", "health": "ATTENTION"})
    assert response.status_code == 302
    assert (
        without_analysis(response.url)
        == f"{reverse('management:project-list')}?view=gantt&report_health=ATTENTION"
    )
    for path in [
        reverse("management:ppm-detail", args=["program", program.pk]),
        reverse("management:ppm-detail", args=["portfolio", portfolio.pk]),
        reverse("management:ppm-detail", args=["project", project.pk]),
    ]:
        for mode in ["list", "gantt"]:
            response = client.get(path, {"view": mode})
            assert response.status_code == 200
            assert b"Integrated management" in response.content
    response = client.get(
        reverse("management:project-list"),
        {"status": "PLANNED", "program": program.pk},
    )
    assert response.status_code == 200
    assert [record.pk for record in response.context["page"]] == [project.pk]
    assert b"PPM-G1" in response.content and b"PPM-F1" in response.content
    assert b"Relations and dependencies" not in response.content
    gantt = client.get(
        reverse("management:project-list"),
        {"status": "PLANNED", "program": program.pk, "view": "gantt"},
    )
    assert gantt.status_code == 200
    assert b'"code": "PPM-P1"' in gantt.content
    report_url = reverse("management:ppm-action", args=["project", project.pk, "report"])
    assert client.get(report_url).status_code == 405
    assert client.post(report_url, {"comment": "New report", "health": "CRITICAL"}).status_code == 302
    assert ExecutiveReport.objects.filter(project=project).count() == 1
    response = client.post(
        reverse("management:ppm-create", args=["program"]),
        {**values, "code": "NEW", "objective": "Objective", "manager": actor.pk, "status": "PLANNED"},
    )
    assert response.status_code == 302, (
        response.context["form"].errors if response.context else response.content
    )
    response = client.get(
        reverse("management:ppm-dashboard"),
        {"start": "2026-12-31", "end": "2026-01-01"},
        follow=True,
    )
    assert response.status_code == 400


def test_api_services_and_no_delete(ppm, client):
    actor, project, program, portfolio, values, _ = ppm
    client.force_login(actor)
    url = f"/api/v1/portfolio/portfolio-management/program/{program.pk}/"
    response = client.post(
        url + "associations/",
        {"child_kind": "project", "child_id": str(project.pk)},
        content_type="application/json",
    )
    assert response.status_code == 201, response.content
    response = client.post(
        f"/api/v1/portfolio/projects/{project.pk}/status-reports/",
        {"comment": "API", "health": "ON_TRACK"},
        content_type="application/json",
    )
    assert response.status_code == 201, response.content
    assert client.get(url + "executive-summary/").json()["summary"]["projects"] == 1
    assert client.get("/api/v1/portfolio/portfolio-management/gantt/").status_code == 200
    assert client.delete(url).status_code == 405
    response = client.patch(url, {"status": "ACTIVE"}, content_type="application/json")
    assert response.status_code == 200, response.content
    assert client.get("/api/v1/portfolio/portfolio-management/", {"start": "invalid"}).status_code == 400


def test_filters_preserve_scope_and_unique_counts(ppm):
    actor, project, program, portfolio, _, _ = ppm
    associate(actor=actor, parent=program, child=project)
    associate(actor=actor, parent=portfolio, child=program)
    from django.http import QueryDict

    params = QueryDict(f"portfolio={portfolio.pk}&program={program.pk}&q=PPM&view=gantt")
    result = dashboard_data(actor, params)[-1]
    assert result["summary"]["projects"] == 1
    assert result["rows"][0]["children"][0]["id"] == str(project.pk)
    assert dashboard_data(actor, QueryDict("unassigned=on"))[-1]["summary"]["projects"] == 0


@pytest.mark.postgres
@pytest.mark.django_db(transaction=True)
def test_concurrent_opposite_dependencies_cannot_create_cycle(ppm):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from django.db import close_old_connections, connection

    if connection.vendor != "postgresql":
        pytest.skip("Graph serialization uses a PostgreSQL transactional lock.")
    actor, project, program, _, _, _ = ppm
    barrier = Barrier(2)

    def write(source, target):
        close_old_connections()
        try:
            barrier.wait(timeout=10)
            try:
                add_relation(
                    actor=actor, source=source, target=target, kind="DEPENDS", justification="Concurrency"
                )
                return "created"
            except ValidationError:
                return "cycle"
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=2) as executor:
        first = executor.submit(write, project, program)
        second = executor.submit(write, program, project)
        assert sorted([first.result(timeout=20), second.result(timeout=20)]) == ["created", "cycle"]


def test_api_does_not_expose_hidden_relations_or_grant_permissions(ppm, user_factory, other_unit, client):
    actor, project, program, portfolio, values, role = ppm
    hidden = create_project(actor=actor, code="HIDDEN-PPM", unit=other_unit, **values)
    add_relation(
        actor=actor, source=project, target=hidden, kind="DEPENDS", justification="HIDDEN_JUSTIFICATION"
    )
    from core.models import OrganizationUnit

    unit = OrganizationUnit.objects.create(code="PPM-UNIT", name="PPM unit")
    Project.objects.filter(pk=project.pk).update(unit=unit)
    reader = user_factory(role=role, unit=unit)
    client.force_login(reader)
    response = client.get("/api/v1/portfolio/portfolio-management/")
    assert response.status_code == 200
    assert "HIDDEN" not in response.content.decode()
    assert response.json()["summary"]["projects"] == 1
    assert response.json()["relations"] == []
    assert client.get(f"/api/v1/portfolio/projects/{hidden.pk}/status-reports/").status_code == 404
    assert (
        client.post(
            f"/api/v1/portfolio/projects/{project.pk}/status-reports/",
            {"comment": "Denied", "health": "ON_TRACK"},
            content_type="application/json",
        ).status_code
        == 403
    )


def test_report_pagination_and_unique_field_ids(ppm, client):
    actor, project, _, _, _, _ = ppm
    from core.list_filters import PAGE_SIZE

    for number in range(PAGE_SIZE + 1):
        publish_report(actor=actor, subject=project, comment=f"History {number}", health="ON_TRACK")
    client.force_login(actor)
    url = reverse("management:ppm-detail", args=["project", project.pk])
    response = client.get(url, {"reports": 2})
    assert len(response.context["reports"]) == 1
    assert response.context["reports"][0]["comment"] == "History 0"
    assert response.content.count(b'id="id_health"') == 0  # No collection filter in an individual project.
    assert response.content.count(b'id="report_health"') == 1


def test_consolidated_queries_do_not_grow_per_project(ppm, django_assert_num_queries):
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    actor, _, _, _, values, _ = ppm
    with CaptureQueriesContext(connection) as baseline:
        ManagementData(actor)
    for number in range(6):
        create_project(actor=actor, code=f"BATCH-{number}", **values)
    with CaptureQueriesContext(connection) as larger:
        ManagementData(actor)
    assert len(larger) <= len(baseline) + 2


def test_milestone_with_restricted_parent_has_valid_gantt_parent(ppm):
    actor, project, _, _, values, _ = ppm
    delivery = project.tasks.get()
    milestone = Task.objects.create(
        project=project,
        parent=delivery,
        title="Visible milestone",
        structure_type="MILESTONE",
        assignee=actor,
        created_by=actor,
        start_date=values["planned_end"],
        due_date=values["planned_end"],
    )
    data = ManagementData(actor)
    data.visible_task_ids = {milestone.pk}
    rows = data.gantt_rows([data.row(project)])
    marker = next(row for row in rows if row["kind"] == "milestone")
    assert marker["parent"] == f"project:{project.pk}"
    assert marker["parent"] != marker["key"]


def test_relation_api_and_unsupported_subject_types(ppm, client):
    actor, project, program, portfolio, _, _ = ppm
    client.force_login(actor)
    response = client.post(
        f"/api/v1/portfolio/projects/{project.pk}/management-relationships/",
        {
            "target_kind": "program",
            "target_id": str(program.pk),
            "kind": "RELATED",
            "justification": "Management integration",
        },
        content_type="application/json",
    )
    assert response.status_code == 201, response.content
    response = client.get(
        f"/api/v1/portfolio/portfolio-management/program/{program.pk}/management-relationships/"
    )
    assert len(response.json()) == 1
    assert (
        client.get(
            f"/api/v1/portfolio/portfolio-management/portfolio/{portfolio.pk}/management-relationships/"
        ).status_code
        == 404
    )
    assert client.get(reverse("management:ppm-detail", args=["invalid", project.pk])).status_code == 404


def test_gantt_period_crop_keeps_original_dates(ppm):
    actor, project, _, _, values, _ = ppm
    data = ManagementData(actor)
    start = values["planned_start"] + timedelta(days=10)
    end = values["planned_end"] - timedelta(days=10)
    row = data.gantt_rows([data.row(project)], start, end)[0]
    assert row["start"] == start.isoformat()
    assert row["end"] == end.isoformat()
    assert row["original_start"] == values["planned_start"].isoformat()
    assert row["original_end"] == values["planned_end"].isoformat()


def test_gantt_delivery_always_precedes_its_milestones(ppm):
    actor, project, _, _, values, _ = ppm
    delivery = project.tasks.get()
    Task.objects.create(
        project=project,
        parent=delivery,
        title="Milestone",
        structure_type="MILESTONE",
        assignee=actor,
        created_by=actor,
        position=0,
        start_date=values["planned_end"],
        due_date=values["planned_end"],
    )
    delivery.position = 100
    delivery.save()
    data = ManagementData(actor)
    rows = data.gantt_rows([data.row(project)])
    assert [row["kind"] for row in rows] == ["project", "delivery", "milestone"]


def test_group_defaults_and_automatic_code(ppm, client):
    actor, _, _, _, values, _ = ppm
    client.force_login(actor)
    url = reverse("management:ppm-create", args=["program"])
    response = client.get(url)
    assert response.context["form"].initial["manager"] == actor.pk
    assert not response.context["form"].fields["code"].required
    group = save_group(
        actor=actor,
        kind="program",
        values={
            key: value for key, value in {**values, "objective": "Objective"}.items() if key != "manager"
        },
    )
    assert group.code.startswith("PRG-")
    assert group.manager == actor
    response = client.post(
        url, {**values, "manager": actor.pk, "objective": "Objective", "status": "PLANNED"}
    )
    assert response.status_code == 302, response.context["form"].errors


def test_save_group_refuses_invalid_status_transition(ppm):
    actor, _, program, portfolio, _, _ = ppm
    assert program.status == "PLANNED"
    with pytest.raises(ValidationError):
        save_group(actor=actor, kind="program", instance=program, values={"status": "COMPLETED"})
    program.refresh_from_db()
    assert program.status == "PLANNED"
    updated = save_group(actor=actor, kind="portfolio", instance=portfolio, values={"status": "ACTIVE"})
    assert updated.status == "ACTIVE"


def test_context_creation_prefills_and_links_atomically(ppm, client, user_factory):
    actor, project, _, portfolio, values, role = ppm
    client.force_login(actor)
    url = reverse("management:ppm-create", args=["program"]) + f"?context=project:{project.pk}"
    response = client.get(url)
    assert response.context["form"].initial["planned_end"] == project.planned_end
    response = client.post(
        url,
        {**values, "manager": actor.pk, "objective": "Objective", "status": "PLANNED", "link_context": "on"},
    )
    assert response.status_code == 302
    assert ManagementMembership.objects.filter(project=project, program__code__startswith="PRG-").exists()
    reader = user_factory(role=role)
    from work.models import Program

    before = Program.objects.count()
    with pytest.raises(PermissionDenied):
        save_group(
            actor=reader,
            kind="program",
            values={**values, "code": "ROLLED-BACK", "objective": "Objective"},
            context=portfolio,
        )
    assert Program.objects.count() == before


def test_association_choices_exclude_existing_without_hiding_memberships(ppm, client):
    actor, project, program, _, _, _ = ppm
    associate(actor=actor, parent=program, child=project)
    client.force_login(actor)
    response = client.get(reverse("management:ppm-detail", args=["program", program.pk]))
    assert response.context["association_choices"] == []
    assert len(response.context["memberships"]) == 1
    assert b"Dissociate" in response.content


def test_invalid_report_and_relation_preserve_input(ppm, client):
    actor, project, _, _, _, _ = ppm
    client.force_login(actor)
    url = reverse("management:ppm-action", args=["project", project.pk, "report"])
    response = client.post(url, {"comment": "Text that must remain", "health": "", "next_steps": "Continue"})
    assert response.status_code == 400
    assert response.context["report_form"]["comment"].value() == "Text that must remain"
    assert response.context["report_form"]["next_steps"].value() == "Continue"
    assert not ExecutiveReport.objects.filter(project=project).exists()
    url = reverse("management:ppm-action", args=["project", project.pk, "relation"])
    response = client.post(
        url,
        {
            "target": f"project:{project.pk}",
            "relation_kind": "DEPENDS",
            "justification": "Preserve justification",
        },
    )
    assert response.status_code == 400
    assert b"Preserve justification" in response.content


def test_view_preference_and_action_redirect_keep_context(ppm, client):
    actor, project, _, _, _, _ = ppm
    client.force_login(actor)
    url = reverse("management:ppm-detail", args=["project", project.pk])
    assert client.get(url, {"view": "gantt"}).context["view"] == "gantt"
    assert client.get(url).context["view"] == "gantt"
    action_url = (
        reverse("management:ppm-action", args=["project", project.pk, "report"]) + "?view=gantt&q=PPM"
    )
    response = client.post(action_url, {"comment": "Updated", "health": "ON_TRACK"})
    assert without_analysis(response.url) == url + "?view=gantt&q=PPM#ppm-reports"


def test_date_suggestion_never_changes_record_and_requires_full_visibility(ppm, user_factory, other_unit):
    from work.ppm_services import suggested_group_dates

    actor, project, program, _, values, role = ppm
    associate(actor=actor, parent=program, child=project)
    assert suggested_group_dates(actor, program) == {
        "start": project.planned_start.isoformat(),
        "end": project.planned_end.isoformat(),
    }
    program.refresh_from_db()
    assert program.planned_end == values["planned_end"]
    hidden = create_project(actor=actor, code="DATES-HIDDEN", unit=other_unit, **values)
    associate(actor=actor, parent=program, child=hidden)
    from core.models import OrganizationUnit

    unit = OrganizationUnit.objects.create(code="DATES-UNIT", name="Unit")
    Project.objects.filter(pk=project.pk).update(unit=unit)
    reader = user_factory(role=role, unit=unit)
    assert suggested_group_dates(reader, program) is None


def test_only_authorized_unit_is_selected_and_creation_does_not_guess_multiple_units(
    ppm, client, user_factory, unit, other_unit
):
    from core.models import RoleAssignment

    actor, _, _, _, values, role = ppm
    scoped = user_factory(role=role, unit=unit)
    client.force_login(scoped)
    response = client.get(reverse("management:ppm-create", args=["program"]))
    assert response.context["form"].initial["unit"] == unit.pk
    assert list(response.context["form"].fields["unit"].queryset) == [unit]
    group = save_group(
        actor=scoped,
        kind="program",
        values={**values, "code": "UNIT-DEFAULT", "manager": scoped, "objective": "Objective"},
    )
    assert group.unit_id == unit.pk
    RoleAssignment.objects.create(user=scoped, role=role, unit=other_unit)
    with pytest.raises(ValidationError, match="Select the unit"):
        save_group(
            actor=scoped,
            kind="program",
            values={**values, "code": "UNIT-AMBIGUOUS", "manager": scoped, "objective": "Objective"},
        )


@pytest.mark.locale("en")
def test_date_suggestion_banner_is_a_full_sentence(ppm, client):
    # The suggestion banner used to concatenate a translated prefix, a raw
    # Portuguese " a " connector, and the end date as separate fragments.
    actor, project, program, _, _, _ = ppm
    associate(actor=actor, parent=program, child=project)
    client.force_login(actor)

    response = client.get(reverse("management:ppm-edit", args=["program", program.pk]))

    assert response.status_code == 200
    content = response.content.decode()
    assert "The period of linked projects goes from" in content
    with override("en"):
        start, end = (
            date_format(day, "SHORT_DATE_FORMAT") for day in (project.planned_start, project.planned_end)
        )
    assert f"<strong>{start}</strong> to <strong>{end}</strong>" in content


def test_program_row_counts_projects_and_formats_its_period(ppm, client):
    actor, project, program, portfolio, _, _ = ppm
    associate(actor=actor, parent=portfolio, child=program)
    client.force_login(actor)
    url = reverse("management:ppm-detail", args=["portfolio", portfolio.pk])
    assert "Project period: —" in client.get(url, {"view": "list"}).content.decode()
    associate(actor=actor, parent=program, child=project)
    html = client.get(url, {"view": "list"}).content.decode()
    with override("en"):
        start = date_format(project.planned_start, "SHORT_DATE_FORMAT")
    assert "1 project ·" in html and f"Project period: {start} to" in html


@pytest.mark.locale("en")
def test_project_heading_hides_ppm_link_without_read_access(ppm, client):
    from core.models import ModuleConfiguration

    actor, project, _, _, _, _ = ppm
    client.force_login(actor)
    detail_url = reverse("management:project-detail", args=[project.pk])

    response = client.get(detail_url)
    assert response.status_code == 200
    assert b"Executive summary and relations" in response.content

    ModuleConfiguration.objects.create(disabled_keys=["ppm"])
    response = client.get(detail_url)
    assert response.status_code == 200
    assert b"Executive summary and relations" not in response.content


def test_groups_cannot_start_closed_complete_over_open_children_or_take_members_when_closed(ppm):
    actor, project, program, portfolio, values, _ = ppm
    with pytest.raises(ValidationError):
        save_group(actor=actor, kind="program", values={**values, "code": "PPM-G2", "status": "COMPLETED"})
    associate(actor=actor, parent=program, child=project)
    program = save_group(actor=actor, kind="program", instance=program, values={"status": "ACTIVE"})
    with pytest.raises(ValidationError, match="grouped"):
        save_group(actor=actor, kind="program", instance=program, values={"status": "COMPLETED"})
    portfolio = save_group(actor=actor, kind="portfolio", instance=portfolio, values={"status": "CANCELLED"})
    with pytest.raises(ValidationError, match="Closed groupings"):
        associate(actor=actor, parent=portfolio, child=program)


def test_transition_group_requires_justification_and_blocks_open_children(ppm):
    from work.ppm_services import transition_group

    actor, project, program, portfolio, values, _ = ppm
    assert program.status == "PLANNED"

    with pytest.raises(ValidationError, match="Invalid program or portfolio transition"):
        transition_group(actor=actor, group=program, target_status="COMPLETED")

    with pytest.raises(ValidationError, match="justification"):
        transition_group(actor=actor, group=program, target_status="CANCELLED")

    program = transition_group(actor=actor, group=program, target_status="ACTIVE")
    assert program.status == "ACTIVE"

    associate(actor=actor, parent=program, child=project)
    with pytest.raises(ValidationError, match="grouped"):
        transition_group(actor=actor, group=program, target_status="COMPLETED")

    cancelled = transition_group(
        actor=actor, group=portfolio, target_status="CANCELLED", justification="Reprioritization"
    )
    assert cancelled.status == "CANCELLED"
    assert cancelled.status_note == "Reprioritization"
    assert AuditEvent.objects.filter(action="WORKFLOW_CANCELLED", object_id=str(portfolio.pk)).exists()


def test_ppm_action_transition_endpoint_updates_group_and_rejects_projects(ppm, client):
    actor, project, program, portfolio, values, _ = ppm
    client.force_login(actor)
    assert program.status == "PLANNED"

    url = reverse("management:ppm-action", args=["program", program.pk, "transition"])
    response = client.post(url, {"target": "ACTIVE"})
    assert response.status_code == 302
    assert "ppm-status" in response.url
    program.refresh_from_db()
    assert program.status == "ACTIVE"

    detail = client.get(reverse("management:ppm-detail", args=["program", program.pk]))
    assert detail.status_code == 200
    assert "Change status" in detail.content.decode()

    # The dedicated project-transition view/service owns projects; this generic action does not.
    project_url = reverse("management:ppm-action", args=["project", project.pk, "transition"])
    assert client.post(project_url, {"target": "ACTIVE"}).status_code == 404


@pytest.mark.parametrize("view", ["list", "gantt"])
def test_rows_show_finish_and_cost_variance_and_stale_reports(ppm, client, view):
    from decimal import Decimal

    from work.project_models import ProjectCost
    from work.services import create_task

    actor, project, *_ = ppm
    late = project.planned_end + timedelta(days=12)
    create_task(
        actor=actor,
        project=project,
        title="Late activity",
        scheduling_mode="MANUAL",
        assignee=actor,
        due_date=late,
        start_date=project.planned_start,
    )
    delivery = Task.objects.filter(project=project, structure_type="PACKAGE").first()
    ProjectCost.objects.create(
        project=project,
        delivery=delivery,
        description="Licences",
        estimated=Decimal("100"),
        actual=Decimal("130"),
    )
    data = ManagementData(actor)
    data.load_task_facts({project.pk})
    metrics = data.row(project)["metrics"]
    assert metrics["finish_variance_days"] == 12
    assert (metrics["cost_estimated"], metrics["cost_actual"], metrics["cost_variance"]) == (
        Decimal("100"),
        Decimal("130"),
        Decimal("30"),
    )

    report = publish_report(actor=actor, subject=project, comment="Supplier late", health="ATTENTION")
    assert report.metrics_snapshot["finish_variance_days"] == 12
    assert report.metrics_snapshot["cost_actual"] == "130"
    ExecutiveReport.objects.filter(pk=report.pk).update(created_at=timezone.now() - timedelta(days=45))
    assert ManagementData(actor).row(project)["report"]["stale"] is True

    client.force_login(actor)
    url = reverse("management:ppm-detail", args=["project", project.pk])
    page = client.get(url, {"view": view})
    assert page.status_code == 200
    html = page.content.decode()
    assert "Forecast end +12 days vs plan" in html
    assert "Outdated report" in html
    assert "Project / Program" not in html

    ExecutiveReport.objects.filter(pk=report.pk).update(created_at=timezone.now())
    fresh = client.get(url, {"view": view}).content.decode()
    assert "Outdated report" not in fresh


def test_first_activation_records_a_schedule_baseline(ppm):
    from tests.support.planning_helpers import plan_execution
    from work.models import ProjectStatus
    from work.services import transition_project

    actor, project, *_ = ppm
    plan_execution(project=project)
    transition_project(actor=actor, project=project, target_status=ProjectStatus.ACTIVE)
    assert project.schedule_baselines.count() == 1


def test_skipped_activation_baseline_is_announced_until_registered(ppm, client, monkeypatch):
    from django.contrib.messages import get_messages

    from tests.support.planning_helpers import plan_execution
    from work import project_services

    actor, project, *_ = ppm
    plan_execution(project=project)

    def hidden_tasks(**kwargs):
        raise PermissionDenied("The project contains restricted tasks.")

    monkeypatch.setattr(project_services, "create_baseline", hidden_tasks)
    client.force_login(actor)
    response = client.post(
        reverse("management:project-transition", args=[project.pk, "activate"]), {"return_to": "detail"}
    )
    assert not project.schedule_baselines.exists()
    assert any("no schedule baseline" in str(m) for m in get_messages(response.wsgi_request))
    page = client.get(reverse("management:project-detail", args=[project.pk]))
    assert page.context["baseline_missing"]
    assert reverse("management:project-baseline-create", args=[project.pk]) in page.content.decode()


def test_overdue_open_work_cannot_forecast_a_finish_before_today(ppm):
    from work.services import create_task

    actor, project, *_ = ppm
    today = timezone.localdate()
    task = create_task(
        actor=actor, project=project, title="Overdue", assignee=actor, start_date=today, due_date=today
    )
    Task.objects.filter(pk=task.pk).update(
        due_date=today - timedelta(days=10), start_date=today - timedelta(days=12)
    )
    data = ManagementData(actor)
    data.load_task_facts({project.pk})
    assert data.row(project)["metrics"]["finish_variance_days"] == (today - project.planned_end).days


@pytest.mark.parametrize("kind", ["program", "portfolio"])
def test_group_detail_search_handles_projects_outside_the_filter(client, ppm, kind):
    actor, project, program, portfolio, values, _ = ppm
    other = create_project(actor=actor, code="PPM-P2", **values)
    group = program if kind == "program" else portfolio
    associate(actor=actor, parent=group, child=project)
    associate(actor=actor, parent=group, child=other)
    client.force_login(actor)
    url = reverse("management:ppm-detail", args=[kind, group.pk])
    for query, count in [("PPM-P1", 1), ("no-matching-project", 0)]:
        response = client.get(url, {"q": query, "view": "list"})
        assert response.status_code == 200
        assert response.context["data"]["summary"]["projects"] == count
        assert response.context["subject_row"]["status_label"] == group.get_status_display()


@pytest.mark.parametrize("kind", ["project", "program"])
@pytest.mark.parametrize("incoming", [False, True])
def test_detail_keeps_relation_removal_available(client, ppm, kind, incoming):
    actor, project, program, portfolio, values, _ = ppm
    other = create_project(actor=actor, code="PPM-RELATED", **values)
    subject = project if kind == "project" else program
    source, target = (other, subject) if incoming else (subject, other)
    relation = add_relation(
        actor=actor, source=source, target=target, kind="DEPENDS", justification="Required delivery"
    )
    if kind == "program":
        associate(actor=actor, parent=program, child=project)
    client.force_login(actor)
    response = client.get(reverse("management:ppm-detail", args=[kind, subject.pk]))
    assert response.status_code == 200
    assert b"Remove relation" in response.content
    response = client.post(
        reverse("management:ppm-action", args=[kind, subject.pk, "remove-relation"]),
        {"relation": relation.pk},
    )
    assert response.status_code == 302
    assert not type(relation).objects.filter(pk=relation.pk).exists()


def test_ppm_project_page_shows_description_only_to_detail_viewers(ppm, client, user_factory):
    actor, project, _, _, _, role = ppm
    Project.objects.filter(pk=project.pk).update(description="unique-ppm-description")
    url = reverse("management:ppm-detail", args=["project", project.pk])
    for reader, shown in ((actor, True), (user_factory(role=role), False)):
        client.force_login(reader)
        response = client.get(url)
        assert response.status_code == 200
        assert ("unique-ppm-description" in response.content.decode()) is shown


def test_dashboard_combines_multiple_programs_and_portfolios(ppm):
    from django.http import QueryDict

    actor, first, program, portfolio, values, _role = ppm
    second = create_project(actor=actor, code="MULTI-P2", **values)
    create_project(actor=actor, code="MULTI-OUTSIDE", **values)
    second_program = save_group(
        actor=actor, kind="program", values={**values, "code": "MULTI-G2", "objective": "Second"}
    )
    second_portfolio = save_group(
        actor=actor, kind="portfolio", values={**values, "code": "MULTI-F2", "objective": "Second"}
    )
    for parent, child in (
        (program, first),
        (second_program, second),
        (portfolio, program),
        (second_portfolio, second_program),
    ):
        associate(actor=actor, parent=parent, child=child)
    params = QueryDict(mutable=True)
    params.setlist("program", ["", str(program.pk), str(second_program.pk)])
    params.setlist("portfolio", ["", str(portfolio.pk), str(second_portfolio.pk)])
    params.setlist("status", ["", "PLANNED", "ACTIVE"])
    result = dashboard_data(actor, params)[-1]
    assert {
        child["id"]
        for row in result["rows"]
        for child in row.get("children", [row])
        if child["kind"] == "project"
    } == {
        str(first.pk),
        str(second.pk),
    }


def test_individual_project_summary_keeps_project_navigation_and_ignores_collection_filters(ppm, client):
    from tests.support.frontend import Elements

    actor, project, program, _, _, _ = ppm
    client.force_login(actor)
    url = reverse("management:ppm-detail", args=["project", project.pk])
    response = client.get(url, {"q": "not-this-project", "automatic_health": "OVERDUE", "page": 99})
    assert response.status_code == 200
    assert response.context["data"]["summary"]["projects"] == 1
    html = response.content.decode()
    elements = Elements(html).elements
    assert not any(
        attrs.get("aria-label") in {"Filter consolidated management", "Project pages", "Program pages"}
        for _, attrs in elements
    )
    assert "Project / Program" not in html  # No one-row table linking back to itself.
    assert any(
        tag == "a" and attrs.get("aria-current") == "page" and url in attrs.get("href", "")
        for tag, attrs in elements
    )
    assert "Relations and dependencies" in html and 'id="report_comment"' in html
    assert "New portfolio" not in html and "New program" not in html
    group = client.get(reverse("management:ppm-detail", args=["program", program.pk]))
    assert b'aria-label="Filter consolidated management"' in group.content
    assert b"New portfolio" in group.content
