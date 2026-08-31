from django.db import migrations, models


CAPABILITIES = {
    "portfolio.projects.manage": (
        "Gerenciar projetos",
        "PORTFOLIO",
        "Criar e administrar projetos no escopo autorizado.",
    ),
    "management.tasks.manage": (
        "Gerenciar tarefas",
        "MANAGEMENT",
        "Criar, distribuir e reatribuir tarefas e configurar pools.",
    ),
}


def seed_work_capabilities(apps, schema_editor):
    Capability = apps.get_model("core", "Capability")
    AccessRole = apps.get_model("core", "AccessRole")
    Capability.objects.bulk_create(
        [
            Capability(code=code, name=name, category=category, description=description)
            for code, (name, category, description) in CAPABILITIES.items()
        ],
        ignore_conflicts=True,
    )
    through = AccessRole.capabilities.through
    if AccessRole.objects.filter(pk="ADMIN").exists():
        through.objects.bulk_create(
            [
                through(accessrole_id="ADMIN", capability_id=code)
                for code in CAPABILITIES
            ],
            ignore_conflicts=True,
        )


def remove_work_capabilities(apps, schema_editor):
    Capability = apps.get_model("core", "Capability")
    AccessRole = apps.get_model("core", "AccessRole")
    through = AccessRole.capabilities.through
    through.objects.filter(capability_id__in=CAPABILITIES).delete()
    Capability.objects.filter(pk__in=CAPABILITIES).delete()


class Migration(migrations.Migration):
    dependencies = [("core", "0010_authentication_hardening")]

    operations = [
        migrations.AlterField(
            model_name="capability",
            name="category",
            field=models.CharField(
                choices=[
                    ("PORTFOLIO", "Portfólio e arquitetura"),
                    ("MANAGEMENT", "Gestão do trabalho"),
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
        migrations.AlterField(
            model_name="capability",
            name="code",
            field=models.CharField(
                choices=[
                    ("portfolio.services.manage", "Gerenciar serviços"),
                    ("portfolio.processes.manage", "Gerenciar processos"),
                    ("portfolio.projects.manage", "Gerenciar projetos"),
                    ("management.tasks.manage", "Gerenciar tarefas"),
                    ("portfolio.topology.manage", "Gerenciar topologia"),
                    ("contracts.suppliers.manage", "Gerenciar fornecedores"),
                    ("contracts.records.manage", "Gerenciar contratos"),
                    ("contracts.inspection.manage", "Fiscalizar contratos"),
                    ("contracts.inspection.review", "Revisar fiscalizações contratuais"),
                    ("governance.strategy.manage", "Gerenciar estratégia e governança"),
                    ("governance.planning.manage", "Elaborar planejamento de TIC"),
                    ("governance.planning.contribute", "Contribuir com o planejamento de TIC"),
                    ("governance.planning.approve", "Aprovar planejamento de TIC"),
                    ("governance.planning.monitor", "Monitorar planejamento de TIC"),
                    (
                        "governance.guiding_documents.manage",
                        "Gerenciar documentos direcionadores",
                    ),
                    (
                        "governance.guiding_documents.review",
                        "Revisar documentos direcionadores",
                    ),
                    ("governance.indicators.manage", "Gerenciar indicadores"),
                    ("governance.indicators.review", "Revisar indicadores"),
                    ("governance.changes.manage", "Gerenciar mudanças"),
                    ("governance.changes.review", "Revisar mudanças"),
                    ("governance.continuity.manage", "Gerenciar continuidade"),
                    ("governance.continuity.review", "Revisar continuidade"),
                    (
                        "governance.supplier-evaluations.manage",
                        "Gerenciar avaliações de fornecedores",
                    ),
                    (
                        "governance.supplier-evaluations.review",
                        "Revisar avaliações de fornecedores",
                    ),
                    ("publication.pages.manage", "Gerenciar páginas institucionais"),
                    ("publication.content.prepare", "Preparar publicações"),
                    ("publication.content.review", "Revisar e publicar conteúdo"),
                    ("compliance.access", "Acessar conformidade"),
                    ("compliance.programs.manage", "Gerenciar programas e baselines"),
                    ("compliance.programs.review", "Revisar programas e avaliações"),
                    (
                        "compliance.external-audits.manage",
                        "Gerenciar auditorias externas",
                    ),
                    ("compliance.findings.manage", "Coordenar achados e providências"),
                    ("compliance.catalog.import", "Importar catálogo SCF"),
                    (
                        "operation.contract-imports.view",
                        "Consultar importações contratuais",
                    ),
                    (
                        "operation.contract-imports.manage",
                        "Executar importações contratuais",
                    ),
                    ("operation.jobs.view", "Consultar fila de processamento"),
                    ("operation.jobs.retry", "Repetir trabalhos com erro"),
                    ("operation.audit.view", "Consultar trilha de auditoria"),
                    ("settings.units.manage", "Gerenciar unidades organizacionais"),
                    (
                        "settings.reference-data.manage",
                        "Gerenciar listas auxiliares",
                    ),
                    ("settings.integrations.view", "Consultar integrações"),
                    ("settings.integrations.manage", "Gerenciar integrações"),
                ],
                max_length=80,
                primary_key=True,
                serialize=False,
            ),
        ),
        migrations.RunPython(seed_work_capabilities, remove_work_capabilities),
    ]
