from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace
from uuid import uuid4

import pytest
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import DatabaseError, connection, transaction
from django.urls import reverse
from django.utils import timezone

from core.models import AccessRole, AuditEvent, Capability, Notification, Role, RoleAssignment
from governance.models import (
    Contract,
    ContractInstrument,
    GuidingDocument,
    GuidingDocumentVisibility,
    IndicatorDirection,
    IndicatorMeasurement,
    IndicatorPeriodicity,
    InstitutionalPage,
    InstrumentType,
    PerformanceIndicator,
    Publication,
    PublicationResource,
    PublicationState,
    PublishedSnapshot,
    ReferenceValue,
    ReferenceValueKind,
    Service,
    ServiceType,
    Supplier,
)
from governance.services.guiding_documents import (
    approve_revision as approve_guiding_document_revision,
)
from governance.services.guiding_documents import (
    submit_revision as submit_guiding_document_revision,
)
from governance.services.oversight import approve_measurement, submit_measurement
from governance.services.publication import (
    approve,
    can_prepare_resource,
    prepare_draft,
    publication_unit_ids,
    resource_payload,
    return_for_revision,
    scoped_publications,
    submit_for_review,
    withdraw,
)
from tests.support.grc_governance import _catalog as _catalog
from tests.support.grc_governance import _draft_revision as _draft_revision
from tests.support.planning_helpers import plan_execution as plan_execution


@pytest.mark.postgres
@pytest.mark.django_db
@pytest.mark.parametrize("field", ["slug", "title", "search_text"])
def test_postgresql_protects_published_metadata(contract, unit, user_factory, field):
    if connection.vendor != "postgresql":
        pytest.skip("Database trigger regression requires PostgreSQL.")
    editor = user_factory(role=Role.EDITOR, unit=unit)
    publisher = user_factory(role=Role.PUBLISHER, unit=unit)
    publication = prepare_draft(contract, editor)
    submit_for_review(publication, editor, publisher)
    snapshot = approve(publication, publisher)
    original = getattr(snapshot, field)
    with pytest.raises(DatabaseError, match="immutable"), transaction.atomic():
        PublishedSnapshot.objects.filter(pk=snapshot.pk).update(**{field: "tampered"})
    snapshot.refresh_from_db()
    assert getattr(snapshot, field) == original


@pytest.fixture
def contract(unit):
    supplier = Supplier.objects.create(
        legal_name="Empresa Pública", tax_id="11222333000181", tax_country="BR"
    )
    contract = Contract.objects.create(
        number="42",
        year=2026,
        object="Operação de infraestrutura",
        supplier=supplier,
        unit=unit,
        procurement_process="SEI-RESTRITO-123",
        payment_process="SEI-PAGAMENTO-456",
        notes="SEGREDO INTERNO",
    )
    ContractInstrument.objects.create(
        contract=contract,
        instrument_type=InstrumentType.ORIGINAL,
        start_date=timezone.localdate(),
        end_date=timezone.localdate() + timedelta(days=180),
        value=Decimal("1000.00"),
    )
    contract.refresh_from_db()
    return contract


@pytest.mark.django_db
def test_publication_unit_ids_batches_resources_by_type(
    unit,
    user_factory,
    django_assert_num_queries,
):
    editor = user_factory(role=Role.EDITOR, unit=unit)
    services = [
        Service.objects.create(
            name=f"Serviço publicado {index}",
            service_type=ServiceType.TECHNICAL,
            description="Serviço técnico",
            unit=unit,
        )
        for index in range(2)
    ]
    publications = [prepare_draft(service, editor) for service in services]

    with django_assert_num_queries(1):
        resolved = publication_unit_ids(publications)

    assert resolved == {publication.pk: str(unit.pk) for publication in publications}


@pytest.mark.django_db
def test_deactivated_global_role_does_not_expose_publication_drafts(user_factory):
    user = user_factory(role=None)
    role = AccessRole.objects.create(code="DISABLED_GLOBAL", name="Papel global desativado")
    RoleAssignment.objects.create(user=user, role=role, unit=None)
    publication = Publication.objects.create(
        resource_type=PublicationResource.SERVICE,
        slug="private-draft",
        title="Rascunho restrito",
        draft_payload={"internal": "conteúdo ainda não publicado"},
        created_by=user,
        updated_by=user,
    )

    role.active = False
    role.save(update_fields=["active", "updated_at"])

    assert not scoped_publications(user).filter(pk=publication.pk).exists()


@pytest.mark.django_db
def test_editor_cannot_approve_own_draft_and_snapshot_is_whitelisted(contract, unit, user_factory):
    editor = user_factory(role=Role.EDITOR, unit=unit)
    self_approval_role = AccessRole.objects.create(
        code="SELF_APPROVAL_FLOW_TEST",
        name="Aprovador editorial para validar autoria distinta",
    )
    self_approval_role.capabilities.add(
        *Capability.objects.filter(
            code__in={
                "publication.content.read",
                "publication.content.review",
                "publication.content.approve",
                "publication.content.publish",
            }
        )
    )
    RoleAssignment.objects.create(user=editor, role=self_approval_role, unit=unit)
    publisher = user_factory(role=Role.PUBLISHER, unit=unit)
    publication = prepare_draft(contract, editor)
    submit_for_review(publication, editor, publisher)
    with pytest.raises(ValidationError):
        approve(publication, editor)
    snapshot = approve(publication, publisher)
    assert set(snapshot.payload) == {
        "number",
        "object",
        "supplier",
        "supplier_cnpj",
        "supplier_tax_country",
        "start_date",
        "end_date",
        "current_value",
        "status",
        "renewal_state",
    }
    assert "SEI-RESTRITO" not in str(snapshot.payload)
    with pytest.raises(ValidationError):
        snapshot.delete()


@pytest.mark.django_db
def test_proxy_submission_keeps_draft_editor_out_of_review(contract, unit, user_factory):
    editor = user_factory(role=Role.EDITOR, unit=unit)
    reviewer_role = AccessRole.objects.create(code="PROXY_EDITOR_REVIEWER", name="Proxy editor reviewer")
    reviewer_role.capabilities.add(
        *Capability.objects.filter(
            code__in={
                "publication.content.read",
                "publication.content.review",
                "publication.content.approve",
                "publication.content.publish",
            }
        )
    )
    RoleAssignment.objects.create(user=editor, role=reviewer_role, unit=unit)
    submitter = user_factory(role=None)
    submitter_role = AccessRole.objects.create(code="PROXY_SUBMITTER", name="Proxy submitter")
    submitter_role.capabilities.add(
        *Capability.objects.filter(
            code__in={
                "publication.content.read",
                "publication.content.update",
                "publication.content.reassign",
            }
        )
    )
    RoleAssignment.objects.create(user=submitter, role=submitter_role, unit=unit)
    publisher = user_factory(role=Role.PUBLISHER, unit=unit)
    publication = prepare_draft(contract, editor)
    with pytest.raises(ValidationError):
        submit_for_review(publication, submitter, editor)
    submit_for_review(publication, submitter, publisher)
    Publication.objects.filter(pk=publication.pk).update(reviewer=editor)
    with pytest.raises(ValidationError):
        approve(publication, editor)
    assert not publication.snapshots.exists()


@pytest.mark.django_db
def test_old_snapshot_remains_public_and_can_be_withdrawn_during_a_new_draft(
    client, contract, unit, user_factory
):
    editor = user_factory(role=Role.EDITOR, unit=unit)
    publisher = user_factory(role=Role.PUBLISHER, unit=unit)
    publication = prepare_draft(contract, editor)
    submit_for_review(publication, editor, publisher)
    snapshot = approve(publication, publisher)
    url = publication.get_absolute_url()
    original = client.get(url)
    assert original.status_code == 200
    assert b"SEI-RESTRITO" not in original.content
    contract.object = "Objeto operacional alterado"
    contract.save()
    publication = prepare_draft(contract, editor)
    publication.refresh_from_db()
    assert publication.state == PublicationState.DRAFT
    still_public = client.get(url)
    assert b"Objeto operacional alterado" not in still_public.content
    assert still_public["Cache-Control"].startswith("public")
    client.force_login(editor)
    private = client.get(url)
    assert private["Cache-Control"] == "private, no-store"

    client.force_login(publisher)
    withdrawal_url = reverse("management:publication-withdraw", args=[publication.pk])
    management_page = client.get(
        reverse("management:publication-detail", args=[publication.pk])
    ).content.decode()
    assert withdrawal_url in management_page
    response = client.post(withdrawal_url, {"reason": "Retirada preventiva urgente."})
    assert response.status_code == 302
    publication.refresh_from_db()
    snapshot.refresh_from_db()
    assert publication.state == PublicationState.WITHDRAWN
    assert snapshot.withdrawn_at is not None
    assert client.get(url).status_code == 404


@pytest.mark.django_db
def test_public_contract_csv_contains_only_snapshot_data(client, contract, unit, user_factory):
    editor = user_factory(role=Role.EDITOR, unit=unit)
    publisher = user_factory(role=Role.PUBLISHER, unit=unit)
    publication = prepare_draft(contract, editor)
    submit_for_review(publication, editor, publisher)
    approve(publication, publisher)
    response = client.get(reverse("public:contracts-csv"))
    text = b"".join(response.streaming_content).decode("utf-8-sig")
    assert response.status_code == 200
    assert "42/2026" in text
    assert "SEI-RESTRITO" not in text
    assert "SEGREDO INTERNO" not in text
    assert client.get(reverse("public:contracts-csv") + "?ignored=1").status_code == 400


@pytest.mark.django_db
def test_institutional_page_uses_same_approval_flow(client, user_factory):
    editor = user_factory(role=Role.EDITOR)
    publisher = user_factory(role=Role.PUBLISHER)
    page = InstitutionalPage.objects.create(
        title="Estrutura de governança",
        slug="estrutura",
        summary="Como as decisões são tomadas.",
        body="Conteúdo institucional aprovado.",
    )
    publication = prepare_draft(page, editor)
    submit_for_review(publication, editor, publisher)
    approve(publication, publisher)
    response = client.get("/governance/estrutura/")
    assert response.status_code == 200
    assert "Conteúdo institucional aprovado" in response.content.decode()


@pytest.mark.django_db
def test_publication_workflow_forms_include_csrf_token(client, user_factory):
    editor = user_factory(role=Role.EDITOR)
    page = InstitutionalPage.objects.create(
        title="Página com fluxo protegido",
        slug="pagina-fluxo-protegido",
        summary="Valida a proteção do formulário editorial.",
        body="Conteúdo do formulário editorial.",
    )
    publication = prepare_draft(page, editor)
    client.force_login(editor)

    response = client.get(reverse("management:publication-detail", args=[publication.pk]))

    assert response.status_code == 200
    assert reverse("management:publication-submit", args=[publication.pk]) in response.content.decode()
    assert b'name="csrfmiddlewaretoken"' in response.content


@pytest.mark.django_db
def test_publisher_from_another_unit_cannot_approve(contract, unit, other_unit, user_factory):
    editor = user_factory(role=Role.EDITOR, unit=unit)
    publisher = user_factory(role=Role.PUBLISHER, unit=unit)
    wrong_publisher = user_factory(role=Role.PUBLISHER, unit=other_unit)
    publication = prepare_draft(contract, editor)
    submit_for_review(publication, editor, publisher)
    with pytest.raises(PermissionDenied):
        approve(publication, wrong_publisher)


@pytest.mark.django_db
def test_preparing_existing_resource_does_not_cancel_assigned_publication_review(
    contract,
    unit,
    user_factory,
):
    editor = user_factory(role=Role.EDITOR, unit=unit)
    other_editor = user_factory(role=Role.EDITOR, unit=unit)
    publisher = user_factory(role=Role.PUBLISHER, unit=unit)
    publication = prepare_draft(contract, editor)
    submit_for_review(publication, editor, publisher)

    with pytest.raises(ValidationError, match="está em revisão"):
        prepare_draft(contract, other_editor)

    publication.refresh_from_db()
    assert publication.state == PublicationState.REVIEW
    assert publication.updated_by == editor
    assert publication.reviewer == publisher
    assert publication.submitted_by == editor


@pytest.mark.django_db
def test_scoped_editor_cannot_replace_another_editors_active_draft(contract, unit, user_factory):
    editor = user_factory(role=Role.EDITOR, unit=unit)
    other_editor = user_factory(role=Role.EDITOR, unit=unit)
    publication = prepare_draft(contract, editor)

    with pytest.raises(PermissionDenied, match="editor atual"):
        prepare_draft(contract, other_editor)

    publication.refresh_from_db()
    assert publication.updated_by == editor


@pytest.mark.django_db
def test_public_routes_and_titles_come_from_the_approved_snapshot(client, contract, unit, user_factory):
    editor = user_factory(role=Role.EDITOR, unit=unit)
    publisher = user_factory(role=Role.PUBLISHER, unit=unit)
    publication = prepare_draft(contract, editor)
    publication.title = "Título aprovado"
    publication.save(update_fields=["title", "updated_at"])
    submit_for_review(publication, editor, publisher)
    snapshot = approve(publication, publisher)
    approved_url = snapshot.get_absolute_url()

    publication.title = "Título ainda não aprovado"
    publication.slug = "rota-ainda-nao-aprovada"
    publication.save(update_fields=["title", "slug", "updated_at"])

    approved = client.get(approved_url)
    assert approved.status_code == 200
    assert "Título aprovado" in approved.content.decode()
    assert "Título ainda não aprovado" not in approved.content.decode()
    assert client.get("/contracts/rota-ainda-nao-aprovada/").status_code == 404


@pytest.mark.django_db
def test_withdrawal_advances_public_last_modified_validator(
    client, contract, unit, user_factory, monkeypatch
):
    editor = user_factory(role=Role.EDITOR, unit=unit)
    publisher = user_factory(role=Role.PUBLISHER, unit=unit)
    publication = prepare_draft(contract, editor)
    submit_for_review(publication, editor, publisher)
    now = timezone.now()
    with monkeypatch.context() as clock:
        clock.setattr(timezone, "now", lambda: now - timedelta(days=1))
        clock.setattr(
            PublishedSnapshot._meta.get_field("published_at"),
            "get_default",
            lambda: now - timedelta(days=1),
        )
        approve(publication, publisher)
    before = client.get(reverse("public:contracts"))["ETag"]

    withdraw(publication, publisher, reason="Retirada imediata")
    after = client.get(reverse("public:contracts"))["ETag"]

    assert after != before


@pytest.mark.django_db
def test_publication_source_picker_lists_only_eligible_scoped_sources_and_protects_review(
    client, unit, other_unit, user_factory
):
    editor = user_factory(role=Role.EDITOR, unit=unit)
    publisher = user_factory(role=Role.PUBLISHER, unit=unit)
    review_source = Service.objects.create(
        name="Serviço já em revisão",
        service_type=ServiceType.BUSINESS,
        description="Fonte editorial em revisão.",
        unit=unit,
    )
    available_source = Service.objects.create(
        name="Serviço pronto para preparar",
        service_type=ServiceType.TECHNICAL,
        description="Fonte editorial elegível.",
        unit=unit,
    )
    Service.objects.create(
        name="Serviço fora do escopo editorial",
        service_type=ServiceType.TECHNICAL,
        description="Não deve aparecer.",
        unit=other_unit,
    )
    InstitutionalPage.objects.create(
        title="Página institucional sem escopo global",
        slug="pagina-fora-do-escopo-editorial",
        summary="Não deve aparecer para editor de unidade.",
        body="Conteúdo.",
    )
    publication = prepare_draft(review_source, editor)
    submit_for_review(publication, editor, publisher)
    client.force_login(editor)
    picker_url = reverse("management:publication-source-list")

    response = client.get(picker_url)

    assert response.status_code == 200
    body = response.content.decode()
    assert "Serviço já em revisão" in body
    assert "Serviço pronto para preparar" in body
    assert "Serviço fora do escopo editorial" not in body
    assert "Página institucional sem escopo global" not in body
    assert reverse("management:publication-detail", args=[publication.pk]) in body
    assert (
        reverse(
            "management:publication-prepare",
            args=[PublicationResource.SERVICE, review_source.pk],
        )
        not in body
    )
    prepare_url = reverse(
        "management:publication-prepare",
        args=[PublicationResource.SERVICE, available_source.pk],
    )
    assert prepare_url in body
    assert 'name="csrfmiddlewaretoken"' in body
    for _value, label in PublicationResource.choices:
        assert str(label) in body

    filtered = client.get(
        picker_url,
        {
            "q": "pronto para preparar",
            "type": PublicationResource.SERVICE,
            "unit": str(unit.pk),
        },
    )
    assert [item["resource_id"] for item in filtered.context["page"]] == [available_source.pk]

    prepared = client.post(prepare_url)
    assert prepared.status_code == 302
    assert Publication.objects.filter(
        resource_type=PublicationResource.SERVICE,
        resource_id=available_source.pk,
    ).exists()


@pytest.mark.django_db
def test_only_current_editor_can_edit_returned_publication(
    client,
    contract,
    unit,
    user_factory,
):
    editor = user_factory(role=Role.EDITOR, unit=unit)
    other_editor = user_factory(role=Role.EDITOR, unit=unit)
    publisher = user_factory(role=Role.PUBLISHER, unit=unit)
    administrator = user_factory(role=Role.ADMIN)
    publication = prepare_draft(contract, editor)
    submit_for_review(publication, editor, publisher)
    return_for_revision(publication, publisher, reason="Ajustar o título editorial.")
    detail_url = reverse("management:publication-detail", args=[publication.pk])

    client.force_login(other_editor)
    rejected = client.post(detail_url, {"title": "Título tomado por outro editor"})

    assert rejected.status_code == 403
    publication.refresh_from_db()
    assert publication.title != "Título tomado por outro editor"
    assert publication.updated_by == editor

    client.force_login(administrator)
    rejected_admin = client.post(detail_url, {"title": "Título corrigido pelo administrador"})

    assert rejected_admin.status_code in {403, 404}
    publication.refresh_from_db()
    assert publication.title != "Título corrigido pelo administrador"
    assert publication.updated_by == editor


@pytest.mark.django_db
def test_indicator_publication_is_refused_on_management_side(unit, user_factory):
    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    measurement_reviewer = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    editor = user_factory(role=Role.EDITOR, unit=unit)
    service = Service.objects.create(
        name="Portal de serviços",
        service_type=ServiceType.BUSINESS,
        description="Serviço público digital",
        unit=unit,
    )
    indicator = PerformanceIndicator.objects.create(
        code="SAT-PORTAL",
        name="Satisfação do portal",
        description="Percentual de usuários satisfeitos.",
        unit=unit,
        owner=owner,
        service=service,
        management_level="OPERATIONAL",
        nature="OUTPUT",
        unit_of_measure=ReferenceValue.objects.get(
            kind=ReferenceValueKind.INDICATOR_UNIT,
            code="PERCENT",
        ),
        direction=IndicatorDirection.AT_LEAST,
        target_value=Decimal("90"),
        periodicity=IndicatorPeriodicity.MONTHLY,
        calculation_method="Pesquisa amostral interna.",
    )
    plan_execution(indicator=indicator)
    measurement = IndicatorMeasurement.objects.create(
        indicator=indicator,
        period_start=timezone.localdate() - timedelta(days=60),
        period_end=timezone.localdate() - timedelta(days=31),
        actual_value=Decimal("91.25"),
        measured_by=owner,
    )
    plan_execution(indicator=measurement.indicator)
    submit_measurement(measurement, owner, measurement_reviewer)
    approve_measurement(measurement, measurement_reviewer)

    # Publication is blocked on the management side even with an approved measurement;
    # the enum value is retained only so historical rows keep resolving.
    assert can_prepare_resource(editor, indicator) is False
    with pytest.raises(ValidationError, match="não está mais disponível"):
        resource_payload(indicator)
    with pytest.raises(ValidationError, match="não está mais disponível"):
        prepare_draft(indicator, editor)
    assert Publication.objects.filter(resource_type=PublicationResource.INDICATOR).count() == 0


@pytest.mark.django_db
def test_legacy_indicator_snapshot_is_not_public(client, user_factory):
    editor = user_factory(role=Role.EDITOR)
    publication = Publication.objects.create(
        resource_type=PublicationResource.INDICATOR,
        resource_id=uuid4(),
        slug="indicador-legado-sem-classificacao",
        title="Indicador legado sem classificação",
        state=PublicationState.PUBLISHED,
        draft_payload={},
        created_by=editor,
        updated_by=editor,
    )
    PublishedSnapshot.objects.create(
        publication=publication,
        revision=1,
        slug=publication.slug,
        title=publication.title,
        payload={
            "code": "LEGACY-KPI",
            "name": "Indicador legado sem classificação",
            "description": "Snapshot editorial anterior à classificação.",
            "periodicity": "Mensal",
            "unit_of_measure": "%",
            "direction": "Quanto maior, melhor",
            "target": "90.0000",
            "last_measurement": {
                "period_start": "2026-01-01",
                "period_end": "2026-01-31",
                "value": "91.0000",
                "result": "Meta atendida",
            },
        },
        approved_by=editor,
    )

    unfiltered = client.get(reverse("public:indicators"))
    assert unfiltered.status_code == 404
    assert "Indicador legado sem classificação" not in unfiltered.content.decode()
    filtered = client.get(
        reverse("public:indicators"),
        {"level": "STRATEGIC", "nature": "OUTCOME"},
    )
    assert filtered.status_code == 404
    assert "Indicador legado sem classificação" not in filtered.content.decode()
    detail = client.get(
        reverse("public:indicator-detail", args=[publication.slug]),
        HTTP_IF_NONE_MATCH=f'"{publication.snapshots.get().checksum}"',
    )
    assert detail.status_code == 404
    client.force_login(editor)
    assert client.get(reverse("public:indicators")).status_code == 404
    assert client.head(reverse("public:indicator-detail", args=[publication.slug])).status_code == 404


@pytest.mark.django_db
def test_indicator_publication_is_refused_for_every_unit(
    unit,
    other_unit,
    user_factory,
):
    unit_of_measure = ReferenceValue.objects.get(
        kind=ReferenceValueKind.INDICATOR_UNIT,
        code="PERCENT",
    )

    def build_indicator(target_unit, service_name):
        owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=target_unit)
        editor = user_factory(role=Role.EDITOR, unit=target_unit)
        service = Service.objects.create(
            name=service_name,
            service_type=ServiceType.BUSINESS,
            description="Serviço monitorado.",
            unit=target_unit,
        )
        indicator = PerformanceIndicator.objects.create(
            code="DISP-01",
            name="Disponibilidade mensal",
            description="Disponibilidade consolidada do serviço.",
            unit=target_unit,
            owner=owner,
            service=service,
            management_level="OPERATIONAL",
            nature="OUTPUT",
            unit_of_measure=unit_of_measure,
            direction=IndicatorDirection.AT_LEAST,
            target_value=Decimal("99"),
            periodicity=IndicatorPeriodicity.MONTHLY,
            calculation_method="Média das sondas de disponibilidade.",
        )
        return indicator, editor

    for target_unit, service_name in ((unit, "Portal corporativo"), (other_unit, "Portal administrativo")):
        indicator, editor = build_indicator(target_unit, service_name)
        assert can_prepare_resource(editor, indicator) is False
        with pytest.raises(ValidationError, match="não está mais disponível"):
            prepare_draft(indicator, editor)


@pytest.mark.django_db
def test_legacy_plan_indicators_are_hidden_and_its_pdf_is_blocked(client, user_factory, monkeypatch):
    from governance import public_views

    editor = user_factory(role=Role.EDITOR)
    publication = Publication.objects.create(
        resource_type=PublicationResource.PLAN,
        resource_id=uuid4(),
        slug="plano-com-indicadores-internos",
        title="Plano",
        state=PublicationState.PUBLISHED,
        draft_payload={},
        created_by=editor,
        updated_by=editor,
    )
    content = {"indicators": [{"code": "IND-RESTRITO", "name": "Resultado interno"}]}
    snapshot = PublishedSnapshot.objects.create(
        publication=publication,
        revision=1,
        slug=publication.slug,
        title=publication.title,
        payload={"title": "Plano", "content": content},
        approved_by=editor,
    )
    response = client.get(
        reverse("public:planning-detail", args=[publication.slug]),
        HTTP_IF_NONE_MATCH=f'"{snapshot.checksum}"',
    )
    assert response.status_code == 200
    assert "IND-RESTRITO" not in response.content.decode()
    assert "Resultado interno" not in response.content.decode()
    monkeypatch.setattr(
        public_views,
        "get_object_or_404",
        lambda *args, **kwargs: SimpleNamespace(snapshot={"public": content}),
    )
    download = client.get(reverse("public:planning-download", args=[publication.slug]))
    assert download.status_code == 404


@pytest.mark.django_db
@pytest.mark.locale("en")
def test_public_planning_list_renders_plan_card_without_leaking_template_fragments(client, user_factory):
    # The PLAN card used to splice translated fragments around raw values
    # ("{{ kind }} {% translate '· review' %} {{ revision }}" and a lone
    # "to" between two dates), which cannot be reordered by translators.
    editor = user_factory(role=Role.EDITOR)
    publication = Publication.objects.create(
        resource_type=PublicationResource.PLAN,
        resource_id=uuid4(),
        slug="plano-publico-cartao",
        title="Plano diretor",
        state=PublicationState.PUBLISHED,
        draft_payload={},
        created_by=editor,
        updated_by=editor,
    )
    PublishedSnapshot.objects.create(
        publication=publication,
        revision=1,
        slug=publication.slug,
        title=publication.title,
        payload={
            "code": "TACT-2026",
            "title": "Plano diretor",
            "kind": "TACTICAL",
            "revision": 2,
            "start_date": "2026-01-01",
            "end_date": "2026-12-31",
        },
        approved_by=editor,
    )

    response = client.get(reverse("public:planning"))

    assert response.status_code == 200
    content = response.content.decode()
    # payload.kind stores the raw enum code; the public card now routes it through
    # snapshot_label so it renders as the current-locale display label (this test forces "en").
    assert "IT tactical plan · review 2" in content
    assert "TACT-2026 · duration of" in content
    assert " to " in content


@pytest.mark.django_db
def test_new_english_publication_defaults_preserve_existing_record_slugs(user_factory, unit, contract):
    editor = user_factory(role=Role.EDITOR, unit=unit)
    publication = prepare_draft(contract, editor)
    assert publication.slug.startswith("contract-")
    publication.slug = "contrato-historico-preservado"
    publication.save(update_fields=["slug", "updated_at"])

    refreshed = prepare_draft(contract, editor)

    assert refreshed.pk == publication.pk
    assert refreshed.slug == "contrato-historico-preservado"


@pytest.mark.django_db
def test_guiding_document_approval_notifies_preparer_and_owner_of_outdated_publication(user_factory):
    owner = user_factory(role=Role.GOVERNANCE_MANAGER, username="g2-owner")
    author = user_factory(role=Role.GOVERNANCE_MANAGER, username="g2-author")
    reviewer = user_factory(role=Role.GOVERNANCE_MANAGER, username="g2-reviewer")
    editor = user_factory(role=Role.EDITOR, username="g2-editor")
    publisher = user_factory(role=Role.PUBLISHER, username="g2-publisher")
    release, control = _catalog(author, "g2")
    document = GuidingDocument.objects.create(
        code="POL-G2",
        kind="POLICY",
        owner=owner,
        visibility=GuidingDocumentVisibility.PUBLISHABLE,
    )
    first = _draft_revision(document, release, control, author, title="Política publicada")
    submit_guiding_document_revision(first, author, reviewer)
    approve_guiding_document_revision(first, reviewer)

    publication = prepare_draft(document, editor)
    submit_for_review(publication, editor, publisher)
    approve(publication, publisher)
    publication.refresh_from_db()
    assert publication.state == PublicationState.PUBLISHED

    second = _draft_revision(document, release, control, author, number=2, title="Política revisada")
    submit_guiding_document_revision(second, author, reviewer)
    approve_guiding_document_revision(second, reviewer)

    for recipient in (editor, owner):
        notification = Notification.objects.get(
            dedup_key=f"guiding-publication-outdated:{second.pk}:{recipient.pk}"
        )
        assert notification.recipient == recipient
        assert notification.link == reverse("management:publication-detail", kwargs={"pk": publication.pk})

    publication.refresh_from_db()
    assert publication.state == PublicationState.PUBLISHED
    assert AuditEvent.objects.filter(
        action="WORKFLOW_SOURCE_OUTDATED",
        object_type="governance.publication",
        object_id=str(publication.pk),
    ).exists()


@pytest.mark.django_db
def test_home_contract_count_is_not_capped_by_aggregate_limit(client, unit, user_factory, monkeypatch):
    from governance import public_views

    monkeypatch.setattr(public_views, "PUBLIC_AGGREGATE_MAX_ITEMS", 1)
    supplier = Supplier.objects.create(
        legal_name="Empresa Pública", tax_id="11222333000181", tax_country="BR"
    )
    editor = user_factory(role=Role.EDITOR, unit=unit)
    publisher = user_factory(role=Role.PUBLISHER, unit=unit)
    for number in ("11", "12", "13"):
        contract = Contract.objects.create(
            number=number,
            year=2026,
            object="Sustentação de serviços digitais",
            supplier=supplier,
            unit=unit,
        )
        publication = prepare_draft(contract, editor)
        submit_for_review(publication, editor, publisher)
        approve(publication, publisher)

    response = client.get(reverse("public:home"))

    assert response.status_code == 200
    assert response.context["counts"]["contracts"] == 3


@pytest.mark.django_db
@pytest.mark.locale("en")
def test_publication_detail_shows_portal_link_only_once_published(client, contract, unit, user_factory):
    editor = user_factory(role=Role.EDITOR, unit=unit)
    publisher = user_factory(role=Role.PUBLISHER, unit=unit)
    publication = prepare_draft(contract, editor)
    client.force_login(publisher)

    before = client.get(reverse("management:publication-detail", args=[publication.pk]))
    assert "View on portal" not in before.content.decode()

    submit_for_review(publication, editor, publisher)
    snapshot = approve(publication, publisher)

    after = client.get(reverse("management:publication-detail", args=[publication.pk]))
    body = after.content.decode()
    assert snapshot.public_url == reverse("public:contract-detail", kwargs={"slug": snapshot.slug})
    assert snapshot.public_url in body
    assert "View on portal" in body


@pytest.mark.django_db
def test_resource_list_paginates_full_unfiltered_count_beyond_cap(client, user_factory, monkeypatch):
    from governance import public_views

    monkeypatch.setattr(public_views, "PUBLIC_SEARCH_MAX_RESULTS", 2)
    editor = user_factory(role=Role.EDITOR)
    for index in range(5):
        publication = Publication.objects.create(
            resource_type=PublicationResource.SERVICE,
            resource_id=uuid4(),
            slug=f"servico-alcance-{index}",
            title=f"Serviço {index}",
            state=PublicationState.PUBLISHED,
            draft_payload={},
            created_by=editor,
            updated_by=editor,
        )
        PublishedSnapshot.objects.create(
            publication=publication,
            revision=1,
            slug=publication.slug,
            title=publication.title,
            payload={"name": f"Serviço {index}", "description": "Descrição", "service_type": "TECHNICAL"},
            approved_by=editor,
        )

    response = client.get(reverse("public:services"))

    assert response.status_code == 200
    assert response.context["page"].paginator.count == 5


@pytest.mark.django_db
def test_resource_list_invalid_query_renders_list_template_with_message(client):
    response = client.get(reverse("public:services"), {"q": "x" * 101})

    assert response.status_code == 400
    body = response.content.decode()
    assert "A pesquisa não pode exceder 100 caracteres." in body
    # The full list page (nav/search form/empty state) still renders, not a bare text response.
    assert "catalog-toolbar" in body


@pytest.mark.django_db
def test_public_pages_menu_lists_published_and_hides_withdrawn(client, user_factory):
    editor = user_factory(role=Role.EDITOR)
    publisher = user_factory(role=Role.PUBLISHER)
    visible_page = InstitutionalPage.objects.create(
        title="Página visível no rodapé",
        slug="pagina-visivel-rodape",
        summary="Resumo",
        body="Conteúdo",
    )
    hidden_page = InstitutionalPage.objects.create(
        title="Página retirada do rodapé",
        slug="pagina-retirada-rodape",
        summary="Resumo",
        body="Conteúdo",
    )
    visible_publication = prepare_draft(visible_page, editor)
    submit_for_review(visible_publication, editor, publisher)
    approve(visible_publication, publisher)
    hidden_publication = prepare_draft(hidden_page, editor)
    submit_for_review(hidden_publication, editor, publisher)
    approve(hidden_publication, publisher)
    withdraw(hidden_publication, publisher, reason="Conteúdo desatualizado")

    response = client.get(reverse("public:home"))

    body = response.content.decode()
    assert "Página visível no rodapé" in body
    assert "Página retirada do rodapé" not in body
