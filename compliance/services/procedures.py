from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.urls import reverse
from django.utils import timezone
from django.utils.text import format_lazy
from django.utils.translation import gettext, gettext_lazy

from compliance.models import ControlTest, ControlTestRevision
from compliance.permissions import can_manage_program, can_review_program
from governance.services.review_support import notify, record_transition

CONTENT = ("name", "objective", "procedure", "expected_result")


@transaction.atomic
def draft_revision(test, actor, *, semver=None, **changes):
    test = (
        ControlTest.objects.select_for_update()
        .select_related("program_control__baseline__program")
        .get(pk=test.pk)
    )
    if set(changes) - set(CONTENT):
        raise ValidationError(gettext("Fields of procedure unknown."))
    draft = test.revisions.filter(state__in=["DRAFT", "RETURNED"]).first()
    if not can_manage_program(
        actor,
        test.program_control.baseline.program,
        action="update" if draft else "create",
    ):
        raise PermissionDenied
    if test.revisions.filter(state="REVIEW").exists():
        raise ValidationError(gettext("There's a review pending decision."))
    source = draft or test.approved_revision or test
    values = {f: changes.get(f, getattr(source, f)) for f in CONTENT}
    if any(not isinstance(value, str) or not value.strip() for value in values.values()):
        raise ValidationError(gettext("Fill out name, purpose, procedure and expected result."))
    if draft:
        if semver is not None and semver != draft.semver:
            raise ValidationError({"semver": gettext("Version item and identifier are immutable.")})
        if draft.author_id != actor.pk:
            raise PermissionDenied(gettext("Only the drafter can change this draft."))
        for f, value in values.items():
            setattr(draft, f, value)
        draft.save()
        return draft
    version = (test.revisions.order_by("-version").values_list("version", flat=True).first() or 0) + 1
    return ControlTestRevision.objects.create(
        test=test, version=version, semver=semver or "", author=actor, **values
    )


@transaction.atomic
def submit_revision(revision, actor, reviewer):
    revision = (
        ControlTestRevision.objects.select_for_update()
        .select_related("test__program_control__baseline__program")
        .get(pk=revision.pk)
    )
    program = revision.test.program_control.baseline.program
    if (
        revision.state not in {"DRAFT", "RETURNED"}
        or revision.author_id != actor.pk
        or not can_manage_program(actor, program, action="update")
    ):
        raise PermissionDenied(gettext("Only the drafter may submit this procedure."))
    if (
        not reviewer
        or not reviewer.is_active
        or reviewer.pk == actor.pk
        or not can_review_program(reviewer, program)
    ):
        raise ValidationError(gettext("Select another compliance reviewer in the scope."))
    revision.reviewer, revision.state = reviewer, "REVIEW"
    revision.save()
    notify(
        reviewer,
        key=f"procedure-review:{revision.pk}:{revision.updated_at.isoformat()}",
        title=gettext_lazy("Review test procedure"),
        message=revision.name,
        link=reverse("compliance:test-revisions", kwargs={"pk": revision.test_id}),
    )
    from governance.services.grc_work import pending_task

    pending_task(
        revision,
        assignee=reviewer,
        title=format_lazy(gettext_lazy("Review procedure: {value0}"), value0=f"{revision.name}"),
        url=reverse("compliance:test-revisions", kwargs={"pk": revision.test_id}),
        unit_id=program.unit_id,
        kind="REVIEW",
    )
    record_transition(revision, actor, "PROCEDURE_SUBMIT")
    return revision


@transaction.atomic
def review_revision(revision, actor, *, approve, notes=""):
    revision = (
        ControlTestRevision.objects.select_for_update()
        .select_related("test__program_control__baseline__program")
        .get(pk=revision.pk)
    )
    if (
        revision.state != "REVIEW"
        or revision.reviewer_id != actor.pk
        or revision.author_id == actor.pk
        or not can_review_program(
            actor,
            revision.test.program_control.baseline.program,
            action="approve" if approve else "review",
        )
    ):
        raise PermissionDenied(gettext("Only the designated reviewer can decide."))
    if not approve and not notes.strip():
        raise ValidationError(gettext("Tell me why you returned it."))
    revision.state, revision.notes = ("APPROVED" if approve else "RETURNED"), notes
    if approve:
        revision.approved_at = timezone.now()
    revision.save()
    if approve:
        ControlTest.objects.filter(pk=revision.test_id).update(
            approved_revision=revision, **{f: getattr(revision, f) for f in CONTENT}
        )
    notify(
        revision.author,
        key=f"procedure-result:{revision.pk}:{revision.updated_at.isoformat()}",
        title=gettext_lazy("Procedure approved") if approve else gettext_lazy("Procedure returned"),
        message=notes or revision.name,
        link=reverse("compliance:test-revisions", kwargs={"pk": revision.test_id}),
    )
    from governance.services.grc_work import finish_task

    finish_task(revision)
    record_transition(revision, actor, "PROCEDURE_APPROVE" if approve else "PROCEDURE_RETURN")
    return revision


def test_snapshot(test):
    revision = test.approved_revision
    if not test.active or not revision or revision.state != "APPROVED":
        raise ValidationError(
            gettext("The test needs an approved procedure before it is used for further evaluation.")
        )
    return {
        **{f: getattr(revision, f) for f in CONTENT},
        "revision_id": str(revision.pk),
        "version": revision.version,
        "semver": revision.semver,
        "default_executor": str(test.default_executor_id or ""),
    }
