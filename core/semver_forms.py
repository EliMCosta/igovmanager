from django import forms
from django.utils.translation import gettext_lazy

from core.semver import INITIAL_VERSION, PATTERN, validate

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
    """Business revisions number themselves: the version stays hidden and the model fills it on save."""
    if "semver" not in form.fields:
        return
    field = form.fields["semver"]
    field.widget = forms.HiddenInput()
    field.required = False
    field.strip = False
    field.validators.append(validate)
    instance = getattr(form, "instance", None)
    if instance and not instance._state.adding:
        field.disabled = True
    elif instance:
        form.initial["semver"] = ""
