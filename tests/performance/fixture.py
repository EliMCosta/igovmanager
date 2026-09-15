"""Configure the isolated SMTP integration and task notification recipients."""

import json
import os
import statistics
import time


def prepare():
    from django.contrib.auth import get_user_model
    from django.core.mail import send_mail
    from django.db import connection

    from work.models import Task, TaskFollower

    if (
        os.getenv("GOVTIC_PERFORMANCE") != "disposable"
        or connection.settings_dict["NAME"] != "govtic_performance"
    ):
        raise RuntimeError("SMTP fixture requires the isolated performance database")
    user = get_user_model().objects.get(username="perf000")
    user.email = "performance@example.invalid"
    user.save(update_fields=["email"])
    # The project creator can already see these tasks. Following one task per
    # active identity exercises real notification jobs after comment writes.
    for owner_id in get_user_model().objects.filter(username__startswith="perf").values_list("pk", flat=True):
        task = Task.objects.filter(assignee_id=owner_id, source_managed=False).order_by("created_at").first()
        if task:
            TaskFollower.objects.get_or_create(task=task, user=user)
    timings = []
    for _ in range(5):
        started = time.perf_counter()
        if send_mail("Performance fixture probe", "Local SMTP only", None, [user.email]) != 1:
            raise RuntimeError("SMTP fixture did not accept the probe")
        timings.append((time.perf_counter() - started) * 1000)
    print(
        json.dumps(
            {
                "integration": "isolated-mailpit-smtp",
                "probe_latency_ms": timings,
                "median_ms": statistics.median(timings),
                "included_in_application_budget": False,
            }
        )
    )


if __name__ == "__main__":
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "tests.settings.performance")
    import django

    django.setup()
    prepare()
