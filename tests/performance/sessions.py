"""Prepare real logins from independent clients, respecting per-source limits."""

import argparse
import json
import time
from pathlib import Path

import httpx


def prepare(manifest, index, clients, output):
    records = []
    for account in json.loads(manifest.read_text())["users"][index::clients]:
        with httpx.Client(base_url="http://proxy:8080", timeout=60) as client:
            page = client.get("/account/login/")
            page.raise_for_status()
            response = client.post(
                "/account/login/",
                data={
                    "username": account["username"],
                    "password": "GovticPerformance!2026",
                    "csrfmiddlewaretoken": client.cookies["csrftoken"],
                },
                headers={"Referer": "http://proxy:8080/account/login/"},
            )
            if response.status_code != 302 or response.headers.get("location") != "/manage/overview/":
                raise RuntimeError(f"Login failed for {account['username']}: {response.status_code}")
            records.append({**account, "cookies": dict(client.cookies)})
        print(f"Authenticated {account['username']}", flush=True)
        time.sleep(25)
    output.write_text(json.dumps(records))
    output.chmod(0o600)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--index", type=int, required=True)
    parser.add_argument("--clients", type=int, default=15)
    parser.add_argument("--directory", type=Path, default=Path("/results"))
    args = parser.parse_args()
    prepare(
        args.directory / "manifest.json",
        args.index,
        args.clients,
        args.directory / f"sessions-{args.index}.json",
    )
