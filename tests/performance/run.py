"""Isolated benchmark CLI: setup, sessions, snapshot, restore, run, profile, matrix."""

import argparse
import csv
import hashlib
import json
import os
import subprocess
import sys
import time

from tests.performance.profiles import RECOVERY_SECONDS
from tests.support.paths import REPO_ROOT

ROOT = REPO_ROOT
OUTPUT = ROOT / "artifacts/tests/performance"
SERVICES = ("web", "worker-realtime", "worker-heavy", "scheduler", "pgbouncer", "postgres", "proxy")
APP_SERVICES = ("pgbouncer", "web", "worker-realtime", "worker-heavy", "scheduler", "proxy")
COMPOSE = ["podman", "compose", "-f", str(ROOT / "compose.performance.yml"), "-p", "govtic-performance"]


def command(args, **kwargs):
    return subprocess.run(args, cwd=ROOT, check=True, **kwargs)


def compose(*args, **kwargs):
    return command([*COMPOSE, *args], **kwargs)


def container(service):
    result = command(
        [
            "podman",
            "ps",
            "-aq",
            "--filter",
            "label=com.docker.compose.project=govtic-performance",
            "--filter",
            f"label=com.docker.compose.service={service}",
        ],
        capture_output=True,
        text=True,
    ).stdout.split()
    if len(result) != 1:
        raise RuntimeError(f"Expected exactly one isolated {service} container, got {len(result)}")
    return result[0]


def db(*args, **kwargs):
    return command(["podman", "exec", "-i", container("postgres"), *args], **kwargs)


def sql(statement):
    return db(
        "psql",
        "-U",
        "govtic_performance",
        "-d",
        "govtic_performance",
        "-At",
        "-v",
        "ON_ERROR_STOP=1",
        "-c",
        statement,
        capture_output=True,
        text=True,
    ).stdout.strip()


def check_database():
    if sql("SELECT current_database() || ':' || current_user") != "govtic_performance:govtic_performance":
        raise RuntimeError("Refusing operation outside the isolated database")


def budgets(cpu, memory, cpu_split="default"):
    if cpu not in (1, 2, 4) or memory not in (2, 4, 8):
        raise ValueError("Supported budgets: 1/2/4 CPU and 2/4/8 GiB")
    if cpu_split not in {"default", "database"}:
        raise ValueError("Unknown CPU split")
    # Sum of container quotas is exactly the advertised whole-stack ceiling.
    # Keep a >= 128 MiB floor for the Python scheduler container even under a 2 GiB stack budget.
    total_mib = memory * 1024
    scheduler_mib = max(128, int(total_mib * 0.03125))
    web_mib = int(total_mib * 0.50) - (scheduler_mib - int(total_mib * 0.03125))
    memory_by_service = {
        "WEB": web_mib,
        "DB": int(total_mib * 0.25),
        "PGBOUNCER": int(total_mib * 0.03125),
        "WORKER_REALTIME": int(total_mib * 0.0625),
        "WORKER_HEAVY": int(total_mib * 0.09375),
        "SCHEDULER": scheduler_mib,
        "PROXY": int(total_mib * 0.03125),
    }
    env = {}
    for service, cpu_share in (
        ("WEB", 0.55 if cpu_split == "database" else 0.65),
        ("DB", 0.30 if cpu_split == "database" else 0.20),
        ("PGBOUNCER", 0.025),
        ("WORKER_REALTIME", 0.035),
        ("WORKER_HEAVY", 0.05),
        ("SCHEDULER", 0.015),
        ("PROXY", 0.025),
    ):
        env[f"PERF_{service}_CPU"] = str(round(cpu * cpu_share, 3))
        env[f"PERF_{service}_MEMORY"] = f"{memory_by_service[service]}m"
    return env


def ready():
    import httpx

    for _ in range(90):
        try:
            response = httpx.get("http://127.0.0.1:18084/account/ready/", timeout=2)
            if response.status_code == 200:
                return
        except httpx.HTTPError:
            pass
        time.sleep(1)
    raise RuntimeError("Performance proxy did not become ready")


def sessions():
    from concurrent.futures import ThreadPoolExecutor

    command(
        [
            "podman",
            "cp",
            container("web") + ":/app/staticfiles/performance-manifest.json",
            str(OUTPUT / "manifest.json"),
        ]
    )

    def prepare(index):
        return command(
            [
                "podman",
                "run",
                "--rm",
                "--network",
                "govtic-performance_default",
                "--userns",
                "keep-id",
                "--user",
                str(os.getuid()),
                "-v",
                f"{OUTPUT}:/results:rw,z",
                "-v",
                f"{ROOT / 'tests'}:/app/tests:ro,z",
                "--entrypoint",
                "python",
                os.environ.get("PERF_IMAGE", "localhost/govtic-performance:baseline"),
                "-m",
                "tests.performance.sessions",
                "--index",
                str(index),
            ]
        )

    # Independent source IPs model separate browsers without relaxing Nginx limits.
    with ThreadPoolExecutor(max_workers=15) as pool:
        list(pool.map(prepare, range(15)))
    records = []
    for index in range(15):
        path = OUTPUT / f"sessions-{index}.json"
        records.extend(json.loads(path.read_text()))
        path.unlink()
    target = OUTPUT / "sessions.json"
    target.touch(mode=0o600, exist_ok=True)
    target.chmod(0o600)
    target.write_text(json.dumps(sorted(records, key=lambda r: r["username"])))


def snapshot():
    check_database()
    # Seed notifications and periodic reconciliation must finish before the
    # snapshot, otherwise each timed run starts with an arbitrary old backlog.
    for _ in range(360):
        pending = int(
            sql(
                "SELECT count(*) FROM core_backgroundjob WHERE status IN ('PENDING','RUNNING','RETRY') AND run_at <= now()"
            )
        )
        # The seed's DEAD performance.fixture rows are deliberate history, not failures.
        if int(
            sql(
                "SELECT count(*) FROM core_backgroundjob WHERE status='DEAD' AND job_type<>'performance.fixture'"
            )
        ):
            raise RuntimeError("Resolve failed fixture jobs before taking a snapshot")
        if pending == 0:
            break
        print(f"Waiting for {pending} fixture jobs", flush=True)
        time.sleep(5)
    else:
        raise RuntimeError("Fixture queue did not drain within 30 minutes")
    compose("stop", *APP_SERVICES)
    manifest_path = OUTPUT / "manifest.json"
    manifest = json.loads(manifest_path.read_text())
    manifest["seed_counts"] = manifest["counts"]
    manifest["counts"] = json.loads(
        sql(
            "SELECT json_build_object('users',(SELECT count(*) FROM auth_user),'projects',(SELECT count(*) FROM work_project),'tasks',(SELECT count(*) FROM work_task),'catalog',(SELECT count(*) FROM governance_service)+(SELECT count(*) FROM governance_itprocess),'audit',(SELECT count(*) FROM core_auditevent),'contracts',(SELECT count(*) FROM governance_contract))"
        )
    )
    manifest_path.write_text(json.dumps(manifest, indent=2))
    with (OUTPUT / "baseline.dump").open("wb") as target:
        db("pg_dump", "-U", "govtic_performance", "-d", "govtic_performance", "-Fc", stdout=target)
    (OUTPUT / "snapshot.json").write_text(
        json.dumps(
            {
                "database": "govtic_performance",
                "sha256": hashlib.sha256((OUTPUT / "baseline.dump").read_bytes()).hexdigest(),
            },
            indent=2,
        )
    )
    compose("up", "-d", *APP_SERVICES)


def restore():
    check_database()
    dump = OUTPUT / "baseline.dump"
    if not dump.is_file() or not (OUTPUT / "snapshot.json").is_file():
        raise RuntimeError("Create the isolated baseline snapshot first")
    provenance = json.loads((OUTPUT / "snapshot.json").read_text())
    if (
        provenance.get("database") != "govtic_performance"
        or provenance.get("sha256") != hashlib.sha256(dump.read_bytes()).hexdigest()
    ):
        raise RuntimeError("Snapshot provenance mismatch; refusing database replacement")
    if int(sql("SELECT count(*) FROM auth_user WHERE username NOT LIKE 'perf%'")) or not int(
        sql("SELECT count(*) FROM core_auditevent WHERE action='PERFORMANCE_HISTORY'")
    ):
        raise RuntimeError("Refusing to replace a database without the synthetic performance identity")
    compose("stop", *APP_SERVICES)
    # Only restore this fixed database in the verified, labeled disposable stack.
    with dump.open("rb") as source:
        db(
            "pg_restore",
            "-U",
            "govtic_performance",
            "-d",
            "govtic_performance",
            "--clean",
            "--if-exists",
            "--exit-on-error",
            stdin=source,
        )
    sql("ANALYZE")


def sample():
    result = {"time": time.time(), "containers": {}}
    for service in (*SERVICES, "mailpit"):
        cid = container(service)
        # PostgreSQL and Nginx images do not contain Python.
        raw = command(
            [
                "podman",
                "exec",
                cid,
                "sh",
                "-c",
                "for f in cpu.max cpu.stat memory.current memory.max memory.events; do echo FILE:$f; cat /sys/fs/cgroup/$f; done",
            ],
            capture_output=True,
            text=True,
        ).stdout
        fields = {}
        for block in raw.split("FILE:")[1:]:
            key, value = block.split("\n", 1)
            fields[key] = value.strip()
        for key in ("cpu.stat", "memory.events"):
            fields[key] = {k: int(v) for k, v in (line.split() for line in fields[key].splitlines())}
        fields["memory.current"] = int(fields["memory.current"])
        fields["memory.max"] = int(fields["memory.max"])
        result["containers"][service] = fields
    result["database"] = json.loads(
        sql(
            "SELECT json_build_object('connections',(SELECT count(*) FROM pg_stat_activity WHERE datname=current_database()),'waiting_locks',(SELECT count(*) FROM pg_locks WHERE NOT granted),'pending',(SELECT count(*) FROM core_backgroundjob WHERE status IN ('PENDING','RUNNING','RETRY')),'dead',(SELECT count(*) FROM core_backgroundjob WHERE status='DEAD' AND job_type<>'performance.fixture'),'oldest_due_seconds',(SELECT coalesce(extract(epoch FROM now()-min(run_at)),0) FROM core_backgroundjob WHERE status IN ('PENDING','RETRY') AND run_at<=now()))"
        )
    )
    return result


def run(args):
    import psutil

    if not (OUTPUT / "sessions.json").is_file():
        raise RuntimeError("Run sessions and snapshot before benchmarks")
    restore()
    env = {
        **os.environ,
        **budgets(args.cpu, args.memory, args.cpu_split),
        "PERF_IMAGE": args.image,
        "PERF_WORKERS": str(args.workers),
        "PERF_THREADS": str(args.threads),
    }
    compose("up", "-d", "--force-recreate", "mailpit", env=env)
    # Publish this image's manifest before serving requests. Retain hashed assets
    # from earlier images so rollback remains possible.
    compose(
        "--profile",
        "setup",
        "run",
        "--rm",
        "--no-deps",
        "init",
        "python",
        "manage.py",
        "collectreleaseassets",
        env=env,
    )
    compose("up", "-d", "--force-recreate", *SERVICES, env=env)
    ready()
    initial = sample()
    expected = budgets(args.cpu, args.memory, args.cpu_split)
    for service, prefix in (
        ("web", "WEB"),
        ("worker-realtime", "WORKER_REALTIME"),
        ("worker-heavy", "WORKER_HEAVY"),
        ("scheduler", "SCHEDULER"),
        ("pgbouncer", "PGBOUNCER"),
        ("postgres", "DB"),
        ("proxy", "PROXY"),
    ):
        actual = initial["containers"][service]
        quota, period = actual["cpu.max"].split()
        if (
            quota == "max"
            or abs(int(quota) / int(period) - float(expected[f"PERF_{prefix}_CPU"])) > 0.001
            or actual["memory.max"] != int(expected[f"PERF_{prefix}_MEMORY"][:-1]) * 1024**2
        ):
            raise RuntimeError(f"Effective cgroup limits differ from requested limits for {service}")
    stamp = time.strftime("%Y%m%d-%H%M%S")
    folder = (
        OUTPUT
        / f"{stamp}-{args.mode}-{args.cpu}cpu-{args.memory}gb-{args.workers}w{args.threads}t-{args.cpu_split}"
    )
    folder.mkdir()
    metadata = {
        "mode": args.mode,
        "users": args.users,
        "warmup_seconds": args.warmup,
        "duration_override_seconds": args.duration,
        "recovery_deadline_seconds": RECOVERY_SECONDS if args.mode == "stress" else None,
        "cpu": args.cpu,
        "cpu_split": args.cpu_split,
        "service_limits": budgets(args.cpu, args.memory, args.cpu_split),
        "memory_gib": args.memory,
        "workers": args.workers,
        "threads": args.threads,
        "image": command(
            ["podman", "image", "inspect", args.image, "--format", "{{.Id}}"], capture_output=True, text=True
        ).stdout.strip(),
        "revision": command(["git", "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip(),
        "diff_sha256": hashlib.sha256(
            command(["git", "diff", "HEAD"], capture_output=True).stdout
        ).hexdigest(),
        "dataset": json.loads((OUTPUT / "manifest.json").read_text())["counts"],
        "snapshot_sha256": hashlib.sha256((OUTPUT / "baseline.dump").read_bytes()).hexdigest(),
        "harness_sha256": hashlib.sha256(
            b"".join(p.read_bytes() for p in sorted((ROOT / "tests/performance").glob("*.py")))
            + (ROOT / "tests/settings/performance.py").read_bytes()
            + (ROOT / "compose.performance.yml").read_bytes()
            + (ROOT / "nginx/default.conf").read_bytes()
            + (ROOT / "nginx/proxy_locations.inc").read_bytes()
        ).hexdigest(),
        "telemetry": "disabled",
        "external_fixture": "isolated Mailpit SMTP; excluded from CPU/RAM budget",
        "host_cpu_count": os.cpu_count(),
        "host_load_average_at_start": os.getloadavg(),
        "rate_limits": "production",
        "started": time.time(),
        "qualifying": args.mode == "load"
        and args.users == 50
        and args.warmup >= 300
        and (args.duration is None or args.duration >= 900),
    }
    (folder / "metadata.json").write_text(json.dumps(metadata, indent=2))
    cmd = [
        sys.executable,
        "-m",
        "tests.performance.load",
        "--mode",
        args.mode,
        "--warmup",
        str(args.warmup),
        "--users",
        str(args.users),
        "--output",
        str(folder),
    ]
    if args.duration:
        cmd.extend(["--duration", str(args.duration)])
    process = subprocess.Popen(
        cmd, cwd=ROOT, env={**env, "PERF_SESSIONS": str(OUTPUT / "sessions.json"), "PERF_RUN_ID": stamp}
    )
    generator = psutil.Process(process.pid)
    samples = []
    try:
        while process.poll() is None:
            row = sample()
            try:
                row["generator"] = {
                    "rss": generator.memory_info().rss,
                    "cpu_percent": generator.cpu_percent(),
                }
            except psutil.NoSuchProcess:
                break
            row["host"] = {
                "cpu_percent": psutil.cpu_percent(),
                "available_memory": psutil.virtual_memory().available,
            }
            samples.append(row)
            with (folder / "resources.jsonl").open("a") as target:
                target.write(json.dumps(row) + "\n")
            time.sleep(5)
    finally:
        if process.poll() is None:
            process.terminate()
            process.wait(timeout=20)
    audit = command(
        ["podman", "exec", container("web"), "python", "manage.py", "verify_audit"],
        capture_output=True,
        text=True,
    ).stdout
    (folder / "audit.json").write_text(audit)
    from datetime import UTC, datetime

    proxy_log = command(
        [
            "podman",
            "logs",
            "--since",
            datetime.fromtimestamp(metadata["started"], UTC).isoformat(),
            container("proxy"),
        ],
        capture_output=True,
        text=True,
    )
    (folder / "proxy.log").write_text(proxy_log.stdout + proxy_log.stderr)
    metadata["nginx_rate_limit_events"] = (proxy_log.stdout + proxy_log.stderr).count("limiting requests")
    (folder / "metadata.json").write_text(json.dumps(metadata, indent=2))
    for service in ("pgbouncer", "web", "worker-realtime", "worker-heavy", "scheduler"):
        logs = command(
            [
                "podman",
                "logs",
                "--since",
                datetime.fromtimestamp(metadata["started"], UTC).isoformat(),
                container(service),
            ],
            capture_output=True,
            text=True,
        )
        (folder / f"{service}.log").write_text(logs.stdout + logs.stderr)
    summary = summarize(folder, samples)
    print(f"Results: {folder}", flush=True)
    return process.returncode or (0 if summary["stages"] and summary["stages"][-1]["passed"] else 1)


def summarize(folder, samples):
    metadata = json.loads((folder / "metadata.json").read_text())
    result_path = folder / "results.json"
    result = json.loads(result_path.read_text()) if result_path.exists() else {"stages": []}
    for stage in result["stages"]:
        window = [s for s in samples if stage["start"] <= s["time"] <= stage["end"]]
        if len(window) < 2:
            stage["failures"].append("Insufficient resource observations")
            stage["passed"] = False
            continue
        first, last = window[0], window[-1]
        cpu_seconds = (
            sum(
                last["containers"][s]["cpu.stat"]["usage_usec"]
                - first["containers"][s]["cpu.stat"]["usage_usec"]
                for s in SERVICES
            )
            / 1e6
        )
        successful = sum(
            r["requests"] - r["failures"]
            for r in stage["rows"]
            if r["name"].startswith(("read/", "write/", "report/"))
        )
        peak_memory = max(sum(s["containers"][name]["memory.current"] for name in SERVICES) for s in window)
        cpu_fraction = cpu_seconds / (last["time"] - first["time"]) / metadata["cpu"]
        memory_fraction = peak_memory / (metadata["memory_gib"] * 1024**3)
        stage["resources"] = {
            "cpu_seconds": cpu_seconds,
            "sampled_seconds": last["time"] - first["time"],
            "successful_operations": successful,
            "successful_operations_per_second": successful / stage["duration"],
            "cpu_seconds_per_successful_operation": cpu_seconds
            / (last["time"] - first["time"])
            * stage["duration"]
            / successful
            if successful
            else None,
            "cpu_per_operation_method": "sampled CPU rate scaled to measurement duration",
            "cpu_fraction": cpu_fraction,
            "peak_memory_bytes": peak_memory,
            "memory_fraction": memory_fraction,
            "headroom_20_percent": cpu_fraction <= 0.8 and memory_fraction <= 0.8,
            "generator_peak_cpu_percent": max(s["generator"]["cpu_percent"] for s in window),
            "external_smtp_fixture": {
                "cpu_seconds": (
                    last["containers"]["mailpit"]["cpu.stat"]["usage_usec"]
                    - first["containers"]["mailpit"]["cpu.stat"]["usage_usec"]
                )
                / 1e6,
                "peak_memory_bytes": max(s["containers"]["mailpit"]["memory.current"] for s in window),
            },
        }
        if any(last["containers"][s]["memory.events"].get("oom_kill", 0) for s in SERVICES):
            stage["failures"].append("Container OOM termination")
        if last["database"]["dead"]:
            stage["failures"].append("Dead background jobs")
        if stage["resources"]["generator_peak_cpu_percent"] >= 90:
            stage["failures"].append("Load generator may be saturated")
        stage["resources"]["throttled_seconds"] = {
            s: (
                last["containers"][s]["cpu.stat"].get("throttled_usec", 0)
                - first["containers"][s]["cpu.stat"].get("throttled_usec", 0)
            )
            / 1e6
            for s in SERVICES
        }
        stage["resources"]["memory_growth_bytes"] = {
            s: last["containers"][s]["memory.current"] - first["containers"][s]["memory.current"]
            for s in SERVICES
        }
        stage["resources"]["queue_start"] = first["database"]
        stage["resources"]["queue_end"] = last["database"]
        if (
            last["database"]["oldest_due_seconds"] > 5
            and last["database"]["pending"] > first["database"]["pending"]
        ):
            stage["failures"].append("Background queue grew and has overdue work")
        stage["passed"] = not stage["failures"]
    (folder / "summary.json").write_text(json.dumps({**metadata, **result}, indent=2))
    with (folder / "summary.csv").open("w") as target:
        writer = csv.writer(target)
        writer.writerow(
            ["users", "passed", "operation", "requests", "failures", "p50_ms", "p95_ms", "p99_ms"]
        )
        for stage in result["stages"]:
            for row in stage["rows"]:
                writer.writerow(
                    [
                        stage["users"],
                        stage["passed"],
                        row["name"],
                        *(row[k] for k in ("requests", "failures", "p50_ms", "p95_ms", "p99_ms")),
                    ]
                )

    return {**metadata, **result}


def main(mode=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "action", choices=["setup", "sessions", "snapshot", "run", "profile", "matrix", "compare"]
    )
    parser.add_argument("--mode", choices=["smoke", "load", "stress", "soak"], default=mode or "load")
    parser.add_argument("--cpu", type=int, choices=[1, 2, 4], default=2)
    parser.add_argument("--memory", type=int, choices=[2, 4, 8], default=4)
    parser.add_argument("--cpu-split", choices=["default", "database"], default="default")
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--threads", type=int, default=4)
    parser.add_argument("--users", type=int, default=50)
    parser.add_argument("--warmup", type=int, default=300)
    parser.add_argument(
        "--duration",
        type=int,
        help="Override measurement-stage seconds; stress recovery remains 300 seconds",
    )
    parser.add_argument("--repetitions", type=int, default=3)
    parser.add_argument(
        "--tune-workers", action="store_true", help="Also sweep 4x4, 1x4 and 2x2 Gunicorn configurations"
    )
    parser.add_argument("--image", default="localhost/govtic-performance:baseline")
    args = parser.parse_args()
    OUTPUT.mkdir(mode=0o700, parents=True, exist_ok=True)
    OUTPUT.chmod(0o700)
    os.environ["PERF_IMAGE"] = args.image
    if (
        args.repetitions < 1
        or args.workers < 1
        or args.threads < 1
        or not 1 <= args.users <= 150
        or args.warmup < 0
        or (args.duration is not None and args.duration < 1)
    ):
        parser.error("Positive workers/threads/duration, 1..150 users and nonnegative warmup are required")
    if args.action == "setup":
        if subprocess.run(["podman", "image", "exists", args.image], check=False).returncode:
            command(["podman", "build", "-t", args.image, "."])
        compose("up", "-d", "postgres", "mailpit")
        for _ in range(60):
            try:
                check_database()
                break
            except subprocess.CalledProcessError:
                time.sleep(1)
        else:
            raise RuntimeError("Disposable PostgreSQL did not become ready")
        compose("--profile", "setup", "run", "--rm", "--no-deps", "init")
        compose("up", "-d", *APP_SERVICES)
        ready()
        with (OUTPUT / "smtp-fixture.json").open("w") as target:
            command(
                ["podman", "exec", container("web"), "python", "-m", "tests.performance.fixture"],
                stdout=target,
            )
    elif args.action == "sessions":
        sessions()
    elif args.action == "snapshot":
        snapshot()
    elif args.action == "profile":
        command(["podman", "exec", container("web"), "python", "-m", "tests.performance.profile"])
        command(
            [
                "podman",
                "cp",
                container("web") + ":/tmp/performance-profile",
                str(OUTPUT / ("profile-" + time.strftime("%Y%m%d-%H%M%S"))),
            ]
        )
    elif args.action == "compare":
        from tests.performance.compare import compare

        compare(OUTPUT)
    elif args.action == "run":
        raise SystemExit(run(args))
    elif args.action == "matrix":
        configurations = ((4, 4), (1, 4), (2, 2)) if args.tune_workers else ((args.workers, args.threads),)
        for cpu in (1, 2, 4):
            for memory in (2, 4, 8):
                for workers, threads in configurations:
                    for _ in range(args.repetitions):
                        args.cpu, args.memory, args.workers, args.threads = cpu, memory, workers, threads
                        try:
                            run(args)
                        except (RuntimeError, subprocess.CalledProcessError) as exc:
                            with (OUTPUT / "matrix-errors.jsonl").open("a") as target:
                                target.write(
                                    json.dumps(
                                        {
                                            "cpu": cpu,
                                            "memory_gib": memory,
                                            "workers": workers,
                                            "threads": threads,
                                            "error": str(exc),
                                        }
                                    )
                                    + "\n"
                                )
        from tests.performance.compare import compare

        compare(OUTPUT)


if __name__ == "__main__":
    main()
