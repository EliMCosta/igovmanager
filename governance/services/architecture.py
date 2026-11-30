"""Scoped enterprise architecture and immutable evidence, shared by UI, API and CSV."""

import csv
import hashlib
import io
import json
import re
from collections import deque
from copy import deepcopy
from datetime import timedelta

from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.serializers.json import DjangoJSONEncoder
from django.db import connection, transaction
from django.db.models import Q
from django.urls import reverse
from django.utils import timezone
from django.utils.text import format_lazy
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy

from core.localization import localized_date
from core.models import (
    CapabilityCode,
    ModuleConfiguration,
    Notification,
    NotificationEventType,
    NotificationSeverity,
    OrganizationUnit,
)
from core.module_access import ModuleAvailability, current_availability
from core.permissions import has_action_capability, scope_queryset
from core.review import notify, record_transition, reviewer_queryset
from governance import architecture_models as m
from governance.models import GuidingDocumentRevisionState
from governance.services.scoped_records import apply_scoped_values, scoped_governance_records

CAP = CapabilityCode.ARCHITECTURE_MANAGE
REVIEW = CapabilityCode.ARCHITECTURE_REVIEW
RESOURCES = {
    "elements": (m.ArchitectureElement, gettext_lazy("Architecture elements")),
    "relations": (m.ArchitectureRelation, gettext_lazy("Enterprise relationships")),
    "snapshots": (m.ArchitectureSnapshot, gettext_lazy("Architecture baselines")),
    "scenarios": (m.ArchitectureScenario, gettext_lazy("Target scenarios")),
    "transitions": (m.ArchitectureTransition, gettext_lazy("Architecture transitions")),
}


def lock():
    """One transaction lock precedes row locks for architecture and investment commands."""
    if connection.vendor == "postgresql":
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_advisory_xact_lock(%s)", [734_821_061])


def json_ready(value):
    return json.loads(json.dumps(value, cls=DjangoJSONEncoder, sort_keys=True))


def digest(value):
    return hashlib.sha256(
        json.dumps(json_ready(value), sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def require_module(key="architecture"):
    disabled = ModuleConfiguration.objects.filter(pk=1).values_list("disabled_keys", flat=True).first()
    if not ModuleAvailability(disabled or ()).enabled(key):
        raise PermissionDenied(_("A required module is disabled; the analysis cannot be waived."))


def visible(actor, model, *, queryset=None):
    queryset = model.objects.all() if queryset is None else queryset
    if not actor or not actor.is_authenticated:
        return queryset.none()
    rows = scope_queryset(queryset, actor, roles=(CAP, REVIEW))
    # Restricted repository content needs explicit maintenance or review scope.
    restricted_units = scope_queryset(
        OrganizationUnit.objects.all(),
        actor,
        field="pk",
        roles=("governance.architecture.update", "governance.architecture.review"),
    )
    rows = rows.filter(Q(visibility="INTERNAL") | Q(unit__in=restricted_units))
    if model is m.ArchitectureElement:
        from governance.models import GovernanceDecision, GuidingDocumentRevision, ValueStream
        from governance.release_api import scoped
        from governance.services.planning_value import visible as value_visible
        from governance.services.topology import scoped_topology_nodes

        rows = rows.filter(Q(resource__isnull=True) | Q(resource__in=scoped_topology_nodes(actor)))
        rows = rows.filter(
            Q(guiding_revision__isnull=True) | Q(guiding_revision__in=scoped(actor, GuidingDocumentRevision))
        )
        rows = rows.filter(Q(decision__isnull=True) | Q(decision__in=scoped(actor, GovernanceDecision)))
        rows = rows.filter(
            Q(value_stream__isnull=True) | Q(value_stream__in=value_visible(actor, ValueStream))
        )
    if model is m.ArchitectureRelation:
        elements = visible(actor, m.ArchitectureElement)
        rows = rows.filter(source__in=elements, target__in=elements)
    if model is m.ArchitectureSnapshot:
        # A frozen snapshot can contain references whose scope has since changed.
        elements = set(str(pk) for pk in visible(actor, m.ArchitectureElement).values_list("pk", flat=True))
        relations = set(str(pk) for pk in visible(actor, m.ArchitectureRelation).values_list("pk", flat=True))
        allowed_references = {}
        rows = rows.filter(
            pk__in=[
                r.pk
                for r in rows
                if snapshot_accessible(actor, r.content, allowed_references=allowed_references)
                and (
                    ({r.content["record"]} <= elements | relations)
                    if "record" in r.content
                    else (
                        {e["id"] for e in r.content.get("elements", [])} <= elements
                        and {e["id"] for e in r.content.get("relations", [])} <= relations
                    )
                )
            ]
        )
    if model in {m.ArchitectureScenario, m.ArchitectureTransition}:
        from governance.services.planning_access import can_view_cycle, scoped_planning_cycles

        path = "plan_revision" if model is m.ArchitectureScenario else "scenario__plan_revision"
        rows = rows.filter(**{f"{path}__plan__cycle__in": scoped_planning_cycles(actor)})
        allowed = [
            item.pk
            for item in rows.select_related(f"{path}__plan__cycle")
            if can_view_cycle(
                actor,
                (
                    item.plan_revision if model is m.ArchitectureScenario else item.scenario.plan_revision
                ).plan.cycle,
                restricted=item.visibility == "RESTRICTED",
            )
        ]
        if not allowed:
            return rows.none()
        rows = rows.filter(pk__in=allowed)
        if model is m.ArchitectureScenario:
            baselines = m.ArchitectureSnapshot.objects.filter(pk__in=rows.order_by().values("baseline_id"))
            rows = rows.filter(baseline__in=visible(actor, m.ArchitectureSnapshot, queryset=baselines))
        else:
            scenarios = m.ArchitectureScenario.objects.filter(pk__in=rows.order_by().values("scenario_id"))
            rows = rows.filter(
                scenario__in=visible(actor, m.ArchitectureScenario, queryset=scenarios),
                element__in=visible(actor, m.ArchitectureElement),
            )
    return rows


def safe_definition(actor, model, content, *, allowed_references=None):
    """Redact historical references using today's source-domain permissions."""
    from governance.models import TopologyNode

    def allowed_ids(model, ids=None):
        if allowed_references is not None:
            if model not in allowed_references:
                allowed_references[model] = {
                    str(pk) for pk in readable_related(actor, model).values_list("pk", flat=True)
                }
            return allowed_references[model]
        rows = readable_related(actor, model)
        if ids is not None:
            rows = rows.filter(pk__in=ids)
        return {str(pk) for pk in rows.values_list("pk", flat=True)}

    result = deepcopy(content or {})
    omitted = False
    for field in model._meta.get_fields():
        if not field.is_relation or field.name not in result:
            continue
        value = result[field.name]
        if not value:
            continue
        ids = value if field.many_to_many else [value]
        allowed = allowed_ids(field.related_model, ids)
        if set(ids) - allowed:
            result[field.name] = [pk for pk in ids if pk in allowed] if field.many_to_many else None
            omitted = True
    if "dependencies" in result:
        allowed = allowed_ids(TopologyNode)
        dependencies = result["dependencies"]
        result["dependencies"] = [row for row in dependencies if str(row["target_id"]) in allowed]
        omitted |= len(dependencies) != len(result["dependencies"])
    if omitted:
        result["references_omitted"] = True
    return result


def snapshot_accessible(actor, content, *, allowed_references=None):
    rows = [content] if "record" in content else content.get("elements", []) + content.get("relations", [])
    for row in rows:
        definition = row.get("definition", {})
        model = m.ArchitectureRelation if "source" in definition else m.ArchitectureElement
        if safe_definition(actor, model, definition, allowed_references=allowed_references).get(
            "references_omitted"
        ):
            return False
    return True


def require(actor, record, action="update"):
    require_module()
    cap = REVIEW if action == "review" else CAP
    if (
        not actor
        or not actor.is_active
        or not has_action_capability(actor, cap, action, unit_id=str(record.unit_id))
    ):
        raise PermissionDenied(_("You cannot perform this architecture action in this unit."))
    if not record._state.adding and not visible(actor, type(record)).filter(pk=record.pk).exists():
        raise PermissionDenied


def can_export(actor):
    return has_action_capability(actor, CAP, "export") and all(
        has_action_capability(actor, CAP, "export", unit_id=str(unit_id))
        for unit_id in visible(actor, m.ArchitectureElement)
        .order_by()
        .values_list("unit_id", flat=True)
        .distinct()
    )


def readable_related(actor, model):
    return related(actor, model, include_inactive=True)


def related(actor, model, *, include_inactive=False):
    if model in {item[0] for item in RESOURCES.values()}:
        return visible(actor, model)
    if model is OrganizationUnit:
        units = model.objects.all() if include_inactive else model.objects.filter(active=True)
        return scope_queryset(units, actor, field="pk", roles=(CAP, REVIEW))
    if include_inactive and model is get_user_model():
        return model.objects.all()
    from governance.models import (
        GuidingDocument,
        ICTPlanRevision,
        InstitutionalObjective,
        ReferenceValue,
        TopologyNode,
        ValueStream,
    )
    from governance.release_api import scoped

    if model is ReferenceValue:
        values = model.objects.filter(kind="BUSINESS_CAPABILITY")
        return values if include_inactive else values.filter(active=True)
    if model is TopologyNode:
        from governance.services.topology import scoped_topology_nodes

        return scoped_topology_nodes(actor)
    if model is ICTPlanRevision:
        from governance.services.planning_access import can_view_cycle, scoped_planning_cycles

        rows = model.objects.filter(plan__cycle__in=scoped_planning_cycles(actor)).select_related(
            "plan__cycle"
        )
        return rows.filter(
            pk__in=[r.pk for r in rows if can_view_cycle(actor, r.plan.cycle, restricted=True)]
        )
    if model is InstitutionalObjective:
        # Objectives have no unit; they follow their guiding document's visibility.
        return model.objects.filter(
            document__in=scoped_governance_records(GuidingDocument.objects.all(), actor)
        )
    if model is ValueStream:
        from governance.services.planning_value import visible as value_visible

        return value_visible(actor, model)
    from governance.service_management_api import related_queryset

    return (
        related_queryset(actor, model)
        if model._meta.label_lower == "governance.planningaction"
        else scoped(actor, model)
    )


def editable_fields(model):
    return [
        f.name
        for f in model._meta.get_fields()
        if f.editable and not f.auto_created and f.name not in {"id", "created_at", "updated_at"}
    ]


@transaction.atomic
def save_record(actor, instance, values, *, _action: str | None = None):
    lock()
    if isinstance(instance, m.ArchitectureSnapshot):
        raise ValidationError(_("Capture a baseline from verified architecture records."))
    adding = instance._state.adding
    if not adding:
        instance = type(instance).objects.select_for_update().get(pk=instance.pk)
        require(actor, instance, _action or "update")
        if getattr(instance, "state", None) == "RETIRED":
            raise ValidationError(_("A retired architecture record cannot be edited."))
        if isinstance(instance, (m.ArchitectureScenario, m.ArchitectureTransition)):
            revision = (
                instance.plan_revision
                if isinstance(instance, m.ArchitectureScenario)
                else instance.scenario.plan_revision
            )
            if revision.state not in {"DRAFT", "RETURNED"}:
                raise ValidationError(_("Revise the plan before changing its architecture proposal."))
    if set(values) - set(editable_fields(type(instance))):
        raise ValidationError(_("Unsupported or derived fields."))
    many = apply_scoped_values(actor, instance, values, related)
    require(actor, instance, _action or ("create" if adding else "update"))
    if isinstance(instance, (m.ArchitectureScenario, m.ArchitectureTransition)):
        from governance.services.planning_assurance import team

        revision = (
            instance.plan_revision
            if isinstance(instance, m.ArchitectureScenario)
            else instance.scenario.plan_revision
        )
        team(actor, revision)
        if revision.state not in {"DRAFT", "RETURNED"}:
            raise ValidationError(_("Revise the plan before changing its architecture proposal."))
    if isinstance(instance, m.ArchitectureTransition) and "addressed_gaps" in many:
        if any(gap.kind != m.ArchitectureElement.Kind.GAP for gap in many["addressed_gaps"]):
            raise ValidationError({"addressed_gaps": _("Select only architecture gap elements.")})
        if not adding:
            preserved = list(instance.addressed_gaps.exclude(pk__in=visible(actor, m.ArchitectureElement)))
            if preserved:
                seen = {gap.pk for gap in many["addressed_gaps"]}
                many["addressed_gaps"].extend(gap for gap in preserved if gap.pk not in seen)
    if hasattr(instance, "state"):
        instance.state = "DRAFT"
    instance.save()
    for name, value in many.items():
        getattr(instance, name).set(value)
    record_transition(instance, actor, "ARCHITECTURE_CREATE" if adding else "ARCHITECTURE_UPDATE")
    return instance


def with_definitions(rows):
    """Load definition dependencies in bounded queries for repository reads."""
    paths = ["capability", "decision", "guiding_revision__document", "resource"] + [
        "resource__" + name
        for name in (
            "service",
            "product",
            "application",
            "configuration_item",
            "process",
            "contract",
            "supplier",
        )
    ]
    if rows.model is m.ArchitectureElement:
        return rows.select_related(*paths).prefetch_related("objectives", "resource__outgoing_edges")
    if rows.model is m.ArchitectureRelation:
        return rows.select_related(
            "source",
            "target",
            *[endpoint + "__" + path for endpoint in ("source", "target") for path in paths],
        ).prefetch_related(
            *[
                endpoint + "__" + path
                for endpoint in ("source", "target")
                for path in ("objectives", "resource__outgoing_edges")
            ]
        )
    return rows


def definition(record):
    result = {}
    for name in editable_fields(type(record)):
        field = record._meta.get_field(name)
        if field.many_to_many:
            result[name] = sorted(str(row.pk) for row in getattr(record, name).all())
        elif field.is_relation:
            pk = getattr(record, field.attname)
            result[name] = str(pk) if pk is not None else None
        else:
            result[name] = getattr(record, name)
    if isinstance(record, m.ArchitectureElement) and record.resource_id:
        node = record.resource
        canonical = next(
            (
                getattr(node, field)
                for field in (
                    "service",
                    "product",
                    "application",
                    "configuration_item",
                    "process",
                    "contract",
                    "supplier",
                )
                if getattr(node, f"{field}_id")
            ),
            None,
        )
        result["canonical"] = {
            "id": str(node.pk),
            "kind": node.kind,
            "label": str(canonical or node),
            "updated_at": canonical.updated_at if canonical else node.updated_at,
        }
        result["dependencies"] = [
            {"target_id": edge.target_id, "relation": edge.relation}
            for edge in sorted(node.outgoing_edges.all(), key=lambda edge: (edge.target_id, edge.relation))
        ]
    if isinstance(record, m.ArchitectureElement) and record.capability_id:
        result["capability_reference"] = {
            "code": record.capability.code,
            "label": record.capability.label,
            "active": record.capability.active,
        }
    if isinstance(record, m.ArchitectureElement) and record.decision_id:
        result["decision_revision"] = {
            "id": str(record.decision_id),
            "updated_at": record.decision.updated_at,
        }
    return json_ready(result)


def source_in_force(revision):
    # Superseded, revoked and expired revisions stay linked as history but no longer back the record.
    return (
        revision.document.current_revision_id == revision.pk
        and revision.effective_status == GuidingDocumentRevisionState.APPROVED
    )


def is_current(record, *, current_definition=None):
    return bool(
        record.state in {"VERIFIED", "RETIRED"}
        and record.current_snapshot
        and record.current_snapshot.get("definition")
        == (definition(record) if current_definition is None else current_definition)
        and (
            record.state == "RETIRED"
            or not isinstance(record, m.ArchitectureElement)
            or record.next_review >= timezone.localdate()
        )
        and (
            record.state == "RETIRED"
            or not getattr(record, "guiding_revision_id", None)
            or source_in_force(record.guiding_revision)
        )
        and (
            not isinstance(record, m.ArchitectureRelation)
            or record.state == "RETIRED"
            or (
                record.source.state == "VERIFIED"
                and record.target.state == "VERIFIED"
                and is_current(record.source)
                and is_current(record.target)
            )
        )
    )


@transaction.atomic
def verify(actor, record, evidence, *, transition=None):
    lock()
    record = type(record).objects.select_for_update().get(pk=record.pk)
    require(actor, record, "review")
    if record.state == "RETIRED":
        raise ValidationError(_("A retired architecture record cannot be verified again."))
    if (
        isinstance(record, m.ArchitectureElement)
        and m.ArchitectureTransition.objects.filter(
            element=record, scenario__plan_revision__state="APPROVED", realized_at__isnull=True
        )
        .exclude(pk=getattr(transition, "pk", None))
        .exists()
    ):
        raise ValidationError(
            _("Confirm the approved transition with its execution evidence before verifying this element.")
        )
    if not evidence.strip():
        raise ValidationError(_("Record the evidence used to verify the realized architecture."))
    record.full_clean()
    if isinstance(record, m.ArchitectureRelation) and not all(
        is_current(e) for e in (record.source, record.target)
    ):
        raise ValidationError(_("Verify both endpoints before verifying their relationship."))
    if isinstance(record, m.ArchitectureElement) and record.next_review < timezone.localdate():
        raise ValidationError(_("Schedule a future architecture review."))
    if getattr(record, "guiding_revision_id", None) and not source_in_force(record.guiding_revision):
        raise ValidationError(_("Link the guiding document's current revision in force before verifying."))
    record.current_snapshot = {
        "definition": definition(record),
        "evidence": evidence,
        "verified_at": timezone.now().isoformat(),
        "verified_by": actor.pk,
    }
    record.state = "VERIFIED"
    if isinstance(record, m.ArchitectureElement):
        record.verified_at = timezone.now()
        record.verified_by = actor
    record.save()
    # Every confirmation gets its own immutable evidence, including later corrections.
    m.ArchitectureSnapshot.objects.create(
        unit=record.unit,
        owner=record.owner,
        title=record.title,
        visibility=record.visibility,
        captured_by=actor,
        content={"record": str(record.pk), **record.current_snapshot},
        digest=digest(record.current_snapshot),
    )
    record_transition(record, actor, "ARCHITECTURE_VERIFY", metadata=record.current_snapshot)
    return record


@transaction.atomic
def retire_relation(actor, record, evidence):
    lock()
    record = m.ArchitectureRelation.objects.select_for_update().get(pk=record.pk)
    require(actor, record, "review")
    if not evidence.strip():
        raise ValidationError(_("Record the evidence used to verify the realized architecture."))
    record.state = "RETIRED"
    record.current_snapshot = {
        "definition": definition(record),
        "evidence": evidence,
        "verified_at": timezone.now().isoformat(),
        "verified_by": actor.pk,
        "retired": True,
    }
    record.save()
    m.ArchitectureSnapshot.objects.create(
        unit=record.unit,
        owner=record.owner,
        title=record.title,
        visibility=record.visibility,
        captured_by=actor,
        content={"record": str(record.pk), **record.current_snapshot},
        digest=digest(record.current_snapshot),
    )
    record_transition(record, actor, "ARCHITECTURE_RELATION_RETIRE", metadata={"evidence": evidence})
    return record


def filter_by_layer(queryset, layer: str):
    """Filter ArchitectureElement queryset by TOGAF ADM layer (BDAT + Motivation)."""
    if not layer or layer not in m.ArchitectureLayer.values:
        return queryset
    if layer == m.ArchitectureLayer.MOTIVATION:
        return queryset.filter(kind__in=m.MOTIVATION_ELEMENT_KINDS)
    if layer == m.ArchitectureLayer.BUSINESS:
        return queryset.filter(kind__in=m.BUSINESS_ELEMENT_KINDS)
    if layer == m.ArchitectureLayer.DATA:
        return queryset.filter(kind=m.ArchitectureElement.Kind.DATA)
    if layer == m.ArchitectureLayer.APPLICATION:
        return queryset.filter(
            Q(kind=m.ArchitectureElement.Kind.INTERFACE)
            | Q(
                kind=m.ArchitectureElement.Kind.RESOURCE, resource__kind__in=m.APPLICATION_RESOURCE_NODE_KINDS
            )
        )
    return queryset.filter(kind=m.ArchitectureElement.Kind.RESOURCE).exclude(
        resource__kind__in=m.APPLICATION_RESOURCE_NODE_KINDS
    )


def can_delete_draft(actor, record) -> bool:
    if isinstance(record, m.ArchitectureSnapshot) or record._state.adding:
        return False
    if not actor or not actor.is_active:
        return False
    if not has_action_capability(actor, CAP, "delete", unit_id=str(record.unit_id)):
        return False
    if not visible(actor, type(record)).filter(pk=record.pk).exists():
        return False
    if isinstance(record, m.ArchitectureElement):
        return (
            record.state == "DRAFT"
            and not record.current_snapshot
            and not record.children.exists()
            and not record.outgoing_relations.exists()
            and not record.incoming_relations.exists()
            and not record.architecturetransition_set.exists()
            and not record.addressing_transitions.exists()
            and not record.planningsolutionassessment_set.exists()
        )
    if isinstance(record, m.ArchitectureRelation):
        return record.state == "DRAFT" and not record.current_snapshot
    if isinstance(record, m.ArchitectureScenario):
        if (
            record.plan_revision.state not in {"DRAFT", "RETURNED"}
            or record.transitions.exists()
            or record.planningsolutionassessment_set.exists()
        ):
            return False
        from governance.services.planning_assurance import team

        try:
            team(actor, record.plan_revision)
        except PermissionDenied:
            return False
        return True
    if isinstance(record, m.ArchitectureTransition):
        if (
            record.realized_at
            or record.scenario.plan_revision.state not in {"DRAFT", "RETURNED"}
            or record.bpm_deliveries.exists()
        ):
            return False
        from governance.services.planning_assurance import team

        try:
            team(actor, record.scenario.plan_revision)
        except PermissionDenied:
            return False
        return True
    return False


@transaction.atomic
def delete_draft(actor, record, reason=""):
    lock()
    if isinstance(record, m.ArchitectureSnapshot):
        raise ValidationError(_("Preserve the architecture snapshot history."))
    record = type(record).objects.select_for_update().get(pk=record.pk)
    require(actor, record, "delete")
    if isinstance(record, (m.ArchitectureScenario, m.ArchitectureTransition)):
        from governance.services.planning_assurance import team

        revision = (
            record.plan_revision
            if isinstance(record, m.ArchitectureScenario)
            else record.scenario.plan_revision
        )
        team(actor, revision)
    if not can_delete_draft(actor, record):
        raise ValidationError(
            _("Only unverified draft records without linked history or references can be deleted.")
        )
    record_transition(
        record, actor, "ARCHITECTURE_DELETE", metadata={"title": record.title, "reason": reason.strip()}
    )
    record.delete()


def can_retire_element(actor, record) -> bool:
    if not isinstance(record, m.ArchitectureElement) or record._state.adding or record.state == "RETIRED":
        return False
    return bool(
        actor
        and actor.is_active
        and has_action_capability(actor, REVIEW, "review", unit_id=str(record.unit_id))
        and visible(actor, m.ArchitectureElement).filter(pk=record.pk).exists()
    )


@transaction.atomic
def retire_element(actor, record, evidence):
    lock()
    record = m.ArchitectureElement.objects.select_for_update().get(pk=record.pk)
    require(actor, record, "review")
    if record.state == "RETIRED":
        raise ValidationError(_("This architecture element is already retired."))
    if not evidence.strip():
        raise ValidationError(_("Record the evidence used to verify the realized architecture."))
    if m.ArchitectureTransition.objects.filter(
        element=record, scenario__plan_revision__state="APPROVED", realized_at__isnull=True
    ).exists():
        raise ValidationError(
            _("Confirm the approved transition with its execution evidence before retiring this element.")
        )
    if (
        m.ArchitectureRelation.objects.filter(Q(source=record) | Q(target=record))
        .exclude(state="RETIRED")
        .exists()
    ):
        raise ValidationError(_("Retire active relationships connected to this element before retiring it."))
    if record.resource_id and record.resource.active:
        raise ValidationError(_("Confirm retirement in the canonical catalog before retiring this element."))
    record.state = "RETIRED"
    record.current_snapshot = {
        "definition": definition(record),
        "evidence": evidence,
        "verified_at": timezone.now().isoformat(),
        "verified_by": actor.pk,
        "retired": True,
    }
    record.save()
    m.ArchitectureSnapshot.objects.create(
        unit=record.unit,
        owner=record.owner,
        title=record.title,
        visibility=record.visibility,
        captured_by=actor,
        content={"record": str(record.pk), **record.current_snapshot},
        digest=digest(record.current_snapshot),
    )
    record_transition(record, actor, "ARCHITECTURE_ELEMENT_RETIRE", metadata={"evidence": evidence})
    return record


@transaction.atomic
def bulk_verify(actor, model, pks, evidence):
    """Verify multiple scoped elements or relations with shared evidence, creating individual snapshots."""
    lock()
    require_module()
    if model not in {m.ArchitectureElement, m.ArchitectureRelation}:
        raise ValidationError(_("Bulk verification applies only to architecture elements and relationships."))
    if not evidence or not evidence.strip():
        raise ValidationError(_("Record the evidence used to verify the realized architecture."))
    unique_pks = list(dict.fromkeys(str(pk) for pk in pks if pk))
    if not unique_pks:
        raise ValidationError(_("Select at least one record to verify."))
    records = list(visible(actor, model).filter(pk__in=unique_pks).order_by("title", "pk"))
    if len(records) != len(unique_pks):
        raise PermissionDenied(_("You cannot perform this architecture action in this unit."))
    verified = []
    for item in records:
        verified.append(verify(actor, item, evidence))
    return verified


def _slug_code(prefix: str, raw: str, fallback: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_-]+", "-", (raw or "").strip()).strip("-").upper()
    body = cleaned or fallback.upper()
    return f"{prefix}-{body}"[:80]


def _unique_code(unit, candidate: str, used: set[str]) -> str:
    code = candidate[:80]
    if code not in used:
        used.add(code)
        return code
    suffix = 2
    while True:
        trimmed = candidate[: 80 - len(str(suffix)) - 1]
        proposal = f"{trimmed}-{suffix}"
        if proposal not in used:
            used.add(proposal)
            return proposal
        suffix += 1


def catalog_sync_candidates(actor, unit) -> list[dict]:
    """Canonical catalog records in this unit that do not yet have an ArchitectureElement."""
    from governance.models import GovernanceDecision, ReferenceValue, TopologyNode, ValueStream

    require(actor, m.ArchitectureElement(unit=unit), "create")
    existing_codes = set(m.ArchitectureElement.objects.filter(unit=unit).values_list("code", flat=True))
    used_codes = set(existing_codes)
    mapped_resources = set(
        m.ArchitectureElement.objects.filter(resource__isnull=False).values_list("resource_id", flat=True)
    )
    mapped_capabilities = set(
        m.ArchitectureElement.objects.filter(capability__isnull=False).values_list("capability_id", flat=True)
    )
    mapped_streams = set(
        m.ArchitectureElement.objects.filter(value_stream__isnull=False).values_list(
            "value_stream_id", flat=True
        )
    )
    mapped_decisions = set(
        m.ArchitectureElement.objects.filter(decision__isnull=False).values_list("decision_id", flat=True)
    )
    candidates = []

    availability = current_availability()
    node_modules = {
        "APPLICATION": "applications",
        "PRODUCT": "products",
        "BUSINESS_SERVICE": "services",
        "TECHNICAL_SERVICE": "services",
        "CI": "configuration-items",
        "IT_PROCESS": "processes",
    }
    node_prefixes = {
        "APPLICATION": "APP",
        "PRODUCT": "PRD",
        "BUSINESS_SERVICE": "SVC",
        "TECHNICAL_SERVICE": "TSVC",
        "CI": "CI",
        "IT_PROCESS": "ITP",
    }
    enabled_node_kinds = [kind for kind, mod in node_modules.items() if availability.enabled(mod)]
    for node in (
        related(actor, TopologyNode)
        .filter(unit=unit, active=True, kind__in=enabled_node_kinds)
        .exclude(pk__in=mapped_resources)
        .select_related("service", "product", "application", "configuration_item", "process")
        .order_by("kind", "label", "pk")
        if enabled_node_kinds
        else ()
    ):
        canonical = next(
            (
                getattr(node, field)
                for field in ("service", "product", "application", "configuration_item", "process")
                if getattr(node, f"{field}_id")
            ),
            None,
        )
        if canonical and getattr(canonical, "lifecycle", None) == "RETIRED":
            continue
        raw_code = getattr(canonical, "code", "") or str(node.pk)[:8]
        layer = (
            m.ArchitectureLayer.APPLICATION
            if node.kind in m.APPLICATION_RESOURCE_NODE_KINDS
            else m.ArchitectureLayer.TECHNOLOGY
        )
        candidates.append(
            {
                "key": f"RESOURCE:{node.pk}",
                "kind": m.ArchitectureElement.Kind.RESOURCE,
                "kind_label": node.get_kind_display(),
                "layer": layer,
                "layer_label": m.ArchitectureLayer(layer).label,
                "code": _unique_code(
                    unit, _slug_code(node_prefixes[node.kind], raw_code, str(node.pk)[:8]), used_codes
                ),
                "title": (node.label or str(canonical or node))[:240],
                "description": (getattr(canonical, "description", "") or node.label or str(node)).strip(),
                "field": "resource",
                "object": node,
            }
        )

    for cap in (
        related(actor, ReferenceValue).exclude(pk__in=mapped_capabilities).order_by("code", "label", "pk")
    ):
        candidates.append(
            {
                "key": f"CAPABILITY:{cap.pk}",
                "kind": m.ArchitectureElement.Kind.CAPABILITY,
                "kind_label": m.ArchitectureElement.Kind.CAPABILITY.label,
                "layer": m.ArchitectureLayer.BUSINESS,
                "layer_label": m.ArchitectureLayer.BUSINESS.label,
                "code": _unique_code(unit, _slug_code("CAP", cap.code, str(cap.pk)[:8]), used_codes),
                "title": cap.label[:240],
                "description": (cap.description or cap.label).strip(),
                "field": "capability",
                "object": cap,
            }
        )

    for stream in (
        related(actor, ValueStream).filter(unit=unit).exclude(pk__in=mapped_streams).order_by("title", "pk")
        if availability.enabled("planning-demands")
        else ()
    ):
        candidates.append(
            {
                "key": f"VALUE_STREAM:{stream.pk}",
                "kind": m.ArchitectureElement.Kind.VALUE_STREAM,
                "kind_label": m.ArchitectureElement.Kind.VALUE_STREAM.label,
                "layer": m.ArchitectureLayer.BUSINESS,
                "layer_label": m.ArchitectureLayer.BUSINESS.label,
                "code": _unique_code(
                    unit, _slug_code("VS", stream.title[:32], str(stream.pk)[:8]), used_codes
                ),
                "title": stream.title[:240],
                "description": (stream.description or stream.expected_outcome or stream.title).strip(),
                "beneficiaries": (stream.beneficiaries or "").strip(),
                "field": "value_stream",
                "object": stream,
            }
        )

    for dec in (
        related(actor, GovernanceDecision)
        .filter(unit=unit)
        .exclude(pk__in=mapped_decisions)
        .order_by("reference", "title", "pk")
        if availability.enabled("decisions")
        else ()
    ):
        candidates.append(
            {
                "key": f"DECISION:{dec.pk}",
                "kind": m.ArchitectureElement.Kind.DECISION,
                "kind_label": m.ArchitectureElement.Kind.DECISION.label,
                "layer": m.ArchitectureLayer.MOTIVATION,
                "layer_label": m.ArchitectureLayer.MOTIVATION.label,
                "code": _unique_code(
                    unit, _slug_code("DEC", dec.reference or str(dec.pk)[:8], str(dec.pk)[:8]), used_codes
                ),
                "title": dec.title[:240],
                "description": (dec.decision or dec.rationale or dec.title).strip(),
                "field": "decision",
                "object": dec,
            }
        )

    return candidates


@transaction.atomic
def sync_from_catalog(actor, unit, keys, *, next_review=None):
    """Create ArchitectureElement drafts from selected canonical catalog candidates."""
    lock()
    require(actor, m.ArchitectureElement(unit=unit), "create")
    selected = set(keys or ())
    if not selected:
        raise ValidationError(_("Select at least one catalog item to import."))
    review_date = next_review or (timezone.localdate() + timedelta(days=180))
    if review_date < timezone.localdate():
        raise ValidationError(_("Schedule a future architecture review."))
    candidates = {row["key"]: row for row in catalog_sync_candidates(actor, unit)}
    unknown = selected - set(candidates)
    if unknown:
        raise ValidationError(_("One or more selected catalog items are no longer available in this unit."))
    created = []
    for key in [row["key"] for row in candidates.values() if row["key"] in selected]:
        row = candidates[key]
        values = {
            "unit": unit,
            "owner": actor,
            "title": row["title"],
            "visibility": "INTERNAL",
            "kind": row["kind"],
            "code": row["code"],
            "description": row["description"] or row["title"],
            "beneficiaries": row.get("beneficiaries", ""),
            "source_evidence": _("Imported from canonical institutional catalog."),
            "next_review": review_date,
            row["field"]: row["object"],
        }
        created.append(save_record(actor, m.ArchitectureElement(), values))
    return created


def architecture_health(actor, unit=None, *, elements=None, relations=None, transitions=None) -> dict:
    """TOGAF BDAT health summary for lean governance-by-exception."""
    today = timezone.localdate()
    horizon = today + timedelta(days=30)
    if elements is None:
        elements = list(with_definitions(visible(actor, m.ArchitectureElement)))
    if relations is None:
        relations = list(with_definitions(visible(actor, m.ArchitectureRelation)))
    if transitions is None:
        transitions = list(
            visible(actor, m.ArchitectureTransition).select_related("scenario__plan_revision", "element")
        )
    if unit:
        elements = [e for e in elements if e.unit_id == unit.pk]
        relations = [r for r in relations if r.unit_id == unit.pk]
        transitions = [t for t in transitions if t.unit_id == unit.pk]

    active_elements = [e for e in elements if e.state != "RETIRED"]
    active_relations = [r for r in relations if r.state != "RETIRED"]
    layer_counts = {layer: 0 for layer in m.ArchitectureLayer.values}
    for el in active_elements:
        layer_counts[el.togaf_layer] += 1

    verified_elements = [e for e in active_elements if is_current(e)]
    verified_relations = [r for r in active_relations if is_current(r)]
    pending_elements = len(active_elements) - len(verified_elements)
    pending_relations = len(active_relations) - len(verified_relations)
    overdue_reviews = [e for e in active_elements if e.next_review < today]
    due_soon_reviews = [e for e in active_elements if today <= e.next_review <= horizon]
    stale_principles = [
        e
        for e in active_elements
        if e.kind == m.ArchitectureElement.Kind.PRINCIPLE
        and e.guiding_revision_id
        and not source_in_force(e.guiding_revision)
    ]

    realized_capabilities = {r.source_id for r in verified_relations if r.kind == "REALIZED_BY"}
    supported_processes = {r.source_id for r in verified_relations if r.kind == "SUPPORTED_BY"}
    unmapped_capabilities = [
        e
        for e in verified_elements
        if e.kind in {m.ArchitectureElement.Kind.CAPABILITY, m.ArchitectureElement.Kind.PUBLIC_SERVICE}
        and e.pk not in realized_capabilities
    ]
    unmapped_processes = [
        e
        for e in verified_elements
        if e.kind == m.ArchitectureElement.Kind.PROCESS and e.pk not in supported_processes
    ]

    active_transition_ids = [
        t.pk for t in transitions if t.scenario.plan_revision.state not in {"SUPERSEDED", "DISCARDED"}
    ]
    addressed_gap_ids = (
        set(
            m.ArchitectureTransition.objects.filter(
                pk__in=active_transition_ids, addressed_gaps__isnull=False
            ).values_list("addressed_gaps__pk", flat=True)
        )
        if active_transition_ids
        else set()
    )
    unaddressed_gaps = [
        e
        for e in active_elements
        if e.kind == m.ArchitectureElement.Kind.GAP and e.pk not in addressed_gap_ids
    ]
    approved_pending_transitions = [
        t for t in transitions if t.scenario.plan_revision.state == "APPROVED" and not t.realized_at
    ]

    return {
        "total_active": len(active_elements),
        "verified_current": len(verified_elements),
        "pending_elements": pending_elements,
        "pending_relations": pending_relations,
        "pending_total": pending_elements + pending_relations,
        "overdue_reviews": len(overdue_reviews),
        "due_soon_reviews": len(due_soon_reviews),
        "stale_principles": len(stale_principles),
        "unmapped_capabilities": unmapped_capabilities,
        "unmapped_processes": unmapped_processes,
        "unaddressed_gaps": unaddressed_gaps,
        "approved_pending_transitions": len(approved_pending_transitions),
        "layers": [
            {"key": layer, "label": m.ArchitectureLayer(layer).label, "count": layer_counts[layer]}
            for layer in m.ArchitectureLayer.values
        ],
    }


def _architecture_alert_recipients(element):
    owner = element.owner
    if (
        owner
        and owner.is_active
        and has_action_capability(owner, CAP, "read", unit_id=str(element.unit_id))
        and visible(owner, m.ArchitectureElement).filter(pk=element.pk).exists()
    ):
        return [owner]
    return [
        reviewer
        for reviewer in reviewer_queryset(roles=(REVIEW,), unit_id=element.unit_id, action="review")
        if visible(reviewer, m.ArchitectureElement).filter(pk=element.pk).exists()
    ]


def schedule_architecture_alerts() -> dict[str, int]:
    """Send deduplicated review and stale-principle alerts for active architecture elements."""
    today = timezone.localdate()
    horizon = today + timedelta(days=30)
    created = 0
    elements = (
        m.ArchitectureElement.objects.exclude(state="RETIRED")
        .select_related("owner", "unit", "guiding_revision__document")
        .filter(Q(next_review__lte=horizon) | Q(guiding_revision__isnull=False))
    )
    for element in elements:
        events = []
        if element.next_review <= horizon:
            overdue = element.next_review < today
            events.append(
                (
                    "overdue" if overdue else "review",
                    element.next_review.isoformat(),
                    gettext_lazy("Overdue architecture review")
                    if overdue
                    else gettext_lazy("Upcoming architecture review"),
                    NotificationSeverity.ACTION if overdue else NotificationSeverity.WARNING,
                )
            )
        if element.guiding_revision_id and not source_in_force(element.guiding_revision):
            events.append(
                (
                    "stale-source",
                    str(element.guiding_revision_id),
                    gettext_lazy("Architecture principle with superseded or expired source"),
                    NotificationSeverity.WARNING,
                )
            )
        if not events:
            continue
        recipients = _architecture_alert_recipients(element)
        for event, event_key, title, severity in events:
            for recipient in recipients:
                dedup_key = f"architecture-{event}:{element.pk}:{event_key}:{recipient.pk}"
                existed = Notification.objects.filter(dedup_key=dedup_key).exists()
                notification = notify(
                    recipient,
                    key=dedup_key,
                    title=format_lazy("{}: {}", title, element.code),
                    message=format_lazy(
                        gettext_lazy("{value0} · scheduled review: {value1}."),
                        value0=element.title,
                        value1=localized_date(element.next_review),
                    ),
                    link=reverse("management:architecture-detail", args=["elements", element.pk]),
                    severity=severity,
                    event_type=NotificationEventType.GOVERNANCE_REVIEW,
                )
                created += int(notification is not None and not existed)
    return {"created": created}


def repository(actor, unit=None):
    elements = with_definitions(visible(actor, m.ArchitectureElement))
    relations = with_definitions(visible(actor, m.ArchitectureRelation))
    if unit:
        elements = elements.filter(unit=unit)
        relations = relations.filter(unit=unit)
    allowed_references = {}
    element_rows = [
        {
            "id": str(e.pk),
            "kind": e.kind,
            "title": e.title,
            "state": e.state,
            "current": is_current(e, current_definition=(pending := definition(e))),
            "definition": safe_definition(
                actor, type(e), e.current_snapshot.get("definition"), allowed_references=allowed_references
            ),
            "pending": safe_definition(actor, type(e), pending, allowed_references=allowed_references),
        }
        for e in elements
    ]
    relation_rows = [
        {
            "id": str(e.pk),
            "state": e.state,
            "current": is_current(e),
            "definition": safe_definition(
                actor, type(e), e.current_snapshot.get("definition"), allowed_references=allowed_references
            ),
        }
        for e in relations
    ]
    return {
        "elements": element_rows,
        "relations": relation_rows,
        "scope_limited": True,
        "pending": sum(not r["current"] for r in element_rows + relation_rows if r["state"] != "RETIRED"),
    }


@transaction.atomic
def capture(actor, unit, title):
    lock()
    record = m.ArchitectureSnapshot(
        unit=unit, owner=actor, title=title, visibility="RESTRICTED", captured_by=actor
    )
    require(actor, record, "review")
    unit_elements = with_definitions(m.ArchitectureElement.objects.filter(unit=unit))
    unit_relations = with_definitions(m.ArchitectureRelation.objects.filter(unit=unit))
    if (
        unit_elements.exclude(pk__in=visible(actor, m.ArchitectureElement)).exists()
        or unit_relations.exclude(pk__in=visible(actor, m.ArchitectureRelation)).exists()
    ):
        raise PermissionDenied(_("You cannot perform this architecture action in this unit."))
    content = repository(actor, unit)
    if not snapshot_accessible(actor, content):
        raise PermissionDenied(_("You cannot perform this architecture action in this unit."))
    active_elements = unit_elements.exclude(state="RETIRED")
    active_relations = unit_relations.exclude(state="RETIRED")
    if (
        not active_elements.exists()
        or active_elements.filter(state="DRAFT").exists()
        or active_relations.filter(state="DRAFT").exists()
        or any(not is_current(e) for e in active_elements)
        or any(not is_current(r) for r in active_relations)
        or not content["elements"]
        or content["pending"]
    ):
        raise ValidationError(_("Verify the scoped architecture records before capturing a baseline."))
    record.content = content
    record.digest = digest(content)
    record.save()
    record_transition(record, actor, "ARCHITECTURE_BASELINE", metadata={"digest": record.digest})
    return record


def impact(actor, element, *, limit=500):
    from governance.models import TopologyEdge
    from governance.services.topology import scoped_topology_nodes

    elements = {str(row.pk): row for row in with_definitions(visible(actor, m.ArchitectureElement))}
    root = str(element.pk)
    if root not in elements:
        raise PermissionDenied
    adjacency = {}
    for relation in with_definitions(visible(actor, m.ArchitectureRelation).filter(state="VERIFIED")):
        if is_current(relation):
            source, target = str(relation.source_id), str(relation.target_id)
            adjacency.setdefault(target, []).append((source, relation.kind, "enterprise"))
            if relation.kind == "INTEGRATES":
                adjacency.setdefault(source, []).append((target, relation.kind, "enterprise"))
    # Read the operational DAG without changing its storage, closure or semantics.
    nodes = {str(row.pk): row for row in scoped_topology_nodes(actor)}
    wrappers = {
        str(row.resource_id): key for key, row in elements.items() if row.resource_id and is_current(row)
    }

    def node_key(pk):
        return wrappers.get(str(pk), "topology:" + str(pk))

    labels = {key: row.title for key, row in elements.items()}
    current_flags = {key: is_current(row) for key, row in elements.items()}
    for key, node in nodes.items():
        labels[node_key(key)] = node.label
        current_flags.setdefault(node_key(key), True)
    for edge in TopologyEdge.objects.filter(source_id__in=nodes, target_id__in=nodes):
        adjacency.setdefault(node_key(edge.target_id), []).append(
            (node_key(edge.source_id), edge.relation, "operational")
        )
    paths, queue = {root: []}, deque([root])
    truncated = False
    while queue:
        current = queue.popleft()
        for target, kind, domain in adjacency.get(current, []):
            if target not in paths:
                if len(paths) >= limit:
                    truncated = True
                    continue
                paths[target] = paths[current] + [
                    {
                        "from": current,
                        "to": target,
                        "relation": kind,
                        "domain": domain,
                        "from_title": labels[current],
                        "to_title": labels[target],
                        "relation_label": dict(m.ArchitectureRelation._meta.get_field("kind").choices).get(
                            kind, kind
                        )
                        if domain == "enterprise"
                        else dict(TopologyEdge._meta.get_field("relation").choices).get(kind, kind),
                    }
                ]
                queue.append(target)
    return {
        "paths": [
            {"id": key, "title": labels[key], "path": path, "current": current_flags[key]}
            for key, path in paths.items()
        ],
        "truncated": truncated,
        "scope_limited": True,
        "notice": _(
            "Impact follows visible verified enterprise relationships and operational dependencies. Hidden or unverified relationships are excluded; this is a scoped analysis."
        ),
    }


@transaction.atomic
def realize(actor, transition, evidence, *, stage=None, change=None):
    lock()
    transition = (
        m.ArchitectureTransition.objects.select_for_update()
        .select_related("scenario__plan_revision", "element")
        .get(pk=transition.pk)
    )
    require(actor, transition, "review")
    if transition.realized_at:
        raise ValidationError(_("This transition was already confirmed."))
    if transition.scenario.plan_revision.state != "APPROVED" or not evidence.strip():
        raise ValidationError(_("Realization requires an approved scenario and acceptance evidence."))
    if stage:
        if not related(actor, type(stage)).filter(pk=stage.pk).exists() or stage.state != "ACCEPTED":
            raise ValidationError(_("Select an accepted release stage in your scope."))
        if transition.element.resource_id:
            node = transition.element.resource
            targets = {
                name: getattr(node, f"{name}_id")
                for name in ("product", "service", "application", "configuration_item", "process")
                if getattr(node, f"{name}_id")
            }
            if (
                not targets
                or not stage.items.filter(
                    **{f"version__{name}_id": pk for name, pk in targets.items()}
                ).exists()
            ):
                raise ValidationError(_("The accepted release must deliver this architecture resource."))
    if change:
        if not related(actor, type(change)).filter(pk=change.pk).exists() or change.status != "IMPLEMENTED":
            raise ValidationError(_("Select a completed change in your scope."))
        if (
            transition.element.resource_id
            and not change.target_nodes.filter(pk=transition.element.resource_id).exists()
        ):
            raise ValidationError(_("The implemented change must cover this architecture resource."))
    if transition.element.kind in {"RESOURCE", "INTERFACE"} and not (stage or change):
        raise ValidationError(_("Technical transitions require an accepted release or completed change."))
    if transition.target_attributes:
        allowed = {
            "title",
            "description",
            "beneficiaries",
            "inputs",
            "outputs",
            "classification",
            "authoritative_source",
        }
        if (
            not isinstance(transition.target_attributes, dict)
            or set(transition.target_attributes) - allowed
            or any(not isinstance(value, str) for value in transition.target_attributes.values())
        ):
            raise ValidationError(_("Target metadata contains unsupported fields or values."))
        save_record(actor, transition.element, transition.target_attributes, _action="review")
    if transition.kind == "RETIRE" and transition.element.resource_id:
        node = transition.element.resource
        for name in ("service", "product", "application", "configuration_item", "process"):
            resource = getattr(node, name)
            if resource and getattr(resource, "lifecycle", None) != "RETIRED":
                raise ValidationError(
                    _("Confirm retirement in the canonical catalog before realizing this transition.")
                )
    element = verify(actor, transition.element, evidence, transition=transition)
    if transition.kind == "RETIRE":
        element.state = "RETIRED"
        element.save()
    transition.realized_at = timezone.now()
    transition.realized_by = actor
    transition.realization_evidence = evidence
    transition.release_stage = stage
    transition.change = change
    transition.save()
    record_transition(transition, actor, "ARCHITECTURE_REALIZED", metadata={"evidence": evidence})
    return transition


CSV_FIELDS = (
    "kind",
    "code",
    "title",
    "description",
    "beneficiaries",
    "inputs",
    "outputs",
    "classification",
    "authoritative_source",
    "source_evidence",
    "next_review",
    "parent",
    "capability",
    "resource",
    "value_stream",
    "guiding_revision",
    "decision",
    "visibility",
)


def csv_values(actor, row):
    values = dict(row)
    for name in ("parent", "capability", "resource", "value_stream", "guiding_revision", "decision"):
        if name in values:
            pk = values[name]
            if not pk:
                values[name] = None
                continue
            model = m.ArchitectureElement._meta.get_field(name).related_model
            try:
                values[name] = related(actor, model).get(pk=pk)
            except (model.DoesNotExist, ValueError, ValidationError) as exc:
                raise ValidationError(
                    _("A canonical identity in the CSV is invalid or outside your scope.")
                ) from exc
    return values


def preview_csv(actor, unit, content):
    if len(content.encode()) > 2_000_000:
        raise ValidationError(_("The CSV exceeds the 2 MB limit."))
    require(actor, m.ArchitectureElement(unit=unit), "import")
    reader = csv.DictReader(io.StringIO(content.lstrip("\ufeff")), strict=True)
    if (
        not reader.fieldnames
        or len(reader.fieldnames) != len(set(reader.fieldnames))
        or set(reader.fieldnames) - set(CSV_FIELDS)
    ):
        raise ValidationError(_("Use the architecture CSV column names."))
    result, seen = [], set()
    try:
        csv_rows = list(reader)
    except csv.Error as exc:
        raise ValidationError(_("Use the architecture CSV column names.")) from exc
    for number, row in enumerate(csv_rows, 2):
        if number > 1001:
            raise ValidationError(_("Import at most 1000 records at a time."))
        errors = []
        try:
            if None in row:
                raise ValidationError(_("Use the architecture CSV column names."))
            record = m.ArchitectureElement(unit=unit, owner=actor, **csv_values(actor, row))
            record.full_clean()
            if record.code in seen:
                raise ValidationError(_("Repeated code in the CSV."))
        except ValidationError as exc:
            errors = exc.messages
        seen.add(row.get("code"))
        result.append({"line": number, "values": row, "errors": errors})
    return result


@transaction.atomic
def import_csv(actor, unit, content, expected_digest):
    lock()
    if digest(content) != expected_digest:
        raise ValidationError(_("The CSV changed after preview."))
    rows = preview_csv(actor, unit, content)
    if not rows or any(row["errors"] for row in rows):
        raise ValidationError(_("Resolve every preview error before importing."))
    records = [
        save_record(
            actor, m.ArchitectureElement(), {"unit": unit, "owner": actor, **csv_values(actor, row["values"])}
        )
        for row in rows
    ]
    return records
