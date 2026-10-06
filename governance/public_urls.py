from django.urls import path

from governance import public_views

app_name = "public"

urlpatterns = [
    path("", public_views.home, name="home"),
    path("services/", public_views.services, name="services"),
    path("services/<slug:slug>/", public_views.service_detail, name="service-detail"),
    path("processes/", public_views.processes, name="processes"),
    path("processes/<slug:slug>/", public_views.process_detail, name="process-detail"),
    path("suppliers/", public_views.suppliers, name="suppliers"),
    path("suppliers/<slug:slug>/", public_views.supplier_detail, name="supplier-detail"),
    path("contracts/", public_views.contracts, name="contracts"),
    path("published-contracts.csv", public_views.contracts_csv, name="contracts-csv"),
    path("open-data/<str:resource>.<str:extension>", public_views.open_data, name="open-data"),
    path("accessibility/", public_views.accessibility, name="accessibility"),
    path("contracts/<slug:slug>/", public_views.contract_detail, name="contract-detail"),
    path(
        "guiding-documents/",
        public_views.guiding_documents,
        name="guiding-documents",
    ),
    path(
        "guiding-documents/<slug:slug>/",
        public_views.guiding_document_detail,
        name="guiding-document-detail",
    ),
    path(
        "guiding-documents/<slug:slug>/download/",
        public_views.guiding_document_download,
        name="guiding-document-download",
    ),
    path("indicators/", public_views.indicators, name="indicators"),
    path("indicators/<slug:slug>/", public_views.indicator_detail, name="indicator-detail"),
    path("planning/", public_views.planning, name="planning"),
    path("planning/<slug:slug>/", public_views.planning_detail, name="planning-detail"),
    path(
        "planning/<slug:slug>/download/",
        public_views.planning_download,
        name="planning-download",
    ),
    path("governance/", public_views.pages, name="pages"),
    path("governance/<slug:slug>/", public_views.page_detail, name="page-detail"),
]
