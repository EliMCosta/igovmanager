from django import forms

from core.module_access import MODULES


class ModuleConfigurationForm(forms.Form):
    enabled_keys = forms.MultipleChoiceField(
        choices=[(key, module.label) for key, module in MODULES.items()],
        required=False,
        widget=forms.CheckboxSelectMultiple,
    )
