"""Fail closed on production settings and database privileges."""

import json
import os
from pathlib import Path
from urllib.parse import urlsplit

from django.apps import apps
from django.conf import settings
from django.core import checks
from django.core.exceptions import ValidationError
from django.core.files.storage import default_storage
from django.core.management.base import BaseCommand, CommandError
from django.db import connection
from django.db.migrations.executor import MigrationExecutor

from core.outbound import normalized_origin
from core.telemetry import validate_configuration


def _run_app_production_checks(*, offline: bool) -> list[str]:
    errors: list[str] = []
    for app_config in apps.get_app_configs():
        check = getattr(app_config, "production_check", None)
        if callable(check):
            errors.extend(check(offline=offline))
    return errors


class Command(BaseCommand):
    help = "Validate production configuration and (unless --offline) runtime database privileges."

    def add_arguments(self, parser):
        parser.add_argument("--offline", action="store_true")

    def handle(self, *args, **options):
        errors = [
            str(issue)
            for issue in checks.run_checks(include_deployment_checks=True)
            if issue.level >= checks.WARNING
        ]
        if os.getenv("ACCEPTANCE_MODE", "").lower() == "true":
            errors.append("Production must not enable ACCEPTANCE_MODE")
        if settings.DEBUG or connection.vendor != "postgresql":
            errors.append("Production requires DEBUG=false and PostgreSQL")
        if not settings.ALLOWED_HOSTS or any(host in {"*", "testserver"} for host in settings.ALLOWED_HOSTS):
            errors.append("Explicit production ALLOWED_HOSTS are required")
        if not settings.CSRF_TRUSTED_ORIGINS or any(
            not origin.startswith("https://") for origin in settings.CSRF_TRUSTED_ORIGINS
        ):
            errors.append("Explicit HTTPS CSRF origins are required")
        if settings.LDAP_URI and (
            not settings.LDAP_TLS_VALIDATE
            or not (settings.LDAP_URI.startswith("ldaps://") or settings.LDAP_START_TLS)
        ):
            errors.append("LDAP requires verified TLS")
        for value in (settings.SECRET_KEY, settings.DATABASES["default"]["PASSWORD"]):
            if len(value) < 20 or any(
                word in value.lower()
                for word in ("troque-", "changeme", "example", "dev-only", "replace-with", "placeholder")
            ):
                errors.append("Replace weak or placeholder production secrets")
        if not settings.GOVTIC_PUBLIC_URL.startswith("https://"):
            errors.append("GOVTIC_PUBLIC_URL must be the public HTTPS origin used in e-mail links")
        if settings.EMAIL_BACKEND.endswith("smtp.EmailBackend"):
            if settings.EMAIL_HOST in {"localhost", "127.0.0.1", "::1"}:
                errors.append(
                    "SMTP_HOST must point to the institutional mail relay, not the container itself"
                )
            if (
                not getattr(settings, "EMAIL_USE_TLS", False)
                and not getattr(settings, "EMAIL_USE_SSL", False)
                and not getattr(settings, "EMAIL_ALLOW_INSECURE_SMTP", False)
            ):
                errors.append("SMTP_USE_TLS must be enabled when using the SMTP e-mail backend in production")
        db_cfg = settings.DATABASES["default"]
        db_hosts = [str(db_cfg.get("HOST") or "").strip().lower()]
        if getattr(settings, "PGBOUNCER_ENABLED", False):
            direct_host = str(getattr(settings, "POSTGRES_DIRECT_HOST", "") or "").strip().lower()
            if direct_host:
                db_hosts.append(direct_host)
        local_db_hosts = {"", "localhost", "127.0.0.1", "::1", "postgres", "db", "pgbouncer"}
        if any(host and not host.startswith("/") and host not in local_db_hosts for host in db_hosts):
            sslmode = str(db_cfg.get("OPTIONS", {}).get("sslmode") or "").strip().lower()
            if sslmode not in {"require", "verify-ca", "verify-full"}:
                errors.append(
                    "POSTGRES_SSLMODE must be require, verify-ca, or verify-full for remote PostgreSQL hosts"
                )
        if not settings.EMAIL_TIMEOUT or not 1 <= settings.EMAIL_TIMEOUT <= 60:
            errors.append("SMTP timeout must be between 1 and 60 seconds")
        for setting_name in (
            "GLPI_ALLOWED_ORIGINS",
            "GLPI_ALLOWED_PRIVATE_ORIGINS",
            "RELEASE_ALLOWED_ORIGINS",
            "RELEASE_ALLOWED_PRIVATE_ORIGINS",
            "BPMS_ALLOWED_ORIGINS",
            "BPMS_ALLOWED_PRIVATE_ORIGINS",
            "EMAIL_API_ALLOWED_ORIGINS",
            "EMAIL_API_ALLOWED_PRIVATE_ORIGINS",
        ):
            for entry in getattr(settings, setting_name, ()):
                try:
                    normalized = normalized_origin(entry)
                except ValidationError as exc:
                    errors.append(f"Invalid origin in {setting_name} ({entry}): {'; '.join(exc.messages)}")
                else:
                    if normalized != entry and urlsplit(entry).path not in {"", "/"}:
                        errors.append(f"{setting_name} must contain HTTPS origins without paths: {entry}")
        email_ca = getattr(settings, "EMAIL_API_CA_BUNDLE", "")
        if email_ca and not Path(email_ca).is_file():
            errors.append("EMAIL_API_CA_BUNDLE must name a readable CA bundle")
        try:
            validate_configuration()
        except Exception as exc:
            errors.append(str(exc))
        errors.extend(_run_app_production_checks(offline=True))
        if not options["offline"]:
            bucket = getattr(settings, "MEDIA_S3_BUCKET", "")
            for path in (settings.STATIC_ROOT,) if bucket else (settings.MEDIA_ROOT, settings.STATIC_ROOT):
                if not Path(path).is_dir() or not os.access(path, os.W_OK):
                    errors.append(f"Required volume is not writable: {path}")
            if bucket:
                try:
                    default_storage.connection.meta.client.head_bucket(Bucket=bucket)
                except Exception:
                    errors.append(f"Media bucket is not reachable: {bucket}")
            try:
                if connection.pg_version < 150000:
                    errors.append("PostgreSQL 15 or newer is required")
                with connection.cursor() as cursor:
                    cursor.execute(
                        "SELECT rolsuper, rolcreatedb, rolcreaterole, rolreplication, rolbypassrls FROM pg_roles WHERE rolname=current_user"
                    )
                    if any(cursor.fetchone()):
                        errors.append("Runtime database role has administrative privileges")
                    cursor.execute(
                        "SELECT EXISTS(SELECT 1 FROM pg_auth_members WHERE member=(SELECT oid FROM pg_roles WHERE rolname=current_user))"
                    )
                    if cursor.fetchone()[0]:
                        errors.append("Runtime database role must not have other role memberships")
                    cursor.execute(
                        "SELECT has_schema_privilege(current_user, 'public', 'CREATE'), has_database_privilege(current_user, current_database(), 'CREATE'), has_database_privilege(current_user, current_database(), 'TEMP')"
                    )
                    if any(cursor.fetchone()):
                        errors.append("Runtime database role can create database objects")
                    cursor.execute(
                        "SELECT EXISTS(SELECT 1 FROM pg_class WHERE relnamespace='public'::regnamespace AND pg_has_role(current_user, relowner, 'USAGE'))"
                    )
                    if cursor.fetchone()[0]:
                        errors.append("Runtime database role owns objects or inherits an owner role")
                    for privilege in ("UPDATE", "DELETE", "TRUNCATE", "TRIGGER"):
                        cursor.execute(
                            "SELECT has_table_privilege(current_user, 'core_auditevent', %s)", [privilege]
                        )
                        if cursor.fetchone()[0]:
                            errors.append(f"Runtime role has forbidden audit privilege: {privilege}")
                    for privilege in ("SELECT", "INSERT"):
                        cursor.execute(
                            "SELECT has_table_privilege(current_user, 'core_auditevent', %s)", [privilege]
                        )
                        if not cursor.fetchone()[0]:
                            errors.append(f"Runtime role lacks audit privilege: {privilege}")
                executor = MigrationExecutor(connection)
                if executor.migration_plan(executor.loader.graph.leaf_nodes()):
                    errors.append("Unapplied migrations")
                else:
                    errors.extend(_run_app_production_checks(offline=False))
                    from core.models import EmailServiceConfiguration, EmailTransport

                    email_cfg = EmailServiceConfiguration.objects.filter(singleton=1).first()
                    if email_cfg and email_cfg.transport in {EmailTransport.SMTP, EmailTransport.REST_API}:
                        try:
                            email_cfg.clean()
                        except ValidationError as exc:
                            errors.append(f"Invalid e-mail service configuration: {'; '.join(exc.messages)}")
            except Exception:
                errors.append(
                    "Database preflight failed; check connectivity and schema using operator credentials"
                )
        if errors:
            raise CommandError("\n".join(errors))
        if not settings.MFA_REQUIRED_FOR_LOCAL_ADMINS:
            # Not fatal: the rollout enrolls administrators before enforcement is enabled.
            self.stderr.write(
                "Warning: DJANGO_MFA_REQUIRED_FOR_LOCAL_ADMINS=false; unenrolled local administrators "
                "can sign in without MFA."
            )
        self.stdout.write(json.dumps({"status": "ok", "database_checked": not options["offline"]}))
