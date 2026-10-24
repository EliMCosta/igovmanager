"""Canonical paths are independent of the user's interface language."""

import re
from uuid import UUID

import pytest
from django.urls import Resolver404, URLResolver, get_resolver, resolve, reverse
from django.urls.converters import IntConverter, UUIDConverter
from django.utils import translation

from core.models import OrganizationUnit, Role
from tests.support.client import without_analysis, without_analysis_html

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
        ("management:index", {}, "/manage/"),
        ("management:governance-overview", {}, "/manage/governance/overview/"),
        ("management:task-list", {}, "/manage/tasks/"),
        ("management:help", {}, "/manage/help/"),
        ("management:notification-list", {}, "/manage/notifications/"),
        ("management:unit-scope-select", {}, "/manage/scope/unit/"),
        ("management:guiding-document-list", {}, "/manage/governance/guiding-documents/"),
        ("management:planning-list", {}, "/manage/management/strategy/"),
        ("management:decision-list", {}, "/manage/governance/decisions/"),
        ("management:organization", {}, "/manage/governance/organization/"),
        ("management:architecture", {}, "/manage/governance/architecture/"),
        ("management:service-management", {}, "/manage/management/service-management/"),
        ("management:risk-list", {}, "/manage/management/risks/"),
        ("management:indicator-list", {}, "/manage/management/indicators/"),
        ("management:change-list", {}, "/manage/management/changes/"),
        ("management:continuity-list", {}, "/manage/management/continuity/"),
        ("management:supplier-evaluation-list", {}, "/manage/management/suppliers/assessments/"),
        ("management:topology", {}, "/manage/management/topology/"),
        ("management:finance", {}, "/manage/management/finance/"),
        ("management:finance-appropriation-list", {}, "/manage/management/finance/appropriations/"),
        ("management:finance-entry-list", {}, "/manage/management/finance/entries/"),
        ("management:finance-accrual", {}, "/manage/management/finance/accrual/"),
        ("management:finance-cash", {}, "/manage/management/finance/cash/"),
        ("management:finance-carryover", {}, "/manage/management/finance/carried-over/"),
        ("compliance:program-list", {}, "/manage/management/compliance/programs/"),
        ("management:project-list", {}, "/manage/portfolio/projects/"),
        ("management:ppm-dashboard", {}, "/manage/portfolio/portfolio-management/"),
        ("management:process-list", {}, "/manage/portfolio/processes/"),
        ("management:product-list", {}, "/manage/portfolio/products/"),
        ("management:application-list", {}, "/manage/portfolio/applications/"),
        ("management:configuration-item-list", {}, "/manage/portfolio/configuration-items/"),
        ("management:supplier-list", {}, "/manage/portfolio/suppliers/"),
        ("management:contract-list", {}, "/manage/portfolio/contracts/"),
        ("management:publication-list", {}, "/manage/operation/publications/"),
        ("management:page-list", {}, "/manage/operation/pages/"),
        ("management:import-list", {}, "/manage/operation/imports/"),
        ("management:export-list", {}, "/manage/operation/exports/"),
        ("management:job-list", {}, "/manage/operation/queue/"),
        ("management:audit-list", {}, "/manage/operation/audit/"),
        ("management:settings-overview", {}, "/manage/settings/"),
        (
            "management:planning-benefit-review",
            {"pk": PK},
            f"/manage/management/planning/benefits/{PK}/review/",
        ),
        ("management:planning-portfolio", {"pk": PK}, f"/manage/management/planning/plans/{PK}/portfolio/"),
        ("management:export-create", {"format": "CSV"}, "/manage/operation/exports/create/CSV/"),
        ("management:bpm-cycle", {"pk": PK}, f"/manage/portfolio/process-cycles/{PK}/"),
        ("management:bpm-model", {"pk": PK}, f"/manage/portfolio/process-models/{PK}/"),
        ("management:service-create", {}, "/manage/portfolio/services/create/"),
        (
            "management:project-workspace",
            {"pk": PK, "tab": "work"},
            f"/manage/portfolio/projects/{PK}/views/work/",
        ),
        ("management:release-workspace", {"kind": "stages"}, "/manage/management/releases/catalog/stages/"),
        ("compliance:assessment-list", {}, "/manage/management/compliance/assessments/"),
        ("public:services", {}, "/services/"),
        ("public:contracts-csv", {}, "/published-contracts.csv"),
        ("public:service-detail", {"slug": "citizen-service"}, "/services/citizen-service/"),
        ("service-list", {}, "/api/v1/portfolio/services/"),
        ("task-list", {}, "/api/v1/tasks/"),
        ("task-pool-policy-list", {}, "/api/v1/tasks/pool-policies/"),
        ("project-list", {}, "/api/v1/portfolio/projects/"),
        ("architecture-elements-list", {}, "/api/v1/governance/architecture/elements/"),
        ("planning-solution-assessments-list", {}, "/api/v1/management/planning/solution-assessments/"),
        ("versions-list", {}, "/api/v1/management/releases/versions/"),
        ("api-root", {}, "/api/v1/"),
        ("integrations:glpiconnection-list", {}, "/api/v1/settings/integrations/glpi/"),
        ("integrations:glpi-webhook", {"connection_id": PK}, f"/api/v1/integrations/glpi/{PK}/webhook"),
        ("compliance-assessment-list", {}, "/api/v1/management/compliance/assessments/"),
    ],
)
def test_canonical_paths_in_every_language(language, name, kwargs, expected):
    with translation.override(language):
        assert reverse(name, kwargs=kwargs) == expected
        assert resolve(expected).view_name == name


@pytest.mark.parametrize(
    "path",
    [
        "/management/",
        "/management/tasks/",
        "/management/governance/guiding-documents/",
        "/management/compliance/programs/",
        f"/management/projects/{PK}/edit/",
        "/manage/governance/",
        "/manage/management/",
        "/manage/portfolio/",
        "/manage/operation/",
        "/manage/compliance/programs/",
        "/manage/governance/risks/",
        "/manage/governance/strategy/",
        f"/manage/governance/strategy/plans/{PK}/",
        f"/manage/governance/planning/cycles/{PK}/",
        "/api/v1/governance/planning/",
        "/api/v1/governance/planning/plans/",
        "/api/v1/governance/strategy/ict-objectives/",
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
        f"/api/v1/management/compliance/assessments/{PK}/aprovar/",
        f"/api/v1/portfolio/projects/{PK}/calendario/",
    ],
)
def test_obsolete_fixed_routes_are_not_registered(path):
    with pytest.raises(Resolver404):
        resolve(path)


@pytest.mark.django_db
@pytest.mark.parametrize("method", ["get", "head"])
def test_manage_entry_redirects_to_tasks(client, user_factory, method):
    client.force_login(user_factory(role=Role.PROJECT_MANAGER))
    response = getattr(client, method)("/manage/?tab=planning&filter=a%2Bb&filter=c")
    assert response.status_code == 302
    assert without_analysis(response.url) == "/manage/tasks/"


@pytest.mark.django_db
def test_manage_entry_requires_login_and_rejects_writes(client, user_factory):
    response = client.get("/manage/?tab=planning")
    assert response.status_code == 302
    assert without_analysis(response.url) == "/account/login/?next=/manage/%3Ftab%3Dplanning"
    client.force_login(user_factory())
    for method in ("post", "put", "patch", "delete"):
        assert getattr(client, method)("/manage/").status_code == 405


@pytest.mark.django_db
@pytest.mark.parametrize("path", ["/manage", "/manage/governance/overview", "/manage/tasks"])
def test_manage_canonical_slashes(client, path):
    response = client.get(path)
    assert response.status_code == 301
    assert without_analysis(response.url) == path + "/"


@pytest.mark.django_db
@pytest.mark.parametrize("path", ["/management/", "/management/tasks/", "/management/compliance/programs/"])
def test_removed_management_urls_do_not_redirect_or_accept_writes(client, user_factory, path):
    client.force_login(user_factory())
    for method in ("get", "post"):
        assert getattr(client, method)(path).status_code == 404


@pytest.mark.django_db
def test_unknown_manage_page_keeps_the_management_shell(client, user_factory):
    OrganizationUnit.objects.create(code="TIC", name="Technology")
    OrganizationUnit.objects.create(code="ADM", name="Administration")
    client.force_login(user_factory())
    response = client.get("/manage/does-not-exist/", follow=True)
    assert response.status_code == 404
    assert "management/not_found.html" in [template.name for template in response.templates]
    # The scope control still names the session scope instead of an empty label.
    assert "<strong>All units in my scope</strong>" in response.content.decode()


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
            # A choice converter ("approve|return") takes one of its alternatives.
            else converter.regex.split("|")[0]
            if "|" in converter.regex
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
    expected = {
        key: entry.pattern.converters[key].to_python(value)
        if key in getattr(entry.pattern, "converters", {})
        else value
        for key, value in kwargs.items()
    }
    assert match.kwargs == expected


@pytest.mark.parametrize(
    ("path", "action"),
    [
        (f"/api/v1/management/risks/{PK}/add-mitigation/", "add_mitigation"),
        (f"/api/v1/management/grc-reports/{PK}/new-version/", "new_version"),
        (f"/api/v1/management/compliance/assessments/{PK}/approve/", "approve"),
        (f"/api/v1/management/compliance/assessments/{PK}/return/", "return_item"),
        (f"/api/v1/portfolio/projects/{PK}/calendar/", "calendar_records"),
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
    body = without_analysis_html(response.content.decode())
    assert re.search(r'<html[^>]+lang="' + language + '"', body)
    assert "/conta/" not in body


@pytest.mark.parametrize(
    ("language", "message", "product_label"),
    [
        ("en", "Select the country issuing the tax identifier.", "Product"),
        ("pt-br", "Selecione o país que emite o identificador fiscal.", "Produto"),
        ("es", "Seleccione el país emisor del identificador fiscal.", "Producto"),
    ],
)
def test_english_model_sources_have_translated_validation_and_labels(language, message, product_label):
    from django.core.exceptions import ValidationError

    from core.localization import validate_tax_identity
    from governance.models import Product

    with translation.override(language):
        with pytest.raises(ValidationError) as error:
            validate_tax_identity("123", "")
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
    assert {"calendar", "charter", "stakeholders", "risks"} <= RESOURCE_MODELS.keys()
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


@pytest.mark.parametrize(
    ("name", "entry"),
    [(name, entry) for name, entry in html_routes() if name.startswith("management:architecture")],
)
def test_all_architecture_pages_belong_to_governance(name, entry):
    kwargs = {
        parameter: PK if isinstance(converter, UUIDConverter) else "elements"
        for parameter, converter in entry.pattern.converters.items()
    }
    path = reverse(name, kwargs=kwargs)
    assert path.startswith("/manage/governance/architecture/")
    with pytest.raises(Resolver404):
        resolve(path.replace("/manage/governance/", "/manage/management/", 1))


@pytest.mark.parametrize(
    ("name", "entry"),
    [(name, entry) for name, entry in api_routes() if name.startswith("architecture-")],
)
def test_all_architecture_api_actions_belong_to_governance(name, entry):
    kwargs = {
        parameter: "json" if parameter == "format" else str(PK)
        for parameter in entry.pattern.regex.groupindex
    }
    path = reverse(name, kwargs=kwargs)
    assert path.startswith("/api/v1/governance/architecture/")
    with pytest.raises(Resolver404):
        resolve(path.replace("/api/v1/governance/", "/api/v1/management/", 1))
