from datetime import date, timedelta

from django.db import migrations


REFERENCE_VALUES = {
    "CHANGE_TYPE": [("STANDARD", "Padrão"), ("NORMAL", "Normal"), ("EMERGENCY", "Emergencial")],
    "CONTINUITY_STRATEGY": [
        ("REDUNDANCY", "Redundância"),
        ("FAILOVER", "Failover"),
        ("RESTORE", "Restauração"),
        ("MANUAL_WORKAROUND", "Contingência manual"),
    ],
    "EXERCISE_TYPE": [
        ("TABLETOP", "Exercício de mesa"),
        ("TECHNICAL", "Teste técnico"),
        ("FULL", "Simulação completa"),
    ],
    "INDICATOR_UNIT": [
        ("PERCENT", "%"),
        ("HOURS", "horas"),
        ("MINUTES", "minutos"),
        ("DAYS", "dias"),
        ("CURRENCY", "R$"),
        ("COUNT", "quantidade"),
        ("SCORE", "pontos"),
    ],
    "OBLIGATION_FREQUENCY": [
        ("ONCE", "Única"),
        ("MONTHLY", "Mensal"),
        ("QUARTERLY", "Trimestral"),
        ("SEMIANNUAL", "Semestral"),
        ("ANNUAL", "Anual"),
    ],
    "PROCESS_CATEGORY": [("GOVERNANCE", "Governança"), ("MANAGEMENT", "Gestão"), ("OPERATION", "Operação")],
    "RISK_CATEGORY": [
        ("STRATEGIC", "Estratégico"),
        ("OPERATIONAL", "Operacional"),
        ("SECURITY", "Segurança da informação"),
        ("COMPLIANCE", "Conformidade"),
        ("SUPPLIER", "Fornecedor"),
        ("CONTINUITY", "Continuidade"),
    ],
    "SERVICE_CATEGORY": [
        ("PUBLIC", "Serviço ao público"),
        ("INTERNAL", "Serviço interno"),
        ("SHARED", "Serviço compartilhado"),
    ],
    "SUPPLIER_CATEGORY": [
        ("STRATEGIC", "Estratégico"),
        ("OPERATIONAL", "Operacional"),
        ("COMMODITY", "Commodity"),
    ],
}

GOVERNANCE_BODIES = {
    "CAB": "Comitê Consultivo de Mudanças",
    "EXECUTIVE_MANAGEMENT": "Alta administração",
    "ICT_GOVERNANCE_COMMITTEE": "Comitê de Governança de TIC",
}


def seed_initial_data(apps, schema_editor):
    alias = schema_editor.connection.alias
    ReferenceValue = apps.get_model("governance", "ReferenceValue")
    GovernanceBody = apps.get_model("governance", "GovernanceBody")
    PlanningTemplate = apps.get_model("governance", "PlanningTemplate")
    RiskPolicy = apps.get_model("governance", "RiskPolicy")
    RiskManagementProgram = apps.get_model("governance", "RiskManagementProgram")
    ReferenceValue.objects.using(alias).bulk_create(
        [
            ReferenceValue(kind=kind, code=code, label=label, sort_order=order * 10, active=True)
            for kind, entries in REFERENCE_VALUES.items()
            for order, (code, label) in enumerate(entries, start=1)
        ]
    )
    GovernanceBody.objects.using(alias).bulk_create(
        [
            GovernanceBody(code=code, name=name, mandate=f"Instância decisória migrada: {name}.", active=True)
            for code, name in GOVERNANCE_BODIES.items()
        ]
    )
    PlanningTemplate.objects.using(alias).create(
        code="SISP",
        name="SISP — PETI/PDTI",
        description=(
            "Modelo estruturado em preparação, diagnóstico e planejamento, "
            "com revisão anual e vigência mínima de dois anos para o PDTI."
        ),
        active=True,
        is_default=True,
        minimum_pdti_months=24,
        maximum_review_interval_months=12,
    )
    today = date.today()
    RiskPolicy.objects.using(alias).create(
        version=1,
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
    RiskManagementProgram.objects.using(alias).create(code="RISCOS-TI")


def remove_initial_data(apps, schema_editor):
    alias = schema_editor.connection.alias
    ReferenceValue = apps.get_model("governance", "ReferenceValue")
    for kind, entries in REFERENCE_VALUES.items():
        ReferenceValue.objects.using(alias).filter(kind=kind, code__in=[code for code, _ in entries]).delete()
    apps.get_model("governance", "GovernanceBody").objects.using(alias).filter(
        code__in=GOVERNANCE_BODIES
    ).delete()
    apps.get_model("governance", "PlanningTemplate").objects.using(alias).filter(code="SISP").delete()
    apps.get_model("governance", "RiskPolicy").objects.using(alias).filter(version=1).delete()
    apps.get_model("governance", "RiskManagementProgram").objects.using(alias).filter(
        code="RISCOS-TI"
    ).delete()


def protect_snapshots(apps, schema_editor):
    if schema_editor.connection.vendor != "postgresql":
        return
    schema_editor.execute("""
        CREATE OR REPLACE FUNCTION govtic_protect_published_snapshot()
        RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            IF TG_OP = 'DELETE' THEN
                RAISE EXCEPTION 'published snapshots are append-only';
            END IF;
            IF (to_jsonb(NEW) - 'withdrawn_at') IS DISTINCT FROM
               (to_jsonb(OLD) - 'withdrawn_at') THEN
                RAISE EXCEPTION 'published snapshot contents are immutable';
            END IF;
            RETURN NEW;
        END;
        $$
    """)
    schema_editor.execute("""
        CREATE TRIGGER govtic_snapshot_immutable
        BEFORE UPDATE OR DELETE ON governance_publishedsnapshot
        FOR EACH ROW EXECUTE FUNCTION govtic_protect_published_snapshot()
    """)


def unprotect_snapshots(apps, schema_editor):
    if schema_editor.connection.vendor != "postgresql":
        return
    with schema_editor.connection.cursor() as cursor:
        cursor.execute("DROP TRIGGER IF EXISTS govtic_snapshot_immutable ON governance_publishedsnapshot")
        cursor.execute("DROP FUNCTION IF EXISTS govtic_protect_published_snapshot()")


class Migration(migrations.Migration):
    dependencies = [("governance", "0002_initial")]
    operations = [
        migrations.RunPython(seed_initial_data, remove_initial_data),
        migrations.RunPython(protect_snapshots, unprotect_snapshots),
    ]
