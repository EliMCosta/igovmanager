"""Work 0025 cancels the legacy flows still running before dropping their tables: their open steps, the renewal
they marked on the contract, the audit, and what still pointed at them."""

from datetime import date

import pytest
from django.core.management import call_command
from django.db import connection
from django.db.migrations.executor import MigrationExecutor

from core.models import AuditEvent, BackgroundJob, Notification
from governance.models import Contract
from tests.support.contracts import contract as _fixture_contract
from tests.support.contracts import supplier as supplier
from work.models import Task

contract = _fixture_contract
pytestmark = [pytest.mark.migration, pytest.mark.slow, pytest.mark.django_db(transaction=True)]
STARTED = date(2026, 9, 1)


def test_running_legacy_flows_are_cancelled_before_their_tables_go(contract, unit, user_factory):
    owner = user_factory(role=None)
    Contract.objects.filter(pk=contract.pk).update(renewal_started_at=STARTED)
    tasks = [
        Task.objects.create(
            title=f"Step {n}",
            unit=unit,
            origin="MODULE",
            source_type="work.flowrun",
            source_key=f"work.flowrun:legacy:{n}",
            source_managed=True,
            assignee=owner,
        )
        for n in (1, 2)
    ]
    Task.objects.filter(pk=tasks[0].pk).update(status="DONE", closed_at="2026-09-02T12:00:00Z")
    leaves = MigrationExecutor(connection).loader.graph.leaf_nodes()
    executor = MigrationExecutor(connection)
    try:
        executor.migrate([("work", "0024_flow_template_migrated_to")])
        apps = (
            MigrationExecutor(connection)
            .loader.project_state([("work", "0024_flow_template_migrated_to")])
            .apps
        )
        template = apps.get_model("work", "FlowTemplate").objects.create(
            flow_type="contract-renewal", name="T"
        )
        run = apps.get_model("work", "FlowRun").objects.create(
            template=template,
            flow_type="contract-renewal",
            subject_id=str(contract.pk),
            subject_label="10/2026",
            owner_id=owner.pk,
            started_on=STARTED,
        )
        for n, task in enumerate(tasks, 1):
            apps.get_model("work", "FlowRunStep").objects.create(
                run=run,
                code=f"S{n}",
                position=n,
                title=task.title,
                duration_days=1,
                task_id=task.pk,
                baseline_start=STARTED,
                baseline_end=STARTED,
                projected_start=STARTED,
                projected_end=STARTED,
            )
        late = Notification.objects.create(
            recipient=owner, dedup_key="late", title="Flow late", link=f"/manage/tasks/flows/{run.pk}/?x=1"
        )
        alert = Notification.objects.create(
            recipient=owner,
            dedup_key=f"work:flow-start:contract-renewal:{contract.pk}:2026-12-01:30:1",
            title="A",
        )
        job = BackgroundJob.objects.create(job_type="work.flows", unique_key="work-flows:2026-10-19")

        MigrationExecutor(connection).migrate(leaves)

        done, open_ = Task.objects.get(pk=tasks[0].pk), Task.objects.get(pk=tasks[1].pk)
        assert (done.status, open_.status) == ("DONE", "CANCELLED")
        assert open_.closed_at and not open_.source_managed and not done.source_managed
        assert Contract.objects.get(pk=contract.pk).renewal_started_at is None
        assert AuditEvent.objects.filter(action="WORKFLOW_FLOW_CANCELLED", object_id=str(run.pk)).exists()
        call_command("verify_audit")  # the chain still holds
        late.refresh_from_db()
        alert.refresh_from_db()
        job.refresh_from_db()
        assert late.link == f"/manage/portfolio/contracts/{contract.pk}/"
        assert alert.dedup_key.startswith("bpms:context-start:contract-renewal:")
        assert job.status == "SUCCEEDED"
    finally:
        MigrationExecutor(connection).migrate(leaves)
