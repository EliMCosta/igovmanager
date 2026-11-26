"""Export maintenance freshness and an external HTTPS probe through OTLP."""

from __future__ import annotations

import json
import os
import shutil
import socket
import ssl
import time
from urllib.parse import urlsplit

import httpx
from opentelemetry import metrics

from core.telemetry import initialize, shutdown
from deploy.operations import Operations


def status_age(path):
    try:
        value = json.loads(path.read_text())
        if value.get("status") != "ok":
            return 1e12
        return max(0, time.time() - float(value["timestamp"]))
    except (OSError, ValueError, KeyError):
        return 1e12


def main():
    ops = Operations(os.environ.get("GOVTIC_ENV_FILE", "/etc/govtic/production.env"))
    if ops.env.get("OTEL_SDK_DISABLED", "true").lower() == "true":
        raise SystemExit("Telemetry is off (OTEL_SDK_DISABLED); the monitor has nothing to export")
    os.environ.update(ops.env)
    os.environ["GOVTIC_RELEASE"] = ops.image
    initialize("operations")
    meter = metrics.get_meter("govtic.operations")
    try:
        for operation in ("audit", "backup", "drill") if ops.backups else ("audit",):
            meter.create_gauge(f"govtic.{operation}.age", unit="s").set(
                status_age(ops.directory / f"{ops.project}-{operation}-status.json")
            )
        url = ops.env.get("GOVTIC_PUBLIC_URL", "")
        parsed = urlsplit(url)
        if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.query:
            raise ValueError("GOVTIC_PUBLIC_URL must be an HTTPS origin")
        context = ssl.create_default_context()
        started = time.monotonic()
        try:
            with httpx.Client(timeout=10, verify=context, follow_redirects=False, trust_env=False) as client:
                response = client.get(url.rstrip("/") + "/account/ready/")
                available = int(response.status_code == 200 and response.json().get("status") == "ok")
        except (httpx.HTTPError, ValueError):
            available = 0
        meter.create_gauge("govtic.probe.available").set(available)
        meter.create_gauge("govtic.probe.duration", unit="s").set(time.monotonic() - started)
        try:
            with (
                socket.create_connection((parsed.hostname, parsed.port or 443), timeout=10) as raw,
                context.wrap_socket(raw, server_hostname=parsed.hostname) as tls,
            ):
                expires = ssl.cert_time_to_seconds(tls.getpeercert()["notAfter"])
                remaining = max(0, expires - time.time())
        except (OSError, ValueError, KeyError):
            remaining = 0
        meter.create_gauge("govtic.tls.remaining", unit="s").set(remaining)
        free_ratio = meter.create_gauge("govtic.volume.free_ratio")
        backup_disk = shutil.disk_usage(ops.directory)
        free_ratio.set(backup_disk.free / backup_disk.total, {"volume.name": "backups"})
        for service, mount in (
            ("postgres", "/var/lib/postgresql/data"),
            ("web", "/app/private-media"),
            ("web", "/app/staticfiles"),
            ("proxy", "/var/cache/nginx/govtic"),
        ):
            try:
                result = (
                    ops.compose("exec", "-T", service, "df", "-Pk", mount).decode().splitlines()[-1].split()
                )
                fraction = int(result[3]) / int(result[1])
            except RuntimeError:
                # Stopped containers (for example during maintenance) are reported by
                # availability alerts rather than as 0% free disk space.
                try:
                    info = ops.inspect(service)
                except (OSError, RuntimeError, ValueError):
                    info = None
                if not info or not info.get("State", {}).get("Running"):
                    continue
                fraction = 0
            except (ValueError, IndexError, ZeroDivisionError):
                fraction = 0
            free_ratio.set(fraction, {"volume.name": mount.rsplit("/", 1)[-1]})
    finally:
        shutdown()


if __name__ == "__main__":
    main()
