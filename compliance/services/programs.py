from __future__ import annotations

import hashlib
import json
from collections import OrderedDict
from datetime import timedelta

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Q
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext, gettext_lazy

from compliance.lifecycle import program_write
from compliance.models import (
    BaselineDirectControl,
    BaselineRequirementSnapshot,
    BaselineRevision,
    BaselineState,
    ComplianceProgram,
    ControlCadence,
    ControlException,
    ControlResponsibility,
    ControlTest,
    ExceptionStatus,
    ExecutionMode,
    ProgramControl,
    ProgramStatus,
    RequirementClass,
    ResponsibilityKind,
    SCFControl,
)
from compliance.permissions import can_manage_program, can_review_program, same_or_overlapping_party
from core.holders import assignee_ref, resolved_user_id, role_grants, same_assignee, set_assignee, unassigned
from core.models import AuditEvent, CapabilityCode, RoleAssignment
from governance.models import (
    GuidingDocumentKind,
    GuidingDocumentRevision,
    GuidingDocumentRevisionState,
)
from work.project_services import lock_graph


def _merge_requirement(target: dict, *, classification: str, origin: dict, inherited=False) -> None:
    if classification == RequirementClass.MCR:
        target["classification"] = RequirementClass.MCR
    target["origins"].append(origin)
    target["inherited"] = target["inherited"] or inherited


@program_write("baseline")
@transaction.atomic
def add_normative_requirement(
    baseline: BaselineRevision,
    revision: GuidingDocumentRevision,
    *,
    classification: str,
    rationale: str = "",
) -> BaselineRequirementSnapshot:
    baseline = (
        BaselineRevision.objects.select_for_update(of=("self",)).select_related("program").get(pk=baseline.pk)
    )
    revision = (
        GuidingDocumentRevision.objects.select_related("document")
        .prefetch_related("controls")
        .get(pk=revision.pk)
    )
    if baseline.state != BaselineState.DRAFT:
        raise ValidationError(gettext("Only draft baselines accept requirements."))
    if revision.state != GuidingDocumentRevisionState.APPROVED:
        raise ValidationError(gettext("Select a approved normative review."))
    if revision.document.kind == GuidingDocumentKind.INSTITUTIONAL_PLAN:
        raise ValidationError(gettext("Organizational plans are not compliance requirements."))
    if revision.catalog_release_id != baseline.release_id:
        raise ValidationError(gettext("The standard shall use the same SCF version of the baseline."))
    if revision.document.unit_id not in {None, baseline.program.unit_id}:
        raise ValidationError(gettext("The regulation is out of the scope of the program."))
    controls = list(revision.controls.all())
    if not controls or any(item.release_id != baseline.release_id for item in controls):
        raise ValidationError(gettext("The normative does not have valid mapping for this baseline."))
    snapshot = BaselineRequirementSnapshot(
        baseline=baseline,
        source_revision=revision,
        source_type="NORMATIVE",
        classification=classification,
        rationale=rationale,
        title=revision.title,
        reference=revision.reference,
        description=revision.summary,
        url=revision.url,
        starts_on=revision.effective_from,
        ends_on=revision.effective_to,
        content_hash=revision.content_hash,
    )
    snapshot.full_clean(exclude=["controls"])
    snapshot.save()
    snapshot.controls.set(controls)
    rebuild_baseline_controls(baseline)
    return snapshot


@program_write("baseline")
@transaction.atomic
def rebuild_baseline_controls(baseline: BaselineRevision) -> list[ProgramControl]:
    baseline = (
        BaselineRevision.objects.select_for_update(of=("self",))
        .select_related("program", "parent_revision")
        .get(pk=baseline.pk)
    )
    if baseline.state != BaselineState.DRAFT:
        raise ValidationError(gettext("Only draft baselines can be recalculated."))
    if baseline.campaigns.exists():
        raise ValidationError(gettext("A base line with a campaign cannot be recalculated."))

    effective: OrderedDict[str, dict] = OrderedDict()

    def ensure(control: SCFControl) -> dict:
        return effective.setdefault(
            str(control.pk),
            {
                "control": control,
                "classification": RequirementClass.DSR,
                "origins": [],
                "inherited": False,
                "parent_item": None,
            },
        )

    if baseline.parent_revision_id:
        for parent_item in baseline.parent_revision.controls.select_related("control").all():
            entry = ensure(parent_item.control)
            entry["parent_item"] = parent_item
            for parent_origin in parent_item.origins:
                inherited_origin = dict(parent_origin)
                inherited_origin["inherited_from"] = str(baseline.parent_revision_id)
                _merge_requirement(
                    entry,
                    classification=parent_item.classification,
                    origin=inherited_origin,
                    inherited=True,
                )
            _merge_requirement(
                entry,
                classification=parent_item.classification,
                origin={
                    "type": "INHERITED",
                    "baseline": str(baseline.parent_revision_id),
                    "classification": parent_item.classification,
                },
                inherited=True,
            )

    for requirement in baseline.requirements.prefetch_related("controls"):
        for control in requirement.controls.all():
            if control.release_id != baseline.release_id:
                raise ValidationError(
                    gettext("The requirement {value0} points to another SCF version.").format(
                        value0=f"{requirement.reference}"
                    )
                )
            _merge_requirement(
                ensure(control),
                classification=requirement.classification,
                origin={
                    "type": requirement.source_type,
                    "requirement_id": str(requirement.pk),
                    "source_revision_id": str(requirement.source_revision_id or ""),
                    "reference": requirement.reference,
                    "source": requirement.title,
                    "classification": requirement.classification,
                    "rationale": requirement.rationale,
                    "content_hash": requirement.content_hash,
                },
            )

    for direct in baseline.direct_controls.select_related("control"):
        if direct.control.release_id != baseline.release_id:
            raise ValidationError(
                gettext("Control {value0} belongs to another SCF version.").format(
                    value0=f"{direct.control.code}"
                )
            )
        _merge_requirement(
            ensure(direct.control),
            classification=RequirementClass.DSR,
            origin={
                "type": "DIRECT",
                "direct_id": str(direct.pk),
                "classification": RequirementClass.DSR,
                "rationale": direct.rationale,
            },
        )

    existing = {
        str(item.control_id): item
        for item in baseline.controls.select_related(
            "baseline__program",
            "control",
            "owner",
            "owner_holder__role",
            "owner_holder__unit",
            "owner_holder__position",
            "default_reviewer",
            "default_reviewer__identity_metadata",
            "default_reviewer_holder__role",
            "default_reviewer_holder__unit",
            "default_reviewer_holder__position",
        )
    }
    retained: list[ProgramControl] = []
    for control_id, data in effective.items():
        item = existing.get(control_id)
        created = item is None
        if item is None:
            parent_item = data["parent_item"]
            item = ProgramControl(
                baseline=baseline,
                control=data["control"],
                execution_mode=(parent_item.execution_mode if parent_item else ExecutionMode.LOCAL),
                owner=(
                    parent_item.owner
                    if parent_item and parent_item.execution_mode == ExecutionMode.CENTRAL
                    else None
                ),
                owner_holder=(
                    parent_item.owner_holder
                    if parent_item and parent_item.execution_mode == ExecutionMode.CENTRAL
                    else None
                ),
                target_maturity=parent_item.target_maturity if parent_item else None,
                cadence=parent_item.cadence if parent_item else data["control"].cadence,
                next_due=parent_item.next_due if parent_item else None,
                local_title=parent_item.local_title if parent_item else "",
                implementation_guidance=parent_item.implementation_guidance if parent_item else "",
            )
        item.classification = data["classification"]
        item.origins = data["origins"]
        item.inherited = data["inherited"]
        item.full_clean(exclude=["services", "processes", "contracts"])
        item.save()
        if created and data["parent_item"] and item.execution_mode == ExecutionMode.CENTRAL:
            parent_responsibilities = data["parent_item"].responsibilities.all()
            item.responsibilities.all().delete()
            ControlResponsibility.objects.bulk_create(
                [
                    ControlResponsibility(
                        program_control=item,
                        user_id=assignment.user_id,
                        responsibility=assignment.responsibility,
                    )
                    for assignment in parent_responsibilities
                ],
                ignore_conflicts=True,
            )
        retained.append(item)
    stale = set(existing) - set(effective)
    if stale:
        ProgramControl.objects.filter(baseline=baseline, control_id__in=stale).delete()
    return retained


def baseline_default_changes(
    baseline: BaselineRevision,
    *,
    owner,
    target_maturity: int,
    execution_mode: str | None,
    cadence: str | None,
    only_unset: bool = False,
    domain_ids: list | None = None,
) -> list[tuple[ProgramControl, dict]]:
    """The controls of `baseline` (optionally narrowed by `domain_ids`) the defaults would change,
    each with the new value of every field that actually changes. When `only_unset`, a field only
    fills controls where it is still empty; the execution mode is never empty, so it is then kept,
    as it is when no mode is given. Inherited CENTRAL controls (unit baselines) keep their
    inherited execution mode.
    """
    items = baseline.controls.select_related("control", "owner").prefetch_related("responsibilities")
    if domain_ids:
        items = items.filter(control__domain_id__in=domain_ids)
    changes = []
    for item in items:
        new = {}
        if (not only_unset or unassigned(item, "owner")) and not same_assignee(item, "owner", owner):
            new["owner"] = owner
        if (not only_unset or item.target_maturity is None) and item.target_maturity != target_maturity:
            new["target_maturity"] = target_maturity
        if (
            execution_mode
            and not only_unset
            and not (item.inherited and item.execution_mode == ExecutionMode.CENTRAL)
            and item.execution_mode != execution_mode
        ):
            new["execution_mode"] = execution_mode
        if (
            cadence
            and (not only_unset or item.cadence == ControlCadence.UNSPECIFIED)
            and item.cadence != cadence
        ):
            new["cadence"] = cadence
        if new:
            changes.append((item, new))
    return changes


@program_write("baseline")
def apply_baseline_defaults(
    baseline: BaselineRevision,
    actor,
    *,
    owner,
    target_maturity: int,
    execution_mode: str | None,
    cadence: str | None,
    only_unset: bool = False,
    domain_ids: list | None = None,
) -> int:
    """Apply the `baseline_default_changes` and return how many controls changed. Each control is
    saved individually via `full_clean()` (like `rebuild_baseline_controls` above), instead of a
    raw bulk `.update()` that skips per-control validation. The Accountable RASCI assignment is
    only replaced on controls whose owner actually changes -- never across the whole baseline.
    """
    changes = baseline_default_changes(
        baseline,
        owner=owner,
        target_maturity=target_maturity,
        execution_mode=execution_mode,
        cadence=cadence,
        only_unset=only_unset,
        domain_ids=domain_ids,
    )
    for item, new in changes:
        for field, value in new.items():
            if field == "owner":
                set_assignee(item, "owner", value)
            else:
                setattr(item, field, value)
        item.full_clean(exclude=["services", "processes", "contracts"])
        item.save()

        if "owner" in new and item.owner_id:
            # save() above already get_or_create's the R role and fills A when
            # unset; here we drop a stale A left over from the previous owner.
            item.responsibilities.filter(responsibility=ResponsibilityKind.ACCOUNTABLE).exclude(
                user_id=item.owner_id
            ).delete()
            if not item.responsibilities.filter(responsibility=ResponsibilityKind.ACCOUNTABLE).exists():
                ControlResponsibility.objects.create(
                    program_control=item, user_id=item.owner_id, responsibility=ResponsibilityKind.ACCOUNTABLE
                )

    AuditEvent.append(
        action="COMPLIANCE_BASELINE_DEFAULTS_APPLIED",
        object_type="compliance.baselinerevision",
        object_id=str(baseline.pk),
        actor=actor,
        source="WEB",
        after={
            "updated_controls": len(changes),
            "owner": assignee_ref(owner),
            "target_maturity": target_maturity,
            "execution_mode": execution_mode or "",
            "cadence": cadence or "",
            "only_unset": only_unset,
            "domain_ids": [str(value) for value in domain_ids] if domain_ids else [],
        },
    )
    return len(changes)


def _validate_link_scope(item: ProgramControl) -> None:
    unit_id = item.baseline.program.unit_id
    if unit_id is None:
        return
    for relation, label in (
        (item.services, gettext("service")),
        (item.products, gettext("product")),
        (item.applications, gettext("application")),
        (item.configuration_items, gettext("configuration item")),
        (item.processes, gettext("process")),
        (item.contracts, gettext("contract")),
    ):
        if relation.exclude(unit_id=unit_id).exists():
            raise ValidationError(
                gettext("Control {value0} has {value1} out of the scope of the unit.").format(
                    value0=f"{item.control.code}", value1=f"{label}"
                )
            )


def _snapshot_hash(items: list[ProgramControl]) -> str:
    data = [
        {
            "control": item.control.code,
            "control_hash": item.control.content_hash,
            "classification": item.classification,
            "origins": item.origins,
            "inherited": item.inherited,
            "mode": item.execution_mode,
            "owner": str(item.owner_id or ""),
            **({"owner_holder": str(item.owner_holder_id)} if item.owner_holder_id else {}),
            **({"default_reviewer": str(item.default_reviewer_id)} if item.default_reviewer_id else {}),
            **(
                {"default_reviewer_holder": str(item.default_reviewer_holder_id)}
                if item.default_reviewer_holder_id
                else {}
            ),
            "rasci": sorted(
                f"{assignment.responsibility}:{assignment.user_id}"
                for assignment in item.responsibilities.all()
            ),
            "target": item.target_maturity,
            "cadence": item.cadence,
            "guidance": item.implementation_guidance,
            "services": sorted(str(value.pk) for value in item.services.all()),
            **{
                field: sorted(str(value.pk) for value in getattr(item, field).all())
                for field in ("products", "applications", "configuration_items")
                if getattr(item, field).exists()
            },
            "processes": sorted(str(value.pk) for value in item.processes.all()),
            "contracts": sorted(str(value.pk) for value in item.contracts.all()),
        }
        for item in items
    ]
    return hashlib.sha256(
        json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def _owner_holder_problem(item: ProgramControl, program: ComplianceProgram) -> str | None:
    holder = item.owner_holder
    if holder is None or not holder.role_id:
        return None
    unit_id = str(program.unit_id or "")
    if not (
        role_grants(holder, CapabilityCode.COMPLIANCE_PROGRAMS_MANAGE, "update", unit_id)
        or role_grants(holder, CapabilityCode.COMPLIANCE_PROGRAMS_MANAGE, "execute", unit_id)
    ):
        return gettext("The operational manager does not act within the scope of the program.")
    return None


def _default_reviewer_holder_problem(
    item: ProgramControl, program: ComplianceProgram, *, role_members_cache: dict | None = None
) -> str | None:
    holder = item.default_reviewer_holder
    if holder is None:
        return None
    if same_or_overlapping_party(
        item.owner_id,
        item.owner_holder,
        item.default_reviewer_id,
        holder,
        role_members_cache=role_members_cache,
    ):
        return gettext("The reviewer cannot run a campaign control.")
    if holder.position_id:
        if not item.default_reviewer_id:
            return gettext("The default assurance reviewer must be active.")
        return None
    if holder.role_id and not role_grants(
        holder, CapabilityCode.COMPLIANCE_PROGRAMS_REVIEW, "review", str(program.unit_id or "")
    ):
        return gettext(
            "The reviewer shall have the role of Conformity Manager within the scope of the program."
        )
    return None


def baseline_readiness(baseline: BaselineRevision, *, include_planning: bool = True) -> list[dict]:
    baseline = BaselineRevision.objects.select_related("program", "parent_revision").get(pk=baseline.pk)
    items = list(
        baseline.controls.select_related(
            "control",
            "owner",
            "owner_holder__role",
            "owner_holder__unit",
            "owner_holder__position",
            "default_reviewer",
            "default_reviewer__identity_metadata",
            "default_reviewer_holder__role",
            "default_reviewer_holder__unit",
            "default_reviewer_holder__position",
        ).prefetch_related(
            "responsibilities__user",
            "services",
            "processes",
            "contracts",
        )
    )
    assignee_ids = {assignment.user_id for item in items for assignment in item.responsibilities.all()}
    assignment_scope = Q(unit__isnull=True)
    if baseline.program.unit_id:
        assignment_scope |= Q(unit_id=baseline.program.unit_id)
    scoped_assignee_ids = set(
        RoleAssignment.objects.filter(assignment_scope, user_id__in=assignee_ids, role__active=True)
        .values_list("user_id", flat=True)
        .distinct()
    )
    normative_ids = list(
        baseline.requirements.filter(source_type="NORMATIVE").values_list("source_revision_id", flat=True)
    )
    approved_normatives = GuidingDocumentRevision.objects.filter(
        pk__in=[value for value in normative_ids if value],
        state=GuidingDocumentRevisionState.APPROVED,
    ).count()
    invalid_sources = len(normative_ids) - approved_normatives
    invalid_sources += (
        baseline.requirements.filter(
            source_revision__document__kind__in=[
                GuidingDocumentKind.LAW,
                GuidingDocumentKind.REGULATION,
                GuidingDocumentKind.CONTRACTUAL,
            ],
        )
        .exclude(classification=RequirementClass.MCR)
        .count()
    )
    role_members_cache: dict = {}
    owner_issues = sum(
        unassigned(item, "owner")
        or (item.owner_id and not item.owner.is_active)
        or bool(_owner_holder_problem(item, baseline.program))
        or bool(
            item.default_reviewer_id
            and (
                not item.default_reviewer.is_active
                or bool(
                    item.default_reviewer._state.fields_cache.get("identity_metadata")
                    and item.default_reviewer._state.fields_cache["identity_metadata"].technical_account
                )
                or same_or_overlapping_party(
                    item.owner_id,
                    item.owner_holder,
                    item.default_reviewer_id,
                    item.default_reviewer_holder,
                    role_members_cache=role_members_cache,
                )
                or not can_review_program(item.default_reviewer, baseline.program)
            )
        )
        or bool(
            _default_reviewer_holder_problem(item, baseline.program, role_members_cache=role_members_cache)
        )
        for item in items
    )
    rasci_issues = 0
    for item in items:
        responsibilities = list(item.responsibilities.all())
        responsible_ids = {
            assignment.user_id
            for assignment in responsibilities
            if assignment.responsibility == ResponsibilityKind.RESPONSIBLE
        }
        accountable_count = sum(
            assignment.responsibility == ResponsibilityKind.ACCOUNTABLE for assignment in responsibilities
        )
        # A position or role owner holds R by being the owner: the people behind it change.
        invalid_rasci = (
            not item.owner_holder_id and item.owner_id not in responsible_ids
        ) or accountable_count != 1
        for assignment in responsibilities:
            if (
                assignment.responsibility not in ResponsibilityKind.values
                or not assignment.user.is_active
                or assignment.user_id not in scoped_assignee_ids
            ):
                invalid_rasci = True
        rasci_issues += int(invalid_rasci)
    maturity_issues = sum(item.target_maturity is None for item in items)
    cadence_issues = sum(item.cadence == ControlCadence.UNSPECIFIED for item in items)
    link_scope_issues = 0
    if baseline.program.unit_id:
        for item in items:
            linked_resources = (
                *item.services.all(),
                *item.products.all(),
                *item.applications.all(),
                *item.configuration_items.all(),
                *item.processes.all(),
                *item.contracts.all(),
            )
            link_scope_issues += int(
                any(resource.unit_id != baseline.program.unit_id for resource in linked_resources)
            )
    pending_exceptions = (
        baseline.controls.filter(exceptions__status=ExceptionStatus.REQUESTED).distinct().count()
    )
    parent_issue = int(
        bool(baseline.parent_revision_id) and baseline.parent_revision.state != BaselineState.ACTIVE
    )
    definitions = [
        (
            "sources",
            gettext("Approved normative sources"),
            invalid_sources,
            gettext("Review revoked or unavailable sources."),
        ),
        (
            "controls",
            gettext("At least one control"),
            int(not items),
            gettext("Add a requirement or DSR control."),
        ),
        (
            "parent_revision",
            gettext("Active organizational review"),
            parent_issue,
            gettext("Adopt an active organizational review."),
        ),
        (
            "exceptions",
            gettext("Decided exceptions"),
            pending_exceptions,
            gettext("Decide pending exception requests."),
        ),
        (
            "owners",
            gettext("Responsible parties"),
            owner_issues,
            gettext("Set an active guardian at each control."),
        ),
        (
            "rasci",
            gettext("Valid RASCI matrix"),
            rasci_issues,
            gettext("Each control requires its person responsible as R and exactly one A."),
        ),
        (
            "scope",
            gettext("Links in the scope"),
            link_scope_issues,
            gettext("Review related services, processes and contracts."),
        ),
        (
            "maturity",
            gettext("Target maturity defined"),
            maturity_issues,
            gettext("Define the target maturity of each control."),
        ),
        ("cadence", gettext("Determined cadence"), cadence_issues, gettext("Solve the undefined cadences.")),
    ]
    if include_planning:
        from governance.services.pdca import require_baseline

        try:
            require_baseline(baseline)
            planning_issue = 0
        except ValidationError:
            planning_issue = 1
        definitions.append(
            (
                "planning",
                gettext("Approved planning or early authorization"),
                planning_issue,
                gettext(
                    "Link the baseline to a commitment and approve the plan or register urgent authorization."
                ),
            )
        )
    return [
        {
            "key": key,
            "label": label,
            "ready": issue_count == 0,
            "issue_count": issue_count,
            "guidance": guidance,
        }
        for key, label, issue_count, guidance in definitions
    ]


def schedulable_controls(baseline: BaselineRevision):
    """Recurring controls the program itself assesses (a unit program doesn't run CENTRAL ones)."""
    items = baseline.controls.exclude(cadence=ControlCadence.ON_DEMAND)
    if baseline.program.unit_id:
        items = items.exclude(execution_mode=ExecutionMode.CENTRAL)
    return items


@program_write("baseline")
@transaction.atomic
def schedule_baseline_controls(
    baseline: BaselineRevision,
    actor,
    *,
    first_due,
    spread_days: int = 0,
    domain_ids=(),
    only_unscheduled: bool = True,
) -> int:
    """Set the next due date of the baseline's recurring controls, spread over ``spread_days``.

    Controls are ordered by domain and code, so a domain's controls fall due together.
    """
    baseline = (
        BaselineRevision.objects.select_for_update(of=("self",)).select_related("program").get(pk=baseline.pk)
    )
    if not can_manage_program(actor, baseline.program, action="update"):
        raise ValidationError(gettext("The user cannot schedule assessments in this scope."))
    if baseline.state != BaselineState.ACTIVE:
        raise ValidationError(gettext("Schedule assessments on the active baseline."))
    if spread_days < 0:
        raise ValidationError(gettext("The spread cannot be negative."))
    items = schedulable_controls(baseline)
    if domain_ids:
        items = items.filter(control__domain_id__in=domain_ids)
    if only_unscheduled:
        items = items.filter(next_due__isnull=True)
    items = list(items.select_related("control__domain").order_by("control__domain__code", "control__code"))
    for index, item in enumerate(items):
        item.next_due = first_due + timedelta(days=index * spread_days // len(items))
        item.save(update_fields=["next_due", "updated_at"])
    if items:
        AuditEvent.append(
            action="COMPLIANCE_BASELINE_SCHEDULED",
            object_type=baseline._meta.label_lower,
            object_id=str(baseline.pk),
            actor=actor,
            metadata={"count": len(items), "first_due": first_due.isoformat(), "spread_days": spread_days},
        )
    return len(items)


@program_write("baseline")
@transaction.atomic
def activate_baseline(baseline: BaselineRevision, actor) -> BaselineRevision:
    lock_graph()
    baseline = (
        BaselineRevision.objects.select_for_update(of=("self",))
        .select_related("program", "parent_revision")
        .get(pk=baseline.pk)
    )
    if not can_manage_program(actor, baseline.program, action="execute"):
        raise ValidationError(gettext("The user cannot activate baselines in this scope."))
    if baseline.program.status == ProgramStatus.ARCHIVED:
        raise ValidationError(gettext("Filed programs cannot activate revisions."))
    normative_revision_ids = list(
        baseline.requirements.select_for_update()
        .filter(source_type="NORMATIVE")
        .values_list("source_revision_id", flat=True)
    )
    normative_states = list(
        GuidingDocumentRevision.objects.select_for_update(of=("self",))
        .filter(pk__in=[pk for pk in normative_revision_ids if pk is not None])
        .values_list("state", flat=True)
    )
    if (
        any(pk is None for pk in normative_revision_ids)
        or len(normative_states) != len(normative_revision_ids)
        or any(state != GuidingDocumentRevisionState.APPROVED for state in normative_states)
    ):
        raise ValidationError(
            gettext("Review the regulatory requirements: all sources must remain approved.")
        )
    items = rebuild_baseline_controls(baseline)
    for requirement in baseline.requirements.select_related("source_revision__document"):
        requirement.clean()
    if not items:
        raise ValidationError(gettext("Select at least one source, obligation or control."))
    if baseline.parent_revision_id and baseline.parent_revision.state != BaselineState.ACTIVE:
        raise ValidationError(gettext("The adopted organizational review needs to be active."))
    if baseline.controls.filter(exceptions__status=ExceptionStatus.REQUESTED).exists():
        raise ValidationError(gettext("Decide all exception requests before activating the baseline."))
    role_members_cache: dict = {}
    for item in items:
        if unassigned(item, "owner"):
            raise ValidationError(
                gettext("Define the controller {value0}.").format(value0=f"{item.control.code}")
            )
        if item.owner_id and not item.owner.is_active:
            raise ValidationError(
                gettext("The controller {value0} is inactive.").format(value0=f"{item.control.code}")
            )
        if problem := _owner_holder_problem(item, baseline.program):
            raise ValidationError(f"{item.control.code}: {problem}")
        if item.default_reviewer_id:
            if not item.default_reviewer.is_active:
                raise ValidationError(
                    f"{item.control.code}: {gettext('The default assurance reviewer must be active.')}"
                )
            if same_or_overlapping_party(
                item.owner_id,
                item.owner_holder,
                item.default_reviewer_id,
                item.default_reviewer_holder,
                role_members_cache=role_members_cache,
            ):
                raise ValidationError(
                    f"{item.control.code}: {gettext('The reviewer cannot run a campaign control.')}"
                )
            if not can_review_program(item.default_reviewer, baseline.program):
                raise ValidationError(
                    f"{item.control.code}: {gettext('The reviewer shall have the role of Conformity Manager within the scope of the program.')}"
                )
        if problem := _default_reviewer_holder_problem(
            item, baseline.program, role_members_cache=role_members_cache
        ):
            raise ValidationError(f"{item.control.code}: {problem}")
        responsibilities = list(item.responsibilities.all())
        responsible_ids = {
            assignment.user_id
            for assignment in responsibilities
            if assignment.responsibility == ResponsibilityKind.RESPONSIBLE
        }
        accountable = [
            assignment
            for assignment in responsibilities
            if assignment.responsibility == ResponsibilityKind.ACCOUNTABLE
        ]
        if not item.owner_holder_id and item.owner_id not in responsible_ids:
            raise ValidationError(
                gettext("The operational controller {value0} must have R role.").format(
                    value0=f"{item.control.code}"
                )
            )
        if len(accountable) != 1:
            raise ValidationError(
                gettext("Define exactly an A-role for control {value0}.").format(
                    value0=f"{item.control.code}"
                )
            )
        for assignment in responsibilities:
            try:
                assignment.full_clean()
            except ValidationError as exc:
                raise ValidationError(
                    gettext("Invalid RASCI matrix in control {value0}: {value1}").format(
                        value0=f"{item.control.code}", value1=f"{' '.join(exc.messages)}"
                    )
                ) from exc
        if item.target_maturity is None:
            raise ValidationError(
                gettext("Define the target maturity of control {value0}.").format(
                    value0=f"{item.control.code}"
                )
            )
        if item.cadence == ControlCadence.UNSPECIFIED:
            raise ValidationError(
                gettext("Solve the cadence of control {value0}.").format(value0=f"{item.control.code}")
            )
        _validate_link_scope(item)
        # next_due stays unset: schedule_baseline_controls() spreads the first assessments,
        # so activation doesn't make every control due on the same day.
    from governance.services.pdca import require_baseline

    require_baseline(baseline)
    now = timezone.now()
    superseded = list(
        BaselineRevision.objects.filter(program=baseline.program, state=BaselineState.ACTIVE).exclude(
            pk=baseline.pk
        )
    )
    BaselineRevision.objects.filter(pk__in=[item.pk for item in superseded]).update(
        state=BaselineState.SUPERSEDED, updated_at=now
    )
    _return_open_procedure_reviews([item.pk for item in superseded], actor)
    for item in superseded:
        AuditEvent.append(
            action="BASELINE_SUPERSEDED",
            object_type="compliance.baselinerevision",
            object_id=str(item.pk),
            actor=actor,
            source="SYSTEM",
            before={"state": BaselineState.ACTIVE},
            after={"state": BaselineState.SUPERSEDED},
        )
    baseline.state = BaselineState.ACTIVE
    baseline.activated_by = actor
    baseline.activated_at = now
    items = list(
        ProgramControl.objects.filter(pk__in=[item.pk for item in items])
        .select_related("control")
        .prefetch_related("services", "processes", "contracts", "responsibilities")
    )
    baseline.snapshot_hash = _snapshot_hash(items)
    baseline.save(update_fields=["state", "activated_by", "activated_at", "snapshot_hash", "updated_at"])
    program = baseline.program
    program.current_baseline = baseline
    program.status = ProgramStatus.ACTIVE
    program.save(update_fields=["current_baseline", "status", "updated_at"])
    from governance.services.risks import reconcile_baseline_risk_controls

    reconcile_baseline_risk_controls(baseline, actor)
    from compliance.services.workflow import suspend_excepted_assessments

    for exception in ControlException.objects.filter(
        program_control__baseline=baseline,
        program_control__classification=RequirementClass.DSR,
        status=ExceptionStatus.APPROVED,
        valid_until__gte=timezone.localdate(),
    ).select_related("program_control__baseline", "program_control__control"):
        suspend_excepted_assessments(exception, actor)
    AuditEvent.append(
        action="BASELINE_ACTIVATED",
        object_type="compliance.baselinerevision",
        object_id=str(baseline.pk),
        actor=actor,
        before={"state": BaselineState.DRAFT},
        after={"state": BaselineState.ACTIVE, "snapshot_hash": baseline.snapshot_hash},
    )
    from core.review import notify

    recipients = {}
    for item in items:
        for assignment in item.responsibilities.select_related("user"):
            recipients.setdefault(assignment.user, []).append(item.control.code)
    for user, codes in recipients.items():
        notify(
            user,
            key=f"baseline-planned:{baseline.pk}:{user.pk}",
            title=gettext_lazy("Planned IT controls"),
            message=f"{program.name}: {', '.join(sorted(set(codes)))}",
            link=reverse("compliance:baseline-detail", kwargs={"pk": baseline.pk}),
        )
    return baseline


@transaction.atomic
def archive_program(
    program: ComplianceProgram,
    actor,
    *,
    reason: str,
) -> ComplianceProgram:
    from work.project_services import lock_graph

    # Graph before rows and audit, as the daily workflow jobs take them.
    lock_graph()
    program = ComplianceProgram.objects.select_for_update(of=("self",)).get(pk=program.pk)
    if not can_manage_program(actor, program, action="delete"):
        raise ValidationError(gettext("The user cannot archive this program."))
    if program.status == ProgramStatus.ARCHIVED:
        raise ValidationError(gettext("The program's already on file."))
    reason = reason.strip()
    if not reason:
        raise ValidationError(gettext("Provide a reason for archiving the program."))
    program.status = ProgramStatus.ARCHIVED
    program.archived_by = actor
    program.archived_at = timezone.now()
    program.archive_reason = reason
    program.save(
        update_fields=[
            "status",
            "archived_by",
            "archived_at",
            "archive_reason",
            "updated_at",
        ]
    )
    AuditEvent.append(
        action="COMPLIANCE_PROGRAM_ARCHIVED",
        object_type="compliance.complianceprogram",
        object_id=str(program.pk),
        actor=actor,
        after={"status": ProgramStatus.ARCHIVED, "reason": reason},
    )
    from compliance.lifecycle import reconcile_archived_programs

    reconcile_archived_programs(program, actor=actor)
    return program


def _return_open_procedure_reviews(baseline_ids, actor) -> None:
    """A superseded baseline is immutable: hand its in-review procedures back and close the review tasks."""
    from compliance.review_models import ControlTestRevision
    from governance.services.grc_work import finish_task

    for revision in ControlTestRevision.objects.select_for_update().filter(
        test__program_control__baseline_id__in=baseline_ids, state="REVIEW"
    ):
        revision.state = "RETURNED"
        revision.notes = gettext("The baseline was superseded before the review.")
        revision.save(update_fields=["state", "notes", "updated_at"])
        finish_task(revision, cancelled=True, actor=actor)


@program_write("baseline")
@transaction.atomic
def discard_baseline(baseline: BaselineRevision, actor) -> BaselineRevision:
    """Retire a draft that will never be activated (e.g. its adopted organizational revision was
    replaced), so the program can start a new one. The draft stays in history as replaced."""
    baseline = (
        BaselineRevision.objects.select_for_update(of=("self",)).select_related("program").get(pk=baseline.pk)
    )
    if not can_manage_program(actor, baseline.program, action="delete"):
        raise ValidationError(gettext("The user cannot discard baselines in this scope."))
    if baseline.state != BaselineState.DRAFT:
        raise ValidationError(gettext("Only a draft baseline can be discarded."))
    if baseline.controls.filter(exceptions__status=ExceptionStatus.REQUESTED).exists():
        raise ValidationError(gettext("Decide all exception requests before discarding the baseline."))
    baseline.state = BaselineState.SUPERSEDED
    baseline.save(update_fields=["state", "updated_at"])
    _return_open_procedure_reviews([baseline.pk], actor)
    AuditEvent.append(
        action="COMPLIANCE_BASELINE_DISCARDED",
        object_type="compliance.baselinerevision",
        object_id=str(baseline.pk),
        actor=actor,
        after={"state": BaselineState.SUPERSEDED, "activated": False},
    )
    return baseline


def _mapped_control(release, code: str):
    return release.controls.filter(code=code).first()


def prior_active_exceptions_for_draft(baseline: BaselineRevision) -> list[dict]:
    """Identify active DSR exceptions on the current baseline that need explicit renewal on a draft."""
    if baseline.state != BaselineState.DRAFT:
        return []
    current = baseline.program.current_baseline
    if current is None or current.pk == baseline.pk:
        return []
    from compliance.services.scf_equivalence import resolve_target_control

    today = timezone.localdate()
    draft_controls = {
        item.control_id: item
        for item in baseline.controls.select_related("control").filter(classification=RequirementClass.DSR)
    }
    if not draft_controls:
        return []
    existing_on_draft = set(
        ControlException.objects.filter(
            program_control__baseline=baseline,
            status__in=[ExceptionStatus.REQUESTED, ExceptionStatus.APPROVED],
        ).values_list("program_control_id", flat=True)
    )
    active_prior = (
        ControlException.objects.filter(
            program_control__baseline=current,
            program_control__classification=RequirementClass.DSR,
            status=ExceptionStatus.APPROVED,
            valid_until__gte=today,
        )
        .select_related("program_control__control")
        .order_by("valid_until", "program_control__control__code")
    )
    reminders: list[dict] = []
    for exc in active_prior:
        old_ctrl = exc.program_control.control
        target_ctrl, eq = resolve_target_control(old_ctrl, baseline.release)
        if target_ctrl is None:
            continue
        target_pc = draft_controls.get(target_ctrl.pk)
        if target_pc is None or target_pc.pk in existing_on_draft:
            continue
        reminders.append(
            {
                "exception": exc,
                "program_control": target_pc,
                "old_code": old_ctrl.code,
                "new_code": target_ctrl.code,
                "renamed": old_ctrl.code != target_ctrl.code,
                "content_equal": bool(
                    old_ctrl.release_id == target_ctrl.release_id
                    or (eq is not None and eq.content_equal)
                    or (old_ctrl.body_hash and old_ctrl.body_hash == target_ctrl.body_hash)
                ),
            }
        )
    return reminders


@program_write("program")
@transaction.atomic
def create_next_baseline(
    program: ComplianceProgram,
    release,
    actor,
    *,
    parent_revision: BaselineRevision | None = None,
    notes: str = "",
    semver: str | None = None,
) -> tuple[BaselineRevision, list[str]]:
    from work.project_services import lock_graph

    # Graph before rows and audit, as the daily workflow jobs take them.
    lock_graph()
    program = ComplianceProgram.objects.select_for_update(of=("self",)).get(pk=program.pk)
    if not can_manage_program(actor, program, action="create"):
        raise ValidationError(gettext("The user cannot create revisions in this scope."))
    if program.status == ProgramStatus.ARCHIVED:
        raise ValidationError(gettext("Filed programs do not receive new revisions."))
    if program.baselines.filter(state=BaselineState.DRAFT).exists():
        raise ValidationError(gettext("The program already has a revision in draft."))
    if program.parent_id:
        if parent_revision is None:
            raise ValidationError(gettext("Select the organizational review to adopt."))
        if parent_revision.program_id != program.parent_id or parent_revision.release_id != release.pk:
            raise ValidationError(gettext("The selected organizational review is not compatible."))
        if parent_revision.pk != program.parent.current_baseline_id:
            raise ValidationError(gettext("The adopted organizational review needs to be active."))
    elif parent_revision is not None:
        raise ValidationError(gettext("Organizational program does not adopt a parent review."))
    source = program.current_baseline
    baseline = BaselineRevision.objects.create(
        program=program,
        semver=semver or "",
        release=release,
        parent_revision=parent_revision,
        revision=(program.baselines.order_by("-revision").values_list("revision", flat=True).first() or 0)
        + 1,
        notes=notes,
        created_by=actor,
    )
    from compliance.services.scf_equivalence import resolve_target_control

    warnings: list[str] = []
    if source:
        seen_direct_ids: set = set()
        for old in source.direct_controls.select_related("control"):
            mapped, eq = resolve_target_control(old.control, release)
            if mapped:
                if mapped.pk in seen_direct_ids:
                    continue
                seen_direct_ids.add(mapped.pk)
                BaselineDirectControl.objects.create(
                    baseline=baseline, control=mapped, rationale=old.rationale
                )
                if mapped.code != old.control.code:
                    warnings.append(
                        gettext(
                            "Control {old} was automatically mapped to {new} (identical content)."
                        ).format(old=old.control.code, new=mapped.code)
                    )
                if mapped.deprecated and not old.control.deprecated:
                    warnings.append(
                        gettext(
                            "Control {value0} is deprecated in SCF {value1} and should be reviewed."
                        ).format(value0=f"{mapped.code}", value1=f"{release.version}")
                    )
            else:
                warnings.append(gettext("Control withdrawn: {value0}").format(value0=f"{old.control.code}"))
        for old in source.requirements.select_related(
            "source_revision__document__current_revision"
        ).prefetch_related("controls"):
            source_revision = old.source_revision
            if source_revision:
                if (
                    source_revision.state != GuidingDocumentRevisionState.APPROVED
                    or source_revision.catalog_release_id != release.pk
                ):
                    current_doc_rev = source_revision.document.current_revision
                    if (
                        current_doc_rev is not None
                        and current_doc_rev.state == GuidingDocumentRevisionState.APPROVED
                        and current_doc_rev.catalog_release_id == release.pk
                    ):
                        copied = BaselineRequirementSnapshot.objects.create(
                            baseline=baseline,
                            source_revision=current_doc_rev,
                            source_type=old.source_type,
                            classification=old.classification,
                            rationale=old.rationale,
                            title=current_doc_rev.title,
                            reference=current_doc_rev.reference,
                            description=current_doc_rev.summary,
                            url=current_doc_rev.url,
                            starts_on=current_doc_rev.effective_from,
                            ends_on=current_doc_rev.effective_to,
                            content_hash=current_doc_rev.content_hash,
                        )
                        copied.controls.set(current_doc_rev.controls.all())
                        continue
                    if (
                        current_doc_rev is not None
                        and current_doc_rev.state == GuidingDocumentRevisionState.APPROVED
                    ):
                        warnings.append(
                            gettext("Normative {value0} requires further mapping for SCF {value1}.").format(
                                value0=f"{old.reference}", value1=f"{release.version}"
                            )
                        )
                        continue
                    warnings.append(
                        gettext("Standard {value0} is no longer approved and should be reassessed.").format(
                            value0=f"{old.reference}"
                        )
                    )
                    continue
            copied = BaselineRequirementSnapshot.objects.create(
                baseline=baseline,
                source_revision=source_revision,
                source_type=old.source_type,
                classification=old.classification,
                rationale=old.rationale,
                title=old.title,
                reference=old.reference,
                description=old.description,
                url=old.url,
                starts_on=old.starts_on,
                ends_on=old.ends_on,
                content_hash=old.content_hash,
            )
            mapped = []
            for control in old.controls.all():
                target, _ = resolve_target_control(control, release)
                if target:
                    mapped.append(target)
                else:
                    warnings.append(
                        gettext("Control {value0} removed from requirement {value1}.").format(
                            value0=f"{control.code}", value1=f"{old.reference}"
                        )
                    )
            copied.controls.set(mapped)
    rebuild_baseline_controls(baseline)
    if source:
        old_config: dict[str, ProgramControl] = {}
        for old_item in source.controls.select_related("control", "owner", "default_reviewer"):
            target_ctrl, _ = resolve_target_control(old_item.control, release)
            target_code = target_ctrl.code if target_ctrl is not None else old_item.control.code
            old_config.setdefault(target_code, old_item)
        for item in baseline.controls.select_related("control"):
            old = old_config.get(item.control.code)
            if not old:
                continue
            item.execution_mode = old.execution_mode
            item.owner, item.owner_holder = old.owner, old.owner_holder
            item.default_reviewer, item.default_reviewer_holder = (
                old.default_reviewer,
                old.default_reviewer_holder,
            )
            item.target_maturity = old.target_maturity
            item.cadence = old.cadence
            item.next_due = old.next_due
            item.local_title = old.local_title
            item.implementation_guidance = old.implementation_guidance
            try:
                item.full_clean(exclude=["services", "processes", "contracts"])
            except ValidationError as exc:
                errors = getattr(exc, "error_dict", {})
                if not set(errors).issubset({"owner", "default_reviewer"}):
                    raise
                if "owner" in errors:
                    item.owner = item.owner_holder = None
                    warnings.append(
                        gettext(
                            "Responsible for {value0} was not copied; select an active person in the scope."
                        ).format(value0=f"{item.control.code}")
                    )
                if "default_reviewer" in errors:
                    item.default_reviewer = item.default_reviewer_holder = None
                    warnings.append(
                        gettext(
                            "Default assurance reviewer for {value0} was not copied; select an active reviewer in the scope."
                        ).format(value0=f"{item.control.code}")
                    )
                item.full_clean(exclude=["services", "processes", "contracts"])
            item.save()
            item.services.set(old.services.all())
            for field in ("products", "applications", "configuration_items"):
                getattr(item, field).set(getattr(old, field).all())
            item.processes.set(old.processes.all())
            item.contracts.set(old.contracts.all())
            item.responsibilities.all().delete()
            copied_responsibilities = []
            skipped_responsibilities = []
            for assignment in old.responsibilities.select_related("user"):
                copied = ControlResponsibility(
                    program_control=item,
                    user=assignment.user,
                    responsibility=assignment.responsibility,
                )
                try:
                    copied.full_clean()
                except ValidationError:
                    skipped_responsibilities.append(assignment.get_responsibility_display())
                else:
                    copied_responsibilities.append(copied)
            ControlResponsibility.objects.bulk_create(copied_responsibilities)
            if skipped_responsibilities:
                warnings.append(
                    gettext("Invalid liabilities of {value0} were not copied: {value1}.").format(
                        value0=f"{item.control.code}", value1=f"{', '.join(skipped_responsibilities)}"
                    )
                )
    test_source = source or parent_revision
    if test_source:
        source_tests: dict[str, list[ControlTest]] = {}
        for old_item in test_source.controls.select_related("control").prefetch_related("tests"):
            target_ctrl, _ = resolve_target_control(old_item.control, release)
            target_code = target_ctrl.code if target_ctrl is not None else old_item.control.code
            source_tests.setdefault(target_code, []).extend(
                old_item.tests.select_related(
                    "default_executor",
                    "default_executor_holder__role",
                    "default_executor_holder__unit",
                    "default_executor_holder__position",
                )
            )
        from compliance.permissions import can_execute_program
        from compliance.services.procedures import reuse_procedure

        needs_review = 0
        for item in baseline.controls.select_related("control", "baseline__program"):
            program_unit = str(item.baseline.program.unit_id or "")
            for source_test in source_tests.get(item.control.code, []):
                executor = source_test.default_executor
                executor_holder = source_test.default_executor_holder
                if executor_holder is not None:
                    if executor_holder.role_id:
                        executor = None
                        if not role_grants(
                            executor_holder,
                            CapabilityCode.COMPLIANCE_PROGRAMS_MANAGE,
                            "execute",
                            program_unit,
                        ):
                            executor_holder = None
                    elif executor_holder.position_id:
                        resolved = resolved_user_id(executor_holder)
                        if resolved != getattr(executor, "pk", None):
                            executor = (
                                get_user_model().objects.filter(pk=resolved).first() if resolved else None
                            )
                        if executor is None:
                            executor_holder = None
                if executor is not None and (
                    not executor.is_active
                    or executor.is_superuser
                    or not can_execute_program(executor, item.baseline.program)
                ):
                    executor = None
                    if executor_holder is not None and executor_holder.position_id:
                        executor_holder = None
                test = ControlTest.objects.create(
                    program_control=item,
                    default_executor=executor,
                    default_executor_holder=executor_holder,
                    **{
                        field: getattr(source_test, field)
                        for field in (
                            "name",
                            "objective",
                            "procedure",
                            "expected_result",
                            "active",
                            "sort_order",
                        )
                    },
                )
                if not reuse_procedure(test, source_test, actor):
                    if source_test.approved_revision_id or source_test.copy_requires_review:
                        test.copy_requires_review = True
                        test.save(update_fields=["copy_requires_review"])
                    needs_review += 1
        if needs_review:
            warnings.append(
                gettext("Procedures requiring independent review: {count}.").format(count=needs_review)
            )
    prior_excs = prior_active_exceptions_for_draft(baseline)
    if prior_excs:
        warnings.append(
            gettext(
                "Active exceptions from the previous revision require explicit renewal on this draft: {codes}."
            ).format(codes=", ".join(item["new_code"] for item in prior_excs))
        )
    return baseline, warnings


def baseline_diff(baseline: BaselineRevision) -> dict:
    current = baseline.program.current_baseline
    new = {
        item.control.code: (item.control.content_hash, item.control.requirement_hash)
        for item in baseline.controls.select_related("control")
    }
    old = (
        {
            item.control.code: (item.control.content_hash, item.control.requirement_hash)
            for item in current.controls.select_related("control")
        }
        if current and current.pk != baseline.pk
        else {}
    )

    def requirements_by_source(revision: BaselineRevision | None) -> dict[str, tuple[str, tuple]]:
        if revision is None:
            return {}
        requirements = revision.requirements.select_related("source_revision__document").prefetch_related(
            "controls"
        )
        indexed = {}
        for requirement in requirements:
            source_key = (
                f"NORMATIVE:{requirement.source_revision.document_id}"
                if requirement.source_revision_id
                else f"{requirement.source_type}:{requirement.reference}:{requirement.title}"
            )
            indexed[source_key] = (
                requirement.reference,
                (
                    str(requirement.source_revision_id or ""),
                    requirement.content_hash,
                    requirement.classification,
                    requirement.rationale,
                    requirement.title,
                    requirement.description,
                    requirement.url,
                    requirement.starts_on,
                    requirement.ends_on,
                    tuple(sorted(requirement.controls.values_list("code", flat=True))),
                ),
            )
        return indexed

    new_sources = requirements_by_source(baseline)
    old_sources = requirements_by_source(current if current and current.pk != baseline.pk else None)
    shared_sources = set(new_sources) & set(old_sources)
    shared_controls = set(old) & set(new)
    return {
        "included": sorted(set(new) - set(old)),
        "removed": sorted(set(old) - set(new)),
        "changed": sorted(
            code for code in shared_controls if old[code][0] != new[code][0] or old[code][1] != new[code][1]
        ),
        "changed_requirements": sorted(code for code in shared_controls if old[code][1] != new[code][1]),
        "changed_metadata": sorted(
            code for code in shared_controls if old[code][1] == new[code][1] and old[code][0] != new[code][0]
        ),
        "sources_included": sorted(new_sources[key][0] for key in set(new_sources) - set(old_sources)),
        "sources_removed": sorted(old_sources[key][0] for key in set(old_sources) - set(new_sources)),
        "sources_changed": sorted(
            new_sources[key][0] for key in shared_sources if new_sources[key][1] != old_sources[key][1]
        ),
    }
