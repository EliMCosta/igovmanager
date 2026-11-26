"""Seed granular capability rows for local SCF catalog translations and grant defaults."""

from django.db import migrations

ACTIONS = (
    ("read", "Read"),
    ("create", "Create"),
    ("update", "Update"),
    ("delete", "Delete"),
    ("execute", "Execute"),
    ("approve", "Approve"),
    ("publish", "Publish"),
    ("import", "Import"),
    ("export", "Export"),
    ("assign", "Assign"),
    ("reassign", "Reassign"),
    ("review", "Review"),
)

RESOURCE = "compliance.catalog.translations"
RESOURCE_LABEL = "SCF catalog translations"

ROLE_GRANTS = {
    "GOVERNANCE_MANAGER": (f"{RESOURCE}.read", f"{RESOURCE}.update"),
    "VIEWER": (f"{RESOURCE}.read",),
    "AUDITOR": (f"{RESOURCE}.read",),
}


def seed(apps, schema_editor):
    alias = schema_editor.connection.alias
    Capability = apps.get_model("core", "Capability")
    AccessRole = apps.get_model("core", "AccessRole")
    through = AccessRole.capabilities.through

    Capability.objects.using(alias).bulk_create(
        [
            Capability(
                code=f"{RESOURCE}.{action}",
                name=f"{RESOURCE_LABEL} — {label}",
                category="COMPLIANCE",
                description=f"Explicit permission from {label} to {RESOURCE_LABEL}.",
            )
            for action, label in ACTIONS
        ],
        ignore_conflicts=True,
    )

    existing_roles = set(
        AccessRole.objects.using(alias).filter(code__in=ROLE_GRANTS.keys()).values_list("code", flat=True)
    )
    grants = [
        through(accessrole_id=role_code, capability_id=cap_code)
        for role_code, caps in ROLE_GRANTS.items()
        if role_code in existing_roles
        for cap_code in caps
    ]
    if grants:
        through.objects.using(alias).bulk_create(grants, ignore_conflicts=True)


class Migration(migrations.Migration):
    dependencies = [("core", "0012_local_user_identity")]
    operations = [migrations.RunPython(seed, migrations.RunPython.noop)]
