"""Manage local per-instance SCF catalog translation overlays."""

from __future__ import annotations

from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand, CommandError

from compliance.models import SCFCatalogTranslation
from compliance.services.scf_translations import (
    initialize_language_translations,
    translatable_languages,
    translation_summary,
)


class Command(BaseCommand):
    help = "Initialize, synchronize, or inspect local per-instance SCF catalog translations."

    def add_arguments(self, parser):
        parser.add_argument(
            "--language",
            dest="language",
            default=None,
            help="Target non-English system language code to initialize/sync (e.g. pt-br, es).",
        )
        parser.add_argument(
            "--edition",
            dest="edition",
            default=None,
            help="Optional SCF edition version (defaults to the active installed edition).",
        )
        parser.add_argument(
            "--all-initialized",
            action="store_true",
            dest="all_initialized",
            help="Synchronize every language already initialized in the database.",
        )
        parser.add_argument(
            "--status",
            action="store_true",
            dest="show_status",
            help="Show translation coverage summary per language.",
        )

    def handle(self, *args, **options):
        if options["show_status"]:
            rows = translation_summary(language=options["language"], edition=options["edition"])
            if not rows:
                available = ", ".join(code for code, _ in translatable_languages())
                self.stdout.write(f"No initialized SCF translations yet. Eligible languages: {available}")
                return
            for row in rows:
                self.stdout.write(
                    f"{row['language']}: {row['translated']}/{row['total']} translated "
                    f"({row['percent']}%, {row['original']} pending)"
                )
            return

        languages: list[str] = []
        if options["all_initialized"]:
            languages = sorted(
                SCFCatalogTranslation.objects.order_by().values_list("language", flat=True).distinct()
            )
            if not languages:
                self.stdout.write("No initialized SCF translation languages to synchronize.")
                return
        elif options["language"]:
            languages = [options["language"]]
        else:
            raise CommandError("Specify --language <code>, --all-initialized, or --status.")

        for lang in languages:
            try:
                result = initialize_language_translations(
                    lang,
                    edition=options["edition"],
                    source="CLI",
                )
            except ValidationError as exc:
                raise CommandError(str(exc)) from exc
            self.stdout.write(
                self.style.SUCCESS(
                    f"[{result['language']}] SCF {result['edition']}: "
                    f"created={result['created']}, preserved_translated={result['preserved_translated']}, "
                    f"preserved_original={result['preserved_original']}, total={result['total']}"
                )
            )
