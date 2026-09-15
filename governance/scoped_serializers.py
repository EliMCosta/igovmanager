"""Scope serializer choices and representations using domain querysets."""


def scope_relation_fields(fields, actor, related):
    for field in fields.values():
        relation = getattr(field, "child_relation", field)
        if getattr(relation, "queryset", None) is not None:
            relation.queryset = (
                related(actor, relation.queryset.model)
                if actor and actor.is_authenticated
                else relation.queryset.none()
            )
    return fields


def redact_relations(data, instance, actor, related):
    hidden = False
    for field in instance._meta.get_fields():
        if not field.is_relation or field.name not in data:
            continue
        permitted = related(actor, field.related_model)
        if field.many_to_many:
            manager = getattr(instance, field.name)
            ids = list(manager.values_list("pk", flat=True))
            allowed = set(permitted.filter(pk__in=ids).values_list("pk", flat=True))
            hidden |= bool(set(ids) - allowed)
            data[field.name] = [str(pk) for pk in ids if pk in allowed]
        else:
            pk = getattr(instance, field.attname)
            if pk is not None and not permitted.filter(pk=pk).exists():
                data[field.name] = None
                hidden = True
    return hidden
