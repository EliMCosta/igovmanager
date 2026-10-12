from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.urls import reverse
from django.utils import timezone
from django.utils.text import format_lazy
from django.utils.translation import gettext, gettext_lazy

from compliance.models import BaselineRevision, BaselineState, ControlTest, ControlTestRevision
from compliance.permissions import can_manage_program, can_review_program
from core.models import NotificationSeverity
from core.review import notify, record_transition, request_subject, settle_requests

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
    # Resubmitting answers a return.
    settle_requests(request_subject(revision))
    notify(
        reviewer,
        key=f"procedure-review:{revision.pk}:{revision.updated_at.isoformat()}",
        title=gettext_lazy("Review test procedure"),
        message=revision.name,
        link=reverse("compliance:test-revisions", kwargs={"pk": revision.test_id}),
        about=revision,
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
        raise ValidationError(gettext("Provide a reason for returning this item."))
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
        severity=NotificationSeverity.INFO if approve else NotificationSeverity.WARNING,
        about=None if approve else revision,
    )
    from governance.services.grc_work import finish_task

    finish_task(revision)
    record_transition(revision, actor, "PROCEDURE_APPROVE" if approve else "PROCEDURE_RETURN")
    return revision


def test_snapshot(test):
    revision = test.approved_revision
    if not test.active or not revision or revision.state != "APPROVED":
        raise ValidationError(
            gettext("The test needs an approved procedure before it is used in a new assessment.")
        )
    return {
        **{f: getattr(revision, f) for f in CONTENT},
        "revision_id": str(revision.pk),
        "version": revision.version,
        "semver": revision.semver,
        "default_executor": str(test.default_executor_id or ""),
    }


def scf_procedure_defaults(item) -> dict[str, str]:
    """Draft procedure text taken from the imported SCF control, for the team to adapt."""
    control = item.control
    title = item.local_title or control.title
    criteria = control.maturity_criteria or {}
    level = item.target_maturity if item.target_maturity is not None else 3
    expected = str(criteria.get(str(level)) or "").strip()
    evidence_codes = [request.code for request in control.evidence_requests.all()]
    procedure = control.question.strip() or gettext("Verify that the control is implemented as described.")
    if evidence_codes:
        procedure += "\n\n" + gettext("Evidence requested (SCF ERL): {value0}.").format(
            value0=", ".join(evidence_codes)
        )
    return {
        "name": gettext("Test of {value0}").format(value0=control.code)[:240],
        "objective": title,
        "procedure": procedure,
        "expected_result": expected
        or gettext("The control operates as described: {value0}").format(value0=control.description),
    }


def controls_without_active_test(baseline):
    """Controls this baseline's program executes itself that have no active test."""
    items = baseline.controls.exclude(tests__active=True)
    if baseline.program.unit_id:
        items = items.filter(execution_mode="LOCAL")
    return items


@transaction.atomic
def generate_draft_procedures(baseline, actor, *, domains=None) -> list[ControlTest]:
    """Create a draft procedure from SCF for every baseline control without an active test."""
    # Serializes concurrent generation for the same baseline (double click, two managers).
    baseline = BaselineRevision.objects.select_for_update().select_related("program").get(pk=baseline.pk)
    if not can_manage_program(actor, baseline.program, action="create"):
        raise PermissionDenied
    if baseline.state == BaselineState.SUPERSEDED:
        raise ValidationError(gettext("A replaced baseline no longer receives procedures."))
    items = (
        controls_without_active_test(baseline)
        .select_related("control")
        .prefetch_related("control__evidence_requests")
        .order_by("control__source_order", "control__code")
    )
    if domains:
        items = items.filter(control__domain__in=domains)
    created = []
    for item in items:
        test = ControlTest.objects.create(program_control=item, **scf_procedure_defaults(item))
        draft_revision(test, actor)
        created.append(test)
    return created
