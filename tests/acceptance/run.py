"""Run the stack journeys and every isolated fixture suite, retaining each report."""

import argparse
import json
import os
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4

from tests.acceptance.fixtures import SUITES
from tests.acceptance.runtime import browser_runtime
from tests.support.paths import ARTIFACTS, REPO_ROOT


def report_cases(report):
    """Match deferred stack cases to the same scenarios executed with their seeds."""
    cases = {}

    def visit(suite):
        for spec in suite.get("specs", []):
            for test in spec["tests"]:
                key = (Path(spec["file"]).name, spec["line"], spec["title"], test["projectName"])
                cases[key] = test["results"][-1]["status"]
        for child in suite.get("suites", []):
            visit(child)

    for suite in report["suites"]:
        visit(suite)
    return cases


@contextmanager
def record_browser_outcome(browser, outcomes, output):
    """Keep prior evidence and continue other engines when setup produces no report."""
    try:
        yield
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        outcome = {
            "browser": browser,
            "layer": "runner",
            "passed": False,
            "error": f"{type(exc).__name__}: {exc}",
        }
        outcomes.append(outcome)
        print(json.dumps(outcome), flush=True)
    finally:
        (output / "summary.json").write_text(json.dumps(outcomes, indent=2))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--browser", choices=["chromium", "firefox", "webkit", "all"], default="chromium")
    parser.add_argument("--output", type=Path, help="New evidence directory")
    args = parser.parse_args()
    if Path(sys.prefix).resolve() != (REPO_ROOT / ".venv").resolve():
        parser.error("Run with the project virtual environment")
    for key in (
        "ACCEPTANCE_BASE_URL",
        "ACCEPTANCE_GLPI_URL",
        "ACCEPTANCE_MAILPIT_URL",
        "POSTGRES_HOST",
        "POSTGRES_PORT",
        "POSTGRES_USER",
        "POSTGRES_PASSWORD",
    ):
        if not os.environ.get(key):
            parser.error(f"{key} is required (PostgreSQL must be disposable)")
    output = (args.output or ARTIFACTS / "acceptance" / f"complete-{uuid4().hex[:10]}").resolve()
    output.mkdir(parents=True)
    outcomes = []
    browsers = ["chromium", "firefox", "webkit"] if args.browser == "all" else [args.browser]
    for browser in browsers:
        folder = output / browser
        folder.mkdir()
        with record_browser_outcome(browser, outcomes, output), browser_runtime(browser, folder) as runtime:
            env = os.environ | runtime | {"ACCEPTANCE_OUTPUT_DIR": str(folder / "stack")}
            # Stack journeys deliberately defer these cases to their isolated seeds below.
            for _, variable in SUITES.values():
                env.pop(variable, None)
            env.pop("ACQUISITION_EXECUTION_FIXTURE", None)
            with (folder / "stack.log").open("w") as log:
                result = subprocess.run(
                    [
                        "node",
                        "node_modules/@playwright/test/cli.js",
                        "test",
                        "--config",
                        "tests/acceptance/playwright.config.js",
                        "--project",
                        browser,
                    ],
                    cwd=REPO_ROOT,
                    env=env,
                    stdout=log,
                    stderr=subprocess.STDOUT,
                    check=False,
                )
            stack_report = json.loads((folder / "stack/results.json").read_text())
            stats = stack_report["stats"]
            outcomes.append(
                {"browser": browser, "layer": "stack", "passed": result.returncode == 0, "stats": stats}
            )
            print(json.dumps(outcomes[-1]), flush=True)
            with (folder / "fixtures.log").open("w") as log:
                result = subprocess.run(
                    [
                        sys.executable,
                        "-m",
                        "tests.acceptance.fixtures",
                        "--browser",
                        browser,
                        "--output",
                        str(folder / "seeded"),
                    ],
                    cwd=REPO_ROOT,
                    env=env,
                    stdout=log,
                    stderr=subprocess.STDOUT,
                    check=False,
                )
            seeded = json.loads((folder / "seeded/summary.json").read_text())
            executed = {}
            for report in (folder / "seeded").glob("*/results.json"):
                executed.update(report_cases(json.loads(report.read_text())))
            uncovered = [
                key
                for key, status in report_cases(stack_report).items()
                if status == "skipped" and executed.get(key) != "passed"
            ]
            outcomes.append(
                {
                    "browser": browser,
                    "layer": "seeded",
                    "passed": result.returncode == 0 and not uncovered,
                    "deferred_stack_cases": stats["skipped"],
                    "uncovered_deferred_cases": uncovered,
                    "suites": seeded,
                }
            )
            print(json.dumps(outcomes[-1]), flush=True)
    print(f"Artifacts: {output}", flush=True)
    return int(any(not row["passed"] for row in outcomes))


if __name__ == "__main__":
    raise SystemExit(main())
