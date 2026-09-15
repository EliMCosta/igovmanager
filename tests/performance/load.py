"""Locust driver with explicit warm-up, measurement and recovery windows."""

from gevent import monkey

monkey.patch_all()

import argparse  # noqa: E402
import json  # noqa: E402
import random  # noqa: E402
import time  # noqa: E402
from collections import Counter  # noqa: E402
from pathlib import Path  # noqa: E402

import gevent  # noqa: E402
from locust.env import Environment  # noqa: E402
from locust.html import get_html_report  # noqa: E402
from locust.stats import StatsCSVFileWriter  # noqa: E402

from tests.performance.locustfile import GovticUser, initialize_accounts  # noqa: E402
from tests.performance.profiles import workload_stages  # noqa: E402
from tests.performance.thresholds import REQUIRED_OPERATIONS, evaluate  # noqa: E402


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=["smoke", "load", "stress", "soak"], default="load")
    parser.add_argument("--warmup", type=int, default=300)
    parser.add_argument(
        "--duration",
        type=int,
        help="Override measurement-stage seconds; stress recovery remains 300 seconds",
    )
    parser.add_argument("--users", type=int, default=50)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    random.seed(20260915)
    args.output.mkdir(parents=True, exist_ok=True)
    env = Environment(user_classes=[GovticUser], host="http://127.0.0.1:18084", stop_timeout=65)
    runner = env.create_local_runner()
    # Programmatic environments have their own event hooks.
    env.events.test_start.add_listener(initialize_accounts)
    statuses = Counter()

    @env.events.request.add_listener
    def record_status(response=None, **kwargs):
        if response is not None:
            statuses[response.status_code] += 1

    writer = StatsCSVFileWriter(env, [0.5, 0.95, 0.99], str(args.output / "locust"), full_history=True)
    csv_task = gevent.spawn(writer.stats_writer)
    stages = workload_stages(args.mode, args.users, args.duration)
    results = []
    try:
        for index, (users, duration) in enumerate(stages):
            transition_start = time.time()
            recovery = args.mode == "stress" and index == len(stages) - 1
            # Stop excess users in one batch. A paced down-ramp otherwise
            # waits for in-flight operations separately in every batch.
            runner.start(users, spawn_rate=150 if recovery else 5)
            # Spawn completion is explicit; a slow server must not shrink exposure.
            runner.spawning_greenlet.join()
            gevent.sleep(args.warmup if index == 0 else (0 if recovery else 10))
            env.stats.reset_all()
            statuses.clear()
            start = time.time()
            # Down-ramp and draining count against the five-minute recovery
            # deadline; never grant an extra settling window after saturation.
            measured_duration = max(0, duration - (start - transition_start)) if recovery else duration
            (args.output / "phase.json").write_text(
                json.dumps({"phase": "measurement", "users": users, "start": start})
            )
            gevent.sleep(measured_duration)
            end = time.time()
            rows = [
                {
                    "name": entry.name,
                    "method": entry.method,
                    "requests": entry.num_requests,
                    "failures": entry.num_failures,
                    "p50_ms": entry.get_response_time_percentile(0.5) or 0,
                    "p95_ms": entry.get_response_time_percentile(0.95) or 0,
                    "p99_ms": entry.get_response_time_percentile(0.99) or 0,
                    "rps": entry.num_requests / measured_duration if measured_duration else 0,
                }
                for entry in env.stats.entries.values()
                if entry.num_requests and not entry.name.startswith("setup/")
            ]
            failures = evaluate(
                rows,
                required=REQUIRED_OPERATIONS,
                minimum_samples=100 if args.mode == "load" and duration >= 900 else 1,
            )
            if runner.user_count != users:
                failures.append(f"Only {runner.user_count} of {users} users remained active")
            if recovery and measured_duration <= 0:
                failures.append("Down-ramp exceeded the recovery deadline")
            results.append(
                {
                    "users": users,
                    "start": start,
                    "end": end,
                    "duration": measured_duration,
                    "recovery_transition_seconds": start - transition_start if recovery else None,
                    "rows": rows,
                    "http_status_counts": dict(statuses),
                    "rate_limit_http_429": statuses[429],
                    "failures": failures,
                    "passed": not failures,
                }
            )
            (args.output / f"stage-{index}.html").write_text(get_html_report(env, show_download_link=False))
            (args.output / "results.json").write_text(
                json.dumps({"mode": args.mode, "stages": results}, indent=2)
            )
            print(
                json.dumps({"stage": index, "users": users, "passed": not failures, "failures": failures}),
                flush=True,
            )
    finally:
        runner.quit()
        csv_task.kill()
        writer.close_files()
    if env.process_exit_code:
        raise SystemExit(env.process_exit_code)
    # Stress overload is expected; the final recovery window must meet the SLO.
    raise SystemExit(0 if results[-1]["passed"] else 1)


if __name__ == "__main__":
    main()
