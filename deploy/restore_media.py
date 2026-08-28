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
        or any(part in {"", ".", ".."} for part in path.parts)
    ):
        raise ValueError(f"Caminho inválido no arquivo de mídia: {name!r}")
    if not (member.isdir() or member.isreg()):
        raise ValueError(f"Tipo de entrada não permitido no arquivo de mídia: {name!r}")
    return path.parts


def restore(archive_path: Path, media_root: Path) -> None:
    media_root.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=".restore-", dir=media_root))
    try:
        with tarfile.open(archive_path, mode="r:") as archive:
            members = archive.getmembers()
            destinations: set[tuple[str, ...]] = set()
            validated = []
            for member in members:
                parts = _safe_parts(member)
                if parts in destinations:
                    raise ValueError(f"Entrada duplicada no arquivo de mídia: {member.name!r}")
                destinations.add(parts)
                validated.append((member, parts))
            for member, parts in validated:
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
    except Exception:
        shutil.rmtree(staging, ignore_errors=True)
        raise


if __name__ == "__main__":
    if len(sys.argv) != 3:
        raise SystemExit("Uso: restore_media.py ARQUIVO_TAR DIRETORIO_DESTINO")
    restore(Path(sys.argv[1]), Path(sys.argv[2]))
