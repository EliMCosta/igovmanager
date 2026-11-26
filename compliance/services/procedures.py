import json

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.urls import reverse
from django.utils import timezone
from django.utils.text import format_lazy
from django.utils.translation import gettext, gettext_lazy

from compliance.lifecycle import program_write
from compliance.models import BaselineRevision, BaselineState, ControlTest, ControlTestRevision
from compliance.permissions import can_manage_program, can_review_program
from core.models import NotificationSeverity
from core.review import notify, record_transition, request_subject, settle_requests

CONTENT = ("name", "objective", "procedure", "expected_result")
APPROVAL_CONTEXT_VERSION = 4


_NORMATIVE_SCOPE_FIELDS = (
    "title",
    "summary",
    "issuer",
    "reference",
    "jurisdiction",
    "approval_body_id",
    "published_on",
    "effective_from",
    "effective_to",
    "source_kind",
    "source_sha256",
)


def preload_procedure_origin_revisions(items):
    """Load immutable normative scope once for the supplied program controls."""
    from governance.models import GuidingDocumentRevision

    controls = [item for item in items if item is not None]
    source_ids = {
        str(origin["source_revision_id"])
        for item in controls
        for origin in item.origins
        if origin.get("source_revision_id")
    }
    source_revs = {
        str(row["id"]): {
            field: str(row[field]) if row[field] is not None else ""
            for field in ("document_id", *_NORMATIVE_SCOPE_FIELDS)
        }
        for row in GuidingDocumentRevision.objects.filter(pk__in=source_ids).values(
            "id", "document_id", *_NORMATIVE_SCOPE_FIELDS
        )
    }
    for item in controls:
        item._canonical_origin_revs = source_revs
    return source_revs


def _canonical_origins(item, *, version: int) -> list[dict]:
    if version < 4:
        return sorted(
            [
                {key: value for key, value in origin.items() if key not in {"direct_id", "requirement_id"}}
                for origin in item.origins
            ],
            key=lambda value: json.dumps(value, sort_keys=True),
        )

    source_revs = getattr(item, "_canonical_origin_revs", None)
    if source_revs is None:
        source_revs = preload_procedure_origin_revisions([item])
    normalized = []
    for origin in item.origins:
        if origin.get("type") == "INHERITED":
            normalized.append(
                {
                    "type": "INHERITED",
                    "parent_program": str(item.baseline.program.parent_id or ""),
                    "classification": origin.get("classification", ""),
                }
            )
        elif origin.get("source_revision_id") and str(origin["source_revision_id"]) in source_revs:
            normalized.append(
                {
                    "type": origin.get("type", ""),
                    **source_revs[str(origin["source_revision_id"])],
                    "classification": origin.get("classification", ""),
                    "rationale": origin.get("rationale", ""),
                }
            )
        else:
            normalized.append(
                {
                    key: value
                    for key, value in origin.items()
                    if key not in {"direct_id", "requirement_id", "inherited_from"}
                }
            )
    return sorted(normalized, key=lambda value: json.dumps(value, sort_keys=True))


def approval_context(test, *, content=None, version=APPROVAL_CONTEXT_VERSION):
    """Versioned, conservative application scope; no baseline IDs or operational dates."""
    item = test.program_control
    configuration = {
        field: getattr(item, field)
        for field in (
            "classification",
            "local_title",
            "implementation_guidance",
            "execution_mode",
            "target_maturity",
            "cadence",
            "owner_id",
            "inherited",
        )
    }
    if version >= 2:
        configuration["owner_holder_id"] = str(item.owner_holder_id or "")
    context = {
        "version": version,
        "program": str(item.baseline.program_id),
        "unit": str(item.baseline.program.unit_id or ""),
        "content": {field: getattr(content or test, field) for field in CONTENT},
        "configuration": configuration,
        "origins": _canonical_origins(item, version=version),
        "rasci": sorted((str(row.user_id), row.responsibility) for row in item.responsibilities.all()),
        "executor": str(test.default_executor_id or ""),
        "resources": {
            field: sorted(str(row.pk) for row in getattr(item, field).all())
            for field in (
                "services",
                "processes",
                "contracts",
                "products",
                "applications",
                "configuration_items",
            )
        },
    }
    if version < 4:
        context["release"] = str(item.baseline.release_id)
        context["control"] = str(item.control_id)
        context["control_hash"] = item.control.content_hash
    else:
        context["control_code"] = item.control.code
        context["requirement_hash"] = item.control.requirement_hash
    if version >= 2:
        context["executor_holder"] = str(test.default_executor_holder_id or "")
    if version >= 3:
        _use_holder_identities(context)
    return context


def _use_holder_identities(context):
    """Bind the approval to the holder across changes of occupant."""
    if context["configuration"]["owner_holder_id"]:
        context["configuration"]["owner_id"] = None
    if context["executor_holder"]:
        context["executor"] = ""


def _has_holder_identities(test) -> bool:
    return bool(test.program_control.owner_holder_id or test.default_executor_holder_id)


def _matching_approval_context(test, revision):
    stored = revision.approval_context
    if not isinstance(stored, dict) or not stored:
        return None
    test_pc = test.program_control
    rev_pc = revision.test.program_control
    if (
        test_pc.control.release_id != test_pc.baseline.release_id
        or rev_pc.control.release_id != rev_pc.baseline.release_id
    ):
        return None
    version = stored.get("version")
    if version not in (1, 2, 3, APPROVAL_CONTEXT_VERSION):
        return None
    # Legacy v1 contexts never stored holder IDs.
    if version == 1 and (_has_holder_identities(test) or _has_holder_identities(revision.test)):
        return None
    current = json.loads(json.dumps(approval_context(test, version=version)))
    if version == 2 and current != stored:
        # Both v2 formats were written. Only an exact match to the holder-only format
        # can pass here. An occupant recorded in the original v2 remains binding.
        _use_holder_identities(current)
    if current == stored:
        if version >= 4 and not current.get("requirement_hash"):
            return None
        return current

    # Cross-release equivalence: keep historical approval_context immutable while allowing
    # reuse when the control's substantive content (requirement_hash or content-equal
    # equivalence across renamed codes / renumbered AOs) and canonical v4 context match.
    if (
        version in (2, 3, APPROVAL_CONTEXT_VERSION)
        and test.program_control.baseline.release_id != revision.test.program_control.baseline.release_id
    ):
        from compliance.services.scf_equivalence import controls_content_equivalent

        source_ctrl = revision.test.program_control.control
        target_ctrl = test.program_control.control
        if not controls_content_equivalent(source_ctrl, target_ctrl):
            return None
        source_original = json.loads(
            json.dumps(approval_context(revision.test, content=revision, version=version))
        )
        if version == 2 and source_original != stored:
            _use_holder_identities(source_original)
        if source_original != stored:
            return None
        source_v4 = json.loads(json.dumps(approval_context(revision.test, content=revision, version=4)))
        target_v4 = json.loads(json.dumps(approval_context(test, version=4)))
        # Content-equal controls (including renamed codes or renumbered AOs) compare by canonical body_hash.
        for ctx, ctrl in ((source_v4, source_ctrl), (target_v4, target_ctrl)):
            ctx.pop("control_code", None)
            ctx.pop("requirement_hash", None)
            ctx["body_hash"] = ctrl.body_hash
        if source_ctrl.body_hash and source_v4 == target_v4:
            return stored
    return None


def approved_procedure(test):
    revision = test.approved_revision
    if not test.active or test.copy_requires_review or not revision or revision.state != "APPROVED":
        return None
    # Existing procedures retain their original approval. Cross-test reuse always checks context.
    if revision.test_id != test.pk:
        current = _matching_approval_context(test, revision)
        if not current:
            return None
        if not any(
            row.source_revision_id == revision.pk and row.context == current for row in test.reuses.all()
        ):
            return None
    return revision


def procedure_requires_rereview(test) -> bool:
    """Identify active copies awaiting review or relying on an incompatible approval."""
    if not test.active:
        return False
    if test.copy_requires_review:
        return True
    revision = test.approved_revision
    return bool(
        revision
        and revision.state == "APPROVED"
        and revision.test_id != test.pk
        and approved_procedure(test) is None
    )


def procedures_requiring_rereview(item) -> list[ControlTest]:
    return [test for test in item.tests.all() if procedure_requires_rereview(test)]


def approved_tests(item):
    return [test for test in item.tests.all() if test.active and approved_procedure(test)]


@program_write("test")
@transaction.atomic
def reuse_procedure(test, source, actor):
    from compliance.models import ProcedureReuse

    test = (
        ControlTest.objects.select_for_update()
        .select_related("program_control__baseline__program")
        .get(pk=test.pk)
    )
    if test.program_control.baseline.state == BaselineState.SUPERSEDED:
        raise ValidationError(gettext("Superseded baselines are immutable."))
    if not can_manage_program(actor, test.program_control.baseline.program, action="create"):
        raise PermissionDenied
    revision = approved_procedure(source)
    current = _matching_approval_context(test, revision) if revision else None
    if not revision or not current:
        return False
    if test.approved_revision_id and test.approved_revision_id != revision.pk:
        return False
    reuse, created = ProcedureReuse.objects.get_or_create(
        test=test, source_revision=revision, defaults={"context": current, "adopted_by": actor}
    )
    test.approved_revision = revision
    test.save(update_fields=["approved_revision"])
    if created:
        record_transition(
            test,
            actor,
            "PROCEDURE_REUSED",
            metadata={"source_revision": str(revision.pk), "reuse": str(reuse.pk)},
        )
    return True


@program_write("test")
@transaction.atomic
def draft_revision(test, actor, *, semver=None, **changes):
    test = (
        ControlTest.objects.select_for_update()
        .select_related("program_control__baseline__program")
        .get(pk=test.pk)
    )
    if test.program_control.baseline.state == BaselineState.SUPERSEDED:
        raise ValidationError(gettext("Superseded baselines are immutable."))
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


@program_write("revision")
@transaction.atomic
def submit_revision(revision, actor, reviewer):
    revision = (
        ControlTestRevision.objects.select_for_update()
        .select_related("test__program_control__baseline__program")
        .get(pk=revision.pk)
    )
    if revision.test.program_control.baseline.state == BaselineState.SUPERSEDED:
        raise ValidationError(gettext("Superseded baselines are immutable."))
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


@program_write("revision")
@transaction.atomic
def review_revision(revision, actor, *, approve, notes=""):
    revision = (
        ControlTestRevision.objects.select_for_update()
        .select_related("test__program_control__baseline__program")
        .get(pk=revision.pk)
    )
    if revision.test.program_control.baseline.state == BaselineState.SUPERSEDED:
        raise ValidationError(gettext("Superseded baselines are immutable."))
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
        revision.approval_context = approval_context(revision.test, content=revision)
    revision.save()
    if approve:
        ControlTest.objects.filter(pk=revision.test_id).update(
            approved_revision=revision,
            copy_requires_review=False,
            **{f: getattr(revision, f) for f in CONTENT},
        )
    if revision.author_id:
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
    revision = approved_procedure(test)
    if not revision:
        raise ValidationError(
            gettext("The test needs an approved procedure before it is used in a new assessment.")
        )
    return {
        **{f: getattr(revision, f) for f in CONTENT},
        "revision_id": str(revision.pk),
        "version": revision.version,
        "semver": revision.semver,
        "default_executor": str(test.default_executor_id or ""),
        **(
            {"default_executor_holder": str(test.default_executor_holder_id)}
            if test.default_executor_holder_id
            else {}
        ),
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


@program_write("baseline")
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
