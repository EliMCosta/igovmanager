from __future__ import annotations

import json
from decimal import Decimal

from django import forms
from django.contrib.auth import get_user_model
from django.urls import reverse
from django.utils.translation import get_language, gettext, gettext_lazy

from core.forms import label_blank_choice, picker_label
from core.models import AccessRole, Capability, CapabilityCode, OrganizationUnit
from core.permissions import (
    action_capability_candidates,
    authorized_queryset,
    globally_scoped,
    permitted_unit_ids,
)
from work.project_models import (
    ProjectTemplate,
    ProjectTemplateCost,
    ProjectTemplateItem,
    ProjectTemplateRisk,
    ProjectTemplateStakeholder,
    TaskFieldDefinition,
    TaskFieldType,
    TaskTemplate,
)

from .catalog_forms import CatalogLinksField, configure_catalog_field
from .models import WIP_STATUSES, Project, ProjectMember, ProjectStatus, Task, TaskPoolPolicy, TaskStatus
from .permissions import (
    can_configure_pools,
    project_objective_queryset,
    project_queryset_for_user,
    task_assignee_queryset,
    task_queryset_for_user,
)


def selected_pk(queryset, value):
    """The pk of a chosen object, pk or raw submitted value when it belongs to `queryset`."""
    value = getattr(value, "pk", value)
    if not value:
        return None
    try:
        return queryset.filter(pk=value).values_list("pk", flat=True).first()
    except (ValueError, TypeError, forms.ValidationError):
        return None


def assignee_candidates(*, unit, required_role, required_capability, project=None, assignee_id=None):
    """People `create_task` would accept for these choices; a blank unit falls back to the project's."""
    return task_assignee_queryset(
        Task(
            project=project,
            unit_id=selected_pk(OrganizationUnit.objects.filter(active=True), unit)
            or getattr(project, "unit_id", None),
            required_role_id=selected_pk(AccessRole.objects.filter(active=True), required_role),
            required_capability_id=selected_pk(Capability.objects.all(), required_capability),
            assignee_id=assignee_id,
        )
    )


class StyledFormMixin:
    def _style_fields(self, *, aria_label=False):
        for field in self.fields.values():
            label_blank_choice(field)
            # Model dates default to a text box; use the native picker (month pickers stay as they are).
            if isinstance(field.widget, forms.DateInput) and field.widget.input_type in {"text", "date"}:
                field.widget.input_type = "date"
                field.widget.format = "%Y-%m-%d"
                field.widget.attrs.setdefault("lang", get_language())
            if isinstance(field.widget, forms.CheckboxInput):
                field.widget.attrs.setdefault("class", "ui-choice")
            elif isinstance(field.widget, (forms.Select, forms.SelectMultiple)):
                field.widget.attrs.setdefault("class", "ui-select")
            else:
                field.widget.attrs.setdefault("class", "ui-input")
            # Forms rendered as a bare widget with no visible <label> (task comment,
            # checklist and file inputs) opt in to an accessible name.
            if aria_label and field.label:
                field.widget.attrs.setdefault("aria-label", str(field.label))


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
    # Starting the project requires one (project_configuration); ask with the general data.
    version_links = CatalogLinksField(
        help_text=gettext_lazy(
            "Select at least one product or service before starting or resuming the project."
        )
    )

    class Media:
        js = ("js/project-approach-settings.js",)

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
                "version_links",
            ),
        },
        {
            "title": gettext_lazy("Approach and resources"),
            "fields": (
                "approach",
                "gantt_enabled",
                "kanban_enabled",
                *(f"wip_{status}" for status in WIP_STATUSES),
                "scrum_enabled",
                "default_scheduling_mode",
            ),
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
            "gantt_enabled",
            "kanban_enabled",
            "default_scheduling_mode",
            "scrum_enabled",
            "manager_role",
            "manager",
            "products",
            "services",
            "priority",
            "institutional_objective",
            "planned_start",
            "planned_end",
        ]
        labels = {
            "code": gettext_lazy("Code"),
            "title": gettext_lazy("Title"),
            "description": gettext_lazy("Description"),
            "unit": gettext_lazy("Lead unit"),
            "manager": gettext_lazy("Lead owner"),
            "priority": gettext_lazy("Priority"),
            "institutional_objective": gettext_lazy("Primary organizational objective"),
            "planned_start": gettext_lazy("Planned start"),
            "planned_end": gettext_lazy("Planned end"),
        }
        widgets = {
            "description": forms.Textarea(attrs={"rows": 5}),
            "planned_start": forms.DateInput(attrs={"type": "date"}),
            "planned_end": forms.DateInput(attrs={"type": "date"}),
        }
        help_texts = {
            "planned_start": gettext_lazy("Scheduling anchor for automatic tasks."),
            "planned_end": gettext_lazy(
                "Approved target finish. A later forecast shows a warning without changing this target."
            ),
            "default_scheduling_mode": gettext_lazy(
                "Applies only to newly created tasks. Existing task modes and dates remain unchanged."
            ),
            "manager_role": gettext_lazy(
                "Traditional: project manager. Agile: Scrum Master or technical leader, as the responsibility. Scrum Master acts in the effectiveness of Scrum; technical leader guides technical work."
            ),
            "approach": gettext_lazy(
                "Changing approach resets enabled views and scheduling for future tasks: Traditional uses Gantt and automatic scheduling; Agile uses Kanban and manual scheduling. Existing tasks and workflow rules are preserved. Backlog and sprints are optional in Agile."
            ),
        }

    def __init__(self, *args, actor=None, template=None, **kwargs):
        super().__init__(*args, **kwargs)
        if template is not None and self.instance._state.adding:
            # Reviewable before saving; the template's plan is added on creation.
            self.initial.update(template.project_defaults())
        labels = dict(TaskStatus.choices)
        for status in WIP_STATUSES:
            self.fields[f"wip_{status}"] = forms.IntegerField(
                label=gettext("WIP limit: %(column)s") % {"column": labels[status]},
                min_value=1,
                max_value=999,
                required=False,
                initial=(self.instance.kanban_wip_limits or {}).get(status),
                widget=forms.NumberInput(attrs={"class": "ui-input"}),
                help_text=gettext("Optional. The Kanban column is highlighted when it holds more cards."),
            )
        self.fields["unit"].queryset = OrganizationUnit.objects.filter(active=True)
        if not self.instance._state.adding and self.instance.status in {
            ProjectStatus.ACTIVE,
            ProjectStatus.PAUSED,
        }:
            # The baseline moves only through an approved change request (Changes tab).
            for name in ("planned_start", "planned_end"):
                if name in self.fields:
                    self.fields[name].disabled = True
                    self.fields[name].help_text = gettext(
                        "Active project: request a change to move this date."
                    )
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
        from core.unit_scope import suggest_analysis_unit

        if actor:
            suggest_analysis_unit(self, actor)
        from .permissions import eligible_users

        editing = not self.instance._state.adding
        self.fields["manager"].queryset = eligible_users(
            {self.instance.unit_id} if editing else self.fields["unit"].queryset.values("pk"),
            capability=CapabilityCode.PROJECTS_MANAGE,
            action="update",
            include=[self.instance.manager_id],
        )
        self.fields["manager"].label_from_instance = picker_label
        self.fields["manager"].widget.attrs["data-searchable"] = "true"
        if (
            not editing
            and actor
            and not self.initial.get("manager")
            and self.fields["manager"].queryset.filter(pk=actor.pk).exists()
        ):
            # Whoever registers the project usually leads it; model_to_dict left manager=None.
            self.initial["manager"] = actor.pk
        for name in ("products", "services"):
            self.fields[name].queryset = (
                authorized_queryset(self.fields[name].queryset, actor).select_related("owner")
                if actor
                else self.fields[name].queryset.none()
            )
            self.fields[name].label_from_instance = portfolio_choice_label
            self.fields[name].help_text = gettext(
                "Select the items developed or evolved by this project. Their owners come from the portfolio."
            )
        from governance.services.portfolio import hide_retired_choices

        hide_retired_choices(self, ("products", "services"))
        self.fields["default_scheduling_mode"].required = False
        if self.instance._state.adding:
            # View customization belongs in Settings after the project exists.
            self.fields.pop("gantt_enabled")
            self.fields.pop("kanban_enabled")
            for status in WIP_STATUSES:
                self.fields.pop(f"wip_{status}")
        self.actor = actor
        configure_catalog_field(self, actor)
        self.catalog_item_fields = {name: self.fields.pop(name) for name in ("products", "services")}
        self.fields["institutional_objective"].queryset = project_objective_queryset(
            actor, current_id=getattr(self.instance, "institutional_objective_id", None)
        )
        self.fields["institutional_objective"].required = False
        if self.instance and not self.instance._state.adding:
            self.fields["code"].disabled = True
            self.fields["unit"].disabled = True

    def clean(self):
        values = super().clean()
        if f"wip_{WIP_STATUSES[0]}" in self.fields:
            limits = {status: values.pop(f"wip_{status}", None) for status in WIP_STATUSES}
            values["kanban_wip_limits"] = {status: limit for status, limit in limits.items() if limit}
        if values.get("approach"):
            from .project_configuration import approach_defaults

            defaults = approach_defaults(values["approach"])
            if self.instance._state.adding:
                for name in ("gantt_enabled", "kanban_enabled"):
                    setattr(self.instance, name, defaults[name])
                if not values.get("default_scheduling_mode"):
                    values["default_scheduling_mode"] = defaults["default_scheduling_mode"]
            elif values["approach"] != self.instance.approach:
                values.update(defaults)
        if not values.get("default_scheduling_mode"):
            values["default_scheduling_mode"] = self.instance.default_scheduling_mode
        editable = {v["id"] for item in self.fields["version_links"].widget.items for v in item["versions"]}
        if values.get("version_links") is not None:
            selected_versions = {row["version"] for row in values["version_links"]}
            for kind, field in self.catalog_item_fields.items():
                selected_items = set(
                    forms.SelectMultiple().value_from_datadict(self.data, {}, "version_links_" + kind) or []
                )
                selected_items.update(
                    item["id"]
                    for item in self.fields["version_links"].widget.items
                    if item["kind"] == kind
                    and any(version["id"] in selected_versions for version in item["versions"])
                )
                # A contribution outside this editor remains attached to its parent item.
                if not self.instance._state.adding:
                    retained = self.instance.version_links.exclude(version_id__in=editable).values_list(
                        "version__" + kind[:-1] + "_id", flat=True
                    )
                    selected_items.update(
                        str(pk) for pk in field.queryset.filter(pk__in=retained).values_list("pk", flat=True)
                    )
                try:
                    values[kind] = field.clean(list(selected_items))
                except forms.ValidationError as exc:
                    self.add_error("version_links", exc)
        if values.get("version_links") is None:
            values.pop("version_links", None)
        elif not self.instance._state.adding:
            from .catalog_links import configuration_links

            values["version_links"].extend(
                row
                for row in configuration_links(self.instance, self.actor)
                if row["version"] not in editable
            )
        return values


class ProjectMemberForm(StyledModelForm):
    class Meta:
        model = ProjectMember
        fields = ["user", "unit", "allocation_percent"]
        labels = {"user": gettext_lazy("Contributor"), "unit": gettext_lazy("Unit represented")}

    def __init__(self, *args, **kwargs):
        from .permissions import eligible_users

        super().__init__(*args, **kwargs)
        # Members work project tasks (task execute, task_assignee_queryset) in the unit they
        # represent, which ProjectMember.clean() checks once the unit is chosen.
        self.fields["user"].queryset = eligible_users(
            capability=CapabilityCode.TASKS_MANAGE, action="execute"
        )
        self.fields["user"].label_from_instance = picker_label
        self.fields["user"].widget.attrs["data-searchable"] = "true"
        self.fields["unit"].queryset = OrganizationUnit.objects.filter(active=True)
        self.fields["allocation_percent"].required = False

    def clean_allocation_percent(self):
        return self.cleaned_data.get("allocation_percent") or 100


def add_custom_value_fields(form, definitions, stored, *, required=True, prefix="cf_"):
    """Add one form field per custom field definition (``<prefix><key>``); return their names.

    ``required`` False: presets of routines and flow steps, which the executor completes later."""
    names = []
    for definition in definitions:
        options = {"label": definition.label, "required": required and definition.required}
        value = (stored or {}).get(definition.key)
        if definition.field_type == TaskFieldType.NUMBER:
            field = forms.DecimalField(widget=forms.NumberInput(attrs={"class": "ui-input"}), **options)
        elif definition.field_type == TaskFieldType.DATE:
            field = forms.DateField(
                widget=forms.DateInput(attrs={"type": "date", "class": "ui-input"}), **options
            )
        elif definition.field_type == TaskFieldType.CHOICE:
            field = forms.ChoiceField(
                choices=[("", "—"), *((option, option) for option in definition.option_list)],
                widget=forms.Select(attrs={"class": "ui-select"}),
                **options,
            )
        else:
            field = forms.CharField(widget=forms.TextInput(attrs={"class": "ui-input"}), **options)
            if definition.field_type == TaskFieldType.LABELS:
                field.help_text = gettext("Separate labels with commas.")
                value = ", ".join(value or [])
        field.initial = value
        name = f"{prefix}{definition.key}"
        form.fields[name] = field
        names.append(name)
    return names


def add_preset_fields(form, template, stored):
    """Preset fields of a routine or flow step: the template's active fields, none required."""
    fields = template.task_fields.filter(active=True) if template else ()
    return add_custom_value_fields(form, fields, stored, required=False)


def pop_custom_values(cleaned, names, *, prefix="cf_"):
    """Move the cleaned ``<prefix><key>`` values into one custom_values dict."""
    return {name.removeprefix(prefix): cleaned.pop(name, None) for name in names}


class CustomValuesForm(StyledFormMixin, forms.Form):
    """The custom field values of one task, filled by whoever carries it out."""

    def __init__(self, *args, definitions=(), stored=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.custom_field_names = add_custom_value_fields(self, definitions, stored)

    def clean(self):
        cleaned = super().clean()
        return {"custom_values": pop_custom_values(cleaned, self.custom_field_names)}


class TaskDatesForm(StyledModelForm):
    """The dates a task's source leaves to its project (a process step not started yet)."""

    custom_field_names = ()

    class Meta:
        model = Task
        fields = ["start_date", "due_date"]
        labels = {"start_date": gettext_lazy("Scheduled start"), "due_date": gettext_lazy("Due date")}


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
                "priority",
                "start_date",
                "due_date",
                "scheduling_mode",
                "working_duration",
                "earliest_start",
                "deadline",
                "estimated_hours",
                "percent_complete",
            ),
        },
        {
            "title": gettext_lazy("Assignment requirements"),
            "fields": ("required_role", "required_capability"),
            "secondary": True,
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
            "scheduling_mode",
            "working_duration",
            "earliest_start",
            "deadline",
            "estimated_hours",
            "percent_complete",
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
            "kind": gettext_lazy("Task type"),
            "start_date": gettext_lazy("Scheduled start"),
            "due_date": gettext_lazy("Due date"),
            "assignee": gettext_lazy("Assignee"),
            "required_role": gettext_lazy("Required role"),
            "required_capability": gettext_lazy("Required permission"),
        }
        help_texts = {
            "scheduling_mode": gettext_lazy(
                "Automatic dates follow calendars and dependencies. Manual dates remain fixed."
            ),
            "working_duration": gettext_lazy("Whole working days; milestones have zero duration."),
            "start_date": gettext_lazy("Editing an automatic start sets an earliest-start constraint."),
            "due_date": gettext_lazy("Editing an automatic finish changes its working-day duration."),
            "earliest_start": gettext_lazy(
                "Leave empty to schedule as soon as possible. Editing automatic start dates sets this constraint."
            ),
            "deadline": gettext_lazy(
                "A target that warns about lateness without restricting scheduled dates."
            ),
            "structure_type": (
                gettext_lazy(
                    "Delivery is at the top of the project and contains work packages, tasks and milestones. Packages do not contain other packages. Tasks correspond to schedule executable activities and milestones indicate events of zero duration on the schedule."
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
            "earliest_start": forms.DateInput(attrs={"type": "date"}),
            "deadline": forms.DateInput(attrs={"type": "date"}),
        }

    def clean_percent_complete(self):
        value = self.cleaned_data.get("percent_complete")
        return self.instance.percent_complete if value is None else value

    def __init__(self, *args, actor=None, project=None, template=None, **kwargs):
        self.actor = actor
        super().__init__(*args, **kwargs)
        self.template = template or self.instance.template
        if template and not self.is_bound:
            # Shown for review: what is submitted, even blank, is what the task gets (create_task).
            self.initial.update(
                {name: value for name, value in template.task_defaults().items() if value not in (None, "")}
            )
        from core.module_access import current_availability

        projects_enabled = current_availability().enabled("projects")
        projects = (
            project_queryset_for_user(actor, participant=True)
            if actor and (projects_enabled or project is not None or self.instance.project_id)
            else Project.objects.none()
        )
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
        if current_project and self.instance._state.adding:
            self.fields["scheduling_mode"].initial = current_project.default_scheduling_mode
        self.fields["scheduling_mode"].required = False
        # Only started, open work reports progress (Task.save bounds it by status).
        self.fields["percent_complete"].required = False
        self.fields["percent_complete"].disabled = self.instance._state.adding or self.instance.status in {
            "TODO",
            "DONE",
            "CANCELLED",
        }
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
        if (
            current_project
            and not current_project.is_agile
            and self.instance._state.adding
            and structure_type != "PACKAGE"
        ):
            from .hierarchy import default_delivery

            try:
                self.fields["parent"].initial = default_delivery(current_project, actor)
            except forms.ValidationError:
                pass  # Multiple deliveries require an explicit selection when submitting.
        self.fields["unit"].queryset = OrganizationUnit.objects.filter(active=True)
        self.fields["unit"].widget.attrs["data-searchable"] = "true"
        self.fields["unit"].help_text = gettext(
            "Choose the execution unit before the person responsible. The list updates to show people eligible for this unit and the assignment requirements."
        )
        if actor:
            action = "update" if self.instance and not self.instance._state.adding else "create"
            action_capabilities = action_capability_candidates(CapabilityCode.TASKS_MANAGE, action)
            if not globally_scoped(actor, action_capabilities):
                self.fields["unit"].queryset = self.fields["unit"].queryset.filter(
                    pk__in=permitted_unit_ids(actor, action_capabilities)
                )
        self.fields["assignee"].label_from_instance = picker_label
        self.fields["assignee"].widget.attrs["data-searchable"] = "true"
        self.fields["required_role"].queryset = AccessRole.objects.filter(active=True)
        self.fields["required_capability"].queryset = Capability.objects.all()
        self.fields["required_capability"].widget.attrs["data-permission-select"] = "true"
        self.fields["required_capability"].widget.attrs["data-searchable"] = "true"
        if project:
            self.fields["project"].initial = project
            self.fields["project"].disabled = True
            # Created inside the project: the page already says which one.
            self.fields["project"].widget = forms.HiddenInput()
            self.fields["unit"].initial = project.unit
        if actor and not self.is_bound and not project and self.instance._state.adding:
            self.fields["assignee"].initial = actor
        # Only people the service accepts for the unit and requirements being saved.
        self.fields["assignee"].queryset = assignee_candidates(
            unit=self["unit"].value(),
            required_role=self["required_role"].value(),
            required_capability=self["required_capability"].value(),
            project=current_project,
            assignee_id=self.instance.assignee_id,
        )
        self.fields["assignee"].error_messages["invalid_choice"] = gettext(
            "The person responsible cannot access tasks in this unit."
        )
        if current_project:
            self.fields["assignee"].help_text = gettext(
                "Lists the project team members who can work tasks in the execution unit."
            )
        else:
            self.fields["assignee"].help_text = gettext(
                "Cannot find someone? Check the execution unit and assignment requirements."
            )
        self.fields["assignee"].widget.attrs["data-dependent-selection"] = "true"
        if not projects_enabled and project is None and not self.instance.project_id:
            self.fields.pop("project", None)
        if self.instance._state.adding:
            # Refresh the picker when the unit or the requirements change (task edits lock the assignee).
            refresh = {
                "hx-get": reverse("management:task-assignee-options"),
                "hx-trigger": "change",
                "hx-target": f"#{self['assignee'].auto_id}",
                "hx-include": ", ".join(
                    f"#{self[name].auto_id}"
                    for name in ("project", "unit", "required_role", "required_capability", "assignee")
                    if name in self.fields
                ),
            }
            if project:
                refresh["hx-vals"] = json.dumps({"project": str(project.pk)})
            for name in ("project", "unit", "required_role", "required_capability"):
                if name in self.fields:
                    self.fields[name].widget.attrs.update(refresh)
        if current_project and current_project.is_agile:
            self.layout_sections = (
                {
                    "title": gettext_lazy("Task"),
                    "fields": ("title", "description", "priority", "project", "unit", "assignee"),
                },
                {
                    "title": gettext_lazy("Hierarchy"),
                    "fields": ("kind", "structure_type", "parent", "position"),
                    "secondary": True,
                    "open": bool(
                        self["parent"].value()
                        or self["structure_type"].value() != "ACTIVITY"
                        or self["kind"].value() != "EXECUTE"
                        or self["position"].value()
                    ),
                },
                {
                    "title": gettext_lazy("Scheduling"),
                    "fields": (
                        "start_date",
                        "due_date",
                        "scheduling_mode",
                        "working_duration",
                        "earliest_start",
                        "deadline",
                        "estimated_hours",
                        "percent_complete",
                    ),
                    "secondary": True,
                    "open": any(
                        self[name].value()
                        for name in (
                            "start_date",
                            "due_date",
                            "working_duration",
                            "earliest_start",
                            "deadline",
                            "estimated_hours",
                        )
                    )
                    or self["scheduling_mode"].value() == "AUTO",
                },
                {
                    "title": gettext_lazy("Assignment requirements"),
                    "fields": ("required_role", "required_capability"),
                    "secondary": True,
                },
                {"title": gettext_lazy("Acceptance"), "fields": ("acceptance_criteria",), "secondary": True},
            )
            for name in ("kind", "structure_type", "position"):
                self.fields[name].required = False
            self.fields["parent"].help_text = gettext("Optional. Leave empty for a standalone task.")
            self.fields["assignee"].help_text = gettext(
                "Optional until execution. Eligible team members can claim unassigned tasks."
            )
        elif current_project is None:
            self.layout_sections = (
                {
                    "title": gettext_lazy("Task"),
                    "fields": ("title", "description", "unit", "assignee", "priority", "due_date"),
                },
                {
                    "title": gettext_lazy("Assignment requirements"),
                    "fields": ("required_role", "required_capability"),
                    "secondary": True,
                },
                {
                    "title": gettext_lazy("Additional details"),
                    "fields": (
                        "project",
                        "kind",
                        "structure_type",
                        "start_date",
                        "deadline",
                        "estimated_hours",
                        "percent_complete",
                        "acceptance_criteria",
                    ),
                    "secondary": True,
                },
            )
            for name in ("parent", "position", "scheduling_mode", "working_duration", "earliest_start"):
                self.fields[name].widget = forms.HiddenInput()
            for name in ("kind", "structure_type"):
                self.fields[name].required = False
        self._add_custom_fields(current_project)

    def _add_custom_fields(self, project):
        """One form field per active custom field of the task's project and template (cf_<key>)."""
        from .custom_fields import definitions

        stored = self.instance.custom_values or {}
        self.custom_fields_error = None
        try:
            every = definitions(project, self.template)
        except forms.ValidationError as exc:
            # Shown on submit (clean); the project's own fields still render.
            self.custom_fields_error, every = exc, definitions(project)
        self.custom_field_names = add_custom_value_fields(self, every, stored)
        if template_fields := [f"cf_{item.key}" for item in every if item.template_id]:
            self.layout_sections = (
                *self.layout_sections,
                {"title": self.template.name, "fields": tuple(template_fields)},
            )

    def clean(self):
        if self.custom_fields_error:
            raise self.custom_fields_error
        cleaned = super().clean()
        if self.custom_field_names:
            cleaned["custom_values"] = pop_custom_values(cleaned, self.custom_field_names)
        project = cleaned.get("project")
        if not cleaned.get("scheduling_mode"):
            cleaned["scheduling_mode"] = (
                self.instance.scheduling_mode
                if not self.instance._state.adding
                else project.default_scheduling_mode
                if project
                else "MANUAL"
            )
        if project and cleaned.get("unit") is None:
            cleaned["unit"] = project.unit
        if (
            project
            and not project.is_agile
            and cleaned.get("structure_type") != "PACKAGE"
            and not cleaned.get("parent")
        ):
            if self.instance._state.adding:
                from .hierarchy import default_delivery

                cleaned["parent"] = default_delivery(project, self.actor)
            else:
                self.add_error("parent", gettext("Select a parent task in the project."))
        assignee = cleaned.get("assignee")
        role = cleaned.get("required_role")
        capability = cleaned.get("required_capability")
        if role and capability:
            raise forms.ValidationError(gettext("Select either a required role or a required permission."))
        if not assignee and not (role or capability) and not (project and project.is_agile):
            raise forms.ValidationError(gettext("Select an assignee or an assignment requirement."))
        if project and project.is_agile:
            for name, default in (("kind", "EXECUTE"), ("structure_type", "ACTIVITY"), ("position", 0)):
                if cleaned.get(name) in (None, ""):
                    cleaned[name] = default
        if (
            not self.errors
            and not self.instance._state.adding
            and cleaned.get("scheduling_mode") == "AUTO"
            and "start_date" in self.changed_data
            and "due_date" not in self.changed_data
        ):
            from copy import copy

            from django.forms.models import construct_instance

            from .scheduling import normalize_task

            previous_dates = {"start_date": self.instance.start_date, "due_date": self.instance.due_date}
            candidate = construct_instance(self, copy(self.instance), self._meta.fields, self._meta.exclude)
            normalize_task(
                candidate,
                {name: cleaned[name] for name in self.changed_data if name in cleaned},
                previous_dates=previous_dates,
            )
            # Validate the derived finish while retaining the submitted change set
            # for the service's locked recalculation and preview confirmation.
            cleaned["due_date"] = candidate.due_date
        return cleaned


class TaskAssignmentForm(StyledFormMixin, forms.Form):
    assignee = forms.ModelChoiceField(
        label=gettext_lazy("Owner"),
        queryset=get_user_model().objects.none(),
        required=True,
        empty_label=gettext_lazy("Select the person responsible"),
    )
    reason = forms.CharField(label=gettext_lazy("Reason"), min_length=3, max_length=500)

    def __init__(self, *args, task, **kwargs):
        from .permissions import task_assignee_queryset

        super().__init__(*args, **kwargs)
        self.fields["assignee"].queryset = task_assignee_queryset(task)
        self.fields["assignee"].label_from_instance = picker_label
        self.fields["assignee"].widget.attrs["data-searchable"] = "true"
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


class TimeEntryForm(StyledFormMixin, forms.Form):
    spent_on = forms.DateField(label=gettext_lazy("Date"), widget=forms.DateInput(attrs={"type": "date"}))
    hours = forms.DecimalField(
        label=gettext_lazy("Hours"), min_value=Decimal("0.25"), max_value=Decimal("24"), decimal_places=2
    )
    note = forms.CharField(label=gettext_lazy("Note"), max_length=240, required=False)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._style_fields()


class TaskTemplateForm(StyledModelForm):
    layout_sections = (
        {"title": gettext_lazy("Template"), "fields": ("name", "description", "active")},
        {
            "title": gettext_lazy("Defaults of new tasks"),
            "fields": (
                "task_description",
                "acceptance_criteria",
                "kind",
                "priority",
                "estimated_hours",
                "checklist",
            ),
        },
    )

    class Meta:
        model = TaskTemplate
        fields = [
            "name",
            "description",
            "active",
            "task_description",
            "acceptance_criteria",
            "kind",
            "priority",
            "estimated_hours",
            "checklist",
        ]
        widgets = {
            "description": forms.Textarea(attrs={"rows": 2}),
            "task_description": forms.Textarea(attrs={"rows": 4}),
            "acceptance_criteria": forms.Textarea(attrs={"rows": 3}),
            "checklist": forms.Textarea(attrs={"rows": 4}),
        }


class TaskTemplateFieldForm(StyledModelForm):
    class Meta:
        model = TaskFieldDefinition
        fields = ["key", "label", "field_type", "options", "required", "active"]
        widgets = {"options": forms.Textarea(attrs={"rows": 2})}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if not self.instance._state.adding:
            # Stored values are keyed and typed by these.
            self.fields["key"].disabled = self.fields["field_type"].disabled = True


TaskTemplateFieldFormSet = forms.inlineformset_factory(
    TaskTemplate,
    TaskFieldDefinition,
    form=TaskTemplateFieldForm,
    fk_name="template",
    extra=2,
    can_delete=False,
)


class ProjectTemplateForm(StyledModelForm):
    layout_sections = (
        {"title": gettext_lazy("Template"), "fields": ("name", "description", "active")},
        {
            "title": gettext_lazy("New project settings"),
            "fields": (
                "project_description",
                "approach",
                "priority",
                "scrum_enabled",
                "default_scheduling_mode",
            ),
        },
        {
            "title": gettext_lazy("Project charter"),
            "fields": ("justification", "scope", "sponsor", "success_criteria"),
        },
    )

    class Meta:
        model = ProjectTemplate
        fields = [
            "name",
            "description",
            "active",
            "project_description",
            "approach",
            "priority",
            "scrum_enabled",
            "default_scheduling_mode",
            "justification",
            "scope",
            "sponsor",
            "success_criteria",
        ]
        widgets = {
            "description": forms.Textarea(attrs={"rows": 2}),
            "project_description": forms.Textarea(attrs={"rows": 3}),
            "justification": forms.Textarea(attrs={"rows": 3}),
            "scope": forms.Textarea(attrs={"rows": 3}),
            "success_criteria": forms.Textarea(attrs={"rows": 3}),
        }


class ProjectTemplateItemForm(StyledModelForm):
    """A WBS row; the parent and predecessors are item codes, resolved when the template is saved."""

    parent = forms.CharField(
        label=gettext_lazy("Parent item"),
        max_length=40,
        required=False,
        help_text=gettext_lazy("Code of a delivery, work package or task above this row."),
    )
    predecessors = forms.CharField(
        label=gettext_lazy("Predecessors"),
        max_length=500,
        required=False,
        help_text=gettext_lazy(
            "Codes separated by commas, e.g. 1.1, 1.2 SS+2 (type FS, SS, FF or SF; lag in working days)."
        ),
    )

    class Meta:
        model = ProjectTemplateItem
        fields = [
            "code",
            "title",
            "structure_type",
            "working_duration",
            "description",
            "acceptance_criteria",
            "estimated_hours",
            "task_template",
            "required_role",
            "required_capability",
        ]
        widgets = {
            "description": forms.Textarea(attrs={"rows": 2}),
            "acceptance_criteria": forms.Textarea(attrs={"rows": 2}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.order_fields(["code", "title", "structure_type", "parent", "working_duration", "predecessors"])
        self.fields["task_template"].queryset = TaskTemplate.objects.filter(active=True)
        self.fields["required_role"].queryset = AccessRole.objects.filter(active=True)
        self.fields["working_duration"].help_text = gettext("Tasks only; milestones and packages take none.")


def template_rows(formset):
    """The kept rows of a valid template formset, as save_template takes them."""
    return [
        {name: value for name, value in form.cleaned_data.items() if name != "DELETE"}
        for form in formset.forms
        if form.cleaned_data and form not in formset.deleted_forms
    ]


ProjectTemplateItemFormSet = forms.formset_factory(ProjectTemplateItemForm, extra=3, can_delete=True)
ProjectTemplateStakeholderFormSet = forms.formset_factory(
    forms.modelform_factory(
        ProjectTemplateStakeholder,
        form=StyledModelForm,
        fields=["name", "role", "expectations"],
        widgets={"expectations": forms.Textarea(attrs={"rows": 2})},
    ),
    extra=1,
    can_delete=True,
)
ProjectTemplateRiskFormSet = forms.formset_factory(
    forms.modelform_factory(
        ProjectTemplateRisk,
        form=StyledModelForm,
        fields=["title", "probability", "impact", "assessment", "response"],
        widgets={
            "assessment": forms.Textarea(attrs={"rows": 2}),
            "response": forms.Textarea(attrs={"rows": 2}),
        },
    ),
    extra=1,
    can_delete=True,
)


class ProjectTemplateCostForm(StyledModelForm):
    delivery = forms.CharField(
        label=gettext_lazy("Deliverable"),
        max_length=40,
        help_text=gettext_lazy("Code of a delivery or work package."),
    )

    class Meta:
        model = ProjectTemplateCost
        fields = ["description", "estimated"]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.order_fields(["delivery", "description", "estimated"])


ProjectTemplateCostFormSet = forms.formset_factory(ProjectTemplateCostForm, extra=1, can_delete=True)


class ChecklistItemForm(StyledFormMixin, forms.Form):
    title = forms.CharField(label=gettext_lazy("New item"), max_length=240)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._style_fields(aria_label=True)


class ChecklistNotApplicableForm(StyledFormMixin, forms.Form):
    reason = forms.CharField(label=gettext_lazy("Reason"), min_length=3, widget=forms.TextInput)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._style_fields(aria_label=True)


class CommentForm(StyledFormMixin, forms.Form):
    body = forms.CharField(
        label=gettext_lazy("Comment"),
        widget=forms.Textarea(
            attrs={"rows": 4, "placeholder": gettext_lazy("Use @username to mention someone.")}
        ),
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._style_fields(aria_label=True)


class AttachmentForm(StyledFormMixin, forms.Form):
    file = forms.FileField(label=gettext_lazy("File"))

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._style_fields(aria_label=True)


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

    def __init__(self, *args, actor=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["unit"].queryset = OrganizationUnit.objects.filter(active=True)
        # Policies are configured with update rights in the unit or by the settings permission
        # (configure_pool_policy), which reaches every unit.
        capabilities = action_capability_candidates(CapabilityCode.TASKS_MANAGE, "update")
        if actor is not None and not (can_configure_pools(actor, "") or globally_scoped(actor, capabilities)):
            self.fields["unit"].queryset = self.fields["unit"].queryset.filter(
                pk__in=permitted_unit_ids(actor, capabilities)
            )
            self.fields["unit"].required = True
        self.fields["required_role"].queryset = AccessRole.objects.filter(active=True)
        if not self.instance._state.adding:
            for field in ("unit", "required_role", "required_capability"):
                self.fields[field].disabled = True

    def clean(self):
        cleaned = super().clean()
        if bool(cleaned.get("required_role")) == bool(cleaned.get("required_capability")):
            # A field error also keeps the matching database constraint out of the form errors.
            self.add_error("required_role", gettext("Select exactly a role or permission."))
        return cleaned


class ProjectTaskWorkflowForm(forms.Form):
    task_workflow_version = forms.IntegerField(min_value=1, widget=forms.HiddenInput)

    def __init__(self, *args, project, **kwargs):
        from .models import TaskStatus
        from .task_workflow import RESTRICTIONS, STATUSES, default_task_workflow

        super().__init__(*args, **kwargs)
        defaults = default_task_workflow()
        self.initial["task_workflow_version"] = project.task_workflow_version
        self.rows = []
        choices = [
            ("allow", gettext_lazy("Allow")),
            ("reason", gettext_lazy("Require justification")),
            ("deny", gettext_lazy("Disallow")),
        ]
        for source in STATUSES:
            cells = []
            for target in STATUSES:
                if source == target:
                    cells.append(None)
                    continue
                name = f"transition_{source}_{target}"
                self.fields[name] = forms.ChoiceField(
                    label=f"{TaskStatus(source).label} → {TaskStatus(target).label}",
                    choices=choices,
                    initial=project.task_workflow["transitions"][source][target],
                    widget=forms.Select(
                        attrs={
                            "class": "ui-select",
                            "data-workflow-default": defaults["transitions"][source][target],
                        }
                    ),
                )
                cells.append(self[name])
            self.rows.append((TaskStatus(source).label, cells))
        labels = [
            gettext_lazy("Require a complete checklist to finish"),
            gettext_lazy("Require dependencies before starting or finishing"),
            gettext_lazy("Prevent reopening predecessors with executed successors"),
            gettext_lazy("Require acceptance criteria to finish milestones"),
        ]
        for name, label in zip(RESTRICTIONS, labels, strict=True):
            mandatory = name == "require_checklist"
            self.fields[name] = forms.BooleanField(
                required=False,
                label=label,
                initial=True if mandatory else project.task_workflow[name],
                disabled=mandatory,
                widget=forms.CheckboxInput(attrs={"data-workflow-default": str(defaults[name]).lower()}),
            )
        self.restrictions = [self[name] for name in RESTRICTIONS]
        self.status_labels = [TaskStatus(status).label for status in STATUSES]

    def clean(self):
        from .task_workflow import RESTRICTIONS, STATUSES, validate_task_workflow

        data = super().clean()
        if self.errors:
            return data
        policy = {
            "transitions": {
                source: {
                    target: data.pop(f"transition_{source}_{target}")
                    for target in STATUSES
                    if target != source
                }
                for source in STATUSES
            },
            **{name: data.pop(name) for name in RESTRICTIONS},
        }
        validate_task_workflow(policy)
        data["task_workflow"] = policy
        return data
