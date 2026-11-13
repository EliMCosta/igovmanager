from __future__ import annotations

import logging
import os
import signal
import socket
import time

from django.conf import settings
from django.core.management import call_command
from django.core.management.base import BaseCommand, CommandError
from django.db import DatabaseError, close_old_connections
from django.db.models import Min
from django.utils import timezone
from opentelemetry import metrics

from core.jobs import handlers, load_handlers
from core.models import BackgroundJob
from core.permissions import unit_tree_scope
from core.scheduler import schedule_periodic_jobs
from core.telemetry import initialize, job_context, shutdown
from core.worker_health import write_heartbeat

logger = logging.getLogger(__name__)


class Command(BaseCommand):
    help = "Run the durable queue stored in PostgreSQL."

    def add_arguments(self, parser):
        parser.add_argument("--once", action="store_true", help="Process at most one job.")

    def handle(self, *args, **options):
        initialize("worker")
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
        duration = meter.create_histogram("govtic.job.duration", unit="s")
        attempts = meter.create_counter("govtic.job.attempts")
        queue = meter.create_gauge("govtic.queue.jobs")
        age = meter.create_gauge("govtic.queue.oldest_due_age", unit="s")
        heartbeat = meter.create_gauge("govtic.worker.heartbeat", unit="s")
        load_handlers()
        if not handlers:
            raise CommandError("No job handler has been registered.")
        worker_id = f"{socket.gethostname()}:{os.getpid()}"
        running = True

        def stop(*_args):
            nonlocal running
            running = False

        signal.signal(signal.SIGTERM, stop)
        signal.signal(signal.SIGINT, stop)
        last_schedule = 0.0
        self.stdout.write(f"Worker {worker_id} started")
        while running:
            close_old_connections()
            write_heartbeat()
            heartbeat.set(time.time())
            try:
                if time.monotonic() - last_schedule >= 60:
                    try:
                        schedule_periodic_jobs()
                        BackgroundJob.recover_stale()
                        for state in ("PENDING", "RUNNING", "RETRY", "DEAD", "SUCCEEDED"):
                            queue.set(
                                BackgroundJob.objects.filter(status=state).count(), {"job.state": state}
                            )
                        oldest = BackgroundJob.objects.filter(
                            status__in=["PENDING", "RETRY"], run_at__lte=timezone.now()
                        ).aggregate(oldest=Min("run_at"))["oldest"]
                        age.set(max(0, (timezone.now() - oldest).total_seconds()) if oldest else 0)
                    except DatabaseError:
                        raise
                    except Exception:
                        # A scheduling bug must not stop queued jobs or restart-loop the worker.
                        logger.exception("Periodic scheduling failed; retrying in a minute.")
                    last_schedule = time.monotonic()
                job = BackgroundJob.claim(worker_id)
            except DatabaseError:
                logger.exception("Database unavailable; the worker will retry.")
                close_old_connections()
                time.sleep(min(5, max(1, settings.JOB_POLL_SECONDS)))
                continue
            if not job:
                if options["once"]:
                    return
                time.sleep(settings.JOB_POLL_SECONDS)
                continue
            write_heartbeat(active=True)
            started = time.monotonic()
            outcome = "success"
            with job_context(job) as span:
                try:
                    handler = handlers.get(job.job_type)
                    if not handler:
                        raise CommandError(f"Unknown handler: {job.job_type}")
                    with unit_tree_scope():
                        result = handler(job.payload) or {}
                    close_old_connections()
                    job.succeed(result)
                except Exception as exc:  # worker boundary: persist and retry every failure
                    close_old_connections()
                    outcome = "failure"
                    span.set_attribute("error.type", type(exc).__name__)
                    from opentelemetry.trace import StatusCode

                    span.set_status(StatusCode.ERROR)
                    logger.exception("Background job %s failed", job.id)
                    try:
                        job.fail(exc)
                    except DatabaseError:
                        # The durable RUNNING attempt is recovered after its lease expires.
                        logger.exception("Could not record the failure of job %s.", job.id)
                        close_old_connections()
                finally:
                    duration.record(time.monotonic() - started, {"job.type": job.job_type})
                    attempts.add(1, {"job.type": job.job_type, "job.outcome": outcome})
            if options["once"]:
                return
