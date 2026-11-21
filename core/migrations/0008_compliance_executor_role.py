"""Add the opt-in compliance executor role: first line that runs assessments without managing programs."""

from django.db import migrations

ROLES = {
    "COMPLIANCE_EXECUTOR": (
        "Compliance executor",
        "First line: runs the control assessments assigned to them and records evidence. "
        "Does not configure programs or campaigns.",
        (
            "compliance.read",
            "compliance.export",
            "compliance.programs.read",
            "compliance.programs.execute",
            "management.tasks.read",
            "management.tasks.create",
            "management.tasks.execute",
            "management.tasks.assign",
        ),
    ),
}


def seed(apps, schema_editor):
    alias = schema_editor.connection.alias
    Role = apps.get_model("core", "AccessRole")
    Capability = apps.get_model("core", "Capability")
    Assignment = apps.get_model("core", "RoleAssignment")
    Rule = apps.get_model("core", "SegregationRule")
    through = Role.capabilities.through
    for code, (name, description, permissions) in ROLES.items():
        role, created = Role.objects.using(alias).get_or_create(
            code=code,
            defaults={"name": name, "description": description, "protected": True, "active": True},
        )
        if not role.protected:
            raise RuntimeError(
                f"Custom role {code} already exists; resolve the code collision before migrating."
            )
        if not created:
            continue  # Preserve existing role customizations.
        existing = set(
            Capability.objects.using(alias).filter(code__in=permissions).values_list("code", flat=True)
        )
        through.objects.using(alias).bulk_create(
            [
                through(accessrole_id=code, capability_id=permission)
                for permission in permissions
                if permission in existing
            ],
            ignore_conflicts=True,
        )

    # The audit function stays independent of the first line it audits.
    left, right = sorted(("AUDITOR", "COMPLIANCE_EXECUTOR"))
    if not Rule.objects.using(alias).filter(role_a_id=left, role_b_id=right).exists():
        auditors = Assignment.objects.using(alias).filter(role_id="AUDITOR").values("user_id")
        if (
            Assignment.objects.using(alias)
            .filter(user_id__in=auditors, role_id="COMPLIANCE_EXECUTOR")
            .exists()
        ):
            raise RuntimeError("Resolve existing AUDITOR / COMPLIANCE_EXECUTOR assignments before migrating.")
        Rule.objects.using(alias).create(
            role_a_id=left,
            role_b_id=right,
            reason="Independence of the audit function from the first line of compliance.",
            active=True,
        )


class Migration(migrations.Migration):
    dependencies = [("core", "0007_holder")]
    # Access configuration is retained on rollback, including assignments made after the upgrade.
    operations = [migrations.RunPython(seed, migrations.RunPython.noop)]
