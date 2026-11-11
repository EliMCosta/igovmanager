"""Project release summaries and module-owned responsibilities."""

from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.urls import reverse
from django.utils import timezone
from django.utils.text import format_lazy
from django.utils.translation import gettext, gettext_lazy

from core.localization import localized_date
from governance.release_models import Release, ReleaseStage
from work.adapters import SourceTaskSpec, register_adapter


def project_release_rows(actor, project_ids):
    from governance.release_api import scoped
    from governance.services.releases import delivery_blockers
    from work.catalog_links import module_enabled, visible_releases

    if not module_enabled("releases"):
        return []

    stages = (
        scoped(actor, ReleaseStage)
        .filter(release__in=visible_releases(actor))
        .filter(items__project_links__contribution__project_id__in=project_ids)
        .select_related("release", "target")
        .distinct()
        .order_by("planned_start")
    )
    return [
        {
            "project_ids": list(
                stage.items.filter(project_links__contribution__project_id__in=project_ids)
                .values_list("project_links__contribution__project_id", flat=True)
                .distinct()
            ),
            "id": str(stage.pk),
            "title": str(stage),
            "url": reverse("management:release-record", kwargs={"kind": "stages", "pk": stage.pk}),
            "start": stage.planned_start.isoformat(),
            "start_label": str(localized_date(timezone.localtime(stage.planned_start))),
            "end": stage.planned_end.isoformat(),
            "state": stage.state,
            "state_label": stage.get_state_display(),
            "destination": str(stage.target),
            "blockers": delivery_blockers(stage) + ([stage.display_blocker] if stage.blocker else []),
        }
        for stage in stages
    ]


class ReleaseTaskAdapter:
    source_type = "release"

    def can_view(self, *, user, task):
        from governance.release_api import scoped

        return scoped(user, Release).filter(pk=task.source_object_id).exists()

    def apply_assignment(self, *, task, assignee, actor, reason=""):
        from governance.services.releases import reassign_release_owner

        release = Release.objects.get(pk=task.source_object_id)
        if not assignee:
            raise PermissionDenied(
                gettext("The origin of this responsibility requires a responsible person.")
            )
        reassign_release_owner(release, actor, assignee, reason=reason or gettext("Task assigned"))


register_adapter(ReleaseTaskAdapter())


@transaction.atomic
def reconcile_release_task(release):
    from work.services import close_source_task, upsert_source_task

    if release.state in {"COMPLETED", "CANCELLED"}:
        close_source_task(
            source_key=f"release:{release.pk}:coordinate", cancelled=release.state == "CANCELLED"
        )
        return
    next_stage = release.stages.exclude(state__in=["ACCEPTED", "ROLLED_BACK"]).order_by("position").first()
    return upsert_source_task(
        SourceTaskSpec(
            source_type="release",
            source_object_id=str(release.pk),
            responsibility_key="coordinate",
            title=format_lazy(gettext_lazy("Coordinate release: {value0}"), value0=f"{release.code}"),
            unit_id=str(release.unit_id),
            assignee_id=release.owner_id,
            description=next_stage.blocker or str(next_stage) if next_stage else release.title,
            domain="releases",
            source_url=reverse("management:release-detail", kwargs={"pk": release.pk}),
            due_date=timezone.localdate(next_stage.planned_start) if next_stage else None,
            snapshot={"release": str(release.pk)},
        )
    )


@transaction.atomic
def reconcile_release_tasks():
    from work.models import Task
    from work.services import _task_activity

    open_releases = Release.objects.exclude(state__in=["COMPLETED", "CANCELLED"])
    for release in open_releases:
        reconcile_release_task(release)
    active_ids = {str(pk) for pk in open_releases.values_list("pk", flat=True)}
    for task in Task.objects.filter(source_type="release").exclude(status__in=["DONE", "CANCELLED"]):
        if task.source_object_id not in active_ids:
            task.status, task.closed_at = "DONE", timezone.now()
            task.save()
            _task_activity(task, None, "SOURCE_CLOSED", gettext_lazy("Release closed at its source."))
