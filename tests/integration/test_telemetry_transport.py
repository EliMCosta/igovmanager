"""Exercise real OTLP/HTTPS serialization against an isolated receiver."""

from __future__ import annotations

import os
import ssl
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from opentelemetry.proto.collector.logs.v1.logs_service_pb2 import ExportLogsServiceRequest
from opentelemetry.proto.collector.metrics.v1.metrics_service_pb2 import ExportMetricsServiceRequest
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest

from tests.support.paths import REPO_ROOT as REPO_ROOT


def test_all_signals_export_over_verified_https_without_sensitive_values(tmp_path):
    key, cert = tmp_path / "key.pem", tmp_path / "cert.pem"
    subprocess.run(
        [
            "openssl",
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-keyout",
            str(key),
            "-out",
            str(cert),
            "-days",
            "1",
            "-subj",
            "/CN=localhost",
            "-addext",
            "subjectAltName=IP:127.0.0.1",
        ],
        check=True,
        capture_output=True,
    )
    received = []

    class Receiver(BaseHTTPRequestHandler):
        def do_POST(self):
            body = self.rfile.read(int(self.headers["Content-Length"]))
            received.append((self.path, self.headers.get("Authorization"), body))
            self.send_response(200)
            self.send_header("Content-Type", "application/x-protobuf")
            self.end_headers()

        def log_message(self, *_args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Receiver)
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(cert, key)
    server.socket = tls.wrap_socket(server.socket, server_side=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    code = """
import logging, sys, types
from django.conf import settings
from django.http import HttpResponse
from django.urls import path
urls = types.ModuleType("transport_urls")
urls.urlpatterns = [path("export/", lambda request: HttpResponse("ok"))]
sys.modules["transport_urls"] = urls
settings.configure(SECRET_KEY="isolated-test", DEBUG=False, MIDDLEWARE=[], INSTALLED_APPS=[], ROOT_URLCONF="transport_urls", ALLOWED_HOSTS=["testserver"], LOGGING={})
from core.telemetry import initialize, shutdown
from core.logging import OtelHandler
initialize("web")
logging.getLogger().addHandler(OtelHandler())
import django
django.setup()
from django.test import Client
from opentelemetry import trace, metrics
assert Client().get("/export/?token=do-not-export").status_code == 200
with trace.get_tracer("test").start_as_current_span("do-not-export") as span:
    span.set_attribute("db.statement", "SELECT do-not-export")
    logging.getLogger("test").error("do-not-export")
metrics.get_meter("test").create_counter("test.operations").add(1, {"operation.name": "do-not-export", "operation.outcome": "do-not-export"})
shutdown()
"""
    env = {key: value for key, value in os.environ.items() if not key.startswith("OTEL_")}
    env.update(
        {
            "OTEL_SDK_DISABLED": "false",
            "OTEL_EXPORTER_OTLP_ENDPOINT": f"https://127.0.0.1:{server.server_port}",
            "OTEL_EXPORTER_OTLP_CERTIFICATE": str(cert),
            "OTEL_TRACES_SAMPLER_ARG": "1",
            "OTEL_EXPORTER_OTLP_HEADERS": "Authorization=Bearer%20test-token",
        }
    )
    try:
        result = subprocess.run(
            [sys.executable, "-c", code],
            cwd=REPO_ROOT,
            env=env,
            capture_output=True,
            timeout=30,
        )
        assert result.returncode == 0, result.stderr.decode()
        paths = {path for path, _, _ in received}
        assert paths == {"/v1/traces", "/v1/metrics", "/v1/logs"}
        decoders = {
            "/v1/traces": ExportTraceServiceRequest,
            "/v1/metrics": ExportMetricsServiceRequest,
            "/v1/logs": ExportLogsServiceRequest,
        }
        for path, authorization, body in received:
            assert authorization == "Bearer test-token"
            assert b"do-not-export" not in body
            decoded = decoders[path].FromString(body)
            assert decoded.ByteSize() > 0
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_health_endpoints_accept_localhost_host_when_otel_is_enabled(tmp_path):
    """Health probes sent with Host: localhost must work even when OTel instruments Django."""
    code = """
import io, os
os.environ["DJANGO_DEBUG"] = "false"
os.environ["DJANGO_SECRET_KEY"] = "a" * 48
os.environ["CREDENTIAL_ENCRYPTION_KEYS"] = "MDEyMzQ1Njc4OWFiY2RlZjAxMjM0NTY3ODlhYmNkZWY="
os.environ["DJANGO_TEST_SQLITE"] = "true"
os.environ["DJANGO_ALLOWED_HOSTS"] = "prod.example.gov.br"
os.environ["DJANGO_SECURE_SSL_REDIRECT"] = "true"
os.environ["OTEL_SDK_DISABLED"] = "false"
os.environ["OTEL_EXPORTER_OTLP_ENDPOINT"] = "https://127.0.0.1:4318"

from config.gunicorn import post_fork
post_fork(None, None)
from django.conf import settings
from config.wsgi import application

otel_mw = "opentelemetry.instrumentation.django.middleware.otel_middleware._DjangoMiddleware"
assert settings.MIDDLEWARE.index("core.health.HealthMiddleware") < settings.MIDDLEWARE.index(otel_mw)

def call(path, host, proto="http"):
    status_holder = {}
    def start_response(status, headers, exc_info=None):
        status_holder["status"] = status
    environ = {
        "REQUEST_METHOD": "GET",
        "PATH_INFO": path,
        "QUERY_STRING": "",
        "SERVER_NAME": "127.0.0.1",
        "SERVER_PORT": "8000",
        "HTTP_HOST": host,
        "HTTP_X_FORWARDED_PROTO": proto,
        "wsgi.version": (1, 0),
        "wsgi.url_scheme": "http",
        "wsgi.input": io.BytesIO(b""),
        "wsgi.errors": io.BytesIO(),
        "wsgi.multithread": False,
        "wsgi.multiprocess": False,
        "wsgi.run_once": False,
    }
    b"".join(application(environ, start_response))
    return status_holder["status"]

for path in ("/account/live/", "/account/ready/", "/account/health/"):
    assert call(path, "localhost").startswith("200 "), path

assert call("/account/login/", "localhost").startswith("400 ")
"""
    env = {key: value for key, value in os.environ.items() if not key.startswith("OTEL_")}
    result = subprocess.run(
        [sys.executable, "-c", code],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr.decode()
