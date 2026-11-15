"""Recovery, contextual navigation and scoped summaries in the GRC journey."""

from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest
from django.test import RequestFactory
from django.urls import Resolver404, resolve, reverse

from compliance.models import BaselineRevision, ComplianceProgram
from core.models import Role
from governance.services.grc_journey import bind_journey, journey_url, planning_route, planning_url
from tests.support import compliance as compliance_cases
from tests.support import planning_workspace as planning_cases
from tests.support.frontend import Elements, assert_references_resolve
from tests.support.institutional_grc import failed_assessment
from tests.support.institutional_grc import grc_case as _grc_case
from tests.support.risk_governance import create_risk

catalog_factory = compliance_cases.catalog_factory
planning_case = planning_cases.planning_case
grc_case = _grc_case
pytestmark = pytest.mark.django_db


@pytest.mark.parametrize(
    "operation,form_name,section",
    [
        ("baseline-add-requirement", "requirement_form", "baseline-normative"),
        ("baseline-add-direct", "direct_form", "baseline-direct"),
        ("baseline-defaults", "defaults_form", "baseline-defaults"),
    ],
)
def test_baseline_validation_keeps_values_and_opens_the_failed_operation(
    client, catalog_factory, user_factory, operation, form_name, section
):
    release, _, _ = catalog_factory()
    actor = user_factory(role=Role.GOVERNANCE_MANAGER)
    program = ComplianceProgram.objects.create(code="UX-RECOVERY", name="Recovery")
    baseline = BaselineRevision.objects.create(program=program, release=release, revision=1, created_by=actor)
    client.force_login(actor)
    response = client.post(
        reverse(f"compliance:{operation}", args=[baseline.pk]),
        {
            "rationale": "Keep this explanation",
            "owner": "invalid",
            "classification": "DSR",
        },
    )
    assert response.status_code == 200
    form = response.context[form_name]
    assert form.is_bound and form.errors
    if "rationale" in form.fields:
        assert form["rationale"].value() == "Keep this explanation"
    details = {attrs.get("id"): attrs for tag, attrs in Elements(response.text).elements if tag == "details"}
    assert "open" in details[section]
    assert_references_resolve(response.text)
    assert not baseline.direct_controls.exists()
    assert not baseline.requirements.exists()


def test_planning_journey_keeps_return_context_through_links_and_redirects(planning_case, client):
    manager, _, cycle, _, need, revision, action = planning_case
    risk = create_risk(need.unit, manager)
    client.force_login(manager)
    url = planning_url(reverse("management:planning-pdca", args=[revision.pk]), risk.pk)
    response = client.get(url)
    assert response.status_code == 200
    assert response.wsgi_request.grc_journey["code"] == risk.code
    assert reverse("management:risk-detail", args=[risk.pk]) in response.text
    links = [
        attrs["href"] for tag, attrs in Elements(response.text).elements if tag == "a" and "href" in attrs
    ]
    assert any("/content/" in link and f"grc_risk={risk.pk}" in link for link in links)
    # Saving a planning item returns to its workspace, still with the explicit risk context.
    edit = reverse("management:planning-content-edit", args=["action", revision.pk, action.pk])
    form = client.get(planning_url(edit, risk.pk)).context["form"]
    values = {}
    for field in form:
        value = field.value()
        if value is not None:
            values[field.name] = value
    response = client.post(planning_url(edit, risk.pk), values)
    assert response.status_code == 302
    assert parse_qs(urlsplit(response.url).query)["grc_risk"] == [str(risk.pk)]
    # A fresh tab without the parameter carries no sticky/session context.
    fresh = client.get(reverse("management:planning-pdca", args=[revision.pk]))
    assert not hasattr(fresh.wsgi_request, "grc_journey")


def _bound_journey(user, url, value):
    request = RequestFactory().get(url, {"grc_risk": value})
    request.user = user
    request.resolver_match = resolve(url)
    bind_journey(request)
    return getattr(request, "grc_journey", None)


def test_planning_context_ignores_invalid_and_invisible_risks(
    planning_case, client, other_unit, user_factory
):
    manager, _, _, _, need, revision, _ = planning_case
    url = reverse("management:planning-pdca", args=[revision.pk])
    viewer = user_factory(role=Role.GOVERNANCE_MANAGER, unit=need.unit)
    outsider = user_factory(role=Role.GOVERNANCE_MANAGER, unit=other_unit)
    hidden = create_risk(other_unit, outsider, code="R-HIDDEN")
    visible = create_risk(need.unit, viewer, code="R-VISIBLE")
    # The real visibility rules decide: a well-formed UUID grants nothing by itself.
    assert _bound_journey(viewer, url, str(hidden.pk)) is None
    assert _bound_journey(viewer, url, str(visible.pk))["code"] == visible.code
    assert _bound_journey(viewer, url, "invalid") is None
    client.force_login(manager)
    assert not hasattr(client.get(url, {"grc_risk": "invalid"}).wsgi_request, "grc_journey")
    assert planning_url("https://example.com/", hidden.pk) == "https://example.com/"
    assert planning_url("//example.com/", hidden.pk) == "//example.com/"
    assert planning_url(reverse("management:risk-list"), hidden.pk) == reverse("management:risk-list")


def test_risk_summary_preserves_the_direct_control_metric_and_findings(grc_case, client, monkeypatch):
    owner, _, _, _, risk = grc_case
    assessment = failed_assessment(grc_case)
    client.force_login(owner)
    response = client.get(reverse("management:risk-detail", args=[risk.pk]))
    assert response.status_code == 200
    assert response.context["risk_posture"]["control_count"] == 0
    assert response.context["risk_posture"]["finding_count"] == 1
    finding = response.context["source_findings"][0]
    assert finding.pk == assessment.findings.get().pk
    assert finding.visible_assessments == []  # The origin is not a later verification.
    # One note under the findings table explains the dash, instead of one notice per finding.
    assert response.context["findings_lack_assessment"] is True
    assert response.text.count("A dash means no later approved assessment is available in your access.") == 1
    assert_references_resolve(response.text)
    later = failed_assessment(grc_case, finding=finding)
    response = client.get(reverse("management:risk-detail", args=[risk.pk]))
    finding = next(item for item in response.context["source_findings"] if item.pk == finding.pk)
    assert [item.pk for item in finding.visible_assessments] == [later.pk]
    assert finding.verification_state == "not_verified"
    from compliance.models import AssessmentState

    assert finding.visible_assessments[0].state == AssessmentState.APPROVED
    assert finding.visible_assessments[0].result == "NONCONFORMING"
    # The aggregate must not reveal even the result/state of a later assessment outside access.
    from compliance.models import ControlAssessment

    monkeypatch.setattr(
        "governance.management_views.risks.scoped_assessments", lambda user: ControlAssessment.objects.none()
    )
    response = client.get(reverse("management:risk-detail", args=[risk.pk]))
    finding = next(item for item in response.context["source_findings"] if item.pk == finding.pk)
    assert finding.visible_assessments == []
    assert finding.verification_state is None


def test_report_customization_error_is_visible_and_keeps_the_main_data(grc_case, client):
    from django.utils import timezone

    actor = grc_case[0]
    client.force_login(actor)
    url = reverse("management:grc-report-create")
    form = client.get(url).context["form"]
    data = {field.name: field.value() for field in form if field.value() is not None}
    data.update({"recipients": "Committee: preserve this value", "columns": "unknown_column"})
    for field in ("period_start", "period_end", "as_of", "due_date"):
        data[field] = timezone.localdate().isoformat()
    response = client.post(url, data)
    assert response.status_code == 200
    assert response.context["form"].errors
    assert response.context["form"]["recipients"].value() == data["recipients"]
    elements = Elements(response.text).elements
    disclosure = next(
        attrs for tag, attrs in elements if tag == "details" and attrs.get("id") == "report-customization"
    )
    assert "open" in disclosure
    for name in ("columns", "layout", "recipients", "filter_status"):
        assert sum(attrs.get("name") == name for _, attrs in elements) == 1
    assert_references_resolve(response.text)


def test_duplicate_direct_control_keeps_the_rationale_and_reopens_the_form(
    client, catalog_factory, user_factory
):
    release, control, _ = catalog_factory()
    actor = user_factory(role=Role.GOVERNANCE_MANAGER)
    program = ComplianceProgram.objects.create(code="UX-DUPLICATE", name="Duplicate")
    baseline = BaselineRevision.objects.create(program=program, release=release, revision=1, created_by=actor)
    client.force_login(actor)
    url = reverse("compliance:baseline-add-direct", args=[baseline.pk])
    assert client.post(url, {"control": control.pk, "rationale": "First"}).status_code == 302
    # The view names the repeated control on the control field.
    response = client.post(url, {"control": control.pk, "rationale": "Keep this explanation"})
    assert response.status_code == 200
    form = response.context["direct_form"]
    assert not form.non_field_errors()
    assert control.code in " ".join(form["control"].errors)
    assert form["rationale"].value() == "Keep this explanation"
    details = {attrs.get("id"): attrs for tag, attrs in Elements(response.text).elements if tag == "details"}
    assert "open" in details["baseline-direct"]
    assert baseline.direct_controls.count() == 1


def test_report_customization_stays_closed_for_errors_outside_it(grc_case, client):
    from datetime import timedelta

    from django.utils import timezone

    client.force_login(grc_case[0])
    url = reverse("management:grc-report-create")
    form = client.get(url).context["form"]
    data = {field.name: field.value() for field in form if field.value() is not None}
    today = timezone.localdate()
    data.update(
        {
            "recipients": "Committee",
            "period_start": today.isoformat(),
            "period_end": (today - timedelta(days=1)).isoformat(),
            "as_of": today.isoformat(),
            "due_date": today.isoformat(),
        }
    )
    response = client.post(url, data)
    assert response.status_code == 200
    form = response.context["form"]
    assert form.errors and not form["columns"].errors and not form["layout"].errors
    disclosure = next(
        attrs
        for tag, attrs in Elements(response.text).elements
        if tag == "details" and attrs.get("id") == "report-customization"
    )
    assert "open" not in disclosure


@pytest.mark.locale("en")
def test_report_period_errors_name_their_field_and_a_customized_presentation_stays_open(grc_case, client):
    from datetime import timedelta

    from django.utils import timezone

    client.force_login(grc_case[0])
    url = reverse("management:grc-report-create")
    form = client.get(url).context["form"]
    data = {field.name: field.value() for field in form if field.value() is not None}
    today = timezone.localdate()
    data.update(
        {
            "recipients": "Committee",
            "period_start": today.isoformat(),
            "period_end": (today - timedelta(days=1)).isoformat(),
            "as_of": today.isoformat(),
            "due_date": today.isoformat(),
            "layout": "TABLE",
            "columns": ",".join(data["columns"].split(",")[:5]),
        }
    )
    response = client.post(url, data)
    assert response.status_code == 200
    form = response.context["form"]
    assert "before the start" in str(form["period_end"].errors)
    assert not form.non_field_errors()
    disclosure = next(
        attrs
        for tag, attrs in Elements(response.text).elements
        if tag == "details" and attrs.get("id") == "report-customization"
    )
    assert "open" in disclosure
    data.update({"period_end": today.isoformat(), "as_of": (today + timedelta(days=1)).isoformat()})
    form = client.post(url, data).context["form"]
    assert "future" in str(form["as_of"].errors) and not form.non_field_errors()


def _journey_values(html):
    """grc_risk values of a page's links and form actions, split into planning and other destinations."""
    planning, other = [], []
    for tag, attrs in Elements(html).elements:
        url = attrs.get("href") if tag == "a" else attrs.get("action") if tag == "form" else None
        if not url or not url.startswith("/"):
            continue
        parts = urlsplit(url)
        try:
            match = resolve(parts.path)
        except Resolver404:
            continue
        (planning if planning_route(match) else other).append(parse_qs(parts.query).get("grc_risk"))
    return planning, other


def test_risk_page_starts_the_journey_on_every_planning_link_while_coverage_is_pending(planning_case, client):
    manager, *_, need, _, action = planning_case
    pending = create_risk(need.unit, manager)
    accepted = create_risk(need.unit, manager, code="R-02", response="ACCEPT")
    linked = create_risk(need.unit, manager, code="R-03")
    # Linked without authorization: the panel lists rows that link to planning.
    action.governance_risks.add(linked)
    client.force_login(manager)
    for risk in (pending, linked):
        for name in ("management:risk-detail", "management:risk-edit"):
            planning, other = _journey_values(client.get(reverse(name, args=[risk.pk])).text)
            # Every planning entry point (panel, rows, demand, relations, sidebar) carries the risk; nothing else does.
            assert planning and all(value == [str(risk.pk)] for value in planning), name
            assert not any(other), name
    linked_planning = client.get(reverse("management:risk-detail", args=[linked.pk])).context["risk_planning"]
    assert linked_planning["state"] == "UNAUTHORIZED" and linked_planning["rows"]
    # An accepted risk has nothing to regularize: no journey starts.
    planning, other = _journey_values(client.get(reverse("management:risk-detail", args=[accepted.pk])).text)
    assert planning and not any(planning) and not any(other)


def test_query_only_links_keep_the_journey_only_on_planning_pages():
    risk_id = "00000000-0000-0000-0000-000000000001"
    on_planning = SimpleNamespace(grc_journey={"pk": risk_id})
    assert journey_url(on_planning, "?tab=needs#top") == f"?tab=needs&grc_risk={risk_id}#top"
    # On the risk page a query-only link reloads the risk, which is not planning.
    on_risk = SimpleNamespace(grc_journey_origin=risk_id)
    assert journey_url(on_risk, "?tab=history") == "?tab=history"
    assert journey_url(None, "?tab=needs") == "?tab=needs"


def test_action_form_in_the_risk_journey_marks_what_coverage_and_submission_require(planning_case, client):
    manager, _, cycle, _, need, revision, action = planning_case
    type(cycle.template).objects.filter(pk=cycle.template_id).update(require_resource_envelopes=True)
    risk = create_risk(need.unit, manager)
    client.force_login(manager)
    required = ["execution_scope", "monitoring_method", "handover_requirements", "estimated_person_days"]
    create = reverse("management:planning-content-create", args=["action", revision.pk])
    response = client.get(create, {"governance_risks": risk.pk})
    assert all(response.context["form"].fields[name].required for name in required)
    main = [field.name for field in response.context["form_sections"][0]["fields"]]
    assert set(required) <= set(main[: main.index("goal") + len(required) + 1])
    assert (
        f"To cover risk {risk.code}, fill in the items marked required; "
        f"then submit revision {revision.revision} for deliberation."
    ) in response.text
    # Editing the action from the risk's planning journey asks the same.
    edit = reverse("management:planning-content-edit", args=["action", revision.pk, action.pk])
    assert client.get(planning_url(edit, risk.pk)).context["form"].fields["monitoring_method"].required
    # Outside the journey the form keeps its usual requirements.
    assert not client.get(create).context["form"].fields["monitoring_method"].required


def test_report_from_a_template_whose_period_is_taken_shows_a_field_error(client, unit, user_factory):
    """G20: the view sets the template outside the form; the form still checks its period."""
    from core.models import RoleAssignment
    from governance.models import GRCReport, GRCReportProfile
    from governance.services import grc_reports

    preparer = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    RoleAssignment.objects.create(user=preparer, role_id=Role.COMPLIANCE_MANAGER, unit=unit)
    profile = GRCReportProfile.objects.create(
        unit=unit,
        kind="PERFORMANCE",
        cadence="QUARTERLY",
        name="Quarterly unit report",
        recipients="Committee",
        columns=list(grc_reports.PERFORMANCE_COLUMNS),
        filters={},
        owner=preparer,
    )
    client.force_login(preparer)
    url = reverse("management:grc-report-create") + f"?profile={profile.pk}"
    form = client.get(url).context["form"]
    data = {field.name: field.value() for field in form if field.value() is not None}
    if isinstance(data["columns"], list):
        data["columns"] = ",".join(data["columns"])
    for key in ("period_start", "period_end", "as_of", "due_date"):
        data[key] = str(data[key])
    assert client.post(url, data).status_code == 302

    second = client.post(url, data)

    assert second.status_code == 200
    assert second.context["form"].errors["period_start"] == [
        "A report from this template already exists for this period."
    ]
    assert GRCReport.objects.filter(profile=profile).count() == 1
