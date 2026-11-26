"""Permission-scoped portfolio references shared by their consumers."""

from core.permissions import authorized_queryset

PORTFOLIO_FIELDS = (
    "products",
    "applications",
    "configuration_items",
    "product",
    "application",
    "configuration_item",
)


class PortfolioReferencesMixin:
    portfolio_fields = PORTFOLIO_FIELDS

    def _scope_portfolio_field(self, name, queryset, user):
        return authorized_queryset(queryset, user)

    def get_fields(self):
        fields = super().get_fields()
        request = self.context.get("request")
        for name in self.portfolio_fields:
            field = fields.get(name)
            relation = getattr(field, "child_relation", field)
            if relation is not None and getattr(relation, "queryset", None) is not None:
                relation.queryset = (
                    self._scope_portfolio_field(name, relation.queryset, request.user)
                    if request and request.user.is_authenticated
                    else relation.queryset.none()
                )
        return fields

    def to_internal_value(self, data):
        from django.utils.translation import gettext
        from rest_framework import exceptions

        attrs = super().to_internal_value(data)
        if self.instance is None or not hasattr(self.instance, "_meta"):
            return attrs
        request = self.context.get("request")
        user = getattr(request, "user", None)
        for name in self.portfolio_fields:
            field = self.fields.get(name)
            if field is None or field.read_only:
                continue
            model_field = self.instance._meta.get_field(name)
            if model_field.many_to_many:
                continue
            current_id = getattr(self.instance, f"{name}_id", None)
            if current_id is None:
                continue
            is_visible = (
                user is not None
                and user.is_authenticated
                and self._scope_portfolio_field(
                    name, model_field.related_model.objects.filter(pk=current_id), user
                ).exists()
            )
            if not is_visible:
                if name in attrs and attrs[name] is not None and attrs[name].pk != current_id:
                    raise exceptions.PermissionDenied(gettext("The linked item is out of your scope."))
                if name not in attrs or attrs[name] is None:
                    attrs[name] = getattr(self.instance, name)
        return attrs

    def update(self, instance, validated_data):
        from governance.services.portfolio import preserve_hidden_portfolio_links

        querysets = {
            name: field.child_relation.queryset
            for name in self.portfolio_fields
            if (field := self.fields.get(name)) is not None and hasattr(field, "child_relation")
        }
        preserve_hidden_portfolio_links(instance, validated_data, querysets)
        return super().update(instance, validated_data)

    def to_representation(self, instance):
        data = super().to_representation(instance)
        request = self.context.get("request")
        for name in self.portfolio_fields:
            if name not in data:
                continue
            field = instance._meta.get_field(name)
            related = getattr(instance, name)
            if field.many_to_many:
                data[name] = self._visible_ids(instance, name, request) if request else []
            elif related is not None and (
                request is None
                or not self._scope_portfolio_field(
                    name, field.related_model.objects.filter(pk=related.pk), request.user
                ).exists()
            ):
                data[name] = None
        return data

    def _visible_ids(self, instance, name, request):
        related = getattr(instance, name)
        if name not in getattr(instance, "_prefetched_objects_cache", {}):
            return [
                str(pk)
                for pk in self._scope_portfolio_field(name, related.all(), request.user).values_list(
                    "pk", flat=True
                )
            ]
        # Prefetched rows of a list page are scoped together in one query.
        from rest_framework.serializers import ListSerializer

        cache = self.context.setdefault("_portfolio_scope", {})
        key = (type(instance), name)
        if key not in cache:
            rows = self.parent.instance if isinstance(self.parent, ListSerializer) else [instance]
            ids = {item.pk for row in rows for item in getattr(row, name).all()}
            cache[key] = set(
                self._scope_portfolio_field(
                    name, related.model.objects.filter(pk__in=ids), request.user
                ).values_list("pk", flat=True)
            )
        return [str(item.pk) for item in related.all() if item.pk in cache[key]]


class CatalogueVersionsMixin:
    def get_fields(self):
        from rest_framework import serializers

        fields = super().get_fields()
        fields["version_summary"] = serializers.SerializerMethodField()
        return fields

    def get_version_summary(self, instance) -> dict:
        from governance.release_api import scoped
        from governance.release_models import DeploymentState, ItemVersion

        request = self.context.get("request")
        if not request:
            return {"versions": [], "deployments": []}
        field = {
            "product": "product",
            "service": "service",
            "application": "application",
            "configurationitem": "configuration_item",
        }[instance._meta.model_name]
        from rest_framework.serializers import ListSerializer

        # A list page loads the versions and deployments of all its rows in two queries.
        cache = self.context.setdefault("_version_summary", {})
        if instance.pk not in cache:
            rows = self.parent.instance if isinstance(self.parent, ListSerializer) else [instance]
            ids = [row.pk for row in rows]
            cache.update({pk: ([], []) for pk in ids})
            for version in scoped(request.user, ItemVersion).filter(**{f"{field}_id__in": ids}):
                cache[getattr(version, f"{field}_id")][0].append(version)
            deployments = (
                scoped(request.user, DeploymentState)
                .filter(**{f"{field}_id__in": ids})
                .select_related("target_environment")
            )
            for row in deployments:
                cache[getattr(row, f"{field}_id")][1].append(row)
        versions, deployments = cache[instance.pk]
        return {
            "versions": [{"id": str(v.pk), "label": v.label, "state": v.state} for v in versions],
            "deployments": [
                {
                    "destination": str(row.target_environment),
                    "installed": str(row.installed_id) if row.installed_id else None,
                    "available": str(row.available_id) if row.available_id else None,
                    "confirmed_at": row.confirmed_at,
                }
                for row in deployments
            ],
        }
