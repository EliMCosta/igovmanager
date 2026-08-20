from __future__ import annotations

import pytest
from django.urls import reverse

from core.models import Role
from governance.forms import (
    ContractForm,
    ContractPerformanceReviewForm,
    FinancialEntryForm,
    GLPIConnectionForm,
    ImportUploadForm,
    InstitutionalPageForm,
    ITProcessForm,
    ServiceForm,
    StyledModelForm,
    SupplierForm,
    TopologyEdgeForm,
)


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
            "procurement_process": "Processo de contratação",
        },
        FinancialEntryForm: {
            "entry_type": "Tipo de lançamento",
            "occurred_on": "Data do lançamento",
            "fiscal_year": "Exercício financeiro",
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
            "verify_tls": "Validar certificado TLS",
        },
        ContractPerformanceReviewForm: {"summary": "Relatório da fiscalização"},
    }

    for form_class, labels in expected_labels.items():
        form = form_class()
        for field_name, label in labels.items():
            assert form.fields[field_name].label == label


def test_all_management_fields_have_hover_descriptions() -> None:
    form_classes = [*StyledModelForm.__subclasses__(), ImportUploadForm]

    for form_class in form_classes:
        form = form_class()
        for field_name, field in form.fields.items():
            assert getattr(field, "description", ""), f"{form_class.__name__}.{field_name} sem descrição"


@pytest.mark.django_db
def test_field_description_is_rendered_as_tooltip(client, user_factory, unit) -> None:
    user = user_factory(role=Role.SERVICE_ARCHITECT, unit=unit)
    client.force_login(user)

    response = client.get(reverse("management:service-create"))

    assert response.status_code == 200
    assert 'data-bs-toggle="tooltip"' in response.content.decode()
    assert 'title="Selecione a classificação do serviço no catálogo."' in response.content.decode()
