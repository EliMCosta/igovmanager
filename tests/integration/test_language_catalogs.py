import json
import re

import pytest
from babel.messages.catalog import Catalog
from babel.messages.pofile import read_po, write_po
from django.core.management import call_command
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


def test_makemessages_updates_one_catalog_without_losing_browser_translations(tmp_path, settings, monkeypatch):
    root = tmp_path / "locale"
    path = write_catalog(root, "fr", [("Server message", "Serveur"), ("Browser message", "Navigateur")])
    (tmp_path / "sample.py").write_text('from django.utils.translation import gettext\ngettext("Server message")\n')
    javascript = tmp_path / "static" / "js"
    javascript.mkdir(parents=True)
    (javascript / "sample.js").write_text('gettext("Browser message");\nngettext("One item", "Many items", count);')
    settings.BASE_DIR = tmp_path
    settings.LOCALE_PATHS = [root]
    monkeypatch.chdir(tmp_path)
    call_command("makemessages", locale=["fr"], no_location=True, no_obsolete=True, verbosity=0)
    with path.open() as source:
        catalog = read_po(source, abort_invalid=True)
    assert catalog.get("Server message").string == "Serveur"
    assert catalog.get("Browser message").string == "Navigateur"
    assert catalog.get("One item").id == ("One item", "Many items")
    assert list(root.rglob("*.po")) == [path]
    call_command("compilemessages", locale=["fr"], verbosity=0)
