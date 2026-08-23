import hashlib
import json

from django.db import migrations


def _baseline_snapshot_hash(items):
    data = [
        {
            "control": item.control.code,
            "control_hash": item.control.content_hash,
            "classification": item.classification,
            "origins": item.origins,
            "inherited": item.inherited,
            "mode": item.execution_mode,
            "owner": str(item.owner_id or ""),
            "rasci": sorted(
                f"{assignment.responsibility}:{assignment.user_id}"
                for assignment in item.responsibilities.all()
            ),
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


def release_legacy_audit_reviewers(apps, schema_editor):
    Assessment = apps.get_model("compliance", "ControlAssessment")
    Baseline = apps.get_model("compliance", "BaselineRevision")
    ControlResponsibility = apps.get_model("compliance", "ControlResponsibility")
    ControlTest = apps.get_model("compliance", "ControlTest")
    Diligence = apps.get_model("compliance", "ExternalAuditDiligence")
    Finding = apps.get_model("compliance", "ComplianceFinding")
    FindingAction = apps.get_model("compliance", "FindingAction")
    ProgramControl = apps.get_model("compliance", "ProgramControl")
    RoleAssignment = apps.get_model("core", "RoleAssignment")
    audit_user_ids = list(
        RoleAssignment.objects.filter(role="AUDITOR").values_list("user_id", flat=True)
    )
    if not audit_user_ids:
        return

    compliance_role_conflicts = RoleAssignment.objects.filter(
        user_id__in=audit_user_ids,
        role__in=["ADMIN", "GOVERNANCE_MANAGER", "COMPLIANCE_MANAGER", "VIEWER"],
    ).count()
    blocking_assignments = {
        "papéis incompatíveis com AUDITOR": compliance_role_conflicts,
        "avaliações em andamento": Assessment.objects.exclude(state="APROVADA").filter(
            executor_id__in=audit_user_ids
        ).count(),
        "providências em andamento": FindingAction.objects.exclude(status="COMPLETED").filter(
            owner_id__in=audit_user_ids
        ).count(),
        "diligências em andamento": Diligence.objects.exclude(status="CLOSED").filter(
            owner_id__in=audit_user_ids
        ).count(),
    }
    unresolved = [
        f"{label}: {count}" for label, count in blocking_assignments.items() if count
    ]
    if unresolved:
        raise RuntimeError(
            "Resolva os papéis incompatíveis e reatribua as responsabilidades operacionais "
            "da unidade AUDIT antes de aplicar "
            f"esta migração ({'; '.join(unresolved)})."
        )

    affected_baseline_ids = set(
        ProgramControl.objects.filter(owner_id__in=audit_user_ids).values_list(
            "baseline_id", flat=True
        )
    )
    affected_baseline_ids.update(
        ControlResponsibility.objects.filter(user_id__in=audit_user_ids).values_list(
            "program_control__baseline_id", flat=True
        )
    )
    Assessment.objects.exclude(state="APROVADA").filter(
        reviewer_id__in=audit_user_ids
    ).update(reviewer_id=None)
    ProgramControl.objects.filter(owner_id__in=audit_user_ids).update(owner_id=None)
    ControlTest.objects.filter(default_executor_id__in=audit_user_ids).update(
        default_executor_id=None
    )
    ControlResponsibility.objects.filter(user_id__in=audit_user_ids).delete()
    Finding.objects.exclude(
        status__in=["CONCLUIDO_INTERNAMENTE", "ENCERRADO"]
    ).filter(owner_id__in=audit_user_ids).update(owner_id=None)
    Finding.objects.filter(
        owner_id__in=audit_user_ids,
        status="CONCLUIDO_INTERNAMENTE",
        external_report__isnull=False,
    ).exclude(responses__status="SENT").update(owner_id=None)

    for baseline in Baseline.objects.filter(
        pk__in=affected_baseline_ids,
        state__in=["ACTIVE", "SUPERSEDED"],
    ):
        items = list(
            ProgramControl.objects.filter(baseline_id=baseline.pk)
            .select_related("control")
            .prefetch_related("responsibilities", "services", "processes", "contracts")
        )
        Baseline.objects.filter(pk=baseline.pk).update(
            snapshot_hash=_baseline_snapshot_hash(items)
        )


class Migration(migrations.Migration):
    dependencies = [
        ("compliance", "0007_externalauditdiligence_and_more"),
        ("core", "0005_alter_roleassignment_role"),
    ]

    operations = [
        migrations.RunPython(
            release_legacy_audit_reviewers,
            migrations.RunPython.noop,
        ),
    ]
