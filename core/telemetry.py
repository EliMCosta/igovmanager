"""Bounded, process-local OTLP exporters and privacy-safe instrumentation."""

from __future__ import annotations

import contextvars
import logging
import os
from contextlib import contextmanager
from functools import wraps
from time import perf_counter
from urllib.parse import urlsplit

from django.core.exceptions import ImproperlyConfigured
from opentelemetry import metrics, trace
from opentelemetry.propagate import extract, inject

job_id = contextvars.ContextVar("job_id", default="")
job_attempt = contextvars.ContextVar("job_attempt", default=None)
_initialized_pid = None
_providers = []
logger = logging.getLogger(__name__)
TIMED_OPERATIONS = frozenset(
    {
        "planning.approval",
        "planning.approval.transaction",
        "planning.approval.lock.architecture",
        "planning.approval.lock.graph",
        "planning.approval.monitoring_periods",
        "planning.approval.demands",
        "planning.consolidation",
        "planning.consolidation.transaction",
        "planning.response",
        "work.reconcile.after_commit",
    }
)
_SAFE_ATTRIBUTES = {
    "http.request.method",
    "http.method",
    "http.response.status_code",
    "http.status_code",
    "http.route",
    "network.protocol.version",
    "db.system",
    "db.system.name",
    "volume.name",
    "job.type",
    "job.state",
    "job.outcome",
    "job.attempt",
    "job.id",
    "request.id",
    "error.type",
}


def record_timing(operation, started, *, request_id=None, outcome="success"):
    """Export bounded operation names and elapsed time, never source data or URLs."""
    from core.audit import audit_request_id

    if operation not in TIMED_OPERATIONS:
        raise ValueError("Unknown timed operation")
    logger.info(
        "Operation completed",
        extra={
            "timing_operation": operation,
            "duration_ms": round((perf_counter() - started) * 1000, 3),
            "operation_outcome": outcome,
            "timing_request_id": request_id if request_id is not None else audit_request_id.get(),
        },
    )


@contextmanager
def timed_operation(operation):
    from core.audit import audit_request_id

    if operation not in TIMED_OPERATIONS:
        raise ValueError("Unknown timed operation")
    request_id = audit_request_id.get()
    outcome = "success"
    started = perf_counter()
    with trace.get_tracer("govtic.operations").start_as_current_span(
        operation,
        attributes={"operation.name": operation, "request.id": str(request_id or "")},
        record_exception=False,
        set_status_on_exception=False,
    ) as span:
        try:
            yield
        except BaseException:
            outcome = "error"
            span.set_status(trace.StatusCode.ERROR)
            raise
        finally:
            span.set_attribute("operation.outcome", outcome)
            record_timing(operation, started, request_id=request_id, outcome=outcome)


def timed_transaction(operation):
    """Time the service including callbacks, and its interval through the commit hook.

    As with atomic(), an existing caller transaction remains the commit boundary.
    The first hook registered here records commit time before this service's sync.
    """
    from django.db import transaction

    if f"{operation}.transaction" not in TIMED_OPERATIONS:
        raise ValueError("Unknown timed transaction")

    def decorate(function):
        @wraps(function)
        def run(*args, **kwargs):
            from core.audit import audit_request_id

            with timed_operation(operation):
                started = perf_counter()
                request_id = audit_request_id.get()
                finished = False

                def committed():
                    nonlocal finished
                    finished = True
                    record_timing(f"{operation}.transaction", started, request_id=request_id)

                try:
                    with transaction.atomic():
                        transaction.on_commit(committed)
                        return function(*args, **kwargs)
                except BaseException:
                    if not finished:
                        record_timing(
                            f"{operation}.transaction", started, request_id=request_id, outcome="error"
                        )
                    raise

        return run

    return decorate


def validate_configuration():
    if os.getenv("OTEL_SDK_DISABLED", "true").lower() == "true":
        return
    if os.getenv("OTEL_EXPORTER_OTLP_PROTOCOL", "http/protobuf") != "http/protobuf":
        raise ImproperlyConfigured("OTEL_EXPORTER_OTLP_PROTOCOL must be http/protobuf")
    for signal in ("TRACES", "METRICS", "LOGS"):
        if os.getenv(f"OTEL_EXPORTER_OTLP_{signal}_PROTOCOL", "http/protobuf") != "http/protobuf":
            raise ImproperlyConfigured("Only OTLP HTTP/protobuf is supported")
        endpoint = os.getenv(f"OTEL_EXPORTER_OTLP_{signal}_ENDPOINT") or os.getenv(
            "OTEL_EXPORTER_OTLP_ENDPOINT", ""
        )
        parsed = urlsplit(endpoint)
        if (
            parsed.scheme != "https"
            or not parsed.hostname
            or parsed.username
            or parsed.password
            or parsed.query
            or parsed.fragment
        ):
            raise ImproperlyConfigured(
                "OTLP requires an HTTPS endpoint without embedded credentials or query"
            )
    if os.getenv("OTEL_TRACES_SAMPLER", "parentbased_traceidratio") != "parentbased_traceidratio":
        raise ImproperlyConfigured("Use parentbased_traceidratio sampling")
    try:
        ratio = float(os.getenv("OTEL_TRACES_SAMPLER_ARG", "0.1"))
        interval = int(os.getenv("OTEL_METRIC_EXPORT_INTERVAL", "60000"))
        if not 0 <= ratio <= 1 or not 1000 <= interval <= 300000:
            raise ValueError
    except ValueError as exc:
        raise ImproperlyConfigured("Invalid telemetry sampling ratio or metric interval") from exc
    from opentelemetry.util.re import parse_env_headers

    for key, raw in os.environ.items():
        if key.startswith("OTEL_EXPORTER_OTLP") and key.endswith("HEADERS") and raw:
            entries = [item for item in raw.split(",") if item.strip()]
            if len(parse_env_headers(raw, liberal=True)) != len(entries):
                raise ImproperlyConfigured(f"Invalid or duplicate OTLP headers in {key}")
    for name, value in os.environ.items():
        if (
            name.startswith("OTEL_EXPORTER_OTLP")
            and name.endswith("CERTIFICATE")
            and value
            and (not os.path.isfile(value) or not os.access(value, os.R_OK))
        ):
            raise ImproperlyConfigured(f"{name} must identify a readable certificate")


class SafeSpanExporter:
    """Filter *at export*, including attributes/events supplied by dependencies."""

    def __init__(self, exporter):
        self.exporter = exporter

    def export(self, spans):
        from opentelemetry.sdk.trace import ReadableSpan
        from opentelemetry.trace import Status

        sanitized = []
        for span in spans:
            attributes = {
                key: value
                for key, value in (span.attributes or {}).items()
                if key in _SAFE_ATTRIBUTES or key in {"operation.name", "operation.outcome"}
            }
            if attributes.get("operation.name") not in TIMED_OPERATIONS:
                attributes.pop("operation.name", None)
            if attributes.get("operation.outcome") not in {"success", "error"}:
                attributes.pop("operation.outcome", None)
            scope = span.instrumentation_scope.name if span.instrumentation_scope else ""
            if "psycopg" in scope:
                name = "database.query"
            elif "httpx" in scope:
                name = "http.client"
            elif "django" in scope:
                name = str(attributes.get("http.route", "http.server"))
            elif "operation.name" in attributes:
                name = attributes["operation.name"]
            else:
                name = "background.job" if "job.type" in attributes else "application.operation"
            sanitized.append(
                ReadableSpan(
                    name=name,
                    context=span.context,
                    parent=span.parent,
                    resource=span.resource,
                    attributes=attributes,
                    events=(),
                    links=(),
                    kind=span.kind,
                    status=Status(span.status.status_code),
                    start_time=span.start_time,
                    end_time=span.end_time,
                    instrumentation_scope=span.instrumentation_scope,
                )
            )
        return self.exporter.export(sanitized)

    def shutdown(self):
        return self.exporter.shutdown()

    def force_flush(self, timeout_millis=30000):
        return self.exporter.force_flush(timeout_millis)


def initialize(service):
    global _initialized_pid
    validate_configuration()
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
    os.environ.setdefault("OTEL_SEMCONV_STABILITY_OPT_IN", "http")
    # Compose represents optional variables as empty strings; exporters expect them absent.
    for key, value in list(os.environ.items()):
        if key.startswith("OTEL_EXPORTER_OTLP") and not value:
            del os.environ[key]
    if os.getenv("OTEL_SDK_DISABLED", "true").lower() == "true" or _initialized_pid == os.getpid():
        return
    from opentelemetry._logs import set_logger_provider
    from opentelemetry.exporter.otlp.proto.http._log_exporter import OTLPLogExporter
    from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
    from opentelemetry.instrumentation.django import DjangoInstrumentor
    from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor
    from opentelemetry.instrumentation.psycopg import PsycopgInstrumentor
    from opentelemetry.sdk._logs import LoggerProvider
    from opentelemetry.sdk._logs.export import BatchLogRecordProcessor
    from opentelemetry.sdk.metrics import MeterProvider
    from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader
    from opentelemetry.sdk.metrics.view import View
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import BatchSpanProcessor
    from opentelemetry.sdk.trace.sampling import ParentBased, TraceIdRatioBased

    resource = Resource.create(
        {
            "service.name": os.getenv("OTEL_SERVICE_NAME", "govtic") + "-" + service,
            "service.version": os.getenv("GOVTIC_RELEASE", "unknown"),
            "service.instance.id": f"{os.getenv('HOSTNAME', 'localhost')}:{os.getpid()}",
        }
    )
    traces = TracerProvider(
        resource=resource,
        sampler=ParentBased(TraceIdRatioBased(float(os.getenv("OTEL_TRACES_SAMPLER_ARG", "0.1")))),
    )
    traces.add_span_processor(
        BatchSpanProcessor(
            SafeSpanExporter(OTLPSpanExporter(timeout=3)),
            max_queue_size=2048,
            max_export_batch_size=256,
            schedule_delay_millis=5000,
        )
    )
    trace.set_tracer_provider(traces)
    meter = MeterProvider(
        resource=resource,
        views=[View(instrument_name="*", attribute_keys=_SAFE_ATTRIBUTES - {"job.id", "request.id"})],
        metric_readers=[
            PeriodicExportingMetricReader(
                OTLPMetricExporter(timeout=3),
                export_interval_millis=int(os.getenv("OTEL_METRIC_EXPORT_INTERVAL", "60000")),
                export_timeout_millis=5000,
            )
        ],
    )
    metrics.set_meter_provider(meter)
    logs = LoggerProvider(resource=resource)
    logs.add_log_record_processor(
        BatchLogRecordProcessor(
            OTLPLogExporter(timeout=3),
            max_queue_size=2048,
            max_export_batch_size=256,
            schedule_delay_millis=5000,
        )
    )
    set_logger_provider(logs)
    # Instrumentation is initialized post-fork, before Django builds its middleware.
    # Place OTel after HealthMiddleware so health probes bypass DisallowedHost checks
    # triggered by OTel's request.build_absolute_uri() excluded-URL evaluation.
    middleware_position = 0
    try:
        from django.conf import settings as django_settings

        middleware = getattr(django_settings, "MIDDLEWARE", ())
        if "core.health.HealthMiddleware" in middleware:
            middleware_position = list(middleware).index("core.health.HealthMiddleware") + 1
    except (ImproperlyConfigured, ModuleNotFoundError):
        middleware_position = 0
    DjangoInstrumentor().instrument(
        excluded_urls=r"/account/(health|live|ready)/",
        middleware_position=middleware_position,
    )
    HTTPXClientInstrumentor().instrument()
    PsycopgInstrumentor().instrument(enable_commenter=False)
    _providers.extend([traces, meter, logs])
    _initialized_pid = os.getpid()


def shutdown():
    for provider in _providers:
        provider.force_flush(timeout_millis=5000)
        provider.shutdown()
    _providers.clear()


def capture_context():
    carrier = {}
    inject(carrier)
    # Never persist baggage (it may contain user data).
    return {key: value for key, value in carrier.items() if key == "traceparent"}


@contextmanager
def job_context(job):
    from core.audit import audit_actor_id, audit_request_id, audit_source

    tokens = [
        (job_id, job_id.set(str(job.pk))),
        (job_attempt, job_attempt.set((job.pk, job.attempts, job.locked_at, job.locked_by))),
        (audit_actor_id, audit_actor_id.set(job.actor_id)),
        (audit_request_id, audit_request_id.set(job.request_id)),
        (audit_source, audit_source.set("WORKER")),
    ]
    try:
        with trace.get_tracer("govtic.jobs").start_as_current_span(
            "background.job",
            context=extract(job.trace_context or {}),
            attributes={"job.type": job.job_type, "job.id": str(job.pk), "job.attempt": job.attempts},
            record_exception=False,
            set_status_on_exception=False,
        ) as span:
            try:
                yield span
            except Exception as exc:
                span.set_attribute("error.type", type(exc).__name__)
                span.set_status(trace.StatusCode.ERROR)
                raise
    finally:
        for variable, token in reversed(tokens):
            variable.reset(token)
