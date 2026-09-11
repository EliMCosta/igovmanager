from __future__ import annotations

from django import forms
from django.contrib.auth import get_user_model
from django.db.models import F, Q

from core.models import AccessRole, Capability, CapabilityCode, OrganizationUnit
from core.permissions import action_capability_candidates, globally_scoped, permitted_unit_ids, scope_queryset
from governance.models import InstitutionalObjective

from .models import Project, ProjectMember, Task, TaskPoolPolicy
from .permissions import project_queryset_for_user, task_queryset_for_user


class StyledFormMixin:
    def _style_fields(self):
        for field in self.fields.values():
            if isinstance(field.widget, forms.DateInput) and field.widget.input_type == "date":
                field.widget.format = "%Y-%m-%d"
            if isinstance(field.widget, forms.CheckboxInput):
                field.widget.attrs.setdefault("class", "form-check-input")
            elif isinstance(field.widget, (forms.Select, forms.SelectMultiple)):
                field.widget.attrs.setdefault("class", "form-select")
            else:
                field.widget.attrs.setdefault("class", "form-control")


class StyledModelForm(StyledFormMixin, forms.ModelForm):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._style_fields()


class ProjectForm(StyledModelForm):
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
            "product_manager",
            "products",
            "priority",
            "institutional_objective",
            "planned_start",
            "planned_end",
        ]
        labels = {
            "code": "Código",
            "title": "Título",
            "description": "Descrição",
            "unit": "Unidade líder",
            "manager": "Responsável principal",
            "priority": "Prioridade",
            "institutional_objective": "OEI preponderante (PEI)",
            "planned_start": "Início planejado",
            "planned_end": "Fim planejado",
        }
        widgets = {
            "description": forms.Textarea(attrs={"rows": 5}),
            "planned_start": forms.DateInput(attrs={"type": "date"}),
            "planned_end": forms.DateInput(attrs={"type": "date"}),
        }
        help_texts = {
            "manager_role": "Tradicional e Tradicional + OKR: gestor de projeto. Ágil: Scrum Master ou líder técnico, conforme a responsabilidade. Scrum Master atua na efetividade do Scrum; líder técnico orienta o trabalho técnico.",
            "product_manager": "Opcional.",
            "approach": "Ágil permite habilitar opcionalmente Backlog de Produto e Sprints. Desativar preserva os registros para consulta.",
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
        self.fields["product_manager"].queryset = self.fields["manager"].queryset
        self.fields["products"].queryset = (
            scope_queryset(self.fields["products"].queryset, actor)
            if actor
            else self.fields["products"].queryset.none()
        )
        approved_oeis = InstitutionalObjective.objects.filter(
            document__current_revision__isnull=False,
            versions__document_revision_id=F("document__current_revision_id"),
        )
        selected_id = getattr(self.instance, "institutional_objective_id", None)
        if selected_id:
            approved_oeis = InstitutionalObjective.objects.filter(
                Q(pk__in=approved_oeis.values("pk")) | Q(pk=selected_id)
            )
        self.fields["institutional_objective"].queryset = approved_oeis.distinct().order_by("code")
        if actor:
            visible_oeis = scope_queryset(
                self.fields["institutional_objective"].queryset,
                actor,
                field="document__unit_id",
            )
            selected_id = getattr(self.instance, "institutional_objective_id", None)
            if selected_id:
                visible_oeis = InstitutionalObjective.objects.filter(
                    Q(pk__in=visible_oeis.values("pk")) | Q(pk=selected_id)
                )
            self.fields["institutional_objective"].queryset = visible_oeis.distinct().order_by("code")
        self.fields["institutional_objective"].required = False
        if self.instance and not self.instance._state.adding:
            self.fields["code"].disabled = True
            self.fields["unit"].disabled = True


class ProjectMemberForm(StyledModelForm):
    class Meta:
        model = ProjectMember
        fields = ["user", "unit"]
        labels = {"user": "Participante", "unit": "Unidade representada"}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["user"].queryset = (
            get_user_model().objects.filter(is_active=True).order_by("first_name", "last_name", "username")
        )
        self.fields["unit"].queryset = OrganizationUnit.objects.filter(active=True)


class TaskForm(StyledModelForm):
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
            "project": "Projeto (opcional)",
            "unit": "Unidade executora",
            "title": "Título",
            "description": "Descrição",
            "priority": "Prioridade",
            "kind": "Tipo de responsabilidade",
            "start_date": "Data inicial",
            "due_date": "Prazo",
            "assignee": "Responsável",
            "required_role": "Papel requerido",
            "required_capability": "Permissão requerida",
        }
        help_texts = {
            "structure_type": (
                "Entregas ficam na raiz do projeto e contêm pacotes de trabalho, tarefas e marcos. Pacotes não contêm outros pacotes. "
                "Tarefas correspondem às atividades executáveis do cronograma e marcos indicam eventos de duração zero no cronograma."
            ),
            "parent": "Selecione a entrega, o pacote de trabalho ou a tarefa a que este item pertence. Para passos simples de uma tarefa, prefira o checklist; subtarefas continuam disponíveis.",
            "acceptance_criteria": "Condições verificáveis para aceitar a entrega ou concluir a tarefa.",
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
        structure_type = self.data.get("structure_type", "ACTIVITY") if self.is_bound else self.instance.structure_type
        if structure_type == "PACKAGE":
            self.fields["parent"].queryset = self.fields["parent"].queryset.filter(structure_type="PACKAGE", parent__isnull=True)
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
                self.add_error("parent", "Selecione um agrupador do projeto.")
        assignee = cleaned.get("assignee")
        role = cleaned.get("required_role")
        capability = cleaned.get("required_capability")
        if role and capability:
            raise forms.ValidationError("Selecione um papel ou uma permissão, nunca ambos.")
        if not assignee and not (role or capability):
            raise forms.ValidationError("Informe um responsável ou uma função requerida.")
        return cleaned


class TaskAssignmentForm(StyledFormMixin, forms.Form):
    assignee = forms.ModelChoiceField(
        label="Responsável",
        queryset=get_user_model().objects.none(),
        required=True,
        empty_label="Selecione o responsável",
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["assignee"].queryset = (
            get_user_model().objects.filter(is_active=True).order_by("first_name", "last_name", "username")
        )
        self._style_fields()


class ReasonForm(StyledFormMixin, forms.Form):
    justification = forms.CharField(
        label="Justificativa",
        min_length=3,
        widget=forms.Textarea(attrs={"rows": 3}),
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._style_fields()


class ChecklistItemForm(StyledFormMixin, forms.Form):
    title = forms.CharField(label="Novo item", max_length=240)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._style_fields()


class CommentForm(StyledFormMixin, forms.Form):
    body = forms.CharField(
        label="Comentário",
        widget=forms.Textarea(attrs={"rows": 4, "placeholder": "Use @usuario para mencionar alguém."}),
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._style_fields()


class AttachmentForm(StyledFormMixin, forms.Form):
    file = forms.FileField(label="Arquivo")

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._style_fields()


class TaskPoolPolicyForm(StyledModelForm):
    class Meta:
        model = TaskPoolPolicy
        fields = ["unit", "required_role", "required_capability", "self_claim_enabled"]
        labels = {
            "unit": "Unidade",
            "required_role": "Papel exato",
            "required_capability": "Permissão",
            "self_claim_enabled": "Permitir assumir tarefas",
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
            raise forms.ValidationError("Selecione exatamente um papel ou uma permissão.")
        return cleaned
