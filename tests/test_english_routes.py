"""Canonical paths are independent of the user's interface language."""

import re
from uuid import UUID

import pytest
from django.urls import Resolver404, URLResolver, get_resolver, resolve, reverse
from django.urls.converters import IntConverter, UUIDConverter
from django.utils import translation

PK = UUID("12345678-1234-4234-8234-123456789abc")


@pytest.mark.parametrize("language", ["en", "pt-br", "es"])
@pytest.mark.parametrize(
    ("name", "kwargs", "expected"),
    [
        ("login", {}, "/account/login/"),
        ("logout", {}, "/account/logout/"),
        ("health-live", {}, "/account/live/"),
        ("health-ready", {}, "/account/ready/"),
        ("health", {}, "/account/health/"),
        ("totp-setup", {}, "/account/mfa/setup/"),
        ("management:dashboard", {}, "/management/"),
        ("management:service-create", {}, "/management/services/create/"),
        ("management:project-workspace", {"pk": PK, "tab": "work"}, f"/management/projects/{PK}/views/work/"),
        ("management:release-workspace", {"kind": "stages"}, "/management/releases/catalog/stages/"),
        ("compliance:assessment-list", {}, "/management/compliance/assessments/"),
        ("public:services", {}, "/services/"),
        ("public:contracts-csv", {}, "/published-contracts.csv"),
        ("public:service-detail", {"slug": "servico-do-cidadao"}, "/services/servico-do-cidadao/"),
        ("service-list", {}, "/api/v1/services/"),
        ("compliance-assessment-list", {}, "/api/v1/compliance/assessments/"),
    ],
)
def test_canonical_paths_in_every_language(language, name, kwargs, expected):
    with translation.override(language):
        assert reverse(name, kwargs=kwargs) == expected
        assert resolve(expected).view_name == name


@pytest.mark.parametrize(
    "path",
    [
        "/gestao/",
        "/conta/entrar/",
        "/conta/sair/",
        "/conta/vivo/",
        "/conta/pronto/",
        "/conta/saude/",
        "/servicos/",
        "/processos/",
        "/fornecedores/",
        "/contratos/",
        "/contratos-publicados.csv",
        "/documentos-direcionadores/",
        "/planejamento/",
        "/governanca/example/",
        "/api/v1/servicos/",
        "/api/v1/conformidade/avaliacoes/",
        "/api/v1/integracoes/conexoes/",
        f"/api/v1/compliance/assessments/{PK}/aprovar/",
        f"/api/v1/projects/{PK}/calendario/",
    ],
)
def test_obsolete_fixed_routes_are_not_registered(path):
    with pytest.raises(Resolver404):
        resolve(path)


def html_routes(patterns=None, namespace=""):
    for entry in patterns if patterns is not None else get_resolver().url_patterns:
        if isinstance(entry, URLResolver):
            if entry.namespace == "admin":
                continue
            yield from html_routes(
                entry.url_patterns,
                namespace + (entry.namespace + ":" if entry.namespace else ""),
            )
        elif entry.name and entry.name != "api-root" and hasattr(entry.pattern, "_route"):
            yield namespace + entry.name, entry


@pytest.mark.parametrize(
    ("name", "entry"), list(html_routes()), ids=lambda value: value if isinstance(value, str) else ""
)
def test_named_html_routes_round_trip_without_shadowing(name, entry):
    kwargs = {}
    for parameter, converter in entry.pattern.converters.items():
        kwargs[parameter] = (
            PK
            if isinstance(converter, UUIDConverter)
            else 1
            if isinstance(converter, IntConverter)
            else "example"
        )
    path = reverse(name, kwargs=kwargs)
    match = resolve(path)
    # Two existing unit-list names intentionally share the same view and path.
    assert match.func == entry.callback
    assert all(match.kwargs[key] == value for key, value in kwargs.items())


def api_routes(patterns=None, namespace=""):
    for entry in patterns if patterns is not None else get_resolver().url_patterns:
        if isinstance(entry, URLResolver):
            yield from api_routes(
                entry.url_patterns, namespace + (entry.namespace + ":" if entry.namespace else "")
            )
        elif entry.name and hasattr(entry.callback, "actions"):
            yield namespace + entry.name, entry


@pytest.mark.parametrize(
    ("name", "entry"), list(api_routes()), ids=lambda value: value if isinstance(value, str) else ""
)
def test_api_routes_round_trip_without_action_collisions(name, entry):
    kwargs = {
        parameter: "json" if parameter == "format" else str(PK)
        for parameter in entry.pattern.regex.groupindex
    }
    match = resolve(reverse(name, kwargs=kwargs))
    assert match.func.cls == entry.callback.cls
    assert match.func.actions == entry.callback.actions
    assert match.kwargs == kwargs


@pytest.mark.parametrize(
    ("path", "action"),
    [
        (f"/api/v1/governance/risks/{PK}/add-mitigation/", "add_mitigation"),
        (f"/api/v1/governance/grc-reports/{PK}/new-version/", "new_version"),
        (f"/api/v1/compliance/assessments/{PK}/approve/", "approve"),
        (f"/api/v1/compliance/assessments/{PK}/return/", "return_item"),
        (f"/api/v1/projects/{PK}/calendar/", "calendar_records"),
    ],
)
def test_custom_and_generated_api_routes(path, action):
    assert action in resolve(path).func.actions.values()


@pytest.mark.parametrize("path", ["/account/live/", "/account/ready/", "/account/health/"])
@pytest.mark.django_db
def test_health_paths_bypass_authentication_and_reject_writes(client, path, settings):
    settings.SECURE_SSL_REDIRECT = True
    response = client.get(path)
    assert response.status_code == 200
    assert response.json()["status"] == "ok"
    assert response["Cache-Control"] == "no-store"
    assert client.post(path).status_code == 405


@pytest.mark.django_db
@pytest.mark.parametrize("language", ["en", "pt-br", "es"])
def test_language_selection_keeps_canonical_login_links(client, language):
    response = client.get("/account/login/", HTTP_ACCEPT_LANGUAGE=language)
    assert response.status_code == 200
    assert response["Content-Language"] == language
    body = response.content.decode()
    assert re.search(r'<html[^>]+lang="' + language + '"', body)
    assert "/conta/" not in body


@pytest.mark.parametrize(
    ("language", "message", "product_label"),
    [
        ("en", "Enter a valid 14-digit CNPJ.", "Product"),
        ("pt-br", "Informe um CNPJ válido com 14 dígitos.", "Produto"),
        ("es", "Introduzca un CNPJ válido de 14 dígitos.", "Producto"),
    ],
)
def test_english_model_sources_have_translated_validation_and_labels(language, message, product_label):
    from django.core.exceptions import ValidationError

    from governance.models import Product, validate_cnpj

    with translation.override(language):
        with pytest.raises(ValidationError) as error:
            validate_cnpj("invalid")
        assert error.value.messages == [message]
        assert str(Product._meta.verbose_name) == product_label


def test_dynamic_workspaces_do_not_register_portuguese_resource_aliases():
    from governance.management_views.planning import _PLANNING_CONTENT
    from governance.release_views import RESOURCES
    from work.project_services import RESOURCE_MODELS

    assert {
        "foundation-section",
        "guiding-document",
        "improvement-proposal",
        "action",
    } <= _PLANNING_CONTENT.keys()
    assert (
        not {"secao-base", "documento-direcionador", "proposta-melhoria", "acao"} & _PLANNING_CONTENT.keys()
    )
    assert {"versions", "documents", "stages", "deliveries"} <= RESOURCES.keys()
    assert not {"versoes", "documentos", "etapas", "entregas"} & RESOURCES.keys()
    assert {"calendar", "charter", "stakeholders", "key-results"} <= RESOURCE_MODELS.keys()
    assert not {"calendario", "abertura", "partes-interessadas", "resultados-chave"} & RESOURCE_MODELS.keys()


@pytest.mark.parametrize("language", ["en", "pt-br", "es"])
def test_release_audience_identifier_default_is_always_english(language):
    from governance.release_api import DestinationFilterSerializer
    from governance.release_models import DeploymentTarget

    with translation.override(language):
        assert DeploymentTarget().audience == "General"
        filters = DestinationFilterSerializer(data={})
        assert filters.is_valid(), filters.errors
        assert filters.validated_data["audience"] == "General"
