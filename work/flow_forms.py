from django import forms
from django.utils.translation import gettext_lazy

from governance.forms import StyledModelForm

from .flow_models import CalendarDay


class CalendarDayForm(StyledModelForm):
    class Meta:
        model = CalendarDay
        fields = ["date", "working", "label"]
        widgets = {"date": forms.DateInput(attrs={"type": "date"})}


class StartFlowForm(forms.Form):
    target_date = forms.DateField(
        label=gettext_lazy("Target date"),
        required=False,
        widget=forms.DateInput(attrs={"type": "date", "class": "ui-input"}, format="%Y-%m-%d"),
        help_text=gettext_lazy("The date the flow must be finished by; the projection is compared with it."),
    )
