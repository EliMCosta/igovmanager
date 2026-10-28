from __future__ import annotations

import json
import os

import pytest
from django import forms
from django.core.management import call_command
from django.template.loader import render_to_string
from django.test import override_settings

from core.form_presentation import field_presentation, form_layout
from tests.support.frontend import Elements as Elements
from tests.support.frontend import ReviewForm as ReviewForm
from tests.support.frontend import assert_references_resolve as assert_references_resolve
from tests.support.frontend import review_form as review_form
from tests.support.paths import REPO_ROOT as REPO_ROOT


@pytest.mark.parametrize("with_options", [False, True])
def test_filter_forms_keep_one_native_submit_for_search_and_optional_choices(with_options):
    controls = [{"id": "filter-q", "name": "q", "type": "search", "label": "Search"}]
    if with_options:
        controls.append(
            {
                "id": "filter-kind",
                "name": "kind",
                "type": "select",
                "label": "Type",
                "choices": [("SERVICE", "Service")],
                "empty_label": "All",
            }
        )
    html = render_to_string("management/_list_filters.html", {"filter_controls": controls})
    elements = Elements(html).elements
    submits = [attrs for tag, attrs in elements if tag == "button" and attrs.get("type") == "submit"]
    assert len(submits) == 1  # Search-only lists must also work without JavaScript.
    assert "filter-apply" in submits[0]["class"].split()
    assert sum(tag == "details" for tag, _attrs in elements) == int(with_options)
    assert_references_resolve(html)


@pytest.mark.parametrize("multiple", [True, False])
@pytest.mark.parametrize("prefix", [None, "review"])
def test_form_errors_help_choices_and_picker_references(multiple, prefix):
    form = review_form(multiple=multiple, prefix=prefix)
    html = render_to_string("management/_form_errors.html", {"form": form})
    html += "".join(
        render_to_string("management/_form_field.html", {"form": form, "field": field}) for field in form
    )
    assert_references_resolve(html)
    assert f'id="{form["control"].auto_id}"' in html
    assert "data-control-picker" in html
    assert '<fieldset class="form-choice-group"' in html
    assert 'aria-invalid="true"' in html
    assert 'class="ui-input"' in html


@pytest.mark.parametrize("prefix", [None, "review"])
def test_contextual_sections_preserve_fields_values_and_error_references(prefix):
    class ContextForm(forms.Form):
        layout_sections = (
            {"title": "Identification", "fields": ("reference", "title", "removed")},
            {"title": "Optional", "fields": ("url", "amount"), "secondary": True},
        )
        field_presentation = {"reference": {"size": "medium"}, "title": {"size": "wide"}}
        token = forms.CharField(widget=forms.HiddenInput)
        reference = forms.CharField(max_length=60)
        title = forms.CharField()
        url = forms.URLField(required=False, help_text="Use HTTPS.")
        amount = forms.IntegerField(required=False)
        added = forms.CharField(required=False)

    form = ContextForm(prefix=prefix, initial={"token": "keep", "amount": 0})
    form.fields["reference"].description = "A reference shared with the originating system."
    form.field_presentation["reference"]["guidance"] = "disclosure"
    layout = form_layout(form)
    assert layout["sections"][1]["open"] is True  # Zero is a saved value.
    assert [f.name for s in layout["sections"] for f in s["fields"]] == [
        "reference",
        "title",
        "url",
        "amount",
        "added",
    ]
    html = render_to_string("management/_form_fields.html", {"form": form})
    assert_references_resolve(html)
    assert html.count(f'id="{form["token"].auto_id}"') == 1
    assert 'value="keep"' in html
    assert '<details class="field-guidance">' in html
    assert f"{form['reference'].auto_id}_description" in html
    assert field_presentation(form["amount"])["size"] == "compact"

    data = {
        form.add_prefix("token"): "keep",
        form.add_prefix("reference"): "REF",
        form.add_prefix("title"): "Title",
        form.add_prefix("url"): "invalid",
    }
    bound = ContextForm(data=data, prefix=prefix)
    assert not bound.is_valid()
    assert form_layout(bound)["sections"][1]["open"] is True
    html = render_to_string("management/_form_fields.html", {"form": bound})
    assert_references_resolve(html)
    assert '<details class="form-section" open>' in html
    assert f'href="#{bound["url"].id_for_label}"' in html


def test_required_sections_never_collapse_and_bad_presentation_fails_clearly():
    class RequiredForm(forms.Form):
        layout_sections = ({"title": "Required", "fields": ("title",), "secondary": True},)
        title = forms.CharField()

    form = RequiredForm()
    assert not form_layout(form)["sections"][0]["secondary"]
    form.layout_sections *= 2
    with pytest.raises(ValueError, match="multiple form sections"):
        form_layout(form)
    form.field_presentation = {"title": {"size": "unknown"}}
    with pytest.raises(ValueError, match="Invalid field presentation"):
        field_presentation(form["title"])


def test_release_collection_preserves_hashes_and_supports_older_source_mtimes(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    css = source / "app.css"
    font = source / "font.woff2"
    css.write_text('@font-face { src: url("font.woff2"); }')
    font.write_bytes(b"font-v1")
    target = tmp_path / "collected"
    storages = {
        "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
        "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.ManifestStaticFilesStorage"},
    }
    with override_settings(
        STATICFILES_DIRS=[source],
        STATIC_ROOT=target,
        STORAGES=storages,
        STATICFILES_FINDERS=["django.contrib.staticfiles.finders.FileSystemFinder"],
    ):
        call_command("collectreleaseassets", verbosity=0)
        first = json.loads((target / "staticfiles.json").read_text())
        font.write_bytes(b"font-v2")
        os.utime(font, (1, 1))
        call_command("collectreleaseassets", verbosity=0)
        second = json.loads((target / "staticfiles.json").read_text())
        assert first["paths"]["font.woff2"] != second["paths"]["font.woff2"]
        assert first["paths"]["app.css"] != second["paths"]["app.css"]
        for manifest in (first, second):
            for asset in manifest["paths"].values():
                assert (target / asset).exists()
        font.write_bytes(b"font-v1")
        os.utime(font, (1, 1))
        call_command("collectreleaseassets", verbosity=0)
        assert json.loads((target / "staticfiles.json").read_text())["paths"] == first["paths"]
        css.write_text('body { background: url("missing.png"); }')
        with pytest.raises(ValueError):
            call_command("collectreleaseassets", verbosity=0)
        assert json.loads((target / "staticfiles.json").read_text())["paths"] == first["paths"]
