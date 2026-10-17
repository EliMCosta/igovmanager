import json
import re
from pathlib import Path

import pytest
from babel.messages.catalog import Catalog
from babel.messages.pofile import read_po, write_po
from django.core.management import call_command
from django.core.management.base import CommandError
from django.urls import reverse
from django.utils import translation
from django.utils.translation import trans_real

from core.languages import discover_languages
from core.models import UserIdentity
from governance.forms import GovernanceProfileForm
from governance.models import GovernanceSettings

pytestmark = [pytest.mark.django_db, pytest.mark.locale]


def write_catalog(root, locale, messages):
    path = root / locale / "LC_MESSAGES" / "django.po"
    path.parent.mkdir(parents=True)
    catalog = Catalog(locale=locale)
    for source, target in messages:
        catalog.add(source, target)
    with path.open("wb") as output:
        write_po(output, catalog)
    return path


def catalog_msgids(settings, locale):
    """The msgids without a context in the project's catalog of ``locale`` (pt_BR, es)."""
    with (Path(settings.BASE_DIR) / "locale" / locale / "LC_MESSAGES" / "django.po").open("rb") as source:
        return {message.id for message in read_po(source) if message.id and not message.context}


def clear_translation_cache():
    translation.deactivate_all()
    trans_real._translations.clear()
    trans_real.get_languages.cache_clear()
    trans_real.translation_catalog_exists.cache_clear()
    trans_real.get_supported_language_variant.cache_clear()


@pytest.mark.parametrize(
    "locale,language,server_label,browser_label",
    [("fr", "fr", "Stratégie de test", "Actions de test"), ("zh_Hant", "zh-hant", "測試策略", "測試操作")],
)
def test_one_new_catalog_registers_language_for_web_browser_and_preferences(
    tmp_path, monkeypatch, settings, client, user_factory, locale, language, server_label, browser_label
):
    root = tmp_path / "locale"
    write_catalog(root, locale, [("IT strategy", server_label), ("More actions", browser_label)])
    monkeypatch.chdir(tmp_path)
    call_command("compilemessages", locale=[locale], verbosity=0)
    assert not list(root.rglob("djangojs.*"))
    settings.LOCALE_PATHS = [root]
    settings.LANGUAGES = discover_languages(root)
    clear_translation_cache()
    try:
        response = client.get(reverse("login"), HTTP_ACCEPT_LANGUAGE=language)
        assert response.headers["Content-Language"] == language
        assert f'value="{language}"' in response.content.decode()
        with translation.override(language):
            assert translation.gettext("IT strategy") == server_label
        response = client.get(reverse("javascript-catalog"), HTTP_ACCEPT_LANGUAGE=language)
        catalog = json.loads(re.search(r"const newcatalog = (.*?);", response.content.decode(), re.S)[1])
        assert catalog["More actions"] == browser_label
        assert "IT strategy" not in catalog  # Server-only messages stay out of the JS payload.
        profile = GovernanceSettings.load()
        assert language in dict(GovernanceProfileForm(instance=profile).fields["default_language"].choices)
        profile.default_language = language
        profile.full_clean()
        profile.save()
        assert client.get(reverse("login")).headers["Content-Language"] == language
        user = user_factory(role=None)
        client.force_login(user)
        assert client.post(reverse("set-language"), {"language": language}).status_code == 302
        identity = UserIdentity.objects.get(user=user)
        identity.full_clean()
        assert identity.preferred_language == language
        response = client.get(reverse("login"), HTTP_ACCEPT_LANGUAGE="en")
        assert response.headers["Content-Language"] == language
    finally:
        clear_translation_cache()


def test_makemessages_updates_one_catalog_without_losing_browser_translations(
    tmp_path, settings, monkeypatch
):
    root = tmp_path / "locale"
    path = write_catalog(root, "fr", [("Server message", "Serveur"), ("Browser message", "Navigateur")])
    (tmp_path / "sample.py").write_text(
        'from django.utils.translation import gettext\ngettext("Server message")\n'
    )
    javascript = tmp_path / "static" / "js"
    javascript.mkdir(parents=True)
    (javascript / "sample.js").write_text(
        'gettext("Browser message");\nngettext("One item", "Many items", count);'
    )
    settings.BASE_DIR = tmp_path
    settings.LOCALE_PATHS = [root]
    monkeypatch.chdir(tmp_path)
    call_command("makemessages", locale=["fr"], no_location=True, no_obsolete=True, verbosity=0)
    with path.open() as source:
        catalog = read_po(source, abort_invalid=True)
    assert catalog.get("Server message").string == "Serveur"
    assert catalog.get("Browser message").string == "Navigateur"
    assert catalog.get("One item").id == ("One item", "Many items")
    assert catalog.get("Register official source", context="process reference") is not None
    assert list(root.rglob("*.po")) == [path]
    call_command("compilemessages", locale=["fr"], verbosity=0)


def test_rename_messages_rewrites_literals_updates_catalogs_and_guards_collisions(tmp_path):
    root = tmp_path
    (root / "app").mkdir()
    (root / "app" / "views.py").write_text(
        'from django.utils.translation import gettext_lazy\n\nLABEL = gettext_lazy("Old term")\n'
    )
    (root / "app" / "models.py").write_text(
        "from django.utils.translation import gettext_lazy\n"
        "from django.db import models\n\n"
        "class Thing(models.Model):\n"
        '    name = models.CharField(max_length=10, verbose_name=gettext_lazy("Old term"))\n'
    )
    js_dir = root / "static" / "js"
    js_dir.mkdir(parents=True)
    (js_dir / "app.js").write_text('gettext("Old term");\n')
    templates_dir = root / "templates"
    templates_dir.mkdir()
    (templates_dir / "page.html").write_text(
        '{% load i18n %}<p>{% translate "Old term" %}</p>\n'
        "<p>{% blocktranslate %}Old term stays here{% endblocktranslate %}</p>\n"
    )
    tests_dir = root / "tests"
    tests_dir.mkdir()
    (tests_dir / "test_sample.py").write_text('def test_x():\n    assert "Old term"\n')
    # Glob-restricted row: only app/included.py is in scope, app/excluded.py is not.
    (root / "app" / "included.py").write_text(
        'from django.utils.translation import gettext_lazy\ngettext_lazy("Glob term")\n'
    )
    (root / "app" / "excluded.py").write_text(
        'from django.utils.translation import gettext_lazy\ngettext_lazy("Glob term")\n'
    )

    write_catalog(
        root / "locale",
        "pt_BR",
        [
            ("Old term", "Termo antigo"),
            ("Existing", "Existente"),
            ("Override term", "Termo original"),
            ("Glob term", "Termo global"),
        ],
    )
    write_catalog(
        root / "locale",
        "es",
        [
            ("Old term", "Término antiguo"),
            ("Existing", "Existente"),
            ("Override term", "Término original"),
            ("Glob term", "Término global"),
        ],
    )

    tsv = tmp_path / "rows.tsv"
    tsv.write_text(
        "# a comment\n"
        "\n"
        "Old term\tNew term\n"
        "Override term\tOverridden term\tTermo substituto\tTérmino sustituto\n"
        "Glob term\tGlobbed term\t\t\tapp/included.py\n"
        "Existing\tExisting\tExistente PT\tExistente ES\n"
    )
    call_command("rename_messages", str(tsv), root=root)

    assert 'gettext_lazy("New term")' in (root / "app" / "views.py").read_text()
    assert (
        'gettext_lazy("Old term")' in (root / "app" / "models.py").read_text()
    )  # field label: reported, not rewritten
    assert 'gettext("New term")' in (js_dir / "app.js").read_text()
    page = (templates_dir / "page.html").read_text()
    assert '{% translate "New term" %}' in page
    assert "Old term stays here" in page  # blocktranslate body: reported, not rewritten
    assert '"Old term"' in (tests_dir / "test_sample.py").read_text()  # tests/: reported, not rewritten
    assert 'gettext_lazy("Globbed term")' in (root / "app" / "included.py").read_text()
    assert (
        'gettext_lazy("Glob term")' in (root / "app" / "excluded.py").read_text()
    )  # outside the glob: untouched

    pt_path = root / "locale" / "pt_BR" / "LC_MESSAGES" / "django.po"
    es_path = root / "locale" / "es" / "LC_MESSAGES" / "django.po"
    with pt_path.open("rb") as source:
        pt = read_po(source, abort_invalid=True)
    with es_path.open("rb") as source:
        es = read_po(source, abort_invalid=True)
    assert pt.get("New term").string == "Termo antigo"
    assert not pt.get("New term").fuzzy
    assert pt.get("Old term").string == "Termo antigo"  # old entry left in place
    assert es.get("New term").string == "Término antiguo"
    assert es.get("New term").fuzzy
    # pt/es override row: verbatim in both, fuzzy is never set when an override is given.
    assert pt.get("Overridden term").string == "Termo substituto"
    assert not pt.get("Overridden term").fuzzy
    assert es.get("Overridden term").string == "Término sustituto"
    assert not es.get("Overridden term").fuzzy
    # old == new row: overrides applied in place, no new catalog entry, no source rewrite.
    assert pt.get("Existing").string == "Existente PT"
    assert es.get("Existing").string == "Existente ES"
    assert not es.get("Existing").fuzzy

    views_before = (root / "app" / "views.py").read_text()
    pt_bytes_before, es_bytes_before = pt_path.read_bytes(), es_path.read_bytes()
    collision_tsv = tmp_path / "collision.tsv"
    collision_tsv.write_text("New term\tExisting\n")
    with pytest.raises(CommandError):
        call_command("rename_messages", str(collision_tsv), root=root)
    assert (root / "app" / "views.py").read_text() == views_before
    assert pt_path.read_bytes() == pt_bytes_before
    assert es_path.read_bytes() == es_bytes_before


def test_rename_messages_rejects_duplicate_old_in_same_batch(tmp_path):
    root = tmp_path
    write_catalog(root / "locale", "pt_BR", [("Old term", "Termo antigo")])
    write_catalog(root / "locale", "es", [("Old term", "Término antiguo")])
    tsv = tmp_path / "dup.tsv"
    tsv.write_text("Old term\tNew A\nOld term\tNew B\n")
    with pytest.raises(CommandError, match="duplicate"):
        call_command("rename_messages", str(tsv), root=root)


def test_makemessages_handles_xgettext_plural_forms_placeholder(tmp_path, settings, monkeypatch):
    # xgettext writes an unfilled "Plural-Forms: nplurals=INTEGER; plural=EXPRESSION;"
    # header in the .pot whenever its own .py/.html scan finds an ngettext() usage (the
    # ngettext in the sibling test's sample.js never triggers this: JS messages are
    # injected separately by javascript_messages(), bypassing xgettext entirely). Babel's
    # read_po cannot parse that placeholder -- regression test for the crash it caused in
    # governance/management/commands/makemessages.py's build_potfiles().
    root = tmp_path / "locale"
    write_catalog(root, "fr", [])
    (tmp_path / "sample.py").write_text(
        "from django.utils.translation import ngettext\nngettext('One item', 'Many items', count)\n"
    )
    settings.BASE_DIR = tmp_path
    settings.LOCALE_PATHS = [root]
    monkeypatch.chdir(tmp_path)
    call_command("makemessages", locale=["fr"], no_location=True, no_obsolete=True, verbosity=0)
    with (root / "fr" / "LC_MESSAGES" / "django.po").open() as source:
        catalog = read_po(source, abort_invalid=True)
    assert catalog.get("One item").id == ("One item", "Many items")


@pytest.mark.parametrize(
    ("language", "path", "expected"),
    [
        (
            "pt-br",
            "pt_BR",
            {
                "Change element": "Alterar elemento",
                "Script task": "Tarefa de script",
                "Call Activity": "Atividade de chamada",
                "Global message reference": "Referência global de mensagem",
                "Create new ...": "Criar ...",
                "Duration": "Duração",  # a timer's, not the "Vigência" of a contract
            },
        ),
        (
            "es",
            "es",
            {
                "Change element": "Cambiar elemento",
                "Script task": "Tarea de script",
                "Call Activity": "Actividad de llamada",
                "Global message reference": "Referencia global de mensaje",
                "Create new ...": "Crear ...",
                "Duration": "Duración",
            },
        ),
    ],
)
def test_the_modeler_says_its_library_texts_in_the_reader_language(settings, language, path, expected):
    from governance.bpm_views import EDITOR_TEXTS, editor_texts

    assert set(EDITOR_TEXTS) <= catalog_msgids(settings, path)  # every text it asks for has its entry
    with translation.override(language):
        texts = editor_texts()
    assert {key: texts[key] for key in expected} == expected


# The elements a drawn model keeps with an id, so its list of saved activities names them.
MODEL_ELEMENTS = (
    "definitions collaboration participant process laneSet childLaneSet lane startEvent endEvent "
    "intermediateCatchEvent intermediateThrowEvent boundaryEvent task userTask serviceTask manualTask "
    "scriptTask sendTask receiveTask businessRuleTask callActivity subProcess adHocSubProcess transaction "
    "exclusiveGateway parallelGateway inclusiveGateway complexGateway eventBasedGateway sequenceFlow "
    "messageFlow association dataInputAssociation dataOutputAssociation dataObject dataObjectReference "
    "dataStore dataStoreReference textAnnotation group category categoryValue property message error "
    "signal escalation messageEventDefinition timerEventDefinition conditionalEventDefinition "
    "signalEventDefinition errorEventDefinition escalationEventDefinition compensateEventDefinition "
    "linkEventDefinition cancelEventDefinition terminateEventDefinition"
).split()


@pytest.mark.parametrize(
    ("language", "path", "expected"),
    [
        (
            "pt-br",
            "pt_BR",
            {
                "userTask": "Tarefa de usuário",
                "subProcess": "Subprocesso",
                "group": "Grupo",  # the BPMN element's, not the "Agrupador" of the catalog's plain Group
                "laneSet": "Conjunto de raias",
                "timerEventDefinition": "Definição de evento de temporizador",
            },
        ),
        (
            "es",
            "es",
            {
                "userTask": "Tarea de usuario",
                "subProcess": "Subproceso",
                "group": "Grupo",
                "laneSet": "Conjunto de carriles",
                "timerEventDefinition": "Definición de evento de temporizador",
            },
        ),
    ],
)
def test_the_models_activity_list_names_each_kind_in_the_reader_language(settings, language, path, expected):
    from governance.services.bpms_summary import OUTLINE_KINDS, kind_text

    msgids = catalog_msgids(settings, path)
    assert set(OUTLINE_KINDS) <= msgids
    with translation.override("en"):
        assert {kind_text(kind) for kind in MODEL_ELEMENTS} <= msgids  # none is left in English
    with translation.override(language):
        assert {kind: kind_text(kind) for kind in expected} == expected
