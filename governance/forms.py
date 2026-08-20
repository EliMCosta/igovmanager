from __future__ import annotations

from django import forms
from django.contrib.auth import get_user_model
from django.db.models import Q

from core.models import OrganizationUnit, RoleAssignment
from governance.models import (
    ChangeAssessment,
    ContinuityExercise,
    ContinuityPlan,
    Contract,
    ContractAssignment,
    ContractInstrument,
    ContractObligation,
    ContractPerformanceReview,
    FinancialEntry,
    GovernanceDecision,
    GovernanceObjective,
    GovernanceRisk,
    IndicatorMeasurement,
    InstitutionalPage,
    PerformanceIndicator,
    Publication,
    ReferenceValue,
    Service,
    Supplier,
    SupplierEvaluation,
    TopologyEdge,
    TopologyNode,
)
from integrations.models import GLPIConnection

FIELD_LABELS = {
    "code": "Código",
    "title": "Título",
    "description": "Descrição",
    "unit": "Unidade",
    "owner": "Responsável",
    "category": "Categoria",
    "business_capability": "Capacidade de negócio",
    "start_date": "Data inicial",
    "target_date": "Data-alvo",
    "status": "Situação",
    "target_description": "Resultado esperado",
    "progress_percent": "Progresso (%)",
    "services": "Serviços",
    "contracts": "Contratos",
    "reference": "Referência",
    "decision_body": "Instância decisória",
    "decided_on": "Data da decisão",
    "decision": "Decisão",
    "rationale": "Justificativa",
    "due_date": "Prazo",
    "objective": "Objetivo",
    "evidence_url": "Endereço da evidência",
    "probability": "Probabilidade inerente (1–5)",
    "impact": "Impacto inerente (1–5)",
    "residual_probability": "Probabilidade residual (1–5)",
    "residual_impact": "Impacto residual (1–5)",
    "response": "Resposta ao risco",
    "treatment_plan": "Plano de tratamento",
    "next_review": "Próxima revisão",
    "name": "Nome",
    "service": "Serviço",
    "contract": "Contrato",
    "unit_of_measure": "Unidade de medida",
    "direction": "Direção da meta",
    "target_value": "Valor da meta",
    "warning_value": "Limite de atenção",
    "periodicity": "Periodicidade",
    "calculation_method": "Método de cálculo",
    "deduction_rule": "Regra de glosa",
    "weight": "Peso no IMR (%)",
    "period_start": "Início do período",
    "period_end": "Fim do período",
    "actual_value": "Valor apurado",
    "deduction_amount": "Valor da glosa",
    "reference_month": "Mês de referência",
    "measurements": "Medições aprovadas",
    "summary": "Relatório da fiscalização",
    "gross_amount": "Valor bruto do período",
    "recommendation": "Recomendação de aceite",
    "source_reference": "Referência da fonte",
    "notes": "Observações",
    "frequency": "Periodicidade",
    "penalty_terms": "Penalidades",
    "external_reference": "Referência no GLPI",
    "glpi_url": "Endereço no GLPI",
    "change_type": "Tipo de mudança",
    "requester": "Solicitante",
    "planned_start": "Início planejado",
    "planned_end": "Fim planejado",
    "likelihood": "Probabilidade (1–5)",
    "target_nodes": "Serviços, CIs ou contratos afetados",
    "implementation_notes": "Revisão pós-implementação",
    "strategy": "Estratégia",
    "activation_criteria": "Critérios de ativação",
    "recovery_procedure": "Procedimento de recuperação",
    "dependencies": "Dependências críticas",
    "communication_plan": "Plano de comunicação",
    "document_url": "Endereço do documento",
    "exercise_type": "Tipo de exercício",
    "scheduled_for": "Data planejada",
    "occurred_on": "Data de execução",
    "led_by": "Responsável pelo exercício",
    "outcome": "Resultado",
    "achieved_rto_hours": "RTO alcançado (horas)",
    "achieved_rpo_hours": "RPO alcançado (horas)",
    "findings": "Achados",
    "corrective_actions": "Ações corretivas",
    "action_due": "Prazo das ações",
    "closed_at": "Data de encerramento",
    "supplier": "Fornecedor",
    "evaluator": "Avaliador",
    "quality_score": "Qualidade (1–5)",
    "timeliness_score": "Cumprimento de prazos (1–5)",
    "support_score": "Suporte (1–5)",
    "compliance_score": "Conformidade (1–5)",
    "action_plan": "Plano de melhoria",
    "kind": "Lista",
    "label": "Rótulo",
    "sort_order": "Ordem",
    "active": "Ativo",
}


class StyledModelForm(forms.ModelForm):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for field in self.fields.values():
            if isinstance(field.widget, (forms.CheckboxInput, forms.RadioSelect)):
                field.widget.attrs.setdefault("class", "form-check-input")
            elif isinstance(field.widget, (forms.Select, forms.SelectMultiple)):
                field.widget.attrs.setdefault("class", "form-select")
            else:
                field.widget.attrs.setdefault("class", "form-control")
        for name, field in self.fields.items():
            if name in FIELD_LABELS:
                field.label = FIELD_LABELS[name]
            if not isinstance(field, (forms.ModelChoiceField, forms.ModelMultipleChoiceField)):
                continue
            model = field.queryset.model
            current_id = getattr(self.instance, f"{name}_id", None) if self.instance else None
            if model is ReferenceValue:
                field.queryset = field.queryset.filter(Q(active=True) | Q(pk=current_id))
            elif model is OrganizationUnit:
                field.queryset = field.queryset.filter(Q(active=True) | Q(pk=current_id))
            elif model is get_user_model():
                field.queryset = field.queryset.filter(Q(is_active=True) | Q(pk=current_id)).order_by(
                    "first_name", "last_name", "username"
                )
                field.label_from_instance = lambda item: item.get_full_name() or item.username


class ServiceForm(StyledModelForm):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["owner"].queryset = (
            get_user_model().objects.filter(is_active=True).order_by("first_name", "last_name", "username")
        )
        self.fields["unit"].label = "Unidade"
        self.fields["owner"].label = "Responsável"

    class Meta:
        model = Service
        exclude = ["slug"]
        widgets = {
            "description": forms.Textarea(attrs={"rows": 4}),
            "request_instructions": forms.Textarea(attrs={"rows": 3}),
        }


class InstitutionalPageForm(StyledModelForm):
    class Meta:
        model = InstitutionalPage
        fields = ["title", "slug", "summary", "body", "navigation_order", "active"]
        widgets = {"body": forms.Textarea(attrs={"rows": 14}), "summary": forms.Textarea(attrs={"rows": 3})}


class SupplierForm(StyledModelForm):
    class Meta:
        model = Supplier
        fields = "__all__"
        widgets = {
            "service_contact": forms.Textarea(attrs={"rows": 2}),
            "escalation_contact": forms.Textarea(attrs={"rows": 2}),
            "notes": forms.Textarea(attrs={"rows": 3}),
        }


class OrganizationUnitForm(StyledModelForm):
    class Meta:
        model = OrganizationUnit
        fields = ["code", "name", "parent", "active"]


class ResponsibleForm(StyledModelForm):
    class Meta:
        model = get_user_model()
        fields = ["username", "first_name", "last_name", "email", "is_active"]
        help_texts = {
            "username": (
                "Use o identificador institucional/LDAP. O cadastro de referência não recebe senha local."
            )
        }

    def save(self, commit=True):
        user = super().save(commit=False)
        if not user.pk:
            user.set_unusable_password()
        if commit:
            user.save()
        return user


class RoleAssignmentForm(StyledModelForm):
    class Meta:
        model = RoleAssignment
        fields = ["user", "role", "unit"]
        help_texts = {"unit": "Deixe vazio somente para conceder escopo global."}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["user"].queryset = (
            get_user_model().objects.filter(is_active=True).order_by("first_name", "last_name", "username")
        )


class ReferenceValueForm(StyledModelForm):
    class Meta:
        model = ReferenceValue
        fields = ["kind", "code", "label", "description", "sort_order", "active"]
        widgets = {"description": forms.Textarea(attrs={"rows": 3})}


class ContractForm(StyledModelForm):
    class Meta:
        model = Contract
        exclude = ["current_value", "current_end_date"]
        widgets = {"object": forms.Textarea(attrs={"rows": 4}), "notes": forms.Textarea(attrs={"rows": 3})}


class ContractInstrumentForm(StyledModelForm):
    class Meta:
        model = ContractInstrument
        exclude = ["contract"]


class ContractAssignmentForm(StyledModelForm):
    class Meta:
        model = ContractAssignment
        exclude = ["contract"]


class FinancialEntryForm(StyledModelForm):
    class Meta:
        model = FinancialEntry
        exclude = ["contract"]


class ContractObligationForm(StyledModelForm):
    class Meta:
        model = ContractObligation
        exclude = ["contract"]
        widgets = {
            "description": forms.Textarea(attrs={"rows": 3}),
            "penalty_terms": forms.Textarea(attrs={"rows": 3}),
            "notes": forms.Textarea(attrs={"rows": 3}),
        }


class ContractPerformanceReviewForm(StyledModelForm):
    reference_month = forms.DateField(
        label="Mês de referência",
        input_formats=["%Y-%m"],
        widget=forms.DateInput(format="%Y-%m", attrs={"type": "month", "class": "form-control"}),
    )

    class Meta:
        model = ContractPerformanceReview
        exclude = [
            "contract",
            "prepared_by",
            "deduction_amount",
            "state",
            "evidence_snapshot",
            "approved_by",
            "approved_at",
        ]
        widgets = {"summary": forms.Textarea(attrs={"rows": 6})}


class GovernanceObjectiveForm(StyledModelForm):
    class Meta:
        model = GovernanceObjective
        fields = "__all__"
        widgets = {
            "description": forms.Textarea(attrs={"rows": 4}),
            "target_description": forms.Textarea(attrs={"rows": 3}),
            "start_date": forms.DateInput(attrs={"type": "date"}),
            "target_date": forms.DateInput(attrs={"type": "date"}),
        }


class GovernanceDecisionForm(StyledModelForm):
    class Meta:
        model = GovernanceDecision
        fields = "__all__"
        widgets = {
            "decided_on": forms.DateInput(attrs={"type": "date"}),
            "due_date": forms.DateInput(attrs={"type": "date"}),
            "decision": forms.Textarea(attrs={"rows": 4}),
            "rationale": forms.Textarea(attrs={"rows": 4}),
        }


class GovernanceRiskForm(StyledModelForm):
    class Meta:
        model = GovernanceRisk
        fields = "__all__"
        widgets = {
            "description": forms.Textarea(attrs={"rows": 4}),
            "treatment_plan": forms.Textarea(attrs={"rows": 4}),
            "due_date": forms.DateInput(attrs={"type": "date"}),
            "next_review": forms.DateInput(attrs={"type": "date"}),
        }


class PerformanceIndicatorForm(StyledModelForm):
    class Meta:
        model = PerformanceIndicator
        fields = "__all__"
        widgets = {
            "description": forms.Textarea(attrs={"rows": 3}),
            "calculation_method": forms.Textarea(attrs={"rows": 4}),
            "deduction_rule": forms.Textarea(attrs={"rows": 3}),
        }


class IndicatorMeasurementForm(StyledModelForm):
    class Meta:
        model = IndicatorMeasurement
        exclude = ["indicator", "measured_by", "state", "approved_by", "approved_at"]
        widgets = {
            "period_start": forms.DateInput(attrs={"type": "date"}),
            "period_end": forms.DateInput(attrs={"type": "date"}),
            "notes": forms.Textarea(attrs={"rows": 3}),
        }


class ChangeAssessmentForm(StyledModelForm):
    class Meta:
        model = ChangeAssessment
        exclude = [
            "status",
            "impact_score",
            "impact_snapshot",
            "assessed_by",
            "assessed_at",
            "decision_by",
            "decision_at",
            "decision_notes",
        ]
        widgets = {
            "description": forms.Textarea(attrs={"rows": 4}),
            "implementation_notes": forms.Textarea(attrs={"rows": 3}),
            "planned_start": forms.DateTimeInput(attrs={"type": "datetime-local"}, format="%Y-%m-%dT%H:%M"),
            "planned_end": forms.DateTimeInput(attrs={"type": "datetime-local"}, format="%Y-%m-%dT%H:%M"),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["planned_start"].input_formats = ["%Y-%m-%dT%H:%M"]
        self.fields["planned_end"].input_formats = ["%Y-%m-%dT%H:%M"]


class ContinuityPlanForm(StyledModelForm):
    class Meta:
        model = ContinuityPlan
        exclude = ["unit", "status", "last_review", "approved_by", "approved_at"]
        widgets = {
            "activation_criteria": forms.Textarea(attrs={"rows": 3}),
            "recovery_procedure": forms.Textarea(attrs={"rows": 5}),
            "dependencies": forms.Textarea(attrs={"rows": 3}),
            "communication_plan": forms.Textarea(attrs={"rows": 3}),
            "next_review": forms.DateInput(attrs={"type": "date"}),
        }


class ContinuityExerciseForm(StyledModelForm):
    class Meta:
        model = ContinuityExercise
        exclude = ["plan"]
        widgets = {
            "scheduled_for": forms.DateInput(attrs={"type": "date"}),
            "occurred_on": forms.DateInput(attrs={"type": "date"}),
            "action_due": forms.DateInput(attrs={"type": "date"}),
            "closed_at": forms.DateInput(attrs={"type": "date"}),
            "findings": forms.Textarea(attrs={"rows": 3}),
            "corrective_actions": forms.Textarea(attrs={"rows": 3}),
        }


class SupplierEvaluationForm(StyledModelForm):
    class Meta:
        model = SupplierEvaluation
        exclude = ["state", "approved_by", "approved_at"]
        widgets = {
            "period_start": forms.DateInput(attrs={"type": "date"}),
            "period_end": forms.DateInput(attrs={"type": "date"}),
            "action_due": forms.DateInput(attrs={"type": "date"}),
            "findings": forms.Textarea(attrs={"rows": 4}),
            "action_plan": forms.Textarea(attrs={"rows": 3}),
        }


class TopologyEdgeForm(StyledModelForm):
    class Meta:
        model = TopologyEdge
        fields = ["source", "relation", "target", "notes"]


class TopologyNodeScopeForm(StyledModelForm):
    class Meta:
        model = TopologyNode
        fields = ["unit"]


class PublicationDraftForm(StyledModelForm):
    class Meta:
        model = Publication
        fields = ["title"]


class ImportUploadForm(forms.Form):
    file = forms.FileField(
        label="Planilha XLSX",
        widget=forms.ClearableFileInput(attrs={"class": "form-control", "accept": ".xlsx"}),
    )

    def clean_file(self):
        uploaded = self.cleaned_data["file"]
        if not uploaded.name.lower().endswith(".xlsx"):
            raise forms.ValidationError("Envie um arquivo no formato XLSX.")
        if uploaded.size > 20 * 1024 * 1024:
            raise forms.ValidationError("O arquivo não pode exceder 20 MiB.")
        return uploaded


class GLPIConnectionForm(StyledModelForm):
    secret_fields = (
        "app_token",
        "user_token",
        "client_secret",
        "oauth_password",
        "webhook_secret",
    )

    def clean(self):
        cleaned = super().clean()
        if self.instance and self.instance.pk:
            for field in self.secret_fields:
                if not cleaned.get(field):
                    cleaned[field] = getattr(self.instance, field)
        return cleaned

    class Meta:
        model = GLPIConnection
        exclude = [
            "access_token",
            "refresh_token",
            "token_expires_at",
            "last_sync_at",
            "last_error",
        ]
        widgets = {
            "app_token": forms.PasswordInput(render_value=False),
            "user_token": forms.PasswordInput(render_value=False),
            "client_secret": forms.PasswordInput(render_value=False),
            "oauth_password": forms.PasswordInput(render_value=False),
            "webhook_secret": forms.PasswordInput(render_value=False),
        }
