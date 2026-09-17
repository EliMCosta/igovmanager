"""Separate diagnostic run; never enable instrumentation during scored traffic."""

import argparse
import cProfile
import io
import json
import os
import pstats
import time
import tracemalloc
from collections import Counter
from pathlib import Path


def profile(output, username="perf001", selected_paths=None, include_writes=False):
    from django.contrib.auth import get_user_model
    from django.db import connection
    from django.test import Client

    from work.models import Project, Task

    if (
        os.getenv("GOVTIC_PERFORMANCE") != "disposable"
        or connection.settings_dict["NAME"] != "govtic_performance"
    ):
        raise RuntimeError("Profiles require the disposable performance database")
    user = get_user_model().objects.get(username=username)
    project = Project.objects.filter(manager=user).first()
    client = Client(HTTP_HOST="localhost")
    client.force_login(user)
    paths = [
        "/manage/governance/overview/",
        "/manage/tasks/",
        "/manage/portfolio/projects/",
        "/manage/portfolio/services/",
        "/manage/portfolio/processes/",
    ]
    if project:
        paths.extend(f"/manage/portfolio/projects/{project.pk}/views/{tab}/" for tab in ("gantt", "kanban"))
    if selected_paths:
        paths = selected_paths
    output.mkdir(parents=True, exist_ok=True)
    results = []
    operations = [("GET", path, {}) for path in paths]
    if include_writes:
        task = Task.objects.filter(assignee=user, source_managed=False).first()
        if task is None:
            raise RuntimeError("No writable fixture task")
        operations.extend(
            [
                ("POST", f"/manage/tasks/{task.pk}/comment/", {"body": "Separate diagnostic profile"}),
                ("POST", "/manage/operation/exports/create/CSV/", {}),
            ]
        )
    for index, (method, path, data) in enumerate(operations):

        def request(method=method, path=path, data=data):
            response = getattr(client, method.lower())(path, data=data)
            if response.status_code != (200 if method == "GET" else 302):
                raise RuntimeError(f"Profile request failed: {method} {path}: {response.status_code}")
            return response

        if method == "GET":
            request()  # warm imports and caches
        queries = []

        def capture(execute, sql, params, many, context, queries=queries):
            start = time.perf_counter()
            try:
                return execute(sql, params, many, context)
            finally:
                queries.append({"sql": sql, "params": params, "seconds": time.perf_counter() - start})

        profiler = cProfile.Profile()
        with connection.execute_wrapper(capture):
            start = time.perf_counter()
            profiler.enable()
            response = request()
            profiler.disable()
            seconds = time.perf_counter() - start
        profiler.dump_stats(str(output / f"{index}.prof"))
        stream = io.StringIO()
        pstats.Stats(profiler, stream=stream).strip_dirs().sort_stats("cumulative").print_stats(35)
        (output / f"{index}.txt").write_text(stream.getvalue())
        peak = None
        if method == "GET":
            tracemalloc.start()
            request()
            _, peak = tracemalloc.get_traced_memory()
            tracemalloc.stop()
        plans = []
        seen = set()
        for query in sorted(queries, key=lambda q: q["seconds"], reverse=True):
            statement = query["sql"]
            if not statement.lstrip().upper().startswith("SELECT ") or statement in seen:
                continue
            seen.add(statement)
            with connection.cursor() as cursor:
                cursor.execute("EXPLAIN (FORMAT JSON) " + statement, query["params"])
                plans.append({"sql": statement, "plan": cursor.fetchone()[0]})
            if len(plans) == 3:
                break
        (output / f"{index}-plans.json").write_text(json.dumps(plans, indent=2))
        results.append(
            {
                "path": path,
                "method": method,
                "status": response.status_code,
                "seconds_profiled": seconds,
                "queries": len(queries),
                "sql_seconds": sum(q["seconds"] for q in queries),
                "peak_python_bytes": peak,
                "repeated_sql": Counter(q["sql"] for q in queries).most_common(10),
            }
        )
        (output / "profiles.json").write_text(json.dumps(results, indent=2))
        print(json.dumps(results[-1]), flush=True)
    (output / "profiles.json").write_text(json.dumps(results, indent=2))


if __name__ == "__main__":
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "tests.settings.performance")
    import django

    django.setup()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=Path("/tmp/performance-profile"))
    parser.add_argument("--username", default="perf001")
    parser.add_argument("--path", action="append")
    parser.add_argument("--include-writes", action="store_true")
    args = parser.parse_args()
    profile(args.output, args.username, args.path, args.include_writes)
