from django.db.models import Q


def people(queryset, keep=()):
    """Users a picker or request offers: not technical accounts, except the ``keep`` pks (a record's current value)."""
    keep = [pk for pk in keep if pk]
    return queryset.exclude(Q(identity_metadata__technical_account=True) & ~Q(pk__in=keep))
