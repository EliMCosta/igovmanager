from django.db.migrations.operations.special import SeparateDatabaseAndState


class AlterPresentationMetadata(SeparateDatabaseAndState):
    """Apply translated labels together, rendering the historical model registry once."""

    def state_forwards(self, app_label, state):
        # Each ordinary AlterField renders all related models when a registry is
        # cached. These operations only change presentation metadata, so defer
        # that rendering until all the labels have been applied.
        state.is_delayed = True
        state.clear_delayed_apps_cache()
        super().state_forwards(app_label, state)


def verify_money_downgrade(apps, schema_editor):
    """Reject a downgrade that would round amounts or relabel their currency."""
    from decimal import Decimal

    from core.fields import MoneyField

    alias = schema_editor.connection.alias
    has_values = False
    for model in apps.get_models():
        for field in model._meta.local_fields:
            if not isinstance(field, MoneyField):
                continue
            for amount in (
                model.objects.using(alias)
                .exclude(**{f"{field.name}__isnull": True})
                .values_list(field.name, flat=True)
                .iterator()
            ):
                has_values = True
                if amount != amount.quantize(Decimal("0.01")):
                    raise RuntimeError(
                        "Cannot downgrade: monetary amounts require more than two decimal places."
                    )
    profile = apps.get_model("governance", "GovernanceSettings")
    if has_values and any(field.name == "currency" for field in profile._meta.fields):
        if profile.objects.using(alias).exclude(currency="BRL").exists():
            raise RuntimeError("Cannot downgrade: recorded monetary amounts use a currency other than BRL.")


def verify_tax_downgrade(apps, schema_editor):
    from django.core.exceptions import ValidationError

    from governance.models import validate_cnpj

    suppliers = apps.get_model("governance", "Supplier")
    for supplier in suppliers.objects.using(schema_editor.connection.alias).exclude(tax_id="").iterator():
        if supplier.tax_country != "BR":
            raise RuntimeError("Cannot downgrade: non-Brazilian tax identifiers have been recorded.")
        if len(supplier.tax_id) != 14 or not supplier.tax_id.isascii() or not supplier.tax_id.isdigit():
            raise RuntimeError("Cannot downgrade: tax identifiers cannot be represented as CNPJ.")
        try:
            validate_cnpj(supplier.tax_id)
        except ValidationError as exc:
            raise RuntimeError("Cannot downgrade: tax identifiers cannot be represented as CNPJ.") from exc
