"""The migrated SQLite template cache shared by test sessions (tests/conftest.py)."""

import fcntl
import json
import sqlite3
from contextlib import closing

import pytest

from tests.support.sqlite_template import load_base_template, open_template, remove_unused_templates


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


def test_a_new_digest_starts_from_the_largest_template_whose_migrations_are_all_unchanged(tmp_path):
    def built(digest, manifest, rows):
        path = tmp_path / f"govtic-test-template-{digest}.sqlite3"
        with closing(sqlite3.connect(path)) as db:
            db.execute("CREATE TABLE applied (name)")
            db.executemany("INSERT INTO applied VALUES (?)", [(row,) for row in rows])
            db.commit()
        path.with_name(path.name + ".json").write_text(json.dumps(manifest))
        return path

    built("aaaa", {"0001": "x"}, ["0001"])
    largest = built("bbbb", {"0001": "x", "0002": "y"}, ["0001", "0002"])
    built("cccc", {"0001": "x", "0002": "y", "0003": "edited"}, ["0001", "0002", "0003"])
    current = tmp_path / "govtic-test-template-dddd.sqlite3"
    with closing(sqlite3.connect(":memory:")) as db:
        assert load_base_template(current, {"0001": "x", "0002": "y", "0003": "z"}, db) == largest
        assert [row for (row,) in db.execute("SELECT name FROM applied")] == ["0001", "0002"]
        assert load_base_template(current, {"0001": "changed"}, db) is None
