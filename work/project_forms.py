from django import forms
from django.contrib.auth import get_user_model
from django.db.models import Q
from django.urls import reverse
from django.utils.html import format_html
from django.utils.translation import gettext, gettext_lazy

from core.permissions import authorized_queryset

from .forms import StyledFormMixin
from .models import (
    ProjectCost,
    Task,
    TaskDependency,
)
from .permissions import is_project_manager, project_queryset_for_user, task_queryset_for_user
from .project_services import (
    BASELINE_FIELDS,
    RESOURCE_FIELDS,
    RESOURCE_MODELS,
    project_is_baselined,
)
from .source_adapters import ProcessTokenAdapter


class ProjectRecordForm(StyledFormMixin, forms.ModelForm):
    def __init__(self, *args, actor, project, **kwargs):
        self.actor, self.project = actor, project
        super().__init__(*args, **kwargs)
        if hasattr(self.instance, "project_id"):
            self.instance.project = project
        scopes = {
            "risk_owner": get_user_model().objects.filter(
                pk__in=project.memberships.values("user_id"), is_active=True
            ),
            "delivery": task_queryset_for_user(actor).filter(project=project, structure_type="PACKAGE"),
            "cost": project.costs.filter(
                Q(delivery__isnull=True) | Q(delivery__in=task_queryset_for_user(actor))
            ),
        }
        for name, field in self.fields.items():
            if name in scopes:
                field.queryset = scopes[name]
            if name == "institutional_risk":
                field.queryset = authorized_queryset(field.queryset, actor)
            if isinstance(field, forms.DateField):
                field.widget = forms.DateInput(format="%Y-%m-%d", attrs={"type": "date", "class": "ui-input"})
            if isinstance(field.widget, forms.Textarea):
                field.widget.attrs["rows"] = 3
        if isinstance(self.instance, ProjectCost):
            self.fields["delivery"].label = gettext("Delivery or work package")
            self.fields["estimated"].help_text = gettext("Estimated value for this cost item.")
            self.fields["actual"].help_text = gettext(
                "Value so far; report zero if there has been no expense."
            )
        locked = BASELINE_FIELDS.get(type(self.instance), ())
        if locked and not self.instance._state.adding and project_is_baselined(project):
            # Say so before saving; the other fields (lessons learned, actual cost) stay editable.
            hint = format_html(
                '{} <a href="{}">{}</a>',
                gettext("The project is active: request a change to alter its baseline."),
                reverse("management:project-resource-create", args=[project.pk, "changes"]),
                gettext("Request a change"),
            )
            for name in locked:
                self.fields[name].disabled = True
                self.fields[name].help_text = hint
        self._style_fields()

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
        label=gettext_lazy("Type"), choices=TaskDependency.Type.choices, initial=TaskDependency.Type.FS
    )
    predecessor = forms.ModelChoiceField(label=gettext_lazy("Predecessor"), queryset=Task.objects.none())
    successor = forms.ModelChoiceField(label=gettext_lazy("Successor"), queryset=Task.objects.none())
    lag = forms.IntegerField(
        label=gettext_lazy("Lead / lag (working days)"),
        min_value=-3650,
        max_value=3650,
        initial=0,
        help_text=gettext_lazy(
            "Whole working days in the successor project calendar. Negative values are lead time; positive values are lag. Execution restrictions still require recorded actual events."
        ),
    )
    justification = forms.CharField(label=gettext_lazy("Justification of change/removal"), required=False)
    remove = forms.BooleanField(label=gettext_lazy("Remove dependency"), required=False)

    def __init__(self, *args, actor, project, **kwargs):
        super().__init__(*args, **kwargs)
        available = (
            task_queryset_for_user(actor)
            .filter(project__in=project_queryset_for_user(actor, detail=True), children__isnull=True)
            .exclude(structure_type="PACKAGE")
        )
        self.fields["predecessor"].queryset = available
        # A process step may wait for a project task too (validate_dependency decides which).
        self.fields["successor"].queryset = available.filter(project=project).filter(PLANNED_HERE)


# Tasks the project plans: its own, and process steps (their source leaves their dates and start to the project).
PLANNED_HERE = Q(source_managed=False) | Q(source_type=ProcessTokenAdapter.source_type)


class ScheduleForm(StyledFormMixin, forms.Form):
    task = forms.ModelChoiceField(label=gettext_lazy("Task"), queryset=Task.objects.none())
    start = forms.DateField(label=gettext_lazy("New start"), widget=forms.DateInput(attrs={"type": "date"}))
    end = forms.DateField(label=gettext_lazy("New end"), widget=forms.DateInput(attrs={"type": "date"}))
    project_start = forms.DateField(
        label=gettext_lazy("New start of project (optional)"),
        required=False,
        widget=forms.DateInput(attrs={"type": "date"}),
    )
    project_end = forms.DateField(
        label=gettext_lazy("New planned end (optional)"),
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
            for suffix, label in [("start", gettext("start")), ("end", gettext("end"))]:
                self.fields[f"connected_{linked.pk}_{suffix}"] = forms.DateField(
                    label=gettext("{code}: new {label} (optional)").format(code=linked.code, label=label),
                    required=False,
                    widget=forms.DateInput(attrs={"type": "date", "class": "ui-input"}),
                )
        self.fields["task"].queryset = (
            task_queryset_for_user(actor)
            .filter(
                project__in=projects,
                status="TODO",
                children__isnull=True,
            )
            .filter(
                # the project plans a process step's dates too: its manager does
                Q(source_managed=False)
                | Q(
                    source_type=ProcessTokenAdapter.source_type,
                    project__in=[item for item in projects if is_project_manager(actor, item)],
                )
            )
            .exclude(structure_type="PACKAGE")
        )


class BaselineForm(StyledFormMixin, forms.Form):
    title = forms.CharField(label=gettext_lazy("Title"), max_length=160)
    justification = forms.CharField(label=gettext_lazy("Reason"), widget=forms.Textarea(attrs={"rows": 3}))


class MSProjectImportForm(StyledFormMixin, forms.Form):
    file = forms.FileField(
        label=gettext_lazy("Microsoft Project XML file"),
        help_text=gettext_lazy(
            "Save the schedule in MS Project as XML (up to 5 MB). Structure, dates, durations, deadlines "
            "and dependencies are appended to this project; progress is not imported."
        ),
        widget=forms.ClearableFileInput(attrs={"accept": ".xml,application/xml,text/xml"}),
    )

    def clean_file(self):
        from .msproject import MAX_IMPORT_BYTES

        upload = self.cleaned_data["file"]
        if upload.size > MAX_IMPORT_BYTES:
            raise forms.ValidationError(gettext("The XML file exceeds the 5 MB limit."))
        return upload
