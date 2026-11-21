from __future__ import annotations

import pytest
from django import forms
from django.urls import reverse

from compliance.forms import ExternalAuditEngagementForm, ProgramForm
from core.form_presentation import field_presentation, form_layout
from core.models import OrganizationUnit, Role
from governance.forms import (
    ContractForm,
    ContractInstrumentForm,
    ContractPerformanceReviewForm,
    FinancialEntryForm,
    GLPIConnectionForm,
    ImportUploadForm,
    InstitutionalPageForm,
    ITProcessForm,
    PlanningCycleForm,
    PositionForm,
    ServiceForm,
    StyledModelForm,
    SupplierForm,
    TopologyEdgeForm,
)
from governance.management_views.integrations import WebhookSubscriptionForm
from governance.templatetags.igovmanager import form_field_classes

pytestmark = pytest.mark.locale("pt-br")


def test_management_forms_use_portuguese_labels() -> None:
    expected_labels = {
        ServiceForm: {
            "service_type": "Tipo de serviço",
            "criticality": "Criticidade",
            "lifecycle": "Ciclo de vida",
            "request_instructions": "Instruções para solicitação",
        },
        ITProcessForm: {
            "purpose": "Finalidade",
            "parent": "Processo pai",
            "document_url": "Endereço do documento",
            "services": "Serviços",
        },
        SupplierForm: {
            "legal_name": "Razão social",
            "trade_name": "Nome fantasia",
            "service_contact": "Contato de atendimento",
        },
        ContractForm: {
            "number": "Número",
            "object": "Objeto do contrato",
            "phase": "Fase",
            "procurement_process": "Referência de contratação",
        },
        FinancialEntryForm: {
            "entry_type": "Tipo de lançamento",
            "occurred_on": "Data do lançamento",
            "fiscal_year": "Exercício",
        },
        InstitutionalPageForm: {
            "summary": "Resumo",
            "body": "Conteúdo",
            "navigation_order": "Ordem de navegação",
        },
        TopologyEdgeForm: {"source": "Origem", "relation": "Relação", "target": "Destino"},
        GLPIConnectionForm: {
            "base_url": "Endereço-base do GLPI",
            "direction": "Direção da sincronização",
        },
        WebhookSubscriptionForm: {
            "item_type": "Tipo de item",
            "enabled": "Ativo",
        },
        ContractPerformanceReviewForm: {"summary": "Análise do acompanhamento"},
    }

    for form_class, labels in expected_labels.items():
        form = form_class()
        for field_name, label in labels.items():
            assert form.fields[field_name].label == label


@pytest.mark.django_db
def test_management_forms_keep_useful_guidance_without_repeating_labels() -> None:
    form_classes = [*StyledModelForm.__subclasses__(), ImportUploadForm]

    for form_class in form_classes:
        if issubclass(form_class, forms.ModelForm) and form_class._meta.model is None:
            continue  # Abstract form bases may be imported by other modules in the suite.
        form = form_class(unit=OrganizationUnit()) if form_class is PositionForm else form_class()
        layout = form_layout(form)
        fields = [field.name for section in layout["sections"] for field in section["fields"]]
        assert sorted(fields) == sorted(field.name for field in form.visible_fields())
        for field in form:
            field_presentation(field)

    from governance.forms import GovernanceDecisionForm

    decision = GovernanceDecisionForm()
    for name in ("reference", "title", "decided_on", "due_date", "owner"):
        assert not field_presentation(decision[name])["description"]
    assert field_presentation(ServiceForm()["availability_target"])["description"]


@pytest.mark.django_db
def test_checkbox_choice_list_is_not_styled_as_a_single_checkbox() -> None:
    widget = PlanningCycleForm().fields["covered_units"].widget

    assert isinstance(widget, forms.CheckboxSelectMultiple)
    assert "ui-choice" not in widget.attrs.get("class", "")


def test_shared_form_layout_classifies_widgets_by_rendered_type() -> None:
    class LayoutForm(forms.Form):
        title = forms.CharField()
        summary = forms.CharField(widget=forms.Textarea)
        active = forms.BooleanField(required=False)
        options = forms.MultipleChoiceField(
            choices=(("A", "Option A"),),
            widget=forms.CheckboxSelectMultiple,
        )

    form = LayoutForm()

    assert form_field_classes(form["title"]) == "form-field form-field-text form-size-standard"
    assert form_field_classes(form["summary"]) == "form-field form-field-textarea form-size-full"
    assert form_field_classes(form["active"]) == (
        "form-field form-field-checkbox ui-check form-size-standard"
    )
    assert form_field_classes(form["options"]) == (
        "form-field form-field-checkbox form-field-multiple form-field-choice form-size-full"
    )


def test_shared_forms_compact_default_textareas() -> None:
    assert ContractInstrumentForm().fields["notes"].widget.attrs["rows"] == 4
    assert ProgramForm().fields["description"].widget.attrs["rows"] == 4

    audit_form = ExternalAuditEngagementForm()

    assert audit_form.fields["scope"].widget.attrs["rows"] == 4
    assert audit_form.fields["notes"].widget.attrs["rows"] == 4


@pytest.mark.django_db
def test_field_description_is_rendered_beside_the_field(client, user_factory, unit) -> None:
    user = user_factory(role=Role.SERVICE_ARCHITECT, unit=unit)
    client.force_login(user)

    response = client.get(reverse("management:service-create"))

    assert response.status_code == 200
    assert 'aria-describedby="id_service_type_description"' in response.content.decode()
    assert ">Selecione a classificação do serviço no catálogo.</div>" in response.content.decode()


@pytest.mark.django_db
def test_contingency_plan_form_allows_optional_risk_and_scopes_to_risk_unit(unit, other_unit, user_factory):
    from datetime import date

    from governance.grc_forms import ContingencyPlanForm
    from governance.models import (
        ContinuityPlan,
        ReferenceValue,
        ReferenceValueKind,
        RiskContingencyPlan,
        Service,
        ServiceType,
    )
    from tests.support.risk_governance import create_risk

    empty_form = ContingencyPlanForm()
    assert empty_form.fields["owner"].queryset.count() == 0
    assert empty_form.fields["continuity_plan"].queryset.count() == 0

    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    other_owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=other_unit)
    risk = create_risk(unit, owner)
    strategy, _ = ReferenceValue.objects.get_or_create(
        kind=ReferenceValueKind.CONTINUITY_STRATEGY,
        code="FAILOVER-TEST",
        defaults={"label": "Failover"},
    )
    service = Service.objects.create(
        name="Service unit", service_type=ServiceType.TECHNICAL, description="Tech", unit=unit
    )
    other_service = Service.objects.create(
        name="Service other", service_type=ServiceType.TECHNICAL, description="Tech", unit=other_unit
    )
    common = {
        "strategy": strategy,
        "activation_criteria": "Outage",
        "recovery_procedure": "Switch over",
        "communication_plan": "Notify team",
        "next_review": date(2026, 12, 31),
    }
    plan = ContinuityPlan.objects.create(
        unit=unit, service=service, code="PCN-01", title="Unit continuity plan", owner=owner, **common
    )
    ContinuityPlan.objects.create(
        unit=other_unit,
        service=other_service,
        code="PCN-02",
        title="Other unit plan",
        owner=other_owner,
        **common,
    )

    scoped_form = ContingencyPlanForm(risk=risk)
    assert list(scoped_form.fields["owner"].queryset) == [owner]
    assert list(scoped_form.fields["continuity_plan"].queryset) == [plan]

    instance_form = ContingencyPlanForm(instance=RiskContingencyPlan(risk=risk))
    assert list(instance_form.fields["owner"].queryset) == [owner]
    assert list(instance_form.fields["continuity_plan"].queryset) == [plan]
