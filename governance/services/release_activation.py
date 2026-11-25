"""Confirm external availability independently from installation and functional acceptance."""

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import transaction
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy

from core.models import BackgroundJob
from governance.release_models import Release, ReleaseStage
from governance.services import releases
from governance.services.service_management import (
    authorization_blockers,
    consolidate_change,
    queue_execution_evidence,
)
from integrations.release_models import ReleaseExecution


def validate_activation(stage, actor, action):
    releases.require(
        actor,
        releases.EXECUTE_CAP if action == "ACTIVATE" else releases.ROLLBACK_CAP,
        "execute",
        stage.unit_id,
    )
    if (
        not stage.activation_required
        or not stage.executor.enabled
        or not stage.executor.supports_activation
        or stage.executor.protocol_version != 2
    ):
        raise ValidationError(_("This stage does not support external activation."))
    if not stage.functional_accepted_at or not stage.accepted_by_id:
        raise ValidationError(_("Record functional acceptance before activation."))
    releases.require(stage.accepted_by, releases.RELEASE_CAP, "approve", stage.unit_id)
    if stage.accepted_by_id != (stage.acceptance_owner_id or stage.release.owner_id):
        raise ValidationError(_("The acceptance authority changed."))
    if action == "ACTIVATE":
        releases.require(stage.release.approved_by, releases.RELEASE_CAP, "approve", stage.unit_id)
        if releases.release_snapshot(stage.release) != stage.release.approval_snapshot:
            raise ValidationError(_("Release planning changed after authorization."))
        if stage.release.state not in {"APPROVED", "RUNNING"}:
            raise ValidationError(_("The release is not authorized."))
        if not stage.planned_start <= timezone.now() < stage.planned_end:
            raise ValidationError(_("Activation is outside the authorized window."))
        if stage.change_id:
            # A deployed and accepted production stage may already have consolidated its change.
            if stage.change.status not in {"APPROVED", "IMPLEMENTED"}:
                raise ValidationError(_("Activation requires an approved change."))
            blockers = authorization_blockers(stage.change, actor)
            if blockers:
                raise ValidationError(blockers)
        if stage.target.environment == "PRODUCTION" and not stage.change_id:
            raise ValidationError(_("Production requires an approved change."))
    current = releases.state_map(stage.target)
    proposed = {k: row.available for k, row in current.items() if row.available_id}
    any_available = False
    for version in releases.stage_versions(stage):
        releases.require_version(actor, version)
        row = current.get(version.target_key)
        if not row or row.installed_id != version.pk:
            raise ValidationError(_("The installed version no longer matches this stage."))
        if action == "ACTIVATE":
            proposed[version.target_key] = version
        else:
            if row.available_id not in {version.pk, None}:
                raise ValidationError(_("The available version no longer matches this stage."))
            if row.available_id == version.pk:
                any_available = True
            proposed.pop(version.target_key, None)
    if action == "DEACTIVATE" and not any_available:
        raise ValidationError(_("No items on this stage are currently available to deactivate."))
    releases.resolve_dependencies(proposed)


@transaction.atomic
def start_activation(*, actor, stage, action, notes):
    releases.lock_releases()
    stage = ReleaseStage.objects.select_for_update().get(pk=stage.pk)
    if stage.state != ("DEPLOYED" if action == "ACTIVATE" else "ACCEPTED") or not notes.strip():
        raise ValidationError(_("Select a confirmed stage and record the operation reason."))
    from governance.services.execution_authority import require_source_execution

    require_source_execution(stage.release)
    if action == "ACTIVATE" and stage.change_id:
        require_source_execution(stage.change)
    validate_activation(stage, actor, action)
    if ReleaseExecution.objects.filter(
        stage__target=stage.target, state__in=["QUEUED", "RUNNING", "VERIFYING"]
    ).exists():
        raise ValidationError(_("The destination has an unconfirmed operation."))
    callback_base = settings.RELEASE_CALLBACK_BASE_URL.rstrip("/")
    if not callback_base:
        raise ValidationError(_("Configure the release callback URL."))
    from integrations.security import normalized_origin

    normalized_origin(callback_base)
    current = releases.state_map(stage.target)
    target_versions = [
        v
        for v in releases.stage_versions(stage)
        if action != "DEACTIVATE"
        or (current.get(v.target_key) is not None and current[v.target_key].available_id == v.pk)
    ]
    operation = ReleaseExecution(
        stage=stage,
        executor=stage.executor,
        action=action,
        requested_by=actor,
        bindings={"previous_stage_state": stage.state},
    )
    operation.payload = {
        "schema_version": 2,
        "operation_id": str(operation.pk),
        "release_id": str(stage.release_id),
        "stage_id": str(stage.pk),
        "action": action,
        "destination": {
            "id": str(stage.target_id),
            "environment": stage.target.environment,
            "audience": stage.target.audience,
        },
        "items": [
            {
                "item_key": v.target_key,
                "version_id": str(v.pk),
                "sha256": (
                    (v.guiding_revision.source_sha256 if v.guiding_revision.file else "")
                    if v.guiding_revision_id
                    else v.sha256
                ),
            }
            for v in target_versions
        ],
        "callback_url": settings.RELEASE_CALLBACK_BASE_URL.rstrip("/")
        + reverse("release-callback", args=[operation.pk]),
    }
    operation.save()
    stage.state = "RUNNING"
    stage.blocker, stage.blocker_i18n = "", {}
    stage.save()
    releases.reopen_release(stage.release)
    BackgroundJob.enqueue(
        "release.dispatch",
        {"execution_id": str(operation.pk)},
        unique_key=f"release-dispatch:{operation.pk}",
    )
    releases.event(stage.release, actor, action, notes, stage)
    return operation


def finish_activation(operation, data, actor=None):
    stage = operation.stage
    current = releases.state_map(stage.target)
    success = data["status"] == "SUCCEEDED"
    for result in data["items"]:
        if result["status"] == "SUCCEEDED":
            row = current.get(result["item_key"])
            if row is None:
                raise ValidationError(_("The installed version no longer matches this stage."))
            row.available_id = result["version_id"] if operation.action == "ACTIVATE" else None
            row.confirmation_notes = result["evidence"]
            row.confirmed_at, row.confirmed_by = timezone.now(), actor or operation.requested_by
            row.save()
    stage.state = (
        ("ACCEPTED" if operation.action == "ACTIVATE" else "DEPLOYED")
        if success
        else operation.bindings.get("previous_stage_state", "FAILED")
    )
    if success and stage.state == "ACCEPTED":
        stage.accepted_at = timezone.now()
    stage.save()
    operation.state, operation.result, operation.completed_at = data["status"], data, timezone.now()
    operation.error = ""
    operation.save()
    releases.event(
        stage.release,
        actor,
        stage.state,
        gettext_lazy("Availability confirmed by the executor.")
        if success
        else gettext_lazy("Activation failed; the stage's previous state was restored."),
        stage,
    )

    queue_execution_evidence(operation)
    if (
        success
        and stage.state == "ACCEPTED"
        and stage.target.environment == "PRODUCTION"
        and stage.target.audience in stage.target.GENERAL_AUDIENCES
    ):
        releases.project_catalog(
            releases.stage_versions(stage),
            actor=actor or operation.requested_by,
            evidence=f"{stage.release} · {stage.title}: {stage.acceptance_notes}",
        )
    if stage.change_id:
        consolidate_change(stage.change)
    release = stage.release
    if not releases.complete_if_done(release, actor) and release.state == Release.State.COMPLETED:
        releases.reopen_release(release)
    return {"accepted": True}
