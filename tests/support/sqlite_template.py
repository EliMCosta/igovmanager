"""The migrated SQLite template cache shared by test sessions and workers (see tests/conftest.py).

A session holds a shared lock on its template's ``.use`` file for as long as it loads it; ``.lock`` serializes
the build. ``.json`` holds the hash of every migration file the template applied.
"""

import fcntl
import json
import sqlite3
from contextlib import closing
from pathlib import Path


def remove_unused_templates(template, keep=None):
    """Delete the templates of other migration digests that no session is loading (another worktree may be).

    ``keep`` is the base the template was built from: it stays the base while the newest migration is edited.
    """
    for stale in template.parent.glob("govtic-test-template-*.sqlite3"):
        if stale in (template, keep):
            continue
        with open(f"{stale}.use", "a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                continue
            stale.unlink(missing_ok=True)
            Path(f"{stale}.json").unlink(missing_ok=True)


def load_base_template(template, manifest, connection):
    """Load the largest other template whose applied migrations are all unchanged, so migrate applies only the rest.

    Returns its path, or None when no template qualifies and the build replays every migration.
    """
    candidates = []
    for other in template.parent.glob("govtic-test-template-*.sqlite3"):
        try:
            applied = json.loads(Path(f"{other}.json").read_text())
        except (OSError, ValueError):
            continue
        if other != template and applied.items() <= manifest.items():
            candidates.append((len(applied), other))
    for _, base in sorted(candidates, reverse=True):
        with open(f"{base}.use", "a") as lock:
            fcntl.flock(lock, fcntl.LOCK_SH)  # not removed while copied
            if base.exists() and base.stat().st_size:
                with closing(open_template(base)) as source:
                    source.backup(connection)
                return base
    return None


def open_template(template):
    """Read-only: connecting to a missing path would create an empty file and load an empty database."""
    if not template.exists() or template.stat().st_size == 0:
        raise RuntimeError(
            f"The test database template {template} is missing or empty; another session may have removed it. "
            "Rerun the tests to rebuild it."
        )
    return sqlite3.connect(f"{template.as_uri()}?mode=ro", uri=True)
