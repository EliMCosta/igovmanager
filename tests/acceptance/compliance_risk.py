"""Repeat the real-login journey in disposable clones of the acceptance PostgreSQL.

Run with the project virtualenv: python -m tests.acceptance.compliance_risk.
The source is the selected acceptance stack. Each run reads a snapshot of its database.
Each browser gets a separate PostgreSQL container, web server, worker and media root.
"""

import argparse
import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path
from uuid import uuid4

import httpx

from tests.support.paths import ARTIFACTS, REPO_ROOT


def command(args, **kwargs):
    return subprocess.run(args, cwd=REPO_ROOT, check=True, **kwargs)


def available_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--browser", choices=["all", "chromium", "firefox", "webkit"], default="all")
    parser.add_argument("--output", type=Path)
    parser.add_argument(
        "--skip-exceptions",
        action="store_true",
        help="Debug the main journey only; omitted coverage stays explicit in the report",
    )
    args = parser.parse_args()
    run_id = uuid4().hex[:10]
    output = (args.output or ARTIFACTS / "acceptance" / f"compliance-risk-{run_id}").resolve()
    if output.exists() and any(output.iterdir()):
        parser.error("Use a new output directory; existing evidence must be preserved")
    output.mkdir(parents=True, exist_ok=True)
    project = os.environ.get("COMPOSE_PROJECT_NAME", "govtic-acceptance")
    metadata = json.loads(
        command(["podman", "inspect", f"{project}_web_1"], capture_output=True, text=True).stdout
    )[0]
    source_env = dict(item.split("=", 1) for item in metadata["Config"]["Env"])
    source_env = {
        key: value
        for key, value in source_env.items()
        if key not in {"HOME", "PATH", "PWD", "PYTHONPATH", "PLAYWRIGHT_BROWSERS_PATH"}
    }
    assert source_env["ACCEPTANCE_MODE"] == "true"
    source_db = source_env["POSTGRES_DB"]
    source_user = source_env["POSTGRES_USER"]
    source_pg = f"{project}_postgres_1"
    pg_image = json.loads(command(["podman", "inspect", source_pg], capture_output=True, text=True).stdout)[
        0
    ]["ImageName"]
    with (output / "source.dump").open("wb") as dump:
        command(
            [
                "podman",
                "exec",
                source_pg,
                "pg_dump",
                "-U",
                source_user,
                "-d",
                source_db,
                "-Fc",
                "--no-owner",
                "--no-privileges",
            ],
            stdout=dump,
        )
    results = []
    for browser in ["chromium", "firefox", "webkit"] if args.browser == "all" else [args.browser]:
        folder = output / browser
        folder.mkdir(exist_ok=True)
        pg_name = f"govtic-grc-{run_id}-{browser}"
        mail_name = pg_name + "-mail"
        browser_name = pg_name + "-engine"
        web = worker = None
        handles = []
        outcome = {
            "browser": browser,
            "run_id": run_id,
            "status": "FAILED",
            "complementary_suite": "NOT_RUN" if args.skip_exceptions else "PENDING",
        }
        try:
            command(
                [
                    "podman",
                    "run",
                    "-d",
                    "--name",
                    pg_name,
                    "-e",
                    f"POSTGRES_USER={source_user}",
                    "-e",
                    "POSTGRES_PASSWORD=journey-disposable-only",
                    "-e",
                    f"POSTGRES_DB={source_db}",
                    "-p",
                    "127.0.0.1::5432",
                    pg_image,
                ],
                capture_output=True,
            )
            for _ in range(60):
                ready = subprocess.run(
                    [
                        "podman",
                        "exec",
                        pg_name,
                        "pg_isready",
                        "-h",
                        "127.0.0.1",
                        "-U",
                        source_user,
                        "-d",
                        source_db,
                    ],
                    capture_output=True,
                )
                if ready.returncode == 0:
                    break
                time.sleep(1)
            with (output / "source.dump").open("rb") as dump, (folder / "restore.log").open("w") as log:
                command(
                    [
                        "podman",
                        "exec",
                        "-i",
                        pg_name,
                        "pg_restore",
                        "-U",
                        source_user,
                        "-d",
                        source_db,
                        "--no-owner",
                        "--no-privileges",
                        "--exit-on-error",
                    ],
                    stdin=dump,
                    stdout=log,
                    stderr=log,
                )
            pg_port = (
                command(["podman", "port", pg_name, "5432"], capture_output=True, text=True)
                .stdout.strip()
                .rsplit(":", 1)[1]
            )
            mail_image = json.loads(
                command(["podman", "inspect", f"{project}_mailpit_1"], capture_output=True, text=True).stdout
            )[0]["ImageName"]
            command(
                [
                    "podman",
                    "run",
                    "-d",
                    "--name",
                    mail_name,
                    "-p",
                    "127.0.0.1::1025",
                    "-p",
                    "127.0.0.1::8025",
                    mail_image,
                ],
                capture_output=True,
            )
            smtp_port = (
                command(["podman", "port", mail_name, "1025"], capture_output=True, text=True)
                .stdout.strip()
                .rsplit(":", 1)[1]
            )
            mail_port = (
                command(["podman", "port", mail_name, "8025"], capture_output=True, text=True)
                .stdout.strip()
                .rsplit(":", 1)[1]
            )
            port = available_port()
            env = {
                **os.environ,
                **source_env,
                "POSTGRES_HOST": "127.0.0.1",
                "POSTGRES_PORT": pg_port,
                "POSTGRES_PASSWORD": "journey-disposable-only",
                "LDAP_URI": f"ldap://127.0.0.1:{os.environ.get('ACCEPTANCE_LDAP_PORT', '10389')}",
                "LDAP_GROUP_ROLE_MAP_FILE": str(REPO_ROOT / "deploy/ldap-demo/role-map.json"),
                "SMTP_HOST": "127.0.0.1",
                "SMTP_PORT": smtp_port,
                "OTEL_SDK_DISABLED": "true",
                "PRIVATE_MEDIA_ROOT": str(folder / "media"),
                "DJANGO_ALLOWED_HOSTS": "localhost,127.0.0.1",
                "DJANGO_CSRF_TRUSTED_ORIGINS": f"http://127.0.0.1:{port}",
                "WORKER_HEARTBEAT_FILE": str(folder / "worker-heartbeat.json"),
                "ACCEPTANCE_BASE_URL": f"http://127.0.0.1:{port}",
                "GRC_JOURNEY_OUTPUT": str(folder),
                "GRC_JOURNEY_BROWSER": browser,
                "GRC_JOURNEY_ID": run_id + "-" + browser,
            }
            # GLPI is outside this cloned business journey; no external integration is called.
            env["GLPI_CA_BUNDLE"] = ""
            # The clone uses local private storage; existing source evidence is not copied.
            env = {key: value for key, value in env.items() if not key.startswith("MEDIA_S3_")}
            for task in ["migrate", "collectstatic"]:
                with (folder / f"{task}.log").open("w") as log:
                    command([sys.executable, "manage.py", task, "--noinput"], env=env, stdout=log, stderr=log)
            with (folder / "prepare.log").open("w") as log:
                command(
                    [
                        sys.executable,
                        "manage.py",
                        "shell",
                        "-c",
                        "exec(open('tests/acceptance/compliance-risk.probe.py').read())",
                    ],
                    env=env | {"GRC_JOURNEY_STAGE": "prepare"},
                    stdout=log,
                    stderr=log,
                )
            for name, argv in [
                ("web", ["runserver", f"127.0.0.1:{port}", "--insecure", "--noreload"]),
                ("worker", ["runworker"]),
            ]:
                log = (folder / f"{name}.log").open("w")
                handles.append(log)
                proc = subprocess.Popen(
                    [sys.executable, "manage.py", *argv], cwd=REPO_ROOT, env=env, stdout=log, stderr=log
                )
                if name == "web":
                    web = proc
                else:
                    worker = proc
            for _ in range(60):
                try:
                    if httpx.get(env["ACCEPTANCE_BASE_URL"] + "/account/health/").status_code == 200:
                        break
                except httpx.HTTPError:
                    pass
                time.sleep(1)
            if browser == "webkit":
                engine_port = available_port()
                command(
                    [
                        "podman",
                        "run",
                        "-d",
                        "--name",
                        browser_name,
                        "--network",
                        "host",
                        os.getenv("GOVTIC_PLAYWRIGHT_IMAGE", "localhost/govtic-playwright:1.62.1"),
                        "node",
                        "-e",
                        f"require('playwright').webkit.launchServer({{host:'127.0.0.1',port:{engine_port},headless:true}}).then(server=>console.log(server.wsEndpoint()))",
                    ],
                    capture_output=True,
                )
                for _ in range(60):
                    logs = command(["podman", "logs", browser_name], capture_output=True, text=True).stdout
                    endpoints = [line for line in logs.splitlines() if line.startswith("ws://")]
                    if endpoints:
                        env["PLAYWRIGHT_WEBKIT_WS_ENDPOINT"] = endpoints[-1]
                        break
                    time.sleep(0.5)
                else:
                    raise RuntimeError("WebKit server did not start")
                (folder / "engine.log").write_text(logs)
                outcome["engine_runtime"] = "isolated Playwright container 1.62.1"
            if not args.skip_exceptions:
                with (folder / "exceptions.log").open("w") as log:
                    command(
                        [
                            "node",
                            "node_modules/@playwright/test/cli.js",
                            "test",
                            "--config",
                            "tests/acceptance/playwright.config.js",
                            "compliance.spec.js",
                            f"--project={browser}",
                            "--reporter=json",
                            "--output",
                            str(folder / "exception-results"),
                        ],
                        env=env | {"GRC_EVIDENCE_OUTPUT": str(folder / "exceptions")},
                        stdout=log,
                        stderr=log,
                        timeout=900,
                    )
            if not args.skip_exceptions:
                outcome["complementary_suite"] = "PASSED"
            with (folder / "browser.log").open("w") as log:
                command(
                    ["node", "tests/acceptance/compliance-risk.browser.cjs"],
                    env=env,
                    stdout=log,
                    stderr=log,
                    # The cross-role journey captures every step, accessibility check and export.
                    timeout=3600,
                )
            if browser == "chromium":
                with (folder / "roadmap.log").open("w") as log:
                    command(
                        ["node", "tests/acceptance/planning-roadmap.browser.cjs"],
                        env=env | {"ROADMAP_OUTPUT": str(folder / "roadmap")},
                        stdout=log,
                        stderr=log,
                        timeout=120,
                    )
            with (folder / "persisted.log").open("w") as log:
                command(
                    [
                        sys.executable,
                        "manage.py",
                        "shell",
                        "-c",
                        "exec(open('tests/acceptance/compliance-risk.probe.py').read())",
                    ],
                    env=env | {"GRC_JOURNEY_STAGE": "verify"},
                    stdout=log,
                    stderr=log,
                )
            (folder / "mailpit.json").write_text(
                httpx.get(f"http://127.0.0.1:{mail_port}/api/v1/messages").text
            )
            from pypdf import PdfReader

            exports = []
            for pdf in sorted((folder / "downloads").glob("*.pdf")):
                if pdf.name == "decision.pdf":
                    continue
                reader = PdfReader(pdf)
                text = "\n".join(page.extract_text() or "" for page in reader.pages)
                assert reader.pages and text.strip(), f"Unreadable report: {pdf}"
                pdf.with_suffix(".txt").write_text(text)
                if pdf.name.startswith("risks-v"):
                    state = json.loads((folder / "state.json").read_text())
                    risk_id = state["riskCode"]
                    compact = "".join(text.split())
                    assert risk_id in compact, f"Risk ID missing from PDF: {pdf}"
                    import csv

                    expected_state = "Under treatment" if pdf.stem == "risks-v1" else "Closed"
                    pdf_row = compact.split(risk_id, 1)[1]
                    assert "".join(expected_state.split()) in pdf_row, f"Wrong risk state in PDF: {pdf}"
                    with pdf.with_suffix(".csv").open(encoding="utf-8-sig") as csv_file:
                        row = next(
                            (
                                row
                                for row in csv.DictReader(csv_file, delimiter=";")
                                if row["Risk ID"] == risk_id
                            ),
                            None,
                        )
                    assert row is not None, f"Risk ID missing from CSV: {pdf}"
                    assert row["Status"] == expected_state, f"Wrong risk state in CSV: {pdf}"
                command(
                    [
                        "pdftoppm",
                        "-f",
                        "1",
                        "-singlefile",
                        "-scale-to",
                        "1400",
                        "-png",
                        str(pdf),
                        str(pdf.with_suffix("")),
                    ],
                    capture_output=True,
                )
                exports.append({"file": pdf.name, "pages": len(reader.pages), "text_length": len(text)})
            (folder / "exports.json").write_text(json.dumps(exports, indent=2))
            messages = json.loads((folder / "mailpit.json").read_text())
            assert messages.get("total", messages.get("messages_count", 0)) > 0, (
                "No notification delivered to Mailpit"
            )
            outcome["status"] = "PASSED"
        except (
            subprocess.SubprocessError,
            OSError,
            ValueError,
            AssertionError,
            RuntimeError,
            httpx.HTTPError,
        ) as error:
            outcome["error"] = str(error)
        finally:
            for proc in (web, worker):
                if proc:
                    proc.terminate()
                    try:
                        proc.wait(timeout=10)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.wait()
            for handle in handles:
                handle.close()
            database_logs = subprocess.run(["podman", "logs", pg_name], capture_output=True, text=True)
            (folder / "database.log").write_text(database_logs.stdout + database_logs.stderr)
            subprocess.run(["podman", "rm", "-f", pg_name], capture_output=True)
            subprocess.run(["podman", "rm", "-f", mail_name], capture_output=True)
            subprocess.run(["podman", "rm", "-f", browser_name], capture_output=True)
            results.append(outcome)
            (output / "results.json").write_text(json.dumps(results, indent=2))
            print(json.dumps(outcome), flush=True)
    # The dump contains only local demo data, but is unnecessary in the evidence bundle.
    (output / "source.dump").unlink(missing_ok=True)
    from tests.acceptance.compliance_risk_report import build

    build(output)
    if any(item["status"] != "PASSED" for item in results):
        sys.exit(1)


if __name__ == "__main__":
    main()
