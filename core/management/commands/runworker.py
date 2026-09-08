from __future__ import annotations

import logging
import os
import signal
import socket
import time

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import DatabaseError, close_old_connections

from core.jobs import handlers, load_handlers
from core.models import BackgroundJob
from core.scheduler import schedule_periodic_jobs

logger = logging.getLogger(__name__)


class Command(BaseCommand):
    help = "Executa a fila durável armazenada no PostgreSQL."

    def add_arguments(self, parser):
        parser.add_argument("--once", action="store_true", help="Processa no máximo um trabalho.")

    def handle(self, *args, **options):
        load_handlers()
        if not handlers:
            raise CommandError("Nenhum handler de trabalho foi registrado.")
        worker_id = f"{socket.gethostname()}:{os.getpid()}"
        running = True

        def stop(*_args):
            nonlocal running
            running = False

        signal.signal(signal.SIGTERM, stop)
        signal.signal(signal.SIGINT, stop)
        last_schedule = 0.0
        self.stdout.write(f"Worker {worker_id} iniciado")
        while running:
            try:
                if time.monotonic() - last_schedule >= 60:
                    schedule_periodic_jobs()
                    BackgroundJob.recover_stale()
                    last_schedule = time.monotonic()
                job = BackgroundJob.claim(worker_id)
            except DatabaseError:
                logger.exception("Banco indisponível; o worker tentará novamente.")
                close_old_connections()
                time.sleep(min(5, max(1, settings.JOB_POLL_SECONDS)))
                continue
            if not job:
                if options["once"]:
                    return
                time.sleep(settings.JOB_POLL_SECONDS)
                continue
            try:
                handler = handlers.get(job.job_type)
                if not handler:
                    raise CommandError(f"Handler desconhecido: {job.job_type}")
                result = handler(job.payload) or {}
                job.succeed(result)
            except Exception as exc:  # worker boundary: persist and retry every failure
                logger.exception("Background job %s failed", job.id)
                try:
                    job.fail(exc)
                except DatabaseError:
                    # The durable RUNNING attempt is recovered after its lease expires.
                    logger.exception("Não foi possível registrar a falha do trabalho %s.", job.id)
                    close_old_connections()
            if options["once"]:
                return
