from importlib import import_module
from uuid import UUID

import pytest
from django.core import mail
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.urls import resolve, reverse
from django.utils import timezone

PK = UUID("12345678-1234-4234-8234-123456789abc")


@pytest.mark.django_db(transaction=True)
def test_link_cutover_preserves_history_and_repairs_queued_email_and_tasks(client, settings):
    settings.EMAIL_BACKEND = "django.core.mail.backends.locmem.EmailBackend"
    old = [("core", "0025_process_publication_permission"), ("work", "0021_project_approach_views")]
    executor = MigrationExecutor(connection)
    latest = executor.loader.graph.leaf_nodes()
    executor.migrate(old)
    apps = executor.loader.project_state(old).apps
    user = apps.get_model("auth", "User").objects.create(username="cutover", email="cutover@example.com")
    notification_model = apps.get_model("core", "Notification")
    task_model = apps.get_model("work", "Task")
    cases = [
        ("/management/", reverse("management:index")),
        ("/management/compliance/assessments/", reverse("compliance:assessment-list")),
        (f"/management/compliance/assessments/{PK}/", reverse("compliance:assessment-detail", args=[PK])),
        (f"/management/compliance/tests/{PK}/revisions/", reverse("compliance:test-revisions", args=[PK])),
        ("/management/planning/", reverse("management:planning-list")),
        ("/management/governance/planning/", reverse("management:planning-list")),
        ("/manage/governance/strategy/?view=all#plans", reverse("management:planning-list") + "?view=all#plans"),
        (f"/manage/governance/planning/cycles/{PK}/", reverse("management:planning-cycle-detail", args=[PK])),
        ("/manage/governance/planning/", reverse("management:planning-list")),
        ("https://example.com/manage/governance/strategy/", "https://example.com/manage/governance/strategy/"),
        (f"/management/governance/risks/{PK}/", reverse("management:risk-detail", args=[PK])),
        (f"/management/projects/{PK}/", reverse("management:project-detail", args=[PK])),
        ("/management/service-management/", reverse("management:service-management")),
        (
            "/management/tasks/?next=%2Fmanagement%2F#details",
            reverse("management:task-list") + "?next=%2Fmanagement%2F#details",
        ),
        (f"/management/process-cycles/{PK}/", reverse("management:bpm-cycle", args=[PK])),
        (f"/management/publications/{PK}/", reverse("management:publication-detail", args=[PK])),
        ("/manage/tasks/", "/manage/tasks/"),
        ("/manage/overview/", "/manage/"),
        ("/manage/overview/?tab=compliance#details", "/manage/?tab=compliance#details"),
        ("https://example.com/manage/overview/", "https://example.com/manage/overview/"),
        ("https://example.com/management/tasks/", "https://example.com/management/tasks/"),
        ("//example.com/management/tasks/", "//example.com/management/tasks/"),
        ("/management/unknown/", "/management/unknown/"),
        ("/management/architecture/", reverse("management:architecture")),
        ("/manage/management/architecture/", reverse("management:architecture")),
        (
            f"/manage/management/architecture/elements/{PK}/?tab=history#evidence",
            reverse("management:architecture-detail", args=["elements", PK]) + "?tab=history#evidence",
        ),
        (
            "https://example.com/manage/management/architecture/",
            "https://example.com/manage/management/architecture/",
        ),
        ("", ""),
    ]
    read_at = timezone.now()
    rows = []
    tasks = []
    try:
        for index, (link, expected) in enumerate(cases):
            row = notification_model.objects.create(
                recipient_id=user.pk,
                title="Existing notification",
                message="Existing message",
                link=link,
                dedup_key=f"cutover:{index}",
                read_at=read_at if index % 2 else None,
                email_state="PENDING" if index == 1 else "SENT",
            )
            rows.append((row, expected))
            task = task_model.objects.create(
                title="Existing source responsibility",
                assignee_id=user.pk,
                source_type="compliance.controltestrevision",
                source_object_id=str(PK),
                source_key=f"cutover:{index}",
                source_url=link,
                source_managed=True,
                source_snapshot={"state": "REVIEW", "historical_url": link},
                status="DONE" if index % 2 else "TODO",
                closed_at=read_at if index % 2 else None,
            )
            activity = apps.get_model("work", "TaskActivity").objects.create(
                task_id=task.pk, event_type="SOURCE_CREATED", description="Original activity"
            )
            tasks.append((task, expected, activity.pk))
        queued_payload = {"notification_id": str(rows[1][0].pk)}
        queued_job = apps.get_model("core", "BackgroundJob").objects.create(
            job_type="notification.email", payload=queued_payload
        )
        executor = MigrationExecutor(connection)
        executor.migrate(latest)

        from core.models import BackgroundJob, Notification
        from governance.jobs import send_notification_email
        from work.models import Task

        for original, expected in rows:
            current = Notification.objects.get(pk=original.pk)
            assert current.link == expected
            for field in (
                "title",
                "message",
                "recipient_id",
                "dedup_key",
                "read_at",
                "email_state",
                "created_at",
                "updated_at",
            ):
                assert getattr(current, field) == getattr(original, field)
            if expected.startswith("/manage/"):
                assert resolve(expected.split("?", 1)[0])

        for original, expected, activity_id in tasks:
            current = Task.objects.get(pk=original.pk)
            assert current.source_url == expected
            for field in task_model._meta.concrete_fields:
                if field.name != "source_url":
                    assert getattr(current, field.attname) == getattr(original, field.attname)
            assert list(current.activities.values_list("pk", flat=True)) == [activity_id]

        # Queued jobs contain the notification ID and read the corrected row at send time.
        job = BackgroundJob.objects.get(pk=queued_job.pk)
        assert job.payload == queued_payload
        assert send_notification_email(job.payload) == {"sent": 1}
        assert mail.outbox[-1].body.splitlines()[-1] == reverse("compliance:assessment-list")

        from django.contrib.auth import get_user_model

        client.force_login(get_user_model().objects.get(pk=user.pk))
        response = client.post(reverse("management:notification-read", args=[rows[1][0].pk]))
        assert response.status_code == 302
        assert response.url == reverse("management:notification-list")

        # Running the data operation again leaves corrected links and read history intact.
        migration = import_module("core.migrations.0026_notification_management_links")
        with connection.schema_editor() as editor:
            migration.migrate_notification_links(executor.loader.project_state(latest).apps, editor)
            import_module("work.migrations.0022_task_source_management_links").migrate_task_source_links(
                executor.loader.project_state(latest).apps, editor
            )
            import_module("governance.migrations.0053_architecture_navigation_links").migrate_links(
                executor.loader.project_state(latest).apps, editor
            )
            import_module("governance.migrations.0054_strategy_management_links").migrate_links(
                executor.loader.project_state(latest).apps, editor
            )
        assert Notification.objects.get(pk=rows[1][0].pk).link == reverse("compliance:assessment-list")
        assert [Task.objects.get(pk=original.pk).source_url for original, _, _ in tasks] == [
            expected for _, expected, _ in tasks
        ]
    finally:
        MigrationExecutor(connection).migrate(latest)
