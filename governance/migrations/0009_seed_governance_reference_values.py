from django.db import migrations


VALUES = {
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
    "RISK_CATEGORY": [
        ("STRATEGIC", "Estratégico"),
        ("OPERATIONAL", "Operacional"),
        ("SECURITY", "Segurança da informação"),
        ("COMPLIANCE", "Conformidade"),
        ("SUPPLIER", "Fornecedor"),
        ("CONTINUITY", "Continuidade"),
    ],
    "CHANGE_TYPE": [
        ("STANDARD", "Padrão"),
        ("NORMAL", "Normal"),
        ("EMERGENCY", "Emergencial"),
    ],
    "DECISION_BODY": [
        ("ICT_GOVERNANCE_COMMITTEE", "Comitê de Governança de TIC"),
        ("CAB", "Comitê Consultivo de Mudanças"),
        ("EXECUTIVE_MANAGEMENT", "Alta administração"),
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
    "OBLIGATION_FREQUENCY": [
        ("ONCE", "Única"),
        ("MONTHLY", "Mensal"),
        ("QUARTERLY", "Trimestral"),
        ("SEMIANNUAL", "Semestral"),
        ("ANNUAL", "Anual"),
    ],
}


def seed_values(apps, schema_editor):
    ReferenceValue = apps.get_model("governance", "ReferenceValue")
    rows = []
    for kind, entries in VALUES.items():
        for order, (code, label) in enumerate(entries, start=1):
            rows.append(
                ReferenceValue(
                    kind=kind,
                    code=code,
                    label=label,
                    sort_order=order * 10,
                    active=True,
                )
            )
    ReferenceValue.objects.bulk_create(rows, ignore_conflicts=True)


def remove_seeded_values(apps, schema_editor):
    ReferenceValue = apps.get_model("governance", "ReferenceValue")
    for kind, entries in VALUES.items():
        ReferenceValue.objects.filter(kind=kind, code__in=[code for code, _ in entries]).delete()


class Migration(migrations.Migration):
    dependencies = [("governance", "0008_alter_contractassignment_role_governanceobjective_and_more")]

    operations = [migrations.RunPython(seed_values, remove_seeded_values)]
