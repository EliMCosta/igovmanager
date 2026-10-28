from __future__ import annotations

import os
import subprocess

import pytest
from django.test import RequestFactory
from django.utils.translation import override

from core.translation_catalog import JavaScriptCatalog
from tests.support.action_ui import action_pages as _fixture_action_pages
from tests.support.action_ui import render_action_pages
from tests.support.paths import REPO_ROOT as REPO_ROOT

action_pages = _fixture_action_pages


@pytest.mark.browser
def test_action_menus_in_browsers(tmp_path, action_pages):
    root = REPO_ROOT
    for name, html in action_pages.items():
        (tmp_path / f"{name}.html").write_text(html)
    (tmp_path / "javascript-catalog.js").write_bytes(
        JavaScriptCatalog.as_view()(RequestFactory().get("/jsi18n/")).content
    )
    for language in ("en", "pt-br", "es"):
        with override(language):
            for name, html in render_action_pages().items():
                (tmp_path / f"{language}-{name}.html").write_text(html)
            (tmp_path / f"{language}-catalog.js").write_bytes(
                JavaScriptCatalog.as_view()(RequestFactory().get("/jsi18n/")).content
            )
    (tmp_path / "screenshots").mkdir()
    result = subprocess.run(
        [
            "podman",
            "run",
            "--rm",
            "--shm-size=1g",
            "--security-opt",
            "label=disable",
            "--network",
            "none",
            "-v",
            f"{root}:/app:ro",
            "-v",
            f"{tmp_path}:/fixtures:ro",
            "-v",
            f"{tmp_path / 'screenshots'}:/screenshots",
            "-w",
            "/app",
            "-e",
            "NODE_PATH=/work/node_modules",
            os.environ.get("GOVTIC_PLAYWRIGHT_IMAGE", "localhost/govtic-playwright:1.62.1"),
            "node",
            "tests/acceptance/action-ui.browser.cjs",
        ],
        capture_output=True,
        text=True,
        timeout=360,
    )
    assert result.returncode == 0, result.stdout + result.stderr
