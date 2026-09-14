from __future__ import annotations

from django import forms
from django.contrib.auth import get_user_model
from django.utils.translation import gettext, gettext_lazy

from core.models import AccessRole, Capability, CapabilityCode, OrganizationUnit
from core.permissions import action_capability_candidates, globally_scoped, permitted_unit_ids, scope_queryset

from .catalog_forms import CatalogLinksField, configure_catalog_field
from .models import Project, ProjectMember, Task, TaskPoolPolicy
from .permissions import project_objective_queryset, project_queryset_for_user, task_queryset_for_user


class StyledFormMixin:
    def _style_fields(self):
        for field in self.fields.values():
            if isinstance(field.widget, forms.DateInput) and field.widget.input_type == "date":
                field.widget.format = "%Y-%m-%d"
            if isinstance(field.widget, forms.CheckboxInput):
                field.widget.attrs.setdefault("class", "ui-choice")
            elif isinstance(field.widget, (forms.Select, forms.SelectMultiple)):
                field.widget.attrs.setdefault("class", "ui-select")
            else:
                field.widget.attrs.setdefault("class", "ui-input")


class StyledModelForm(StyledFormMixin, forms.ModelForm):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._style_fields()


def portfolio_choice_label(item):
    owner = item.owner
    name = (owner.get_full_name() or owner.username) if owner else gettext("No owner")
    if owner and not owner.is_active:
        name += " · " + gettext("Inactive")
    return f"{item.name} — {name}"


class ProjectForm(StyledModelForm):
    version_links = CatalogLinksField()

    layout_sections = (
        {
            "title": gettext_lazy("General data and responsibilities"),
            "fields": (
                "code",
                "title",
                "description",
                "unit",
                "manager",
                "manager_role",
                "priority",
                "planned_start",
                "planned_end",
                "institutional_objective",
            ),
        },
        {
            "title": gettext_lazy("Approach and resources"),
            "fields": ("approach", "okr_enabled", "scrum_enabled"),
        },
        {
            "title": gettext_lazy("Products, services, versions and releases"),
            "fields": ("products", "services", "version_links"),
        },
    )
    field_presentation = {
        "code": {"size": "medium"},
        "title": {"size": "wide"},
        "priority": {"size": "compact"},
    }

    class Meta:
        model = Project
        fields = [
            "code",
            "title",
            "description",
            "unit",
            "approach",
            "scrum_enabled",
            "manager_role",
            "manager",
            "products",
            "services",
            "okr_enabled",
            "priority",
            "institutional_objective",
            "planned_start",
            "planned_end",
        ]
        labels = {
            "code": gettext_lazy("Code"),
            "title": gettext_lazy("Title"),
            "description": gettext_lazy("Description"),
            "unit": gettext_lazy("Lead Unit"),
            "manager": gettext_lazy("Lead owner"),
            "priority": gettext_lazy("Priority"),
            "institutional_objective": gettext_lazy("Primary organizational objective"),
            "planned_start": gettext_lazy("Planned Start"),
            "planned_end": gettext_lazy("Planned End"),
        }
        widgets = {
            "description": forms.Textarea(attrs={"rows": 5}),
            "planned_start": forms.DateInput(attrs={"type": "date"}),
            "planned_end": forms.DateInput(attrs={"type": "date"}),
        }
        help_texts = {
            "manager_role": gettext_lazy(
                "Traditional: project manager. Agile: Scrum Master or technical leader, as the responsibility. Scrum Master acts in the effectiveness of Scrum; technical leader guides technical work."
            ),
            "approach": gettext_lazy(
                "Agile allows optionally enabling Product Backlog and Sprints. Disable preserves the logs for query."
            ),
        }

    def __init__(self, *args, actor=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["unit"].queryset = OrganizationUnit.objects.filter(active=True)
        action = "update" if self.instance and not self.instance._state.adding else "create"
        if actor:
            action_capabilities = action_capability_candidates(
                CapabilityCode.PROJECTS_MANAGE,
                action,
            )
            if not globally_scoped(actor, action_capabilities):
                self.fields["unit"].queryset = self.fields["unit"].queryset.filter(
                    pk__in=permitted_unit_ids(actor, action_capabilities)
                )
        self.fields["manager"].queryset = (
            get_user_model().objects.filter(is_active=True).order_by("first_name", "last_name", "username")
        )
        for name in ("products", "services"):
            self.fields[name].queryset = (
                scope_queryset(self.fields[name].queryset, actor).select_related("owner")
                if actor
                else self.fields[name].queryset.none()
            )
            self.fields[name].label_from_instance = portfolio_choice_label
            self.fields[name].help_text = gettext(
                "Select the items developed or evolved by this project. Their owners come from the portfolio."
            )
        self.actor = actor
        configure_catalog_field(self, actor)
        self.fields["okr_enabled"].help_text = gettext(
            "Disabling preserves existing records for consultation."
        )
        self.fields["institutional_objective"].queryset = project_objective_queryset(
            actor, current_id=getattr(self.instance, "institutional_objective_id", None)
        )
        self.fields["institutional_objective"].required = False
        if self.instance and not self.instance._state.adding:
            self.fields["code"].disabled = True
            self.fields["unit"].disabled = True

    def clean(self):
        values = super().clean()
        if values.get("version_links") is None:
            values.pop("version_links", None)
        elif not self.instance._state.adding:
            from .catalog_links import configuration_links

            editable = {
                v["id"] for item in self.fields["version_links"].widget.items for v in item["versions"]
            }
            values["version_links"].extend(
                row
                for row in configuration_links(self.instance, self.actor)
                if row["version"] not in editable
            )
        return values


class ProjectMemberForm(StyledModelForm):
    class Meta:
        model = ProjectMember
        fields = ["user", "unit"]
        labels = {"user": gettext_lazy("Contributor"), "unit": gettext_lazy("Unit represented")}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["user"].queryset = (
            get_user_model().objects.filter(is_active=True).order_by("first_name", "last_name", "username")
        )
        self.fields["unit"].queryset = OrganizationUnit.objects.filter(active=True)


class TaskForm(StyledModelForm):
    layout_sections = (
        {"title": gettext_lazy("Task"), "fields": ("title", "description")},
        {
            "title": gettext_lazy("Structure"),
            "fields": ("project", "unit", "kind", "structure_type", "parent", "position"),
        },
        {
            "title": gettext_lazy("Assignment and schedule"),
            "fields": (
                "assignee",
                "required_role",
                "required_capability",
                "priority",
                "start_date",
                "due_date",
            ),
        },
        {"title": gettext_lazy("Acceptance"), "fields": ("acceptance_criteria",)},
    )
    field_presentation = {
        "title": {"size": "full"},
        "priority": {"size": "compact"},
        "position": {"size": "compact"},
    }

    class Meta:
        model = Task
        fields = [
            "project",
            "unit",
            "title",
            "description",
            "priority",
            "kind",
            "structure_type",
            "parent",
            "position",
            "acceptance_criteria",
            "start_date",
            "due_date",
            "assignee",
            "required_role",
            "required_capability",
        ]
        labels = {
            "project": gettext_lazy("Project (optional)"),
            "unit": gettext_lazy("Executor unit"),
            "title": gettext_lazy("Title"),
            "description": gettext_lazy("Description"),
            "priority": gettext_lazy("Priority"),
            "kind": gettext_lazy("Type of liability"),
            "start_date": gettext_lazy("Start date"),
            "due_date": gettext_lazy("Time limit"),
            "assignee": gettext_lazy("Owner"),
            "required_role": gettext_lazy("Required role"),
            "required_capability": gettext_lazy("Permission requested"),
        }
        help_texts = {
            "structure_type": (
                gettext_lazy(
                    "Delivery is at the bottom of the project and contains work packages, tasks and milestones. Packages do not contain other packages. Tasks correspond to schedule executable activities and milestones indicate events of zero duration on the schedule."
                )
            ),
            "parent": gettext_lazy(
                "Select the delivery, work package or task to which this item belongs. For simple steps of a task, prefer the checklist; subtasks remain available."
            ),
            "acceptance_criteria": gettext_lazy(
                "Verifiable conditions for accepting delivery or completing the task."
            ),
        }
        widgets = {
            "description": forms.Textarea(attrs={"rows": 5}),
            "start_date": forms.DateInput(attrs={"type": "date"}),
            "due_date": forms.DateInput(attrs={"type": "date"}),
        }

    def __init__(self, *args, actor=None, project=None, **kwargs):
        self.actor = actor
        super().__init__(*args, **kwargs)
        projects = project_queryset_for_user(actor, detail=True) if actor else Project.objects.none()
        self.fields["project"].queryset = projects.exclude(status__in=["COMPLETED", "CANCELLED"]).order_by(
            "code"
        )
        current_project = project
        if project is None and self.is_bound:
            from uuid import UUID

            try:
                current_project = projects.filter(pk=UUID(self.data.get("project", ""))).first()
            except (ValueError, TypeError, AttributeError):
                current_project = None
        elif project is None and self.instance.project_id:
            current_project = self.instance.project
        self.fields["parent"].queryset = (
            task_queryset_for_user(actor)
            .filter(project=current_project, source_managed=False)
            .exclude(pk=self.instance.pk)
            .exclude(structure_type="MILESTONE")
            if current_project
            else Task.objects.none()
        )
        structure_type = (
            self.data.get("structure_type", "ACTIVITY") if self.is_bound else self.instance.structure_type
        )
        if structure_type == "PACKAGE":
            self.fields["parent"].queryset = self.fields["parent"].queryset.filter(
                structure_type="PACKAGE", parent__isnull=True
            )
        elif structure_type == "MILESTONE":
            self.fields["parent"].queryset = self.fields["parent"].queryset.filter(structure_type="PACKAGE")
        if current_project and self.instance._state.adding and structure_type != "PACKAGE":
            from .hierarchy import default_delivery

            try:
                self.fields["parent"].initial = default_delivery(current_project, actor)
            except forms.ValidationError:
                pass  # Multiple deliveries require an explicit selection when submitting.
        self.fields["unit"].queryset = OrganizationUnit.objects.filter(active=True)
        if actor:
            action = "update" if self.instance and not self.instance._state.adding else "create"
            action_capabilities = action_capability_candidates(CapabilityCode.TASKS_MANAGE, action)
            if not globally_scoped(actor, action_capabilities):
                self.fields["unit"].queryset = self.fields["unit"].queryset.filter(
                    pk__in=permitted_unit_ids(actor, action_capabilities)
                )
        self.fields["assignee"].queryset = (
            get_user_model().objects.filter(is_active=True).order_by("first_name", "last_name", "username")
        )
        self.fields["required_role"].queryset = AccessRole.objects.filter(active=True)
        self.fields["required_capability"].queryset = Capability.objects.all()
        if project:
            self.fields["project"].initial = project
            self.fields["project"].disabled = True
            self.fields["unit"].initial = project.unit
        if actor and not self.is_bound and not project and self.instance._state.adding:
            self.fields["assignee"].initial = actor

    def clean(self):
        cleaned = super().clean()
        project = cleaned.get("project")
        if project and cleaned.get("unit") is None:
            cleaned["unit"] = project.unit
        if project and cleaned.get("structure_type") != "PACKAGE" and not cleaned.get("parent"):
            if self.instance._state.adding:
                from .hierarchy import default_delivery

                cleaned["parent"] = default_delivery(project, self.actor)
            else:
                self.add_error("parent", gettext("Select a project grouper."))
        assignee = cleaned.get("assignee")
        role = cleaned.get("required_role")
        capability = cleaned.get("required_capability")
        if role and capability:
            raise forms.ValidationError(gettext("Select a role or permission, never both."))
        if not assignee and not (role or capability):
            raise forms.ValidationError(gettext("Inform a responsible person or a required function."))
        return cleaned


class TaskAssignmentForm(StyledFormMixin, forms.Form):
    assignee = forms.ModelChoiceField(
        label=gettext_lazy("Owner"),
        queryset=get_user_model().objects.none(),
        required=True,
        empty_label=gettext_lazy("Select the person responsible"),
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["assignee"].queryset = (
            get_user_model().objects.filter(is_active=True).order_by("first_name", "last_name", "username")
        )
        self._style_fields()


class ReasonForm(StyledFormMixin, forms.Form):
    justification = forms.CharField(
        label=gettext_lazy("Reason"),
        min_length=3,
        widget=forms.Textarea(attrs={"rows": 3}),
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._style_fields()


class ChecklistItemForm(StyledFormMixin, forms.Form):
    title = forms.CharField(label=gettext_lazy("New Item"), max_length=240)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._style_fields()


class CommentForm(StyledFormMixin, forms.Form):
    body = forms.CharField(
        label=gettext_lazy("Comment"),
        widget=forms.Textarea(
            attrs={"rows": 4, "placeholder": gettext_lazy("Use @username to mention someone.")}
        ),
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._style_fields()


class AttachmentForm(StyledFormMixin, forms.Form):
    file = forms.FileField(label=gettext_lazy("File"))

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._style_fields()


class TaskPoolPolicyForm(StyledModelForm):
    class Meta:
        model = TaskPoolPolicy
        fields = ["unit", "required_role", "required_capability", "self_claim_enabled"]
        labels = {
            "unit": gettext_lazy("Unit"),
            "required_role": gettext_lazy("Exact role"),
            "required_capability": gettext_lazy("Permission"),
            "self_claim_enabled": gettext_lazy("Allow to take on tasks"),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["unit"].queryset = OrganizationUnit.objects.filter(active=True)
        self.fields["required_role"].queryset = AccessRole.objects.filter(active=True)
        if self.instance and self.instance.pk:
            for field in ("unit", "required_role", "required_capability"):
                self.fields[field].disabled = True

    def clean(self):
        cleaned = super().clean()
        if bool(cleaned.get("required_role")) == bool(cleaned.get("required_capability")):
            raise forms.ValidationError(gettext("Select exactly a role or permission."))
        return cleaned
