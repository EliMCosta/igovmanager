"""The migrated SQLite template cache shared by test sessions and workers (see tests/conftest.py).

A session holds a shared lock on its template's ``.use`` file for as long as it loads it; ``.lock`` serializes
the build.
"""

import fcntl
import sqlite3


def remove_unused_templates(template):
    """Delete the templates of other migration digests that no session is loading (another worktree may be)."""
    for stale in template.parent.glob("govtic-test-template-*.sqlite3"):
        if stale == template:
            continue
        with open(f"{stale}.use", "a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                continue
            stale.unlink(missing_ok=True)


def open_template(template):
    """Read-only: connecting to a missing path would create an empty file and load an empty database."""
    if not template.exists() or template.stat().st_size == 0:
        raise RuntimeError(
            f"The test database template {template} is missing or empty; another session may have removed it. "
            "Rerun the tests to rebuild it."
        )
    return sqlite3.connect(f"{template.as_uri()}?mode=ro", uri=True)
