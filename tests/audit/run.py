"""Dependency and image audit entrypoints used by the release gate."""

import argparse
import subprocess
import sys

from tests.support.paths import ARTIFACTS, REPO_ROOT


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("category", choices=["dependencies", "images"])
    args = parser.parse_args()
    commands = (
        [
            [sys.executable, "-m", "pip_audit", "--strict"],
            ["npm", "audit", "--omit=dev", "--audit-level=high"],
        ]
        if args.category == "dependencies"
        else [["sh", "tests/audit/images.sh"]]
    )
    output = ARTIFACTS / "audit"
    output.mkdir(parents=True, exist_ok=True)
    failed = False
    for index, command in enumerate(commands):
        with (output / f"{args.category}-{index}.log").open("w") as log:
            result = subprocess.run(command, cwd=REPO_ROOT, stdout=log, stderr=subprocess.STDOUT, check=False)
        failed |= bool(result.returncode)
    return int(failed)


if __name__ == "__main__":
    raise SystemExit(main())
