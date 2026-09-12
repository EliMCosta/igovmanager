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
import tempfile
import time
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlsplit

from dotenv import dotenv_values

ROOT = Path(__file__).resolve().parent.parent
DIGEST = re.compile(r"^.+@sha256:[0-9a-f]{64}$")


def atomic_json(path, value):
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(value, indent=2))
    temporary.replace(path)


def checksum(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def validate_bundle(directory):
    if (directory / "MANIFEST.json").is_symlink() or set(path.name for path in directory.iterdir()) != {
        "MANIFEST.json",
        "database.dump",
        "private-media.tar",
        "configuration.tar",
    }:
        raise ValueError("Unsafe or unexpected backup members")
    manifest = json.loads((directory / "MANIFEST.json").read_text())
    if manifest.get("format") != "govtic-backup-v3":
        raise ValueError("Unsupported backup format; use a v3 recovery set")
    expected = {"database.dump", "private-media.tar", "configuration.tar"}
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
        self.env_file = Path(env_file).resolve()
        if not self.env_file.is_file() or self.env_file.stat().st_mode & 0o077:
            raise ValueError("The environment file must exist and have mode 0600")
        self.env = {
            **os.environ,
            **{key: value for key, value in dotenv_values(self.env_file).items() if value is not None},
        }
        # Explicit process environment overrides file settings, matching Compose.
        self.env.update(os.environ)
        self.project = self.env.get("COMPOSE_PROJECT_NAME", "govtic")
        if not re.fullmatch(r"[a-z0-9][a-z0-9_-]*", self.project):
            raise ValueError("Invalid Compose project name")
        self.files = [Path(name).resolve() for name in self.env.get("COMPOSE_FILE", "compose.yml").split(":")]
        self.directory = Path(self.env.get("BACKUP_DIR", str(ROOT / "backups"))).resolve()
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(self.directory, 0o700)
        self.state = self.directory / f"{self.project}-operations.json"
        self.image = self.env.get("GOVTIC_IMAGE", "")
        self.maintenance = False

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

    def compose(self, *args, **kwargs):
        command = [
            "podman-compose",
            "--profile",
            "operations",
            "--env-file",
            str(self.env_file),
            "-p",
            self.project,
        ]
        for path in self.files:
            command += ["-f", str(path)]
        return self.run([*command, *args], **kwargs)

    def app(self, *args, owner=False, mounts=(), **kwargs):
        command = ["run", "--rm", "--no-deps", "-T"]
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
                    "podman",
                    "ps",
                    "-a",
                    "--filter",
                    f"label=io.podman.compose.project={self.project}",
                    "--filter",
                    f"label=io.podman.compose.service={service}",
                    "--format",
                    "{{.ID}}",
                ]
            )
            .decode()
            .split()
        )
        return json.loads(self.run(["podman", "inspect", ids[0]]))[0] if ids else None

    def running(self):
        return [
            name
            for name in ("web", "worker", "proxy")
            if (info := self.inspect(name)) and info["State"]["Running"]
        ]

    def stop(self):
        # Stop ingress first; cached responses must not conceal maintenance.
        self.maintenance = True
        self.compose("stop", "proxy", "worker", "web")

    def start(self, services):
        # Never let an application deployment implicitly recreate PostgreSQL.
        # Publish ingress only after both serving processes have passed health.
        for service in ("web", "worker", "proxy"):
            if service not in services:
                continue
            self.compose("up", "-d", "--no-build", "--no-deps", "--force-recreate", service)
            if service in {"web", "worker"}:
                self.wait_healthy(service)
                expected = json.loads(self.run(["podman", "image", "inspect", self.env["GOVTIC_IMAGE"]]))[0][
                    "Id"
                ]
                if self.inspect(service)["Image"] != expected:
                    raise RuntimeError(f"{service} is not running the selected immutable image")

    def wait_healthy(self, service):
        for _ in range(90):
            info = self.inspect(service)
            if info and info["State"].get("Health", {}).get("Status") == "healthy":
                return
            time.sleep(2)
        raise RuntimeError(f"{service} did not become healthy")

    def restic(self, *args, work=None):
        if not self.env.get("RESTIC_REPOSITORY", "").startswith("s3:https://"):
            raise ValueError("RustFS repository must use verified HTTPS")
        image = self.env.get("RESTIC_IMAGE", "")
        if not DIGEST.fullmatch(image):
            raise ValueError("RESTIC_IMAGE must use an immutable digest")
        # Avoid S3 region discovery retrying bad credentials before authentication
        # can fail. RustFS uses us-east-1 unless the operator selects another region.
        self.env["AWS_DEFAULT_REGION"] = self.env.get("AWS_DEFAULT_REGION") or "us-east-1"
        container = f"govtic-restic-{self.project}-{os.urandom(6).hex()}"
        command = [
            "podman",
            "run",
            "--rm",
            "--name",
            container,
            "--userns=keep-id",
            "--network=host",
            "--security-opt=no-new-privileges",
            "--cap-drop=all",
        ]
        for key in (
            "RESTIC_REPOSITORY",
            "AWS_ACCESS_KEY_ID",
            "AWS_SECRET_ACCESS_KEY",
            "AWS_DEFAULT_REGION",
            "AWS_SESSION_TOKEN",
        ):
            if self.env.get(key):
                command += ["-e", key]
        password = Path(self.env["RESTIC_PASSWORD_FILE"]).resolve()
        command += [
            "-v",
            f"{password}:/run/secrets/restic:ro,Z",
            "-e",
            "RESTIC_PASSWORD_FILE=/run/secrets/restic",
        ]
        if work:
            command += ["-v", f"{work}:/backup:Z"]
        ca = self.env.get("RESTIC_CACERT")
        if ca:
            command += ["-v", f"{Path(ca).resolve()}:/run/secrets/ca.pem:ro,Z"]
        command += [image, "--no-cache", "-o", "s3.retries=2", "--stuck-request-timeout", "1m"]
        if ca:
            command += ["--cacert", "/run/secrets/ca.pem"]
        try:
            return self.run([*command, *args], timeout=10800)
        finally:
            # Killing a Podman client does not terminate its container. Never
            # leave an upload running after releasing the host maintenance lock.
            self.run(["podman", "rm", "--force", "--ignore", container], timeout=30)

    def preflight(self, *, offline=False):
        if not DIGEST.fullmatch(self.image):
            raise ValueError("GOVTIC_IMAGE must use an immutable digest")
        repository = self.env.get("RESTIC_REPOSITORY", "")
        endpoint = urlsplit(repository.removeprefix("s3:"))
        if (
            not repository.startswith("s3:https://")
            or not endpoint.hostname
            or endpoint.username
            or endpoint.password
            or endpoint.query
        ):
            raise ValueError("Use a RustFS repository of the form s3:https://host/bucket")
        for key in ("RESTIC_PASSWORD_FILE", "AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY"):
            if not self.env.get(key):
                raise ValueError(f"Missing {key}")
        key = Path(self.env["RESTIC_PASSWORD_FILE"])
        if not key.is_file() or key.stat().st_mode & 0o077:
            raise ValueError("Restic password file must exist and have mode 0600")
        if not self.env.get("BACKUP_CONFIG_PATHS"):
            raise ValueError("BACKUP_CONFIG_PATHS must list the external recovery configuration")
        self.run(["podman", "image", "inspect", self.image])
        self.app("manage.py", "production_check", *(["--offline"] if offline else []))
        self.restic("snapshots", "--json")

    @contextlib.contextmanager
    def lock(self):
        # One lock per host/account, shared by projects and all operation entrypoints.
        lock_dir = Path.home() / ".local/state/govtic"
        lock_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        with (lock_dir / "maintenance.lock").open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise RuntimeError("Another GovTIC maintenance operation is active") from exc
            yield

    def configuration(self, destination):
        paths = [self.env_file, *self.files, ROOT / "nginx", ROOT / "deploy"]
        paths += [Path(value).resolve() for value in self.env["BACKUP_CONFIG_PATHS"].split(os.pathsep)]
        excluded = Path(self.env["RESTIC_PASSWORD_FILE"]).resolve()
        with tarfile.open(destination, "w") as archive:
            for index, path in enumerate(paths):
                if not path.exists():
                    raise ValueError(f"Recovery configuration path is missing: {path}")
                for item in [path] if path.is_file() else sorted(path.rglob("*")):
                    if item.resolve() == excluded or item.is_dir():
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
        if (
            actual
            and actual["Image"] != json.loads(self.run(["podman", "image", "inspect", self.image]))[0]["Id"]
        ):
            raise ValueError("Configured image does not match the installed release")
        target = self.directory / (datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ") + "-" + os.urandom(3).hex())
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
                    "--no-owner",
                    "--no-acl",
                    "-U",
                    self.env.get("POSTGRES_USER", "govtic"),
                    "-d",
                    self.env.get("POSTGRES_DB", "govtic"),
                    output=output,
                )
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
                "services": running,
                "checksums": {
                    name: checksum(target / name)
                    for name in ("database.dump", "private-media.tar", "configuration.tar")
                },
            }
            atomic_json(target / "MANIFEST.json", manifest)
            validate_bundle(target)
        finally:
            if stopped and resume:
                self.start(running)
        tags = ["--tag", "govtic-v3"]
        if rollback:
            tags += ["--tag", "govtic-rollback"]
        result = self.restic("backup", "/backup", "--host", self.project, *tags, "--json", work=target)
        summaries = [json.loads(line) for line in result.splitlines() if line.strip()]
        snapshot = next(row["snapshot_id"] for row in summaries if row.get("message_type") == "summary")
        atomic_json(
            self.directory / f"{self.project}-backup-status.json",
            {
                "status": "ok",
                "timestamp": datetime.fromisoformat(manifest["created_at"]).timestamp(),
                "snapshot": snapshot,
            },
        )
        shutil.rmtree(target)
        self.restic(
            "forget",
            "--host",
            self.project,
            "--tag",
            "govtic-v3",
            "--group-by",
            "host",
            "--keep-daily",
            "14",
            "--keep-weekly",
            "8",
            "--keep-monthly",
            "12",
            "--keep-tag",
            "govtic-rollback",
        )
        return snapshot

    def fetch(self, snapshot, target):
        if not re.fullmatch(r"[0-9a-f]{8,64}", snapshot):
            raise ValueError("Supply an explicit Restic snapshot ID")
        self.restic("restore", snapshot, "--target", "/backup", work=target)
        bundle = target / "backup"
        manifest = validate_bundle(bundle)
        # Parent temporary directory stays 0700 on the host. The bind-mounted
        # subtree must be readable by the non-root application container UID.
        bundle.chmod(0o755)
        for member in bundle.iterdir():
            member.chmod(0o644)
        return bundle, manifest

    def restore(self, snapshot, *, allow_major_upgrade=False):
        if self.env.get("CONFIRM_RESTORE") != self.project:
            raise ValueError("Set CONFIRM_RESTORE to the exact target Compose project name")
        with tempfile.TemporaryDirectory(prefix="restore-", dir=self.directory) as temporary:
            bundle, manifest = self.fetch(snapshot, Path(temporary))
            if self.image != manifest["image"]:
                raise ValueError("Set GOVTIC_IMAGE to the backup's immutable image before restoration")
            self.run(["podman", "image", "inspect", self.image])
            target_version = int(self.psql("SHOW server_version_num"))
            source_major, target_major = manifest["postgres_version"] // 10000, target_version // 10000
            if source_major != target_major and (not allow_major_upgrade or target_major < source_major):
                raise ValueError(
                    "Database major mismatch; use a separate target and --allow-major-upgrade for a supported forward migration"
                )
            if source_major != target_major and self.psql("SELECT to_regclass('public.django_migrations')"):
                raise ValueError("A PostgreSQL major upgrade requires a fresh, separately provisioned target")
            with (bundle / "database.dump").open("rb") as stream:
                self.compose("exec", "-T", "postgres", "pg_restore", "--list", stdin=stream)
            self.app(
                "deploy/restore_media.py",
                "--validate",
                "/restore/private-media.tar",
                "/app/private-media",
                mounts=[f"{bundle}:/restore:ro,Z"],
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
            atomic_json(
                self.state, {"status": "restore_in_progress", "snapshot": snapshot, "image": self.image}
            )
            # No restart handler from this point: database and media must agree.
            staging = (
                self.app(
                    "deploy/restore_media.py",
                    "--stage",
                    "/restore/private-media.tar",
                    "/app/private-media",
                    mounts=[f"{bundle}:/restore:ro,Z"],
                )
                .decode()
                .strip()
            )
            database = self.env.get("POSTGRES_DB", "govtic")
            owner = self.env.get("POSTGRES_USER", "govtic")
            self.compose("exec", "-T", "postgres", "dropdb", "--if-exists", "--force", "-U", owner, database)
            self.compose("exec", "-T", "postgres", "createdb", "-U", owner, "-O", owner, database)
            with (bundle / "database.dump").open("rb") as stream:
                # subprocess stdin streaming avoids retaining a database dump in memory.
                self.restore_database(stream, owner, database)
            self.app("deploy/restore_media.py", "--publish", staging, "/app/private-media")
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
            self.start(["web", "worker", "proxy"])
            atomic_json(self.state, {"status": "restored", "snapshot": snapshot, "image": self.image})

    def restore_database(self, stream, owner, database):
        command = [
            "podman-compose",
            "--profile",
            "operations",
            "--env-file",
            str(self.env_file),
            "-p",
            self.project,
        ]
        for path in self.files:
            command += ["-f", str(path)]
        command += [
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
        self.app("manage.py", "migrate", "--noinput", owner=True)
        self.app("-m", "deploy.provision_database", owner=True)
        self.app("manage.py", "reconcile_work")
        self.app("manage.py", "collectreleaseassets")
        self.app("manage.py", "production_check")
        self.start(["web", "worker", "proxy"])
        atomic_json(self.state, {"status": "installed", "image": self.image})

    def upgrade(self, candidate):
        if not DIGEST.fullmatch(candidate) or candidate == self.image:
            raise ValueError("Supply a different immutable candidate image")
        self.run(["podman", "image", "inspect", candidate])
        previous = self.image
        self.env["GOVTIC_IMAGE"] = candidate
        try:
            self.app("manage.py", "production_check", "--offline")
        finally:
            self.env["GOVTIC_IMAGE"] = previous
        # Keep a named local reference and a retention-exempt recovery set.
        # Operators retire older rollback points explicitly after acceptance.
        self.run(["podman", "tag", previous, f"localhost/govtic-rollback-{self.project}:previous"])
        snapshot = self.backup(resume=False, rollback=True)
        atomic_json(
            self.state,
            {
                "status": "upgrade_in_progress",
                "previous_image": previous,
                "candidate_image": candidate,
                "snapshot": snapshot,
            },
        )
        self.env["GOVTIC_IMAGE"] = candidate
        self.app("manage.py", "migrate", "--noinput", owner=True)
        self.app("-m", "deploy.provision_database", owner=True)
        self.app("manage.py", "reconcile_work")
        self.app("manage.py", "collectreleaseassets")
        self.app("manage.py", "production_check")
        self.clear_cache()
        self.start(["web", "worker", "proxy"])
        atomic_json(
            self.state,
            {"status": "upgraded", "previous_image": previous, "image": candidate, "snapshot": snapshot},
        )
        # Persist only the selected release; retain comments and unrelated settings.
        from dotenv import set_key

        set_key(self.env_file, "GOVTIC_IMAGE", candidate)

    def drill(self):
        import yaml

        target_file = self.env.get("GOVTIC_DRILL_ENV_FILE")
        if not target_file:
            raise ValueError(
                "GOVTIC_DRILL_ENV_FILE must identify a separately provisioned recovery environment"
            )
        target = Operations(target_file)
        if target.project == self.project or not target.project.endswith("-drill"):
            raise ValueError("Recovery project must be distinct and end in -drill")
        config = yaml.safe_load(target.compose("config"))
        if not config.get("networks", {}).get("default", {}).get("internal"):
            raise ValueError("Drill network must be internal to block production integration side effects")
        for volume in config.get("volumes", {}).values():
            if volume and (volume.get("external") or volume.get("name")):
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
        snapshots = json.loads(
            self.restic("snapshots", "--host", self.project, "--tag", "govtic-v3", "--json")
        )
        if not snapshots:
            raise ValueError("No off-host recovery snapshot")
        latest = max(snapshots, key=lambda row: row["time"])
        manifest = json.loads(self.restic("dump", latest["id"], "/backup/MANIFEST.json"))
        if time.time() - datetime.fromisoformat(manifest["created_at"]).timestamp() > 86400:
            raise ValueError("Latest recovery point exceeds the 24-hour RPO")
        target.image = manifest["image"]
        target.env["GOVTIC_IMAGE"] = target.image
        target.env["CONFIRM_RESTORE"] = target.project
        # Restore from the source repository while keeping target DB/runtime credentials.
        for key in (
            "RESTIC_REPOSITORY",
            "RESTIC_PASSWORD_FILE",
            "RESTIC_IMAGE",
            "RESTIC_CACERT",
            "AWS_ACCESS_KEY_ID",
            "AWS_SECRET_ACCESS_KEY",
            "AWS_DEFAULT_REGION",
            "AWS_SESSION_TOKEN",
        ):
            if key in self.env:
                target.env[key] = self.env[key]
        started = time.monotonic()
        try:
            target.compose("up", "-d", "postgres")
            target.wait_healthy("postgres")
            target.restore(latest["id"])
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
                    "snapshot": latest["id"],
                    "elapsed_seconds": elapsed,
                },
            )
        finally:
            target.stop()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--env-file", default=os.getenv("GOVTIC_ENV_FILE", str(ROOT / ".env")))
    parser.add_argument(
        "action",
        choices=[
            "preflight",
            "bootstrap",
            "backup",
            "restore",
            "upgrade",
            "rollback",
            "check-repository",
            "init-repository",
            "verify-audit",
            "drill",
        ],
    )
    parser.add_argument("reference", nargs="?")
    parser.add_argument("--allow-major-upgrade", action="store_true")
    args = parser.parse_args()
    os.umask(0o077)
    ops = Operations(args.env_file)
    try:
        with ops.lock():
            if args.action == "backup":
                print(json.dumps({"snapshot": ops.backup()}))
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
                ops.restore(state["snapshot"])
                from dotenv import set_key

                set_key(ops.env_file, "GOVTIC_IMAGE", ops.image)
            elif args.action == "check-repository":
                ops.restic("check", "--read-data")
                ops.restic("prune")
                atomic_json(
                    ops.directory / f"{ops.project}-repository-status.json",
                    {"status": "ok", "timestamp": time.time()},
                )
            elif args.action == "verify-audit":
                checkpoint = json.loads(ops.app("manage.py", "verify_audit"))
                atomic_json(
                    ops.directory / f"{ops.project}-audit-status.json",
                    {**checkpoint, "timestamp": time.time()},
                )
            elif args.action == "drill":
                ops.drill()
            elif args.action == "init-repository":
                ops.restic("init")
    except BaseException:
        status_name = {"check-repository": "repository", "verify-audit": "audit"}.get(
            args.action, args.action
        )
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
