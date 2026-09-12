"""Exporter threads are started only in the serving worker processes."""

from config.settings import LOGGING

logconfig_dict = {
    **LOGGING,
    "loggers": {
        "gunicorn.error": {"handlers": ["console", "otel"], "level": "INFO", "propagate": False},
    },
}


def post_fork(server, worker):
    from core.telemetry import initialize

    initialize("web")


def worker_exit(server, worker):
    from core.telemetry import shutdown

    shutdown()
