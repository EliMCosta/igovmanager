from __future__ import annotations

import pytest
from django import forms

from core.form_presentation import field_presentation, form_layout
from governance.forms import ChangeAssessmentForm
from governance.models import ReferenceValue, ReferenceValueKind


class _Form(forms.Form):
    layout_sections = (
        {"title": "Main", "fields": ("name",)},
        {"title": "Extra", "fields": ("note", "flag", "other")},
    )
    field_presentation = {"note": {"required_when": "name=x flag~ other"}}
    name = forms.CharField()
    note = forms.CharField(required=False)
    flag = forms.BooleanField(required=False)
    other = forms.CharField(required=False)


def test_form_layout_flags_the_sections_with_mandatory_fields_and_errors() -> None:
    layout = form_layout(_Form())
    assert [(s["required"], s["errors"]) for s in layout["sections"]] == [(True, False), (False, False)]
    layout = form_layout(_Form(data={"note": "text"}))
    assert [(s["required"], s["errors"]) for s in layout["sections"]] == [(True, True), (False, False)]


def test_a_section_mandatory_only_by_rule_gets_a_live_mark_and_a_refused_form_keeps_its_baseline() -> None:
    layout = form_layout(_Form())
    assert [s["required_when"] for s in layout["sections"]] == [False, True]
    assert field_presentation(_Form(initial={"flag": True})["note"])["required_initial"] == ""
    bound = _Form(data={"name": "x"}, initial={"flag": True}, prefix="p")
    assert field_presentation(bound["note"])["required_initial"] == '{"p-flag": "on"}'


def test_required_when_follows_the_form_prefix() -> None:
    assert field_presentation(_Form()["note"])["required_when"] == "name=x flag~ other"
    assert field_presentation(_Form(prefix="p")["note"])["required_when"] == "p-name=x p-flag~ p-other"
    assert field_presentation(_Form()["name"])["required_when"] == ""


@pytest.mark.django_db
def test_change_form_flags_the_tabs_holding_mandatory_fields_and_errors() -> None:
    form = ChangeAssessmentForm(
        data={"title": "Patch", "description": "Patch the bus", "operational_class": "NORMAL"}
    )
    sections = {str(s["title"]): s for s in form_layout(form)["sections"]}

    assert sections["Scope and responsibility"]["required"] and sections["Scope and responsibility"]["errors"]
    assert sections["Implementation"]["required"] and sections["Implementation"]["errors"]
    assert sections["Identification"]["required"] and not sections["Identification"]["errors"]
    assert not sections["Authorization policy"]["errors"]


@pytest.mark.django_db
def test_change_form_marks_the_emergency_and_standard_rules_before_submit() -> None:
    form = ChangeAssessmentForm()
    expected = {
        "emergency_reason": "operational_class=EMERGENCY",
        "review_due": "operational_class=EMERGENCY",
        "policy": "operational_class=STANDARD",
    }
    for name, tokens in expected.items():
        assert field_presentation(form[name])["required_when"] == tokens


@pytest.mark.django_db
def test_change_type_offers_only_custom_types_and_vanishes_without_any() -> None:
    assert "change_type" not in ChangeAssessmentForm().fields

    custom = ReferenceValue.objects.create(
        kind=ReferenceValueKind.CHANGE_TYPE, code="HARDWARE", label="Hardware"
    )
    queryset = ChangeAssessmentForm().fields["change_type"].queryset
    assert list(queryset) == [custom]
