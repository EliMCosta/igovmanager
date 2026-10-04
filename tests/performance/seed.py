"""Run with python -m tests.performance.seed inside the isolated initialization container."""

import argparse
import json
import os
import tempfile
import time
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
            if c.startswith(resources)
            and c.rsplit(".", 1)[-1] in {"read", "create", "update", "export", "assign", "delete", "execute"}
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
        manifest["work"] = _seed_work(people, units, project_rows, role, reader, start)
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


def _seed_work(people, units, project_rows, role, reader, start):
    """Unit-scoped users, source/pool tasks, dependency chains, PPM groupings and Scrum."""
    from django.contrib.auth import get_user_model
    from django.utils import timezone

    from core.models import BackgroundJob, JobStatus, RoleAssignment
    from governance.models import DecisionStatus, GovernanceBody, GovernanceDecision, Service
    from governance.services.planning_solutions import execution_scope_snapshot
    from tests.support.planning_helpers import plan_execution
    from work.models import PlanningActionProjectLink, ProjectMember
    from work.ppm_services import associate, save_group
    from work.project_services import save_dependency
    from work.reconciliation import reconcile_operational_tasks
    from work.scrum_services import save_scrum
    from work.services import create_project, create_task, transition_project, update_project

    actor, today = people[0], timezone.localdate()
    # Every module stays enabled: one authorized plan action covers all projects so they can start.
    for project in project_rows:
        project.services.add(Service.objects.filter(unit=project.unit).order_by("name").first())
    plan_execution(project=project_rows[0])
    action = PlanningActionProjectLink.objects.get(project=project_rows[0]).action
    for project in project_rows:
        if project != project_rows[0]:
            PlanningActionProjectLink.objects.create(
                action=action,
                project=project,
                created_by=actor,
                scope_snapshot=execution_scope_snapshot(action, project),
            )
        transition_project(actor=actor, project=project, target_status="ACTIVE")
    scoped = []
    # Unit-scoped managers and plain participants exercise the non-global access path.
    for i in range(10):
        manager = get_user_model().objects.create_user(
            username=f"perfs{i:03d}", password="GovticPerformance!2026", first_name="Scoped", last_name=str(i)
        )
        RoleAssignment.objects.create(user=manager, role=role, unit=units[i % 5])
        participant = get_user_model().objects.create_user(
            username=f"perfr{i:03d}", password="GovticPerformance!2026", first_name="Reader", last_name=str(i)
        )
        RoleAssignment.objects.create(user=participant, role=reader, unit=units[i % 5])
        scoped += [manager, participant]
    for i, person in enumerate(scoped):
        unit = units[(i // 2) % 5]
        own = [p for p in project_rows if p.unit_id == unit.pk][:5]
        for project in own:
            ProjectMember.objects.create(project=project, user=person, unit=unit, added_by=actor)
        for n in range(10):
            create_task(
                actor=actor,
                title=f"Scoped task {i:03d}-{n}",
                assignee=person,
                project=own[n % len(own)],
                scheduling_mode="MANUAL",
                start_date=start,
                due_date=start + timedelta(days=30),
            )
    # Unassigned open tasks reach the per-task pool checks for non-global users.
    for i in range(500):
        create_task(
            actor=actor,
            title=f"Pool task {i:04d}",
            required_role=role,
            project=project_rows[i % len(project_rows)],
            scheduling_mode="MANUAL",
            start_date=start,
            due_date=start + timedelta(days=30),
        )
    # Source-managed responsibility tasks (open and closed history) and operation alerts.
    bodies = [
        GovernanceBody.objects.create(
            code=f"PERF-{i}", name=f"Body {i}", unit=unit, mandate="Fixture", chair=actor
        )
        for i, unit in enumerate(units)
    ]
    decisions, owners = [], (scoped + people)[: len(scoped) + 60]
    started = time.perf_counter()
    for i in range(600):
        decisions.append(
            GovernanceDecision.objects.create(
                reference=f"PERF-DEC-{i:04d}",
                title=f"Performance decision {i:04d}",
                unit=units[i % 5],
                decision_body=bodies[i % 5],
                decided_on=today,
                decision="Fixture",
                rationale="Fixture",
                owner=owners[i % len(owners)],
                due_date=today + timedelta(days=30),
                status=DecisionStatus.OPEN,
            )
        )
        if i % 100 == 0:
            print(f"decisions: {i}", flush=True)
    for decision in decisions[::3]:
        decision.status = DecisionStatus.IMPLEMENTED
        decision.save()
    source_seconds = time.perf_counter() - started
    BackgroundJob.objects.bulk_create(
        BackgroundJob(job_type="performance.fixture", payload={"n": i}, status=JobStatus.DEAD)
        for i in range(20)
    )
    reconcile_operational_tasks()
    # Cross-project finish-to-start chains of five projects each.
    dependencies = 0
    for chain in range(10):
        previous = None
        for step in range(5):
            project = project_rows[(chain * 5 + step) % len(project_rows)]
            task = create_task(
                actor=actor,
                title=f"Chain {chain}-{step}",
                required_role=role,
                project=project,
                scheduling_mode="MANUAL",
                start_date=start + timedelta(days=35 * step),
                due_date=start + timedelta(days=35 * step + 30),
            )
            if previous:
                save_dependency(actor=actor, predecessor=previous, successor=task)
                dependencies += 1
            previous = task
    # Programs of five projects, grouped into two portfolios.
    period = {"planned_start": start, "planned_end": start + timedelta(days=365)}
    portfolios = [
        save_group(
            actor=actor,
            kind="portfolio",
            values={
                "code": f"PERF-PF-{i}",
                "title": f"Performance portfolio {i}",
                "description": "Fixture",
                "objective": "Fixture",
                "manager": actor,
                **period,
            },
        )
        for i in range(2)
    ]
    for i in range(10):
        unit = units[i % 5]
        program = save_group(
            actor=actor,
            kind="program",
            values={
                "code": f"PERF-PG-{i}",
                "title": f"Performance program {i}",
                "description": "Fixture",
                "objective": "Fixture",
                "unit": unit,
                "manager": actor,
                **period,
            },
        )
        associate(actor=actor, parent=portfolios[i % 2], child=program)
        for project in [p for p in project_rows if p.unit_id == unit.pk][i // 5 * 5 : i // 5 * 5 + 5]:
            associate(actor=actor, parent=program, child=project)
    # Scrum projects with a backlog and consecutive sprints.
    for i in range(5):
        project = create_project(
            actor=actor,
            manager=actor,
            unit=units[i],
            code=f"PERF-SCRUM-{i}",
            title=f"Performance scrum {i}",
            description="Reproducible performance fixture",
            planned_start=today,
            planned_end=today + timedelta(days=365),
        )
        project = update_project(
            actor=actor, project=project, approach="SCRUM", manager_role="SCRUM_MASTER", scrum_enabled=True
        )
        for n in range(40):
            save_scrum(actor=actor, project=project, kind="backlog", values={"title": f"Item {n}"})
        for n in range(3):
            save_scrum(
                actor=actor,
                project=project,
                kind="sprints",
                values={
                    "title": f"Sprint {n}",
                    "goal": "Fixture",
                    "start_date": today + timedelta(days=14 * n),
                    "end_date": today + timedelta(days=14 * n + 13),
                },
            )
    return {
        "scoped_users": [u.username for u in scoped],
        "dependencies": dependencies,
        "source_save_seconds": round(source_seconds, 1),
    }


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
