"""A service error keyed to a field the form does not offer is shown on the form, not a 500."""

import pytest
from django.contrib.auth.models import AnonymousUser
from django.core.exceptions import ValidationError

from compliance.models import ComplianceFinding, ComplianceProgram
from compliance.review_views import DispositionForm
from governance.forms import PlanningDecisionForm
from governance.management_views.process_instances import StartForm
from governance.pdca_views import AuthorizationForm, BaselinePlanningForm, CopyControlsForm, VerificationForm

pytestmark = pytest.mark.django_db


@pytest.mark.parametrize(
    ("form_class", "kwargs"),
    [
        (BaselinePlanningForm, {}),
        (CopyControlsForm, {}),
        (AuthorizationForm, {}),
        (PlanningDecisionForm, {}),
        (VerificationForm, {}),
        (StartForm, {}),
        (
            DispositionForm,
            {"actor": AnonymousUser(), "finding": ComplianceFinding(program=ComplianceProgram())},
        ),
    ],
)
def test_an_error_on_a_field_the_form_lacks_becomes_a_form_error(form_class, kwargs):
    form = form_class(data={}, **kwargs)
    form.is_valid()
    form.add_error(None, ValidationError({"not_on_this_form": ["Refused by the service."]}))
    assert "Refused by the service." in form.non_field_errors()
