from django.db import migrations, models


CRUD_ACTIONS = ("read", "create", "update", "delete")
EXTRA_ACTIONS = (
    "execute",
    "approve",
    "publish",
    "import",
    "export",
    "assign",
    "reassign",
    "review",
)

LEGACY_ACTIONS = {
    "manage": (*CRUD_ACTIONS, "execute", "import", "export", "assign", "reassign"),
    "review": ("read", "review", "approve", "publish", "execute", "reassign"),
    "prepare": CRUD_ACTIONS,
    "contribute": ("read", "create", "update"),
    "approve": ("read", "approve"),
    "monitor": ("read", "update", "publish", "export"),
    "view": ("read",),
    "import": ("read", "import"),
    "retry": ("read", "execute"),
    "access": ("read",),
    "read": ("read",),
}
LEGACY_CAPABILITY_ACTIONS = {
    "governance.strategy.manage": (
        *CRUD_ACTIONS,
        "execute",
        "approve",
        "import",
        "export",
        "assign",
        "reassign",
        "review",
    ),
    "compliance.access": ("read", "export"),
    "compliance.assurance.read": ("read", "export"),
    "publication.content.review": (*LEGACY_ACTIONS["review"], "export"),
}
DEPRECATED_LEGACY_ACTIONS = {"manage", "prepare", "contribute", "monitor", "retry", "access", "view"}
PREFERRED_ACTIONS = {
    "manage": "update",
    "prepare": "update",
    "contribute": "create",
    "monitor": "read",
    "retry": "execute",
    "access": "read",
    "view": "read",
}
VIEWER_DATA_CATEGORIES = {
    "PORTFOLIO",
    "MANAGEMENT",
    "CONTRACTS",
    "GOVERNANCE",
    "PUBLICATION",
    "COMPLIANCE",
}


def seed_granular_capabilities(apps, schema_editor):
    Capability = apps.get_model("core", "Capability")
    sources = list(Capability.objects.all())
    for source in sources:
        resource = source.code.rsplit(".", 1)[0]
        actions = (*CRUD_ACTIONS, *EXTRA_ACTIONS)
        for action in actions:
            code = f"{resource}.{action}"
            Capability.objects.get_or_create(
                code=code,
                defaults={
                    "name": f"{source.name} — {action}",
                    "category": source.category,
                    "description": f"Permissão explícita de {action} para {resource}.",
                },
            )


def migrate_role_capabilities(apps, schema_editor):
    AccessRole = apps.get_model("core", "AccessRole")
    Capability = apps.get_model("core", "Capability")
    through = AccessRole.capabilities.through
    capability_codes = set(Capability.objects.values_list("code", flat=True))
    rows = []
    for role in AccessRole.objects.prefetch_related("capabilities"):
        for legacy in role.capabilities.values_list("code", flat=True):
            resource, legacy_action = legacy.rsplit(".", 1)
            for action in LEGACY_CAPABILITY_ACTIONS.get(
                legacy,
                LEGACY_ACTIONS.get(legacy_action, ("read",)),
            ):
                code = f"{resource}.{action}"
                if code in capability_codes:
                    rows.append(
                        through(accessrole_id=role.pk, capability_id=code)
                    )
    through.objects.bulk_create(rows, ignore_conflicts=True)


def migrate_viewer_read_capabilities(apps, schema_editor):
    """Materialize the scoped reads formerly implied by the Viewer role."""
    AccessRole = apps.get_model("core", "AccessRole")
    Capability = apps.get_model("core", "Capability")
    viewer = AccessRole.objects.filter(pk="VIEWER").first()
    if viewer is None:
        return
    read_codes = Capability.objects.filter(
        category__in=VIEWER_DATA_CATEGORIES,
        code__endswith=".read",
    ).exclude(code="compliance.assurance.read")
    # The legacy compliance access row was read-only. Replace the Viewer set
    # so the generic legacy migration cannot leave an export action behind.
    viewer.capabilities.set(read_codes)


def remove_granular_capabilities(apps, schema_editor):
    Capability = apps.get_model("core", "Capability")
    legacy_codes = [
        code
        for code in Capability.objects.values_list("code", flat=True)
        if code.rsplit(".", 1)[-1] in DEPRECATED_LEGACY_ACTIONS
    ]
    Capability.objects.filter(code__in=legacy_codes).delete()


def migrate_task_capability_references(apps, schema_editor):
    Capability = apps.get_model("core", "Capability")
    Task = apps.get_model("work", "Task")
    TaskPoolPolicy = apps.get_model("work", "TaskPoolPolicy")
    available = set(Capability.objects.values_list("code", flat=True))
    legacy_codes = [
        code
        for code in Capability.objects.values_list("code", flat=True)
        if code.rsplit(".", 1)[-1] in DEPRECATED_LEGACY_ACTIONS
    ]
    for legacy in legacy_codes:
        resource, action = legacy.rsplit(".", 1)
        replacement = f"{resource}.{PREFERRED_ACTIONS[action]}"
        if replacement not in available:
            raise RuntimeError(
                f"A migração não encontrou a permissão granular {replacement!r} "
                f"para a referência {legacy!r}."
            )
        Task.objects.filter(required_capability_id=legacy).update(required_capability_id=replacement)
        TaskPoolPolicy.objects.filter(required_capability_id=legacy).update(
            required_capability_id=replacement
        )


class Migration(migrations.Migration):
    # The migration rewrites foreign keys held by work.Task and
    # work.TaskPoolPolicy.  Declare that state explicitly so a fresh install
    # cannot run this data migration before those historical models exist.
    dependencies = [
        ("core", "0005_alter_capability_code"),
        ("work", "0002_project_evidence_protection"),
    ]

    operations = [
        migrations.AlterField(
            model_name="capability",
            name="code",
            field=models.CharField(max_length=80, primary_key=True, serialize=False),
        ),
        migrations.RunPython(seed_granular_capabilities, remove_granular_capabilities),
        migrations.RunPython(migrate_role_capabilities, migrations.RunPython.noop),
        migrations.RunPython(migrate_viewer_read_capabilities, migrations.RunPython.noop),
        migrations.RunPython(migrate_task_capability_references, migrations.RunPython.noop),
        migrations.RunPython(remove_granular_capabilities, migrations.RunPython.noop),
    ]
