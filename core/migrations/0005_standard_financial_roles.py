"""Add opt-in financial roles without granting access to existing users."""

from django.db import migrations


ROLES = {
    "FINANCIAL_EXECUTOR": (
        "Financial executor",
        "Records commitments, obligations and their reversals. Does not record payments.",
        "governance.financial-execution",
    ),
    "PAYMENT_OFFICER": (
        "Payment officer",
        "Records payments and payment reversals. Does not record commitments or obligations.",
        "governance.payments",
    ),
}


def seed(apps, schema_editor):
    alias = schema_editor.connection.alias
    Role = apps.get_model("core", "AccessRole")
    Capability = apps.get_model("core", "Capability")
    Assignment = apps.get_model("core", "RoleAssignment")
    Rule = apps.get_model("core", "SegregationRule")
    through = Role.capabilities.through
    for code, (name, description, resource) in ROLES.items():
        role, created = Role.objects.using(alias).get_or_create(
            code=code,
            defaults={"name": name, "description": description, "protected": True, "active": True},
        )
        if not role.protected:
            raise RuntimeError(
                f"Custom role {code} already exists; resolve the code collision before migrating."
            )
        if not created:
            continue  # Preserve existing role customizations and assignments.
        for action in ("read", "create", "update"):
            permission = resource + "." + action
            label = "Financial execution" if code == "FINANCIAL_EXECUTOR" else "Payments"
            Capability.objects.using(alias).get_or_create(
                code=permission,
                defaults={
                    "name": f"{label} — {action.title()}",
                    "description": f"Explicit permission from {action.title()} to {label}.",
                    "category": "GOVERNANCE",
                },
            )
        for permission in (
            *(resource + "." + action for action in ("read", "create", "update")),
            "contracts.records.read",
            "contracts.inspection.read",
            "governance.budget.read",
        ):
            through.objects.using(alias).get_or_create(accessrole_id=code, capability_id=permission)

    for other, reason in (
        ("FINANCIAL_EXECUTOR", "Separate payment recording from financial execution."),
        ("CONTRACT_INSPECTOR", "Separate payment recording from contract inspection."),
    ):
        left, right = sorted((other, "PAYMENT_OFFICER"))
        existing = Rule.objects.using(alias).filter(role_a_id=left, role_b_id=right)
        if existing.exists():
            continue  # Keep an institution's existing rule, including an intentional deactivation.
        payers = (
            Assignment.objects.using(alias)
            .filter(role_id="PAYMENT_OFFICER", role__active=True)
            .values("user_id")
        )
        if (
            Assignment.objects.using(alias)
            .filter(user_id__in=payers, role_id=other, role__active=True)
            .exists()
        ):
            raise RuntimeError(f"Resolve existing PAYMENT_OFFICER / {other} assignments before migrating.")
        Rule.objects.using(alias).create(role_a_id=left, role_b_id=right, reason=reason, active=True)

    Role.objects.using(alias).filter(
        code="BUDGET_MANAGER",
        protected=True,
        name__in=(
            "Budget and finance manager",
            "Gestor de orçamento e finanças",
            "Gestor de presupuesto y finanzas",
        ),
    ).update(name="Budget manager")


class Migration(migrations.Migration):
    dependencies = [("core", "0004_mcp_enabled_by_default")]
    # Access configuration is retained on rollback, including assignments made after the upgrade.
    operations = [migrations.RunPython(seed, migrations.RunPython.noop)]
