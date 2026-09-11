from uuid import UUID

from governance.models import Application, ConfigurationItem, Product, Service


def resolve_portfolio_record(object_type, object_id):
    """Resolve old service identifiers without changing immutable event payloads."""
    models = {
        "governance.service": (Service, Application, ConfigurationItem),
        "governance.product": (Product,),
        "governance.application": (Application,),
        "governance.configurationitem": (ConfigurationItem,),
    }.get(object_type, ())
    if not models:
        return None
    try:
        identifier = UUID(str(object_id))
    except (ValueError, TypeError, AttributeError):
        return None
    for model in models:
        record = model.objects.filter(pk=identifier).first()
        if record is not None:
            return record
    return None


def preserve_hidden_portfolio_links(instance, values, querysets):
    """Keep existing links an editor cannot see when replacing visible selections."""
    if instance is None or instance._state.adding:
        return
    for name in ("products", "applications", "configuration_items"):
        if name in values and name in querysets:
            hidden = getattr(instance, name).exclude(pk__in=querysets[name].values("pk"))
            values[name] = [*values[name], *hidden]
