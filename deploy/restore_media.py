from __future__ import annotations

import os
import shutil
import sys
import tarfile
import tempfile
from pathlib import Path, PurePosixPath


def _safe_parts(member: tarfile.TarInfo) -> tuple[str, ...]:
    name = member.name
    path = PurePosixPath(name)
    if name in {".", "./"} and member.isdir():
        return ()
    if (
        not name
        or "\\" in name
        or path.is_absolute()
        or not path.parts
        or ".." in path.parts
        or path.parts[0].startswith(".restore-")
    ):
        raise ValueError(f"Invalid path in media archive: {name!r}")
    if not (member.isdir() or member.isreg()):
        raise ValueError(f"Unsupported entry type in media archive: {name!r}")
    return path.parts


def _check_entry(
    member: tarfile.TarInfo,
    destinations: set[tuple[str, ...]],
    files: set[tuple[str, ...]],
    ancestors: set[tuple[str, ...]],
) -> tuple[str, ...]:
    parts = _safe_parts(member)
    if parts in destinations:
        raise ValueError(f"Duplicate media archive entry: {member.name!r}")
    destinations.add(parts)
    if parts:
        for index in range(1, len(parts)):
            prefix = parts[:index]
            if prefix in files:
                raise ValueError("File/directory path collision")
            ancestors.add(prefix)
        if member.isreg():
            if parts in ancestors:
                raise ValueError("File/directory path collision")
            files.add(parts)
        elif member.isdir():
            ancestors.add(parts)
    return parts


def _open_archive(archive_path: Path, stream=None):
    if str(archive_path) == "-":
        return tarfile.open(fileobj=sys.stdin.buffer if stream is None else stream, mode="r|")
    return tarfile.open(archive_path, mode="r:")


def validate(archive_path: Path, media_root: Path, *, stream=None):
    members = []
    destinations: set[tuple[str, ...]] = set()
    files: set[tuple[str, ...]] = set()
    ancestors: set[tuple[str, ...]] = set()
    total = 0
    free_bytes = shutil.disk_usage(media_root if media_root.exists() else media_root.parent).free
    with _open_archive(archive_path, stream=stream) as archive:
        for member in archive:
            parts = _check_entry(member, destinations, files, ancestors)
            total += member.size
            if free_bytes < total + 64 * 1024 * 1024:
                raise ValueError("Insufficient media space for staged restoration")
            if str(archive_path) != "-":
                members.append((member, parts))
    if free_bytes < total + 64 * 1024 * 1024:
        raise ValueError("Insufficient media space for staged restoration")
    return members


def _extract_member(archive: tarfile.TarFile, member: tarfile.TarInfo, parts: tuple[str, ...], staging: Path):
    if not parts:
        return
    destination = staging.joinpath(*parts)
    if member.isdir():
        destination.mkdir(parents=True, exist_ok=True, mode=0o700)
        return
    destination.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    source = archive.extractfile(member)
    if source is None:
        raise ValueError(f"Could not read {member.name!r}")
    with source, destination.open("xb") as target:
        shutil.copyfileobj(source, target, length=1024 * 1024)
    os.chmod(destination, 0o600)


def stage(archive_path: Path, media_root: Path, *, stream=None) -> Path:
    media_root.mkdir(parents=True, exist_ok=True)
    if str(archive_path) == "-":
        free_bytes = shutil.disk_usage(media_root).free
        if free_bytes < 64 * 1024 * 1024:
            raise ValueError("Insufficient media space for staged restoration")
        staging = Path(tempfile.mkdtemp(prefix=".restore-", dir=media_root))
        destinations: set[tuple[str, ...]] = set()
        files: set[tuple[str, ...]] = set()
        ancestors: set[tuple[str, ...]] = set()
        total = 0
        try:
            with _open_archive(archive_path, stream=stream) as archive:
                for member in archive:
                    parts = _check_entry(member, destinations, files, ancestors)
                    total += member.size
                    if free_bytes < total + 64 * 1024 * 1024:
                        raise ValueError("Insufficient media space for staged restoration")
                    _extract_member(archive, member, parts, staging)
            return staging
        except Exception:
            shutil.rmtree(staging, ignore_errors=True)
            raise

    members = validate(archive_path, media_root)
    staging = Path(tempfile.mkdtemp(prefix=".restore-", dir=media_root))
    try:
        with tarfile.open(archive_path, mode="r:") as archive:
            for member, parts in members:
                _extract_member(archive, member, parts, staging)
        return staging
    except Exception:
        shutil.rmtree(staging)
        raise


def publish(staging: Path, media_root: Path):
    if (
        staging.is_symlink()
        or not staging.is_dir()
        or staging.parent.resolve() != media_root.resolve()
        or not staging.name.startswith(".restore-")
    ):
        raise ValueError("Invalid staged media directory")
    for current in media_root.iterdir():
        if current == staging:
            continue
        if current.is_symlink() or current.is_file():
            current.unlink()
        elif current.is_dir():
            shutil.rmtree(current)
        else:
            raise ValueError(f"Unexpected existing file type: {current}")
    for restored in staging.iterdir():
        os.replace(restored, media_root / restored.name)
    staging.rmdir()


def restore(archive_path: Path, media_root: Path):
    staging = stage(archive_path, media_root)
    publish(staging, media_root)


if __name__ == "__main__":
    if len(sys.argv) == 3:
        restore(Path(sys.argv[1]), Path(sys.argv[2]))
    elif len(sys.argv) == 4 and sys.argv[1] in {"--validate", "--stage", "--publish"}:
        action, source, root = sys.argv[1], Path(sys.argv[2]), Path(sys.argv[3])
        if action == "--validate":
            validate(source, root)
        elif action == "--stage":
            print(stage(source, root))
        else:
            publish(source, root)
    else:
        raise SystemExit("Usage: restore_media.py [--validate|--stage|--publish] SOURCE MEDIA_ROOT")
