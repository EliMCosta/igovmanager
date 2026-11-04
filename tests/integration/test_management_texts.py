import pytest
from django.urls import reverse
from django.utils import translation
from django.utils.text import format_lazy
from django.utils.translation import gettext_lazy

from core.models import AccessRole, Capability, Notification, Role, RoleAssignment

pytestmark = pytest.mark.django_db


def _manager(user_factory, unit):
    user = user_factory(role=None)
    role = AccessRole.objects.create(code="TEXT_READER", name="Text reader")
    role.capabilities.add(*Capability.objects.all())
    RoleAssignment.objects.create(user=user, role=role, unit=unit)
    return user


@pytest.mark.locale("pt-br")
def test_releases_read_as_versions_and_deployments_once_in_portuguese(client, unit, user_factory):
    client.force_login(_manager(user_factory, unit))
    html = client.get(reverse("management:release-list")).content.decode()
    assert '<span class="page-header-eyebrow">Versões e implantações</span>' in html
    assert '<h1 id="release-list-heading">Versões e implantações</h1>' in html
    assert "Nova implantação" in html and "Lançamento" not in html
    # The menu item is the only crumb: no "Versões e implantações / Versões e implantações".
    trail = html.split('class="management-breadcrumbs"')[1].split("</nav>")[0]
    assert trail.count("Versões e implantações") == 1
    assert "Orçamento e finanças" in html


@pytest.mark.parametrize("route", ["change-list", "continuity-list", "supplier-evaluation-list", "topology"])
def test_management_pages_name_their_menu_in_the_eyebrow(client, unit, user_factory, route):
    client.force_login(_manager(user_factory, unit))
    html = client.get(reverse(f"management:{route}")).content.decode()
    assert '<span class="page-header-eyebrow">Management</span>' in html


def test_finance_tabs_name_the_menu_in_the_eyebrow_and_the_tab_in_the_heading(client, unit, user_factory):
    client.force_login(_manager(user_factory, unit))
    for route, heading in (
        ("finance", "Overview"),
        ("finance-appropriation-list", "Appropriations"),
        ("finance-entry-list", "Financial entries"),
        ("finance-accrual", "Accrual projection"),
        ("finance-cash", "Cash flow"),
        ("finance-carryover", "Carried-over commitments"),
    ):
        html = client.get(reverse(f"management:{route}")).content.decode()
        header = html[html.index('class="page-header-main"') :].split("</h1>")[0]
        assert '<span class="page-header-eyebrow">Budget and finance</span>' in header, route
        assert header.rstrip().endswith(heading), route


def test_feature_workflows_are_available_in_context_help_without_preceding_the_content(
    client, unit, user_factory
):
    client.force_login(_manager(user_factory, unit))
    for route in ("indicator-list", "routine-list", "finance-cash"):
        html = client.get(reverse(f"management:{route}")).content.decode()
        help_dialog = html.split('id="page-help"', 1)[1].split("</dialog>", 1)[0]
        main = html.split('<main id="content"', 1)[1].split("</main>", 1)[0]
        assert "Workflows for this feature" in help_dialog, route
        assert "Workflows for this feature" not in main, route
        assert html.count('data-dialog-open="page-help"') == 1, route


def test_generated_task_title_renders_in_each_reader_language(unit, user_factory):
    from work.services import create_task, update_task

    creator = _manager(user_factory, unit)
    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    title = format_lazy(gettext_lazy("Correction or improvement: {value0}"), value0="ACT-01")
    with translation.override("en"):
        task = create_task(actor=creator, title=title, assignee=owner, unit=unit)
    assert task.title == "Correction or improvement: ACT-01"
    with translation.override("pt-br"):
        assert task.display_title == "Correção ou melhoria: ACT-01"
        assert Notification.objects.get(recipient=owner).display_message == "Correção ou melhoria: ACT-01"
    # A title edited by hand is the person's own text, shown as written.
    task = update_task(actor=creator, task=task, title="Fix the backup job")
    with translation.override("pt-br"):
        assert task.display_title == "Fix the backup job"


def test_source_task_description_and_status_render_per_reader(unit, user_factory):
    from work.adapters import SourceTaskSpec
    from work.services import upsert_source_task

    user = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    spec = SourceTaskSpec(
        source_type="governance",
        source_object_id="texts-object",
        responsibility_key="deliberation",
        title="PLAN-01 · Plan",
        description=gettext_lazy("Register deliberation"),
        unit_id=str(unit.pk),
        assignee_id=user.pk,
        domain="planejamento",
        snapshot={
            "domain_key": "planejamento",
            "state": format_lazy(gettext_lazy("Waiting for {value0}"), value0="Ana"),
        },
    )
    with translation.override("en"):
        task, outcome = upsert_source_task(spec)
    assert outcome == "created" and task.description == "Register deliberation"
    with translation.override("pt-br"):
        assert upsert_source_task(spec)[1] == "unchanged"
        assert task.display_description == "Registrar deliberação"
        assert task.source_state == "Aguardando Ana"


def test_a_plain_source_status_replaces_the_previous_recipe(unit, user_factory):
    from work.adapters import SourceTaskSpec
    from work.services import upsert_source_task

    user = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)

    def spec(state):
        return SourceTaskSpec(
            source_type="governance",
            source_object_id="texts-state",
            responsibility_key="review",
            title="PLAN-02 · Plan",
            description=gettext_lazy("Register deliberation"),
            unit_id=str(unit.pk),
            assignee_id=user.pk,
            domain="planejamento",
            snapshot={"domain_key": "planejamento", "state": state},
        )

    task, _ = upsert_source_task(spec(format_lazy(gettext_lazy("Waiting for {value0}"), value0="Ana")))
    task, outcome = upsert_source_task(spec("Returned"))
    assert outcome == "updated" and "state_i18n" not in task.source_snapshot
    with translation.override("pt-br"):
        assert task.source_state == "Devolvida"


def test_pdca_evidence_labels_and_single_month_periods():
    from datetime import date
    from types import SimpleNamespace

    from governance.management_views.planning import _period_label
    from governance.pdca_views import _labelled_evidence

    rows = _labelled_evidence(
        [
            {
                "assessments": [{"state": "APPROVED", "result": "NONCONFORMING"}, {}],
                "exercises": [{"outcome": "PLANNED"}],
            }
        ]
    )
    assert [str(rows[0]["assessments"][0][key]) for key in ("state_label", "result_label")] == [
        "Approved",
        "Not conforming",
    ]
    assert rows[0]["assessments"][1]["state_label"] is None
    assert str(rows[0]["exercises"][0]["outcome_label"]) == "Planned"
    month = SimpleNamespace(period_start=date(2026, 9, 1), period_end=date(2026, 9, 30))
    quarter = SimpleNamespace(period_start=date(2026, 7, 1), period_end=date(2026, 9, 30))
    assert (_period_label(month), _period_label(quarter)) == ("09/2026", "07/2026–09/2026")
