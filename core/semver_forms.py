import json

from django import forms
from django.utils.translation import gettext_lazy

from core.semver import INITIAL_VERSION, PATTERN, automatic, validate

VERSION_HELP = gettext_lazy(
    "The business version identifies this revision. A suffix such as alpha or beta describes its version stage; approval status is recorded separately."
)


class SemVerWidget(forms.TextInput):
    template_name = "widgets/semver.html"

    class Media:
        js = ["js/semver.js"]

    def __init__(self, attrs=None):
        super().__init__(
            {
                "class": "ui-input",
                "placeholder": INITIAL_VERSION,
                "pattern": PATTERN,
                "maxlength": 80,
                "autocomplete": "off",
                **(attrs or {}),
            }
        )

    def get_context(self, name, value, attrs):
        context = super().get_context(name, value, attrs)
        context["widget"]["origin"] = self.attrs.get("data-origin", "")
        return context


class SemVerField(forms.CharField):
    def __init__(self, **kwargs):
        super().__init__(
            label=gettext_lazy("Business version"),
            max_length=80,
            strip=False,
            initial=INITIAL_VERSION,
            validators=[validate],
            widget=SemVerWidget,
            help_text=VERSION_HELP,
            **kwargs,
        )


def configure_version_form(form):
    """Enhance only forms that explicitly include the business version field."""
    if "semver" not in form.fields:
        return
    field = form.fields["semver"]
    field.widget = SemVerWidget()
    instance = getattr(form, "instance", None)
    if instance and not instance._state.adding:
        field.disabled = True
    elif instance:
        scope = instance.version_scope()
        if all(value is not None for value in scope.values()):
            values = list(type(instance).objects.filter(**scope).values_list("semver", flat=True))
            field.initial = automatic(values)
            field.widget.attrs["data-existing"] = json.dumps(values)
            if values:
                from core.semver import parse

                field.widget.attrs["data-origin"] = max(values, key=parse)
        else:
            field.initial = INITIAL_VERSION
    if instance and instance._state.adding:
        form.initial["semver"] = field.initial or INITIAL_VERSION
    field.label = gettext_lazy("Business version")
    field.help_text = VERSION_HELP
    field.validators.append(validate)
    field.required = True
    field.strip = False


class SuccessorVersionForm(forms.Form):
    semver = SemVerField()

    def __init__(self, *args, origin, existing=(), **kwargs):
        from core.semver import suggest

        super().__init__(*args, **kwargs)
        values = list(existing)
        self.initial["semver"] = suggest(
            origin, change="phase" if "-" in origin else "patch", existing=values
        )
        self.fields["semver"].widget.attrs.update(
            {"data-origin": origin, "data-existing": json.dumps(values)}
        )
