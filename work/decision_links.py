"""Cross-references between authorized decisions and their current responsibility tasks."""

from django.db.models import Q
from django.urls import reverse

from .models import Task
from .permissions import task_queryset_for_user


def attach_decision_tasks(user, decisions, visible_rows):
    from governance.services.grc_work import PENDING

    by_source = {}
    for row in decisions:
        by_source.setdefault((row["source_type"], row["source_object_id"]), []).append(row)
    if not by_source:
        for task in visible_rows:
            task.related_decision_url = ""
        return {}
    tasks = task_queryset_for_user(
        user,
        Task.objects.filter(source_managed=True, source_object_id__in={key[1] for key in by_source}).exclude(
            status__in=["DONE", "CANCELLED"]
        ),
    )
    matches = {}
    for task in tasks:
        model = task.source_snapshot.get("model_label") or task.source_type
        rows = by_source.get((model, task.source_object_id), [])
        if not rows:
            continue
        # Execution and review can coexist for one record. Only the current decision's
        # responsibility is a match, never an unrelated task with the same destination URL.
        if model == "compliance.controlassessment":
            same_responsibility = task.source_key.endswith(":reviewer")
        else:
            pending = PENDING.get(model)
            live = bool(pending) and (isinstance(pending, (dict, Q)) or rows[0]["source_state"] in pending)
            same_responsibility = task.source_key.endswith(":grc-pending") and len(rows) == 1 and live
        if not same_responsibility:
            continue
        for row in rows:
            row["task_url"] = reverse("management:task-detail", args=[task.pk])
            matches[task.pk] = row["url"]
    for task in visible_rows:
        task.related_decision_url = matches.get(task.pk, "")
    return matches
