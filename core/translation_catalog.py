"""One gettext catalog for server and browser messages."""

from functools import cache

from babel.messages.catalog import Catalog
from babel.messages.extract import extract
from django.conf import settings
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


class JavaScriptCatalog(DjangoJavaScriptCatalog):
    domain = "django"

    def get_catalog(self):
        # Do not send the much larger server catalog to every browser.
        keys = javascript_message_keys()
        return {key: value for key, value in super().get_catalog().items() if key in keys}
