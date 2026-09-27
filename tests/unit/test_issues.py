from django.core.exceptions import ValidationError
from django.utils.translation import gettext_lazy

from core.issues import Issue


def test_issue_behaves_like_a_plain_string():
    issue = Issue("Fix the budget.")
    assert issue == "Fix the budget."
    assert "budget" in issue
    assert "Note: " + issue == "Note: Fix the budget."
    assert isinstance(issue, str)


def test_issue_carries_optional_routing_hints():
    issue = Issue("Fix the budget.", section="resources", anchor="budget-1", url="/plan/1/")
    assert issue.section == "resources"
    assert issue.anchor == "budget-1"
    assert issue.url == "/plan/1/"


def test_issue_defaults_hints_to_none():
    issue = Issue("Fix the budget.")
    assert issue.section is None
    assert issue.anchor is None
    assert issue.url is None


def test_issue_coerces_lazy_strings():
    issue = Issue(gettext_lazy("Save"))
    assert isinstance(issue, str)
    assert issue == "Save"


def test_issue_survives_validation_error_list_membership():
    errors = [Issue("Fix the budget.", section="resources"), "Plain message."]
    exc = ValidationError(errors)
    assert "Fix the budget." in exc.messages
    assert "Plain message." in exc.messages
