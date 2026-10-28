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


def has_control(html, label, *, tag=None, **attributes):
    """Match an action's text and attributes independently of decorative child markup."""

    class Controls(HTMLParser):
        def __init__(self):
            super().__init__()
            self.open_controls = []
            self.found = False

        def handle_starttag(self, name, attrs):
            if name in {"a", "button", "summary"}:
                self.open_controls.append((name, dict(attrs), []))

        def handle_data(self, data):
            for _, _, parts in self.open_controls:
                parts.append(data)

        def handle_endtag(self, name):
            if not self.open_controls or self.open_controls[-1][0] != name:
                return
            control_tag, attrs, parts = self.open_controls.pop()
            text = " ".join("".join(parts).split())
            if text == label and (tag is None or tag == control_tag):
                self.found |= all(key in attrs and attrs[key] == value for key, value in attributes.items())

    parser = Controls()
    parser.feed(html)
    return parser.found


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
