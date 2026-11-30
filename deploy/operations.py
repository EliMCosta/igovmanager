"""Single-host maintenance controller. Run with the project's virtual environment."""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tarfile
import time
from datetime import UTC, datetime
from pathlib import Path

from dotenv import dotenv_values

ROOT = Path(__file__).resolve().parent.parent
DIGEST = re.compile(r"^.+@sha256:[0-9a-f]{64}$")
DEFAULT_SUBNET = "10.89.240.0/24"  # compose.yml default
SPLIT_WORKER_MIGRATION = ("core", "0016_backgroundjob_queue_and_heartbeat")


class MaintenanceLockedError(RuntimeError):
    pass


def _caller_cwd() -> Path:
    caller = os.environ.get("GOVTIC_CALLER_CWD", "").strip()
    return Path(caller) if caller else Path.cwd()


def _resolve_caller_path(value) -> Path:
    path = Path(value)
    return path.resolve() if path.is_absolute() else (_caller_cwd() / path).resolve()


def _resolve_root_path(value) -> Path:
    path = Path(value)
    return path.resolve() if path.is_absolute() else (ROOT / path).resolve()


def atomic_json(path, value):
    temporary = path.with_suffix(".tmp")
    with temporary.open("w") as stream:
        stream.write(json.dumps(value, indent=2))
        stream.flush()
        os.fsync(stream.fileno())
    temporary.replace(path)


def checksum(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def bundle_members(media_storage):
    # Object-storage media is protected by bucket versioning/replication, not the recovery set.
    members = {"database.dump", "configuration.tar"}
    return members if media_storage == "s3" else members | {"private-media.tar"}


def validate_bundle(directory):
    manifest_path = directory / "MANIFEST.json"
    if manifest_path.is_symlink() or not manifest_path.is_file():
        raise ValueError("Unsafe or unexpected backup members")
    manifest = json.loads(manifest_path.read_text())
    expected = bundle_members(manifest.get("media_storage", "filesystem"))
    if set(path.name for path in directory.iterdir()) != expected | {"MANIFEST.json"}:
        raise ValueError("Unsafe or unexpected backup members")
    if manifest.get("format") != "govtic-backup-v3":
        raise ValueError("Unsupported backup format; use a v3 recovery set")
    if set(manifest.get("checksums", {})) != expected:
        raise ValueError("Invalid backup member set")
    for name in expected:
        path = directory / name
        if path.is_symlink() or not path.is_file() or checksum(path) != manifest["checksums"][name]:
            raise ValueError(f"Backup checksum mismatch: {name}")
    if not DIGEST.fullmatch(manifest["image"]):
        raise ValueError("Backup must identify an immutable application image")
    return manifest


class Operations:
    def __init__(self, env_file):
        self.env_file = _resolve_caller_path(env_file)
        if not self.env_file.is_file() or self.env_file.stat().st_mode & 0o077:
            raise ValueError("The environment file must exist and have mode 0600")
        self.env = {
            **os.environ,
            **{key: value for key, value in dotenv_values(self.env_file).items() if value is not None},
        }
        # Explicit process environment overrides file settings, matching Compose.
        self.env.update(os.environ)
        self.project = self.env.get("COMPOSE_PROJECT_NAME", "govtic")
        self.media_storage = "s3" if self.env.get("MEDIA_S3_BUCKET", "").strip() else "filesystem"
        if not re.fullmatch(r"[a-z0-9][a-z0-9_-]*", self.project):
            raise ValueError("Invalid Compose project name")
        self.files = [
            _resolve_root_path(name)
            for name in self.env.get("COMPOSE_FILE", "compose.yml").split(":")
            if name
        ]
        configured_backups = self.env.get("BACKUP_DIR", "").strip()
        self.directory = (
            _resolve_root_path(configured_backups) if configured_backups else (ROOT / "backups").resolve()
        )
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(self.directory, 0o700)
        self.state = self.directory / f"{self.project}-operations.json"
        self.image = self.env.get("GOVTIC_IMAGE", "")
        self.maintenance = False
        self._legacy_starting = False
        # Scheduled recovery sets and drills are opt-in; upgrades always keep their rollback set.
        self.backups = self.env.get("BACKUP_ENABLED", "false").lower() == "true"
        self.engine = self.env.get("CONTAINER_ENGINE") or ("podman" if shutil.which("podman") else "docker")
        if self.engine not in {"podman", "docker"}:
            raise ValueError("CONTAINER_ENGINE must be podman or docker")
        if self.engine == "docker":
            # Docker has no k8s-file driver; json-file takes the same max-size option.
            self.env.setdefault("LOG_DRIVER", "json-file")

    def run(self, args, *, input=None, stdin=None, output=None, timeout=None):
        result = subprocess.run(
            args,
            env=self.env,
            cwd=ROOT,
            input=input,
            stdin=stdin,
            stdout=output or subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=timeout,
            check=False,
        )
        if result.returncode:
            # Never print subprocess command arguments/environment/output: they may contain secrets.
            raise RuntimeError(
                f"{Path(args[0]).name} operation failed (exit {result.returncode}); inspect the service status"
            )
        return result.stdout or b""

    def compose_command(self):
        command = ["podman-compose"] if self.engine == "podman" else ["docker", "compose"]
        command += ["--profile", "operations"]
        if self._legacy_starting:
            command += ["--profile", "legacy"]
        command += ["--env-file", str(self.env_file), "-p", self.project]
        for path in self.files:
            command += ["-f", str(path)]
        return command

    def compose(self, *args, **kwargs):
        return self.run([*self.compose_command(), *args], **kwargs)

    def app(self, *args, owner=False, mounts=(), **kwargs):
        command = ["run", "--rm", "--no-deps", "-T"]
        if not owner:
            # Maintenance steps run while pgbouncer is stopped; connect directly to postgres
            # using the least-privilege runtime role from the web service definition.
            command += [
                "-e",
                "POSTGRES_HOST=postgres",
                "-e",
                "POSTGRES_PORT=5432",
                "-e",
                "PGBOUNCER_ENABLED=false",
            ]
        for mount in mounts:
            command += ["-v", mount]
        return self.compose(
            *command, "--entrypoint", "python", "maintenance" if owner else "web", *args, **kwargs
        )

    def psql(self, query):
        return (
            self.compose(
                "exec",
                "-T",
                "postgres",
                "psql",
                "-X",
                "-v",
                "ON_ERROR_STOP=1",
                "-At",
                "-U",
                self.env.get("POSTGRES_USER", "govtic"),
                "-d",
                self.env.get("POSTGRES_DB", "govtic"),
                "-c",
                query,
            )
            .decode()
            .strip()
        )

    def inspect(self, service):
        ids = (
            self.run(
                [
                    self.engine,
                    "ps",
                    "-a",
                    "--filter",
                    # podman-compose also sets the Docker Compose labels.
                    f"label=com.docker.compose.project={self.project}",
                    "--filter",
                    f"label=com.docker.compose.service={service}",
                    # Docker labels `compose run` containers with the service too; podman-compose sets no oneoff.
                    *(
                        ["--filter", "label=com.docker.compose.oneoff=False"]
                        if self.engine == "docker"
                        else []
                    ),
                    "--format",
                    "{{.ID}}",
                ]
            )
            .decode()
            .split()
        )
        return json.loads(self.run([self.engine, "inspect", ids[0]]))[0] if ids else None

    def image_id(self, reference):
        return json.loads(self.run([self.engine, "image", "inspect", reference]))[0]["Id"]

    APP_SERVICES = ("pgbouncer", "web", "worker-realtime", "worker-heavy", "scheduler", "proxy")
    LEGACY_APP_SERVICES = ("web", "worker", "proxy")
    IMAGE_SERVICES = frozenset({"web", "worker", "worker-realtime", "worker-heavy", "scheduler"})
    START_ORDER = ("pgbouncer", "web", "worker", "worker-realtime", "worker-heavy", "scheduler", "proxy")

    def running(self):
        return [
            name for name in self.START_ORDER if (info := self.inspect(name)) and info["State"]["Running"]
        ]

    def stop(self):
        # Stop ingress first; cached responses must not conceal maintenance.
        self.maintenance = True
        self.compose("stop", "proxy", "worker-realtime", "worker-heavy", "scheduler", "web", "pgbouncer")
        legacy_worker = self.inspect("worker")
        if legacy_worker and legacy_worker.get("State", {}).get("Running"):
            self.run([self.engine, "stop", "--time", "960", legacy_worker["Id"]])

    def initialize_private_media(self):
        if self.media_storage == "filesystem":
            self.compose("run", "--rm", "--no-deps", "-T", "media-init")

    @contextlib.contextmanager
    def legacy_environment(self):
        previous = self.env
        self.env = {
            **previous,
            "POSTGRES_POOL_HOST": "postgres",
            "POSTGRES_POOL_PORT": "5432",
            "PGBOUNCER_ENABLED": "false",
        }
        self._legacy_starting = True
        try:
            yield
        finally:
            self._legacy_starting = False
            self.env = previous

    def start(self, services):
        # Never let an application deployment implicitly recreate PostgreSQL.
        # Publish ingress only after PgBouncer and all serving processes have passed health.
        environment = self.legacy_environment() if "worker" in services else contextlib.nullcontext()
        with environment:
            self._start_services(services)

    def _start_services(self, services):
        for service in self.START_ORDER:
            if service not in services:
                continue
            self.compose("up", "-d", "--no-build", "--no-deps", "--force-recreate", service)
            if service == "pgbouncer":
                self.wait_healthy(service)
            elif service in self.IMAGE_SERVICES:
                self.wait_healthy(service)
                if self.inspect(service)["Image"] != self.image_id(self.env["GOVTIC_IMAGE"]):
                    raise RuntimeError(f"{service} is not running the selected immutable image")

    def wait_healthy(self, service):
        for _ in range(90):
            info = self.inspect(service)
            if info and info["State"].get("Health", {}).get("Status") == "healthy":
                return
            time.sleep(2)
        raise RuntimeError(f"{service} did not become healthy")

    def preflight(self, *, offline=False):
        if not DIGEST.fullmatch(self.image):
            raise ValueError("GOVTIC_IMAGE must use an immutable digest")
        if self.backups and not self.env.get("BACKUP_CONFIG_PATHS"):
            raise ValueError("BACKUP_CONFIG_PATHS must list the external recovery configuration")
        self.run([self.engine, "image", "inspect", self.image])
        self.app("manage.py", "production_check", *(["--offline"] if offline else []))

    @contextlib.contextmanager
    def lock(self, *, timeout: float = 0.0):
        # One lock per host/account, shared by projects and all operation entrypoints.
        lock_dir = Path.home() / ".local/state/govtic"
        lock_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        deadline = time.monotonic() + max(0.0, float(timeout))
        with (lock_dir / "maintenance.lock").open("a") as lock:
            while True:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError as exc:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise MaintenanceLockedError(
                            "Another iGovManager maintenance operation is active"
                        ) from exc
                    time.sleep(min(0.25, remaining))
            yield

    def configuration(self, destination):
        paths = [self.env_file, *self.files, ROOT / "nginx", ROOT / "deploy"]
        paths += [
            Path(value).resolve()
            for value in self.env.get("BACKUP_CONFIG_PATHS", "").split(os.pathsep)
            if value
        ]
        with tarfile.open(destination, "w") as archive:
            for index, path in enumerate(paths):
                if not path.exists():
                    raise ValueError(f"Recovery configuration path is missing: {path}")
                for item in [path] if path.is_file() else sorted(path.rglob("*")):
                    if item.is_dir():
                        continue
                    if item.is_symlink() or not item.is_file():
                        raise ValueError("Recovery configuration must contain regular files, not symlinks")
                    archive.add(
                        item,
                        arcname=f"{index}/{item.name if path.is_file() else item.relative_to(path)}",
                        recursive=False,
                    )

    def backup(self, *, resume=True, rollback=False):
        self.preflight()
        running = self.running()
        actual = self.inspect("web")
        if actual and actual["Image"] != self.image_id(self.image):
            raise ValueError("Configured image does not match the installed release")
        name = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ") + "-" + os.urandom(3).hex()
        target = self.directory / f".partial-{name}"
        target.mkdir(mode=0o700)
        stopped = False
        try:
            self.configuration(target / "configuration.tar")
            self.stop()
            stopped = True
            checkpoint = json.loads(self.app("manage.py", "verify_audit"))
            migrations = json.loads(
                self.psql(
                    "SELECT coalesce(json_agg(t ORDER BY app,name),'[]') FROM (SELECT app,name FROM django_migrations) t"
                )
            )
            version = int(self.psql("SHOW server_version_num"))
            with (target / "database.dump").open("wb") as output:
                self.compose(
                    "exec",
                    "-T",
                    "postgres",
                    "pg_dump",
                    "-Fc",
                    # Uncompressed so the enterprise backup software can deduplicate it.
                    "-Z0",
                    "--no-owner",
                    "--no-acl",
                    "-U",
                    self.env.get("POSTGRES_USER", "govtic"),
                    "-d",
                    self.env.get("POSTGRES_DB", "govtic"),
                    output=output,
                )
            if self.media_storage == "filesystem":
                self.initialize_private_media()
                with (target / "private-media.tar").open("wb") as output:
                    self.compose(
                        "run",
                        "--rm",
                        "--no-deps",
                        "-T",
                        "--entrypoint",
                        "tar",
                        "web",
                        "-C",
                        "/app/private-media",
                        "-cf",
                        "-",
                        ".",
                        output=output,
                    )
            manifest = {
                "format": "govtic-backup-v3",
                "created_at": datetime.now(UTC).isoformat(),
                "image": self.image,
                "postgres_version": version,
                "database_bytes": int(self.psql("SELECT pg_database_size(current_database())")),
                "migrations": migrations,
                "audit": checkpoint,
                "project": self.project,
                "media_storage": self.media_storage,
                "services": running,
                "checksums": {name: checksum(target / name) for name in bundle_members(self.media_storage)},
            }
            atomic_json(target / "MANIFEST.json", manifest)
            validate_bundle(target)
        except BaseException:
            shutil.rmtree(target, ignore_errors=True)
            raise
        finally:
            if stopped and resume:
                self.start(running)
        # Publish atomically: the backup software only ever sees complete sets.
        # Rollback sets are retired by operators after release acceptance.
        published = self.directory / ("rollback" if rollback else "sets") / name
        published.parent.mkdir(mode=0o700, exist_ok=True)
        target.replace(published)
        if not rollback:
            # Names sort chronologically; the backup software keeps history.
            for old in sorted(published.parent.iterdir())[:-2]:
                shutil.rmtree(old)
            atomic_json(
                self.directory / f"{self.project}-backup-status.json",
                {
                    "status": "ok",
                    "timestamp": datetime.fromisoformat(manifest["created_at"]).timestamp(),
                    "set": str(published),
                },
            )
        return str(published)

    def load(self, reference):
        if not reference:
            raise ValueError("Supply the path of a recovery set directory")
        bundle = _resolve_caller_path(reference)
        if not bundle.is_dir():
            raise ValueError("Supply the path of a recovery set directory")
        manifest = validate_bundle(bundle)
        return bundle, manifest

    def restore(self, reference, *, allow_major_upgrade=False):
        if self.env.get("CONFIRM_RESTORE") != self.project:
            raise ValueError("Set CONFIRM_RESTORE to the exact target Compose project name")
        bundle, manifest = self.load(reference)
        if self.image != manifest["image"]:
            raise ValueError("Set GOVTIC_IMAGE to the backup's immutable image before restoration")
        self.run([self.engine, "image", "inspect", self.image])
        target_version = int(self.psql("SHOW server_version_num"))
        source_major, target_major = manifest["postgres_version"] // 10000, target_version // 10000
        if source_major != target_major and (not allow_major_upgrade or target_major < source_major):
            raise ValueError(
                "Database major mismatch; use a separate target and --allow-major-upgrade for a supported forward migration"
            )
        if source_major != target_major and self.psql("SELECT to_regclass('public.django_migrations')"):
            raise ValueError("A PostgreSQL major upgrade requires a fresh, separately provisioned target")
        media_storage = manifest.get("media_storage", "filesystem")
        if media_storage != self.media_storage:
            raise ValueError(
                f"Backup media storage ({media_storage}) does not match the target ({self.media_storage})"
            )
        filesystem_media = media_storage == "filesystem"
        with (bundle / "database.dump").open("rb") as stream:
            self.compose("exec", "-T", "postgres", "pg_restore", "--list", stdin=stream)
        if filesystem_media:
            with (bundle / "private-media.tar").open("rb") as stream:
                self.app(
                    "deploy/restore_media.py",
                    "--validate",
                    "-",
                    "/app/private-media",
                    stdin=stream,
                )
        # Check DB free space before destructive operations (dump compression is not a reliable size estimate).
        required = int(manifest.get("database_bytes", (bundle / "database.dump").stat().st_size * 5))
        free = int(
            self.compose(
                "exec",
                "-T",
                "postgres",
                "sh",
                "-c",
                "df -Pk /var/lib/postgresql/data | awk 'NR==2 {printf \"%.0f\", $4 * 1024}'",
            )
            .decode()
            .strip()
        )
        if free < required:
            raise ValueError("Insufficient PostgreSQL volume space for restoration")
        self.stop()
        # Keep the upgrade's images so that a failed rollback can be retried.
        previous = json.loads(self.state.read_text()) if self.state.exists() else {}
        kept = {key: previous[key] for key in ("previous_image", "candidate_image") if key in previous}
        atomic_json(
            self.state, {**kept, "status": "restore_in_progress", "set": str(bundle), "image": self.image}
        )
        # No restart handler from this point: database and media must agree.
        if filesystem_media:
            self.initialize_private_media()
            with (bundle / "private-media.tar").open("rb") as stream:
                staging = (
                    self.app(
                        "deploy/restore_media.py",
                        "--stage",
                        "-",
                        "/app/private-media",
                        stdin=stream,
                    )
                    .decode()
                    .strip()
                )
        else:
            staging = None
        database = self.env.get("POSTGRES_DB", "govtic")
        owner = self.env.get("POSTGRES_USER", "govtic")
        self.compose("exec", "-T", "postgres", "dropdb", "--if-exists", "--force", "-U", owner, database)
        self.compose("exec", "-T", "postgres", "createdb", "-U", owner, "-O", owner, database)
        with (bundle / "database.dump").open("rb") as stream:
            # subprocess stdin streaming avoids retaining a database dump in memory.
            self.restore_database(stream, owner, database)
        if staging:
            self.app("deploy/restore_media.py", "--publish", staging, "/app/private-media")
            self.initialize_private_media()
        self.app("-m", "deploy.provision_database", owner=True)
        self.app("manage.py", "migrate", "--check")
        self.app(
            "manage.py",
            "verify_audit",
            "--expected-id",
            str(manifest["audit"]["head_id"]),
            "--expected-hash",
            manifest["audit"]["head_hash"],
        )
        restored = json.loads(
            self.psql(
                "SELECT coalesce(json_agg(t ORDER BY app,name),'[]') FROM (SELECT app,name FROM django_migrations) t"
            )
        )
        if restored != manifest["migrations"]:
            raise ValueError("Restored migration state does not match the backup")
        self.app("manage.py", "collectreleaseassets", owner=False)
        self.app("manage.py", "production_check")
        self.clear_cache()
        split_workers = any((row["app"], row["name"]) == SPLIT_WORKER_MIGRATION for row in restored)
        self.start(list(self.APP_SERVICES if split_workers else self.LEGACY_APP_SERVICES))
        atomic_json(self.state, {"status": "restored", "set": str(bundle), "image": self.image})

    def restore_database(self, stream, owner, database):
        command = [
            *self.compose_command(),
            "exec",
            "-T",
            "postgres",
            "pg_restore",
            "--no-owner",
            "--no-acl",
            "--exit-on-error",
            "--single-transaction",
            "-U",
            owner,
            "-d",
            database,
        ]
        result = subprocess.run(
            command, stdin=stream, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, env=self.env, cwd=ROOT
        )
        if result.returncode:
            raise RuntimeError("Database restore failed; services remain stopped")

    def clear_cache(self):
        self.compose(
            "run",
            "--rm",
            "--no-deps",
            "--entrypoint",
            "sh",
            "proxy",
            "-c",
            "find /var/cache/nginx/govtic -mindepth 1 -delete",
        )

    def bootstrap(self):
        self.preflight(offline=True)
        self.compose("up", "-d", "postgres")
        self.wait_healthy("postgres")
        if self.psql("SELECT to_regclass('public.django_migrations')"):
            raise ValueError("Database already initialized; use upgrade")
        self.stop()
        self.initialize_private_media()
        self.app("manage.py", "migrate", "--noinput", owner=True)
        self.app("-m", "deploy.provision_database", owner=True)
        self.app("manage.py", "reconcile_work")
        self.app("manage.py", "collectreleaseassets")
        self.app("manage.py", "production_check")
        self.start(list(self.APP_SERVICES))
        atomic_json(self.state, {"status": "installed", "image": self.image})

    def upgrade(self, candidate):
        if not DIGEST.fullmatch(candidate) or candidate == self.image:
            raise ValueError("Supply a different immutable candidate image")
        self.run([self.engine, "image", "inspect", candidate])
        # The 2026-09-24 and 2026-10-20 releases replaced the migration history; older databases cannot migrate.
        if self.psql(
            "SELECT 1 FROM django_migrations WHERE (app, name) IN ("
            "('core', '0004_moduleconfiguration'), ('work', '0002_project_evidence_protection'), "
            "('governance', '0063_delete_governancesettings'), "
            "('core', '0004_procurement_documents_setting'), ('work', '0002_kpi_okr'), "
            "('governance', '0004_neutral_planning_labels')) LIMIT 1"
        ):
            raise ValueError("Fresh install required: this database predates the consolidated migrations")
        previous = self.image
        self.env["GOVTIC_IMAGE"] = candidate
        try:
            self.app("manage.py", "production_check", "--offline")
        finally:
            self.env["GOVTIC_IMAGE"] = previous
        # Keep a named local reference and a retention-exempt recovery set.
        # Operators retire older rollback points explicitly after acceptance.
        self.run([self.engine, "tag", previous, f"localhost/govtic-rollback-{self.project}:previous"])
        recovery = self.backup(resume=False, rollback=True)
        atomic_json(
            self.state,
            {
                "status": "upgrade_in_progress",
                "previous_image": previous,
                "candidate_image": candidate,
                "set": recovery,
            },
        )
        self.env["GOVTIC_IMAGE"] = candidate
        self.initialize_private_media()
        self.app("manage.py", "migrate", "--noinput", owner=True)
        self.app("-m", "deploy.provision_database", owner=True)
        self.app("manage.py", "reconcile_work")
        self.app("manage.py", "collectreleaseassets")
        self.app("manage.py", "production_check")
        self.clear_cache()
        self.start(list(self.APP_SERVICES))
        atomic_json(
            self.state,
            {"status": "upgraded", "previous_image": previous, "image": candidate, "set": recovery},
        )
        # Persist only the selected release; retain comments and unrelated settings.
        from dotenv import set_key

        set_key(self.env_file, "GOVTIC_IMAGE", candidate)

    def drill(self, reference=None):
        import yaml

        target_file = self.env.get("GOVTIC_DRILL_ENV_FILE")
        if not target_file:
            raise ValueError(
                "GOVTIC_DRILL_ENV_FILE must identify a separately provisioned recovery environment"
            )
        target_path = Path(target_file)
        if not target_path.is_absolute():
            env_relative = (self.env_file.parent / target_path).resolve()
            root_relative = (ROOT / target_path).resolve()
            caller_relative = _resolve_caller_path(target_path)
            target_path = (
                env_relative
                if env_relative.is_file()
                else root_relative
                if root_relative.is_file()
                else caller_relative
            )
        target = Operations(target_path)
        if target.project == self.project or not target.project.endswith("-drill"):
            raise ValueError("Recovery project must be distinct and end in -drill")
        if target.env.get("GOVTIC_SUBNET", DEFAULT_SUBNET) == self.env.get("GOVTIC_SUBNET", DEFAULT_SUBNET):
            raise ValueError("Drill GOVTIC_SUBNET must differ from production's")
        config = yaml.safe_load(target.compose("config"))
        if not config.get("networks", {}).get("default", {}).get("internal"):
            raise ValueError("Drill network must be internal to block production integration side effects")
        for key, volume in config.get("volumes", {}).items():
            # Docker Compose names every project volume PROJECT_KEY in its resolved config.
            if volume and (
                volume.get("external")
                or volume.get("name", f"{target.project}_{key}") != f"{target.project}_{key}"
            ):
                raise ValueError("Drill volumes must be isolated project-owned volumes")
        for service in config["services"].values():
            for mount in service.get("volumes", []):
                destination = mount.get("target", "") if isinstance(mount, dict) else mount.split(":")[1]
                source = mount.get("source", "") if isinstance(mount, dict) else mount.split(":")[0]
                if destination in {
                    "/app/private-media",
                    "/var/lib/postgresql/data",
                    "/app/staticfiles",
                    "/var/cache/nginx/govtic",
                } and source not in config.get("volumes", {}):
                    raise ValueError("Drill data mounts must use isolated named volumes")
            for port in service.get("ports", []):
                binding = port.get("host_ip", "") if isinstance(port, dict) else str(port).split(":")[0]
                if binding != "127.0.0.1":
                    raise ValueError("Drill ports must bind only to 127.0.0.1")
        if not reference:
            sets = sorted((self.directory / "sets").glob("*"))
            if not sets:
                raise ValueError("No local recovery set")
            reference = sets[-1]
        else:
            reference = _resolve_caller_path(reference)
        manifest = validate_bundle(Path(reference))
        if time.time() - datetime.fromisoformat(manifest["created_at"]).timestamp() > 86400:
            raise ValueError("Latest recovery point exceeds the 24-hour RPO")
        target.image = manifest["image"]
        target.env["GOVTIC_IMAGE"] = target.image
        target.env["CONFIRM_RESTORE"] = target.project
        started = time.monotonic()
        try:
            target.compose("up", "-d", "postgres")
            target.wait_healthy("postgres")
            target.restore(reference)
            # Check app-level delivery and queue processing without contacting production.
            target.app("manage.py", "check")
            elapsed = time.monotonic() - started
            if elapsed > 14400:
                raise ValueError("Recovery exceeded the four-hour RTO")
            atomic_json(
                self.directory / f"{self.project}-drill-status.json",
                {
                    "status": "ok",
                    "timestamp": time.time(),
                    "set": str(reference),
                    "elapsed_seconds": elapsed,
                },
            )
        finally:
            try:
                target.stop()
            finally:
                target.compose("stop", "postgres")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--env-file", default=os.getenv("GOVTIC_ENV_FILE", str(ROOT / ".env")))
    parser.add_argument("--lock-timeout", type=float, default=None)
    parser.add_argument(
        "action",
        choices=[
            "preflight",
            "bootstrap",
            "backup",
            "restore",
            "upgrade",
            "rollback",
            "verify-audit",
            "drill",
        ],
    )
    parser.add_argument("reference", nargs="?")
    parser.add_argument("--allow-major-upgrade", action="store_true")
    args = parser.parse_args()
    os.umask(0o077)
    ops = Operations(args.env_file)
    if args.action in {"backup", "drill"} and not ops.backups:
        raise ValueError("Backups are disabled; set BACKUP_ENABLED=true to enable recovery sets and drills")
    raw_lock_timeout = ops.env.get("GOVTIC_MAINTENANCE_LOCK_TIMEOUT", "").strip()
    lock_timeout = args.lock_timeout if args.lock_timeout is not None else float(raw_lock_timeout or "0")
    with ops.lock(timeout=lock_timeout):
        try:
            if args.action == "backup":
                print(json.dumps({"set": ops.backup()}))
            elif args.action == "preflight":
                ops.preflight()
            elif args.action == "bootstrap":
                ops.bootstrap()
            elif args.action == "restore":
                ops.restore(args.reference or "", allow_major_upgrade=args.allow_major_upgrade)
            elif args.action == "upgrade":
                ops.upgrade(args.reference or "")
            elif args.action == "rollback":
                state = json.loads(ops.state.read_text())
                ops.image = state["previous_image"]
                ops.env["GOVTIC_IMAGE"] = ops.image
                ops.restore(state["set"])
                from dotenv import set_key

                set_key(ops.env_file, "GOVTIC_IMAGE", ops.image)
            elif args.action == "verify-audit":
                checkpoint = json.loads(ops.app("manage.py", "verify_audit"))
                atomic_json(
                    ops.directory / f"{ops.project}-audit-status.json",
                    {**checkpoint, "timestamp": time.time()},
                )
            elif args.action == "drill":
                ops.drill(args.reference)
        except BaseException:
            status_name = {"verify-audit": "audit"}.get(args.action, args.action)
            atomic_json(
                ops.directory / f"{ops.project}-{status_name}-status.json",
                {"status": "failed", "timestamp": time.time()},
            )
            if ops.maintenance and args.action in {"restore", "upgrade", "rollback", "bootstrap"}:
                ops.stop()
            raise


if __name__ == "__main__":

    def interrupted(signum, frame):
        raise RuntimeError("Maintenance interrupted; inspect state before restarting services")

    signal.signal(signal.SIGTERM, interrupted)
    try:
        main()
    except (Exception, KeyboardInterrupt) as exc:
        print(json.dumps({"status": "failed", "error": str(exc)}), file=sys.stderr)
        raise SystemExit(1) from None
