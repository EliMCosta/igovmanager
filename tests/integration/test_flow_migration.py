"""``migrate_flow_templates``: configurable flow templates become organizational processes published through the
light path; the template is then read-only, its statistics continue through ``govtic:legacyCode``, and Settings →
Configurable flows points to the processes."""

from datetime import date
from io import StringIO

import pytest
from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.urls import reverse

from core.models import Role, RoleAssignment
from governance.bpms_models import ProcessDeployment
from governance.models import Contract, ITProcess, ReferenceValue
from governance.services import bpm
from governance.services.bpms_expr import value
from tests.support.bpm import actors as _fixture_actors
from tests.support.bpm import process as _fixture_process
from tests.support.bpms import run_jobs
from tests.support.contracts import contract as _fixture_contract
from tests.support.contracts import supplier as supplier
from work import flows
from work import services as work
from work.custom_fields import clean_custom_values
from work.flow_models import FlowTemplate, FlowTemplateStep
from work.models import TaskFieldDefinition, TaskTemplate

actors, contract, process = _fixture_actors, _fixture_contract, _fixture_process
pytestmark = pytest.mark.django_db
RENEWAL = "contract-renewal"


@pytest.fixture
def operator(user_factory, unit):
    return user_factory(role=Role.CONTRACT_MANAGER, unit=unit)


@pytest.fixture
def template(operator):
    ReferenceValue.objects.get_or_create(
        kind="PROCESS_CATEGORY", code="OPS", defaults={"label": "Operations"}
    )
    rows = [
        {"instance": FlowTemplateStep(position=1, title="Consult", duration_days=2, assignee=operator)},
        {"instance": FlowTemplateStep(position=2, title="Report", duration_days=3, assignee=operator)},
        {
            "instance": FlowTemplateStep(position=3, title="Authorize", duration_days=1, assignee=operator),
            "predecessors": "1, 2",
        },
    ]
    return flows.save_template(
        FlowTemplate(flow_type=RENEWAL, name="Contract renewal", safety_margin_days=2, is_default=True), rows
    )


def migrate(*options, owner):
    out = StringIO()
    with TestCase.captureOnCommitCallbacks(execute=True):
        call_command(
            "migrate_flow_templates", "--unit", "TIC", "--owner", owner.username, *options, stdout=out
        )
    return out.getvalue()


def test_a_dry_run_reports_what_it_would_do_and_who_loses_editing_and_saves_nothing(
    template, actors, user_factory
):
    admin = user_factory(role=Role.ADMIN, username="flowadmin")
    output = migrate(owner=actors[0])
    assert "Dry run" in output
    assert "Would create process CONTRACT-RENEWAL" in output and "“Contract renewal”" in output
    assert "flowadmin" in output and "lose" in output
    assert actors[0].username not in output.split("lose", 1)[1]  # who updates processes keeps editing
    assert not ITProcess.objects.exists()
    template.refresh_from_db()
    assert template.migrated_to is None
    assert admin.role_assignments.count() == 1  # nothing is granted


def test_apply_publishes_the_steps_as_a_process_and_is_idempotent(template, actors, operator):
    output = migrate("--apply", owner=actors[0])
    template.refresh_from_db()
    process = template.migrated_to
    assert "Created process CONTRACT-RENEWAL" in output
    assert (process.code, process.owner, process.flow_type, process.default_for_flow_type) == (
        "CONTRACT-RENEWAL",
        actors[0],
        RENEWAL,
        True,
    )
    assert template.process == process
    graph = next(d for d in ProcessDeployment.objects.filter(process=process) if d.is_live).graph
    assert graph["margin"] == 2
    steps = {
        node["legacy_code"]: (node["name"], node["duration"], node["task"]["performer"])
        for node in graph["nodes"].values()
        if node["kind"] == "userTask"
    }
    assert steps == {
        "1": ("Consult", 2, f"user:{operator.pk}"),
        "2": ("Report", 3, f"user:{operator.pk}"),
        "3": ("Authorize", 1, f"user:{operator.pk}"),
    }
    deployments = ProcessDeployment.objects.count()
    again = migrate("--apply", owner=actors[0])
    assert "already migrated to CONTRACT-RENEWAL" in again
    assert ITProcess.objects.count() == 1 and ProcessDeployment.objects.count() == deployments


def test_a_template_the_owner_cannot_publish_is_reported_not_forced(template, user_factory, unit):
    stranger = user_factory(role=Role.VIEWER, unit=unit, username="stranger")
    output = migrate("--apply", owner=stranger)
    assert "Not migrated “Contract renewal”" in output
    assert not ITProcess.objects.exists()
    template.refresh_from_db()
    assert template.migrated_to is None


def test_a_migrated_template_is_read_only(client, template, actors, user_factory):
    migrate("--apply", owner=actors[0])
    template.refresh_from_db()
    with pytest.raises(ValidationError, match="Migrated to process"):
        flows.save_template(template, [])
    client.force_login(user_factory(role=Role.ADMIN))
    edit = reverse("management:flow-template-edit", args=[template.pk])
    response = client.get(edit, follow=True)
    assert response.redirect_chain[-1][0].split("?")[0] == reverse(
        "management:flow-template-detail", args=[template.pk]
    )
    html = response.content.decode()
    assert "Migrated to process" in html
    assert reverse("management:process-detail", args=[template.migrated_to_id]) in html
    assert f'href="{edit}' not in html
    duplicate = reverse("management:flow-template-duplicate", args=[template.pk])
    assert client.post(duplicate).status_code == 302 and FlowTemplate.objects.count() == 1


def test_revert_unfreezes_and_says_which_kinds_go_back_to_legacy(template, actors):
    migrate("--apply", owner=actors[0])
    dry = migrate("--revert", owner=actors[0])
    template.refresh_from_db()
    assert "Would unfreeze “Contract renewal”" in dry and template.migrated_to is not None
    with override_settings(FLOW_ENGINE={RENEWAL: "bpms"}):
        output = migrate("--revert", "--apply", owner=actors[0])
    template.refresh_from_db()
    assert template.migrated_to is None
    assert ITProcess.objects.count() == 1  # the process stays
    assert "Unfroze “Contract renewal”" in output
    assert f'FLOW_ENGINE: "{RENEWAL}": "legacy"' in output
    again = migrate("--apply", owner=actors[0])  # applying again publishes the template in the same process
    assert "Reused process CONTRACT-RENEWAL" in again and ITProcess.objects.count() == 1


def _live(process):
    return next((d for d in ProcessDeployment.objects.filter(process=process) if d.is_live), None)


def test_a_linked_process_without_a_version_in_force_takes_the_steps(template, actors, process):
    FlowTemplate.objects.filter(pk=template.pk).update(process=process)
    template.refresh_from_db()
    output = migrate("--apply", owner=actors[0])
    template.refresh_from_db()
    assert "Reused process BPM" in output
    assert template.migrated_to == process == template.process and ITProcess.objects.count() == 1
    assert _live(process) is not None


@pytest.mark.parametrize("why", ["model in force", "other kind"])
def test_a_linked_process_with_a_model_in_force_or_another_kind_is_never_overwritten(
    why, template, actors, process
):
    if why == "model in force":
        owner = actors[0]
        revision = bpm.steps_draft(owner, process)
        step = {"code": "", "name": "Own step", "performer": "starter", "predecessors": []}
        revision = bpm.save_steps(
            owner, revision, steps=[step], responsibilities=[], version=revision.version
        )
        with TestCase.captureOnCommitCallbacks(execute=True):
            bpm.publish(owner, revision, version=revision.version)
    else:
        ITProcess.objects.filter(pk=process.pk).update(flow_type="procurement")
    before = _live(process)
    FlowTemplate.objects.filter(pk=template.pk).update(process=process)
    output = migrate("--apply", owner=actors[0])
    template.refresh_from_db()
    created = template.migrated_to
    assert created != process and created.code == "CONTRACT-RENEWAL"
    assert f"Linked process BPM already has a model in force; created {created.code} instead" in output
    assert template.process == process  # the link is kept for reference
    assert _live(process) == before  # untouched


def _complete(operator, renewal):
    """Starts the renewal's flow on its kind's engine and closes its steps in order."""
    flows.start_run(actor=operator, flow_type_code=RENEWAL, subject=renewal)
    run_jobs()
    for title in ("Consult", "Report", "Authorize"):
        task = next(step.task for step in flows.latest_run(RENEWAL, renewal.pk).steps if step.title == title)
        with TestCase.captureOnCommitCallbacks(execute=True):
            work.transition_task(actor=operator, task=task, target_status="DONE")
        run_jobs()


def test_step_statistics_join_legacy_steps_and_process_tasks_by_legacy_code(
    template, actors, operator, contract
):
    RoleAssignment.objects.create(user=operator, role=Role.GOVERNANCE_MANAGER, unit=contract.unit)
    Contract.objects.filter(pk=contract.pk).update(
        current_end_date=date(2027, 6, 30), renewal_decision="RENEW"
    )
    contract.refresh_from_db()
    _complete(operator, contract)  # legacy
    assert {code: s["count"] for code, s in flows.step_statistics(template).items()} == dict.fromkeys(
        "123", 1
    )
    migrate("--apply", owner=actors[0])
    with override_settings(FLOW_ENGINE={RENEWAL: "bpms"}):
        _complete(operator, contract)
    assert flows.latest_run(RENEWAL, contract.pk).engine == flows.BPMS
    assert flows.latest_run(RENEWAL, contract.pk).state == "COMPLETED"
    stats = flows.step_statistics(template)
    assert {code: s["count"] for code, s in stats.items()} == dict.fromkeys("123", 2)


def test_settings_page_points_to_the_processes(client, template, actors, user_factory):
    client.force_login(user_factory(role=Role.ADMIN))
    page = reverse("management:flow-template-list")
    create = reverse("management:flow-template-create")
    html = client.get(page).content.decode()
    assert "Flows are now edited as processes." in html and f'href="{create}' in html
    migrate("--apply", owner=actors[0])
    process = ITProcess.objects.get()
    with override_settings(FLOW_ENGINE={RENEWAL: "bpms", "procurement": "bpms"}):
        response = client.get(page)
        html = response.content.decode()
        assert reverse("management:process-detail", args=[process.pk]) in html
        assert reverse("management:flow-calendar") in html
        assert "Migrated to" in html
        assert f'href="{create}' not in html  # no kind is on the legacy engine
    html = client.get(page).content.decode()
    assert f'href="{create}' in html
    choices = client.get(create).context["form"].fields["flow_type"].choices
    assert RENEWAL in dict(choices)
    with override_settings(FLOW_ENGINE={RENEWAL: "bpms"}):
        choices = client.get(create).context["form"].fields["flow_type"].choices
    assert RENEWAL not in dict(choices)


def test_presets_become_the_typed_values_the_engine_reads_back(template, actors):
    kind = TaskTemplate.objects.create(name="Renewal check")
    for key, field_type, options in [
        ("verdict", "CHOICE", "Renew\nEnd"),
        ("tags", "LABELS", ""),
        ("amount", "NUMBER", ""),
        ("note", "TEXT", ""),
        ("due", "DATE", ""),
    ]:
        TaskFieldDefinition.objects.create(
            template=kind, key=key, label=key.title(), field_type=field_type, options=options
        )
    presets = {"verdict": "End", "tags": "a,b", "amount": "2.5", "note": "={x} and {y}", "due": "2026-11-02"}
    step = template.steps.get(code="1")
    step.task_template, step.custom_values = kind, presets
    step.full_clean()
    step.save()
    stored = step.custom_values
    migrate("--apply", owner=actors[0])
    template.refresh_from_db()
    graph = next(d for d in ProcessDeployment.objects.filter(process=template.migrated_to) if d.is_live).graph
    node = next(n for n in graph["nodes"].values() if n.get("legacy_code") == "1")
    read = {key: value(text, {}) for key, text in node["task"]["presets"].items()}
    assert clean_custom_values(None, read, template=kind, enforce_required=False) == stored
