from django import forms
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError

from core.models import OrganizationUnit
from core.permissions import active_unit_scope_id

from .models import ExecutiveReport, ManagementPortfolio, Program, ProjectStatus
from .ppm_services import group_creation_units, kind_of, visible


class GroupForm(forms.ModelForm):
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
            "status",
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
            self.fields["code"].help_text = "Deixe em branco para gerar automaticamente."
            if actor is not None:
                self.initial.setdefault("manager", actor.pk)
                self.initial.setdefault("unit", active_unit_scope_id(actor) or None)
            if context is not None:
                self.initial.update(
                    unit=context.unit_id, planned_start=context.planned_start, planned_end=context.planned_end
                )
                self.fields["link_context"] = forms.BooleanField(
                    label=f"Vincular a {context} ao salvar", required=False, initial=True
                )

        if actor is not None and self.instance._state.adding:
            units, global_access = group_creation_units(actor, kind_of(self.instance))
            self.fields["unit"].queryset = units
            self.fields["unit"].required = not global_access
            candidates = list(units[:2])
            if not global_access and len(candidates) == 1:
                self.initial["unit"] = candidates[0].pk

        self.fields["manager"].queryset = get_user_model().objects.filter(is_active=True)
        if not self.instance._state.adding:
            self.fields["code"].disabled = True
            self.fields["unit"].disabled = True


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
    q = forms.CharField(label="Pesquisar código ou nome", required=False)
    portfolio = forms.ModelChoiceField(
        label="Portfólio", queryset=ManagementPortfolio.objects.none(), required=False
    )
    program = forms.ModelChoiceField(label="Programa", queryset=Program.objects.none(), required=False)
    unit = forms.ModelChoiceField(label="Unidade", queryset=OrganizationUnit.objects.all(), required=False)
    manager = forms.ModelChoiceField(
        label="Responsável", queryset=get_user_model().objects.none(), required=False
    )
    status = forms.ChoiceField(
        label="Situação", choices=[("", "Todas"), *ProjectStatus.choices], required=False
    )
    health = forms.ChoiceField(
        label="Avaliação do gestor",
        choices=[("", "Todas"), *ExecutiveReport._meta.get_field("health").choices, ("NONE", "Sem informe")],
        required=False,
    )
    automatic_health = forms.ChoiceField(
        label="Sinais automáticos",
        choices=[("", "Todos"), ("OVERDUE", "Atrasado"), ("ATTENTION", "Atenção"), ("ON_TRACK", "Em dia")],
        required=False,
    )
    start = forms.DateField(label="De", required=False, widget=forms.DateInput(attrs={"type": "date"}))
    end = forms.DateField(label="Até", required=False, widget=forms.DateInput(attrs={"type": "date"}))
    unassigned = forms.BooleanField(label="Somente projetos sem agrupamento", required=False)

    def __init__(self, *args, actor, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["portfolio"].queryset = visible(actor, "portfolio")
        self.fields["program"].queryset = visible(actor, "program")
        self.fields["manager"].queryset = get_user_model().objects.filter(
            pk__in=visible(actor, "project").values("manager_id")
        )

    def clean(self):
        data = super().clean()
        if data.get("start") and data.get("end") and data["end"] < data["start"]:
            raise ValidationError("O fim do período deve ser posterior ou igual ao início.")
        return data
