from __future__ import annotations

import json
import os
import warnings
from pathlib import Path
from urllib.parse import urlsplit

import django
from django.core.exceptions import ImproperlyConfigured
from django.utils.translation import gettext_lazy

from core.languages import discover_languages

BASE_DIR = Path(__file__).resolve().parent.parent


def env_bool(name: str, default: bool = False) -> bool:
    return os.getenv(name, str(default)).strip().lower() in {"1", "true", "yes", "on"}


def env_json_object(name: str, *, file_name: str | None = None) -> dict:
    inline_value = os.getenv(name, "").strip()
    file_value = os.getenv(file_name, "").strip() if file_name else ""
    if inline_value and file_value:
        raise ImproperlyConfigured(f"Set either {name} or {file_name}, not both.")
    if file_value:
        path = Path(file_value)
        if not path.is_file():
            raise ImproperlyConfigured(f"{file_name} does not point to a readable file: {path}")
        try:
            raw_value = path.read_text(encoding="utf-8")
        except OSError as exc:
            raise ImproperlyConfigured(f"Could not read {file_name}: {path}") from exc
    else:
        raw_value = inline_value or "{}"
    try:
        parsed = json.loads(raw_value)
    except json.JSONDecodeError as exc:
        source = file_name if file_value else name
        raise ImproperlyConfigured(f"{source} contains invalid JSON: {exc.msg}.") from exc
    if not isinstance(parsed, dict):
        source = file_name if file_value else name
        raise ImproperlyConfigured(f"{source} must contain a JSON object.")
    return parsed


DEBUG = env_bool("DJANGO_DEBUG", False)
PRODUCTION_CHECKS = not DEBUG
SECRET_KEY = os.getenv("DJANGO_SECRET_KEY", "")
if not SECRET_KEY or any(
    word in SECRET_KEY.lower()
    for word in (
        "dev-only",
        "changeme",
        "troque-",
        "replace-with",
        "placeholder",
    )
):
    raise ImproperlyConfigured("Set an explicit non-placeholder DJANGO_SECRET_KEY")


ALLOWED_HOSTS = [
    host.strip()
    for host in os.getenv("DJANGO_ALLOWED_HOSTS", "localhost,127.0.0.1,testserver").split(",")
    if host.strip()
]
CSRF_TRUSTED_ORIGINS = [
    origin.strip() for origin in os.getenv("DJANGO_CSRF_TRUSTED_ORIGINS", "").split(",") if origin.strip()
]

INSTALLED_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "rest_framework",
    "drf_spectacular",
    "drf_spectacular_sidecar",
    "core.apps.CoreConfig",
    "work.apps.WorkConfig",
    "governance.apps.GovernanceConfig",
    "compliance.apps.ComplianceConfig",
    "integrations.apps.IntegrationsConfig",
]

MIDDLEWARE = [
    "core.health.HealthMiddleware",
    "django.middleware.security.SecurityMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
    "core.middleware.SecurityHeadersMiddleware",
    "core.middleware.RequestIdMiddleware",
    "core.middleware.NulQueryMiddleware",
    "core.sessions.BrowserSessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "core.middleware.AccessTokenMiddleware",
    "core.sessions.SessionLifetimeMiddleware",
    "django.middleware.http.ConditionalGetMiddleware",
    "core.middleware.OrganizationLocaleMiddleware",
    "core.middleware.RequestContextMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "core.middleware.TotpEnforcementMiddleware",
    "core.middleware.PasswordChangeEnforcementMiddleware",
    "core.middleware.ModuleAvailabilityMiddleware",
    "governance.middleware.GRCJourneyMiddleware",
    "core.middleware.ValidationErrorMiddleware",
    "core.middleware.HtmxLoginRedirectMiddleware",
]

ROOT_URLCONF = "config.urls"
TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [BASE_DIR / "templates"],
        "APP_DIRS": True,
        "OPTIONS": {
            "builtins": ["governance.templatetags.module_access", "governance.templatetags.analysis_scope"],
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
                "core.context_processors.navigation_context",
                "core.context_processors.localization_context",
                "core.sessions.session_context",
            ],
        },
    }
]
WSGI_APPLICATION = "config.wsgi.application"
ASGI_APPLICATION = "config.asgi.application"

PGBOUNCER_ENABLED = env_bool("PGBOUNCER_ENABLED")
POSTGRES_DIRECT_HOST = os.getenv("POSTGRES_DIRECT_HOST", "").strip()
POSTGRES_DIRECT_PORT = int(
    os.getenv("POSTGRES_DIRECT_PORT")
    or ("5432" if POSTGRES_DIRECT_HOST else os.getenv("POSTGRES_PORT", "5432"))
)
# PostgreSQL-only epoch cache TTL (disabled by default on SQLite test runs so rollback tests stay isolated).
CACHE_EPOCHS_TTL_SECONDS = float(
    os.getenv("CACHE_EPOCHS_TTL_SECONDS", "0" if env_bool("DJANGO_TEST_SQLITE") else "10")
)
if env_bool("DJANGO_TEST_SQLITE"):
    DATABASES = {"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": BASE_DIR / ".test.sqlite3"}}
else:
    DATABASES = {
        "default": {
            "ENGINE": "django.db.backends.postgresql",
            "NAME": os.getenv("POSTGRES_DB", "govtic"),
            "USER": os.getenv("POSTGRES_USER", "govtic"),
            "PASSWORD": os.getenv("POSTGRES_PASSWORD", "govtic" if DEBUG else ""),
            "HOST": os.getenv("POSTGRES_HOST", "127.0.0.1"),
            "PORT": int(os.getenv("POSTGRES_PORT", "5432")),
            # Persistent client sockets to PgBouncer avoid per-request SCRAM PBKDF2 handshakes while
            # transaction pooling still multiplexes PostgreSQL backends; disable server-side cursors.
            "CONN_MAX_AGE": int(os.getenv("DB_CONN_MAX_AGE", "60")),
            "CONN_HEALTH_CHECKS": True,
            "DISABLE_SERVER_SIDE_CURSORS": PGBOUNCER_ENABLED,
            "OPTIONS": {
                "connect_timeout": int(os.getenv("DB_CONNECT_TIMEOUT", "5")),
                # Compiling the permission predicates dominates short, paginated reads.
                "options": os.getenv("PGOPTIONS", "-c jit=off"),
                **(
                    {"sslmode": _pg_sslmode}
                    if (_pg_sslmode := os.getenv("POSTGRES_SSLMODE", "").strip())
                    else {}
                ),
                **(
                    {"sslrootcert": _pg_sslrootcert}
                    if (_pg_sslrootcert := os.getenv("POSTGRES_SSLROOTCERT", "").strip())
                    else {}
                ),
            },
        }
    }
    if not DATABASES["default"]["PASSWORD"]:
        raise ImproperlyConfigured("POSTGRES_PASSWORD is required")

AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator", "OPTIONS": {"min_length": 14}},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]
PASSWORD_HASHERS = [
    "django.contrib.auth.hashers.Argon2PasswordHasher",
    "django.contrib.auth.hashers.PBKDF2PasswordHasher",
]
AUTHENTICATION_BACKENDS = [
    "core.auth.LDAPBackend",
    "django.contrib.auth.backends.ModelBackend",
]

LANGUAGE_CODE = "en"
LOCALE_PATHS = [BASE_DIR / "locale"]
LANGUAGES = discover_languages(LOCALE_PATHS[0])
TIME_ZONE = os.getenv("TZ", "UTC")
USE_I18N = True
USE_TZ = True
if django.VERSION < (6, 0):
    FORMS_URLFIELD_ASSUME_HTTPS = True
    warnings.filterwarnings(
        "ignore",
        message=r"The FORMS_URLFIELD_ASSUME_HTTPS transitional setting is deprecated\.",
        category=Warning,
    )

STATIC_URL = "/static/"
STATIC_ROOT = BASE_DIR / "staticfiles"
STATICFILES_DIRS = [BASE_DIR / "static"]
STORAGES = {
    "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
    "staticfiles": {
        "BACKEND": "django.contrib.staticfiles.storage.ManifestStaticFilesStorage"
        if not DEBUG
        else "django.contrib.staticfiles.storage.StaticFilesStorage",
    },
}
MEDIA_ROOT = Path(os.getenv("PRIVATE_MEDIA_ROOT", BASE_DIR / "private-media"))
# Internal Nginx X-Accel-Redirect prefix (e.g. "/_protected_media") for zero-copy local file offload.
MEDIA_X_ACCEL_PREFIX = os.getenv("MEDIA_X_ACCEL_PREFIX", "").strip().rstrip("/")
MEDIA_S3_PRESIGNED_REDIRECT = env_bool("MEDIA_S3_PRESIGNED_REDIRECT", default=False)
MEDIA_S3_PRESIGNED_URL_TTL = int(os.getenv("MEDIA_S3_PRESIGNED_URL_TTL", "60"))
# Optional S3-compatible object storage for private media; filesystem remains the default.
if MEDIA_S3_BUCKET := os.getenv("MEDIA_S3_BUCKET", "").strip():
    MEDIA_S3_ENDPOINT_URL = os.getenv("MEDIA_S3_ENDPOINT_URL", "").strip() or None
    if not DEBUG and MEDIA_S3_ENDPOINT_URL and urlsplit(MEDIA_S3_ENDPOINT_URL).scheme != "https":
        raise ImproperlyConfigured("MEDIA_S3_ENDPOINT_URL requires HTTPS when DJANGO_DEBUG=false")
    MEDIA_S3_CA_BUNDLE = os.getenv("MEDIA_S3_CA_BUNDLE", "").strip()
    if MEDIA_S3_CA_BUNDLE and not Path(MEDIA_S3_CA_BUNDLE).is_file():
        raise ImproperlyConfigured("MEDIA_S3_CA_BUNDLE must name a readable CA bundle")
    STORAGES["default"] = {
        "BACKEND": "storages.backends.s3.S3Storage",
        "OPTIONS": {
            "bucket_name": MEDIA_S3_BUCKET,
            "endpoint_url": MEDIA_S3_ENDPOINT_URL,
            "region_name": os.getenv("MEDIA_S3_REGION", "us-east-1"),
            "access_key": os.getenv("MEDIA_S3_ACCESS_KEY_ID", ""),
            "secret_key": os.getenv("MEDIA_S3_SECRET_ACCESS_KEY", ""),
            "addressing_style": "path",
            # Match FileSystemStorage: never replace an existing object with the same name.
            "file_overwrite": False,
            "default_acl": None,
            # Spill large downloads to disk instead of retaining the whole object in RAM.
            "max_memory_size": 8 * 1024 * 1024,
            "verify": MEDIA_S3_CA_BUNDLE or None,
        },
    }
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

LOGIN_URL = "login"
LOGIN_REDIRECT_URL = "management:index"
LOGOUT_REDIRECT_URL = "public:home"
MFA_REQUIRED_FOR_LOCAL_ADMINS = env_bool("DJANGO_MFA_REQUIRED_FOR_LOCAL_ADMINS")
# Browser sessions expire on the server; background polling must not renew them.
SESSION_IDLE_TIMEOUT = 30 * 60
SESSION_ABSOLUTE_TIMEOUT = 8 * 60 * 60
SESSION_WARNING_SECONDS = 2 * 60
SESSION_COOKIE_AGE = SESSION_IDLE_TIMEOUT
SESSION_EXPIRE_AT_BROWSER_CLOSE = True
SESSION_COOKIE_HTTPONLY = True
SESSION_COOKIE_SAMESITE = "Lax"
CSRF_COOKIE_SAMESITE = "Lax"
SESSION_COOKIE_SECURE = not DEBUG
CSRF_COOKIE_SECURE = not DEBUG
SECURE_SSL_REDIRECT = env_bool("DJANGO_SECURE_SSL_REDIRECT", not DEBUG)
SECURE_HSTS_SECONDS = 31_536_000 if not DEBUG else 0
SECURE_HSTS_INCLUDE_SUBDOMAINS = not DEBUG
SECURE_HSTS_PRELOAD = not DEBUG
SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
X_FRAME_OPTIONS = "DENY"
SECURE_CONTENT_TYPE_NOSNIFF = True
SECURE_REFERRER_POLICY = "same-origin"

EMAIL_BACKEND = os.getenv("EMAIL_BACKEND", "django.core.mail.backends.console.EmailBackend")
EMAIL_HOST = os.getenv("SMTP_HOST", "localhost")
EMAIL_TIMEOUT = int(os.getenv("SMTP_TIMEOUT", "10"))
EMAIL_PORT = int(os.getenv("SMTP_PORT", "587"))
EMAIL_HOST_USER = os.getenv("SMTP_USER", "")
EMAIL_HOST_PASSWORD = os.getenv("SMTP_PASSWORD", "")
EMAIL_USE_TLS = env_bool("SMTP_USE_TLS", True)
EMAIL_ALLOW_INSECURE_SMTP = env_bool("EMAIL_ALLOW_INSECURE_SMTP", False)
SMTP_ALLOWED_HOSTS = {
    host.strip().lower() for host in os.getenv("SMTP_ALLOWED_HOSTS", "").split(",") if host.strip()
}
SMTP_ALLOWED_PRIVATE_CIDRS = [
    cidr.strip() for cidr in os.getenv("SMTP_ALLOWED_PRIVATE_CIDRS", "").split(",") if cidr.strip()
]
SMTP_ALLOW_ARBITRARY_PORTS = env_bool("SMTP_ALLOW_ARBITRARY_PORTS", False)
DEFAULT_FROM_EMAIL = os.getenv("DEFAULT_FROM_EMAIL", "govtic@localhost")
# Optional origin allowlist and custom CA bundle for admin-configured REST API e-mail delivery.
EMAIL_API_ALLOWED_ORIGINS = {
    origin.strip().rstrip("/")
    for origin in os.getenv("EMAIL_API_ALLOWED_ORIGINS", "").split(",")
    if origin.strip()
}
EMAIL_API_ALLOWED_PRIVATE_ORIGINS = {
    origin.strip().rstrip("/")
    for origin in os.getenv("EMAIL_API_ALLOWED_PRIVATE_ORIGINS", "").split(",")
    if origin.strip()
}
EMAIL_API_CA_BUNDLE = os.getenv("EMAIL_API_CA_BUNDLE", "").strip()
if EMAIL_API_CA_BUNDLE and not Path(EMAIL_API_CA_BUNDLE).is_file():
    raise ImproperlyConfigured("EMAIL_API_CA_BUNDLE must name a readable CA bundle")
# Canonical public origin used to turn notification paths into e-mail links.
GOVTIC_PUBLIC_URL = os.getenv("GOVTIC_PUBLIC_URL", "")

LDAP_URI = os.getenv("LDAP_URI", "")
LDAP_BIND_DN = os.getenv("LDAP_BIND_DN", "")
LDAP_BIND_PASSWORD = os.getenv("LDAP_BIND_PASSWORD", "")
LDAP_USER_BASE_DN = os.getenv("LDAP_USER_BASE_DN", "")
LDAP_USER_FILTER = os.getenv("LDAP_USER_FILTER") or "(uid={username})"
LDAP_GROUP_BASE_DN = os.getenv("LDAP_GROUP_BASE_DN", "")
LDAP_GROUP_FILTER = os.getenv("LDAP_GROUP_FILTER") or "(member={user_dn})"
LDAP_PROVIDER_ID = os.getenv("LDAP_PROVIDER_ID") or f"{LDAP_URI}|{LDAP_USER_BASE_DN}"
LDAP_SUBJECT_ATTRIBUTE = os.getenv("LDAP_SUBJECT_ATTRIBUTE", "entryUUID")
LDAP_GROUP_ROLE_MAP = env_json_object(
    "LDAP_GROUP_ROLE_MAP",
    file_name="LDAP_GROUP_ROLE_MAP_FILE",
)
LDAP_START_TLS = env_bool("LDAP_START_TLS")
LDAP_TLS_VALIDATE = env_bool("LDAP_TLS_VALIDATE", True)

GLPI_ALLOWED_ORIGINS = {
    origin.strip().rstrip("/")
    for origin in os.getenv("GLPI_ALLOWED_ORIGINS", "").split(",")
    if origin.strip()
}
GLPI_ALLOWED_PRIVATE_ORIGINS = {
    origin.strip().rstrip("/")
    for origin in os.getenv("GLPI_ALLOWED_PRIVATE_ORIGINS", "").split(",")
    if origin.strip()
}
GLPI_MAX_RESPONSE_BYTES = int(os.getenv("GLPI_MAX_RESPONSE_BYTES", str(5 * 1024 * 1024)))
GLPI_SYNC_MAX_PAGES = int(os.getenv("GLPI_SYNC_MAX_PAGES", "500"))
GLPI_SYNC_MAX_ITEMS = int(os.getenv("GLPI_SYNC_MAX_ITEMS", "50000"))
GLPI_SYNC_MAX_SECONDS = int(os.getenv("GLPI_SYNC_MAX_SECONDS", "300"))

REST_FRAMEWORK = {
    "DEFAULT_AUTHENTICATION_CLASSES": ["rest_framework.authentication.SessionAuthentication"],
    "DEFAULT_PERMISSION_CLASSES": ["rest_framework.permissions.IsAuthenticated"],
    "DEFAULT_PARSER_CLASSES": [
        "core.parsers.JSONObjectParser",
        "rest_framework.parsers.FormParser",
        "rest_framework.parsers.MultiPartParser",
    ],
    "DEFAULT_SCHEMA_CLASS": "drf_spectacular.openapi.AutoSchema",
    "DEFAULT_FILTER_BACKENDS": ["core.api.AnalysisScopeFilter", "core.api.DeclaredQueryFilter"],
    "DEFAULT_PAGINATION_CLASS": "rest_framework.pagination.PageNumberPagination",
    "PAGE_SIZE": 50,
    "EXCEPTION_HANDLER": "core.api.exception_handler",
}
SPECTACULAR_SETTINGS = {
    "TITLE": "iGovManager API",
    "DESCRIPTION": "Authenticated API for the Open ICT Governance Platform",
    "VERSION": "1.0.0",
    "SERVE_INCLUDE_SCHEMA": False,
    # Self-hosted Swagger UI: the CSP allows only same-origin scripts and styles.
    "SWAGGER_UI_DIST": "SIDECAR",
    "SWAGGER_UI_FAVICON_HREF": "SIDECAR",
    "ENUM_NAME_OVERRIDES": {
        "PlanningExecutionLinkOperationEnum": ["link", "remove"],
        "ChecklistMoveDirectionEnum": ["up", "down"],
        "AcquisitionLimitStateEnum": "governance.acquisition_models.LimitState.choices",
        "AcquisitionOperationStatusEnum": "governance.acquisition_models.ACQUISITION_OPERATION_STATUSES",
        "AcquisitionNatureEnum": "governance.acquisition_models.AcquisitionNature.choices",
        "SCFCatalogTranslationKindEnum": "compliance.scf_translation_models.SCFCatalogTranslationKind.choices",
        "SCFCatalogTranslationStatusEnum": "compliance.scf_translation_models.SCFCatalogTranslationStatus.choices",
        "AcquisitionVersionStateEnum": "governance.acquisition_models.AcquisitionVersionState.choices",
        "AcquisitionCompatibilityResultEnum": "governance.acquisition_models.ACQUISITION_COMPATIBILITY_RESULTS",
        "SchedulingModeEnum": "work.models.SchedulingMode.choices",
        "ProjectStatusEnum": "work.models.ProjectStatus.choices",
        "ProjectApproachEnum": "work.models.ProjectApproach.choices",
        "LifecycleEnum": "governance.models.Lifecycle.choices",
        "ManagementReferenceKindEnum": [("project", "project"), ("program", "program")],
        "SprintStateEnum": "work.scrum_models.SprintState.choices",
        "BacklogStateEnum": "work.scrum_models.BacklogState.choices",
        "PublicationStateEnum": "governance.models.PublicationState.choices",
        "ApprovalStateEnum": "governance.models.MeasurementState.choices",
        "SyncStateEnum": "integrations.models.SyncState.choices",
        "WebhookStateEnum": "integrations.models.WebhookState.choices",
        "PlanningVisibilityEnum": "governance.models.PlanningVisibility.choices",
        "RecordVisibilityEnum": "core.visibility.Visibility.choices",
        "TestResultEnum": "compliance.models.TestResult.choices",
        "FoundationItemPhaseEnum": "governance.models.FoundationItemPhase.choices",
        "PlanningActionStatusEnum": "governance.models.PlanningActionStatus.choices",
        "ArchitectureRecordStateEnum": [
            ("DRAFT", gettext_lazy("Pending verification")),
            ("VERIFIED", gettext_lazy("Verified")),
            ("RETIRED", gettext_lazy("Retired")),
        ],
        "ArchitectureVisibilityEnum": [
            ("INTERNAL", gettext_lazy("Internal")),
            ("RESTRICTED", gettext_lazy("Restricted")),
        ],
        "PlanningNeedCategoryEnum": "governance.models.PlanningNeedCategory.choices",
        "PlanningStakeholderLevelEnum": "governance.models.PlanningStakeholderLevel.choices",
        "WorkPriorityEnum": "work.models.WorkPriority.choices",
        "RiskStatusEnum": "governance.models.RiskStatus.choices",
        "CriticalityEnum": "governance.models.Criticality.choices",
        "TaskStatusEnum": "work.models.TaskStatus.choices",
        "TaskKindEnum": "work.models.TaskKind.choices",
        "TaskStructureEnum": "work.models.TaskStructure.choices",
        "ResponseStatusEnum": "compliance.models.FindingResponseStatus.choices",
        "FindingFollowupResponseEnum": ["not_required", "sent", "pending"],
        "RiskResponseEnum": "governance.models.RiskResponse.choices",
        "DeadlineExtensionStatusEnum": "compliance.models.DeadlineExtensionStatus.choices",
        "CapabilityCodeEnum": "core.models.CapabilityCode.choices",
        "ControlCadenceEnum": "compliance.models.ControlCadence.choices",
        "GRCReportCadenceEnum": "governance.grc_models.REPORT_CADENCES",
        "GRCReportKindEnum": "governance.grc_models.REPORT_KINDS",
        "TaskActionEnum": ["start", "wait", "block", "done", "cancel", "reopen"],
        "FindingDispositionDecisionEnum": ["CORRECT", "REPLAN", "KEEP"],
        "ProcessInstanceStateEnum": "governance.bpms_models.ProcessInstance.State",
        "ProcessCyclePriorityEnum": "governance.bpm_models.ProcessCycle.Priority",
        "ProcessDeliveryKindEnum": [
            "improvement",
            "task",
            "project",
            "program",
            "demand",
            "change",
            "stage",
            "transition",
            "handover",
            "risk",
            "control",
            "continuity",
            "contract",
            "practice",
        ],
        "ReleaseExecutionStatusEnum": ["SUCCEEDED", "FAILED"],
        "JobStatusEnum": "core.models.JobStatus.choices",
        "ExportStatusEnum": "governance.transfer_models.ExportStatus.choices",
        "NotificationSeverityEnum": "core.models.NotificationSeverity.choices",
        "NotificationCategoryEnum": "core.models.NotificationCategory.choices",
        "NotificationEventTypeEnum": "core.models.NotificationEventType.choices",
        "EmailTransportEnum": "core.models.EmailTransport.choices",
        "EmailSmtpSecurityEnum": "core.models.EmailSmtpSecurity.choices",
        "EmailApiProviderEnum": "core.models.EmailApiProvider.choices",
        "EmailApiAuthTypeEnum": "core.models.EmailApiAuthType.choices",
        "EmailDeliveryEnum": "core.models.EmailDelivery.choices",
        "SeverityEnum": "compliance.models.FindingSeverity.choices",
    },
}

PUBLIC_CACHE_SECONDS = int(os.getenv("PUBLIC_CACHE_SECONDS", "60"))
JOB_POLL_SECONDS = float(os.getenv("JOB_POLL_SECONDS", "1"))
JOB_LOCK_TIMEOUT_SECONDS = int(os.getenv("JOB_LOCK_TIMEOUT_SECONDS", "900"))
JOB_MAX_ATTEMPTS = int(os.getenv("JOB_MAX_ATTEMPTS", "8"))
JOB_RETENTION_DAYS = int(os.getenv("JOB_RETENTION_DAYS", "30"))

LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "formatters": {"json": {"()": "core.logging.JsonFormatter"}},
    "handlers": {
        "console": {"class": "logging.StreamHandler", "formatter": "json"},
        "otel": {"class": "core.logging.OtelHandler"},
    },
    "root": {"handlers": ["console", "otel"], "level": os.getenv("LOG_LEVEL", "INFO")},
}

# Destinations for release automation are explicitly provisioned by operations.
RELEASE_ALLOWED_ORIGINS = {
    item.strip().rstrip("/") for item in os.getenv("RELEASE_ALLOWED_ORIGINS", "").split(",") if item.strip()
}
RELEASE_ALLOWED_PRIVATE_ORIGINS = {
    item.strip().rstrip("/")
    for item in os.getenv("RELEASE_ALLOWED_PRIVATE_ORIGINS", "").split(",")
    if item.strip()
}
RELEASE_CA_BUNDLE = os.getenv("RELEASE_CA_BUNDLE", "").strip()
if RELEASE_CA_BUNDLE and not Path(RELEASE_CA_BUNDLE).is_file():
    raise ImproperlyConfigured("RELEASE_CA_BUNDLE must name a readable CA bundle")
RELEASE_CALLBACK_BASE_URL = os.getenv("RELEASE_CALLBACK_BASE_URL", "")
# Destinations of process connectors (service tasks and sends calling out over HTTPS).
BPMS_ALLOWED_ORIGINS = {
    item.strip().rstrip("/") for item in os.getenv("BPMS_ALLOWED_ORIGINS", "").split(",") if item.strip()
}
BPMS_ALLOWED_PRIVATE_ORIGINS = {
    item.strip().rstrip("/")
    for item in os.getenv("BPMS_ALLOWED_PRIVATE_ORIGINS", "").split(",")
    if item.strip()
}
# Days a finished process instance keeps its variables, incident details, message keys, jobs and notices.
BPMS_RETENTION_DAYS = int(os.getenv("BPMS_RETENTION_DAYS", "365"))
# The daily scan asks for a record's date event on the event day and the six after it, and only the finished
# jobs of its first start (from just after the event day's midnight) stop a second one: they must outlast
# those seven local days, which a daylight saving change can stretch by an hour.
if BPMS_RETENTION_DAYS < 8:
    raise ImproperlyConfigured(
        "BPMS_RETENTION_DAYS must be at least 8: a date event starts a record once only while the jobs of its "
        "first start are kept, and the daily scan looks for them during the seven days after the event"
    )

# Recoverable credentials use independently provisioned keys, never SECRET_KEY.
_encryption_inline = os.getenv("CREDENTIAL_ENCRYPTION_KEYS", "").strip()
_encryption_file = os.getenv("CREDENTIAL_ENCRYPTION_KEYS_FILE", "").strip()
if _encryption_inline and _encryption_file:
    raise ImproperlyConfigured("Set only CREDENTIAL_ENCRYPTION_KEYS or CREDENTIAL_ENCRYPTION_KEYS_FILE")
if _encryption_file:
    try:
        _encryption_inline = Path(_encryption_file).read_text().strip()
    except OSError as exc:
        raise ImproperlyConfigured("Cannot read credential encryption key file") from exc
CREDENTIAL_ENCRYPTION_KEYS = [key.strip() for key in _encryption_inline.split(",") if key.strip()]
from cryptography.fernet import Fernet  # noqa: E402

if not CREDENTIAL_ENCRYPTION_KEYS:
    raise ImproperlyConfigured("CREDENTIAL_ENCRYPTION_KEYS is required")
try:
    for _key in CREDENTIAL_ENCRYPTION_KEYS:
        Fernet(_key.encode("ascii"))
except (ValueError, UnicodeError) as exc:
    raise ImproperlyConfigured("Invalid credential encryption key ring") from exc

AUTH_TRUSTED_PROXY_CIDRS = [
    cidr.strip() for cidr in os.getenv("AUTH_TRUSTED_PROXY_CIDRS", "").split(",") if cidr.strip()
]
import ipaddress  # noqa: E402

try:
    for _cidr in AUTH_TRUSTED_PROXY_CIDRS:
        ipaddress.ip_network(_cidr)
except ValueError as exc:
    raise ImproperlyConfigured("Invalid AUTH_TRUSTED_PROXY_CIDRS") from exc

GLPI_CA_BUNDLE = os.getenv("GLPI_CA_BUNDLE", "").strip()
if GLPI_CA_BUNDLE and not Path(GLPI_CA_BUNDLE).is_file():
    raise ImproperlyConfigured("GLPI_CA_BUNDLE must name a readable CA bundle")
if LDAP_URI:
    _ldap = urlsplit(LDAP_URI)
    if _ldap.scheme not in {"ldap", "ldaps"} or not _ldap.hostname or _ldap.username or _ldap.password:
        raise ImproperlyConfigured("LDAP_URI must be an ldap:// or ldaps:// server URL")
    if bool(LDAP_BIND_DN) != bool(LDAP_BIND_PASSWORD):
        raise ImproperlyConfigured("LDAP service bind requires both DN and password")
    if not DEBUG and (not LDAP_TLS_VALIDATE or not (_ldap.scheme == "ldaps" or LDAP_START_TLS)):
        raise ImproperlyConfigured("LDAP requires verified LDAPS or StartTLS")

# The contract import runs in a worker job; its limit fits a MAX_IMPORT_ROWS file with room to spare.
MAX_IMPORT_ROWS = int(os.getenv("MAX_IMPORT_ROWS", "1000"))
IMPORT_MAX_SECONDS = float(os.getenv("IMPORT_MAX_SECONDS", "120"))
# The ledger import runs in the request: its limit, and the task sync after it, stay under the proxy's 60 s
# read timeout; its row cap fits that limit.
LEDGER_IMPORT_MAX_ROWS = int(os.getenv("LEDGER_IMPORT_MAX_ROWS", "2500"))
LEDGER_IMPORT_MAX_SECONDS = float(os.getenv("LEDGER_IMPORT_MAX_SECONDS", "45"))
if (
    min(MAX_IMPORT_ROWS, LEDGER_IMPORT_MAX_ROWS) < 1
    or min(IMPORT_MAX_SECONDS, LEDGER_IMPORT_MAX_SECONDS) <= 0
):
    raise ImproperlyConfigured("Import limits must be positive")

ACQUISITION_UPLOAD_MAX_BYTES = int(os.getenv("ACQUISITION_UPLOAD_MAX_BYTES", str(256 * 1024 * 1024)))
if ACQUISITION_UPLOAD_MAX_BYTES < 1:
    raise ValueError("ACQUISITION_UPLOAD_MAX_BYTES must be positive")
