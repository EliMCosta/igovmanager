from django import forms
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.utils.translation import gettext, gettext_lazy

from core.forms import label_blank_choice
from core.models import OrganizationUnit
from core.unit_scope import suggest_analysis_unit

from .models import ExecutiveReport, ManagementPortfolio, Program, ProjectStatus
from .ppm_services import group_creation_units, kind_of, visible


class GroupForm(forms.ModelForm):
    layout_sections = (
        {"title": gettext_lazy("Identification"), "fields": ("code", "title", "description", "objective")},
        {"title": gettext_lazy("Scope and responsibility"), "fields": ("unit", "manager")},
        {
            "title": gettext_lazy("Schedule"),
            "fields": ("planned_start", "planned_end", "link_context"),
        },
    )
    field_presentation = {
        "code": {"size": "medium"},
        "title": {"size": "wide"},
    }

    class Meta:
        model = Program
        fields = [
            "code",
            "title",
            "description",
            "objective",
            "unit",
            "manager",
            "planned_start",
            "planned_end",
        ]
        widgets = {
            "planned_start": forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d"),
            "planned_end": forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d"),
            "description": forms.Textarea(attrs={"rows": 3}),
            "objective": forms.Textarea(attrs={"rows": 3}),
        }

    def __init__(self, *args, actor=None, context=None, **kwargs):
        super().__init__(*args, **kwargs)
        if self.instance._state.adding:
            self.fields["code"].required = False
            self.fields["code"].help_text = gettext("Leave blank to generate automatically.")
            if actor is not None:
                self.initial.setdefault("manager", actor.pk)
            if context is not None:
                self.initial.update(
                    unit=context.unit_id, planned_start=context.planned_start, planned_end=context.planned_end
                )
                self.fields["link_context"] = forms.BooleanField(
                    label=gettext("Link to {value0} when saving").format(value0=f"{context}"),
                    required=False,
                    initial=True,
                )

        if actor is not None and self.instance._state.adding:
            units, global_access = group_creation_units(actor, kind_of(self.instance))
            self.fields["unit"].queryset = units
            self.fields["unit"].required = not global_access
            candidates = list(units[:2])
            if not global_access and len(candidates) == 1:
                self.initial["unit"] = candidates[0].pk

        if actor is not None:
            suggest_analysis_unit(self, actor)
        from .permissions import eligible_users
        from .ppm_services import CAPABILITIES

        editing = not self.instance._state.adding
        self.fields["manager"].queryset = eligible_users(
            {self.instance.unit_id} if editing else self.fields["unit"].queryset.values("pk"),
            capability=CAPABILITIES[kind_of(self.instance)],
            include=[self.instance.manager_id],
        )
        self.fields["manager"].widget.attrs["data-searchable"] = "true"
        if not self.instance._state.adding:
            self.fields["code"].disabled = True
            self.fields["unit"].disabled = True
        for field in self.fields.values():
            label_blank_choice(field)


class PortfolioForm(GroupForm):
    class Meta(GroupForm.Meta):
        model = ManagementPortfolio


class ReportForm(forms.ModelForm):
    class Meta:
        model = ExecutiveReport
        fields = ["comment", "health", "next_steps"]
        widgets = {
            "comment": forms.Textarea(attrs={"rows": 3}),
            "next_steps": forms.Textarea(attrs={"rows": 2}),
        }


class FilterForm(forms.Form):
    q = forms.CharField(label=gettext_lazy("Search code or name"), required=False)
    portfolio = forms.ModelMultipleChoiceField(
        label=gettext_lazy("Portfolio"), queryset=ManagementPortfolio.objects.none(), required=False
    )
    program = forms.ModelMultipleChoiceField(
        label=gettext_lazy("Program"), queryset=Program.objects.none(), required=False
    )
    unit = forms.ModelMultipleChoiceField(
        label=gettext_lazy("Unit"), queryset=OrganizationUnit.objects.all(), required=False
    )
    manager = forms.ModelMultipleChoiceField(
        label=gettext_lazy("Owner"), queryset=get_user_model().objects.none(), required=False
    )
    status = forms.MultipleChoiceField(
        label=gettext_lazy("Status"),
        choices=[("", gettext_lazy("All")), *ProjectStatus.choices],
        required=False,
    )
    health = forms.MultipleChoiceField(
        label=gettext_lazy("Assessment of the manager"),
        choices=[
            ("", gettext_lazy("All")),
            *ExecutiveReport._meta.get_field("health").choices,
            ("NONE", gettext_lazy("No report")),
        ],
        required=False,
    )
    automatic_health = forms.MultipleChoiceField(
        label=gettext_lazy("Automatic signals"),
        choices=[
            ("", gettext_lazy("All")),
            ("ACTION_REQUIRED", gettext_lazy("Needing attention or overdue")),
            ("OVERDUE", gettext_lazy("Late")),
            ("ATTENTION", gettext_lazy("Warning")),
            ("ON_TRACK", gettext_lazy("On track")),
        ],
        required=False,
    )
    start = forms.DateField(
        label=gettext_lazy("From"), required=False, widget=forms.DateInput(attrs={"type": "date"})
    )
    end = forms.DateField(
        label=gettext_lazy("Until"), required=False, widget=forms.DateInput(attrs={"type": "date"})
    )
    unassigned = forms.BooleanField(label=gettext_lazy("Only projects without grouping"), required=False)

    def __init__(self, *args, actor, **kwargs):
        from core.list_filters import filter_values, query_params

        if args and args[0] is not None:
            args = (query_params(args[0]), *args[1:])
        super().__init__(*args, **kwargs)
        if self.is_bound:
            self.data = self.data.copy()
            for name, field in self.fields.items():
                if isinstance(field, (forms.MultipleChoiceField, forms.ModelMultipleChoiceField)):
                    self.data.setlist(name, filter_values(self.data, name))

        for field in self.fields.values():
            if isinstance(field, (forms.MultipleChoiceField, forms.ModelMultipleChoiceField)):
                if isinstance(field, forms.MultipleChoiceField):
                    field.choices = [(value, label) for value, label in field.choices if value != ""]
                field.widget.attrs.update(
                    {"class": "ui-select", "data-filter-multiple": "", "data-placeholder": gettext("All")}
                )
        from core.permissions import authorized_queryset

        from .ppm_services import CAPABILITIES

        self.fields["portfolio"].queryset = visible(actor, "portfolio")
        self.fields["program"].queryset = visible(actor, "program")
        self.fields["unit"].queryset = authorized_queryset(
            OrganizationUnit.objects.all(),
            actor,
            field="pk",
            roles=tuple(CAPABILITIES.values()),
        )
        self.fields["manager"].queryset = get_user_model().objects.filter(
            pk__in=visible(actor, "project").values("manager_id")
        )

    def clean(self):
        data = super().clean()
        if data.get("start") and data.get("end") and data["end"] < data["start"]:
            raise ValidationError(gettext("The end of the period shall be after or equal to the beginning."))
        return data
