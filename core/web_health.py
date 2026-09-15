"""Probe the local web process without external tools, proxies, or redirects."""

from __future__ import annotations

import argparse
from http.client import HTTPConnection, HTTPException


def check_health(path="/account/ready/", *, port=8000):
    connection = HTTPConnection("127.0.0.1", port, timeout=2)
    try:
        connection.request("GET", path, headers={"Host": "localhost"})
        return connection.getresponse().status == 200
    except (OSError, HTTPException):
        return False
    finally:
        connection.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "path", nargs="?", default="/account/ready/", choices=("/account/ready/", "/account/health/")
    )
    raise SystemExit(0 if check_health(parser.parse_args().path) else 1)
