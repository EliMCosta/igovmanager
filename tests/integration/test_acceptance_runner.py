"""The complete runner must retain failures and account for deferred scenarios."""

import json
import subprocess
import sys
from contextlib import nullcontext
from pathlib import Path

import pytest

from tests.acceptance import run


def report(browser, status):
    return {
        "stats": {"expected": int(status == "passed"), "skipped": int(status == "skipped"), "unexpected": 0},
        "suites": [
            {
                "specs": [
                    {
                        "file": "journey.spec.js",
                        "line": 12,
                        "title": "isolated journey",
                        "tests": [{"projectName": browser, "results": [{"status": status}]}],
                    }
                ]
            }
        ],
    }


@pytest.fixture
def runner(monkeypatch, tmp_path):
    for variable in (
        "ACCEPTANCE_BASE_URL",
        "ACCEPTANCE_GLPI_URL",
        "ACCEPTANCE_MAILPIT_URL",
        "POSTGRES_HOST",
        "POSTGRES_PORT",
        "POSTGRES_USER",
        "POSTGRES_PASSWORD",
    ):
        monkeypatch.setenv(variable, "disposable-test-fixture")
    monkeypatch.setattr(sys, "argv", ["runner", "--browser", "all", "--output", str(tmp_path / "run")])
    monkeypatch.setattr(run, "browser_runtime", lambda *args: nullcontext({}))
    return tmp_path / "run"


@pytest.mark.parametrize("seeded_status,expected_exit", [("passed", 0), ("skipped", 1), ("failed", 1)])
def test_deferred_cases_require_a_passing_seeded_execution(monkeypatch, runner, seeded_status, expected_exit):
    def execute(command, *, env, **kwargs):
        if command[0] == "node":
            browser = command[-1]
            folder = Path(env["ACCEPTANCE_OUTPUT_DIR"])
            folder.mkdir()
            (folder / "results.json").write_text(json.dumps(report(browser, "skipped")))
        else:
            folder = Path(command[-1])
            browser = folder.parent.name
            (folder / "suite").mkdir(parents=True)
            (folder / "summary.json").write_text("[]")
            (folder / "suite/results.json").write_text(json.dumps(report(browser, seeded_status)))
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(run.subprocess, "run", execute)
    assert run.main() == expected_exit
    outcomes = json.loads((runner / "summary.json").read_text())
    assert len(outcomes) == 6
    assert all(row["passed"] == (seeded_status == "passed") for row in outcomes if row["layer"] == "seeded")


def test_seed_setup_failure_keeps_summary_and_runs_remaining_browsers(monkeypatch, runner):
    attempted = []

    def execute(command, *, env, **kwargs):
        if command[0] == "node":
            browser = command[-1]
            attempted.append(browser)
            folder = Path(env["ACCEPTANCE_OUTPUT_DIR"])
            folder.mkdir()
            (folder / "results.json").write_text(json.dumps(report(browser, "skipped")))
        # A migration/setup failure exits before the fixture runner writes its summary.
        return subprocess.CompletedProcess(command, int(command[0] != "node"))

    monkeypatch.setattr(run.subprocess, "run", execute)
    assert run.main() == 1
    assert attempted == ["chromium", "firefox", "webkit"]
    outcomes = json.loads((runner / "summary.json").read_text())
    assert {row["browser"] for row in outcomes if not row["passed"]} == set(attempted)
    assert all((runner / browser / "fixtures.log").exists() for browser in attempted)
