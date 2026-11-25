"""Shared transaction and authorization boundaries for UI, API and worker."""

from collections import defaultdict
from contextvars import ContextVar

from django.conf import settings
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import connection, transaction
from django.db.models import Q
from django.urls import reverse
from django.utils import timezone, translation
from django.utils.text import format_lazy
from django.utils.translation import gettext, gettext_lazy

from core.audit import json_value
from core.issues import Issue
from core.localization import freeze_text, localized_date, localized_time, percent_lazy, thaw_text
from core.models import AuditEvent, BackgroundJob, CapabilityCode
from core.permissions import authorized_queryset, has_action_capability, scope_queryset
from core.review import notify, record_transition
from governance.models import (
    Application,
    ChangeAssessment,
    ConfigurationItem,
    GuidingDocument,
    ITProcess,
    Product,
    Service,
    TopologyEdge,
    TopologyReachability,
)
from governance.release_models import (
    TARGET_FIELDS,
    DeploymentState,
    DeploymentTarget,
    ItemVersion,
    Release,
    ReleaseEvent,
    ReleaseStage,
    TechnicalDocument,
    VersionDependency,
)
from governance.topology_models import NodeKind
from work.models import TaskStatus

from .artifacts import ArtifactIntegrityError, audit_artifact_failures

VERSION_CAP = "portfolio.versions.manage"
RELEASE_CAP = "governance.releases.manage"
EXECUTE_CAP = "governance.release_execution.manage"
ROLLBACK_CAP = "governance.release_reversals.manage"
EXECUTOR_CAP = "operation.release_executors.manage"
INTEGRATIONS_CAP = "settings.integrations.manage"
DOCUMENT_CAP = "portfolio.technical_documents.manage"

CATALOG_FIELDS = {
    "product": ("name", "description", "purpose", "audience", "expected_results"),
    **{
        name: (
            "name",
            "description",
            "audience",
            "request_instructions",
            "request_url",
            "service_hours",
            "availability_target",
            "rto_hours",
            "rpo_hours",
            "support_contact",
        )
        for name in ("service", "application", "configuration_item")
    },
    "technical_document": ("title", "description"),
    "guiding_document": ("title", "summary"),
    # A process version carries the digest of its approved model, not catalog fields.
    "process": ("model_digest",),
}
CATALOG_MODELS = {
    "product": Product,
    "service": Service,
    "application": Application,
    "configuration_item": ConfigurationItem,
    "technical_document": TechnicalDocument,
}
projection_write = ContextVar("release_projection_write", default=False)


def can_configure_executors(actor, unit_id=None, action="update"):
    """An executor is an endpoint plus a secret, so the integration configuration permission maintains it too.

    ``unit_id=None`` asks for any unit, ``""`` for a global grant.
    """
    return bool(actor and actor.is_active) and any(
        has_action_capability(actor, capability, action, unit_id=unit_id)
        for capability in (EXECUTOR_CAP, INTEGRATIONS_CAP)
    )


def configurable_executor_units_q(actor, action, field="pk"):
    """Units where the actor configures executors: each grant is scoped on its own, never combined."""
    from core.permissions import CapabilityGrants

    grants = CapabilityGrants(actor)
    return grants.scope_q(EXECUTOR_CAP, action, field) | grants.scope_q(INTEGRATIONS_CAP, action, field)


def require(actor, capability, action, unit_id):
    unit_id = str(unit_id or "")
    if (
        not actor
        or not actor.is_active
        or not (
            can_configure_executors(actor, unit_id, action)
            if capability == EXECUTOR_CAP
            else has_action_capability(actor, capability, action, unit_id=unit_id)
        )
    ):
        raise PermissionDenied(gettext("You do not have this permission in the scope of the registration."))


def visible(actor, model, capability, field="unit_id"):
    return scope_queryset(
        model.objects.all(), actor, roles=(capability.rsplit(".", 1)[0] + ".read",), field=field
    )


def visible_versions(actor):
    from core.unit_scope import authorization_only
    from governance.services.scoped_records import scoped_governance_records

    rows = visible(actor, ItemVersion, VERSION_CAP)
    allowed = Q(pk__in=[])
    for name in TARGET_FIELDS:
        model = ItemVersion._meta.get_field(name).related_model
        if name == "guiding_document":
            with authorization_only(actor):
                targets = scoped_governance_records(model.objects.all(), actor)
        else:
            cap = (
                DOCUMENT_CAP
                if name == "technical_document"
                else CapabilityCode.PROCESSES_MANAGE
                if name == "process"
                else None
            )
            targets = authorized_queryset(model.objects.all(), actor, capability=cap)
        allowed |= Q(**{f"{name}__in": targets})
    return rows.filter(allowed)


def require_version(actor, version, action="read"):
    # Reading follows visible_versions, where unit-less versions are common direction content.
    if action != "read":
        require(actor, VERSION_CAP, action, version.unit_id)
    if not actor or not actor.is_active or not visible_versions(actor).filter(pk=version.pk).exists():
        raise PermissionDenied(gettext("The version item is not available in its scope."))


def lock_releases():
    # One graph lock also serializes competing releases for the same destination.
    from work.project_services import lock_graph

    lock_graph()
    if connection.vendor == "postgresql":
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_advisory_xact_lock(%s)", [734_821_060])


def content_for(target):
    name = next(key for key, model in CATALOG_MODELS.items() if isinstance(target, model))
    return json_value({field: getattr(target, field) for field in CATALOG_FIELDS[name]})


def validate_version_content(version):
    name = version.target_field
    if not isinstance(version.content, dict) or set(version.content) != set(CATALOG_FIELDS[name]):
        raise ValidationError(
            {
                "content": gettext("Fill in the content fields of this category:")
                + ", ".join(CATALOG_FIELDS[name])
            }
        )
    if name in CATALOG_MODELS:
        errors = {}
        for field in CATALOG_FIELDS[name]:
            try:
                version.target._meta.get_field(field).clean(version.content[field], version.target)
            except ValidationError as exc:
                errors[field] = exc.messages
        if errors:
            raise ValidationError({"content": str(errors)})
    elif not all(isinstance(value, str) for value in version.content.values()):
        raise ValidationError({"content": gettext("Documentary content must be textual.")})
    if version.file and version.url:
        raise ValidationError(gettext("Report file or link, not both."))


@transaction.atomic
def create_version(*, actor, target, label, content=None, origin=None, notes="", guiding_revision=None):
    lock_releases()
    if isinstance(target, ITProcess):
        raise ValidationError(gettext("A process version comes from the approval of its TO BE model."))
    if isinstance(target, GuidingDocument):
        if guiding_revision is None:
            raise ValidationError(
                {"guiding_revision": gettext("Guiding document requires the original revision.")}
            )
        if guiding_revision.document_id != target.pk:
            raise ValidationError({"guiding_revision": gettext("The revision belongs to another document.")})
        field = "guiding_document"
    else:
        if guiding_revision is not None:
            raise ValidationError(
                {"guiding_revision": gettext("Guiding document requires the original revision.")}
            )
        field = next((key for key, model in CATALOG_MODELS.items() if isinstance(target, model)), None)
        if field is None:
            raise ValidationError(gettext("Select exactly one item from the catalog."))
    candidate = ItemVersion(
        **{field: target},
        label=label,
        unit_id=target.unit_id,
        owner=actor,
        created_by=actor,
        origin=origin,
        notes=notes,
        guiding_revision=guiding_revision,
    )
    require_version(actor, candidate, "create") if not candidate._state.adding else require(
        actor, VERSION_CAP, "create", target.unit_id
    )
    cap = (
        DOCUMENT_CAP
        if field == "technical_document"
        else "governance.guiding_documents.manage"
        if field == "guiding_document"
        else None
    )
    queryset = visible(actor, type(target), cap) if cap else scope_queryset(type(target).objects.all(), actor)
    if not queryset.filter(pk=target.pk).exists():
        raise PermissionDenied(gettext("Item outside the reading scope."))
    if origin and origin.target_key != candidate.target_key:
        raise ValidationError(gettext("The origin must belong to the same item."))
    candidate.content = (
        content
        if content is not None
        else origin.content.copy()
        if origin
        else {"title": guiding_revision.title, "summary": guiding_revision.summary}
        if guiding_revision
        else content_for(target)
    )
    candidate.save()
    if origin:
        for dep in origin.dependencies.all():
            require_version(actor, dep.accepted_version)
            VersionDependency.objects.create(
                source=candidate, accepted_version=dep.accepted_version, relation=dep.relation
            )
    from governance.services.service_management import hand_off

    hand_off(
        candidate,
        notified_approvers(candidate),
        key=f"version-approval:{candidate.pk}",
        title=format_lazy(gettext_lazy("Approve version: {value0}"), value0=str(candidate)),
        message=candidate.notes or str(candidate),
        link=reverse("management:release-record", args=["versions", candidate.pk]),
        actor=actor,
        also=[actor.pk],
    )
    return candidate


def version_authors(version):
    """Owner, creator and everyone who edited the version: none of them approves its content."""
    return {
        version.owner_id,
        version.created_by_id,
        *AuditEvent.objects.filter(
            object_type="governance.itemversion", object_id=str(version.pk), action="UPDATE"
        ).values_list("actor_id", flat=True),
    } - {None}


def version_approvers(version):
    """Independent approvers of the version unit; reading the version is checked per person."""
    from governance.services.service_management import next_actors

    return next_actors(version, VERSION_CAP, "approve", *version_authors(version))


def notified_approvers(version):
    """The approvers who can read the version: those handed the approval task and named in the blocker."""
    approvers = version_approvers(version)
    # ponytail: one visibility check per approver; precompute visible targets if approver lists grow large.
    return approvers.filter(
        pk__in=[user.pk for user in approvers if visible_versions(user).filter(pk=version.pk).exists()]
    )


@transaction.atomic
def create_process_version(revision):
    """The approved TO BE of a critical process, ready to release: its independent model review
    is the version's approval."""
    lock_releases()
    existing = ItemVersion.objects.filter(process_revision=revision).first()
    if existing:
        return existing
    process = revision.cycle.process
    version = ItemVersion(
        process=process,
        process_revision=revision,
        label=revision.semver,
        unit_id=process.unit_id,
        owner=process.owner,
        created_by=revision.submitted_by or revision.created_by,
        content={"model_digest": revision.digest},
        notes=revision.title,
        state=ItemVersion.State.READY,
        approved_by=revision.approved_by,
        approved_at=revision.approved_at,
    )
    version.save()
    record_transition(
        version, revision.approved_by, "CREATE", metadata={"process_revision": str(revision.pk)}
    )
    return version


def process_stage_blockers(stage, versions):
    """A process version goes live on the production stage only with a normal change, the cycle ready
    and its owner accepting the stage."""
    from governance.services import bpm

    errors = []
    for version in versions:
        if not version.process_revision_id:
            continue
        process, cycle = version.process, version.process_revision.cycle
        acceptor = stage.acceptance_owner or stage.release.owner
        if acceptor.pk != process.owner_id:
            errors.append(
                gettext("The process owner accepts the stages of %(process)s.") % {"process": process.name}
            )
        elif not has_action_capability(acceptor, RELEASE_CAP, "approve", unit_id=str(stage.unit_id or "")):
            errors.append(
                gettext("Grant the process owner of %(process)s the approval of release stages.")
                % {"process": process.name}
            )
        if stage.target.environment != DeploymentTarget.Environment.PRODUCTION:
            continue
        if stage.change_id and stage.change.operational_class != "NORMAL":
            errors.append(gettext("A process version goes live only through a normal change."))
        if cycle.state != "IMPLEMENT" or cycle.selected_id != version.process_revision_id:
            errors.append(
                gettext("The improvement cycle of %(process)s is not implementing this version.")
                % {"process": process.name}
            )
            continue
        if bpm.scope_changed(cycle):
            errors.append(gettext("The approved implementation scope changed. Return to design for review."))
        errors.extend(bpm.readiness(cycle, exclude_stage=stage))
    return errors


def validate_dependency(dep):
    previous = VersionDependency.objects.filter(pk=dep.pk).first()
    if previous and previous.source_id != dep.source_id:
        raise ValidationError(gettext("The origin of dependence is unchangeable."))
    if ItemVersion.objects.get(pk=dep.source_id).state != ItemVersion.State.DRAFT:
        raise ValidationError(gettext("Dependencies of an approved version are immutable."))
    if dep.source.target_key == dep.accepted_version.target_key:
        raise ValidationError(gettext("An item cannot depend on itself."))
    if dep.relation == "DOCUMENTED_BY":
        if dep.accepted_version.target_field not in {"guiding_document", "technical_document"}:
            raise ValidationError(gettext("Select a document version."))
    else:
        from governance.models import RelationKind
        from governance.services.topology import ALLOWED_RELATIONS

        source = getattr(dep.source.target, "topology_node", None)
        target = getattr(dep.accepted_version.target, "topology_node", None)
        if not source or not target:
            raise ValidationError(gettext("Documents are associated by the relationship documented by."))
        allowed_source, allowed_target = ALLOWED_RELATIONS[dep.relation]
        if source.kind not in allowed_source or target.kind not in allowed_target:
            raise ValidationError(gettext("Combination of types incompatible with the relationship."))
        if (
            source.kind == NodeKind.PRODUCT
            and dep.relation == RelationKind.COMPOSED_OF
            and target.kind not in {NodeKind.APPLICATION, NodeKind.CI}
        ):
            raise ValidationError(gettext("Products are composed of applications and configuration items."))
        if target.kind == NodeKind.PRODUCT and (
            dep.relation != RelationKind.DEPENDS_ON
            or source.kind not in {NodeKind.BUSINESS_SERVICE, NodeKind.TECHNICAL_SERVICE}
        ):
            raise ValidationError(gettext("Products can be service dependencies."))
    adjacency = defaultdict(set)
    for source, target in VersionDependency.objects.exclude(pk=dep.pk).values_list(
        "source_id", "accepted_version_id"
    ):
        adjacency[source].add(target)
    queue, seen = [dep.accepted_version_id], set()
    while queue:
        current = queue.pop()
        if current == dep.source_id:
            raise ValidationError(gettext("Dependency would create a cycle of versions."))
        if current not in seen:
            seen.add(current)
            queue.extend(adjacency[current])


@audit_artifact_failures
@transaction.atomic
def approve_version(*, actor, version):
    lock_releases()
    version = ItemVersion.objects.select_for_update().get(pk=version.pk)
    require_version(actor, version, "approve")
    if not version.created_by_id:
        raise ValidationError(gettext("Recreate this draft with attributable authorship before approval."))
    if actor.pk in {version.owner_id, version.created_by_id}:
        raise ValidationError(gettext("The reviewer must differ from the version creator and owner."))
    if actor.pk in version_authors(version):
        raise ValidationError(gettext("Approval requires an independent authority."))
    from .artifacts import check_artifact

    check_artifact(version, actor=actor)
    if version.state != ItemVersion.State.DRAFT:
        raise ValidationError(gettext("The version is not in development."))
    if version.guiding_revision_id:
        revision = version.guiding_revision
        if revision.state != "APPROVED" or version.content != {
            "title": revision.title,
            "summary": revision.summary,
        }:
            raise ValidationError(
                gettext("The guiding review must be approved and correspond to the content.")
            )
    if version.technical_document_id and not (version.file or version.url):
        raise ValidationError(gettext("Attach the technical document or enter its link."))
    for dep in version.dependencies.select_related("accepted_version"):
        require_version(actor, dep.accepted_version)
    version.state = ItemVersion.State.READY
    version.approved_by = actor
    version.approved_at = timezone.now()
    version.save()
    AuditEvent.append(
        action="VERSION_APPROVED",
        object_type="governance.itemversion",
        object_id=str(version.pk),
        actor=actor,
    )
    from work.reconciliation import reconcile_after_commit

    # Close the approval task of every approver who had it.
    reconcile_after_commit(
        {*version_authors(version), *version_approvers(version).values_list("pk", flat=True)}
    )
    return version


def protect_release_edit(release):
    old = Release.objects.filter(pk=release.pk).first()
    if not old:
        return
    if old.unit_id != release.unit_id and release.stages.exists():
        raise ValidationError(
            {"unit": gettext("Remove or recreate stages before changing the release unit.")}
        )
    frozen = (
        "code",
        "title",
        "unit_id",
        "owner_id",
        "justification",
        "notes",
        "acceptance_criteria",
        "communication",
        "deployment_plan",
        "rollback_plan",
    )
    if old.state != Release.State.DRAFT and any(
        getattr(old, field) != getattr(release, field) for field in frozen
    ):
        raise ValidationError(gettext("Replan the release before changing its contents."))


def event(release, actor, action, notes="", stage=None):
    # A lazy system note is kept in the source language (readers translate it) and sent as a recipe.
    with translation.override("en"):
        stored = str(notes)
    release_event = ReleaseEvent.objects.create(
        release=release, stage=stage, actor=actor, action=action, notes=stored
    )
    AuditEvent.append(
        action=f"RELEASE_{action}",
        object_type="governance.release",
        object_id=str(release.pk),
        actor=actor,
        metadata={"stage": str(stage.pk) if stage else "", "notes": stored},
    )
    recipients = {release.owner}
    if stage is not None and stage.acceptance_owner_id:
        recipients.add(stage.acceptance_owner)
    actor_id = actor.pk if actor is not None else None
    # A deployed stage asks whoever accept_stage lets accept it to do so.
    acceptor_id = (stage.acceptance_owner_id or release.owner_id) if stage is not None else None
    for recipient in recipients:
        if recipient is None or recipient.pk == actor_id:
            continue
        if action == "DEPLOY" and recipient.pk == acceptor_id and acceptor_id != release.owner_id:
            # The acceptor hears of the stage once deployed, asked to accept it; its start reaches the
            # release owner only (R5-XCUT-04).
            continue
        asks = action == "DEPLOYED" and recipient.pk == acceptor_id
        notify(
            recipient,
            key=f"release-event:{release_event.pk}:{recipient.pk}",
            # Each stage's events read apart: two accepted stages are two notices (R3-XCUT-10); the
            # acceptor is asked by name (R7-XCUT-02).
            title=format_lazy(
                gettext_lazy("Accept stage: {value0} · {value1}"), value0=release.code, value1=stage.title
            )
            if asks
            else format_lazy("{} · {}: {}", release.code, stage.title, release_event.action_label)
            if stage is not None
            else format_lazy("{}: {}", release.code, release_event.action_label),
            message=notes or release.title,
            link=reverse("management:release-detail", kwargs={"pk": release.pk}),
            about=stage if asks else None,
        )


def refusal_recipe(exc):
    """What a refusal says as a recipe (core.localization.freeze_text), read later in the reader's language.

    Messages made lazy keep their values; a plain one is looked up by its text (the msgid, in the source language).
    """
    if not isinstance(exc, ValidationError):
        errors = [ValidationError(str(exc))]
    elif hasattr(exc, "error_list"):
        errors = exc.error_list
    else:
        # full_clean() raises errors by field, which hold no error_list: take their messages.
        errors = [ValidationError(message) for message in exc.messages]
    parts = []
    for error in errors:
        message = error.message % error.params if error.params else error.message
        # An Issue keeps the lazy text it was made from, so its values stay apart from its words.
        lazy = getattr(message, "lazy", None) or message
        parts.append(freeze_text(lazy) if not isinstance(lazy, str) else {"fn": "gettext", "args": [lazy]})
    if len(parts) == 1:
        return parts[0]
    return {"fn": "format", "args": ["; ".join(["{}"] * len(parts)), *parts], "kwargs": {}}


def stage_versions(stage):
    return list(
        ItemVersion.objects.filter(releaseitem__stageitem__stage=stage).select_related(*TARGET_FIELDS)
    )


def state_map(target):
    return {
        row.target_key: row
        for row in DeploymentState.objects.filter(target_environment=target).select_related(
            "installed", "available"
        )
    }


def resolve_dependencies(versions):
    bindings, adjacency = {}, defaultdict(set)
    for key, version in versions.items():
        groups = defaultdict(list)
        for dep in version.dependencies.select_related("accepted_version"):
            groups[(dep.accepted_version.target_key, dep.relation)].append(dep.accepted_version_id)
        bindings[str(version.pk)] = {}
        for (target, relation), accepted in groups.items():
            resolved = versions.get(target)
            if not resolved or resolved.pk not in accepted:
                raise ValidationError(
                    gettext("Dependency with no supported version confirmed at destination.")
                )
            bindings[str(version.pk)][f"{relation}:{target}"] = str(resolved.pk)
            adjacency[key].add(target)
    visited, active = set(), set()

    def walk(key):
        if key in active:
            raise ValidationError(gettext("The proposed configuration contains a cycle."))
        if key in visited:
            return
        active.add(key)
        for child in adjacency[key]:
            walk(child)
        active.remove(key)
        visited.add(key)

    for key in versions:
        walk(key)
    return bindings


def task_snapshot(task):
    return json_value(
        {
            field: getattr(task, field)
            for field in ("title", "description", "status", "acceptance_criteria", "start_date", "due_date")
        }
    )


def delivery_blockers(stage):
    from work.release_models import ReleaseDelivery

    versions = stage_versions(stage)
    rows = (
        ReleaseDelivery.objects.filter(contribution__version__in=versions, required=True)
        .filter(Q(stage=stage) | Q(stage__isnull=True))
        .select_related("task", "contribution__project")
    )
    errors = []
    for row in rows:
        if (
            not row.accepted_at
            or row.task.status != TaskStatus.DONE
            or row.accepted_task_snapshot != task_snapshot(row.task)
        ):
            errors.append(gettext("A mandatory delivery is without valid acceptance."))
        if row.task.due_date and row.task.due_date > timezone.localdate(stage.planned_start):
            errors.append(
                gettext("A delivery or milestone ends after the start of the stage; replan the window.")
            )
    return list(dict.fromkeys(errors))


def impacted_nodes(versions):
    nodes = {
        version.target.topology_node.pk for version in versions if hasattr(version.target, "topology_node")
    }
    nodes.update(
        TopologyReachability.objects.filter(descendant_id__in=nodes).values_list("ancestor_id", flat=True)
    )
    return nodes


def stage_snapshot(stage):
    return {
        "id": str(stage.pk),
        "position": stage.position,
        "target": str(stage.target_id),
        "executor": str(stage.executor_id),
        "executor_endpoint": stage.executor.endpoint,
        **({"executor_manual": True} if stage.executor.manual else {}),
        "change": str(stage.change_id or ""),
        "start": stage.planned_start.isoformat(),
        "end": stage.planned_end.isoformat(),
        "required": stage.required,
        "versions": sorted(str(v.pk) for v in stage_versions(stage)),
        "deliveries": delivery_fingerprint(stage),
        **({"activation_required": True} if stage.activation_required else {}),
        **({"acceptance_owner": stage.acceptance_owner_id} if stage.acceptance_owner_id else {}),
        **({"support_instructions": stage.support_instructions} if stage.support_changed else {}),
    }


def delivery_fingerprint(stage):
    from work.release_models import ReleaseDelivery

    return list(
        ReleaseDelivery.objects.filter(contribution__version__in=stage_versions(stage), required=True)
        .filter(Q(stage=stage) | Q(stage__isnull=True))
        .order_by("pk")
        .values_list("pk", "task_id", "accepted_at")
        .iterator()
    )


def release_snapshot(release):
    return json_value(
        {
            "items": sorted(str(pk) for pk in release.versions.values_list("pk", flat=True)),
            "stages": [stage_snapshot(stage) for stage in release.stages.all()],
            "risks": list(release.risks.order_by("pk").values_list("pk", flat=True)),
            "contracts": list(release.contracts.order_by("pk").values_list("pk", flat=True)),
            "continuity": list(release.continuity_plans.order_by("pk").values_list("pk", flat=True)),
            "evidence": list(release.evidence.order_by("pk").values_list("pk", flat=True)),
        }
    )


def _unapproved_version_issue(version, viewer):
    """Why the stage waits on this version, who can approve it and where, when it is still in development."""
    if version.state != ItemVersion.State.DRAFT:
        return gettext("All versions of the stage must be ready.")
    from core.forms import person_label
    from core.people import people

    names = [person_label(user) for user in people(notified_approvers(version))]
    ask = (
        percent_lazy(gettext_lazy("Ask: %(names)s."), names=", ".join(names))
        if names
        else gettext_lazy("No one can approve it yet.")
    )
    url = None
    if viewer and visible_versions(viewer).filter(pk=version.pk).exists():
        url = reverse("management:release-record", args=["versions", version.pk])
    return Issue(
        percent_lazy(
            gettext_lazy("Version %(version)s is awaiting approval, so the stage cannot proceed. %(ask)s"),
            version=str(version),
            ask=ask,
        ),
        url=url,
    )


def version_readiness(versions, *, on_date, actor=None, viewer=None):
    errors = []
    for version in versions:
        if actor:
            require_version(actor, version)
        if version.state != ItemVersion.State.READY:
            errors.append(_unapproved_version_issue(version, viewer or actor))
        if version.guiding_revision_id:
            revision = version.guiding_revision
            if (
                revision.state != "APPROVED"
                or (revision.effective_from and revision.effective_from > on_date)
                or (revision.effective_to and revision.effective_to < on_date)
            ):
                errors.append(gettext("Guiding document without applicable approval or duration."))
    return errors


def window_texts(start, end):
    """A window's ends for a message, lazy: date and time, the end's time alone when it ends the same day."""
    same_day = timezone.localdate(start) == timezone.localdate(end)
    return {"start": localized_date(start), "end": localized_time(end) if same_day else localized_date(end)}


def window(start, end):
    return {key: str(value) for key, value in window_texts(start, end).items()}


def window_issue(stage):
    """Why the stage cannot run now: its window has not started (waiting is enough, XCUT-12) or has ended."""
    now = timezone.now()
    if now < stage.planned_start:
        return Issue(
            percent_lazy(
                # The time may end in "p.m.": the sentence does not end on it (R4-XCUT-08).
                gettext_lazy("The window starts at %(start)s; run the stage from then on."),
                start=localized_date(stage.planned_start),
            )
        )
    if now >= stage.planned_end:
        return gettext("Outside the authorized window; replan the stage.")
    return None


def readiness(stage, *, execution=False, actor=None, viewer=None):
    versions = stage_versions(stage)
    errors = version_readiness(
        versions, on_date=timezone.localdate(stage.planned_start), actor=actor, viewer=viewer
    )
    if execution:
        from .artifacts import check_artifact

        for version in versions:
            try:
                # People deploy for a manual executor: a link is enough, as the version approval accepted.
                check_artifact(version, actor=actor, automatic=not stage.executor.manual)
            except ArtifactIntegrityError:
                raise
            except ValidationError as exc:
                errors.extend(exc.messages)
    if not versions:
        errors.append(
            Issue(percent_lazy(gettext_lazy("The stage %(stage)s has no items."), stage=stage.title))
        )
    if not stage.executor.enabled:
        errors.append(Issue(gettext("Executor disabled."), section="executor"))
    current = state_map(stage.target)
    proposed = {key: row.installed for key, row in current.items() if row.confirmed_at and row.installed}
    # Earlier stages to this same target contribute only during planning.
    if not execution:
        for earlier in stage.release.stages.filter(target=stage.target, position__lt=stage.position):
            proposed.update({v.target_key: v for v in stage_versions(earlier)})
    proposed.update({v.target_key: v for v in versions})
    bindings = {}
    try:
        if actor:
            for version in proposed.values():
                require_version(actor, version)
        bindings = resolve_dependencies(proposed)
    except ValidationError as exc:
        errors.extend(exc.messages)
    errors.extend(delivery_blockers(stage))
    errors.extend(process_stage_blockers(stage, versions))
    if stage.support_changed and not stage.support_instructions.strip():
        errors.append(gettext("Record updated support instructions before delivery."))
    if stage.activation_required and not (
        stage.executor.protocol_version == 2 and stage.executor.supports_activation
    ):
        errors.append(gettext("Select an executor supporting external activation."))
    if stage.change_id and stage.change.status == "APPROVED":
        from governance.services.service_management import authorization_blockers

        errors.extend(authorization_blockers(stage.change, viewer or actor))
        # The approval covers the scope; the window keeps it while inside the change's (XCUT-01).
        if stage.change.planned_start > stage.planned_start or stage.change.planned_end < stage.planned_end:
            errors.append(gettext("The change window does not cover the stage."))
    if stage.target.environment == DeploymentTarget.Environment.PRODUCTION:
        change = stage.change
        if not change or change.status != "APPROVED":
            errors.append(gettext("Production requires approved change."))
        elif not {v.target.topology_node.pk for v in versions if hasattr(v.target, "topology_node")} <= set(
            change.target_nodes.values_list("pk", flat=True)
        ):
            errors.append(gettext("The scope of change does not cover the items of the stage."))
        tests = stage.release.stages.filter(position__lt=stage.position, target__environment="TEST")
        if execution:
            tests = tests.filter(state=ReleaseStage.State.ACCEPTED)
        tested = set(
            ItemVersion.objects.filter(releaseitem__stageitem__stage__in=tests).values_list("pk", flat=True)
        )
        if not {v.pk for v in versions} <= tested:
            errors.append(gettext("Previous approval of all versions is mandatory."))
    impacts = impacted_nodes(versions)
    candidates = (
        ReleaseStage.objects.filter(
            planned_start__lt=stage.planned_end,
            planned_end__gt=stage.planned_start,
            release__state__in=["APPROVED", "RUNNING"],
        )
        .exclude(pk=stage.pk)
        .exclude(state__in=["ACCEPTED", "ROLLED_BACK"])
    )
    for other in candidates:
        if other.release_id == stage.release_id and other.state in {"PLANNED", "BLOCKED"}:
            continue
        if other.target.environment == stage.target.environment and impacts & impacted_nodes(
            stage_versions(other)
        ):
            url = None
            if viewer and visible(viewer, Release, RELEASE_CAP).filter(pk=other.release_id).exists():
                url = reverse("management:release-record", args=["stages", other.pk])
            errors.append(
                Issue(
                    percent_lazy(
                        gettext_lazy(
                            "There is operational conflict with another release stage: %(item)s, window %(start)s – %(end)s."
                        ),
                        item=str(other),
                        **window_texts(other.planned_start, other.planned_end),
                    ),
                    url=url,
                )
            )

    for change in ChangeAssessment.objects.filter(
        status__in=["ASSESSED", "APPROVED"],
        planned_start__lt=stage.planned_end,
        planned_end__gt=stage.planned_start,
    ).exclude(pk__in=stage.release.stages.exclude(change_id=None).values("change_id")):
        if impacts & set(change.target_nodes.values_list("pk", flat=True)):
            url = None
            if (
                viewer
                and scope_queryset(ChangeAssessment.objects.all(), viewer).filter(pk=change.pk).exists()
            ):
                url = reverse("management:change-detail", args=[change.pk])
            errors.append(
                Issue(
                    percent_lazy(
                        gettext_lazy(
                            "There is operational conflict with a change: %(item)s, window %(start)s – %(end)s."
                        ),
                        item=str(change),
                        **window_texts(change.planned_start, change.planned_end),
                    ),
                    url=url,
                )
            )
    if execution:
        require(stage.release.approved_by, RELEASE_CAP, "approve", stage.unit_id)
        if stage.release.stages.filter(
            position__lt=stage.position, executions__state__in=["QUEUED", "RUNNING", "VERIFYING"]
        ).exists():
            errors.append(gettext("An earlier stage has unconfirmed execution."))
        if stage.release.stages.filter(position__gt=stage.position, actual_start__isnull=False).exists():
            errors.append(gettext("A later stage has already been started; replan the pending stage."))
        if (
            stage.release.stages.filter(position__lt=stage.position, required=True)
            .exclude(state="ACCEPTED")
            .exists()
        ):
            errors.append(gettext("An earlier mandatory stage has not yet been accepted."))
        if issue := window_issue(stage):
            errors.append(issue)
        if release_snapshot(stage.release) != stage.release.approval_snapshot:
            errors.append(gettext("Planning changed after approval; replan release."))
    return {"ready": not errors, "blockers": list(dict.fromkeys(errors)), "bindings": bindings}


def stage_requires_missing_change(stage):
    return stage.target.environment == DeploymentTarget.Environment.PRODUCTION and not stage.change_id


def can_create_change_from_stage(actor, stage):
    return (
        stage.release.state == Release.State.DRAFT
        and has_action_capability(actor, RELEASE_CAP, "update", unit_id=str(stage.unit_id))
        and has_action_capability(actor, CapabilityCode.CHANGES_MANAGE, "create", unit_id=str(stage.unit_id))
    )


def owner_can_approve(release):
    """approve_release's rule from the owner's side: they hold release approval and execution in its unit."""
    owner, unit_id = release.owner, str(release.unit_id or "")
    return bool(owner and owner.is_active) and all(
        has_action_capability(owner, capability, action, unit_id=unit_id)
        for capability, action in ((RELEASE_CAP, "approve"), (EXECUTE_CAP, "execute"))
    )


def awaits_approval(release):
    return release.state == Release.State.DRAFT and release.stages.filter(required=True).exists()


def hand_off_release_approval(release, actor):
    """A draft release with a mandatory stage waits for its owner: notify them and sync their task."""
    if not awaits_approval(release) or not owner_can_approve(release):
        return
    from django.contrib.auth import get_user_model

    from governance.services.service_management import hand_off

    replans = release.events.filter(action="REPLANNED").count()
    hand_off(
        release,
        get_user_model().objects.filter(pk=release.owner_id),
        key=f"release-approval:{release.pk}:{replans}",
        title=format_lazy(gettext_lazy("Approve release: {value0}"), value0=str(release)),
        message=release.title,
        link=reverse("management:release-record", args=["releases", release.pk]),
        actor=actor,
        also=[actor.pk],
    )


def approval_blockers(release, *, actor, viewer=None):
    """Everything approve_release refuses, at once; the draft release's next action lists them (XCUT-03).

    ``actor`` None only describes them (no permission check), for ``viewer``'s links.
    """
    if not release.stages.filter(required=True).exists():
        return [gettext("Plan at least one stage before you approve.")]
    errors, covered = [], set()
    for stage in release.stages.all():
        if not stage.actual_start:
            errors.extend(readiness(stage, actor=actor, viewer=viewer or actor)["blockers"])
        covered.update(stage.items.values_list("version_id", flat=True))
    if set(release.versions.values_list("pk", flat=True)) != covered:
        errors.append(gettext("Distribute all items of the release in the stages."))
    return list(dict.fromkeys(errors))


@transaction.atomic
def approve_release(*, actor, release):
    lock_releases()
    release = Release.objects.select_for_update().get(pk=release.pk)
    require(actor, RELEASE_CAP, "approve", release.unit_id)
    if release.owner_id != actor.pk:
        raise PermissionDenied(gettext("Only the release officer can approve it."))
    require(actor, EXECUTE_CAP, "execute", release.unit_id)
    if release.state != Release.State.DRAFT:
        raise ValidationError(gettext("Plan at least one stage before you approve."))
    if errors := approval_blockers(release, actor=actor):
        raise ValidationError(errors)
    release.approval_snapshot = release_snapshot(release)
    release.approved_by, release.approved_at = actor, timezone.now()
    release.state = Release.State.APPROVED
    release.save()
    event(release, actor, "APPROVED")
    from work.release_services import reconcile_release_task

    reconcile_release_task(release)
    from work.reconciliation import reconcile_after_commit

    reconcile_after_commit({release.owner_id})  # settles the owner's approval task
    return release


@transaction.atomic
def replan_release(*, actor, release, notes):
    from integrations.release_models import ReleaseExecution

    lock_releases()
    release = Release.objects.select_for_update().get(pk=release.pk)
    require(actor, RELEASE_CAP, "update", release.unit_id)
    if not notes.strip() or release.state in {Release.State.COMPLETED, Release.State.CANCELLED}:
        raise ValidationError(gettext("Please state the justification for replanning an open release."))
    if ReleaseExecution.objects.filter(
        stage__release=release, state__in=["QUEUED", "RUNNING", "VERIFYING"]
    ).exists():
        raise ValidationError(gettext("Wait for confirmation of pending executions before replanning."))
    release.state = Release.State.DRAFT
    release.approval_snapshot = {}
    release.approved_at = None
    release.approved_by = None
    release.save()
    release.stages.filter(actual_start__isnull=True).update(state="PLANNED", blocker="", blocker_i18n={})
    event(release, actor, "REPLANNED", notes)
    hand_off_release_approval(release, actor)
    return release


@transaction.atomic
def reassign_release_owner(release, actor, assignee, *, reason):
    lock_releases()
    release = Release.objects.select_for_update().get(pk=release.pk)
    require(actor, RELEASE_CAP, "reassign", release.unit_id)
    if release.state in {Release.State.COMPLETED, Release.State.CANCELLED}:
        raise ValidationError(gettext("Reassign the owner only while the release is open."))
    reason = reason.strip()
    if not reason:
        raise ValidationError(gettext("Give the reason for the reassignment."))
    require(assignee, RELEASE_CAP, "read", release.unit_id)
    if release.owner_id == assignee.pk:
        raise ValidationError(gettext("Select a different owner from the current one."))
    previous_id = release.owner_id
    # A plain .save() re-runs Release.clean(), which freezes owner_id outside DRAFT
    # (protect_release_edit); a dedicated, audited reassignment is exempt from that guard.
    release.owner, release.updated_at = assignee, timezone.now()
    Release.objects.filter(pk=release.pk).update(owner=assignee, updated_at=release.updated_at)
    notify(
        assignee,
        key=f"release-owner-reassigned:{release.pk}:{release.updated_at.isoformat()}:{assignee.pk}",
        title=format_lazy("{}: {}", release.code, gettext_lazy("Release reassigned")),
        message=reason,
        link=reverse("management:release-detail", kwargs={"pk": release.pk}),
    )
    record_transition(
        release, actor, "REASSIGN", metadata={"from": previous_id, "to": assignee.pk, "reason": reason}
    )
    from work.reconciliation import reconcile_after_commit

    # .update() skips the save signals that move the owner's tasks.
    reconcile_after_commit({previous_id, assignee.pk})
    return release


@transaction.atomic
def confirm_baseline(*, actor, target, version, notes):
    lock_releases()
    version = ItemVersion.objects.select_for_update().get(pk=version.pk)
    from integrations.release_models import ReleaseExecution

    if ReleaseExecution.objects.filter(
        stage__target=target, state__in=["QUEUED", "RUNNING", "VERIFYING"]
    ).exists():
        raise ValidationError(gettext("Destination has a pending operation; wait for confirmation."))
    require(actor, EXECUTE_CAP, "execute", target.unit_id)
    require_version(actor, version)
    if not notes.strip() or version.state not in {ItemVersion.State.LEGACY, ItemVersion.State.READY}:
        raise ValidationError(
            gettext("Confirm a legacy or ready version with evidence of the initial situation.")
        )
    existing = DeploymentState.objects.filter(target_environment=target, **version.target_values()).first()
    if existing and existing.confirmed_at:
        raise ValidationError(
            gettext("The situation has already been confirmed; changes require implementation.")
        )
    row = existing or DeploymentState(target_environment=target, **version.target_values())
    row.installed = row.available = version
    row.confirmed_by, row.confirmed_at, row.confirmation_notes = actor, timezone.now(), notes
    row.save()
    AuditEvent.append(
        action="DEPLOYMENT_BASELINE_CONFIRMED",
        object_type="governance.deploymentstate",
        object_id=str(row.pk),
        actor=actor,
        metadata={"notes": notes},
    )
    return row


@transaction.atomic
def accept_stage(*, actor, stage, notes):
    lock_releases()
    stage = ReleaseStage.objects.select_for_update().select_related("release", "target").get(pk=stage.pk)
    require(actor, RELEASE_CAP, "approve", stage.unit_id)
    acceptor = stage.acceptance_owner or stage.release.owner
    if actor.pk != acceptor.pk:
        from core.forms import person_label

        raise ValidationError(
            gettext("Only %(person)s accepts this stage.") % {"person": person_label(acceptor)}
        )
    if stage.state != ReleaseStage.State.DEPLOYED or not notes.strip():
        raise ValidationError(
            gettext("The person responsible shall record the acceptance of an implemented stage.")
        )
    versions = stage_versions(stage)
    errors = (
        delivery_blockers(stage)
        + version_readiness(versions, on_date=timezone.localdate(), actor=actor)
        + process_stage_blockers(stage, versions)
    )
    if errors:
        raise ValidationError(errors)
    if stage.activation_required:
        stage.functional_accepted_at = timezone.now()
        stage.accepted_by, stage.acceptance_notes = actor, notes.strip()
        stage.save()
        event(stage.release, actor, "FUNCTIONAL_ACCEPTANCE", notes, stage)
        return stage
    states = state_map(stage.target)
    proposed = {key: row.available for key, row in states.items() if row.confirmed_at and row.available}
    proposed.update({v.target_key: v for v in versions})
    resolve_dependencies(proposed)
    for version in versions:
        row = states.get(version.target_key)
        if not row or row.installed_id != version.pk:
            raise ValidationError(gettext("The confirmed installation does not match the approved item."))
        row.available = version
        row.save()
    stage.state = ReleaseStage.State.ACCEPTED
    stage.accepted_by, stage.accepted_at, stage.acceptance_notes = actor, timezone.now(), notes
    stage.save()
    if (
        stage.target.environment == "PRODUCTION"
        and stage.target.audience in DeploymentTarget.GENERAL_AUDIENCES
    ):
        project_catalog(versions, actor=actor, evidence=f"{stage.release} · {stage.title}: {notes}")
    event(stage.release, actor, "ACCEPTED", notes, stage)
    if stage.change_id:
        from governance.services.service_management import consolidate_change

        consolidate_change(stage.change)
    complete_if_done(stage.release, actor)
    return stage


def complete_if_done(release, actor) -> bool:
    """Complete the release once every required stage is accepted and no operation is still pending."""
    done = (
        not release.stages.filter(required=True).exclude(state="ACCEPTED").exists()
        and not release.stages.filter(executions__state__in=["QUEUED", "RUNNING", "VERIFYING"]).exists()
    )
    if done and release.state != Release.State.COMPLETED:
        release.state, release.completed_at = Release.State.COMPLETED, timezone.now()
        release.save()
        event(release, actor, "COMPLETED")
    return done


def project_catalog(versions, *, actor=None, evidence=""):
    """``actor`` and ``evidence`` record the adoption of the process versions that go live."""
    from governance.services import bpm

    for version in versions:
        if version.process_revision_id:
            bpm.adopt_release(version.process_revision, actor, evidence)
    token = projection_write.set(True)
    try:
        versions = [
            v
            for v in versions
            if v.target_field
            in {"product", "service", "application", "configuration_item", "technical_document"}
        ]
        # Remove the previous graph together before validating the replacement graph.
        TopologyEdge.objects.filter(
            source__in=[v.target.topology_node for v in versions if hasattr(v.target, "topology_node")],
            relation__in=["DEPENDS_ON", "COMPOSED_OF", "HOSTED_ON"],
        ).delete()
        for version in versions:
            target = version.target
            for key, value in version.content.items():
                setattr(target, key, value)
            target.save()
            if not hasattr(target, "topology_node"):
                continue
            node = target.topology_node
            seen = set()
            for dep in version.dependencies.select_related("accepted_version"):
                related = getattr(dep.accepted_version.target, "topology_node", None)
                if related and (related.pk, dep.relation) not in seen:
                    TopologyEdge.objects.create(source=node, target=related, relation=dep.relation)
                    seen.add((related.pk, dep.relation))
    finally:
        projection_write.reset(token)


def validate_rollback(stage, actor):
    from integrations.release_models import ReleaseExecution

    require(actor, ROLLBACK_CAP, "execute", stage.unit_id)
    if (
        stage.state == ReleaseStage.State.ACCEPTED
        and stage.target.environment == DeploymentTarget.Environment.PRODUCTION
        and any(version.process_revision_id for version in stage_versions(stage))
    ):
        # Its acceptance adopted the process version: remedy it with a new version or a suspension.
        raise ValidationError(
            gettext("A process version in force is not rolled back: release a new version or suspend it.")
        )
    if not stage.planned_start <= timezone.now() < stage.planned_end:
        raise ValidationError(
            gettext("Reversion outside the authorized window; register a new stage with approved change.")
        )
    if release_snapshot(stage.release) != stage.release.approval_snapshot:
        raise ValidationError(gettext("Planning changed after approval; replan release."))
    if stage.target.environment == "PRODUCTION":
        change = stage.change
        nodes = {
            v.target.topology_node.pk for v in stage_versions(stage) if hasattr(v.target, "topology_node")
        }
        # The stage's own result may already have consolidated its change (IMPLEMENTED or FAILED).
        if (
            not change
            or change.status not in {"APPROVED", "IMPLEMENTED", "FAILED"}
            or change.planned_start > stage.planned_start
            or change.planned_end < stage.planned_end
            or not nodes <= set(change.target_nodes.values_list("pk", flat=True))
        ):
            raise ValidationError(
                gettext("Reversion requires approved change covering the items and window.")
            )
    if (
        stage.release.stages.filter(
            position__gt=stage.position, target=stage.target, actual_start__isnull=False
        )
        .exclude(state=ReleaseStage.State.ROLLED_BACK)
        .exists()
    ):
        raise ValidationError(gettext("Reverse the later stages of this destination first."))
    deployment = stage.executions.filter(action="DEPLOY", state__in=["SUCCEEDED", "FAILED"]).latest(
        "created_at"
    )
    # A newer deployment owns its successful items until its stage is fully reverted,
    # even when it deployed the same version as this stage.
    later_deployments = ReleaseExecution.objects.filter(
        stage__target=stage.target,
        action="DEPLOY",
        state__in=["SUCCEEDED", "FAILED"],
        created_at__gt=deployment.created_at,
    ).exclude(stage__state=ReleaseStage.State.ROLLED_BACK)
    for later in later_deployments:
        if any(
            item["status"] == "SUCCEEDED" and item["item_key"] in deployment.before
            for item in later.result["items"]
        ):
            raise ValidationError(
                gettext("First reverse the subsequent deployment of the items in this destination.")
            )
    return deployment


@audit_artifact_failures
@transaction.atomic
def start_execution(*, actor, stage, action="DEPLOY", notes=""):
    if action in {"ACTIVATE", "DEACTIVATE"}:
        from governance.services.release_activation import start_activation

        return start_activation(actor=actor, stage=stage, action=action, notes=notes)
    from integrations.release_models import ReleaseExecution

    lock_releases()
    stage = (
        ReleaseStage.objects.select_for_update(of=("self", "release", "target"))
        .select_related("release", "target", "executor")
        .get(pk=stage.pk)
    )
    require(actor, EXECUTE_CAP if action == "DEPLOY" else ROLLBACK_CAP, "execute", stage.unit_id)
    if action not in {"DEPLOY", "ROLLBACK"}:
        raise ValidationError(gettext("Invalid execution action."))
    if stage.executions.filter(state__in=["QUEUED", "RUNNING", "VERIFYING"]).exists():
        raise ValidationError(gettext("The stage already has pending execution."))
    from governance.services.execution_authority import require_source_execution

    require_source_execution(stage.release)
    if action == "DEPLOY" and stage.change_id:
        # The change's plan-action gate refuses before the deployment runs, not at its consolidation.
        require_source_execution(stage.change)
    versions = stage_versions(stage)
    for version in versions:
        require_version(actor, version)
    if action == "DEPLOY":
        if stage.release.state not in {"APPROVED", "RUNNING"} or stage.state not in {"PLANNED", "BLOCKED"}:
            raise ValidationError(gettext("The stage is not authorized for execution."))
        report = readiness(stage, execution=True, actor=actor)
        if not report["ready"]:
            raise ValidationError(report["blockers"])
        bindings = report["bindings"]
    else:
        if not notes.strip() or stage.state not in {"DEPLOYED", "ACCEPTED", "FAILED"}:
            raise ValidationError(gettext("Register the justification to reverse a confirmed implantation."))
        deployment = validate_rollback(stage, actor)
        bindings = {}
    # Check other operations even when planned windows do not intersect.
    pending = ReleaseExecution.objects.filter(
        stage__target=stage.target, state__in=["QUEUED", "RUNNING", "VERIFYING"]
    )
    if pending.exists():
        raise ValidationError(gettext("The destination has an unconfirmed execution."))
    current = state_map(stage.target)
    before = {
        v.target_key: {
            "installed": str(current[v.target_key].installed_id or ""),
            "available": str(current[v.target_key].available_id or ""),
        }
        if v.target_key in current
        else {"installed": "", "available": ""}
        for v in versions
    }
    operation = ReleaseExecution(
        stage=stage,
        executor=stage.executor,
        action=action,
        requested_by=actor,
        before=before,
        bindings=bindings,
    )
    desired = {v.target_key: str(v.pk) for v in versions}
    if action == "ROLLBACK":
        desired = {key: value["installed"] for key, value in deployment.before.items()}
        operation.bindings = {"restore": deployment.before, "previous_stage_state": stage.state}
        proposed = {key: row.installed for key, row in current.items() if row.installed}
        for key, version_id in desired.items():
            if version_id:
                proposed[key] = ItemVersion.objects.get(pk=version_id)
            else:
                proposed.pop(key, None)
        resolve_dependencies(proposed)

    manual = stage.executor.manual
    # A manual executor has no callback: people deploy outside and confirm the result here.
    callback_base = "" if manual else settings.RELEASE_CALLBACK_BASE_URL.rstrip("/")
    if callback_base:
        from integrations.security import normalized_origin

        normalized_origin(callback_base)
    elif not manual:
        raise ValidationError(gettext("Set up the public callback URL for releases."))
    operation.payload = {
        "schema_version": stage.executor.protocol_version,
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
                "version_id": desired[v.target_key] or None,
                "label": v.label if action == "DEPLOY" else "",
                "artifact": artifact_reference(
                    ItemVersion.objects.get(pk=desired[v.target_key]),
                    operation_id=None if manual else operation.pk,
                )
                if desired[v.target_key]
                else {},
            }
            for v in versions
        ],
        "dependencies": bindings,
        "callback_url": callback_base + reverse("release-callback", args=[operation.pk])
        if callback_base
        else "",
    }
    if manual:
        now = timezone.now()
        operation.state, operation.dispatched_at = ReleaseExecution.State.VERIFYING, now
        stage.state, stage.actual_start = ReleaseStage.State.VERIFYING, stage.actual_start or now
    operation.save()
    if not manual:
        BackgroundJob.enqueue(
            "release.dispatch",
            {"execution_id": str(operation.pk)},
            unique_key=f"release-dispatch:{operation.pk}",
            priority=15,
        )
        stage.state = ReleaseStage.State.RUNNING
    stage.blocker, stage.blocker_i18n = "", {}
    stage.save()
    reopen_release(stage.release)
    event(stage.release, actor, action, notes, stage)
    return operation


def reopen_release(release):
    """A new operation on any stage means the release outcome is open again."""
    release.state, release.completed_at = Release.State.RUNNING, None
    release.save()


def artifact_reference(version, operation_id=None):
    download = (
        settings.RELEASE_CALLBACK_BASE_URL.rstrip("/")
        + reverse("release-artifact", args=[operation_id, version.pk])
        if operation_id
        else ""
    )
    if version.guiding_revision_id:
        rev = version.guiding_revision
        return {
            "document_revision_id": str(rev.pk),
            "url": rev.url,
            "sha256": rev.source_sha256 if rev.file else "",
            "download_url": download if rev.file else "",
        }
    return {
        "version_id": str(version.pk),
        "url": version.url,
        "sha256": version.sha256,
        "filename": version.original_name,
        "download_url": download if version.file else "",
    }


@transaction.atomic
def accept_delivery(*, actor, delivery, notes):
    from work.catalog_links import lock_catalog_links
    from work.permissions import can_manage_project
    from work.release_models import ReleaseDelivery

    lock_catalog_links()
    delivery = (
        ReleaseDelivery.objects.select_for_update()
        .select_related("task", "contribution__project", "contribution__version")
        .get(pk=delivery.pk)
    )
    require_version(actor, delivery.contribution.version)
    if not can_manage_project(actor, delivery.contribution.project):
        raise PermissionDenied(gettext("Only an authorized project manager can accept the delivery."))
    if delivery.task.status != TaskStatus.DONE or not notes.strip():
        raise ValidationError(gettext("Complete the delivery and register the evidence of the acceptance."))
    delivery.accepted_at, delivery.accepted_by = timezone.now(), actor
    delivery.acceptance_notes = notes
    delivery.accepted_task_snapshot = task_snapshot(delivery.task)
    delivery.save()
    AuditEvent.append(
        action="RELEASE_DELIVERY_ACCEPTED",
        object_type="work.releasedelivery",
        object_id=str(delivery.pk),
        actor=actor,
        metadata={"notes": notes},
    )
    return delivery


def schedule_releases():
    from work.release_services import reconcile_release_tasks

    reconcile_release_tasks()
    from integrations.release_models import ReleaseExecution

    now = timezone.now()
    for stage in (
        ReleaseStage.objects.filter(
            release__state__in=["APPROVED", "RUNNING"],
            state__in=["PLANNED", "BLOCKED"],
            planned_start__lte=now,
        )
        .exclude(executor__manual=True)
        .select_related("release__approved_by")
    ):
        if stage.planned_end <= now:
            with transaction.atomic():
                lock_releases()
                locked = ReleaseStage.objects.select_for_update().select_related("release").get(pk=stage.pk)
                if (
                    locked.release.state not in {"APPROVED", "RUNNING"}
                    or locked.state not in {"PLANNED", "BLOCKED"}
                    or locked.planned_end > now
                ):
                    continue
                expired = gettext_lazy("Window expired; replan the stage.")
                expired_text = str(expired)
                if locked.state == "BLOCKED" and locked.blocker == expired_text:
                    continue
                locked.state, locked.blocker, locked.blocker_i18n = (
                    "BLOCKED",
                    expired_text,
                    freeze_text(expired),
                )
                locked.save()
            continue
        try:
            start_execution(actor=stage.release.approved_by, stage=stage)
        except (ValidationError, PermissionDenied) as exc:
            with transaction.atomic():
                lock_releases()
                locked = ReleaseStage.objects.select_for_update().select_related("release").get(pk=stage.pk)
                if locked.release.state not in {"APPROVED", "RUNNING"} or locked.state not in {
                    "PLANNED",
                    "BLOCKED",
                }:
                    continue
                blocker = "; ".join(exc.messages) if isinstance(exc, ValidationError) else str(exc)
                if blocker != locked.blocker or locked.state != "BLOCKED":
                    recipe = refusal_recipe(exc)
                    locked.state, locked.blocker, locked.blocker_i18n = "BLOCKED", blocker, recipe
                    locked.save()
                    event(locked.release, None, "BLOCKED", thaw_text(recipe, blocker), locked)
    for operation in ReleaseExecution.objects.filter(state="RUNNING", deadline__lte=now):
        with transaction.atomic():
            lock_releases()
            operation = ReleaseExecution.objects.select_for_update().get(pk=operation.pk)
            if operation.state != "RUNNING":
                continue
            operation.state, operation.error = (
                "VERIFYING",
                gettext("The executor did not confirm the result by the deadline."),
            )
            operation.save()
            operation.stage.state = "VERIFYING"
            operation.stage.save()
            event(operation.stage.release, None, "VERIFYING", operation.error, operation.stage)
    for operation in ReleaseExecution.objects.filter(state="QUEUED"):
        dispatch_jobs = BackgroundJob.objects.filter(unique_key=f"release-dispatch:{operation.pk}")
        if dispatch_jobs.filter(status__in=["PENDING", "RUNNING", "RETRY"]).exists():
            continue
        if not dispatch_jobs.filter(status="DEAD").exists():
            continue
        from integrations.release_transport import _cancel_queued_by_id

        _cancel_queued_by_id(
            operation.pk,
            ValidationError(gettext("Release dispatch failed after the maximum number of attempts.")),
        )


def version_graph(*, actor, target=None, stage=None, version=None):
    permitted = set(visible_versions(actor).values_list("pk", flat=True))
    current = (
        {
            key: row.available
            for key, row in state_map(target or stage.target).items()
            if row.available and row.confirmed_at
        }
        if target or stage
        else {}
    )
    proposed = dict(current)
    if stage:
        proposed.update({v.target_key: v for v in stage_versions(stage)})
    if version:
        require_version(actor, version)
        queue, seen = [version], set()
        while queue:
            row = queue.pop()
            if row.pk in seen or row.pk not in permitted:
                continue
            seen.add(row.pk)
            proposed[row.target_key] = row
            queue.extend(dep.accepted_version for dep in row.dependencies.select_related("accepted_version"))
    nodes, edges = [], []
    for key, row in proposed.items():
        if row.pk not in permitted:
            continue
        nodes.append(
            {
                "id": key,
                "version_id": str(row.pk),
                "label": str(row),
                "document": row.target_field.endswith("document"),
                "changed": key not in current or current[key].pk != row.pk,
                "previous": current[key].label if key in current and current[key].pk in permitted else None,
            }
        )
        for dep in row.dependencies.select_related("accepted_version"):
            other = dep.accepted_version
            if other.pk in permitted and other.target_key in proposed:
                edges.append(
                    {
                        "source": key,
                        "target": other.target_key,
                        "relation": dep.relation,
                        "accepted_version": str(other.pk),
                        "source_label": str(row),
                        "target_label": str(other),
                        "compatible": proposed[other.target_key].pk == other.pk,
                    }
                )
    return {"nodes": nodes, "edges": edges}


@transaction.atomic
def retire_version(*, actor, version):
    lock_releases()
    version = ItemVersion.objects.select_for_update().get(pk=version.pk)
    require_version(actor, version, "update")
    if version.installed_at.exists() or version.available_at.exists():
        raise ValidationError(gettext("Replace the version in the destinations before removing it."))
    if version.releases.exclude(state__in=["COMPLETED", "CANCELLED"]).exists():
        raise ValidationError(gettext("The version integrates an open release."))
    version.state = ItemVersion.State.RETIRED
    version.save()
    AuditEvent.append(
        action="VERSION_RETIRED", object_type="governance.itemversion", object_id=str(version.pk), actor=actor
    )
    return version


@transaction.atomic
def cancel_release(*, actor, release, notes):
    from integrations.release_models import ReleaseExecution

    lock_releases()
    release = Release.objects.select_for_update().get(pk=release.pk)
    require(actor, RELEASE_CAP, "delete", release.unit_id)
    if not notes.strip() or release.state not in {"DRAFT", "APPROVED"}:
        raise ValidationError(gettext("Justify canceling an unstarted release."))
    if (
        release.stages.filter(actual_start__isnull=False).exists()
        or ReleaseExecution.objects.filter(
            stage__release=release, state__in=["QUEUED", "RUNNING", "VERIFYING"]
        ).exists()
    ):
        raise ValidationError(
            gettext("The release has executions; confirm the result and plan the reversal.")
        )
    release.state = Release.State.CANCELLED
    release.save()
    event(release, actor, "CANCELLED", notes)
    return release


@transaction.atomic
def close_release(*, actor, release, notes):
    """Accept recorded outcomes without pretending a failed deployment succeeded."""
    from integrations.release_models import ReleaseExecution

    lock_releases()
    release = Release.objects.select_for_update().get(pk=release.pk)
    require(actor, RELEASE_CAP, "approve", release.unit_id)
    if actor.pk != release.owner_id or release.state != "RUNNING" or not notes.strip():
        raise ValidationError(
            gettext(
                "The responsible person shall record the acceptance of the results of the release in progress."
            )
        )
    if (
        release.stages.filter(required=True).exclude(state__in=["ACCEPTED", "ROLLED_BACK", "FAILED"]).exists()
        or ReleaseExecution.objects.filter(
            stage__release=release, state__in=["QUEUED", "RUNNING", "VERIFYING"]
        ).exists()
    ):
        raise ValidationError(gettext("Confirm the results of all mandatory stages before closing."))
    for stage in release.stages.filter(required=True, state__in=["ROLLED_BACK", "FAILED"]):
        stage.accepted_by, stage.accepted_at, stage.acceptance_notes = actor, timezone.now(), notes
        stage.save()
    release.state, release.completed_at = Release.State.COMPLETED, timezone.now()
    release.save()
    event(release, actor, "COMPLETED", notes)
    return release
