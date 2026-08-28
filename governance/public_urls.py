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
    path(
        "documentos-direcionadores/",
        public_views.guiding_documents,
        name="guiding-documents",
    ),
    path(
        "documentos-direcionadores/<slug:slug>/",
        public_views.guiding_document_detail,
        name="guiding-document-detail",
    ),
    path(
        "documentos-direcionadores/<slug:slug>/download/",
        public_views.guiding_document_download,
        name="guiding-document-download",
    ),
    path("indicadores/", public_views.indicators, name="indicators"),
    path("indicadores/<slug:slug>/", public_views.indicator_detail, name="indicator-detail"),
    path("planejamento/", public_views.planning, name="planning"),
    path("planejamento/<slug:slug>/", public_views.planning_detail, name="planning-detail"),
    path(
        "planejamento/<slug:slug>/download/",
        public_views.planning_download,
        name="planning-download",
    ),
    path("governanca/<slug:slug>/", public_views.page_detail, name="page-detail"),
]
