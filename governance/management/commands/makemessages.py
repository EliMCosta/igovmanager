import io
from pathlib import Path

from babel.messages.pofile import read_po, write_po
from django.conf import settings
from django.core.management.base import CommandError
from django.core.management.commands.makemessages import Command as DjangoCommand

from core.translation_catalog import javascript_messages
from governance import process_reference


class Command(DjangoCommand):
    help = "Update the shared server and JavaScript django.po translation catalogs."

    def handle(self, *args, **options):
        if options["domain"] != "django":
            raise CommandError("Use the default django domain; it includes JavaScript messages.")
        self.no_location = options["no_location"]
        return super().handle(*args, **options)

    def build_potfiles(self):
        potfiles = super().build_potfiles()
        messages = javascript_messages(settings.BASE_DIR / "static" / "js")
        for filename in potfiles:
            path = Path(filename)
            # xgettext leaves the plural header as a literal "INTEGER"/"EXPRESSION"
            # placeholder; Django fills in the real per-locale value later, but
            # Babel refuses to parse the placeholder at all. Any valid Plural-Forms
            # header works here since it never reaches the committed catalogs.
            text = path.read_text(encoding="utf-8").replace(
                "nplurals=INTEGER; plural=EXPRESSION;", "nplurals=2; plural=(n != 1);"
            )
            catalog = read_po(io.StringIO(text), abort_invalid=True)
            for message in messages:
                if not message.id:
                    continue
                catalog.add(
                    message.id,
                    locations=message.locations,
                    auto_comments=message.auto_comments,
                    context=message.context,
                )
            for text in process_reference.display_strings():
                message = catalog.add(
                    text,
                    locations=[("governance/process_reference/catalog.json", 1)],
                    context=process_reference.TRANSLATION_CONTEXT,
                )
                # Rendered verbatim, never %-formatted: "100% coverage" is not a format string.
                message.flags.discard("python-format")
            with path.open("wb") as target:
                write_po(target, catalog, include_previous=True, no_location=self.no_location)
        return potfiles
