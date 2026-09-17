from pathlib import Path

from babel.messages.pofile import read_po, write_po
from django.conf import settings
from django.core.management.base import CommandError
from django.core.management.commands.makemessages import Command as DjangoCommand

from core.translation_catalog import javascript_messages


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
            with path.open(encoding="utf-8") as source:
                catalog = read_po(source, abort_invalid=True)
            for message in messages:
                if not message.id:
                    continue
                catalog.add(
                    message.id,
                    locations=message.locations,
                    auto_comments=message.auto_comments,
                    context=message.context,
                )
            with path.open("wb") as target:
                write_po(target, catalog, include_previous=True, no_location=self.no_location)
        return potfiles
