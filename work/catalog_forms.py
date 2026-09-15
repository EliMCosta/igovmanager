"""Progressively enhanced project version and release selection."""

from copy import deepcopy

from django import forms
from django.utils.translation import gettext, gettext_lazy

from work.catalog_links import configuration_links, visible_releases, visible_versions


class CatalogLinksWidget(forms.Widget):
    template_name = "management/widgets/project_catalog_links.html"
    use_fieldset = True

    class Media:
        js = ("js/project-catalog-links.js",)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.items = []
        self.restricted = False

    def render(self, name, value, attrs=None, renderer=None):
        from django.template.loader import render_to_string

        return render_to_string(self.template_name, self.get_context(name, value, attrs))

    def value_from_datadict(self, data, files, name):
        if name + "_present" not in data:
            return None
        return [
            {"version": value, "releases": data.getlist(name + "_releases_" + value)}
            for value in data.getlist(name + "_versions")
        ]

    def id_for_label(self, id_):
        return ""

    def get_context(self, name, value, attrs):
        context = super().get_context(name, value, attrs)
        selected = {str(row["version"]): {str(pk) for pk in row.get("releases", [])} for row in (value or [])}
        items = deepcopy(self.items)
        for item in items:
            item["selected"] = item["item_only"]
            for version in item["versions"]:
                version["selected"] = version["id"] in selected
                item["selected"] |= version["selected"]
                for release in version["releases"]:
                    release["selected"] = release["id"] in selected.get(version["id"], set())
        context["widget"].update(items=items, restricted=self.restricted)
        return context


class CatalogLinksField(forms.Field):
    widget = CatalogLinksWidget

    def __init__(self, **kwargs):
        super().__init__(required=False, label=gettext_lazy("Project contributions"), **kwargs)

    def clean(self, value):
        # IDs and cross-record validity are rechecked inside the save transaction.
        return value


def configure_catalog_field(form, actor):
    from .catalog_links import module_enabled

    for kind in ("products", "services"):
        if not module_enabled(kind):
            form.fields[kind].queryset = form.fields[kind].queryset.none()
    field = form.fields["version_links"]
    versions = visible_versions(actor).select_related("product", "service").order_by("label", "pk")
    releases = visible_releases(actor).prefetch_related("items").order_by("code", "pk")
    release_choices = {}
    for release in releases:
        for item in release.items.all():
            release_choices.setdefault(item.version_id, []).append(
                {
                    "id": str(release.pk),
                    "label": str(release),
                    "state": release.get_state_display(),
                }
            )
    by_item = {}
    for version in versions:
        if version.target_field not in {"product", "service"}:
            continue
        key = (version.target_field + "s", str(version.target.pk))
        by_item.setdefault(key, []).append(
            {
                "id": str(version.pk),
                "label": version.label,
                "state": version.get_state_display(),
                "releases": release_choices.get(version.pk, []),
            }
        )
    project = form.instance
    existing = not project._state.adding
    linked = {
        kind: set(str(pk) for pk in getattr(project, kind).values_list("pk", flat=True))
        if existing
        else {str(pk) for pk in form.initial.get(kind, ())}
        for kind in ("products", "services")
    }
    contributed = {
        kind: set(
            str(pk) for pk in project.version_links.values_list("version__" + kind[:-1] + "_id", flat=True)
        )
        if existing
        else set()
        for kind in ("products", "services")
    }
    field.widget.items = [
        {
            "id": str(item.pk),
            "kind": kind,
            "item_only": (
                str(item.pk)
                in (forms.SelectMultiple().value_from_datadict(form.data, {}, "version_links_" + kind) or [])
                if form.is_bound
                else str(item.pk) in linked[kind] - contributed[kind]
            ),
            "label": item.name,
            "owner": item.owner.get_full_name() or item.owner.username if item.owner else gettext("No owner"),
            "versions": by_item.get((kind, str(item.pk)), []),
        }
        for kind in ("products", "services")
        for item in form.fields[kind].queryset
    ]
    project = form.instance
    if project and not project._state.adding:
        links = configuration_links(project, actor)
        # Other catalog contribution types remain managed from their own modules.
        editable_ids = {version["id"] for item in field.widget.items for version in item["versions"]}
        form.initial["version_links"] = [row for row in links if row["version"] in editable_ids]
        from .release_models import ProjectReleaseLink

        field.widget.restricted = (
            project.version_links.exclude(version_id__in=editable_ids).exists()
            or ProjectReleaseLink.objects.filter(contribution__project=project)
            .exclude(item__release__in=visible_releases(actor))
            .exists()
        )
