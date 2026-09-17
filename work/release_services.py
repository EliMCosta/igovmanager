"""Project release summaries and module-owned responsibilities."""

from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.urls import reverse
from django.utils import timezone
from django.utils.text import format_lazy
from django.utils.translation import gettext, gettext_lazy

from core.localization import localized_date
from governance.release_models import Release, ReleaseStage
from governance.services.releases import RELEASE_CAP, require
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
            "blockers": delivery_blockers(stage) + ([stage.blocker] if stage.blocker else []),
        }
        for stage in stages
    ]


class ReleaseTaskAdapter:
    source_type = "release"

    def can_view(self, *, user, task):
        from governance.release_api import scoped

        return scoped(user, Release).filter(pk=task.source_object_id).exists()

    def apply_assignment(self, *, task, assignee, actor):
        release = Release.objects.get(pk=task.source_object_id)
        require(actor, RELEASE_CAP, "reassign", release.unit_id)
        if release.state != "DRAFT" or not assignee:
            raise PermissionDenied(gettext("Replan the release before changing its assignee."))
        require(assignee, RELEASE_CAP, "read", release.unit_id)
        release.owner = assignee
        release.save()


register_adapter(ReleaseTaskAdapter())


@transaction.atomic
def reconcile_release_tasks():
    from work.models import Task, TaskActivity
    from work.services import upsert_source_task

    open_releases = Release.objects.exclude(state__in=["COMPLETED", "CANCELLED"])
    for release in open_releases:
        next_stage = (
            release.stages.exclude(state__in=["ACCEPTED", "ROLLED_BACK"]).order_by("position").first()
        )
        upsert_source_task(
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
    active_ids = {str(pk) for pk in open_releases.values_list("pk", flat=True)}
    for task in Task.objects.filter(source_type="release").exclude(status__in=["DONE", "CANCELLED"]):
        if task.source_object_id not in active_ids:
            task.status, task.closed_at = "DONE", timezone.now()
            task.save()
            TaskActivity.objects.create(
                task=task, event_type="SOURCE_CLOSED", description=gettext("Release closed at its source.")
            )
