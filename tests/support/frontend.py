from __future__ import annotations

from html.parser import HTMLParser

from django import forms


class Elements(HTMLParser):
    def __init__(self, html):
        super().__init__()
        self.elements = []
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        self.elements.append((tag, dict(attrs)))


def assert_references_resolve(html):
    elements = Elements(html).elements
    ids = [attrs["id"] for _, attrs in elements if "id" in attrs]
    assert len(ids) == len(set(ids)), "Duplicate HTML IDs"
    for _, attrs in elements:
        for attribute in ("aria-describedby", "aria-labelledby", "for"):
            for reference in attrs.get(attribute, "").split():
                assert reference in ids, (attribute, reference)
        if attrs.get("href", "").startswith("#"):
            assert attrs["href"][1:] in ids


class ReviewForm(forms.Form):
    name = forms.CharField(label="Name", help_text="Enter the name.")
    groups = forms.MultipleChoiceField(
        label="Groups",
        choices=[("one", "First"), ("two", "Second")],
        widget=forms.CheckboxSelectMultiple,
        help_text="Choose a group.",
    )
    control = forms.CharField(label="Control", help_text="Choose a control.")


def review_form(*, multiple=False, prefix=None):
    form = ReviewForm(data={}, prefix=prefix)
    form.control_picker = {
        "field_name": "control",
        "search_url": "/search/",
        "selected_items": [],
        "multiple": multiple,
        "release_field_id": "",
        "help": "Search controls.",
    }
    return form
