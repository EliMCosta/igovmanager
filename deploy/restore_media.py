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
        or ".." in path.parts
        or path.parts[0].startswith(".restore-")
    ):
        raise ValueError(f"Caminho inválido no arquivo de mídia: {name!r}")
    if not (member.isdir() or member.isreg()):
        raise ValueError(f"Tipo de entrada não permitido no arquivo de mídia: {name!r}")
    return path.parts


def validate(archive_path: Path, media_root: Path):
    members = []
    destinations = set()
    total = 0
    with tarfile.open(archive_path, mode="r:") as archive:
        for member in archive:
            parts = _safe_parts(member)
            if parts in destinations:
                raise ValueError(f"Entrada duplicada no arquivo de mídia: {member.name!r}")
            destinations.add(parts)
            total += member.size
            members.append((member, parts))
    files = {parts for member, parts in members if member.isreg()}
    if any(parts[:index] in files for _, parts in members for index in range(1, len(parts))):
        raise ValueError("File/directory path collision")
    if shutil.disk_usage(media_root).free < total + 64 * 1024 * 1024:
        raise ValueError("Insufficient media space for staged restoration")
    return members


def stage(archive_path: Path, media_root: Path) -> Path:
    media_root.mkdir(parents=True, exist_ok=True)
    members = validate(archive_path, media_root)
    staging = Path(tempfile.mkdtemp(prefix=".restore-", dir=media_root))
    try:
        with tarfile.open(archive_path, mode="r:") as archive:
            for member, parts in members:
                if not parts:
                    continue
                destination = staging.joinpath(*parts)
                if member.isdir():
                    destination.mkdir(parents=True, exist_ok=True, mode=0o700)
                    continue
                destination.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                source = archive.extractfile(member)
                if source is None:
                    raise ValueError(f"Não foi possível ler {member.name!r}")
                with source, destination.open("xb") as target:
                    shutil.copyfileobj(source, target, length=1024 * 1024)
                os.chmod(destination, 0o600)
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
            raise ValueError(f"Tipo de arquivo existente inesperado: {current}")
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
