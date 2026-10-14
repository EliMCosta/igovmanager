"""Measure hot work paths in-process on the seeded performance database.

Each scenario runs once to warm caches, then REPEAT times; writes roll back so
every repetition and every run sees the same dataset. Prints one JSON line per
scenario with the median wall time and the query count of the last repetition.
"""

import json
import os
import statistics
import sys
import time

REPEAT = int(os.getenv("PERF_REPEAT", "5"))
PROFILE = os.getenv("PERF_PROFILE") == "1"


def main(selected=()):
    import django

    django.setup()
    from datetime import timedelta

    from django.conf import settings

    # In-process runs have no collectstatic manifest; asset URLs are irrelevant here.
    settings.STORAGES = {
        **settings.STORAGES,
        "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
    }

    from django.contrib.auth import get_user_model
    from django.db import connection, transaction
    from django.test import Client
    from django.urls import reverse

    from governance.models import GovernanceDecision
    from work.board_views import move_task
    from work.models import Project, Task
    from work.permissions import task_queryset_for_user
    from work.ppm_models import ManagementPortfolio
    from work.services import transition_task

    if (
        os.getenv("GOVTIC_PERFORMANCE") != "disposable"
        or connection.settings_dict["NAME"] != "govtic_performance"
    ):
        raise RuntimeError("Query benchmark requires the isolated performance database")
    users = {
        u.username: u
        for u in get_user_model().objects.filter(username__in=["perf001", "perfs000", "perfr000"])
    }
    chain = Task.objects.get(title="Chain 0-2").project
    scrum = Project.objects.get(code="PERF-SCRUM-0")
    portfolio = ManagementPortfolio.objects.get(code="PERF-PF-0")
    decision = GovernanceDecision.objects.filter(status="OPEN").order_by("reference").first()
    # Project managers open their own Gantt and Scrum views.
    users["chain-manager"], users["scrum-manager"] = chain.manager, scrum.manager
    clients = {}
    for name, user in users.items():
        clients[name] = Client(HTTP_HOST="localhost")
        clients[name].force_login(user)

    def get(username, url):
        def run():
            response = clients[username].get(url)
            assert response.status_code == 200, (url, response.status_code)

        return run

    def movable(username):
        return (
            Task.objects.filter(assignee=users[username], status="TODO", project__isnull=False)
            .order_by("pk")
            .first()
        )

    def board_move(username):
        def run():
            task = movable(username)
            move_task(
                actor=users[username],
                task=task,
                version=task.updated_at.isoformat(),
                target_status="IN_PROGRESS",
            )

        return run

    def chain_transition():
        task = Task.objects.select_related("project__manager").get(title="Chain 0-0")
        transition_task(actor=task.project.manager, task=task, target_status="IN_PROGRESS")

    def source_save():
        item = GovernanceDecision.objects.get(pk=decision.pk)
        item.due_date += timedelta(days=1)
        item.save()

    workspace = lambda project, tab: reverse("management:project-workspace", args=[project.pk, tab])  # noqa: E731
    scenarios = {
        "task_queryset:global": (lambda: list(task_queryset_for_user(users["perf001"])[:30]), False),
        "task_queryset:scoped": (lambda: list(task_queryset_for_user(users["perfs000"])[:30]), False),
        "task_queryset:reader": (lambda: list(task_queryset_for_user(users["perfr000"])[:30]), False),
        "task_list:global": (get("perf001", reverse("management:task-list")), False),
        "task_list:scoped": (get("perfs000", reverse("management:task-list")), False),
        "task_list_pools:scoped": (get("perfs000", reverse("management:task-list") + "?tab=pools"), False),
        "task_api:global": (get("perf001", "/api/v1/tasks/"), False),
        "task_api:scoped": (get("perfs000", "/api/v1/tasks/"), False),
        "board_move:global": (board_move("perf001"), True),
        "board_move:scoped": (board_move("perfs000"), True),
        "chain_transition": (chain_transition, True),
        "source_save": (source_save, True),
        "project_api:global": (get("perf001", "/api/v1/portfolio/projects/"), False),
        "project_list:global": (get("perf001", reverse("management:project-list")), False),
        "project_list:scoped": (get("perfs000", reverse("management:project-list")), False),
        "ppm_portfolio:global": (
            get("perf001", reverse("management:ppm-detail", args=["portfolio", portfolio.pk])),
            False,
        ),
        "ppm_api:global": (get("perf001", "/api/v1/portfolio/portfolio-management/portfolio/"), False),
        "gantt_page": (get("chain-manager", workspace(chain, "gantt")), False),
        "gantt_data_api": (get("chain-manager", f"/api/v1/portfolio/projects/{chain.pk}/gantt/data/"), False),
        "scrum_backlog": (get("scrum-manager", workspace(scrum, "backlog")), False),
        "service_api:global": (get("perf001", "/api/v1/portfolio/services/"), False),
    }
    for name, (run, writes) in scenarios.items():
        if selected and not any(name.startswith(prefix) for prefix in selected):
            continue
        timings = []
        for repetition in range(REPEAT + 1):
            queries, sql_seconds = 0, {}

            def count(execute, sql, params, many, context, sql_seconds=sql_seconds):
                nonlocal queries
                queries += 1
                started = time.perf_counter()
                try:
                    return execute(sql, params, many, context)
                finally:
                    sql_seconds[sql[:160]] = sql_seconds.get(sql[:160], 0) + time.perf_counter() - started

            with transaction.atomic():
                started = time.perf_counter()
                with connection.execute_wrapper(count):
                    run()
                elapsed = time.perf_counter() - started
                if writes:
                    transaction.set_rollback(True)
            if repetition:
                timings.append(elapsed)
        print(
            json.dumps(
                {
                    "scenario": name,
                    "median_ms": round(statistics.median(timings) * 1000, 1),
                    "queries": queries,
                    "sql_ms": round(sum(sql_seconds.values()) * 1000, 1),
                    **({"slowest": sorted(sql_seconds.items(), key=lambda i: -i[1])[:3]} if PROFILE else {}),
                }
            ),
            flush=True,
        )


if __name__ == "__main__":
    main(sys.argv[1:])
