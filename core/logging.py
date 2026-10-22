from __future__ import annotations

import json
import logging
import os
from datetime import UTC, datetime
from uuid import UUID

from opentelemetry import trace

from .audit import audit_request_id


def safe_record(record):
    from .telemetry import TIMED_OPERATIONS, job_id

    span = trace.get_current_span().get_span_context()
    # Free-form messages/arguments and exception text can contain credentials or
    # private documents. Export call-site and exception class, never their values.
    result = {
        "timestamp": datetime.fromtimestamp(record.created, UTC).isoformat(),
        "level": record.levelname,
        "logger": record.name,
        "event": f"{record.module}.{record.funcName}",
        "line": record.lineno,
        "request_id": str(audit_request_id.get() or ""),
        "trace_id": format(span.trace_id, "032x") if span.is_valid else "",
        "span_id": format(span.span_id, "016x") if span.is_valid else "",
        "job_id": job_id.get(),
        "release": os.getenv("GOVTIC_RELEASE", "unknown"),
    }
    from .security_events import SECURITY_FIELDS

    for name in SECURITY_FIELDS:
        if hasattr(record, name):
            result[name] = getattr(record, name)
    if getattr(record, "timing_operation", None) in TIMED_OPERATIONS:
        result["operation"] = record.timing_operation
        result["duration_ms"] = record.duration_ms
        result["outcome"] = record.operation_outcome
        if isinstance(getattr(record, "timing_request_id", None), UUID):
            result["request_id"] = str(record.timing_request_id)
    if record.exc_info and record.exc_info[0]:
        result["exception_type"] = record.exc_info[0].__name__
    return result


class JsonFormatter(logging.Formatter):
    def format(self, record):
        return json.dumps(safe_record(record), ensure_ascii=False)


class OtelHandler(logging.Handler):
    def emit(self, record):
        if record.name.startswith("opentelemetry"):
            return  # An exporter failure must not recursively export itself.
        from opentelemetry._logs import get_logger
        from opentelemetry._logs.severity import SeverityNumber

        severity = (
            SeverityNumber.ERROR
            if record.levelno >= logging.ERROR
            else SeverityNumber.WARN
            if record.levelno >= logging.WARNING
            else SeverityNumber.INFO
        )
        get_logger("govtic.logs").emit(
            body=safe_record(record), severity_number=severity, severity_text=record.levelname
        )
