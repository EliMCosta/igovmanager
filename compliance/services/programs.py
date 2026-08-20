from __future__ import annotations

import hashlib
import json
from collections import OrderedDict

from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone

from compliance.models import (
    BaselineDirectControl,
    BaselineRevision,
    BaselineSource,
    BaselineState,
    ComplianceProgram,
    ControlCadence,
    ControlTest,
    ExceptionStatus,
    ExecutionMode,
    LocalObligation,
    ProgramControl,
    ProgramStatus,
    RequirementClass,
    SCFControl,
)
from compliance.permissions import can_manage_program
from core.models import AuditEvent


def _merge_requirement(target: dict, *, classification: str, origin: dict, inherited=False) -> None:
    if classification == RequirementClass.MCR:
        target["classification"] = RequirementClass.MCR
    target["origins"].append(origin)
    target["inherited"] = target["inherited"] or inherited


@transaction.atomic
def rebuild_baseline_controls(baseline: BaselineRevision) -> list[ProgramControl]:
    baseline = (
        BaselineRevision.objects.select_for_update()
        .select_related("program", "parent_revision")
        .get(pk=baseline.pk)
    )
    if baseline.state != BaselineState.DRAFT:
        raise ValidationError("Somente baselines em rascunho podem ser recalculados.")
    if baseline.campaigns.exists():
        raise ValidationError("Um baseline com campanha não pode ser recalculado.")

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

    sources = baseline.selected_sources.select_related("source").all()
    for selected in sources:
        controls = SCFControl.objects.filter(
            release=baseline.release,
            reference_mappings__reference__source=selected.source,
        ).distinct()
        for control in controls:
            _merge_requirement(
                ensure(control),
                classification=selected.classification,
                origin={
                    "type": "SOURCE",
                    "source_id": str(selected.source_id),
                    "source": selected.source.name,
                    "classification": selected.classification,
                    "rationale": selected.rationale,
                },
            )

    for obligation in baseline.local_obligations.prefetch_related("controls"):
        for control in obligation.controls.all():
            if control.release_id != baseline.release_id:
                raise ValidationError(f"A obrigação {obligation.reference} aponta para outra versão SCF.")
            _merge_requirement(
                ensure(control),
                classification=obligation.classification,
                origin={
                    "type": "LOCAL_OBLIGATION",
                    "obligation_id": str(obligation.pk),
                    "reference": obligation.reference,
                    "classification": obligation.classification,
                },
            )

    for direct in baseline.direct_controls.select_related("control"):
        if direct.control.release_id != baseline.release_id:
            raise ValidationError(f"O controle {direct.control.code} pertence a outra versão SCF.")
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

    existing = {str(item.control_id): item for item in baseline.controls.select_related("control")}
    retained: list[ProgramControl] = []
    for control_id, data in effective.items():
        item = existing.get(control_id)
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
        retained.append(item)
    stale = set(existing) - set(effective)
    if stale:
        ProgramControl.objects.filter(baseline=baseline, control_id__in=stale).delete()
    return retained


def _validate_link_scope(item: ProgramControl) -> None:
    unit_id = item.baseline.program.unit_id
    if unit_id is None:
        return
    for relation, label in (
        (item.services, "serviço"),
        (item.processes, "processo"),
        (item.contracts, "contrato"),
    ):
        if relation.exclude(unit_id=unit_id).exists():
            raise ValidationError(f"O controle {item.control.code} possui {label} fora do escopo da unidade.")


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
            "target": item.target_maturity,
            "cadence": item.cadence,
            "guidance": item.implementation_guidance,
            "services": sorted(str(value.pk) for value in item.services.all()),
            "processes": sorted(str(value.pk) for value in item.processes.all()),
            "contracts": sorted(str(value.pk) for value in item.contracts.all()),
        }
        for item in items
    ]
    return hashlib.sha256(
        json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


@transaction.atomic
def activate_baseline(baseline: BaselineRevision, actor) -> BaselineRevision:
    baseline = (
        BaselineRevision.objects.select_for_update()
        .select_related("program", "parent_revision")
        .get(pk=baseline.pk)
    )
    if not can_manage_program(actor, baseline.program):
        raise ValidationError("O usuário não pode ativar baselines neste escopo.")
    items = rebuild_baseline_controls(baseline)
    if not items:
        raise ValidationError("Selecione ao menos uma fonte, obrigação ou controle.")
    if baseline.parent_revision_id and baseline.parent_revision.state != BaselineState.ACTIVE:
        raise ValidationError("A revisão institucional adotada precisa estar ativa.")
    if baseline.controls.filter(exceptions__status=ExceptionStatus.REQUESTED).exists():
        raise ValidationError("Decida todas as solicitações de exceção antes de ativar o baseline.")
    for item in items:
        if item.owner_id is None:
            raise ValidationError(f"Defina o responsável do controle {item.control.code}.")
        if not item.owner.is_active:
            raise ValidationError(f"O responsável do controle {item.control.code} está inativo.")
        if item.target_maturity is None:
            raise ValidationError(f"Defina a maturidade-alvo do controle {item.control.code}.")
        if item.cadence == ControlCadence.UNSPECIFIED:
            raise ValidationError(f"Resolva a cadência do controle {item.control.code}.")
        _validate_link_scope(item)
        if item.next_due is None and item.cadence != ControlCadence.ON_DEMAND:
            item.next_due = timezone.localdate()
            item.save(update_fields=["next_due", "updated_at"])
    now = timezone.now()
    superseded = list(
        BaselineRevision.objects.filter(program=baseline.program, state=BaselineState.ACTIVE).exclude(
            pk=baseline.pk
        )
    )
    BaselineRevision.objects.filter(pk__in=[item.pk for item in superseded]).update(
        state=BaselineState.SUPERSEDED, updated_at=now
    )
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
        .prefetch_related("services", "processes", "contracts")
    )
    baseline.snapshot_hash = _snapshot_hash(items)
    baseline.save(update_fields=["state", "activated_by", "activated_at", "snapshot_hash", "updated_at"])
    program = baseline.program
    program.current_baseline = baseline
    program.status = ProgramStatus.ACTIVE
    program.save(update_fields=["current_baseline", "status", "updated_at"])
    return baseline


def _mapped_control(release, code: str):
    return release.controls.filter(code=code).first()


@transaction.atomic
def create_next_baseline(
    program: ComplianceProgram,
    release,
    actor,
    *,
    parent_revision: BaselineRevision | None = None,
    notes: str = "",
) -> tuple[BaselineRevision, list[str]]:
    program = ComplianceProgram.objects.select_for_update().get(pk=program.pk)
    if not can_manage_program(actor, program):
        raise ValidationError("O usuário não pode criar revisões neste escopo.")
    if program.baselines.filter(state=BaselineState.DRAFT).exists():
        raise ValidationError("O programa já possui uma revisão em rascunho.")
    if program.parent_id:
        if parent_revision is None:
            raise ValidationError("Selecione a revisão institucional a adotar.")
        if parent_revision.program_id != program.parent_id or parent_revision.release_id != release.pk:
            raise ValidationError("A revisão institucional selecionada não é compatível.")
    elif parent_revision is not None:
        raise ValidationError("Programa institucional não adota uma revisão pai.")
    source = program.current_baseline
    baseline = BaselineRevision.objects.create(
        program=program,
        release=release,
        parent_revision=parent_revision,
        revision=(program.baselines.order_by("-revision").values_list("revision", flat=True).first() or 0)
        + 1,
        notes=notes,
        created_by=actor,
    )
    warnings: list[str] = []
    if source:
        release_sources = {item.key: item for item in release.reference_sources.all()}
        for old in source.selected_sources.select_related("source"):
            mapped = release_sources.get(old.source.key)
            if mapped:
                BaselineSource.objects.create(
                    baseline=baseline,
                    source=mapped,
                    classification=old.classification,
                    rationale=old.rationale,
                )
            else:
                warnings.append(f"Fonte retirada: {old.source.name}")
        for old in source.direct_controls.select_related("control"):
            mapped = _mapped_control(release, old.control.code)
            if mapped:
                BaselineDirectControl.objects.create(
                    baseline=baseline, control=mapped, rationale=old.rationale
                )
            else:
                warnings.append(f"Controle retirado: {old.control.code}")
        for old in source.local_obligations.prefetch_related("controls"):
            copied = LocalObligation.objects.create(
                baseline=baseline,
                classification=old.classification,
                title=old.title,
                reference=old.reference,
                description=old.description,
                url=old.url,
                starts_on=old.starts_on,
                ends_on=old.ends_on,
            )
            mapped = []
            for control in old.controls.all():
                target = _mapped_control(release, control.code)
                if target:
                    mapped.append(target)
                else:
                    warnings.append(f"Controle {control.code} retirado da obrigação {old.reference}.")
            copied.controls.set(mapped)
    rebuild_baseline_controls(baseline)
    if source:
        old_config = {item.control.code: item for item in source.controls.select_related("control")}
        for item in baseline.controls.select_related("control"):
            old = old_config.get(item.control.code)
            if not old:
                continue
            item.execution_mode = old.execution_mode
            item.owner = old.owner
            item.target_maturity = old.target_maturity
            item.cadence = old.cadence
            item.next_due = old.next_due
            item.local_title = old.local_title
            item.implementation_guidance = old.implementation_guidance
            item.save()
            item.services.set(old.services.all())
            item.processes.set(old.processes.all())
            item.contracts.set(old.contracts.all())
    test_source = source or parent_revision
    if test_source:
        source_tests = {
            item.control.code: list(item.tests.all())
            for item in test_source.controls.select_related("control").prefetch_related("tests")
        }
        copied_tests = []
        for item in baseline.controls.select_related("control"):
            copied_tests.extend(
                ControlTest(
                    program_control=item,
                    name=test.name,
                    objective=test.objective,
                    procedure=test.procedure,
                    expected_result=test.expected_result,
                    default_executor=test.default_executor,
                    active=test.active,
                    sort_order=test.sort_order,
                )
                for test in source_tests.get(item.control.code, [])
            )
        ControlTest.objects.bulk_create(copied_tests, batch_size=1000)
    return baseline, warnings


def baseline_diff(baseline: BaselineRevision) -> dict:
    current = baseline.program.current_baseline
    new = {
        item.control.code: item.control.content_hash for item in baseline.controls.select_related("control")
    }
    old = (
        {item.control.code: item.control.content_hash for item in current.controls.select_related("control")}
        if current and current.pk != baseline.pk
        else {}
    )
    new_sources = {
        origin.get("source")
        for item in baseline.controls.all()
        for origin in item.origins
        if origin.get("type") == "SOURCE" and origin.get("source")
    }
    old_sources = (
        {
            origin.get("source")
            for item in current.controls.all()
            for origin in item.origins
            if origin.get("type") == "SOURCE" and origin.get("source")
        }
        if current and current.pk != baseline.pk
        else set()
    )
    return {
        "included": sorted(set(new) - set(old)),
        "removed": sorted(set(old) - set(new)),
        "changed": sorted(code for code in set(old) & set(new) if old[code] != new[code]),
        "sources_included": sorted(new_sources - old_sources),
        "sources_removed": sorted(old_sources - new_sources),
    }
