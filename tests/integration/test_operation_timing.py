import json
from unittest.mock import patch
from uuid import uuid4

import pytest
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from core.audit import audit_request_id
from core.logging import JsonFormatter
from core.telemetry import SafeSpanExporter, timed_operation


@pytest.mark.parametrize("fails", [False, True])
def test_operation_timing_exports_duration_and_request_id_without_exception_content(caplog, fails):
    sink = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(SafeSpanExporter(sink)))
    request_id = uuid4()
    token = audit_request_id.set(request_id)
    try:
        with caplog.at_level("INFO", logger="core.telemetry"):
            with patch("core.telemetry.trace.get_tracer", return_value=provider.get_tracer("test")):
                try:
                    with timed_operation("planning.approval.demands"):
                        if fails:
                            raise RuntimeError("private evidence contents")
                except RuntimeError:
                    assert fails
    finally:
        audit_request_id.reset(token)
    record = next(record for record in caplog.records if hasattr(record, "timing_operation"))
    # Formatting may happen after the request context is reset (e.g. buffered logs).
    payload = json.loads(JsonFormatter().format(record))
    assert payload["request_id"] == str(request_id)
    assert payload["operation"] == "planning.approval.demands"
    assert payload["duration_ms"] >= 0
    assert payload["outcome"] == ("error" if fails else "success")
    exported = sink.get_finished_spans()[0]
    assert exported.name == "planning.approval.demands" and not exported.events
    assert exported.attributes["request.id"] == str(request_id)
    assert "private evidence" not in json.dumps(payload)
    provider.shutdown()


def test_exporter_rejects_unbounded_operation_names_and_outcomes():
    sink = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(SafeSpanExporter(sink)))
    with provider.get_tracer("test").start_as_current_span("private evidence") as span:
        span.set_attribute("operation.name", "private evidence")
        span.set_attribute("operation.outcome", "private error text")
    exported = sink.get_finished_spans()[0]
    assert exported.name == "application.operation" and not exported.attributes
    provider.shutdown()
