"""Scan production Python; retain all findings and gate medium severity/confidence."""

import json
import subprocess
import sys

from tests.support.paths import ARTIFACTS, REPO_ROOT


def main():
    output = ARTIFACTS / "sast"
    output.mkdir(parents=True, exist_ok=True)
    report = output / "bandit.json"
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "bandit",
            "-c",
            "tests/sast/bandit.toml",
            "-r",
            "core",
            "work",
            "governance",
            "compliance",
            "integrations",
            "config",
            "deploy",
            "-f",
            "json",
            "-o",
            str(report),
        ],
        cwd=REPO_ROOT,
        check=False,
    )
    if result.returncode not in (0, 1):
        return result.returncode
    payload = json.loads(report.read_text())
    if payload.get("errors"):
        print(payload["errors"], file=sys.stderr)
        return 1
    blocked = [
        finding
        for finding in payload["results"]
        if finding["issue_severity"] in {"MEDIUM", "HIGH"}
        and finding["issue_confidence"] in {"MEDIUM", "HIGH"}
    ]
    for finding in blocked:
        print(f"{finding['filename']}:{finding['line_number']}: {finding['test_id']} {finding['issue_text']}")
    return int(bool(blocked))


if __name__ == "__main__":
    raise SystemExit(main())
