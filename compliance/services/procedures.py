from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.utils import timezone

from compliance.models import ControlTest, ControlTestRevision
from compliance.permissions import can_manage_program, can_review_program
from governance.services.review_support import notify, record_transition

CONTENT = ("name", "objective", "procedure", "expected_result")


@transaction.atomic
def draft_revision(test, actor, **changes):
    test = (
        ControlTest.objects.select_for_update()
        .select_related("program_control__baseline__program")
        .get(pk=test.pk)
    )
    if set(changes) - set(CONTENT):
        raise ValidationError("Campos de procedimento desconhecidos.")
    draft = test.revisions.filter(state__in=["DRAFT", "RETURNED"]).first()
    if not can_manage_program(
        actor,
        test.program_control.baseline.program,
        action="update" if draft else "create",
    ):
        raise PermissionDenied
    if test.revisions.filter(state="REVIEW").exists():
        raise ValidationError("Há uma revisão aguardando decisão.")
    source = draft or test.approved_revision or test
    values = {f: changes.get(f, getattr(source, f)) for f in CONTENT}
    if any(not isinstance(value, str) or not value.strip() for value in values.values()):
        raise ValidationError("Preencha nome, objetivo, procedimento e resultado esperado.")
    if draft:
        if draft.author_id != actor.pk:
            raise PermissionDenied("Somente o elaborador pode alterar este rascunho.")
        for f, value in values.items():
            setattr(draft, f, value)
        draft.save()
        return draft
    version = (test.revisions.order_by("-version").values_list("version", flat=True).first() or 0) + 1
    return ControlTestRevision.objects.create(test=test, version=version, author=actor, **values)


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
        raise PermissionDenied("Somente o elaborador pode submeter este procedimento.")
    if (
        not reviewer
        or not reviewer.is_active
        or reviewer.pk == actor.pk
        or not can_review_program(reviewer, program)
    ):
        raise ValidationError("Selecione outro revisor de conformidade no escopo.")
    revision.reviewer, revision.state = reviewer, "REVIEW"
    revision.save()
    notify(
        reviewer,
        key=f"procedure-review:{revision.pk}:{revision.updated_at.isoformat()}",
        title="Revisar procedimento de teste",
        message=revision.name,
        link=f"/gestao/conformidade/testes/{revision.test_id}/revisoes/",
    )
    from governance.services.grc_work import pending_task

    pending_task(
        revision,
        assignee=reviewer,
        title=f"Revisar procedimento: {revision.name}",
        url=f"/gestao/conformidade/testes/{revision.test_id}/revisoes/",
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
        raise PermissionDenied("Somente o revisor designado pode decidir.")
    if not approve and not notes.strip():
        raise ValidationError("Informe o motivo da devolução.")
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
        title="Procedimento aprovado" if approve else "Procedimento devolvido",
        message=notes or revision.name,
        link=f"/gestao/conformidade/testes/{revision.test_id}/revisoes/",
    )
    from governance.services.grc_work import finish_task

    finish_task(revision)
    record_transition(revision, actor, "PROCEDURE_APPROVE" if approve else "PROCEDURE_RETURN")
    return revision


def test_snapshot(test):
    revision = test.approved_revision
    if not test.active or not revision or revision.state != "APPROVED":
        raise ValidationError(
            "O teste precisa de procedimento aprovado antes de ser usado em nova avaliação."
        )
    return {
        **{f: getattr(revision, f) for f in CONTENT},
        "revision_id": str(revision.pk),
        "version": revision.version,
        "default_executor": str(test.default_executor_id or ""),
    }
