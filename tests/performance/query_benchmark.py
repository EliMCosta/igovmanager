"""Measure the task authorization path independently of HTTP/profile overhead."""

import json
import os
import time


def main():
    import django

    django.setup()
    from django.contrib.auth import get_user_model
    from django.db import connection

    from work.permissions import task_queryset_for_user

    if (
        os.getenv("GOVTIC_PERFORMANCE") != "disposable"
        or connection.settings_dict["NAME"] != "govtic_performance"
    ):
        raise RuntimeError("Query benchmark requires the isolated performance database")
    user = get_user_model().objects.get(username="perf001")
    for repetition in range(3):
        queries = 0

        def count(execute, sql, params, many, context):
            nonlocal queries
            queries += 1
            return execute(sql, params, many, context)

        started, cpu = time.perf_counter(), time.process_time()
        with connection.execute_wrapper(count):
            tasks = list(task_queryset_for_user(user)[:30])
        print(
            json.dumps(
                {
                    "repetition": repetition,
                    "query_count": queries,
                    "rows": len(tasks),
                    "seconds": time.perf_counter() - started,
                    "cpu_seconds": time.process_time() - cpu,
                }
            ),
            flush=True,
        )


if __name__ == "__main__":
    main()
