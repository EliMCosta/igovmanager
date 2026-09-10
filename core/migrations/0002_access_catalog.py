from django.db import migrations


CAPABILITIES = {
    "compliance.access": ("Acessar conformidade", "COMPLIANCE", "Consultar o módulo de conformidade."),
    "compliance.assurance.read": (
        "Consultar evidências de conformidade",
        "COMPLIANCE",
        "Consultar registros, evidências e relatórios de conformidade para asseguração independente.",
    ),
    "compliance.findings.manage": (
        "Coordenar achados e providências",
        "COMPLIANCE",
        "Coordenar achados, respostas e prorrogações.",
    ),
    "compliance.external-audits.manage": (
        "Gerenciar auditorias externas",
        "COMPLIANCE",
        "Registrar auditorias, diligências e relatórios externos.",
    ),
    "compliance.programs.manage": (
        "Gerenciar programas e baselines",
        "COMPLIANCE",
        "Configurar programas, baselines, campanhas e controles.",
    ),
    "compliance.catalog.import": ("Importar catálogo SCF", "COMPLIANCE", "Importar versões do catálogo SCF."),
    "compliance.programs.review": (
        "Revisar programas e avaliações",
        "COMPLIANCE",
        "Executar a segunda linha e decidir revisões.",
    ),
    "contracts.inspection.manage": (
        "Fiscalizar contratos",
        "CONTRACTS",
        "Registrar instrumentos, responsáveis, medições e fiscalização.",
    ),
    "contracts.records.manage": ("Gerenciar contratos", "CONTRACTS", "Criar e alterar contratos."),
    "contracts.suppliers.manage": ("Gerenciar fornecedores", "CONTRACTS", "Criar e alterar fornecedores."),
    "contracts.inspection.review": (
        "Revisar fiscalizações contratuais",
        "CONTRACTS",
        "Revisar e aprovar fiscalizações contratuais.",
    ),
    "governance.planning.approve": (
        "Aprovar planejamento de TIC",
        "GOVERNANCE",
        "Registrar deliberações colegiadas do planejamento de TIC.",
    ),
    "governance.planning.contribute": (
        "Contribuir com o planejamento de TIC",
        "GOVERNANCE",
        "Submeter necessidades e atualizar itens sob sua responsabilidade.",
    ),
    "governance.planning.manage": (
        "Elaborar planejamento de TIC",
        "GOVERNANCE",
        "Configurar ciclos, elaborar PETI/PDTI e manter suas revisões.",
    ),
    "governance.supplier-evaluations.manage": (
        "Gerenciar avaliações de fornecedores",
        "GOVERNANCE",
        "Elaborar avaliações de fornecedores.",
    ),
    "governance.continuity.manage": ("Gerenciar continuidade", "GOVERNANCE", "Elaborar planos e exercícios."),
    "governance.guiding_documents.manage": (
        "Gerenciar documentos direcionadores",
        "GOVERNANCE",
        "Elaborar documentos direcionadores e suas revisões.",
    ),
    "governance.strategy.manage": (
        "Gerenciar estratégia e governança",
        "GOVERNANCE",
        "Gerenciar objetivos, decisões, riscos e instâncias de governança.",
    ),
    "governance.indicators.manage": ("Gerenciar indicadores", "GOVERNANCE", "Criar indicadores e medições."),
    "governance.changes.manage": ("Gerenciar mudanças", "GOVERNANCE", "Registrar e avaliar mudanças."),
    "governance.planning.monitor": (
        "Monitorar planejamento de TIC",
        "GOVERNANCE",
        "Consolidar e acompanhar a execução de PETI/PDTI.",
    ),
    "governance.supplier-evaluations.review": (
        "Revisar avaliações de fornecedores",
        "GOVERNANCE",
        "Revisar avaliações de fornecedores.",
    ),
    "governance.continuity.review": ("Revisar continuidade", "GOVERNANCE", "Revisar planos de continuidade."),
    "governance.guiding_documents.review": (
        "Revisar documentos direcionadores",
        "GOVERNANCE",
        "Revisar e aprovar documentos direcionadores.",
    ),
    "governance.indicators.review": ("Revisar indicadores", "GOVERNANCE", "Revisar medições."),
    "governance.changes.review": ("Revisar mudanças", "GOVERNANCE", "Decidir avaliações de mudança."),
    "management.tasks.manage": (
        "Gerenciar tarefas",
        "MANAGEMENT",
        "Criar, distribuir e reatribuir tarefas e configurar pools.",
    ),
    "operation.jobs.view": ("Consultar fila de processamento", "OPERATION", "Consultar trabalhos e erros."),
    "operation.contract-imports.view": (
        "Consultar importações contratuais",
        "OPERATION",
        "Consultar lotes de contratos.",
    ),
    "operation.audit.view": (
        "Consultar trilha de auditoria",
        "OPERATION",
        "Consultar a trilha de auditoria.",
    ),
    "operation.contract-imports.manage": (
        "Executar importações contratuais",
        "OPERATION",
        "Importar dados contratuais.",
    ),
    "operation.jobs.retry": ("Repetir trabalhos com erro", "OPERATION", "Reenfileirar trabalhos mortos."),
    "portfolio.processes.manage": ("Gerenciar processos", "PORTFOLIO", "Criar e alterar processos."),
    "portfolio.projects.manage": (
        "Gerenciar projetos",
        "PORTFOLIO",
        "Criar e administrar projetos no escopo autorizado.",
    ),
    "portfolio.services.manage": ("Gerenciar serviços", "PORTFOLIO", "Criar e alterar serviços."),
    "portfolio.topology.manage": ("Gerenciar topologia", "PORTFOLIO", "Alterar nós, escopos e relações."),
    "publication.pages.manage": (
        "Gerenciar páginas institucionais",
        "PUBLICATION",
        "Gerenciar páginas institucionais.",
    ),
    "publication.content.prepare": ("Preparar publicações", "PUBLICATION", "Preparar conteúdo público."),
    "publication.content.review": (
        "Revisar e publicar conteúdo",
        "PUBLICATION",
        "Aprovar e retirar publicações.",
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
    "settings.reference-data.manage": (
        "Gerenciar listas auxiliares",
        "SETTINGS",
        "Manter valores utilizados em campos de seleção.",
    ),
    "settings.units.manage": (
        "Gerenciar unidades organizacionais",
        "SETTINGS",
        "Manter a estrutura de unidades.",
    ),
}

ROLE_DEFINITIONS = {
    "ADMIN": (
        "Administrador",
        "Administração integral da aplicação.",
        [
            "compliance.access",
            "compliance.catalog.import",
            "compliance.external-audits.manage",
            "compliance.findings.manage",
            "compliance.programs.manage",
            "compliance.programs.review",
            "contracts.inspection.manage",
            "contracts.inspection.review",
            "contracts.records.manage",
            "contracts.suppliers.manage",
            "governance.changes.manage",
            "governance.changes.review",
            "governance.continuity.manage",
            "governance.continuity.review",
            "governance.guiding_documents.manage",
            "governance.guiding_documents.review",
            "governance.indicators.manage",
            "governance.indicators.review",
            "governance.planning.approve",
            "governance.planning.contribute",
            "governance.planning.manage",
            "governance.planning.monitor",
            "governance.strategy.manage",
            "governance.supplier-evaluations.manage",
            "governance.supplier-evaluations.review",
            "management.tasks.manage",
            "operation.audit.view",
            "operation.contract-imports.manage",
            "operation.contract-imports.view",
            "operation.jobs.retry",
            "operation.jobs.view",
            "portfolio.processes.manage",
            "portfolio.projects.manage",
            "portfolio.services.manage",
            "portfolio.topology.manage",
            "publication.content.prepare",
            "publication.content.review",
            "publication.pages.manage",
            "settings.integrations.manage",
            "settings.integrations.view",
            "settings.reference-data.manage",
            "settings.units.manage",
        ],
    ),
    "SERVICE_ARCHITECT": (
        "Arquiteto de serviços",
        "Mantém o catálogo técnico, a topologia e análises operacionais.",
        [
            "governance.changes.manage",
            "governance.continuity.manage",
            "governance.indicators.manage",
            "governance.indicators.review",
            "portfolio.processes.manage",
            "portfolio.services.manage",
            "portfolio.topology.manage",
        ],
    ),
    "AUDITOR": (
        "Auditor",
        "Consulta trilhas e evidências operacionais com independência da conformidade.",
        [
            "compliance.assurance.read",
            "operation.audit.view",
            "operation.contract-imports.view",
            "operation.jobs.view",
            "settings.integrations.view",
        ],
    ),
    "EDITOR": (
        "Editor",
        "Prepara conteúdo para publicação.",
        ["publication.content.prepare", "publication.pages.manage"],
    ),
    "CONTRACT_INSPECTOR": (
        "Fiscal de contrato",
        "Registra fiscalizações, instrumentos e medições contratuais.",
        [
            "contracts.inspection.manage",
            "contracts.inspection.review",
            "governance.indicators.manage",
            "governance.indicators.review",
        ],
    ),
    "COMPLIANCE_MANAGER": (
        "Gestor de conformidade",
        "Atua como segunda linha e coordena auditorias externas e achados.",
        [
            "compliance.access",
            "compliance.external-audits.manage",
            "compliance.findings.manage",
            "compliance.programs.review",
        ],
    ),
    "CONTRACT_MANAGER": (
        "Gestor de contrato",
        "Administra fornecedores, contratos, fiscalizações e importações contratuais.",
        [
            "contracts.inspection.manage",
            "contracts.inspection.review",
            "contracts.records.manage",
            "contracts.suppliers.manage",
            "governance.indicators.manage",
            "governance.indicators.review",
            "governance.supplier-evaluations.manage",
            "governance.supplier-evaluations.review",
            "operation.contract-imports.manage",
            "operation.contract-imports.view",
        ],
    ),
    "GOVERNANCE_MANAGER": (
        "Gestor de governança",
        "Coordena estratégia, governança e a primeira linha de conformidade.",
        [
            "compliance.access",
            "compliance.catalog.import",
            "compliance.findings.manage",
            "compliance.programs.manage",
            "governance.changes.manage",
            "governance.changes.review",
            "governance.continuity.manage",
            "governance.continuity.review",
            "governance.guiding_documents.manage",
            "governance.guiding_documents.review",
            "governance.indicators.manage",
            "governance.indicators.review",
            "governance.planning.approve",
            "governance.planning.contribute",
            "governance.planning.manage",
            "governance.planning.monitor",
            "governance.strategy.manage",
            "governance.supplier-evaluations.manage",
            "governance.supplier-evaluations.review",
        ],
    ),
    "VIEWER": ("Leitor", "Consulta dados no escopo atribuído.", ["compliance.access"]),
    "PUBLISHER": (
        "Publicador",
        "Revisa, publica e retira conteúdo do portal.",
        ["publication.content.review"],
    ),
}


def seed_access_catalog(apps, schema_editor):
    alias = schema_editor.connection.alias
    Capability = apps.get_model("core", "Capability")
    AccessRole = apps.get_model("core", "AccessRole")
    Capability.objects.using(alias).bulk_create(
        [
            Capability(code=code, name=name, category=category, description=description)
            for code, (name, category, description) in CAPABILITIES.items()
        ]
    )
    AccessRole.objects.using(alias).bulk_create(
        [
            AccessRole(code=code, name=name, description=description, active=True, protected=True)
            for code, (name, description, _) in ROLE_DEFINITIONS.items()
        ]
    )
    through = AccessRole.capabilities.through
    through.objects.using(alias).bulk_create(
        [
            through(accessrole_id=role, capability_id=capability)
            for role, (_, _, capabilities) in ROLE_DEFINITIONS.items()
            for capability in capabilities
        ]
    )


def remove_access_catalog(apps, schema_editor):
    alias = schema_editor.connection.alias
    AccessRole = apps.get_model("core", "AccessRole")
    Capability = apps.get_model("core", "Capability")
    AccessRole.objects.using(alias).filter(code__in=ROLE_DEFINITIONS).delete()
    Capability.objects.using(alias).filter(code__in=CAPABILITIES).delete()


class Migration(migrations.Migration):
    # Reversing the catalog traverses role references across the domain schema.
    dependencies = [
        ("core", "0001_initial"),
        ("governance", "0002_initial"),
    ]
    operations = [migrations.RunPython(seed_access_catalog, remove_access_catalog)]
