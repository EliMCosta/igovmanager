"""Language registration from the installed gettext catalogs."""

from babel import Locale, UnknownLocaleError
from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.utils.translation import gettext_lazy, to_locale


def discover_languages(locale_path):
    languages = {"en": "English"}
    for directory in sorted(locale_path.iterdir()):
        if not any((directory / "LC_MESSAGES" / f"django.{ext}").is_file() for ext in ("po", "mo")):
            continue
        code = directory.name.replace("_", "-").lower()
        try:
            locale = Locale.parse(directory.name)
        except (ValueError, UnknownLocaleError) as exc:
            raise ImproperlyConfigured(f"Invalid translation locale: {directory.name}") from exc
        if len(code) > 35 or to_locale(code) != directory.name:
            raise ImproperlyConfigured(f"Use Django's locale directory name: {to_locale(code)}")
        label = locale.get_display_name()
        languages[code] = label[:1].upper() + label[1:]
    return [("en", languages.pop("en")), *sorted(languages.items())]


def language_choices():
    return settings.LANGUAGES


def preferred_language_choices():
    return [("default", gettext_lazy("Organization default")), *language_choices()]
