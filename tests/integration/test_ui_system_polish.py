"""System-wide UI, template, accessibility, HTMX, and frontend JS regression tests."""

from __future__ import annotations

import pathlib
import re

import pytest
from django.urls import get_resolver, reverse

from core.models import Role
from work.models import Task

ROOT = pathlib.Path(__file__).resolve().parents[2]
TEMPLATE_ROOTS = (
    ROOT / "templates",
    ROOT / "governance" / "templates",
    ROOT / "core" / "templates",
)


def _web_templates() -> list[pathlib.Path]:
    files = sorted(
        p for base in TEMPLATE_ROOTS if base.exists() for p in base.rglob("*.html")
    )
    return [
        p
        for p in files
        if not p.relative_to(ROOT).as_posix().startswith(("templates/emails/", "templates/exports/"))
    ]


def _collect_url_names() -> set[str]:
    names: set[str] = set()

    def walk(resolver, prefix: str = "") -> None:
        for pattern in resolver.url_patterns:
            if hasattr(pattern, "url_patterns"):
                ns = f"{prefix}{pattern.namespace}:" if pattern.namespace else prefix
                walk(pattern, ns)
            elif pattern.name:
                names.add(f"{prefix}{pattern.name}")

    walk(get_resolver())
    return names


def test_all_template_urls_resolve():
    valid = _collect_url_names()
    url_re = re.compile(r"\{%\s*url\s+['\"]([^'\"]+)['\"]")
    broken: list[tuple[str, str]] = []
    for path in _web_templates():
        text = path.read_text(encoding="utf-8")
        for match in url_re.finditer(text):
            name = match.group(1)
            if name not in valid and not name.startswith("admin:"):
                broken.append((path.relative_to(ROOT).as_posix(), name))
    assert broken == []


def test_all_web_table_headers_declare_scope():
    th_re = re.compile(r"<th(\b[^>]*)>", re.I)
    missing: list[str] = []
    for path in _web_templates():
        text = path.read_text(encoding="utf-8")
        if "<table" not in text.lower():
            continue
        for match in th_re.finditer(text):
            if "scope=" not in match.group(1).lower():
                missing.append(path.relative_to(ROOT).as_posix())
                break
    assert missing == []


def test_all_web_buttons_declare_explicit_type():
    btn_re = re.compile(r"<button(\b[^>]*)>", re.I)
    missing: list[str] = []
    for path in _web_templates():
        text = path.read_text(encoding="utf-8")
        for match in btn_re.finditer(text):
            if "type=" not in match.group(1).lower():
                missing.append(path.relative_to(ROOT).as_posix())
                break
    assert missing == []


def test_all_full_pages_declare_title_block_and_no_duplicate_loads():
    missing_title: list[str] = []
    dup_loads: list[tuple[str, list[str]]] = []
    for path in _web_templates():
        rel = path.relative_to(ROOT).as_posix()
        text = path.read_text(encoding="utf-8")
        if re.search(r"\{%\s*extends\s+['\"](?:management/)?base\.html['\"]", text):
            if "block title" not in text:
                missing_title.append(rel)
        seen: set[str] = set()
        dups: set[str] = set()
        for load_args in re.findall(r"\{%\s*load\s+([^%]+?)%\}", text):
            for lib in load_args.split():
                if lib in seen:
                    dups.add(lib)
                seen.add(lib)
        if dups:
            dup_loads.append((rel, sorted(dups)))
    assert missing_title == []
    assert dup_loads == []


def test_all_web_svgs_have_accessibility_attributes():
    missing: list[tuple[str, int]] = []
    for path in _web_templates():
        rel = path.relative_to(ROOT).as_posix()
        text = path.read_text(encoding="utf-8")
        for match in re.finditer(r"<svg\b([^>]*)>", text, re.I):
            attrs = match.group(1).lower()
            if not any(attr in attrs for attr in ("aria-hidden=", "role=", "aria-label", "aria-labelledby")):
                missing.append((rel, text[: match.start()].count("\n") + 1))
    assert missing == []


def test_post_formaction_urls_preserve_analysis_scope():
    finding_detail = (ROOT / "templates/compliance/finding_detail.html").read_text(encoding="utf-8")
    assert 'formaction="{% scope_link %}{% url \'compliance:finding-action-evidence-upload\' action.pk %}{% endscope_link %}"' in finding_detail

    change_detail = (ROOT / "templates/management/change_detail.html").read_text(encoding="utf-8")
    for raw in re.findall(r'formaction="([^"]+)"', change_detail):
        assert "{% scope_link %}" in raw, f"Missing scope_link in change_detail formaction: {raw}"


def test_grc_report_detail_and_form_structural_fixes():
    detail = (ROOT / "templates/grc/report_detail.html").read_text(encoding="utf-8")
    assert 'colspan="{{ preview.headers|length|default:1 }}"' in detail
    assert '<span aria-hidden="true">PDF</span>' not in detail
    assert '<span aria-hidden="true">CSV</span>' not in detail
    assert '{% if correspondence_form.errors %} open{% endif %}' in detail

    report_form = (ROOT / "templates/grc/report_form.html").read_text(encoding="utf-8")
    content_part = report_form.split("{% block content %}", 1)[1].split("{% endblock %}", 1)[0]
    assert "<script " not in content_part
    assert "{% block scripts %}" in report_form
    assert "js/grc-reports.js" in report_form


def test_heading_order_in_auth_and_task_detail_templates():
    for rel in (
        "templates/registration/password_change.html",
        "templates/registration/totp_setup.html",
        "templates/management/task_detail.html",
    ):
        text = (ROOT / rel).read_text(encoding="utf-8")
        h1_pos = text.find("<h1")
        h2_pos = text.find("<h2")
        assert h1_pos != -1
        if h2_pos != -1:
            assert h1_pos < h2_pos, f"<h2> precedes <h1> in {rel}"


def test_frontend_js_htmx_reinitialization_and_error_guards():
    app_js = (ROOT / "static/js/app.js").read_text(encoding="utf-8")
    assert "initializeFormBehaviors" in app_js
    assert "initializeDynamicFormRules" in app_js
    assert 'document.body.addEventListener("htmx:timeout", requestFailed)' in app_js
    assert 'element.dispatchEvent(new CustomEvent("htmx:load"' in app_js

    semver_js = (ROOT / "static/js/semver.js").read_text(encoding="utf-8")
    assert "document.addEventListener('htmx:load'" in semver_js

    work_boards_js = (ROOT / "static/js/work-boards.js").read_text(encoding="utf-8")
    assert 'new CustomEvent("htmx:beforeCleanupElement"' in work_boards_js
    assert 'new CustomEvent("htmx:load"' in work_boards_js


@pytest.mark.django_db
@pytest.mark.locale("en")
def test_rendered_views_expose_titles_empty_states_and_table_accessibility(client, user_factory):
    # Public home renders cleanly without bare decorative SVGs
    home = client.get(reverse("public:home"))
    assert home.status_code == 200
    home_html = home.content.decode()
    assert '<svg class="icon">' not in home_html

    compliance_mgr = user_factory(role=Role.COMPLIANCE_MANAGER)
    client.force_login(compliance_mgr)

    # Compliance tracking list distinguishes unfiltered empty state from filtered empty state
    tracking = client.get(reverse("compliance:tracking-list"))
    assert tracking.status_code == 200
    tracking_html = tracking.content.decode()
    assert "No pending records available." in tracking_html
    assert "No record matches the applied filters." not in tracking_html
    assert '<th scope="col">' in tracking_html

    tracking_filtered = client.get(reverse("compliance:tracking-list"), {"q": "nonexistent-item"})
    assert tracking_filtered.status_code == 200
    assert "No record matches the applied filters." in tracking_filtered.content.decode()

    gov_mgr = user_factory(role=Role.GOVERNANCE_MANAGER)
    client.force_login(gov_mgr)

    # GRC report form has a real title and loads script outside content block
    grc_form = client.get(reverse("management:grc-report-create"))
    assert grc_form.status_code == 200
    grc_form_html = grc_form.content.decode()
    assert "<title>Prepare periodic report" in grc_form_html

    # GRC risk program renders aria-current on active tier and scope=col headers
    risk_program = client.get(reverse("management:risk-program"))
    assert risk_program.status_code == 200
    risk_program_html = risk_program.content.decode()
    assert 'aria-current="page"' in risk_program_html
    assert '<th scope="col">' in risk_program_html

    # Notification settings wraps event override tables in ui-table-scroll
    notif_settings = client.get(reverse("management:notification-settings"))
    assert notif_settings.status_code == 200
    assert 'class="notification-event-body ui-table-scroll"' in notif_settings.content.decode()

    # Task detail keeps heading order and unique comment attachment IDs
    task = Task.objects.create(
        title="Verify UI polish task",
        description="Check heading order and form accessibility.",
        assignee=gov_mgr,
        created_by=gov_mgr,
    )
    task_resp = client.get(reverse("management:task-detail", args=[task.pk]))
    assert task_resp.status_code == 200
    task_html = task_resp.content.decode()
    main_html = task_html.split('<main id="content"', 1)[1]
    assert main_html.index("<h1") < main_html.index("<h2")
    assert 'for="id_body"' in main_html
