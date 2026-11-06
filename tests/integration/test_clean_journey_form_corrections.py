"""Regressions from the clean-instance journeys; UI guidance keeps domain rules intact."""

import json

import pytest
from django.forms.models import model_to_dict
from django.urls import reverse

from core.models import Role, RoleAssignment
from governance.forms import GuidingDocumentRevisionForm, PerformanceIndicatorForm
from governance.models import GuidingDocument, GuidingDocumentRevision, PlanningSolution, Service
from tests.support.institutional_targets import institutional_indicator
from tests.support.institutional_targets import oei as _oei
from tests.support.institutional_targets import pei as _pei
from tests.support.planning_workspace import planning_case as _planning_case

pei, oei, planning_case = _pei, _oei, _planning_case

pytestmark = pytest.mark.django_db


def form_data(form):
    return {name: form[name].value() for name in form.fields if form[name].value() not in (None, "")}


def test_edit_assignment_keeps_user_and_refuses_missing_user(client, unit, user_factory):
    admin = user_factory(role=Role.ADMIN)
    reader = user_factory(role=Role.VIEWER)
    assignment = reader.role_assignments.get()
    client.force_login(admin)
    url = reverse("management:role-assignment-edit", args=[assignment.pk])
    form = client.get(url, {"user": admin.pk}).context["form"]
    assert form["user"].value() == reader.pk
    data = form_data(form) | {"scope": "UNIT", "unit": str(unit.pk)}
    assert client.post(url, data | {"user": ""}).context["form"].errors["user"]
    assignment.refresh_from_db()
    assert assignment.unit_id is None
    assert client.post(url, data).status_code == 302
    assignment.refresh_from_db()
    assert assignment.user == reader and assignment.unit == unit
    assert RoleAssignment.objects.filter(pk=assignment.pk).count() == 1
    client.force_login(reader)
    assert client.post(url, data | {"unit": ""}).status_code == 403
    assignment.refresh_from_db()
    assert assignment.unit == unit


def test_pei_requires_both_dates_before_save_but_other_documents_do_not(pei):
    _, revision, _ = pei
    form = GuidingDocumentRevisionForm(instance=revision)
    assert form.fields["effective_from"].required and form.fields["effective_to"].required
    data = form_data(form)
    invalid = GuidingDocumentRevisionForm(
        data | {"effective_from": "", "effective_to": ""}, instance=revision
    )
    assert not invalid.is_valid()
    assert {"effective_from", "effective_to"} <= invalid.errors.keys()
    revision.refresh_from_db()
    assert GuidingDocumentRevisionForm(data, instance=revision).is_valid()
    normative = GuidingDocumentRevisionForm(
        instance=GuidingDocumentRevision(document=GuidingDocument(kind="POLICY"))
    )
    assert not normative.fields["effective_from"].required
    assert not normative.fields["effective_to"].required


def test_indicator_missing_target_and_wrong_level_point_to_visible_fields(oei, pei):
    indicator = institutional_indicator(oei[0], pei[2])
    data = model_to_dict(indicator) | {"target_kind": "institutional_objective"}
    invalid = PerformanceIndicatorForm(data | {"management_level": "TACTICAL"}, instance=indicator)
    assert not invalid.is_valid()
    assert "management_level" in invalid.errors and "__all__" not in invalid.errors
    indicator.refresh_from_db()
    missing = PerformanceIndicatorForm(
        data | {"target_kind": "", "institutional_objective": ""}, instance=indicator
    )
    assert not missing.is_valid()
    assert "target_kind" in missing.errors and "objective" not in missing.errors
    indicator.refresh_from_db()
    assert PerformanceIndicatorForm(data, instance=indicator).is_valid()


@pytest.mark.parametrize("missing", [True, False])
def test_indicator_service_unit_error_is_actionable_and_rule_still_applies(
    oei, pei, unit, other_unit, missing
):
    indicator = institutional_indicator(oei[0], pei[2])
    service = Service.objects.create(
        name="Scoped service", unit=unit, service_type="BUSINESS", description="Access"
    )
    data = model_to_dict(indicator) | {
        "target_kind": "service",
        "institutional_objective": "",
        "service": service.pk,
        "unit": "" if missing else other_unit.pk,
        "management_level": "TACTICAL",
    }
    form = PerformanceIndicatorForm(data, instance=indicator)
    assert not form.is_valid()
    assert "unit" in form.errors and "__all__" not in form.errors
    indicator.refresh_from_db()
    valid = PerformanceIndicatorForm(data | {"unit": unit.pk}, instance=indicator)
    assert valid.is_valid(), valid.errors


def test_action_switching_has_scoped_options_but_post_still_rejects_incompatible_links(planning_case, client):
    actor, *_, revision, action = planning_case
    original = action.solution
    other = PlanningSolution.objects.create(
        plan_revision=revision,
        code="OTHER",
        title="Other solution",
        description="Different scope",
        analysis_reason="Compare alternatives",
        owner=actor,
        unit=original.unit,
    )
    client.force_login(actor)
    url = reverse("management:planning-content-edit", args=["action", revision.pk, action.pk])
    form = client.get(url).context["form"]
    mapping = json.loads(form.fields["solution"].widget.attrs["data-solution-choices"])
    assert mapping[str(other.pk)]["contributing_goals"] == []
    assert set(mapping[str(original.pk)]["needs"]) == {
        str(pk) for pk in action.needs.values_list("pk", flat=True)
    }
    data = form_data(form)
    response = client.post(url, data | {"solution": str(other.pk)})
    assert "needs" in response.context["form"].errors
    assert "Select needs and goals belonging" in str(response.context["form"].errors)
    action.refresh_from_db()
    assert action.solution == original
    # A draft may clear its solution; this must not keep validating against the old one.
    assert client.post(url, data | {"solution": ""}).status_code == 302
    action.refresh_from_db()
    assert action.solution_id is None
    assert client.post(url, data).status_code == 302
