from __future__ import annotations

import hashlib
import re
import threading
import warnings
from tempfile import TemporaryDirectory

import pytest
from django.contrib.auth import get_user_model
from django.core.servers.basehttp import ThreadedWSGIServer
from django.test import override_settings
from django.test.testcases import LiveServerThread

from core.models import OrganizationUnit, Role, RoleAssignment

pytest_plugins = ["tests.support.planning_workspace", "tests.support.unit_scope"]


class SerializedWSGIServer(ThreadedWSGIServer):
    """The live server shares the in-memory SQLite connection with every request thread.

    Concurrent browser requests would interleave savepoints on that single
    connection ("no such savepoint", broken atomic blocks), so each request is
    handled and its response consumed and closed under one lock.
    """

    def set_app(self, application):
        lock = threading.Lock()

        def app(environ, start_response):
            # ponytail: buffers whole responses; stream if a test ever needs SSE.
            with lock:
                response = application(environ, start_response)
                try:
                    return [b"".join(response)]
                finally:
                    if hasattr(response, "close"):
                        response.close()

        super().set_app(app)


LiveServerThread.server_class = SerializedWSGIServer


@pytest.fixture(scope="session", autouse=True)
def private_test_media():
    with TemporaryDirectory(prefix="igovmanager-test-media-") as directory:
        with override_settings(MEDIA_ROOT=directory):
            yield


@pytest.fixture
def client():
    from tests.support.client import NavigationClient

    return NavigationClient()


@pytest.fixture
def unit(request):
    from tests.support import planning_workspace

    if planning_workspace.active_world is not None:
        # A module-scoped planning world already holds the unique "TIC" unit.
        return OrganizationUnit.objects.get(pk=planning_workspace.active_world[0].pk)
    return OrganizationUnit.objects.create(code="TIC", name="Information Technology")


@pytest.fixture
def other_unit():
    return OrganizationUnit.objects.create(code="ADM", name="Administration")


@pytest.fixture
def django_capture_on_commit_callbacks(django_capture_on_commit_callbacks):
    """Callbacks queued before a capture block never run in a test transaction: the block starts afresh.

    reconcile_after_commit joins one pending callback per transaction; without this a call inside the
    block would join a callback of the test's setup that the block does not capture.
    """
    from contextlib import contextmanager

    from django.db import transaction

    @contextmanager
    def capture(*args, **kwargs):
        transaction.get_connection()._work_pending_reconciliation = None
        transaction.get_connection()._bpms_pending_reprojections = None
        with django_capture_on_commit_callbacks(*args, **kwargs) as callbacks:
            yield callbacks

    return capture


@pytest.fixture
def user_factory(request):
    counter = 0

    def create(*, role=Role.VIEWER, unit=None, superuser=False, username=None):
        nonlocal counter
        counter += 1
        user = get_user_model().objects.create_user(
            username=username or f"user{counter}",
            password="correct-horse-battery-staple",
            is_superuser=superuser,
            is_staff=superuser,
        )
        if role and not superuser:
            RoleAssignment.objects.create(user=user, role=role, unit=unit)
        locale = request.node.get_closest_marker("locale")
        if locale is None or locale.args:
            from core.models import UserIdentity

            UserIdentity.objects.filter(user=user).update(
                preferred_language=locale.args[0] if locale else "en"
            )
        return user

    return create


@pytest.fixture(autouse=True)
def default_ui_language(request):
    """Run the UI suite in English (the source language); locale tests cover Portuguese and Spanish."""
    locale = request.node.get_closest_marker("locale")
    if (locale and not locale.args) or ("unit" in request.node.path.parts and not locale):
        yield
        return
    from django.utils import translation

    if "client" in request.fixturenames:
        request.getfixturevalue("client").defaults["HTTP_ACCEPT_LANGUAGE"] = (
            locale.args[0] if locale else "en"
        )
    with translation.override(locale.args[0] if locale else "en"):
        yield


@pytest.fixture(autouse=True)
def canonical_lock_order(request):
    """PostgreSQL tests fail on an advisory lock taken out of the canonical order."""
    node = request.node
    if node.get_closest_marker("postgres") is None or node.get_closest_marker("no_lock_order_guard"):
        yield
        return
    from tests.support import lock_order

    with lock_order.canonical_lock_order():
        yield


def pytest_addoption(parser):
    parser.addoption("--run-browser", action="store_true", help="Run browser scenarios")
    parser.addoption("--run-external", action="store_true", help="Run external-service scenarios")
    parser.addoption(
        "--run-slow", action="store_true", help="Run slow tooling, subprocess and migration checks"
    )


def pytest_itemcollected(item):
    if "migrations" in item.path.relative_to(item.config.rootpath).parts:
        item.add_marker(pytest.mark.migration)
        if item.path.name != "test_initial_migrations.py":
            item.add_marker(pytest.mark.slow)


@pytest.hookimpl(trylast=True)
def pytest_collection_modifyitems(config, items):
    if config.option.collectonly:
        return
    from django.db import connection

    expression = config.option.markexpr
    selected, deselected = [], []
    for item in items:
        requirements = {
            name for name in ("browser", "external", "slow", "postgres") if item.get_closest_marker(name)
        }
        unavailable = set()
        for name in ("browser", "external", "slow"):
            if name in requirements and not config.getoption(f"--run-{name}"):
                unavailable.add(name)
        if "postgres" in requirements and connection.vendor != "postgresql":
            if "postgres" in expression:
                raise pytest.UsageError(
                    "PostgreSQL tests require --ds=tests.settings.postgres and disposable database credentials"
                )
            unavailable.add("postgres")
        (deselected if unavailable else selected).append(item)
    if connection.vendor != "sqlite":
        from tests.support.planning_workspace import _transactional

        # A kept database is serialized as found: after an interrupted run it holds append-only
        # audit rows the next setup cannot overwrite, after a clean one it lacks the seed rows.
        if config.option.reuse_db and not config.option.create_db:
            config.option.create_db = True
            warnings.warn(
                pytest.PytestWarning("--reuse-db recreates the PostgreSQL test database"), stacklevel=1
            )

        # No migrated template outside SQLite: a transactional test's flush would leave the next
        # one without data-migration rows (reference values), and mixing serialized and plain
        # flushes duplicates content types. Reload the serialized migrated state before every
        # transactional test instead; pytest-django runs them after the rest.
        for item in selected:
            if _transactional(item):
                marker = item.get_closest_marker("django_db")
                options = {
                    **(marker.kwargs if marker else {}),
                    "transaction": True,
                    "serialized_rollback": True,
                }
                item.add_marker(pytest.mark.django_db(**options), append=False)
    items[:] = selected
    config.hook.pytest_deselected(items=deselected)


def _migration_manifest(app_paths):
    """Hash every migration plus the project helper modules the migrations import, one entry per file.

    Model modules are skipped: migrations only reference their default/upload-path
    callables and mixins, which don't change a freshly migrated database, and
    hashing them would force a rebuild on every model edit.
    """
    from pathlib import Path

    import django

    base = Path(__file__).resolve().parent.parent
    files = sorted(path for app in app_paths for path in Path(app).glob("migrations/*.py"))
    imported = {
        base / (module.replace(".", "/") + ".py")
        for path in files
        for module in re.findall(r"^\s*(?:from|import)\s+([\w.]+)", path.read_text(), re.M)
        if not module.endswith("models")
    }
    manifest = {"django": django.__version__}
    for path in files + sorted(p for p in imported if p.is_file()):
        manifest[str(path.relative_to(base))] = hashlib.sha256(path.read_bytes()).hexdigest()
    # Frozen data used by catalog migrations must invalidate cached DB templates too.
    for path in sorted((base / "compliance" / "reference_data").glob("*/*.json*")):
        manifest[str(path.relative_to(base))] = hashlib.sha256(path.read_bytes()).hexdigest()
    return manifest


@pytest.fixture(scope="session")
def django_db_modify_db_settings(django_db_modify_db_settings_parallel_suffix, django_db_use_migrations):
    """Build the test DB once from a migrated template shared by sessions and workers.

    Replaying all migrations costs ~4 minutes per session/worker. The first run
    keeps the migrated schema and data in a temp-dir template keyed by the
    migration digest; later runs copy it in with the SQLite backup API and
    re-emit post_migrate, so catalog-seeding receivers still see current code.
    A new digest starts from the previous template when its migrations are all
    unchanged and applies only the added ones (seconds instead of minutes).
    PostgreSQL keeps the template as a database and clones it (_clone_postgres_template).
    """
    if not django_db_use_migrations:
        yield
        return

    import fcntl
    import json
    import sqlite3
    import tempfile
    from contextlib import ExitStack, closing
    from pathlib import Path

    from django.apps import apps
    from django.core import management
    from django.db import connections

    from tests.support.sqlite_template import load_base_template, remove_unused_templates

    original = management.call_command

    def call_command(name, *args, **options):
        connection = connections[options.get("database", "default")]
        if (
            name != "migrate"
            or not options.get("run_syncdb")
            or connection.vendor not in ("sqlite", "postgresql")
        ):
            return original(name, *args, **options)
        management.call_command = original  # only the test-DB creation migrate
        manifest = _migration_manifest(app.path for app in apps.get_app_configs())
        digest = hashlib.sha256(json.dumps(manifest, sort_keys=True).encode()).hexdigest()[:16]
        if connection.vendor == "postgresql":
            return _clone_postgres_template(
                connection, manifest, digest, lambda: original(name, *args, **options)
            )
        template = Path(tempfile.gettempdir()) / f"govtic-test-template-{digest}.sqlite3"
        connection.ensure_connection()
        # Shared until the session ends, so another digest's build leaves this template in place.
        fcntl.flock(held.enter_context(open(f"{template}.use", "a")), fcntl.LOCK_SH)
        _template.append(template)
        with open(f"{template}.lock", "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            if not template.exists() or template.stat().st_size == 0:
                base = load_base_template(template, manifest, connection.connection)
                original(name, *args, **options)
                partial = template.with_suffix(".partial")
                with closing(sqlite3.connect(partial)) as target:
                    connection.connection.backup(target)
                Path(f"{template}.json").write_text(json.dumps(manifest))
                partial.replace(template)
                remove_unused_templates(template, keep=base)
                return None
        _load_template(connection)
        return None

    management.call_command = call_command
    with ExitStack() as held:
        connection = connections["default"]
        if connection.vendor == "postgresql":
            from tests.support.postgres_snapshot import preserve_serialized_state

            held.enter_context(preserve_serialized_state(connection))
        yield
    management.call_command = original


def _clone_postgres_template(connection, manifest, digest, migrate):
    """Recreate the empty test database from ``test_govtic_template_<digest>`` with CREATE DATABASE ... TEMPLATE.

    A missing template is built from the largest other one whose migrations (its comment) are all unchanged,
    or from a full migrate, then kept for later sessions and workers; older templates not in use are dropped.
    """
    import json

    from django.apps import apps
    from django.core.management.sql import emit_post_migrate_signal
    from django.db import DatabaseError

    quote = connection.ops.quote_name
    name, template = connection.settings_dict["NAME"], f"test_govtic_template_{digest}"
    connection.close()
    with connection._nodb_cursor() as cursor:
        cursor.execute(
            "SELECT pg_advisory_lock(hashtext('govtic-test-template'))"
        )  # released with the session
        cursor.execute("SELECT datname, shobj_description(oid, 'pg_database') FROM pg_database")
        templates = {
            database: json.loads(comment or "{}")
            for database, comment in cursor.fetchall()
            if database.startswith("test_govtic_template_")
        }
        bases = [
            (len(applied), database)
            for database, applied in templates.items()
            if applied.items() <= manifest.items()
        ]
        base = template if template in templates else max(bases, default=(0, None))[1]
        if base:
            cursor.execute(f"DROP DATABASE {quote(name)}")
            cursor.execute(f"CREATE DATABASE {quote(name)} TEMPLATE {quote(base)}")
        if base == template:
            emit_post_migrate_signal(0, False, connection.alias, apps=apps, plan=[])
            return None
        migrate()
        connection.close()
        cursor.execute(f"CREATE DATABASE {quote(template)} TEMPLATE {quote(name)}")
        cursor.execute(f"COMMENT ON DATABASE {quote(template)} IS %s", [json.dumps(manifest)])
        for stale in templates.keys() - {base}:
            try:
                cursor.execute(f"DROP DATABASE {quote(stale)}")
            except DatabaseError:  # another session is cloning it
                pass
    return None


_template: list = []  # the migrated SQLite template path, once the test DB is built


def _load_template(connection):
    from contextlib import closing

    from django.apps import apps
    from django.contrib.contenttypes.models import ContentType
    from django.core.management.sql import emit_post_migrate_signal

    from tests.support.sqlite_template import open_template

    with closing(open_template(_template[0])) as source:
        source.backup(connection.connection)
    ContentType.objects.clear_cache()
    emit_post_migrate_signal(0, False, connection.alias, apps=apps, plan=[])


@pytest.hookimpl(wrapper=True)
def pytest_runtest_teardown(item, nextitem):
    """A transactional test's flush drops migration-seeded rows (access roles, reference data).

    Reload the template so later tests on this worker see the migrated state again.
    """
    result = yield
    if _template and nextitem is not None:
        from pytest_django.plugin import blocking_manager_key

        from tests.support.planning_workspace import _transactional

        if _transactional(item):
            from django.db import connection

            with item.config.stash[blocking_manager_key].unblock():
                _load_template(connection)
    elif not _template:
        from django.db import connection
        from pytest_django.plugin import blocking_manager_key

        from tests.support.planning_workspace import _transactional

        if (
            connection.vendor == "postgresql"
            and _transactional(item)
            and getattr(connection, "_govtic_snapshot_restore_active", False)
        ):
            # Work-stealing may run an ordinary rollback test after a
            # transactional one. Its flush must not leave that test without
            # migration-seeded roles and reference data. Keep the baseline
            # even when nextitem is unknown until the worker receives work.
            # Session teardown may already have destroyed the last worker DB.
            with item.config.stash[blocking_manager_key].unblock():
                connection.creation.deserialize_db_from_string(connection._test_serialized_contents)
    return result
