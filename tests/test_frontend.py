from __future__ import annotations

import json
import os
import subprocess
from html.parser import HTMLParser
from pathlib import Path
from types import SimpleNamespace

import pytest
from django import forms
from django.contrib.auth.models import AnonymousUser
from django.core.management import call_command
from django.template.loader import render_to_string
from django.test import RequestFactory, override_settings
from django.urls import resolve

from core.navigation import management_navigation_state


class Elements(HTMLParser):
    def __init__(self, html):
        super().__init__()
        self.elements = []
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        self.elements.append((tag, dict(attrs)))


def assert_references_resolve(html):
    elements = Elements(html).elements
    ids = [attrs["id"] for _, attrs in elements if "id" in attrs]
    assert len(ids) == len(set(ids)), "Duplicate HTML IDs"
    for _, attrs in elements:
        for attribute in ("aria-describedby", "aria-labelledby", "for"):
            for reference in attrs.get(attribute, "").split():
                assert reference in ids, (attribute, reference)
        if attrs.get("href", "").startswith("#"):
            assert attrs["href"][1:] in ids


class ReviewForm(forms.Form):
    name = forms.CharField(label="Nome", help_text="Informe o nome.")
    groups = forms.MultipleChoiceField(
        label="Grupos",
        choices=[("one", "Primeiro"), ("two", "Segundo")],
        widget=forms.CheckboxSelectMultiple,
        help_text="Escolha um grupo.",
    )
    control = forms.CharField(label="Controle", help_text="Escolha um controle.")


def review_form(*, multiple=False, prefix=None):
    form = ReviewForm(data={}, prefix=prefix)
    form.control_picker = {
        "field_name": "control",
        "search_url": "/search/",
        "selected_items": [],
        "multiple": multiple,
        "release_field_id": "",
        "help": "Pesquise controles.",
    }
    return form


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


def test_frontend_interactions_in_all_browsers(tmp_path):
    if os.environ.get("GOVTIC_FRONTEND_BROWSER") != "1":
        pytest.skip("Set GOVTIC_FRONTEND_BROWSER=1 to run browsers in Podman.")
    root = Path(__file__).resolve().parents[1]
    request = RequestFactory().get("/gestao/")
    request.resolver_match = resolve("/gestao/")
    request.user = AnonymousUser()
    context = {
        "request": request,
        "management_navigation": management_navigation_state(request),
        "unread_notifications": 0,
        "csrf_token": "review-token",
    }
    for multiple in [True, False]:
        form = review_form(multiple=multiple)
        context.update(
            form=form,
            title="Revisão do formulário",
            cancel_url="/public/",
            form_sections=[
                {"title": "Dados", "fields": [form["name"]]},
                {"title": "Adicionais", "fields": [form["groups"]], "secondary": True},
                {"title": "Controles", "fields": [form["control"]]},
            ],
        )
        html = render_to_string("management/form.html", context)
        # Same catalog contract as GuidingDocumentForm, using disposable markup.
        catalog = '<label for="catalog">Catálogo</label><select id="catalog" name="catalog_release" data-control-catalog hx-get="/search/" hx-target="#id_control_results" hx-trigger="change" hx-sync="closest form:replace"><option value="old">Antigo</option><option value="new">Novo</option></select>'
        html = html.replace('<fieldset class="control-picker"', catalog + '<fieldset class="control-picker"')
        (tmp_path / f"form-{multiple}.html").write_text(html)
    (tmp_path / "public.html").write_text(render_to_string("public/home.html", context | {"form": None}))
    # A real rendered pagination fragment with one selectable result.
    from django.core.paginator import Paginator

    items = [
        SimpleNamespace(id=str(i), code=f"CTL-{i}", title=f"Controle {i}", domain="Domínio", selected=False)
        for i in range(1, 3)
    ]
    for number in [1, 2]:
        page = Paginator(items, 1).page(number)
        (tmp_path / f"results-{number}.html").write_text(
            render_to_string(
                "management/_control_search_results.html",
                {
                    "page": page,
                    "query": "",
                    "release_id": "old",
                    "search_url": "/search/",
                },
            )
        )
    command = [
        "podman",
        "run",
        "--rm",
        "--security-opt",
        "label=disable",
        "--network",
        "none",
        "-v",
        f"{root}:/app:ro",
        "-v",
        f"{tmp_path}:/fixtures:ro",
        "-w",
        "/app",
        "-e",
        "NODE_PATH=/work/node_modules",
        os.environ.get("GOVTIC_PLAYWRIGHT_IMAGE", "localhost/govtic-playwright:1.62.1"),
        "node",
        "acceptance/frontend.browser.cjs",
    ]
    result = subprocess.run(command, capture_output=True, text=True, timeout=180)
    assert result.returncode == 0, result.stdout + result.stderr
    print(result.stdout)
