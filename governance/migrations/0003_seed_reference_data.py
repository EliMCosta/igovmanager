from datetime import date, timedelta

from django.db import migrations

# Selection lists: kind -> [(code, label, sort order[, expense nature prefix])].
REFERENCE_VALUES = {
    "CHANGE_TYPE": [("STANDARD", "Padrão", 10), ("NORMAL", "Normal", 20), ("EMERGENCY", "Emergencial", 30)],
    "CONTINUITY_STRATEGY": [
        ("REDUNDANCY", "Redundância", 10),
        ("FAILOVER", "Failover", 20),
        ("RESTORE", "Restauração", 30),
        ("MANUAL_WORKAROUND", "Contingência manual", 40),
    ],
    "EXPENDITURE_CLASS": [
        ("OPEX", "Custeio (OPEX)", 10, "3"),
        ("CAPEX", "Investimento (CAPEX)", 20, "4"),
    ],
    "EXERCISE_TYPE": [
        ("TABLETOP", "Exercício de mesa", 10),
        ("TECHNICAL", "Teste técnico", 20),
        ("FULL", "Simulação completa", 30),
    ],
    "INDICATOR_UNIT": [
        ("PERCENT", "%", 10),
        ("HOURS", "horas", 20),
        ("MINUTES", "minutos", 30),
        ("DAYS", "dias", 40),
        ("CURRENCY", "R$", 50),
        ("COUNT", "quantidade", 60),
        ("SCORE", "pontos", 70),
    ],
    "INITIATIVE_TYPE": [
        ("INFRASTRUCTURE_CLOUD", "Infraestrutura, datacenter e nuvem", 10),
        ("SECURITY_COMPLIANCE", "Segurança, privacidade e conformidade", 20),
        ("IDENTITY_ACCESS", "Gestão de identidades e acessos", 30),
        ("INTEGRATION_AUTOMATION", "Integração de sistemas e automação", 40),
        ("DIGITAL_SERVICES", "Serviços digitais e sistemas", 50),
        ("DATA_AI", "Dados e inteligência artificial", 60),
        ("SUSTAINING", "Sustentação e evolução", 70),
    ],
    "OBLIGATION_FREQUENCY": [
        ("ONCE", "Única", 10),
        ("MONTHLY", "Mensal", 20),
        ("QUARTERLY", "Trimestral", 30),
        ("SEMIANNUAL", "Semestral", 40),
        ("ANNUAL", "Anual", 50),
    ],
    "PROCESS_CATEGORY": [
        ("GOVERNANCE", "Governança", 10),
        ("MANAGEMENT", "Gestão", 20),
        ("OPERATION", "Operação", 30),
    ],
    "RISK_CATEGORY": [
        ("STRATEGIC", "Estratégico", 10),
        ("OPERATIONAL", "Operacional", 20),
        ("SECURITY", "Segurança da informação", 30),
        ("COMPLIANCE", "Conformidade", 40),
        ("SUPPLIER", "Fornecedor", 50),
        ("CONTINUITY", "Continuidade", 60),
    ],
    "SERVICE_CATEGORY": [
        ("PUBLIC", "Serviço ao público", 10),
        ("INTERNAL", "Serviço interno", 20),
        ("SHARED", "Serviço compartilhado", 30),
    ],
    "SUPPLIER_CATEGORY": [
        ("STRATEGIC", "Estratégico", 10),
        ("OPERATIONAL", "Operacional", 20),
        ("COMMODITY", "Commodity", 30),
    ],
    "TRAINING_TRACK": [
        ("DEVOPS", "DevOps e SRE", 10),
        ("CLOUD", "Computação em nuvem", 20),
        ("DATA_AI", "Dados, IA e engenharia de dados", 30),
        ("SECURITY", "Segurança da informação", 40),
        ("ARCHITECTURE", "Arquitetura e integração", 50),
        ("IT_GOVERNANCE", "Gestão e governança de TI", 60),
    ],
}

# Governance body code -> (name, mandate).
GOVERNANCE_BODIES = {
    "CAB": ("Comitê Consultivo de Mudanças", "Instância decisória migrada: Comitê Consultivo de Mudanças."),
    "EXECUTIVE_MANAGEMENT": ("Alta administração", "Instância decisória migrada: Alta administração."),
    "ICT_GOVERNANCE_COMMITTEE": (
        "Comitê de Governança de TIC",
        "Instância decisória migrada: Comitê de Governança de TIC.",
    ),
}

# Acquisition catalog import profile name -> CSV mapping.
ACQUISITION_IMPORT_PROFILES = {
    "CATMAT": {
        "encoding": "utf-8-sig",
        "delimiter": ";",
        "metadata": ["codigoNcm", "aplicaMargemPreferencia", "dataHoraAtualizacao"],
        "levels": [
            {"label": "Group", "code": "codigoGrupo", "name": "nomeGrupo"},
            {"label": "Class", "code": "codigoClasse", "name": "nomeClasse"},
            {"label": "PDM", "code": "codigoPdm", "name": "nomePdm"},
        ],
        "selectable_default": True,
        "code": "codigoItem",
        "description": "descricaoItem",
        "nature_default": "GOODS",
    },
    "CATSER": {
        "encoding": "utf-8-sig",
        "delimiter": ";",
        "metadata": [],
        "levels": [
            {"label": "Group", "code": "codigoGrupo", "name": "nomeGrupo"},
            {"label": "Class", "code": "codigoClasse", "name": "nomeClasse", "strip_decimal_zero": True},
        ],
        "selectable_default": True,
        "code": "codigoServico",
        "description": "nomeServico",
        "nature_default": "SERVICES",
        "status": "statusServico",
        "status_values": {"True": True, "False": False},
    },
    "Generic CSV": {
        "encoding": "utf-8-sig",
        "delimiter": ";",
        "metadata": [],
        "levels": [
            {"label": "Level 1", "code": "level_1_code", "name": "level_1_name"},
            {"label": "Level 2", "code": "level_2_code", "name": "level_2_name"},
            {"label": "Level 3", "code": "level_3_code", "name": "level_3_name"},
            {"label": "Level 4", "code": "level_4_code", "name": "level_4_name"},
            {"label": "Level 5", "code": "level_5_code", "name": "level_5_name"},
            {"label": "Level 6", "code": "level_6_code", "name": "level_6_name"},
            {"label": "Level 7", "code": "level_7_code", "name": "level_7_name"},
            {"label": "Level 8", "code": "level_8_code", "name": "level_8_name"},
            {"label": "Level 9", "code": "level_9_code", "name": "level_9_name"},
            {"label": "Level 10", "code": "level_10_code", "name": "level_10_name"},
        ],
        "selectable_default": True,
        "code": "code",
        "description": "description",
        "nature": "nature",
        "status": "active",
        "status_values": {"true": True, "false": False},
    },
}


def seed(apps, schema_editor):
    alias = schema_editor.connection.alias
    ReferenceValue = apps.get_model("governance", "ReferenceValue")
    GovernanceBody = apps.get_model("governance", "GovernanceBody")
    AcquisitionImportProfile = apps.get_model("governance", "AcquisitionImportProfile")
    ReferenceValue.objects.using(alias).bulk_create(
        ReferenceValue(
            kind=kind,
            code=code,
            label=label,
            sort_order=order,
            match_prefix=prefix[0] if prefix else "",
            active=True,
        )
        for kind, entries in REFERENCE_VALUES.items()
        for code, label, order, *prefix in entries
    )
    # The change advisory board deliberates on normal changes.
    GovernanceBody.objects.using(alias).bulk_create(
        GovernanceBody(code=code, name=name, mandate=mandate, active=True, change_authority=code == "CAB")
        for code, (name, mandate) in GOVERNANCE_BODIES.items()
    )
    AcquisitionImportProfile.objects.using(alias).bulk_create(
        AcquisitionImportProfile(name=name, mapping=mapping)
        for name, mapping in ACQUISITION_IMPORT_PROFILES.items()
    )
    apps.get_model("governance", "PlanningTemplate").objects.using(alias).create(
        code="STANDARD",
        name="Standard IT planning",
        description=(
            "Modelo estruturado em preparação, diagnóstico e planejamento, "
            "com revisão anual e vigência mínima de dois anos para o plano tático de TI."
        ),
        active=True,
        is_default=True,
        maximum_review_interval_months=12,
        require_solution_appraisal=False,
    )
    today = date.today()
    apps.get_model("governance", "RiskPolicy").objects.using(alias).create(
        version=1,
        semver="0.0.1",
        state="APPROVED",
        medium_threshold=6,
        high_threshold=12,
        critical_threshold=20,
        appetite_limit=6,
        tolerance_limit=12,
        escalation_threshold=12,
        effective_from=today,
        next_review=today + timedelta(days=365),
        notes="Política inicial migrada da matriz de risco existente.",
    )
    apps.get_model("governance", "RiskManagementProgram").objects.using(alias).create(
        code="RISCOS-TI", name="Programa Institucional de Gestão de Riscos de TI"
    )


class Migration(migrations.Migration):
    dependencies = [("governance", "0002_initial")]
    operations = [migrations.RunPython(seed, migrations.RunPython.noop)]
