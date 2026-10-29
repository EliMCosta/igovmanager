"""A pinned Linux WebKit runtime for host-driven acceptance journeys."""

import os
import socket
import subprocess
import time
from contextlib import contextmanager
from uuid import uuid4


@contextmanager
def browser_runtime(browser, folder):
    if browser != "webkit" or os.environ.get("PLAYWRIGHT_WEBKIT_WS_ENDPOINT"):
        yield {}
        return
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    name = "govtic-webkit-" + uuid4().hex[:10]
    image = os.getenv("GOVTIC_PLAYWRIGHT_IMAGE", "localhost/govtic-playwright:1.62.1")
    script = (
        f"require('playwright').webkit.launchServer({{host:'127.0.0.1',port:{port},headless:true}})"
        ".then(server=>console.log(server.wsEndpoint()))"
    )
    try:
        subprocess.run(
            ["podman", "run", "-d", "--name", name, "--network", "host", image, "node", "-e", script],
            check=True,
            capture_output=True,
            text=True,
        )
        for _ in range(60):
            result = subprocess.run(["podman", "logs", name], capture_output=True, text=True, check=True)
            endpoints = [line for line in result.stdout.splitlines() if line.startswith("ws://")]
            if endpoints:
                (folder / "engine.log").write_text(result.stdout)
                yield {"PLAYWRIGHT_WEBKIT_WS_ENDPOINT": endpoints[-1]}
                return
            time.sleep(0.5)
        raise RuntimeError("WebKit server did not start; build the pinned Playwright image")
    finally:
        subprocess.run(["podman", "rm", "-f", name], capture_output=True, check=False)
