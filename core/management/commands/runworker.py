from __future__ import annotations

import logging
import os
import signal
import socket
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from django.conf import settings
from django.core.management import call_command
from django.core.management.base import BaseCommand, CommandError
from django.db import DatabaseError, close_old_connections, connection, connections
from django.db.models import Count, Min
from django.utils import timezone
from opentelemetry import metrics

from core.jobs import JOB_QUEUE_HEAVY, JOB_QUEUE_REALTIME, handlers, load_handlers
from core.models import BackgroundJob, JobQueue, JobStatus
from core.permissions import unit_tree_scope
from core.scheduler import schedule_periodic_jobs
from core.telemetry import initialize, job_context, shutdown
from core.worker_health import write_heartbeat

logger = logging.getLogger(__name__)
VALID_QUEUES = frozenset({JOB_QUEUE_REALTIME, JOB_QUEUE_HEAVY})


def record_queue_metrics(queue_gauge, age_gauge) -> None:
    """Publish queue depth across all states with a single GROUP BY scan."""
    counts = dict(BackgroundJob.objects.values_list("status").annotate(total=Count("pk")))
    for state in (
        JobStatus.PENDING,
        JobStatus.RUNNING,
        JobStatus.RETRY,
        JobStatus.DEAD,
        JobStatus.SUCCEEDED,
    ):
        queue_gauge.set(counts.get(state, 0), {"job.state": state})
    oldest = BackgroundJob.objects.filter(
        status__in=[JobStatus.PENDING, JobStatus.RETRY],
        run_at__lte=timezone.now(),
    ).aggregate(oldest=Min("run_at"))["oldest"]
    age_gauge.set(max(0, (timezone.now() - oldest).total_seconds()) if oldest else 0)


def _parse_queues(raw: str | None) -> tuple[str, ...] | None:
    if not raw:
        return None
    selected = tuple(dict.fromkeys(part.strip().lower() for part in raw.split(",") if part.strip()))
    invalid = [name for name in selected if name not in VALID_QUEUES]
    if invalid:
        raise CommandError(f"Unknown job queue(s): {', '.join(invalid)}")
    return selected or None


class _LeaseRenewer:
    """Periodically renew BackgroundJob.heartbeat_at and worker heartbeat while a long job runs."""

    def __init__(self, job: BackgroundJob, interval: float, record_heartbeat) -> None:
        # Snapshot immutable attempt identity so this thread never mutates the caller's model instance.
        self._job_pk = job.pk
        self._attempts = job.attempts
        self._locked_by = job.locked_by
        self._locked_at = job.locked_at
        self._interval = max(1.0, interval)
        self._record_heartbeat = record_heartbeat
        self._stop = threading.Event()
        self._thread = threading.Thread(
            target=self._run,
            name=f"job-lease-{job.pk}",
            daemon=True,
        )

    def __enter__(self) -> _LeaseRenewer:
        self._thread.start()
        return self

    def __exit__(self, *_exc) -> None:
        self._stop.set()
        self._thread.join(timeout=2.0)

    def _run(self) -> None:
        try:
            while not self._stop.wait(self._interval):
                try:
                    write_heartbeat(active=True)
                    now = timezone.now()
                    updated = BackgroundJob.objects.filter(
                        pk=self._job_pk,
                        status=JobStatus.RUNNING,
                        attempts=self._attempts,
                        locked_by=self._locked_by,
                        locked_at=self._locked_at,
                    ).update(heartbeat_at=now, updated_at=now)
                    if not updated:
                        logger.warning(
                            "Lease lost while running background job %s; stopping heartbeat renewal.",
                            self._job_pk,
                        )
                        return
                    self._record_heartbeat()
                except DatabaseError:
                    logger.debug("Lease renewal failed for job %s.", self._job_pk, exc_info=True)
                except Exception:
                    logger.debug("Unexpected error renewing lease for job %s.", self._job_pk, exc_info=True)
                finally:
                    # Release this thread's DB connection immediately between ticks (PgBouncer-friendly).
                    connections.close_all()
        finally:
            connections.close_all()


class _PostgresJobListener:
    """Dedicated direct psycopg LISTEN connection for sub-second wakeup under PgBouncer."""

    def __init__(self, queues: tuple[str, ...] | None) -> None:
        self._channels = tuple(
            f"govtic_jobs_{queue}" for queue in (queues or (JobQueue.REALTIME, JobQueue.HEAVY))
        )
        self._conn = None

    def _connect(self):
        if connection.vendor != "postgresql":
            return None
        try:
            import psycopg
            from psycopg import sql as psql
        except Exception:
            return None
        db_cfg = settings.DATABASES["default"]
        direct_host = getattr(settings, "POSTGRES_DIRECT_HOST", "")
        host = direct_host or db_cfg.get("HOST") or "127.0.0.1"
        default_port = 5432 if direct_host else (db_cfg.get("PORT") or 5432)
        port = int(getattr(settings, "POSTGRES_DIRECT_PORT", 0) or default_port)
        kwargs = {
            "dbname": db_cfg.get("NAME"),
            "user": db_cfg.get("USER"),
            "password": db_cfg.get("PASSWORD"),
            "host": host,
            "port": port,
            "connect_timeout": int(db_cfg.get("OPTIONS", {}).get("connect_timeout", 5)),
            "autocommit": True,
        }
        options = db_cfg.get("OPTIONS", {})
        if sslmode := options.get("sslmode"):
            kwargs["sslmode"] = sslmode
        if sslrootcert := options.get("sslrootcert"):
            kwargs["sslrootcert"] = sslrootcert
        try:
            conn = psycopg.connect(**kwargs)
            with conn.cursor() as cursor:
                for channel in self._channels:
                    cursor.execute(psql.SQL("LISTEN {}").format(psql.Identifier(channel)))
            return conn
        except Exception:
            logger.debug(
                "Could not open PostgreSQL LISTEN connection; falling back to polling.", exc_info=True
            )
            return None

    def wait(
        self,
        timeout: float,
        stop_event: threading.Event,
        *,
        wake_event: threading.Event | None = None,
    ) -> None:
        if stop_event.is_set() or (wake_event is not None and wake_event.is_set()):
            return
        if connection.vendor != "postgresql":
            if wake_event is not None:
                wake_event.wait(timeout)
            else:
                stop_event.wait(timeout)
            return
        if self._conn is None or self._conn.closed:
            self._conn = self._connect()
        if self._conn is None:
            if wake_event is not None:
                wake_event.wait(timeout)
            else:
                stop_event.wait(timeout)
            return
        deadline = time.monotonic() + timeout
        slice_cap = 0.25 if wake_event is not None else 0.5
        try:
            while not stop_event.is_set() and (wake_event is None or not wake_event.is_set()):
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return
                notified = False
                for _ in self._conn.notifies(timeout=min(remaining, slice_cap)):
                    notified = True
                    break
                if notified:
                    for _ in self._conn.notifies(timeout=0):
                        pass
                    return
        except Exception:
            logger.debug("PostgreSQL LISTEN wait interrupted; resetting listener.", exc_info=True)
            self.close()
            if wake_event is not None:
                wake_event.wait(min(timeout, 1.0))
            else:
                stop_event.wait(min(timeout, 1.0))

    def close(self) -> None:
        if self._conn is not None:
            try:
                self._conn.close()
            except Exception:
                pass
            self._conn = None


class Command(BaseCommand):
    help = "Run the durable queue stored in PostgreSQL."

    def add_arguments(self, parser):
        parser.add_argument("--once", action="store_true", help="Process at most one job.")
        parser.add_argument(
            "--queues",
            default="",
            help="Comma-separated queue names to process (e.g. realtime or heavy). Defaults to all queues.",
        )
        parser.add_argument(
            "--concurrency",
            type=int,
            default=1,
            help="Number of concurrent worker threads for claiming and running jobs.",
        )
        parser.add_argument(
            "--no-scheduler",
            action="store_true",
            help="Disable periodic scheduling and stale-lease recovery inside this worker.",
        )
        parser.add_argument(
            "--max-jobs",
            type=int,
            default=0,
            help="Exit cleanly after executing this many jobs (0 = unlimited).",
        )

    def handle(self, *args, **options):
        initialize("worker")
        previous_signals = {signum: signal.getsignal(signum) for signum in (signal.SIGTERM, signal.SIGINT)}
        try:
            return self.run_loop(options)
        finally:
            for signum, handler in previous_signals.items():
                signal.signal(signum, handler)
            shutdown()

    def _execute_job(self, job: BackgroundJob, *, duration, attempts, record_heartbeat) -> None:
        write_heartbeat(active=True)
        started = time.monotonic()
        outcome = "success"
        lease_interval = min(60.0, max(5.0, float(settings.JOB_LOCK_TIMEOUT_SECONDS) / 4.0))
        with job_context(job) as span:
            try:
                handler = handlers.get(job.job_type)
                if not handler:
                    raise CommandError(f"Unknown handler: {job.job_type}")
                with _LeaseRenewer(job, lease_interval, record_heartbeat), unit_tree_scope():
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

    def run_loop(self, options):
        if settings.PRODUCTION_CHECKS:
            call_command("production_check")
        queues = _parse_queues(options.get("queues"))
        concurrency = max(1, int(options.get("concurrency") or 1))
        no_scheduler = bool(options.get("no_scheduler"))
        max_jobs = max(0, int(options.get("max_jobs") or 0))
        once = bool(options.get("once"))

        meter = metrics.get_meter("govtic.jobs")
        duration = meter.create_histogram("govtic.job.duration", unit="s")
        attempts = meter.create_counter("govtic.job.attempts")
        queue_gauge = meter.create_gauge("govtic.queue.jobs")
        age_gauge = meter.create_gauge("govtic.queue.oldest_due_age", unit="s")
        heartbeat = meter.create_gauge("govtic.worker.heartbeat", unit="s")
        load_handlers()
        if not handlers:
            raise CommandError("No job handler has been registered.")
        worker_id = f"{socket.gethostname()}:{os.getpid()}"
        stop_event = threading.Event()
        wake_event = threading.Event()
        processed = 0
        processed_lock = threading.Lock()

        def stop(*_args):
            stop_event.set()
            wake_event.set()

        signal.signal(signal.SIGTERM, stop)
        signal.signal(signal.SIGINT, stop)
        last_schedule = 0.0
        queue_label = ",".join(queues) if queues else "all"

        def record_heartbeat() -> None:
            heartbeat.set(time.time(), {"job.pool": queue_label})

        self.stdout.write(f"Worker {worker_id} started (queues={queue_label}, concurrency={concurrency})")
        listener = None if once else _PostgresJobListener(queues)
        poll_timeout = (
            max(float(settings.JOB_POLL_SECONDS), 5.0)
            if connection.vendor == "postgresql"
            else float(settings.JOB_POLL_SECONDS)
        )

        def run_periodic_if_due() -> None:
            nonlocal last_schedule
            if no_scheduler or time.monotonic() - last_schedule < 60:
                return
            try:
                schedule_periodic_jobs()
                BackgroundJob.recover_stale()
                record_queue_metrics(queue_gauge, age_gauge)
            except DatabaseError:
                raise
            except Exception:
                # A scheduling bug must not stop queued jobs or restart-loop the worker.
                logger.exception("Periodic scheduling failed; retrying in a minute.")
            last_schedule = time.monotonic()

        def should_continue() -> bool:
            if stop_event.is_set():
                return False
            if max_jobs and processed >= max_jobs:
                return False
            return True

        def mark_processed() -> bool:
            nonlocal processed
            with processed_lock:
                processed += 1
                if max_jobs and processed >= max_jobs:
                    stop_event.set()
                    wake_event.set()
                    return False
                return True

        try:
            if concurrency == 1 or once:
                while should_continue():
                    close_old_connections()
                    write_heartbeat()
                    record_heartbeat()
                    try:
                        run_periodic_if_due()
                        job = BackgroundJob.claim(worker_id, queues=queues)
                    except DatabaseError:
                        logger.exception("Database unavailable; the worker will retry.")
                        close_old_connections()
                        stop_event.wait(min(5, max(1, settings.JOB_POLL_SECONDS)))
                        continue
                    if not job:
                        if once:
                            return
                        close_old_connections()
                        if listener is not None:
                            listener.wait(poll_timeout, stop_event)
                        else:
                            stop_event.wait(settings.JOB_POLL_SECONDS)
                        continue
                    self._execute_job(
                        job, duration=duration, attempts=attempts, record_heartbeat=record_heartbeat
                    )
                    mark_processed()
                    if once:
                        return
                return

            # Concurrent worker pool: main loop wakes immediately on job completion or LISTEN/NOTIFY.
            active_futures = set()
            claim_seq = 0
            with ThreadPoolExecutor(max_workers=concurrency, thread_name_prefix="job-worker") as pool:
                while should_continue():
                    wake_event.clear()
                    close_old_connections()
                    write_heartbeat(active=bool(active_futures))
                    record_heartbeat()
                    done = {f for f in active_futures if f.done()}
                    for future in done:
                        active_futures.discard(future)
                        try:
                            future.result()
                        except Exception:
                            logger.exception("Worker thread raised an unhandled exception.")
                    try:
                        run_periodic_if_due()
                        queue_empty = False
                        while len(active_futures) < concurrency and should_continue():
                            if max_jobs and processed + len(active_futures) >= max_jobs:
                                break
                            claim_seq += 1
                            job = BackgroundJob.claim(f"{worker_id}:c{claim_seq}", queues=queues)
                            if not job:
                                queue_empty = True
                                break

                            def _run_in_thread(claimed_job: BackgroundJob) -> None:
                                try:
                                    self._execute_job(
                                        claimed_job,
                                        duration=duration,
                                        attempts=attempts,
                                        record_heartbeat=record_heartbeat,
                                    )
                                finally:
                                    mark_processed()
                                    connections.close_all()
                                    wake_event.set()

                            active_futures.add(pool.submit(_run_in_thread, job))
                    except DatabaseError:
                        logger.exception("Database unavailable; the worker will retry.")
                        close_old_connections()
                        stop_event.wait(min(5, max(1, settings.JOB_POLL_SECONDS)))
                        continue
                    if not should_continue():
                        break
                    close_old_connections()
                    if len(active_futures) >= concurrency:
                        # All slots busy: wake immediately when any job finishes (or periodic heartbeat cap).
                        wake_event.wait(min(poll_timeout, 5.0))
                    elif queue_empty:
                        # Slots available but queue currently empty: wait on LISTEN/NOTIFY and job completion.
                        if listener is not None:
                            listener.wait(poll_timeout, stop_event, wake_event=wake_event)
                        else:
                            wake_event.wait(poll_timeout)
                for future in active_futures:
                    try:
                        future.result()
                    except Exception:
                        logger.exception("Worker thread raised an unhandled exception on shutdown.")
        finally:
            if listener is not None:
                listener.close()
            close_old_connections()
