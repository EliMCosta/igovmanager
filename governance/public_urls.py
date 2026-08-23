from django.urls import path

from governance import public_views

app_name = "public"

urlpatterns = [
    path("", public_views.home, name="home"),
    path("servicos/", public_views.services, name="services"),
    path("servicos/<slug:slug>/", public_views.service_detail, name="service-detail"),
    path("processos/", public_views.processes, name="processes"),
    path("processos/<slug:slug>/", public_views.process_detail, name="process-detail"),
    path("fornecedores/", public_views.suppliers, name="suppliers"),
    path("fornecedores/<slug:slug>/", public_views.supplier_detail, name="supplier-detail"),
    path("contratos/", public_views.contracts, name="contracts"),
    path("contratos-publicados.csv", public_views.contracts_csv, name="contracts-csv"),
    path("contratos/<slug:slug>/", public_views.contract_detail, name="contract-detail"),
    path("normativos/", public_views.normatives, name="normatives"),
    path("normativos/<slug:slug>/", public_views.normative_detail, name="normative-detail"),
    path(
        "normativos/<slug:slug>/download/",
        public_views.normative_download,
        name="normative-download",
    ),
    path("indicadores/", public_views.indicators, name="indicators"),
    path("indicadores/<slug:slug>/", public_views.indicator_detail, name="indicator-detail"),
    path("governanca/<slug:slug>/", public_views.page_detail, name="page-detail"),
]
