"""The migrated SQLite template cache shared by test sessions (tests/conftest.py)."""

import fcntl

import pytest

from tests.support.sqlite_template import open_template, remove_unused_templates


def _template(directory, digest):
    path = directory / f"govtic-test-template-{digest}.sqlite3"
    path.write_bytes(b"migrated")
    return path


def test_a_build_removes_only_the_templates_no_other_session_holds(tmp_path):
    current, held, unused = (_template(tmp_path, digest) for digest in ("aaaa", "bbbb", "cccc"))
    with open(f"{held}.use", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_SH)  # another session still loads this one
        remove_unused_templates(current)
    assert current.exists() and held.exists() and not unused.exists()


def test_a_missing_or_empty_template_fails_loudly_instead_of_loading_an_empty_database(tmp_path):
    missing = tmp_path / "govtic-test-template-gone.sqlite3"
    with pytest.raises(RuntimeError, match="missing or empty"):
        open_template(missing)
    assert not missing.exists()
    missing.touch()
    with pytest.raises(RuntimeError, match="missing or empty"):
        open_template(missing)
