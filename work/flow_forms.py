from django import forms
from django.forms import inlineformset_factory
from django.utils.translation import gettext_lazy

from governance.forms import StyledModelForm

from .flow_models import CalendarDay, FlowTemplate, FlowTemplateStep
from .flow_types import flow_type_choices


class FlowTemplateForm(StyledModelForm):
    class Meta:
        model = FlowTemplate
        fields = ["flow_type", "name", "description", "safety_margin_days", "is_default", "active", "process"]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["flow_type"] = forms.ChoiceField(
            label=gettext_lazy("Flow type"),
            choices=flow_type_choices(),
            widget=forms.Select(attrs={"class": "ui-select"}),
        )
        if not self.instance._state.adding and self.instance.runs.exists():
            self.fields["flow_type"].disabled = True

    def _get_validation_exclusions(self):
        exclude = super()._get_validation_exclusions()
        # save_template demotes the previous default atomically, then full_clean checks
        # the constraint. Checking it against the old default here would prevent replacement.
        exclude.add("is_default")
        return exclude


class FlowStepForm(StyledModelForm):
    predecessors = forms.CharField(
        label=gettext_lazy("Depends on"),
        required=False,
        max_length=400,
        help_text=gettext_lazy(
            'Step codes separated by commas. Blank: previous step. "-": starts with the flow.'
        ),
    )

    class Meta:
        model = FlowTemplateStep
        fields = [
            "position",
            "code",
            "title",
            "unit",
            "required_role",
            "required_capability",
            "assignee",
            "duration_days",
            "description",
        ]
        widgets = {"description": forms.Textarea(attrs={"rows": 2})}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["code"].required = False
        if not self.instance._state.adding:
            codes = sorted(step.code for step in self.instance.predecessors.all())
            # "-" even at position 1: blank would add a dependency if the step is moved later.
            self.fields["predecessors"].initial = ", ".join(codes) or "-"

    def validate_unique(self):
        # Reordering swaps positions; save_template checks uniqueness after renumbering.
        return None


StepFormSet = inlineformset_factory(
    FlowTemplate, FlowTemplateStep, form=FlowStepForm, extra=3, can_delete=True, validate_min=True, min_num=1
)


class CalendarDayForm(StyledModelForm):
    class Meta:
        model = CalendarDay
        fields = ["date", "working", "label"]
        widgets = {"date": forms.DateInput(attrs={"type": "date"})}


class StartFlowForm(forms.Form):
    template = forms.ModelChoiceField(
        label=gettext_lazy("Template"),
        queryset=FlowTemplate.objects.none(),
        widget=forms.Select(attrs={"class": "ui-select"}),
    )
    target_date = forms.DateField(
        label=gettext_lazy("Target date"),
        required=False,
        widget=forms.DateInput(attrs={"type": "date", "class": "ui-input"}, format="%Y-%m-%d"),
        help_text=gettext_lazy("The date the flow must be finished by; the projection is compared with it."),
    )

    def __init__(self, *args, flow_type_code, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["template"].queryset = FlowTemplate.objects.filter(flow_type=flow_type_code, active=True)
        choices = list(self.fields["template"].queryset[:2])
        if not self.initial.get("template") and len(choices) == 1:
            self.initial["template"] = choices[0]
