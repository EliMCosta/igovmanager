"""PostgreSQL-backed process-local epoch cache with LISTEN/NOTIFY invalidation (zero Redis)."""

from __future__ import annotations

import logging
import os
import threading
from collections.abc import Callable
from time import monotonic
from typing import Any

from django.conf import settings
from django.db import DatabaseError, connection, transaction

logger = logging.getLogger(__name__)

_CHANNEL = "govtic_cache_invalidate"
_lock = threading.Lock()
_entries: dict[str, tuple[float, Any]] = {}
_generation = 0
_listener_started = False


def _reset_after_fork() -> None:
    global _lock, _listener_started, _generation
    _lock = threading.Lock()
    _entries.clear()
    _generation += 1
    _listener_started = False


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_reset_after_fork)


def _ttl_seconds() -> float:
    return float(getattr(settings, "CACHE_EPOCHS_TTL_SECONDS", 0.0) or 0.0)


def _ensure_listener() -> None:
    global _listener_started
    if _listener_started or connection.vendor != "postgresql":
        return
    with _lock:
        if _listener_started:
            return
        _listener_started = True
    thread = threading.Thread(target=_listen_loop, name="govtic-cache-listener", daemon=True)
    thread.start()


def _open_listener_connection():
    try:
        import psycopg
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
            cursor.execute(f"LISTEN {_CHANNEL}")
        return conn
    except Exception:
        logger.debug("Cache epoch LISTEN connection unavailable; relying on safety TTL.", exc_info=True)
        return None


def _listen_loop() -> None:
    global _generation
    conn = None
    backoff = 1.0
    while True:
        try:
            if conn is None or conn.closed:
                conn = _open_listener_connection()
                if conn is None:
                    threading.Event().wait(min(30.0, backoff))
                    backoff = min(30.0, backoff * 2.0)
                    continue
                backoff = 1.0
                # Flush entries loaded before LISTEN became active or during a disconnect window.
                with _lock:
                    _entries.clear()
                    _generation += 1
            for notify in conn.notifies(timeout=5.0):
                payload = (notify.payload or "").strip()
                with _lock:
                    _generation += 1
                    if payload == "*":
                        _entries.clear()
                    elif payload:
                        _entries.pop(payload, None)
        except Exception:
            logger.debug("Cache epoch listener error; reconnecting.", exc_info=True)
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass
                conn = None
            threading.Event().wait(min(10.0, backoff))


def get_or_load[T](namespace: str, loader: Callable[[], T]) -> T:
    """Return a cached immutable/copy-safe value when outside a transaction and TTL > 0."""
    ttl = _ttl_seconds()
    if ttl <= 0 or connection.in_atomic_block:
        return loader()
    _ensure_listener()
    now = monotonic()
    with _lock:
        cached = _entries.get(namespace)
        if cached is not None and now < cached[0]:
            return cached[1]
        gen = _generation
    value = loader()
    with _lock:
        # Avoid backfilling stale data if an invalidation/reconnect occurred while loader() ran.
        if _generation == gen:
            _entries[namespace] = (monotonic() + ttl, value)
    return value


def invalidate(namespace: str) -> None:
    """Evict a cache namespace locally and notify peer PostgreSQL workers on commit."""
    global _generation
    with _lock:
        _generation += 1
        if namespace == "*":
            _entries.clear()
        else:
            _entries.pop(namespace, None)

    def _broadcast() -> None:
        global _generation
        with _lock:
            _generation += 1
            if namespace == "*":
                _entries.clear()
            else:
                _entries.pop(namespace, None)
        if connection.vendor != "postgresql":
            return
        try:
            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_notify(%s, %s)", [_CHANNEL, namespace[:4000]])
        except DatabaseError:
            logger.debug("Skipping cache epoch broadcast for %s.", namespace, exc_info=True)

    transaction.on_commit(_broadcast)


def clear_all() -> None:
    global _generation
    with _lock:
        _generation += 1
        _entries.clear()
