import uuid

import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


CAPABILITIES = {
    "portfolio.services.manage": ("Gerenciar serviços", "PORTFOLIO", "Criar e alterar serviços."),
    "portfolio.processes.manage": ("Gerenciar processos", "PORTFOLIO", "Criar e alterar processos."),
    "portfolio.topology.manage": ("Gerenciar topologia", "PORTFOLIO", "Alterar nós, escopos e relações."),
    "contracts.suppliers.manage": ("Gerenciar fornecedores", "CONTRACTS", "Criar e alterar fornecedores."),
    "contracts.records.manage": ("Gerenciar contratos", "CONTRACTS", "Criar e alterar contratos."),
    "contracts.inspection.manage": (
        "Fiscalizar contratos",
        "CONTRACTS",
        "Registrar instrumentos, responsáveis, medições e fiscalização.",
    ),
    "contracts.inspection.review": (
        "Revisar fiscalizações contratuais",
        "CONTRACTS",
        "Revisar e aprovar fiscalizações contratuais.",
    ),
    "governance.strategy.manage": (
        "Gerenciar estratégia e governança",
        "GOVERNANCE",
        "Gerenciar objetivos, decisões, riscos e instâncias de governança.",
    ),
    "governance.normatives.manage": ("Gerenciar normativos", "GOVERNANCE", "Elaborar normativos e revisões."),
    "governance.normatives.review": ("Revisar normativos", "GOVERNANCE", "Revisar e aprovar normativos."),
    "governance.indicators.manage": ("Gerenciar indicadores", "GOVERNANCE", "Criar indicadores e medições."),
    "governance.indicators.review": ("Revisar indicadores", "GOVERNANCE", "Revisar medições."),
    "governance.changes.manage": ("Gerenciar mudanças", "GOVERNANCE", "Registrar e avaliar mudanças."),
    "governance.changes.review": ("Revisar mudanças", "GOVERNANCE", "Decidir avaliações de mudança."),
    "governance.continuity.manage": ("Gerenciar continuidade", "GOVERNANCE", "Elaborar planos e exercícios."),
    "governance.continuity.review": ("Revisar continuidade", "GOVERNANCE", "Revisar planos de continuidade."),
    "governance.supplier-evaluations.manage": (
        "Gerenciar avaliações de fornecedores",
        "GOVERNANCE",
        "Elaborar avaliações de fornecedores.",
    ),
    "governance.supplier-evaluations.review": (
        "Revisar avaliações de fornecedores",
        "GOVERNANCE",
        "Revisar avaliações de fornecedores.",
    ),
    "publication.pages.manage": ("Gerenciar páginas institucionais", "PUBLICATION", "Gerenciar páginas institucionais."),
    "publication.content.prepare": ("Preparar publicações", "PUBLICATION", "Preparar conteúdo público."),
    "publication.content.review": (
        "Revisar e publicar conteúdo",
        "PUBLICATION",
        "Aprovar e retirar publicações.",
    ),
    "compliance.access": ("Acessar conformidade", "COMPLIANCE", "Consultar o módulo de conformidade."),
    "compliance.programs.manage": (
        "Gerenciar programas e baselines",
        "COMPLIANCE",
        "Configurar programas, baselines, campanhas e controles.",
    ),
    "compliance.programs.review": (
        "Revisar programas e avaliações",
        "COMPLIANCE",
        "Executar a segunda linha e decidir revisões.",
    ),
    "compliance.external-audits.manage": (
        "Gerenciar auditorias externas",
        "COMPLIANCE",
        "Registrar auditorias, diligências e relatórios externos.",
    ),
    "compliance.findings.manage": (
        "Coordenar achados e providências",
        "COMPLIANCE",
        "Coordenar achados, respostas e prorrogações.",
    ),
    "compliance.catalog.import": ("Importar catálogo SCF", "COMPLIANCE", "Importar versões do catálogo SCF."),
    "operation.contract-imports.view": (
        "Consultar importações contratuais",
        "OPERATION",
        "Consultar lotes de contratos.",
    ),
    "operation.contract-imports.manage": (
        "Executar importações contratuais",
        "OPERATION",
        "Importar dados contratuais.",
    ),
    "operation.jobs.view": ("Consultar fila de processamento", "OPERATION", "Consultar trabalhos e erros."),
    "operation.jobs.retry": ("Repetir trabalhos com erro", "OPERATION", "Reenfileirar trabalhos mortos."),
    "operation.audit.view": ("Consultar trilha de auditoria", "OPERATION", "Consultar a trilha de auditoria."),
    "settings.units.manage": ("Gerenciar unidades organizacionais", "SETTINGS", "Manter a estrutura de unidades."),
    "settings.reference-data.manage": (
        "Gerenciar listas auxiliares",
        "SETTINGS",
        "Manter valores utilizados em campos de seleção.",
    ),
    "settings.integrations.view": (
        "Consultar integrações",
        "SETTINGS",
        "Consultar conexões, sincronizações e conflitos.",
    ),
    "settings.integrations.manage": (
        "Gerenciar integrações",
        "SETTINGS",
        "Configurar e operar conexões externas.",
    ),
}


ROLE_DEFINITIONS = {
    "ADMIN": ("Administrador", "Administração integral da aplicação.", set(CAPABILITIES)),
    "GOVERNANCE_MANAGER": (
        "Gestor de governança",
        "Coordena estratégia, governança e a primeira linha de conformidade.",
        {
            "governance.strategy.manage",
            "governance.normatives.manage",
            "governance.normatives.review",
            "governance.indicators.manage",
            "governance.indicators.review",
            "governance.changes.manage",
            "governance.changes.review",
            "governance.continuity.manage",
            "governance.continuity.review",
            "governance.supplier-evaluations.manage",
            "governance.supplier-evaluations.review",
            "compliance.access",
            "compliance.programs.manage",
            "compliance.findings.manage",
            "compliance.catalog.import",
        },
    ),
    "COMPLIANCE_MANAGER": (
        "Gestor de conformidade",
        "Atua como segunda linha e coordena auditorias externas e achados.",
        {
            "compliance.access",
            "compliance.programs.review",
            "compliance.external-audits.manage",
            "compliance.findings.manage",
        },
    ),
    "SERVICE_ARCHITECT": (
        "Arquiteto de serviços",
        "Mantém o catálogo técnico, a topologia e análises operacionais.",
        {
            "portfolio.services.manage",
            "portfolio.processes.manage",
            "portfolio.topology.manage",
            "governance.indicators.manage",
            "governance.indicators.review",
            "governance.changes.manage",
            "governance.continuity.manage",
        },
    ),
    "CONTRACT_MANAGER": (
        "Gestor de contrato",
        "Administra fornecedores, contratos, fiscalizações e importações contratuais.",
        {
            "contracts.suppliers.manage",
            "contracts.records.manage",
            "contracts.inspection.manage",
            "contracts.inspection.review",
            "governance.indicators.manage",
            "governance.indicators.review",
            "governance.supplier-evaluations.manage",
            "governance.supplier-evaluations.review",
            "operation.contract-imports.view",
            "operation.contract-imports.manage",
        },
    ),
    "CONTRACT_INSPECTOR": (
        "Fiscal de contrato",
        "Registra fiscalizações, instrumentos e medições contratuais.",
        {
            "contracts.inspection.manage",
            "contracts.inspection.review",
            "governance.indicators.manage",
            "governance.indicators.review",
        },
    ),
    "EDITOR": (
        "Editor",
        "Prepara conteúdo para publicação.",
        {"publication.pages.manage", "publication.content.prepare"},
    ),
    "PUBLISHER": (
        "Publicador",
        "Revisa, publica e retira conteúdo do portal.",
        {"publication.content.review"},
    ),
    "AUDITOR": (
        "Auditor",
        "Consulta trilhas e evidências operacionais com independência da conformidade.",
        {
            "operation.contract-imports.view",
            "operation.jobs.view",
            "operation.audit.view",
            "settings.integrations.view",
        },
    ),
    "VIEWER": ("Leitor", "Consulta dados no escopo atribuído.", {"compliance.access"}),
}


def validate_legacy_assignments(apps, schema_editor):
    RoleAssignment = apps.get_model("core", "RoleAssignment")
    invalid_roles = set(
        RoleAssignment.objects.exclude(role__in=ROLE_DEFINITIONS).values_list("role", flat=True)
    )
    if invalid_roles:
        raise RuntimeError(
            f"Atribuições usam códigos de papel desconhecidos: {sorted(invalid_roles)}"
        )
    total = RoleAssignment.objects.count()
    by_scope = RoleAssignment.objects.filter(unit__isnull=True).count() + RoleAssignment.objects.filter(
        unit__isnull=False
    ).count()
    by_source = RoleAssignment.objects.filter(source="LOCAL").count() + RoleAssignment.objects.filter(
        source="LDAP"
    ).count()
    if total != by_scope or total != by_source:
        raise RuntimeError("Atribuições possuem escopo ou origem inválidos.")


def validate_migrated_assignments(apps, schema_editor):
    AccessRole = apps.get_model("core", "AccessRole")
    RoleAssignment = apps.get_model("core", "RoleAssignment")
    if AccessRole.objects.filter(code__in=ROLE_DEFINITIONS, active=True, protected=True).count() != len(
        ROLE_DEFINITIONS
    ):
        raise RuntimeError("Os dez papéis protegidos não foram criados integralmente.")
    if RoleAssignment.objects.exclude(role_id__in=ROLE_DEFINITIONS).exists():
        raise RuntimeError("A tradução das atribuições de papel ficou incompleta.")


def seed_access_control(apps, schema_editor):
    Capability = apps.get_model("core", "Capability")
    AccessRole = apps.get_model("core", "AccessRole")
    Capability.objects.bulk_create(
        [
            Capability(code=code, name=name, category=category, description=description)
            for code, (name, category, description) in CAPABILITIES.items()
        ]
    )
    AccessRole.objects.bulk_create(
        [
            AccessRole(
                code=code,
                name=name,
                description=description,
                active=True,
                protected=True,
            )
            for code, (name, description, capabilities) in ROLE_DEFINITIONS.items()
        ]
    )
    through = AccessRole.capabilities.through
    through.objects.bulk_create(
        [
            through(accessrole_id=role_code, capability_id=capability_code)
            for role_code, (_, _, capabilities) in ROLE_DEFINITIONS.items()
            for capability_code in capabilities
        ]
    )


def seed_identity_metadata(apps, schema_editor):
    User = apps.get_model(*settings.AUTH_USER_MODEL.split("."))
    UserIdentity = apps.get_model("core", "UserIdentity")
    ldap_user_ids = set(
        apps.get_model("core", "RoleAssignment")
        .objects.filter(source="LDAP")
        .values_list("user_id", flat=True)
    )
    UserIdentity.objects.bulk_create(
        [
            UserIdentity(
                user_id=user.pk,
                source="LDAP" if user.pk in ldap_user_ids else "REFERENCE",
            )
            for user in User.objects.all()
        ]
    )


class Migration(migrations.Migration):
    atomic = True

    dependencies = [
        ("core", "0006_totpcredential"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name="Capability",
            fields=[
                (
                    "code",
                    models.CharField(
                        choices=[(code, values[0]) for code, values in CAPABILITIES.items()],
                        max_length=80,
                        primary_key=True,
                        serialize=False,
                    ),
                ),
                ("name", models.CharField(max_length=160)),
                ("description", models.TextField()),
                (
                    "category",
                    models.CharField(
                        choices=[
                            ("PORTFOLIO", "Portfólio e arquitetura"),
                            ("CONTRACTS", "Contratos e fornecedores"),
                            ("GOVERNANCE", "Governança"),
                            ("PUBLICATION", "Publicação"),
                            ("COMPLIANCE", "Conformidade"),
                            ("OPERATION", "Operação"),
                            ("SETTINGS", "Configurações"),
                        ],
                        max_length=20,
                    ),
                ),
            ],
            options={"ordering": ["category", "name"]},
        ),
        migrations.CreateModel(
            name="AccessRole",
            fields=[
                ("code", models.CharField(max_length=32, primary_key=True, serialize=False)),
                ("name", models.CharField(max_length=120)),
                ("description", models.TextField(blank=True)),
                ("active", models.BooleanField(default=True)),
                ("protected", models.BooleanField(default=False)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                (
                    "capabilities",
                    models.ManyToManyField(blank=True, related_name="roles", to="core.capability"),
                ),
            ],
            options={"ordering": ["name", "code"]},
        ),
        migrations.RunPython(validate_legacy_assignments, migrations.RunPython.noop),
        migrations.RunPython(seed_access_control, migrations.RunPython.noop),
        migrations.AlterField(
            model_name="roleassignment",
            name="role",
            field=models.ForeignKey(
                db_column="role",
                on_delete=django.db.models.deletion.PROTECT,
                related_name="assignments",
                to="core.accessrole",
            ),
        ),
        migrations.RunPython(validate_migrated_assignments, migrations.RunPython.noop),
        migrations.CreateModel(
            name="UserIdentity",
            fields=[
                (
                    "id",
                    models.UUIDField(default=uuid.uuid4, editable=False, primary_key=True, serialize=False),
                ),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                (
                    "source",
                    models.CharField(
                        choices=[("REFERENCE", "Referência local"), ("LDAP", "Diretório LDAP")],
                        default="REFERENCE",
                        max_length=12,
                    ),
                ),
                ("last_directory_sync_at", models.DateTimeField(blank=True, null=True)),
                (
                    "user",
                    models.OneToOneField(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="identity_metadata",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
            ],
        ),
        migrations.RunPython(seed_identity_metadata, migrations.RunPython.noop),
    ]
