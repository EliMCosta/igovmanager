"""Hardened HTML-to-PDF rendering using WeasyPrint with network and local file access disabled."""

from __future__ import annotations

from weasyprint import HTML
from weasyprint.urls import URLFetcher, URLFetchingError


class DenyURLFetcher(URLFetcher):
    """WeasyPrint URLFetcher that refuses all external and local URL fetches."""

    def __init__(self) -> None:
        super().__init__(allowed_protocols=(), allow_redirects=False, fail_on_errors=False)

    def fetch(self, url: str, headers=None):
        raise URLFetchingError("URL fetching is disabled during PDF generation.")


DENY_URL_FETCHER = DenyURLFetcher()


def render_pdf_from_html(html: str, *, pdf_tags: bool = True) -> bytes:
    """Render an HTML document to PDF bytes without allowing external or local URL fetches."""
    return HTML(string=html, url_fetcher=DENY_URL_FETCHER).write_pdf(pdf_tags=pdf_tags)
