"""Run seeded browser suites on fresh disposable PostgreSQL databases."""

import argparse
import json
import os
import socket
import subprocess
import sys
import time
from uuid import uuid4

import httpx
import psycopg
from psycopg import sql

from tests.support.paths import ARTIFACTS, REPO_ROOT

SUITES = {
    "project-workspace": ("project-workspace", "PROJECT_WORKSPACE_FIXTURE"),
    "project-configuration": ("project-workspace", "PROJECT_WORKSPACE_FIXTURE"),
    "project-catalog-links": ("project-catalog-links", "PROJECT_WORKSPACE_FIXTURE"),
    "project-approaches": ("project-approaches", "APPROACH_FIXTURE"),
    "ppm": ("ppm", "PPM_FIXTURE"),
    "scheduling": ("scheduling", "SCHEDULING_FIXTURE"),
    "scrum": ("scrum", "SCRUM_FIXTURE"),
    "releases": ("releases", "RELEASE_FIXTURE"),
    "catalog-versions": ("releases", "RELEASE_FIXTURE"),
    "service-management": ("service-management", "SERVICE_MANAGEMENT_FIXTURE"),
    "security-patch": ("security", "SECURITY_FIXTURE"),
    "gantt-editor": ("gantt-editor", "GANTT_EDITOR_FIXTURE"),
    "acquisition-catalogs": ("acquisition-catalogs", "ACQUISITION_FIXTURE"),
    "acquisition-execution": ("acquisition-catalogs", "ACQUISITION_FIXTURE"),
}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--browser", choices=["all", "chromium", "firefox", "webkit"], default="all")
    parser.add_argument("--suite", choices=SUITES, action="append")
    args = parser.parse_args()
    if sys.prefix != str(REPO_ROOT / ".venv"):
        parser.error("Run with the project virtual environment")
    for key in ("POSTGRES_HOST", "POSTGRES_PORT", "POSTGRES_USER", "POSTGRES_PASSWORD"):
        if not os.environ.get(key):
            parser.error(f"{key} is required for a disposable PostgreSQL server")
    output = ARTIFACTS / "acceptance" / f"seeded-{uuid4().hex[:10]}"
    output.mkdir(parents=True)
    env = {
        **os.environ,
        "DJANGO_SETTINGS_MODULE": "tests.settings.acceptance",
        "ACCEPTANCE_MODE": "true",
        "DJANGO_DEBUG": "true",
        "DJANGO_SECRET_KEY": "disposable-browser-fixture-key-with-no-production-use",
        "CREDENTIAL_ENCRYPTION_KEYS": "dGVzdC1vbmx5LWtleS0zMi1ieXRlcy1sb25nISEhISE=",
        "DJANGO_ALLOWED_HOSTS": "localhost,127.0.0.1",
        "DJANGO_SECURE_SSL_REDIRECT": "false",
        "LDAP_URI": "",
        "EMAIL_BACKEND": "django.core.mail.backends.locmem.EmailBackend",
        "OTEL_SDK_DISABLED": "true",
        "PYTHONPATH": str(REPO_ROOT),
        "RELEASE_PYTHON": sys.executable,
        "RELEASE_ALLOWED_ORIGINS": "https://executor.example",
        "RELEASE_CALLBACK_BASE_URL": "https://callback.example",
    }
    database = psycopg.connect(
        dbname="postgres",
        host=env["POSTGRES_HOST"],
        port=env["POSTGRES_PORT"],
        user=env["POSTGRES_USER"],
        password=env["POSTGRES_PASSWORD"],
        autocommit=True,
    )
    base = "test_govtic_browser_" + uuid4().hex[:12]
    outcomes = []

    def execute(command, environment, log):
        return subprocess.run(
            command, cwd=REPO_ROOT, env=environment, stdout=log, stderr=subprocess.STDOUT, check=True
        )

    def drop(name):
        database.execute(sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(name)))

    try:
        database.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(base)))
        with (output / "migrate.log").open("w") as log:
            execute([sys.executable, "manage.py", "migrate", "--noinput"], env | {"POSTGRES_DB": base}, log)
        browsers = ["chromium", "firefox", "webkit"] if args.browser == "all" else [args.browser]
        for browser in browsers:
            for suite in args.suite or SUITES:
                folder = output / f"{browser}-{suite}"
                folder.mkdir()
                name = base + "_case"
                server = None
                worker = None
                database.execute(
                    sql.SQL("CREATE DATABASE {} TEMPLATE {}").format(
                        sql.Identifier(name), sql.Identifier(base)
                    )
                )
                try:
                    with socket.socket() as sock:
                        sock.bind(("127.0.0.1", 0))
                        port = sock.getsockname()[1]
                    fixture = folder / "fixture.json"
                    seed, variable = SUITES[suite]
                    case_env = env | {
                        "POSTGRES_DB": name,
                        variable: str(fixture),
                        "PRIVATE_MEDIA_ROOT": str(folder / "media"),
                        "WORKER_HEARTBEAT_FILE": str(folder / "worker-heartbeat.json"),
                        "ACCEPTANCE_BASE_URL": f"http://127.0.0.1:{port}",
                        "DJANGO_CSRF_TRUSTED_ORIGINS": f"http://127.0.0.1:{port}",
                        "PLAYWRIGHT_HTML_OUTPUT_DIR": str(folder / "report"),
                    }
                    if suite == "acquisition-execution":
                        case_env["ACQUISITION_EXECUTION_FIXTURE"] = "1"
                    source = f"import django,runpy; django.setup(); runpy.run_path('tests/acceptance/{seed}.seed.py',run_name='__main__')"
                    with (folder / "seed.log").open("w") as log:
                        execute([sys.executable, "-c", source], case_env, log)
                    if not fixture.exists():
                        payloads = [
                            line
                            for line in (folder / "seed.log").read_text().splitlines()
                            if line.startswith("{")
                        ]
                        fixture.write_text(json.dumps(json.loads(payloads[-1])))
                    with (folder / "server.log").open("w") as log:
                        server = subprocess.Popen(
                            [
                                sys.executable,
                                "manage.py",
                                "runserver",
                                f"127.0.0.1:{port}",
                                "--insecure",
                                "--noreload",
                            ],
                            cwd=REPO_ROOT,
                            env=case_env,
                            stdout=log,
                            stderr=subprocess.STDOUT,
                        )
                        for _ in range(60):
                            if server.poll() is not None:
                                raise RuntimeError("Fixture server exited; inspect server.log")
                            try:
                                if httpx.get(f"http://127.0.0.1:{port}/account/ready/").status_code == 200:
                                    break
                            except httpx.TransportError:
                                pass
                            time.sleep(0.5)
                        else:
                            raise RuntimeError("Fixture server did not become ready")
                        if suite in {"security-patch", "acquisition-catalogs", "acquisition-execution"}:
                            worker_log = (folder / "worker.log").open("w")
                            worker = subprocess.Popen(
                                [sys.executable, "manage.py", "runworker"],
                                cwd=REPO_ROOT,
                                env=case_env,
                                stdout=worker_log,
                                stderr=subprocess.STDOUT,
                            )
                            worker_log.close()
                        command = [
                            "node",
                            "node_modules/@playwright/test/cli.js",
                            "test",
                            "--config",
                            "tests/acceptance/playwright.config.js",
                            f"{suite}.spec.js",
                            "--project",
                            browser,
                            "--output",
                            str(folder / "results"),
                        ]
                        if suite == "gantt-editor":
                            command += ["--grep", "integrated"]
                        with (folder / "browser.log").open("w") as browser_log:
                            execute(command, case_env, browser_log)
                    outcomes.append({"browser": browser, "suite": suite, "passed": True})
                except (subprocess.CalledProcessError, RuntimeError, IndexError, ValueError) as exc:
                    outcomes.append({"browser": browser, "suite": suite, "passed": False, "error": str(exc)})
                finally:
                    if worker:
                        worker.terminate()
                        try:
                            worker.wait(timeout=10)
                        except subprocess.TimeoutExpired:
                            worker.kill()
                            worker.wait()
                    if server:
                        server.terminate()
                        try:
                            server.wait(timeout=10)
                        except subprocess.TimeoutExpired:
                            server.kill()
                            server.wait()
                    drop(name)
                    (output / "summary.json").write_text(json.dumps(outcomes, indent=2))
                    print(json.dumps(outcomes[-1]), flush=True)
        return int(any(not row["passed"] for row in outcomes))
    finally:
        drop(base)
        database.close()
        print(f"Artifacts: {output}", flush=True)


if __name__ == "__main__":
    raise SystemExit(main())
