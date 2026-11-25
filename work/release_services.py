"""Project release summaries and module-owned responsibilities."""

from collections import defaultdict

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import Q
from django.urls import reverse
from django.utils import timezone
from django.utils.text import format_lazy
from django.utils.translation import gettext, gettext_lazy

from core.localization import localized_date
from governance.release_models import Release, ReleaseStage
from work.adapters import SourceTaskSpec, register_adapter


def project_release_rows(actor, project_ids):
    from governance.release_api import scoped
    from governance.services.releases import task_snapshot
    from work.catalog_links import module_enabled, visible_releases
    from work.models import TaskStatus
    from work.release_models import ReleaseDelivery

    if not project_ids or not module_enabled("releases"):
        return []

    project_id_set = set(project_ids)
    stages = list(
        scoped(actor, ReleaseStage)
        .filter(release__in=visible_releases(actor))
        .filter(items__project_links__contribution__project_id__in=project_id_set)
        .select_related("release", "target")
        .prefetch_related("items__project_links__contribution")
        .distinct()
        .order_by("planned_start")
    )
    if not stages:
        return []

    stage_ids = [stage.pk for stage in stages]
    stage_version_ids = {stage.pk: {item.version_id for item in stage.items.all()} for stage in stages}
    all_version_ids = set().union(*stage_version_ids.values())
    deliveries_by_version = defaultdict(list)
    if all_version_ids:
        for row in (
            ReleaseDelivery.objects.filter(contribution__version_id__in=all_version_ids, required=True)
            .filter(Q(stage_id__in=stage_ids) | Q(stage__isnull=True))
            .select_related("task", "contribution")
        ):
            deliveries_by_version[row.contribution.version_id].append(row)

    result = []
    for stage in stages:
        local_start = timezone.localtime(stage.planned_start)
        local_end = timezone.localtime(stage.planned_end)
        stage_start_date = local_start.date()
        errors = []
        seen_deliveries = set()
        for version_id in stage_version_ids[stage.pk]:
            for row in deliveries_by_version.get(version_id, ()):
                if row.stage_id not in (None, stage.pk) or row.pk in seen_deliveries:
                    continue
                seen_deliveries.add(row.pk)
                if (
                    not row.accepted_at
                    or row.task.status != TaskStatus.DONE
                    or row.accepted_task_snapshot != task_snapshot(row.task)
                ):
                    errors.append(gettext("A mandatory delivery is without valid acceptance."))
                if row.task.due_date and row.task.due_date > stage_start_date:
                    errors.append(
                        gettext(
                            "A delivery or milestone ends after the start of the stage; replan the window."
                        )
                    )
        stage_project_ids = list(
            dict.fromkeys(
                link.contribution.project_id
                for item in stage.items.all()
                for link in item.project_links.all()
                if link.contribution.project_id in project_id_set
            )
        )
        result.append(
            {
                "project_ids": stage_project_ids,
                "id": str(stage.pk),
                "title": str(stage),
                "url": reverse("management:release-record", kwargs={"kind": "stages", "pk": stage.pk}),
                "start": local_start.isoformat(),
                "start_label": str(localized_date(local_start)),
                "end": local_end.isoformat(),
                "state": stage.state,
                "state_label": stage.get_state_display(),
                "destination": str(stage.target),
                "blockers": list(dict.fromkeys(errors)) + ([stage.display_blocker] if stage.blocker else []),
            }
        )
    return result


class ReleaseTaskAdapter:
    source_type = "release"

    def can_view(self, *, user, task):
        from governance.release_api import scoped

        return scoped(user, Release).filter(pk=task.source_object_id).exists()

    def apply_assignment(self, *, task, assignee, actor, reason=""):
        from governance.services.releases import reassign_release_owner

        release = Release.objects.filter(pk=task.source_object_id).first()
        if release is None:
            raise ValidationError(gettext("Select an existing record."))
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
    from work.services import close_source_task

    open_releases = Release.objects.exclude(state__in=["COMPLETED", "CANCELLED"])
    for release in open_releases:
        reconcile_release_task(release)
    active_ids = {str(pk) for pk in open_releases.values_list("pk", flat=True)}
    cancelled_ids = {str(pk) for pk in Release.objects.filter(state="CANCELLED").values_list("pk", flat=True)}
    for task in Task.objects.filter(source_type="release").exclude(status__in=["DONE", "CANCELLED"]):
        if task.source_object_id not in active_ids:
            close_source_task(
                source_key=task.source_key,
                cancelled=task.source_object_id in cancelled_ids,
                reason=gettext("Release closed at its source."),
            )
