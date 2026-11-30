from __future__ import annotations

import logging
import os
import signal
import socket
import threading
import time

from django.conf import settings
from django.core.management import call_command
from django.core.management.base import BaseCommand
from django.db import DatabaseError, close_old_connections
from opentelemetry import metrics

from core.management.commands.runworker import record_queue_metrics
from core.models import BackgroundJob
from core.scheduler import schedule_periodic_jobs
from core.telemetry import initialize, shutdown
from core.worker_health import write_heartbeat

logger = logging.getLogger(__name__)


class Command(BaseCommand):
    help = "Run periodic job scheduling, stale-lease recovery, and queue metrics in PostgreSQL."

    def add_arguments(self, parser):
        parser.add_argument("--once", action="store_true", help="Run a single scheduler pass and exit.")
        parser.add_argument(
            "--interval",
            type=int,
            default=60,
            help="Seconds between scheduler passes (default: 60).",
        )

    def handle(self, *args, **options):
        initialize("scheduler")
        previous_signals = {signum: signal.getsignal(signum) for signum in (signal.SIGTERM, signal.SIGINT)}
        try:
            return self.run_loop(options)
        finally:
            for signum, handler in previous_signals.items():
                signal.signal(signum, handler)
            shutdown()

    def run_loop(self, options):
        if settings.PRODUCTION_CHECKS:
            call_command("production_check")
        meter = metrics.get_meter("govtic.jobs")
        queue_gauge = meter.create_gauge("govtic.queue.jobs")
        age_gauge = meter.create_gauge("govtic.queue.oldest_due_age", unit="s")
        heartbeat = meter.create_gauge("govtic.worker.heartbeat", unit="s")
        scheduler_id = f"{socket.gethostname()}:{os.getpid()}"
        interval = max(5, int(options.get("interval") or 60))
        once = bool(options.get("once"))
        stop_event = threading.Event()

        def stop(*_args):
            stop_event.set()

        signal.signal(signal.SIGTERM, stop)
        signal.signal(signal.SIGINT, stop)
        self.stdout.write(f"Scheduler {scheduler_id} started (interval={interval}s)")

        while not stop_event.is_set():
            close_old_connections()
            write_heartbeat()
            heartbeat.set(time.time(), {"job.pool": "scheduler"})
            try:
                schedule_periodic_jobs()
                BackgroundJob.recover_stale()
                record_queue_metrics(queue_gauge, age_gauge)
            except DatabaseError:
                logger.exception("Database unavailable; the scheduler will retry.")
                close_old_connections()
                if once:
                    raise
                stop_event.wait(min(5, interval))
                continue
            except Exception:
                logger.exception("Periodic scheduling failed; retrying next interval.")
                if once:
                    raise
            close_old_connections()
            if once:
                return
            deadline = time.monotonic() + interval
            while not stop_event.is_set():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                stop_event.wait(min(30.0, remaining))
                if not stop_event.is_set() and deadline - time.monotonic() > 0:
                    write_heartbeat()
                    heartbeat.set(time.time(), {"job.pool": "scheduler"})
