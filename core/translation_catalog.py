"""One gettext catalog for server and browser messages."""

from functools import cache
from hashlib import sha256
from urllib.parse import urlencode

from babel.messages.catalog import Catalog
from babel.messages.extract import extract
from django.conf import settings
from django.http import HttpRequest
from django.urls import reverse
from django.utils import translation
from django.views.i18n import JavaScriptCatalog as DjangoJavaScriptCatalog


def javascript_messages(source_directory):
    catalog = Catalog()
    for path in sorted(source_directory.rglob("*.js")):
        with path.open("rb") as source:
            for line, message, comments, context in extract(
                "javascript", source, options={"parse_template_string": True}
            ):
                catalog.add(
                    message,
                    locations=[(str(path.relative_to(source_directory.parent.parent)), line)],
                    auto_comments=comments,
                    context=context,
                )
    return catalog


@cache
def javascript_message_keys():
    keys = set()
    for message in javascript_messages(settings.BASE_DIR / "static" / "js"):
        if not message.id:
            continue
        key = message.id[0] if isinstance(message.id, tuple) else message.id
        keys.add(f"{message.context}\x04{key}" if message.context else key)
    return keys


def _catalog_query(language, version):
    return urlencode({"lang": language, "v": version})


class JavaScriptCatalog(DjangoJavaScriptCatalog):
    domain = "django"

    def get_catalog(self):
        # Do not send the much larger server catalog to every browser.
        keys = javascript_message_keys()
        return {key: value for key, value in super().get_catalog().items() if key in keys}

    def get(self, request, *args, **kwargs):
        explicit_lang = (request.GET.get("lang") or "").strip()
        resolved_lang = None
        if explicit_lang:
            try:
                resolved_lang = translation.get_supported_language_variant(explicit_lang).lower()
            except LookupError:
                resolved_lang = None
        if resolved_lang:
            with translation.override(resolved_lang):
                response = super().get(request, *args, **kwargs)
            response["Content-Language"] = resolved_lang
            response._explicit_language_param = True
        else:
            response = super().get(request, *args, **kwargs)
        if resolved_lang and request.META.get("QUERY_STRING") == _catalog_query(
            resolved_lang, sha256(response.content).hexdigest()
        ):
            response["Cache-Control"] = "public, max-age=86400, immutable"
        else:
            response["Cache-Control"] = "private, no-cache"
        return response


@cache
def _catalog_version(language):
    with translation.override(language):
        response = DjangoJavaScriptCatalog.get(JavaScriptCatalog(), HttpRequest())
    return sha256(response.content).hexdigest()


def javascript_catalog_url():
    language = (translation.get_language() or settings.LANGUAGE_CODE).lower()
    query = _catalog_query(language, _catalog_version(language))
    return f"{reverse('javascript-catalog')}?{query}"
