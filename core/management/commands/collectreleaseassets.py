from __future__ import annotations

import gzip
import os
import shutil
from pathlib import Path
from tempfile import TemporaryDirectory

from django.conf import settings
from django.core.management import call_command
from django.core.management.base import BaseCommand
from django.test.utils import override_settings

_PRECOMPRESS_SUFFIXES = frozenset({".js", ".css", ".svg", ".json", ".txt"})
_PRECOMPRESS_MIN_BYTES = 1024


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
            generated_gz: set[Path] = set()
            # Pre-compress text assets (> 1 KB) into deterministic .gz sidecars for Nginx gzip_static.
            for path in list(source.rglob("*")):
                if (
                    path.is_file()
                    and path.name != "staticfiles.json"
                    and path.suffix.lower() in _PRECOMPRESS_SUFFIXES
                    and path.stat().st_size > _PRECOMPRESS_MIN_BYTES
                ):
                    raw = path.read_bytes()
                    compressed = gzip.compress(raw, compresslevel=9, mtime=0)
                    if len(compressed) < len(raw):
                        gz_path = path.with_name(f"{path.name}.gz")
                        gz_path.write_bytes(compressed)
                        generated_gz.add(gz_path.relative_to(source))
            paths = [path for path in source.rglob("*") if path.is_file()]
            # Publish the manifest only after every asset it references is present.
            paths.sort(key=lambda path: path.name == "staticfiles.json")
            for path in paths:
                rel = path.relative_to(source)
                target = destination / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                temporary = target.with_name(f".{target.name}.tmp")
                shutil.copyfile(path, temporary)
                os.replace(temporary, target)
                # Remove any stale precompressed sidecar if an unhashed asset no longer produces one.
                if path.suffix.lower() in _PRECOMPRESS_SUFFIXES:
                    sidecar_rel = rel.with_name(f"{rel.name}.gz")
                    if sidecar_rel not in generated_gz:
                        stale_gz = destination / sidecar_rel
                        if stale_gz.exists():
                            stale_gz.unlink()
