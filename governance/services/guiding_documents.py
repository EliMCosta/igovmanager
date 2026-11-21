from __future__ import annotations

import hashlib
import json
from datetime import timedelta

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import ProtectedError, Q
from django.urls import reverse
from django.utils import timezone
from django.utils.text import format_lazy
from django.utils.translation import gettext, gettext_lazy

from core.localization import localized_date
from core.models import (
    AuditEvent,
    CapabilityCode,
    Notification,
    NotificationSeverity,
    RoleAssignment,
)
from core.permissions import CapabilityGrants, action_capability_candidates, has_action_capability
from core.review import (
    notify,
    record_transition,
    require_assigned_reviewer,
    reviewer_queryset,
    settle_own_requests,
    validate_reviewer,
)
from governance.models import (
    GovernanceBody,
    GuidingDocument,
    GuidingDocumentKind,
    GuidingDocumentRevision,
    GuidingDocumentRevisionState,
    GuidingDocumentSourceKind,
    GuidingDocumentVisibility,
    InstitutionalIndicatorTarget,
    InstitutionalObjective,
    InstitutionalObjectiveVersion,
    InstitutionalTheme,
    PlanningGuidingDocument,
    Publication,
    PublicationResource,
    PublicationState,
)
from governance.services.files import MAX_SAFE_PDF_SIZE, inspect_safe_pdf
from governance.services.scoped_records import scoped_governance_records
from work.project_services import lock_graph

MAX_GUIDING_DOCUMENT_SIZE = MAX_SAFE_PDF_SIZE
GUIDING_DOCUMENT_REVIEW_ROLES = (CapabilityCode.GUIDING_DOCUMENTS_REVIEW,)


def inspect_guiding_document_pdf(upload) -> tuple[str, int, str, str]:
    return inspect_safe_pdf(upload, document_label=gettext("guiding document"))


def revision_content_hash(revision: GuidingDocumentRevision, *, version: int = 2) -> str:
    if version not in {1, 2}:
        raise ValueError("Unsupported guiding document content hash version.")
    payload = {
        "document": str(revision.document_id),
        "revision": revision.revision,
        "title": revision.title,
        "summary": revision.summary,
        "issuer": revision.issuer,
        "reference": revision.reference,
        "jurisdiction": revision.jurisdiction,
        "approval_body": str(revision.approval_body_id or ""),
        "published_on": str(revision.published_on or ""),
        "effective_from": str(revision.effective_from or ""),
        "effective_to": str(revision.effective_to or ""),
        "next_review": str(revision.next_review or ""),
        "catalog_release": str(revision.catalog_release_id),
        "controls": sorted(revision.controls.values_list("code", flat=True)),
        "source_kind": revision.source_kind,
        "source_url": revision.url if revision.source_kind == GuidingDocumentSourceKind.LINK else "",
        "source_sha256": revision.source_sha256,
        "mission": revision.mission,
        "vision": revision.vision,
        "values": revision.values,
        "institutional_themes": [
            {
                "identity": str(item.pk),
                "code": item.code,
                "title": item.title,
                "description": item.description,
                "sort_order": item.sort_order,
                "visibility": item.visibility,
            }
            for item in revision.institutional_themes.order_by("sort_order", "code")
        ],
        "institutional_objectives": [
            {
                "identity": str(item.objective_id),
                "code": item.objective.code,
                "title": item.title,
                "description": item.description,
                "expected_outcome": item.expected_outcome,
                "theme": str(item.theme_id or ""),
                "sort_order": item.sort_order,
                "visibility": item.visibility,
                "targets": [
                    {
                        "indicator": str(target.indicator_id),
                        "fiscal_year": target.fiscal_year,
                        "target_value": str(target.target_value),
                        # Version 1 did not hash reference values, including non-null ones.
                        **(
                            {"baseline_value": str(target.baseline_value)}
                            if version >= 2 and target.baseline_value is not None
                            else {}
                        ),
                    }
                    for target in item.indicator_targets.order_by("indicator__code", "fiscal_year")
                ],
            }
            for item in revision.institutional_objective_versions.select_related("objective").order_by(
                "sort_order", "objective__code"
            )
        ],
    }
    return hashlib.sha256(
        json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


EDITABLE_REVISION_STATES = (GuidingDocumentRevisionState.DRAFT, GuidingDocumentRevisionState.RETURNED)
OPEN_REVISION_STATES = (*EDITABLE_REVISION_STATES, GuidingDocumentRevisionState.REVIEW)


def has_review_in_progress(document: GuidingDocument) -> bool:
    return document.revisions.filter(state__in=OPEN_REVISION_STATES).exists()


def next_revision_number(document: GuidingDocument) -> int:
    return (document.revisions.order_by("-revision").values_list("revision", flat=True).first() or 0) + 1


def approval_body_choices(document: GuidingDocument, actor):
    """Active bodies with no unit or in the document's unit, within the actor's governance scope."""
    return scoped_governance_records(
        GovernanceBody.objects.filter(Q(unit__isnull=True) | Q(unit_id=document.unit_id), active=True),
        actor,
        roles=(CapabilityCode.GOVERNANCE_MANAGE,),
    )


def _source_fields(*, source_kind, upload=None, url: str = "") -> dict:
    """The fields a PDF or official link sets; a PDF revision without an upload keeps its current file."""
    if source_kind == GuidingDocumentSourceKind.LINK:
        if upload:
            raise ValidationError({"file": gettext("A link revision cannot have a file.")})
        if not url:
            raise ValidationError({"url": gettext("Report the official link.")})
        return {
            "source_kind": source_kind,
            "file": "",
            "url": url,
            "original_name": "",
            "size": 0,
            "mime_type": "text/uri-list",
            "source_sha256": hashlib.sha256(url.encode()).hexdigest(),
        }
    if url:
        raise ValidationError({"url": gettext("A file revision cannot have official link.")})
    if not upload:
        return {"source_kind": GuidingDocumentSourceKind.FILE, "url": ""}
    try:
        name, size, mime_type, digest = inspect_guiding_document_pdf(upload)
    except ValidationError as exc:
        raise ValidationError({"file": exc.messages}) from exc
    return {
        "source_kind": GuidingDocumentSourceKind.FILE,
        "file": upload,
        "url": "",
        "original_name": name,
        "size": size,
        "mime_type": mime_type,
        "source_sha256": digest,
    }


def _validate_revision_inputs(revision: GuidingDocumentRevision, actor, controls) -> None:
    if revision.source_kind == GuidingDocumentSourceKind.FILE and not revision.file:
        raise ValidationError({"file": gettext("Select the PDF file.")})
    if (
        revision.approval_body_id
        and not approval_body_choices(revision.document, actor).filter(pk=revision.approval_body_id).exists()
    ):
        raise ValidationError(
            {
                "approval_body": gettext(
                    "Select a valid choice. That choice is not one of the available choices."
                )
            }
        )
    if revision.document.kind == GuidingDocumentKind.INSTITUTIONAL_PLAN:
        if revision.catalog_release_id or controls:
            raise ValidationError(gettext("Organizational plans do not use catalogs or SCF controls."))
        return
    if not revision.catalog_release_id:
        raise ValidationError(
            {"catalog_release": gettext("Select the SCF catalog applicable to the document.")}
        )
    if not controls:
        raise ValidationError({"controls": gettext("Select at least one SCF control.")})
    if any(control.release_id != revision.catalog_release_id for control in controls):
        raise ValidationError({"controls": gettext("All controls must belong to the selected catalog.")})
    if deprecated := [control.code for control in controls if control.deprecated]:
        raise ValidationError(
            {
                "controls": gettext("Select a valid choice. %(value)s is not one of the available choices.")
                % {"value": deprecated[0]}
            }
        )


def _save_revision(revision, actor, controls, source: dict) -> None:
    for field, value in source.items():
        setattr(revision, field, value)
    _validate_revision_inputs(revision, actor, controls)
    revision.content_hash = ""
    revision.full_clean(exclude=["content_hash", "controls"])
    revision.save()
    revision.controls.set(controls)


@transaction.atomic
def create_revision(
    revision: GuidingDocumentRevision, actor, *, controls=(), source_kind, upload=None, url: str = ""
) -> GuidingDocumentRevision:
    """Save an unsaved revision of its document as the next draft; the caller checks the actor's grant."""
    source = _source_fields(source_kind=source_kind, upload=upload, url=url)
    document = GuidingDocument.objects.select_for_update().get(pk=revision.document_id)
    if has_review_in_progress(document):
        raise ValidationError(gettext("The document already has a review in progress."))
    revision.document = document
    revision.revision = next_revision_number(document)
    revision.created_by = actor
    _save_revision(revision, actor, list(controls), source)
    if document.kind == GuidingDocumentKind.INSTITUTIONAL_PLAN and document.current_revision_id:
        clone_institutional_content(document.current_revision, revision)
    return revision


@transaction.atomic
def update_revision(
    revision: GuidingDocumentRevision, actor, *, controls=None, source_kind, upload=None, url: str = ""
) -> GuidingDocumentRevision:
    """Save the changed fields of a draft or returned revision; controls=None keeps the mapped ones."""
    source = _source_fields(source_kind=source_kind, upload=upload, url=url)
    lock_graph()
    state, document_id, previous_file = (
        GuidingDocumentRevision.objects.select_for_update()
        .values_list("state", "document_id", "file")
        .get(pk=revision.pk)
    )
    if state not in EDITABLE_REVISION_STATES:
        raise ValidationError(gettext("Only editable revisions can be changed."))
    if revision.document_id != document_id:
        raise ValidationError({"document": gettext("A revision cannot be moved to another document.")})
    if controls is None:
        controls = revision.controls.all()
    _save_revision(revision, actor, list(controls), source)
    record_transition(revision, actor, "EDIT")
    if previous_file and revision.file.name != previous_file:
        storage = GuidingDocumentRevision._meta.get_field("file").storage
        transaction.on_commit(lambda: storage.delete(previous_file))
    return revision


@transaction.atomic
def save_revision_source(revision: GuidingDocumentRevision, *, upload=None, url: str = ""):
    if revision.state not in EDITABLE_REVISION_STATES:
        raise ValidationError(gettext("Only drafts accept change of source."))
    kind = GuidingDocumentSourceKind.LINK if url and not upload else GuidingDocumentSourceKind.FILE
    for field, value in _source_fields(source_kind=kind, upload=upload, url=url).items():
        setattr(revision, field, value)
    if not revision.file and not revision.url:
        raise ValidationError(gettext("Provide a PDF file or an official link."))
    revision.full_clean(exclude=["content_hash"])
    revision.save()
    return revision


def validate_revision_content(revision: GuidingDocumentRevision) -> None:
    if revision.approval_body_id and not revision.approval_body.active:
        raise ValidationError(gettext("Select an active approving body."))
    if revision.document.kind == GuidingDocumentKind.INSTITUTIONAL_PLAN:
        if (
            revision.effective_from
            and revision.effective_to
            and InstitutionalIndicatorTarget.objects.filter(
                institutional_objective_version__document_revision=revision
            )
            .exclude(
                fiscal_year__gte=revision.effective_from.year,
                fiscal_year__lte=revision.effective_to.year,
            )
            .exists()
        ):
            raise ValidationError(gettext("Indicator targets must fall within the plan's validity period."))
        if revision.catalog_release_id or revision.controls.exists():
            raise ValidationError(gettext("Organizational plans do not use catalogs or SCF controls."))
        if not revision.institutional_objective_versions.exists():
            raise ValidationError(
                gettext("List at least one organizational goal before submitting the organizational plan.")
            )
        return
    controls = revision.controls.all()
    if not controls.exists():
        raise ValidationError(gettext("Map at least one SCF control before submitting a review."))
    if controls.exclude(release_id=revision.catalog_release_id).exists():
        raise ValidationError(gettext("All controls must belong to the selected SCF catalog."))


def clone_institutional_content(
    source: GuidingDocumentRevision,
    target: GuidingDocumentRevision,
) -> None:
    if source.document_id != target.document_id:
        raise ValidationError(gettext("The revisions shall belong to the same organizational plan."))
    if target.state != GuidingDocumentRevisionState.DRAFT:
        raise ValidationError(gettext("Organizational content can only be cloned for a draft review."))
    theme_map: dict = {}
    for theme in source.institutional_themes.all():
        theme_map[theme.pk] = InstitutionalTheme.objects.create(
            document_revision=target,
            code=theme.code,
            title=theme.title,
            description=theme.description,
            sort_order=theme.sort_order,
            visibility=theme.visibility,
        )
    vigency_start = target.effective_from.year if target.effective_from else None
    vigency_end = target.effective_to.year if target.effective_to else None
    for item in source.institutional_objective_versions.select_related("objective"):
        clone = InstitutionalObjectiveVersion.objects.create(
            objective=item.objective,
            document_revision=target,
            title=item.title,
            description=item.description,
            expected_outcome=item.expected_outcome,
            theme=theme_map.get(item.theme_id),
            sort_order=item.sort_order,
            visibility=item.visibility,
        )
        for target_row in item.indicator_targets.all():
            if vigency_start is not None and target_row.fiscal_year < vigency_start:
                continue
            if vigency_end is not None and target_row.fiscal_year > vigency_end:
                continue
            InstitutionalIndicatorTarget.objects.create(
                institutional_objective_version=clone,
                indicator=target_row.indicator,
                fiscal_year=target_row.fiscal_year,
                baseline_value=target_row.baseline_value,
                target_value=target_row.target_value,
            )


def guiding_document_next_action(document, revisions, *, can_revise: bool) -> dict:
    """Who moves the document on: the revision in progress (as its page workflow says), else the owner."""
    from core.forms import person_label
    from core.localization import format_date

    revision = next(
        (
            item
            for item in revisions
            if item.state in {*EDITABLE_REVISION_STATES, GuidingDocumentRevisionState.REVIEW}
        ),
        None,
    )
    if revision is None:
        current = document.current_revision
        return {
            "action": gettext("Review the document by {value0}").format(
                value0=format_date(current.next_review)
            )
            if current and current.next_review
            else gettext("Create a revision when the document changes"),
            "responsible": person_label(document.owner),
            "step": 4 if current else 0,
            "can_act": can_revise,
        }
    workflow = revision.workflow
    if workflow["is_in_review"]:
        return {
            "action": gettext("Approve revision {value0} or return it").format(value0=revision.revision),
            "responsible": person_label(workflow["reviewer"]) if workflow["reviewer"] else "",
            "step": 2,
            "can_act": workflow["can_decide"],
        }
    pending = []
    if (
        document.kind == GuidingDocumentKind.INSTITUTIONAL_PLAN
        and not revision.institutional_objective_versions.exists()
    ):
        # Said before the submission refuses it (validate_revision_content).
        from core.issues import Issue

        pending.append(
            Issue(
                gettext("List at least one organizational goal before submitting the organizational plan."),
                url=reverse("management:institutional-objective-create", args=[revision.pk]),
            )
        )
    return {
        "action": (
            gettext("Address the return and submit revision {value0} again")
            if revision.state == GuidingDocumentRevisionState.RETURNED
            else gettext("Prepare revision {value0} and submit it for review")
        ).format(value0=revision.revision),
        "responsible": person_label(revision.created_by),
        "step": 1,
        "can_act": workflow["can_submit"],
        "pending": pending,
    }


def revisions_awaiting_review(user):
    """Revisions in review designated to this user where they may decide them (return_revision)."""
    return GuidingDocumentRevision.objects.filter(
        CapabilityGrants(user).scope_q(
            CapabilityCode.GUIDING_DOCUMENTS_REVIEW, "review", "document__unit_id"
        ),
        state=GuidingDocumentRevisionState.REVIEW,
        reviewer=user,
    )


NORMATIVE_REVISION_STATES = {
    GuidingDocumentRevisionState.APPROVED,
    GuidingDocumentRevisionState.SUPERSEDED,
    GuidingDocumentRevisionState.REVOKED,
}


def can_download_revision(user, revision: GuidingDocumentRevision, document=None) -> bool:
    """Approved, superseded and revoked texts are normative: anyone who views the document reads them.

    Drafts, reviews and returned revisions need the ``export`` action of the document module.
    """
    if revision.state in NORMATIVE_REVISION_STATES:
        return True
    unit_id = str((document or revision.document).unit_id or "")
    return any(
        has_action_capability(user, capability, "export", unit_id=unit_id)
        for capability in (CapabilityCode.GUIDING_DOCUMENTS_MANAGE, CapabilityCode.GUIDING_DOCUMENTS_REVIEW)
    )


def downloadable_revisions(user, document, revisions) -> set:
    """Ids of the shown revisions with a file that ``user`` may download."""
    return {r.pk for r in revisions if r.file and can_download_revision(user, r, document)}


def revision_authors(revision: GuidingDocumentRevision) -> set:
    """Creator, submitter and everyone who edited the draft: none of them may review it."""
    return {
        revision.created_by_id,
        revision.submitted_by_id,
        *AuditEvent.objects.filter(
            object_type=revision._meta.label_lower, object_id=str(revision.pk), action="WORKFLOW_EDIT"
        ).values_list("actor_id", flat=True),
    } - {None}


@transaction.atomic
def submit_revision(revision: GuidingDocumentRevision, actor, reviewer) -> GuidingDocumentRevision:
    lock_graph()
    revision = (
        GuidingDocumentRevision.objects.select_for_update(of=("self",))
        .select_related("document", "created_by")
        .get(pk=revision.pk)
    )
    unit_id = "" if revision.document.unit_id is None else str(revision.document.unit_id)
    if not has_action_capability(
        actor,
        CapabilityCode.GUIDING_DOCUMENTS_MANAGE,
        "publish",
        unit_id=unit_id,
    ):
        raise PermissionDenied(gettext("You do not have permission to submit this document for publication."))
    if revision.state not in {GuidingDocumentRevisionState.DRAFT, GuidingDocumentRevisionState.RETURNED}:
        raise ValidationError(gettext("Only editable revisions can be sent for review."))
    validate_reviewer(
        reviewer,
        roles=GUIDING_DOCUMENT_REVIEW_ROLES,
        unit_id=revision.document.unit_id,
        exclude_user_ids={actor.pk, *revision_authors(revision)},
    )
    validate_revision_content(revision)
    revision.content_hash_version = 2
    revision.content_hash = revision_content_hash(revision)
    revision.state = GuidingDocumentRevisionState.REVIEW
    revision.reviewer = reviewer
    revision.submitted_by = actor
    revision.submitted_at = timezone.now()
    revision.save(
        update_fields=[
            "content_hash",
            "content_hash_version",
            "state",
            "reviewer",
            "submitted_by",
            "submitted_at",
            "updated_at",
        ]
    )
    settle_own_requests(revision, actor)
    notify(
        reviewer,
        key=f"guiding-document-submitted:{revision.pk}:{revision.submitted_at.isoformat()}",
        title=format_lazy(
            gettext_lazy("Guiding document pending decision: {value0}"), value0=f"{revision.document.code}"
        ),
        message=format_lazy(
            gettext_lazy("{value0} submitted revision {value1}."),
            value0=actor.get_full_name() or actor.get_username(),
            value1=f"{revision.revision}",
        ),
        link=reverse("management:guiding-document-detail", kwargs={"pk": revision.document_id}),
        about=revision,
    )
    record_transition(revision, actor, "SUBMIT", metadata={"reviewer_id": reviewer.pk})
    return revision


@transaction.atomic
def return_revision(revision: GuidingDocumentRevision, actor, *, reason: str) -> GuidingDocumentRevision:
    lock_graph()
    revision = (
        GuidingDocumentRevision.objects.select_for_update(of=("self",))
        .select_related("document", "reviewer", "submitted_by")
        .get(pk=revision.pk)
    )
    if revision.state != GuidingDocumentRevisionState.REVIEW:
        raise ValidationError(gettext("Only a review under review can be returned."))
    unit_id = "" if revision.document.unit_id is None else str(revision.document.unit_id)
    if not has_action_capability(
        actor,
        CapabilityCode.GUIDING_DOCUMENTS_REVIEW,
        "review",
        unit_id=unit_id,
    ):
        raise PermissionDenied(gettext("You do not have permission to review this document."))
    require_assigned_reviewer(
        revision.reviewer,
        actor,
        roles=GUIDING_DOCUMENT_REVIEW_ROLES,
        unit_id=revision.document.unit_id,
        exclude_user_ids=revision_authors(revision),
    )
    reason = reason.strip()
    if not reason:
        raise ValidationError(gettext("Provide a reason for returning this item."))
    revision.state = GuidingDocumentRevisionState.RETURNED
    revision.returned_by = actor
    revision.returned_at = timezone.now()
    revision.return_reason = reason
    revision.save(update_fields=["state", "returned_by", "returned_at", "return_reason", "updated_at"])
    notify(
        revision.submitted_by,
        key=f"guiding-document-returned:{revision.pk}:{revision.returned_at.isoformat()}",
        title=format_lazy(
            gettext_lazy("Guiding document returned: {value0}"), value0=f"{revision.document.code}"
        ),
        message=reason,
        link=reverse("management:guiding-document-detail", kwargs={"pk": revision.document_id}),
        about=revision,
        severity=NotificationSeverity.WARNING,
    )
    record_transition(revision, actor, "RETURN", metadata={"reason": reason})
    return revision


@transaction.atomic
def approve_revision(revision: GuidingDocumentRevision, actor) -> GuidingDocumentRevision:
    lock_graph()
    document = GuidingDocument.objects.select_for_update().get(pk=revision.document_id)
    revision = (
        GuidingDocumentRevision.objects.select_for_update(of=("self",))
        .select_related("document")
        .get(pk=revision.pk)
    )
    if revision.state != GuidingDocumentRevisionState.REVIEW:
        raise ValidationError(gettext("The review is not awaiting approval."))
    unit_id = "" if revision.document.unit_id is None else str(revision.document.unit_id)
    if not has_action_capability(
        actor,
        CapabilityCode.GUIDING_DOCUMENTS_REVIEW,
        "approve",
        unit_id=unit_id,
    ):
        raise PermissionDenied(gettext("You do not have permission to approve this document."))
    require_assigned_reviewer(
        revision.reviewer,
        actor,
        roles=GUIDING_DOCUMENT_REVIEW_ROLES,
        unit_id=revision.document.unit_id,
        exclude_user_ids=revision_authors(revision),
    )
    if GuidingDocumentRevision.objects.filter(
        document=revision.document,
        state=GuidingDocumentRevisionState.APPROVED,
        revision__gt=revision.revision,
    ).exists():
        raise ValidationError(gettext("A more recent review has already been approved."))
    validate_revision_content(revision)
    if revision.content_hash != revision_content_hash(revision, version=revision.content_hash_version):
        raise ValidationError(gettext("The submitted content does not match the registered hash."))
    now = timezone.now()
    GuidingDocumentRevision.objects.filter(
        document=revision.document,
        state=GuidingDocumentRevisionState.APPROVED,
    ).exclude(pk=revision.pk).update(state=GuidingDocumentRevisionState.SUPERSEDED, updated_at=now)
    revision.state = GuidingDocumentRevisionState.APPROVED
    revision.approved_by = actor
    revision.approved_at = now
    revision.save(update_fields=["state", "approved_by", "approved_at", "updated_at"])
    document.current_revision = revision
    document.save(update_fields=["current_revision", "updated_at"])
    notify(
        revision.submitted_by,
        key=f"guiding-document-approved:{revision.pk}",
        title=format_lazy(
            gettext_lazy("Guiding document approved: {value0}"), value0=f"{revision.document.code}"
        ),
        message=format_lazy(
            gettext_lazy("The review {value0} has been approved and has become immutable."),
            value0=f"{revision.revision}",
        ),
        link=reverse("management:guiding-document-detail", kwargs={"pk": revision.document_id}),
    )
    if document.kind == GuidingDocumentKind.INSTITUTIONAL_PLAN:
        _notify_planning_realignment(revision)
    _notify_baseline_reviewers(revision, event="approved")
    _notify_outdated_publication(revision, document, actor)
    notify_first_publication(document, actor)
    record_transition(revision, actor, "APPROVE")
    return revision


@transaction.atomic
def reassign_revision(
    revision: GuidingDocumentRevision, actor, reviewer, *, reason: str
) -> GuidingDocumentRevision:
    lock_graph()
    revision = (
        GuidingDocumentRevision.objects.select_for_update(of=("self",))
        .select_related("document", "reviewer")
        .get(pk=revision.pk)
    )
    if revision.state != GuidingDocumentRevisionState.REVIEW:
        raise ValidationError(gettext("Only a review under review can be reassigned."))
    unit_id = "" if revision.document.unit_id is None else str(revision.document.unit_id)
    if not any(
        has_action_capability(actor, role, "reassign", unit_id=unit_id)
        for role in GUIDING_DOCUMENT_REVIEW_ROLES
    ):
        raise PermissionDenied(gettext("You do not have the permission to reassign the revision."))
    reason = reason.strip()
    if not reason:
        raise ValidationError(gettext("Give the reason for the reassignment."))
    validate_reviewer(
        reviewer,
        roles=GUIDING_DOCUMENT_REVIEW_ROLES,
        unit_id=revision.document.unit_id,
        exclude_user_ids=revision_authors(revision),
    )
    previous_id = revision.reviewer_id
    if previous_id == reviewer.pk:
        raise ValidationError(gettext("Select a different reviewer from the current one."))
    revision.reviewer = reviewer
    revision.save(update_fields=["reviewer", "updated_at"])
    notify(
        reviewer,
        key=f"guiding-document-reassigned:{revision.pk}:{revision.updated_at.isoformat()}:{reviewer.pk}",
        title=format_lazy(
            gettext_lazy("Guiding document assigned: {value0}"), value0=f"{revision.document.code}"
        ),
        message=reason,
        link=reverse("management:guiding-document-detail", kwargs={"pk": revision.document_id}),
        about=revision,
    )
    record_transition(
        revision,
        actor,
        "REASSIGN",
        metadata={"from": previous_id, "to": reviewer.pk, "reason": reason},
    )
    return revision


@transaction.atomic
def discard_revision(revision: GuidingDocumentRevision, actor) -> None:
    """Remove a draft or returned revision, so the document can take a new one."""
    lock_graph()
    revision = (
        GuidingDocumentRevision.objects.select_for_update(of=("self",))
        .select_related("document")
        .get(pk=revision.pk)
    )
    unit_id = "" if revision.document.unit_id is None else str(revision.document.unit_id)
    if not has_action_capability(actor, CapabilityCode.GUIDING_DOCUMENTS_MANAGE, "delete", unit_id=unit_id):
        raise PermissionDenied(gettext("The review of the document is beyond its scope."))
    if revision.state not in EDITABLE_REVISION_STATES:
        raise ValidationError(gettext("Only editable revisions can be deleted."))
    document = revision.document
    record_transition(revision, actor, "DISCARD")
    file_name = revision.file.name if revision.file else ""
    storage = revision.file.storage if file_name else None
    objective_ids = []
    if document.kind == GuidingDocumentKind.INSTITUTIONAL_PLAN:
        objective_ids = list(
            InstitutionalObjective.objects.select_for_update(of=("self",))
            .filter(versions__document_revision=revision)
            .order_by("pk")
            .values_list("pk", flat=True)
        )
        revision.institutional_objective_versions.filter(theme__isnull=False).update(theme=None)
    try:
        revision.delete()
    except ProtectedError as exc:
        raise ValidationError(
            gettext("This revision cannot be discarded because other records reference it.")
        ) from exc
    for objective in InstitutionalObjective.objects.filter(
        pk__in=objective_ids,
        versions__isnull=True,
        risks__isnull=True,
        work_projects__isnull=True,
        architectureelement__isnull=True,
    ):
        try:
            with transaction.atomic():
                objective.delete()
        except ProtectedError:
            continue
    if file_name:
        transaction.on_commit(lambda: storage.delete(file_name))


@transaction.atomic
def revoke_revision(revision: GuidingDocumentRevision, actor, *, reason: str) -> GuidingDocumentRevision:
    lock_graph()
    document = GuidingDocument.objects.select_for_update().get(pk=revision.document_id)
    revision = GuidingDocumentRevision.objects.select_for_update(of=("self",)).get(pk=revision.pk)
    revision.document = document
    unit_id = "" if document.unit_id is None else str(document.unit_id)
    if not has_action_capability(
        actor,
        CapabilityCode.GUIDING_DOCUMENTS_MANAGE,
        "publish",
        unit_id=unit_id,
    ):
        raise PermissionDenied(gettext("You do not have permission to withdraw this document."))
    if revision.state != GuidingDocumentRevisionState.APPROVED:
        raise ValidationError(gettext("Only the current approved review can be revoked."))
    reason = reason.strip()
    if not reason:
        raise ValidationError(gettext("Give the reason for the revocation."))
    now = timezone.now()
    GuidingDocumentRevision.objects.filter(pk=revision.pk).update(
        state=GuidingDocumentRevisionState.REVOKED,
        revoked_by=actor,
        revoked_at=now,
        revoke_reason=reason,
        updated_at=now,
    )
    if document.current_revision_id == revision.pk:
        document.current_revision = None
        document.save(update_fields=["current_revision", "updated_at"])
    publication = Publication.objects.filter(
        resource_type=PublicationResource.GUIDING_DOCUMENT,
        resource_id=document.pk,
    ).first()
    if publication:
        from governance.services.publication import withdraw_current

        withdraw_current(
            publication, actor, gettext("Guiding document revoked: {value0}").format(value0=f"{reason}")
        )
    if document.kind == GuidingDocumentKind.INSTITUTIONAL_PLAN:
        _notify_planning_realignment(revision, revoked=True)
    _notify_baseline_reviewers(revision, event="revoked")
    record_transition(revision, actor, "REVOKE", metadata={"reason": reason})
    revision.refresh_from_db()
    return revision


def _notification_recipients(document: GuidingDocument):
    assignments = RoleAssignment.objects.filter(
        role__active=True,
        role__capabilities__code__in=action_capability_candidates(
            CapabilityCode.GUIDING_DOCUMENTS_REVIEW, "review"
        ),
        unit__isnull=True,
    )
    if document.unit_id:
        assignments = RoleAssignment.objects.filter(
            role__active=True,
            role__capabilities__code__in=action_capability_candidates(
                CapabilityCode.GUIDING_DOCUMENTS_REVIEW, "review"
            ),
        ).filter(Q(unit__isnull=True) | Q(unit_id=document.unit_id))
    user_ids = set(assignments.values_list("user_id", flat=True))
    user_ids.add(document.owner_id)
    return document.owner.__class__.objects.filter(pk__in=user_ids, is_active=True)


def _notify_planning_realignment(revision: GuidingDocumentRevision, *, revoked: bool = False) -> None:
    sources = PlanningGuidingDocument.objects.filter(
        document_revision__document_id=revision.document_id,
    ).select_related("foundation__cycle__owner")
    sources = (
        sources.filter(document_revision_id=revision.pk)
        if revoked
        else sources.exclude(document_revision_id=revision.pk)
    )
    message = (
        gettext_lazy(
            "The {value0} review of {value1} was revoked. Update the organizational objectives used in the next ICT planning submissions."
        )
        if revoked
        else gettext_lazy(
            "The {value0} review of {value1} was approved. Update the organizational objectives used in the next ICT planning submissions."
        )
    )
    for source in sources:
        cycle = source.foundation.cycle
        key = f"planning-realignment:{cycle.pk}:{revision.pk}"
        notify(
            cycle.owner,
            key=f"{key}:revoked" if revoked else key,
            title=format_lazy(
                gettext_lazy("Strategic realignment pending: {value0}"), value0=f"{cycle.code}"
            ),
            message=format_lazy(message, value0=f"{revision.revision}", value1=f"{revision.document.code}"),
            link=(reverse("management:planning-cycle-detail", args=[cycle.pk]) + "?tab=preparation"),
            severity=NotificationSeverity.WARNING,
        )


def _notify_baseline_reviewers(revision: GuidingDocumentRevision, *, event: str) -> None:
    from compliance.models import BaselineRevision, BaselineState

    baselines = list(
        BaselineRevision.objects.filter(
            state__in=[BaselineState.DRAFT, BaselineState.ACTIVE],
            requirements__source_revision__document_id=revision.document_id,
        )
        .select_related("program")
        .distinct()
    )
    if not baselines:
        return
    recipients = {}
    for baseline in baselines:
        for reviewer in reviewer_queryset(
            roles=[CapabilityCode.COMPLIANCE_PROGRAMS_REVIEW],
            unit_id=baseline.program.unit_id,
        ):
            recipients.setdefault(reviewer.pk, (reviewer, []))[1].append(baseline)
    title = (
        gettext_lazy("Baseline source document revoked: {value0}")
        if event == "revoked"
        else gettext_lazy("Baseline source document updated: {value0}")
    )
    message = (
        gettext_lazy(
            "Revision {value0} of {value1} was revoked. Review the requirements that cite it in {value2}."
        )
        if event == "revoked"
        else gettext_lazy(
            "Revision {value0} of {value1} was approved. Review the requirements that cite it in {value2}."
        )
    )
    for reviewer, matched in recipients.values():
        codes = ", ".join(sorted({baseline.program.code for baseline in matched}))
        link = reverse("compliance:baseline-detail", kwargs={"pk": matched[0].pk})
        notify(
            reviewer,
            key=f"guiding-baseline:{revision.pk}:{event}:{reviewer.pk}",
            title=format_lazy(title, value0=f"{revision.document.code}"),
            message=format_lazy(
                message,
                value0=f"{revision.revision}",
                value1=f"{revision.document.code}",
                value2=f"{codes}",
            ),
            link=link,
            severity=NotificationSeverity.WARNING,
        )


def _notify_outdated_publication(revision: GuidingDocumentRevision, document: GuidingDocument, actor) -> None:
    publication = Publication.objects.filter(
        resource_type=PublicationResource.GUIDING_DOCUMENT,
        resource_id=document.pk,
        state=PublicationState.PUBLISHED,
    ).first()
    if publication is None:
        return
    preparer = publication.submitted_by or publication.created_by
    recipients = {preparer.pk: preparer, document.owner_id: document.owner}
    title = format_lazy(
        gettext_lazy("Published document source outdated: {value0}"), value0=f"{document.code}"
    )
    message = format_lazy(
        gettext_lazy(
            "Revision {value0} was approved. The published content no longer reflects the current source; republish it."
        ),
        value0=f"{revision.revision}",
    )
    link = reverse("management:publication-detail", kwargs={"pk": publication.pk})
    for recipient in recipients.values():
        notify(
            recipient,
            key=f"guiding-publication-outdated:{revision.pk}:{recipient.pk}",
            title=title,
            message=message,
            link=link,
            severity=NotificationSeverity.WARNING,
        )
    record_transition(publication, actor, "SOURCE_OUTDATED", metadata={"revision_id": str(revision.pk)})


def notify_first_publication(document: GuidingDocument, actor) -> None:
    """A publishable document with an approved revision and no publication yet: its editors prepare one.

    Called when a revision is approved and when the document becomes publishable; once per revision.
    """
    from django.utils.http import urlencode

    from work.permissions import eligible_users

    revision = document.current_revision
    if (
        revision is None
        or revision.state != GuidingDocumentRevisionState.APPROVED
        or document.visibility != GuidingDocumentVisibility.PUBLISHABLE
        or Publication.objects.filter(
            resource_type=PublicationResource.GUIDING_DOCUMENT, resource_id=document.pk
        ).exists()
    ):
        return
    editors = eligible_users(
        [document.unit_id] if document.unit_id else [],
        capability=CapabilityCode.PUBLICATIONS_PREPARE,
        action="create",
    )
    for editor in editors:
        notify(
            editor,
            key=f"guiding-document-publishable:{revision.pk}:{editor.pk}",
            title=format_lazy(
                gettext_lazy("Guiding document ready to publish: {value0}"), value0=f"{document.code}"
            ),
            message=format_lazy(
                gettext_lazy(
                    "Revision {value0} was approved and has no publication yet; prepare it for the portal."
                ),
                value0=f"{revision.revision}",
            ),
            link=reverse("management:publication-source-list")
            + "?"
            + urlencode({"type": PublicationResource.GUIDING_DOCUMENT, "q": document.code}),
            actor=actor,
        )


@transaction.atomic
def schedule_guiding_document_alerts() -> dict[str, int]:
    today = timezone.localdate()
    horizon = today + timedelta(days=30)
    created = 0
    revisions = GuidingDocumentRevision.objects.select_related("document__owner").filter(
        state=GuidingDocumentRevisionState.APPROVED
    )
    for revision in revisions:
        events = []
        if revision.next_review and revision.next_review <= horizon:
            events.append(("review", revision.next_review, gettext_lazy("Review of the next document")))
        if revision.effective_to and revision.effective_to <= horizon:
            events.append(("expiry", revision.effective_to, gettext_lazy("Document nearing expiry")))
        for event, due_date, title in events:
            for recipient in _notification_recipients(revision.document):
                dedup_key = f"guiding-document-{event}:{revision.pk}:{due_date.isoformat()}:{recipient.pk}"
                existed = Notification.objects.filter(dedup_key=dedup_key).exists()
                notification = notify(
                    recipient,
                    key=dedup_key,
                    title=format_lazy("{}: {}", title, revision.document.code),
                    message=format_lazy(
                        gettext_lazy("The scheduled date is {value0}."), value0=localized_date(due_date)
                    ),
                    link=reverse(
                        "management:guiding-document-detail",
                        args=[revision.document_id],
                    ),
                    severity=NotificationSeverity.WARNING,
                )
                created += int(notification is not None and not existed)
    return {"created": created}
