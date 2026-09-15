from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread

import pytest

from core.web_health import check_health


@pytest.fixture
def health_server():
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.server.request_seen = (self.path, self.headers["Host"])
            self.send_response(self.server.response_status)
            self.end_headers()

        def log_message(self, *_args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.response_status = 200
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


@pytest.mark.parametrize("path", ["/account/ready/", "/account/health/"])
def test_web_health_reaches_local_endpoint_without_proxy(health_server, monkeypatch, path):
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
    monkeypatch.setenv("http_proxy", "http://127.0.0.1:1")
    monkeypatch.setenv("NO_PROXY", "")
    assert check_health(path, port=health_server.server_port)
    assert health_server.request_seen == (path, "localhost")


@pytest.mark.parametrize("status", [301, 404, 503])
def test_web_health_rejects_redirects_and_error_responses(health_server, status):
    health_server.response_status = status
    assert not check_health(port=health_server.server_port)


def test_web_health_fails_when_process_is_not_listening():
    server = ThreadingHTTPServer(("127.0.0.1", 0), BaseHTTPRequestHandler)
    port = server.server_port
    server.server_close()
    assert not check_health(port=port)
