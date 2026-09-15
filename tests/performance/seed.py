"""Run with python -m tests.performance.seed inside the isolated initialization container."""

import argparse
import json
import os
import tempfile
from datetime import date, timedelta
from pathlib import Path


def check_empty_database():
    from django.conf import settings
    from django.contrib.auth import get_user_model
    from django.db import connection

    from core.models import OrganizationUnit

    if (
        os.getenv("GOVTIC_PERFORMANCE") != "disposable"
        or settings.DATABASES["default"]["NAME"] != "govtic_performance"
        or connection.vendor != "postgresql"
    ):
        raise RuntimeError("Seeding requires the explicitly isolated PostgreSQL performance database")
    tables = set(connection.introspection.table_names())
    for model in (get_user_model(), OrganizationUnit):
        if model._meta.db_table in tables and model.objects.exists():
            raise RuntimeError("Refusing to seed a non-empty application database")


def seed(*, projects=100, tasks=10000, catalog=1000, history=100000, users=150):
    from django.contrib.auth import get_user_model
    from django.db import transaction
    from django.urls import reverse

    from core.management.commands.verify_audit import verify_chain
    from core.models import AccessRole, AuditEvent, Capability, OrganizationUnit, RoleAssignment
    from governance.models import Contract, ITProcess, ReferenceValue, Service, Supplier
    from work.models import ProjectMember, Task
    from work.services import create_project, create_task

    check_empty_database()
    if min(projects, tasks, catalog, history, users) <= 0 or tasks < projects + users or catalog < 10:
        raise ValueError("Positive counts, catalog >= 10 and tasks >= projects + users are required")
    User = get_user_model()
    # No reset/upsert mode: a failed or previously used dataset must be replaced by
    # restoring its dedicated volume, never by deleting arbitrary application rows.
    manifest = {"schema": 1, "counts": {}, "users": [], "seed": 20260915}
    with transaction.atomic():
        units = [
            OrganizationUnit.objects.create(code=f"PERF-{i}", name=f"Performance unit {i}") for i in range(5)
        ]
        resources = ("management.", "contracts.", "portfolio.", "governance.", "operation.exports.")
        codes = [
            c
            for c in Capability.objects.values_list("code", flat=True)
            if c.startswith(resources) and c.rsplit(".", 1)[-1] in {"read", "create", "update", "export"}
        ]
        role = AccessRole.objects.create(code="PERF_MANAGER", name="Performance manager")
        role.capabilities.add(*codes)
        reader = AccessRole.objects.create(code="PERF_READER", name="Performance unit reader")
        reader.capabilities.add(*(c for c in codes if c.endswith(".read")))
        people = []
        for i in range(users):
            user = User.objects.create_user(
                username=f"perf{i:03d}",
                password="GovticPerformance!2026",
                first_name="Performance",
                last_name=str(i),
            )
            RoleAssignment.objects.create(user=user, role=role)
            RoleAssignment.objects.create(user=user, role=reader, unit=units[i % 5])
            people.append(user)
        start = date(2026, 1, 5)
        project_rows = []
        for i in range(projects):
            project_rows.append(
                create_project(
                    actor=people[0],
                    manager=people[i % users],
                    unit=units[i % 5],
                    code=f"PERF-{i:04d}",
                    title=f"Performance project {i:04d}",
                    description="Reproducible performance fixture",
                    planned_start=start,
                    planned_end=start + timedelta(days=365),
                    gantt_enabled=True,
                    kanban_enabled=True,
                )
            )
        for i, person in enumerate(people):
            project = project_rows[i % projects]
            ProjectMember.objects.get_or_create(
                project=project, user=person, defaults={"unit": project.unit, "added_by": people[0]}
            )
        # Real service calls preserve hierarchy, scheduling, activity and audit rules.
        user_tasks = {}
        remaining = tasks - Task.objects.count()
        for i in range(remaining):
            person = people[i % users]
            project = project_rows[(i % users) % projects]
            item = create_task(
                actor=people[0],
                title=f"Performance task {i:05d}",
                assignee=person,
                project=project,
                scheduling_mode="MANUAL",
                start_date=start,
                due_date=start + timedelta(days=30),
            )
            user_tasks.setdefault(person.username, str(item.pk))
            if i % 1000 == 0:
                print(f"tasks: {i}/{remaining}", flush=True)
        category = ReferenceValue.objects.create(kind="PROCESS_CATEGORY", code="PERF", label="Performance")
        supplier = Supplier.objects.create(legal_name="Performance supplier")
        for i in range(catalog):
            unit = units[i % 5]
            if i % 10 == 0:
                ITProcess.objects.create(
                    code=f"PERF-{i}",
                    name=f"Performance process {i}",
                    description="Fixture process",
                    purpose="Capacity measurement",
                    inputs="Service requests",
                    outputs="Reviewed service outcomes",
                    next_review=start + timedelta(days=730),
                    category=category,
                    owner=people[i % users],
                    unit=unit,
                )
            else:
                Service.objects.create(
                    name=f"Performance service {i:04d}",
                    service_type="TECHNICAL",
                    description="Fixture service",
                    owner=people[i % users],
                    unit=unit,
                )
        for i in range(100):
            Contract.objects.create(
                number=f"PERF-{i:04d}",
                year=2026,
                object=f"Performance contract {i}",
                supplier=supplier,
                unit=units[i % 5],
            )
        for i in range(max(0, history - AuditEvent.objects.count())):
            AuditEvent.append(
                action="PERFORMANCE_HISTORY",
                object_type="work.task",
                object_id=user_tasks[people[i % users].username],
                actor=people[i % users],
                metadata={"sequence": i, "fixture": "performance-v1"},
            )
            if i % 10000 == 0:
                print(f"history: {i}", flush=True)
        for i, person in enumerate(people):
            project = project_rows[i % projects]
            manifest["users"].append(
                {
                    "username": person.username,
                    "task": user_tasks[person.username],
                    "project": str(project.pk),
                    "project_url": reverse("management:project-detail", args=[project.pk]),
                }
            )
        manifest["counts"] = {
            "projects": projects,
            "tasks": Task.objects.count(),
            "catalog": Service.objects.count() + ITProcess.objects.count(),
            "audit": AuditEvent.objects.count(),
            "users": users,
            "contracts": Contract.objects.count(),
        }
    manifest["audit"] = verify_chain()
    return manifest


if __name__ == "__main__":
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "tests.settings.performance")
    import django

    django.setup()
    parser = argparse.ArgumentParser(description=__doc__)
    for name, default in (
        ("projects", 100),
        ("tasks", 10000),
        ("catalog", 1000),
        ("history", 100000),
        ("users", 150),
    ):
        parser.add_argument(f"--{name}", type=int, default=default)
    parser.add_argument("--output", default="/app/staticfiles/performance-manifest.json")
    parser.add_argument(
        "--check-empty", action="store_true", help="Refuse existing application data before migrations"
    )
    args = vars(parser.parse_args())
    if args.pop("check_empty"):
        check_empty_database()
        raise SystemExit(0)
    output = args.pop("output")
    # Check artifact permissions before committing a large fixture transaction.
    target = Path(output)
    with tempfile.NamedTemporaryFile(mode="w", dir=target.parent, delete=False) as stream:
        temporary = Path(stream.name)
        try:
            json.dump(seed(**args), stream, indent=2)
            stream.flush()
            os.fsync(stream.fileno())
            temporary.replace(target)
        except BaseException:
            temporary.unlink(missing_ok=True)
            raise
