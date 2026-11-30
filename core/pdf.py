"""Hardened HTML-to-PDF rendering using WeasyPrint with network and local file access disabled."""

from __future__ import annotations

import threading

from weasyprint import HTML
from weasyprint.text.fonts import FontConfiguration
from weasyprint.urls import URLFetcher, URLFetchingError


class DenyURLFetcher(URLFetcher):
    """WeasyPrint URLFetcher that refuses all external and local URL fetches."""

    def __init__(self) -> None:
        super().__init__(allowed_protocols=(), allow_redirects=False, fail_on_errors=False)

    def fetch(self, url: str, headers=None):
        raise URLFetchingError("URL fetching is disabled during PDF generation.")


DENY_URL_FETCHER = DenyURLFetcher()
_FONT_CONFIG_LOCAL = threading.local()
_FONT_CONFIG_MAX_RENDERS = 200


def _thread_font_config() -> FontConfiguration:
    """Return a thread-local FontConfiguration, recycled periodically to keep Pango caches bounded."""
    config = getattr(_FONT_CONFIG_LOCAL, "config", None)
    renders = getattr(_FONT_CONFIG_LOCAL, "renders", 0)
    if config is None or renders >= _FONT_CONFIG_MAX_RENDERS:
        config = FontConfiguration()
        _FONT_CONFIG_LOCAL.config = config
        _FONT_CONFIG_LOCAL.renders = 0
    _FONT_CONFIG_LOCAL.renders += 1
    return config


def render_pdf_from_html(html: str, *, pdf_tags: bool = True) -> bytes:
    """Render an HTML document to PDF bytes without allowing external or local URL fetches."""
    return HTML(string=html, url_fetcher=DENY_URL_FETCHER).write_pdf(
        font_config=_thread_font_config(), pdf_tags=pdf_tags
    )
