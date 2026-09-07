from __future__ import annotations

import os
import shutil
from pathlib import Path
from tempfile import TemporaryDirectory

from django.conf import settings
from django.core.management import call_command
from django.core.management.base import BaseCommand
from django.test.utils import override_settings


class Command(BaseCommand):
    help = "Collect fresh release assets while retaining historical hashed assets for rollback."

    def handle(self, *args, **options):
        destination = Path(settings.STATIC_ROOT)
        destination.mkdir(parents=True, exist_ok=True)
        # A fresh directory avoids collectstatic's mtime shortcut when rolling back
        # to an older image. Build completely before publishing any files.
        with TemporaryDirectory(prefix=".release-", dir=destination) as staging:
            with override_settings(STATIC_ROOT=staging):
                call_command("collectstatic", interactive=False, verbosity=options["verbosity"])
            source = Path(staging)
            paths = [path for path in source.rglob("*") if path.is_file()]
            # Publish the manifest only after every asset it references is present.
            paths.sort(key=lambda path: path.name == "staticfiles.json")
            for path in paths:
                target = destination / path.relative_to(source)
                target.parent.mkdir(parents=True, exist_ok=True)
                temporary = target.with_name(f".{target.name}.tmp")
                shutil.copyfile(path, temporary)
                os.replace(temporary, target)
