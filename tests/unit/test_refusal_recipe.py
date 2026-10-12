from django.core.exceptions import PermissionDenied, ValidationError
from django.utils import translation
from django.utils.translation import gettext_lazy

from core.issues import Issue
from core.localization import percent_lazy, render_text
from governance.services.releases import refusal_recipe


def test_a_message_by_field_is_read_like_a_list_of_messages():
    # full_clean() raises errors by field, which hold no error_list.
    assert refusal_recipe(ValidationError({"__all__": ["x"]})) == {"fn": "gettext", "args": ["x"]}
    both = refusal_recipe(ValidationError({"title": ["a"], "end": ["b"]}))
    assert both["fn"] == "format" and both["args"][0] == "{}; {}"


def test_a_denial_is_a_plain_message():
    assert refusal_recipe(PermissionDenied("No access.")) == {"fn": "gettext", "args": ["No access."]}


def test_an_issue_keeps_the_values_of_the_lazy_text_it_was_made_from():
    issue = Issue(percent_lazy(gettext_lazy("Ask: %(names)s."), names="Ana, Bia"), url="/x/")
    recipe = refusal_recipe(ValidationError([issue]))
    with translation.override("en"):
        assert render_text(recipe, "") == "Ask: Ana, Bia."
    assert recipe["fn"] == "percent" and recipe["kwargs"] == {"names": "Ana, Bia"}
