from django import forms
from django.contrib.auth import get_user_model
from django.utils import timezone

from .forms import StyledFormMixin
from .models import (
    KeyResult,
    OKRCycle,
    OKRObjective,
    ProjectCost,
    ProjectRisk,
    Task,
    TaskAttachment,
    TaskDependency,
)
from .permissions import project_queryset_for_user, task_queryset_for_user
from .project_queries import checkin_results
from .project_services import RESOURCE_FIELDS, RESOURCE_MODELS, can_reference


class ProjectRecordForm(StyledFormMixin, forms.ModelForm):
    adjustment_reason = forms.CharField(
        label="Justificativa de ajuste em ciclo ativo",
        required=False,
        widget=forms.Textarea(attrs={"rows": 2}),
    )

    def __init__(self, *args, actor, project, **kwargs):
        self.actor, self.project = actor, project
        super().__init__(*args, **kwargs)
        if hasattr(self.instance, "project_id"):
            self.instance.project = project
        scopes = {
            "cycle": OKRCycle.objects.filter(project=project),
            "objective": OKRObjective.objects.filter(cycle__project=project),
            "key_result": KeyResult.objects.filter(objective__cycle__project=project),
            "owner": get_user_model().objects.filter(
                pk__in=project.memberships.values("user_id"), is_active=True
            ),
            "task": task_queryset_for_user(actor).filter(project=project),
            "delivery": task_queryset_for_user(actor).filter(project=project, structure_type="PACKAGE"),
            "attachment": TaskAttachment.objects.filter(
                task__in=task_queryset_for_user(actor).filter(project=project), removed_at__isnull=True
            ),
            "cost": project.costs.all(),
        }
        if "key_result" in self.fields and self._meta.model == RESOURCE_MODELS["check-ins"]:
            scopes["key_result"] = checkin_results(project, actor)
        from .models import OKRCheckIn

        scopes["corrects"] = OKRCheckIn.objects.filter(key_result__objective__cycle__project=project)
        for name, field in self.fields.items():
            if name in scopes:
                field.queryset = scopes[name]
            if name in {"indicator", "institutional_risk"}:
                field.queryset = field.queryset.filter(
                    pk__in=[obj.pk for obj in field.queryset if can_reference(actor, obj)]
                )
            if isinstance(field, forms.DateField):
                field.widget = forms.DateInput(
                    format="%Y-%m-%d", attrs={"type": "date", "class": "form-control"}
                )
            if isinstance(field.widget, forms.Textarea):
                field.widget.attrs["rows"] = 3
        if isinstance(self.instance, (ProjectRisk, ProjectCost)):
            self.fields.pop("adjustment_reason")
        if isinstance(self.instance, ProjectCost):
            self.fields["delivery"].label = "Entrega / pacote de trabalho"
            self.fields["estimated"].help_text = "Valor previsto para este item de custo."
            self.fields[
                "actual"
            ].help_text = "Valor realizado até o momento; informe zero se ainda não houve gasto."
        self._style_fields()
        if isinstance(self.instance, OKRCycle) and self.instance._state.adding and not self.is_bound:
            today = min(max(timezone.localdate(), project.planned_start), project.planned_end)
            month = (today.month - 1) // 3 * 3 + 1
            start = today.replace(month=month, day=1)
            end = (
                start.replace(year=start.year + 1, month=1) if month == 10 else start.replace(month=month + 3)
            ) - timezone.timedelta(days=1)
            self.initial.update(
                start_date=max(start, project.planned_start),
                end_date=min(end, project.planned_end),
                title=f"{today.year} · T{(month - 1) // 3 + 1}",
            )

    def _post_clean(self):
        # Relational model validation happens in the service after all form fields are valid.
        if self.errors:
            return
        super()._post_clean()


def record_form(kind, *, actor, project, data=None, instance=None):
    form_type = forms.modelform_factory(
        RESOURCE_MODELS[kind], form=ProjectRecordForm, fields=RESOURCE_FIELDS[kind]
    )
    return form_type(data=data, instance=instance, actor=actor, project=project)


class DependencyForm(StyledFormMixin, forms.Form):
    dependency_type = forms.ChoiceField(
        label="Tipo", choices=TaskDependency.Type.choices, initial=TaskDependency.Type.FS
    )
    predecessor = forms.ModelChoiceField(label="Predecessora", queryset=Task.objects.none())
    successor = forms.ModelChoiceField(label="Sucessora", queryset=Task.objects.none())
    lag = forms.IntegerField(label="Intervalo em dias úteis", min_value=0, initial=0)
    justification = forms.CharField(label="Justificativa de alteração / remoção", required=False)
    remove = forms.BooleanField(label="Remover dependência", required=False)

    def __init__(self, *args, actor, project, **kwargs):
        super().__init__(*args, **kwargs)
        available = (
            task_queryset_for_user(actor)
            .filter(project__in=project_queryset_for_user(actor, detail=True), children__isnull=True)
            .exclude(structure_type="PACKAGE")
        )
        self.fields["predecessor"].queryset = available
        self.fields["successor"].queryset = available.filter(project=project, source_managed=False)


class ScheduleForm(StyledFormMixin, forms.Form):
    task = forms.ModelChoiceField(label="Atividade", queryset=Task.objects.none())
    start = forms.DateField(label="Novo início", widget=forms.DateInput(attrs={"type": "date"}))
    end = forms.DateField(label="Novo término", widget=forms.DateInput(attrs={"type": "date"}))
    project_start = forms.DateField(
        label="Novo início do projeto (opcional)",
        required=False,
        widget=forms.DateInput(attrs={"type": "date"}),
    )
    project_end = forms.DateField(
        label="Novo término do projeto (opcional)",
        required=False,
        widget=forms.DateInput(attrs={"type": "date"}),
    )

    def __init__(self, *args, actor, project, **kwargs):
        super().__init__(*args, **kwargs)
        from .project_services import connected_projects

        projects = connected_projects(project)
        for linked in projects:
            if linked.pk == project.pk:
                continue
            from .project_services import require_manager

            require_manager(actor, linked)
            for suffix, label in [("start", "início"), ("end", "término")]:
                self.fields[f"connected_{linked.pk}_{suffix}"] = forms.DateField(
                    label=f"{linked.code}: novo {label} (opcional)",
                    required=False,
                    widget=forms.DateInput(attrs={"type": "date", "class": "form-control"}),
                )
        self.fields["task"].queryset = (
            task_queryset_for_user(actor)
            .filter(
                project__in=projects,
                status="TODO",
                source_managed=False,
                children__isnull=True,
            )
            .exclude(structure_type="PACKAGE")
        )


class BaselineForm(StyledFormMixin, forms.Form):
    title = forms.CharField(label="Título", max_length=160)
    justification = forms.CharField(label="Justificativa", widget=forms.Textarea(attrs={"rows": 3}))
