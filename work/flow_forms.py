from django import forms
from django.db.models import Q
from django.forms import inlineformset_factory
from django.utils.translation import gettext, gettext_lazy

from core.forms import person_label
from core.models import CapabilityCode
from core.permissions import has_action_capability
from governance.forms import StyledModelForm

from .flow_models import CalendarDay, FlowTemplate, FlowTemplateStep
from .flow_types import flow_type_choices
from .flows import legacy_types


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
        if self.instance._state.adding:  # a kind whose new flows start on a process takes no new template
            self.fields["flow_type"].choices = legacy_types()
        elif self.instance.runs.exists():
            self.fields["flow_type"].disabled = True
        # Ticking "default" demotes the current one: say which, before it happens.
        defaults = dict(FlowTemplate.objects.filter(is_default=True).values_list("flow_type", "name"))
        self.fields["is_default"].help_text = gettext(
            "Replaces the current default of its flow type, used in start alerts and when a flow starts. "
            "Current defaults: {defaults}."
        ).format(
            defaults="; ".join(f"{label}: {defaults.get(code, '—')}" for code, label in flow_type_choices())
        )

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
            "task_template",
        ]
        widgets = {"description": forms.Textarea(attrs={"rows": 2})}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        from work.forms import add_preset_fields
        from work.permissions import eligible_users

        from .models import TaskTemplate

        self.fields["task_template"].queryset = TaskTemplate.objects.filter(
            Q(active=True) | Q(pk=self.instance.task_template_id)
        )
        # Presets follow the template being saved (or the saved one): a new choice shows them after saving.
        chosen = self["task_template"].value() if self.is_bound else self.instance.task_template_id
        try:
            template = self.fields["task_template"].to_python(chosen)
        except forms.ValidationError:
            template = None  # the field reports the invalid choice
        stored = (
            self.instance.custom_values if template and template.pk == self.instance.task_template_id else {}
        )
        self.preset_template = template
        self.custom_field_names = add_preset_fields(self, template, stored)

        self.fields["code"].required = False
        # The unit may come from the record at start time: offer people who carry out tasks somewhere.
        self.fields["assignee"].queryset = eligible_users(
            None,
            capability=CapabilityCode.TASKS_MANAGE,
            action="execute",
            include=[self.instance.assignee_id],
        )
        if not self.instance._state.adding:
            codes = sorted(step.code for step in self.instance.predecessors.all())
            # "-" even at position 1: blank would add a dependency if the step is moved later.
            self.fields["predecessors"].initial = ", ".join(codes) or "-"

    def clean(self):
        from work.forms import pop_custom_values

        cleaned = super().clean()
        values = pop_custom_values(cleaned, self.custom_field_names)
        self.instance.custom_values = values if cleaned.get("task_template") == self.preset_template else {}
        assignee, unit = cleaned.get("assignee"), cleaned.get("unit")
        # Without a unit the record's unit applies; start_run checks the assignee against it.
        if (
            assignee
            and unit
            and not has_action_capability(
                assignee, CapabilityCode.TASKS_MANAGE, "execute", unit_id=str(unit.pk)
            )
        ):
            self.add_error(
                "assignee",
                gettext("{person} cannot carry out tasks in {unit}.").format(
                    person=person_label(assignee), unit=unit
                ),
            )
        elif assignee and not unit:
            # Not blocking: the record's unit is known only at start, but where they can work is known now.
            from core.models import OrganizationUnit
            from core.permissions import CapabilityGrants

            units = CapabilityGrants(assignee).units(CapabilityCode.TASKS_MANAGE, "execute")
            if units is not None:
                names = ", ".join(map(str, OrganizationUnit.objects.filter(pk__in=units).order_by("code")))
                self.warning = (
                    gettext(
                        'Step "{step}": {person} carries out tasks only in {units}; flows for records of '
                        "other units will be refused at start."
                    )
                    if names
                    else gettext(
                        'Step "{step}": {person} cannot carry out tasks in any unit; the flow will be refused at start.'
                    )
                ).format(step=cleaned.get("title", ""), person=person_label(assignee), units=names)
        return cleaned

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
