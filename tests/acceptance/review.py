"""Run isolated workflow validation: .venv/bin/python -m tests.acceptance.review."""

from __future__ import annotations

import argparse
import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path
from uuid import uuid4

from tests.support.paths import REPO_ROOT

ROOT = REPO_ROOT


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--phase", choices=["all", "acceptance"], default="all")
    parser.add_argument("--runs", type=int, choices=[1, 2], default=2)
    parser.add_argument("--suite", choices=["all", "compliance"], default="all")
    args = parser.parse_args()
    python = ROOT / ".venv/bin/python"
    if Path(sys.prefix).resolve() != (ROOT / ".venv").resolve():
        parser.error("Run with the project's .venv/bin/python")
    project = f"govtic-review-{uuid4().hex[:10]}"
    artifacts = ROOT / "artifacts/tests/acceptance" / project
    artifacts.mkdir(parents=True)
    env = os.environ.copy()
    # Hold all sockets together so the selected ports are distinct.
    sockets = [socket.socket() for _ in range(6)]
    try:
        for sock in sockets:
            sock.bind(("127.0.0.1", 0))
        http, glpi, mail, ldap, postgres, tls = [sock.getsockname()[1] for sock in sockets]
    finally:
        for sock in sockets:
            sock.close()
    env.update(
        {
            "ACCEPTANCE_HTTP_PORT": str(http),
            "ACCEPTANCE_GLPI_PORT": str(glpi),
            "ACCEPTANCE_MAILPIT_PORT": str(mail),
            "ACCEPTANCE_LDAP_PORT": str(ldap),
            "GOVTIC_ACCEPTANCE_IMAGE": f"localhost/{project}:app",
            "GOVTIC_PLAYWRIGHT_IMAGE": f"localhost/{project}:browser",
            "ACCEPTANCE_BASE_URL": "http://proxy:8080",
            "LOAD_SYNTHETIC_DATA": "true",
            "POSTGRES_HOST": "127.0.0.1",
            "POSTGRES_PORT": str(postgres),
            "POSTGRES_USER": "govtic_acceptance",
            "POSTGRES_PASSWORD": "govtic-acceptance-db-only",
            "POSTGRES_TEST_DB": "test_govtic_review",
            "DJANGO_TEST_SQLITE": "false",
            "GLPI10_E2E_APP_TOKEN": "govtic-e2e-app-token",
            "GLPI10_E2E_USER_TOKEN": "govtic-e2e-user-token",
            "GOVTIC_TEST_ARTIFACTS": str(artifacts / "planning"),
            "COVERAGE_FILE": str(artifacts / ".coverage"),
        }
    )
    caddy = artifacts / "Caddyfile"
    caddy.write_text(
        "https://glpi-tls.local, https://localhost {\n tls internal\n reverse_proxy glpi:80\n}\n"
    )
    override = artifacts / "compose.json"
    override.write_text(
        json.dumps(
            {
                "services": {
                    "postgres": {"ports": [f"127.0.0.1:{postgres}:5432"]},
                    "glpi-tls": {
                        "ports": [f"127.0.0.1:{tls}:443"],
                        "volumes": [f"{caddy}:/etc/caddy/Caddyfile:ro,z"],
                    },
                    "playwright": {
                        "volumes": [
                            f"{artifacts}/browser-run:/work/artifacts/tests/acceptance:rw,z",
                        ]
                    },
                }
            },
            indent=2,
        )
    )
    compose = [
        "podman",
        "compose",
        "-p",
        project,
        "-f",
        str(ROOT / "compose.acceptance.yml"),
        "-f",
        str(override),
        "--profile",
        "test",
    ]

    def run(command, *, extra_env=None, check=True):
        print("+", " ".join(map(str, command)), flush=True)
        return subprocess.run(command, cwd=ROOT, env=env | (extra_env or {}), check=check, timeout=3600)

    def logs(label):
        containers = subprocess.check_output(
            [
                "podman",
                "ps",
                "-a",
                "--filter",
                f"label=io.podman.compose.project={project}",
                "--format",
                "{{.Names}}",
            ],
            text=True,
        ).splitlines()
        with (artifacts / f"{label}.log").open("w") as output:
            for container in containers:
                output.write(f"\n{container}\n")
                output.flush()
                subprocess.run(
                    ["podman", "logs", "--timestamps", container],
                    stdout=output,
                    stderr=subprocess.STDOUT,
                    check=False,
                )

    def ready(service, *, completed=False):
        deadline = time.monotonic() + 600
        while time.monotonic() < deadline:
            result = subprocess.run(
                [
                    "podman",
                    "ps",
                    "-a",
                    "--filter",
                    f"label=io.podman.compose.project={project}",
                    "--filter",
                    f"label=io.podman.compose.service={service}",
                    "--format",
                    "{{.Status}}",
                ],
                capture_output=True,
                text=True,
                check=True,
            )
            if ("Exited (0)" if completed else "(healthy)") in result.stdout:
                return
            if "unhealthy" in result.stdout or "Exited" in result.stdout:
                raise RuntimeError(f"{service} failed: {result.stdout}")
            time.sleep(3)
        raise RuntimeError(f"Timed out waiting for {service}")

    print(f"Artifacts: {artifacts}", flush=True)
    try:
        if args.phase == "all":
            run([str(ROOT / ".venv/bin/ruff"), "check", "."])
            run([str(python), "manage.py", "check", "--settings=tests.settings.sqlite"])
            run(
                [
                    str(python),
                    "manage.py",
                    "makemigrations",
                    "--check",
                    "--dry-run",
                    "--settings=tests.settings.sqlite",
                ]
            )
            run(
                [
                    str(python),
                    "manage.py",
                    "spectacular",
                    "--validate",
                    "--file",
                    str(artifacts / "openapi.yaml"),
                    "--settings=tests.settings.sqlite",
                ]
            )
            run(["npm", "run", "build"])
            run(
                [
                    str(python),
                    "-m",
                    "pytest",
                    "--ds=tests.settings.sqlite",
                    "--cov=core",
                    "--cov=governance",
                    "--cov=compliance",
                    "--cov=work",
                    "--cov=integrations",
                    "--cov-report=term:skip-covered",
                    f"--cov-report=json:{artifacts}/coverage.json",
                ]
            )
            coverage = json.loads((artifacts / "coverage.json").read_text())
            if coverage["totals"]["percent_covered"] <= 74.71:
                raise RuntimeError("Regression coverage did not exceed the 74.71% baseline")
            run(compose + ["up", "-d", "postgres"])
            ready("postgres")
            run([str(python), "-m", "pytest", "--ds=tests.settings.postgres"])
        run(compose + ["build", "init", "playwright"])
        for index in range(1, args.runs + 1):
            run(compose + ["up", "-d", "proxy", "worker"])
            ready("init", completed=True)
            ready("proxy")
            browser_command = compose + ["run", "--rm", "--no-deps", "playwright"]
            if args.suite == "compliance":
                browser_command += ["npm", "run", "test:acceptance:compliance"]
            run(browser_command)
            logs(f"acceptance-{index}")
            # Preserve each browser run before resetting disposable volumes.
            for name in ("browser-run",):
                path = artifacts / name
                if path.exists():
                    path.rename(artifacts / f"{name}-{index}")
            if index < args.runs:
                run(compose + ["down", "-v"])
        if args.suite == "compliance":
            run(
                [
                    str(python),
                    "-m",
                    "pytest",
                    "--ds=tests.settings.postgres",
                    "tests/integration/test_compliance_baselines.py",
                    "tests/integration/test_compliance_campaigns.py",
                    "tests/integration/test_compliance_assessments.py",
                    "tests/integration/test_compliance_external_audits.py",
                    "tests/integration/test_compliance_reports.py",
                    "tests/integration/test_compliance_views.py",
                    "tests/integration/test_compliance_review.py",
                ]
            )
            return
        run(
            [
                str(python),
                "-m",
                "pytest",
                "--ds=tests.settings.postgres",
                "tests/acceptance/test_glpi_official_images.py",
                "--run-external",
                "-k",
                "10",
            ],
            extra_env={
                "GLPI10_E2E_URL": f"https://localhost:{tls}",
                "GLPI_ALLOWED_PRIVATE_ORIGINS": f"https://localhost:{tls}",
            },
        )
        run(
            [
                str(python),
                "-m",
                "pytest",
                "--ds=tests.settings.postgres",
                "tests/acceptance/test_planning_workspace.py",
                "--run-browser",
                "-k",
                "browser_planning_complete_journey",
            ],
        )
    finally:
        logs("final")
        run(compose + ["down", "-v"], check=False)


if __name__ == "__main__":
    main()
