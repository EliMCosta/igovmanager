import json
import re
from pathlib import Path

import pytest
from django.core.exceptions import ImproperlyConfigured

from core.languages import discover_languages
from core.translation_catalog import javascript_messages


def test_languages_are_discovered_from_source_and_compiled_catalogs(tmp_path):
    for locale, extension in [("es", "po"), ("pt_BR", "mo"), ("zh_Hant", "po")]:
        messages = tmp_path / locale / "LC_MESSAGES"
        messages.mkdir(parents=True)
        (messages / f"django.{extension}").touch()
    (tmp_path / "unrelated").mkdir()
    languages = dict(discover_languages(tmp_path))
    assert languages == {
        "en": "English",
        "es": "Español",
        "pt-br": "Português (Brasil)",
        "zh-hant": "中文 (繁體)",
    }


@pytest.mark.parametrize("locale", ["unknown", "pt-br", "pt_br"])
def test_invalid_locale_directory_fails_clearly(tmp_path, locale):
    messages = tmp_path / locale / "LC_MESSAGES"
    messages.mkdir(parents=True)
    (messages / "django.po").touch()
    with pytest.raises(ImproperlyConfigured):
        discover_languages(tmp_path)


def test_javascript_extraction_preserves_plural_and_context(tmp_path):
    source = tmp_path / "static" / "js"
    source.mkdir(parents=True)
    (source / "sample.js").write_text(
        'gettext("Browser message");\n'
        'ngettext("One item", "Many items", count);\n'
        'pgettext("action", "Open");\n'
        'const label = `${gettext("Nested message")}`;\n'
    )
    messages = javascript_messages(source)
    assert messages.get("Browser message").locations == [(str(Path("static/js/sample.js")), 1)]
    assert messages.get("One item").id == ("One item", "Many items")
    assert messages.get("Open", context="action") is not None
    assert messages.get("Nested message") is not None


def test_import_time_labels_follow_the_request_language():
    from django.utils import translation

    from core.list_filters import choice_filter
    from governance.forms import ITProcessForm

    with translation.override("pt-br"):
        assert choice_filter("owner", "Owner", "", [])["empty_label"] == "Todas"
        assert str(ITProcessForm.base_fields["next_review"].label) == "Próxima revisão"


@pytest.mark.parametrize(
    ("language", "message"),
    [
        ("pt-br", "Desmarque os agrupadores: %(value0)s."),
        ("es", "Desmarque las tareas agrupadoras: %(value0)s."),
    ],
)
def test_gantt_parent_task_warning_reaches_the_browser_catalog(language, message):
    from django.test import RequestFactory
    from django.utils import translation

    from core.translation_catalog import JavaScriptCatalog

    with translation.override(language):
        response = JavaScriptCatalog.as_view()(RequestFactory().get("/jsi18n/"))
    payload = re.search(r"const newcatalog = (\{.*?\});\s*for", response.content.decode(), re.DOTALL)
    assert payload is not None
    catalog = json.loads(payload.group(1))
    assert catalog["Uncheck the parent tasks: %(value0)s."] == message


@pytest.mark.parametrize("language", ["pt-br", "es"])
def test_reworded_source_messages_keep_their_translations(language):
    from django.utils import translation

    messages = [
        "Save and preview",
        "Controls baseline",
        "Record updated.",
        "The campaign is not open.",
        "Provide a reason for archiving the program.",
        "Provide a reason for returning this item.",
        "Provide a reason for putting the task on hold.",
        "Provide a reason for reopening the task.",
    ]
    with translation.override(language):
        for message in messages:
            assert translation.gettext(message) != message


@pytest.mark.parametrize("language,word", [("pt-br", "exce"), ("es", "excep")])
@pytest.mark.parametrize("count", [1, 2])
def test_suspended_risk_control_count_is_translated(language, word, count):
    from django.utils import translation

    singular = (
        "%(count)s control assessed at origin, with its effective result suspended by a local exception"
    )
    plural = (
        "%(count)s controls assessed at origin, with their effective results suspended by local exceptions"
    )
    with translation.override(language):
        rendered = translation.ngettext(singular, plural, count) % {"count": count}
    assert word in rendered
    assert str(count) in rendered and "assessed at origin" not in rendered


def test_spanish_report_actions_describe_preview_and_success():
    from django.utils import translation

    with translation.override("es"):
        assert translation.gettext("Save and preview") == "Guardar y previsualizar"
        assert translation.gettext("Record updated.") == "Registro actualizado."
