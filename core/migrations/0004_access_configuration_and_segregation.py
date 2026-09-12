from django.db import migrations, models
import django.db.models.deletion
import uuid


CONFIGURATION_CAPABILITIES = {
    "settings.access-catalog.view": (
        "Consultar catálogo de permissões",
        "SETTINGS",
        "Consultar o catálogo de permissões disponíveis.",
    ),
    "settings.access-roles.manage": (
        "Administrar papéis e permissões",
        "SETTINGS",
        "Criar, editar, ativar e desativar papéis e suas permissões.",
    ),
    "settings.access-assignments.manage": (
        "Administrar atribuições de papéis",
        "SETTINGS",
        "Atribuir e remover papéis de usuários.",
    ),
    "settings.sod.manage": (
        "Administrar matriz de segregação",
        "SETTINGS",
        "Editar a matriz de incompatibilidade entre papéis.",
    ),
    "settings.users.manage": (
        "Administrar usuários",
        "SETTINGS",
        "Administrar usuários e seus dados de referência.",
    ),
}


def seed_access_configuration(apps, schema_editor):
    Capability = apps.get_model("core", "Capability")
    AccessRole = apps.get_model("core", "AccessRole")
    SegregationRule = apps.get_model("core", "SegregationRule")
    RoleAssignment = apps.get_model("core", "RoleAssignment")

    for code, (name, category, description) in CONFIGURATION_CAPABILITIES.items():
        Capability.objects.get_or_create(
            code=code,
            defaults={
                "id": uuid.uuid4(),
                "name": name,
                "category": category,
                "description": description,
            },
        )

    admin = AccessRole.objects.filter(pk="ADMIN").first()
    if admin is not None:
        admin.description = (
            "Administra a configuração de acesso; papéis de negócio são atribuídos separadamente."
        )
        admin.save(update_fields=["description"])
        settings_codes = set(CONFIGURATION_CAPABILITIES) | {
            "settings.units.manage",
            "settings.reference-data.manage",
            "settings.integrations.view",
            "settings.integrations.manage",
        }
        admin.capabilities.set(Capability.objects.filter(code__in=settings_codes))

    def add_rule(left, right, reason):
        if left == right:
            return
        role_a, role_b = sorted((left, right))
        conflicts = list(
            RoleAssignment.objects.filter(role_id=role_a, role__active=True)
            .filter(
                user_id__in=RoleAssignment.objects.filter(role_id=role_b, role__active=True).values("user_id")
            )
            .values_list("user__username", flat=True)[:10]
        )
        if conflicts:
            raise RuntimeError(
                "A matriz inicial encontraria usuários incompatíveis: "
                f"{role_a} × {role_b} ({', '.join(conflicts)})."
            )
        SegregationRule.objects.get_or_create(
            role_a_id=role_a,
            role_b_id=role_b,
            defaults={"reason": reason, "active": True},
        )

    auditor_roles = (
        AccessRole.objects.filter(capabilities__category="COMPLIANCE")
        .exclude(code__in={"AUDITOR", "ADMIN"})
        .distinct()
    )
    for role in auditor_roles:
        # Assurance-only roles are intentionally compatible with Auditor. A
        # custom role that also carries an operational compliance permission
        # remains incompatible even if it includes assurance-read as well.
        if not role.capabilities.exclude(code__startswith="compliance.assurance.").exists():
            continue
        role_code = role.code
        add_rule(
            "AUDITOR", role_code, "Independência da função de auditoria em relação à gestão de conformidade."
        )
    add_rule("EDITOR", "PUBLISHER", "Separar preparação de conteúdo da publicação.")
    add_rule("CONTRACT_MANAGER", "CONTRACT_INSPECTOR", "Separar gestão contratual da fiscalização.")


def unseed_access_configuration(apps, schema_editor):
    Capability = apps.get_model("core", "Capability")
    AccessRole = apps.get_model("core", "AccessRole")
    SegregationRule = apps.get_model("core", "SegregationRule")
    SegregationRule.objects.all().delete()
    admin = AccessRole.objects.filter(pk="ADMIN").first()
    if admin is not None:
        admin.description = "Administração integral da aplicação."
        admin.save(update_fields=["description"])
        admin.capabilities.set(
            Capability.objects.exclude(code__startswith="settings.access-")
            .exclude(code="settings.sod.manage")
            .exclude(code="settings.users.manage")
        )
    Capability.objects.filter(code__in=CONFIGURATION_CAPABILITIES).delete()


class Migration(migrations.Migration):
    dependencies = [("core", "0003_database_protection"), ("core", "0004_moduleconfiguration")]

    operations = [
        migrations.CreateModel(
            name="SegregationRule",
            fields=[
                (
                    "id",
                    models.UUIDField(default=uuid.uuid4, editable=False, primary_key=True, serialize=False),
                ),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                ("reason", models.TextField()),
                ("active", models.BooleanField(default=True)),
                (
                    "role_a",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="segregation_rules_a",
                        to="core.accessrole",
                    ),
                ),
                (
                    "role_b",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="segregation_rules_b",
                        to="core.accessrole",
                    ),
                ),
            ],
            options={
                "ordering": ["role_a__name", "role_b__name"],
            },
        ),
        migrations.AddConstraint(
            model_name="segregationrule",
            constraint=models.UniqueConstraint(
                fields=("role_a", "role_b"), name="uniq_segregation_role_pair"
            ),
        ),
        migrations.RunPython(seed_access_configuration, unseed_access_configuration),
    ]
