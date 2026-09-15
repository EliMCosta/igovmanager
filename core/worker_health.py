from __future__ import annotations

import json
import os
import time
from pathlib import Path


def process_started(pid):
    return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[19]


def write_heartbeat(*, active=False):
    # private worker-container tmpfs.
    path = Path(os.getenv("WORKER_HEARTBEAT_FILE", "/tmp/govtic-worker.json"))  # nosec B108
    temporary = path.with_suffix(".tmp")
    temporary.write_text(
        json.dumps(
            {
                "pid": os.getpid(),
                "started": process_started(os.getpid()),
                "timestamp": time.time(),
                "active": active,
            }
        )
    )
    temporary.replace(path)


def check_heartbeat():
    try:
        # private worker-container tmpfs.
        data = json.loads(Path(os.getenv("WORKER_HEARTBEAT_FILE", "/tmp/govtic-worker.json")).read_text())  # nosec B108
        os.kill(data["pid"], 0)
        if data["started"] != process_started(data["pid"]):
            return False
        # During a job, allow the configured lease. An idle worker must poll.
        maximum = int(os.getenv("JOB_LOCK_TIMEOUT_SECONDS", "900")) if data["active"] else 120
        return 0 <= time.time() - data["timestamp"] < maximum
    except (OSError, ValueError, KeyError, TypeError, IndexError):
        return False


if __name__ == "__main__":
    raise SystemExit(0 if check_heartbeat() else 1)
