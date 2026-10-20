from datetime import timedelta
from decimal import Decimal

import pytest
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, transaction
from django.urls import reverse
from django.utils import timezone

from core.models import AuditEvent
from governance.models import (
    Application,
    ConfigurationItem,
    ContinuityExercise,
    ContinuityPlan,
    NodeKind,
    PerformanceIndicator,
    Product,
    ReferenceValue,
    Service,
    TopologyEdge,
    TopologyNode,
)
from governance.services.portfolio import resolve_portfolio_record
from governance.services.topology import impacted_business_services
from tests.support.portfolio import grant as grant
from tests.support.portfolio import product as product
from work.services import create_project, update_project

pytestmark = pytest.mark.django_db


@pytest.mark.parametrize(
    "model,kind",
    [(Product, NodeKind.PRODUCT), (Application, NodeKind.APPLICATION), (ConfigurationItem, NodeKind.CI)],
)
def test_record_creates_and_updates_one_canonical_node(unit, user_factory, model, kind):
    actor = user_factory(role=None)
    record = (
        product(unit, actor)
        if model is Product
        else model.objects.create(name="Component", description="Description", unit=unit)
    )
    node_id = record.topology_node.pk
    record.name = "Updated name"
    record.lifecycle = "RETIRED"
    record.save()
    node = TopologyNode.objects.get(pk=node_id)
    assert node.kind == kind and node.label == record.name and not node.active
    assert TopologyNode.objects.filter(pk=node_id).count() == 1
    node.unit = None
    with pytest.raises(ValidationError, match="unit"):
        node.full_clean()


def test_service_rejects_technical_catalog_types_at_model_and_database(unit):
    with pytest.raises(ValidationError):
        Service.objects.create(name="System", unit=unit, service_type="APPLICATION")
    with pytest.raises(IntegrityError), transaction.atomic():
        Service.objects.bulk_create(
            [Service(name="Component", slug="ci", unit=unit, service_type="COMPONENT")]
        )


def test_shared_product_application_and_transitive_impact(unit, user_factory):
    actor = user_factory(role=None)
    first = product(unit, actor)
    second = product(unit, actor)
    app = Application.objects.create(name="Shared application", unit=unit)
    ci = ConfigurationItem.objects.create(name="Database", unit=unit)
    services = [
        Service.objects.create(name=f"Service {index}", unit=unit, service_type="BUSINESS")
        for index in range(2)
    ]
    for service, prod in zip(services, [first, second], strict=True):
        TopologyEdge.objects.create(
            source=service.topology_node, target=prod.topology_node, relation="DEPENDS_ON"
        )
        TopologyEdge.objects.create(
            source=prod.topology_node, target=app.topology_node, relation="COMPOSED_OF"
        )
    TopologyEdge.objects.create(source=app.topology_node, target=ci.topology_node, relation="DEPENDS_ON")
    assert set(impacted_business_services(ci.topology_node).values_list("service_id", flat=True)) == {
        s.pk for s in services
    }
    with pytest.raises(ValidationError):
        TopologyEdge.objects.create(
            source=first.topology_node, target=second.topology_node, relation="COMPOSED_OF"
        )
    with pytest.raises(ValidationError, match="cycle"):
        TopologyEdge.objects.create(source=ci.topology_node, target=app.topology_node, relation="DEPENDS_ON")


@pytest.mark.parametrize(
    "route,resource",
    [("product", "products"), ("application", "applications"), ("configuration-item", "configuration_items")],
)
def test_portfolio_screens_and_api_respect_unit_scope(
    client, unit, other_unit, user_factory, route, resource
):
    actor = user_factory(role=None)
    grant(actor, unit, f"portfolio.{resource}")
    model = {"product": Product, "application": Application, "configuration-item": ConfigurationItem}[route]
    local = (
        product(unit, actor)
        if model is Product
        else model.objects.create(name="Local", description="Description", unit=unit)
    )
    foreign = (
        product(other_unit, actor)
        if model is Product
        else model.objects.create(name="Out of scope", unit=other_unit)
    )
    client.force_login(actor)
    assert client.get(reverse(f"management:{route}-list")).status_code == 200
    assert client.get(reverse(f"management:{route}-detail", args=[local.pk])).status_code == 200
    assert client.get(reverse(f"management:{route}-create")).status_code == 200
    assert client.get(reverse(f"management:{route}-edit", args=[local.pk])).status_code == 200
    assert client.get(reverse(f"management:{route}-detail", args=[foreign.pk])).status_code == 404
    assert client.get(reverse(f"management:{route}-edit", args=[foreign.pk])).status_code == 404
    basename = model._meta.model_name
    assert client.get(reverse(f"{basename}-detail", args=[local.pk])).status_code == 200
    assert client.get(reverse(f"{basename}-detail", args=[foreign.pk])).status_code == 404


def test_product_api_create_and_invalid_owner(client, unit, other_unit, user_factory):
    actor = user_factory(role=None)
    grant(actor, unit, "portfolio.products")
    client.force_login(actor)
    payload = {
        "name": "New product",
        "description": "Description",
        "purpose": "Purpose",
        "expected_results": "Results",
        "unit": str(unit.pk),
        "owner": actor.pk,
    }
    response = client.post(reverse("product-list"), payload)
    assert response.status_code == 201, response.content
    payload["unit"] = str(other_unit.pk)
    assert client.post(reverse("product-list"), payload).status_code == 403
    actor.is_active = False
    actor.save()
    with pytest.raises(ValidationError):
        Product(
            name="Product", description="d", purpose="p", expected_results="r", unit=unit, owner=actor
        ).full_clean()


def test_project_product_links_are_scoped_and_do_not_change_managers(unit, other_unit, user_factory, client):
    actor = user_factory(role=None)
    grant(actor, unit, "portfolio.products", "work.projects")
    # Use the actual project resource name from the application catalog.
    from core.models import CapabilityCode

    grant(actor, unit, CapabilityCode.PROJECTS_MANAGE.rsplit(".", 1)[0])
    own = product(unit, actor)
    foreign = product(other_unit, actor)
    project = create_project(
        actor=actor,
        code="PROD",
        title="Evolution",
        description="Scope",
        unit=unit,
        manager=actor,
        planned_start=timezone.localdate(),
        planned_end=timezone.localdate() + timedelta(days=10),
        products=[own],
    )
    assert list(project.products.all()) == [own]
    assert list(project.product_managers) == [actor] and own.owner_id == actor.pk
    with pytest.raises(PermissionDenied):
        update_project(actor=actor, project=project, products=[foreign])
    assert list(project.products.all()) == [own]
    project.products.add(foreign)
    client.force_login(actor)
    response = client.get(reverse("project-detail", args=[project.pk]))
    assert response.status_code == 200
    assert response.json()["products"] == [str(own.pk)]
    update_project(actor=actor, project=project, products=[])
    assert list(project.products.all()) == [foreign]


def test_product_indicator_and_continuity_targets(unit, other_unit, user_factory, client):
    actor = user_factory(role=None)
    grant(actor, unit, "portfolio.products", "governance.indicators", "governance.continuity")
    prod = product(unit, actor)
    measure = ReferenceValue.objects.get(kind="INDICATOR_UNIT", code="COUNT")
    indicator = PerformanceIndicator.objects.create(
        code="PROD",
        name="Time",
        description="Average time",
        unit=unit,
        owner=actor,
        product=prod,
        unit_of_measure=measure,
        management_level="TACTICAL",
        nature="OUTCOME",
        direction="AT_MOST",
        target_value=Decimal("10"),
        periodicity="MONTHLY",
        calculation_method="Average",
    )
    assert indicator.definition_snapshot()["scope"]["type"] == "PRODUCT"
    old_hash = indicator.definition_hash
    indicator.product = product(unit, actor)
    indicator.save(update_fields=["product"])
    assert indicator.definition_hash != old_hash
    indicator.application = Application.objects.create(name="App", unit=unit)
    with pytest.raises(ValidationError, match="exactly one"):
        indicator.clean()
    strategy = ReferenceValue.objects.get(kind="CONTINUITY_STRATEGY", code="RESTORE")
    plan = ContinuityPlan.objects.create(
        code="PROD",
        title="Recovery",
        unit=unit,
        owner=actor,
        product=prod,
        strategy=strategy,
        next_review=timezone.localdate() + timedelta(days=30),
    )
    assert plan.target == prod
    exercise = ContinuityExercise(plan=plan, achieved_rto_hours=1, achieved_rpo_hours=1)
    assert exercise.met_rto is None and exercise.met_rpo is None
    plan.product = product(other_unit, actor)
    with pytest.raises(ValidationError, match="unit"):
        plan.clean()
    client.force_login(actor)
    for route, pk in [("indicator-detail", indicator.pk), ("continuity-detail", plan.pk)]:
        assert client.get(reverse(f"management:{route}", args=[pk])).status_code == 200


def test_historical_audit_identifier_resolves_without_mutating_event(unit):
    application = Application.objects.create(name="Migrated system", unit=unit)
    event = AuditEvent.append(
        action="CREATED",
        object_type="governance.service",
        object_id=str(application.pk),
        after={"name": "Old name"},
    )
    before = (event.entry_hash, event.after.copy())
    assert resolve_portfolio_record(event.object_type, event.object_id) == application
    event.refresh_from_db()
    assert (event.entry_hash, event.after) == before


def test_objective_product_links_are_scoped_and_frozen_after_submission(unit, other_unit, user_factory):
    from django.test import RequestFactory

    from governance.models import ICTPlanRevision, ICTStrategicObjectiveVersion
    from governance.serializers import ICTStrategicObjectiveVersionSerializer
    from tests.support.planning_helpers import planned_objective

    actor = user_factory(role=None)
    grant(actor, unit, "portfolio.products")
    own = product(unit, actor)
    foreign = product(other_unit, actor)
    objective = planned_objective(code="PROD", owner=actor, unit=unit)
    definition = ICTStrategicObjectiveVersion.objects.get(objective=objective)
    with pytest.raises(ValidationError, match="immutable"), transaction.atomic():
        definition.products.add(own)
    ICTPlanRevision.objects.filter(pk=definition.plan_revision_id).update(state="DRAFT")
    definition.products.add(own, foreign)
    request = RequestFactory().get("/")
    request.user = actor
    serializer = ICTStrategicObjectiveVersionSerializer(definition, context={"request": request})
    assert serializer.data["products"] == [str(own.pk)]
    assert list(serializer.fields["products"].child_relation.queryset) == [own]
    # Updating a visible selection must not remove the relationship outside this editor's scope.
    serializer = ICTStrategicObjectiveVersionSerializer(
        definition, data={"products": []}, partial=True, context={"request": request}
    )
    assert serializer.is_valid(), serializer.errors
    serializer.save()
    assert list(definition.products.all()) == [foreign]


def test_historical_technical_publication_stays_readable_but_cannot_be_resubmitted(unit, user_factory):
    from governance.models import Publication
    from governance.services.publication import _validate_portfolio_publication, publication_unit_ids

    actor = user_factory(role=None)
    app = Application.objects.create(name="Migrated application", unit=unit)
    publication = Publication.objects.create(
        resource_type="SERVICE",
        resource_id=app.pk,
        slug="history",
        title="History",
        created_by=actor,
        updated_by=actor,
    )
    assert publication_unit_ids([publication])[publication.pk] == str(unit.pk)
    with pytest.raises(ValidationError, match="internal"):
        _validate_portfolio_publication(publication)


def test_lifecycle_transitions_follow_matrix_require_reasons_and_are_audited(unit, user_factory):
    from governance.services.portfolio import transition_lifecycle

    actor = user_factory(role=None)
    grant(actor, unit, "portfolio.products")
    record = product(unit, actor)
    assert record.lifecycle == "PLANNED"
    record = transition_lifecycle(record, actor, "ACTIVE")
    with pytest.raises(ValidationError):
        transition_lifecycle(record, actor, "SUSPENDED")
    record = transition_lifecycle(record, actor, "SUSPENDED", reason="Extended maintenance")
    with pytest.raises(ValidationError):
        transition_lifecycle(record, actor, "RETIRED", reason="Skips retirement")
    assert AuditEvent.objects.filter(
        action="WORKFLOW_LIFECYCLE", object_id=str(record.pk), metadata__to="SUSPENDED"
    ).exists()
    outsider = user_factory(role=None)
    with pytest.raises(PermissionDenied):
        transition_lifecycle(record, outsider, "ACTIVE")


def test_retirement_is_blocked_while_projects_or_dependents_rely_on_the_item(unit, user_factory):
    from core.models import CapabilityCode
    from governance.services.portfolio import transition_lifecycle

    actor = user_factory(role=None)
    grant(
        actor,
        unit,
        "portfolio.products",
        "portfolio.services",
        CapabilityCode.PROJECTS_MANAGE.rsplit(".", 1)[0],
    )
    record = transition_lifecycle(product(unit, actor), actor, "ACTIVE")
    service = Service.objects.create(name="Customer service", unit=unit, service_type="BUSINESS")
    edge = TopologyEdge.objects.create(
        source=service.topology_node, target=record.topology_node, relation="DEPENDS_ON"
    )
    project = create_project(
        actor=actor,
        code="RET",
        title="Evolution",
        description="Scope",
        unit=unit,
        manager=actor,
        planned_start=timezone.localdate(),
        planned_end=timezone.localdate() + timedelta(days=10),
        products=[record],
    )
    with pytest.raises(ValidationError) as error:
        transition_lifecycle(record, actor, "RETIRED", reason="Replaced")
    assert len(error.value.messages) == 1 and "," in error.value.messages[0]
    edge.delete()
    project.products.clear()
    record = transition_lifecycle(record, actor, "RETIRED", reason="Replaced")
    assert not TopologyNode.objects.get(product=record).active


def test_retirement_is_blocked_while_the_public_page_is_live_during_a_new_draft(unit, user_factory):
    from core.models import Role
    from governance.services.portfolio import transition_lifecycle
    from governance.services.publication import approve, prepare_draft, submit_for_review, withdraw

    editor = user_factory(role=Role.EDITOR, unit=unit)
    publisher = user_factory(role=Role.PUBLISHER)
    owner = user_factory(role=None)
    grant(owner, unit, "portfolio.services")
    service = Service.objects.create(name="E-mail", service_type="TECHNICAL", description="Mail", unit=unit)
    publication = prepare_draft(service, editor)
    submit_for_review(publication, editor, publisher)
    approve(publication, publisher)
    publication = prepare_draft(service, editor)  # "Update draft": the approved snapshot stays public
    assert publication.state == "DRAFT"
    with pytest.raises(ValidationError, match="published catalog page"):
        transition_lifecycle(service, owner, "RETIRED", reason="Replaced")
    withdraw(publication, publisher, reason="Service replaced")
    assert transition_lifecycle(service, owner, "RETIRED", reason="Replaced").lifecycle == "RETIRED"


def test_service_request_url_hint_asks_for_a_web_address():
    from governance.forms import ServiceForm

    field = ServiceForm().fields["request_url"]
    assert field.widget.input_type == "url"
    assert "URL" in str(field.description) and "e-mail" not in str(field.description)


def test_lifecycle_changes_only_through_transition_in_forms_and_api(unit, user_factory, client):
    from governance.forms import ProductForm

    actor = user_factory(role=None)
    grant(actor, unit, "portfolio.products")
    record = product(unit, actor)
    assert "lifecycle" not in ProductForm(instance=record).fields
    assert {value for value, _ in ProductForm().fields["lifecycle"].choices} <= {"", "PLANNED", "ACTIVE"}
    client.force_login(actor)
    url = reverse("product-detail", args=[record.pk])
    assert client.patch(url, {"lifecycle": "ACTIVE"}, content_type="application/json").status_code == 400
    response = client.post(reverse("product-lifecycle", args=[record.pk]), {"target": "ACTIVE"})
    assert response.status_code == 200 and response.json()["lifecycle"] == "ACTIVE"
    response = client.post(
        reverse("management:product-lifecycle", args=[record.pk]), {"target": "SUSPENDED", "reason": "Pause"}
    )
    assert response.status_code == 302
    record.refresh_from_db()
    assert record.lifecycle == "SUSPENDED"
    page = client.get(reverse("management:product-detail", args=[record.pk]))
    assert reverse("management:product-lifecycle", args=[record.pk]) in page.content.decode()


def test_retired_items_leave_pickers_but_stay_on_existing_links(unit, user_factory):
    from core.models import CapabilityCode
    from work.forms import ProjectForm

    actor = user_factory(role=None)
    grant(actor, unit, "portfolio.products", CapabilityCode.PROJECTS_MANAGE.rsplit(".", 1)[0])
    linked, other, current = product(unit, actor), product(unit, actor), product(unit, actor)
    project = create_project(
        actor=actor,
        code="PICK",
        title="Evolution",
        description="Scope",
        unit=unit,
        manager=actor,
        planned_start=timezone.localdate(),
        planned_end=timezone.localdate() + timedelta(days=10),
        products=[linked],
    )
    Product.objects.filter(pk__in=[linked.pk, other.pk]).update(lifecycle="RETIRED")
    assert set(ProjectForm(actor=actor).catalog_item_fields["products"].queryset) == {current}
    assert set(ProjectForm(instance=project, actor=actor).catalog_item_fields["products"].queryset) == {
        linked,
        current,
    }


def test_unit_change_is_blocked_while_unit_bound_records_point_at_the_item(unit, other_unit, user_factory):
    actor = user_factory(role=None)
    record = product(unit, actor)
    record.unit = other_unit
    record.full_clean()
    record.save()
    strategy = ReferenceValue.objects.get(kind="CONTINUITY_STRATEGY", code="RESTORE")
    ContinuityPlan.objects.create(
        code="MOVE",
        title="Recovery",
        unit=other_unit,
        owner=actor,
        product=record,
        strategy=strategy,
        next_review=timezone.localdate() + timedelta(days=30),
    )
    record.unit = unit
    with pytest.raises(ValidationError) as error:
        record.full_clean()
    assert "unit" in error.value.message_dict


def test_service_type_change_rejects_relationships_the_new_type_cannot_hold(unit):
    business = Service.objects.create(name="Customer service", unit=unit, service_type="BUSINESS")
    technical = Service.objects.create(name="Infra", unit=unit, service_type="TECHNICAL")
    TopologyEdge.objects.create(
        source=business.topology_node, target=technical.topology_node, relation="DEPENDS_ON"
    )
    technical.service_type = "BUSINESS"
    with pytest.raises(ValidationError) as error:
        technical.save()
    assert "service_type" in error.value.message_dict
    business.service_type = "TECHNICAL"
    business.save()


def test_service_detail_lists_indicators_only_for_indicator_readers(unit, user_factory, client):
    reader = user_factory(role=None)
    grant(reader, unit, "portfolio.services")
    service = Service.objects.create(name="Customer service", unit=unit, service_type="BUSINESS")
    PerformanceIndicator.objects.create(
        code="SVC",
        name="Response time",
        description="Average time",
        unit=unit,
        owner=reader,
        service=service,
        unit_of_measure=ReferenceValue.objects.get(kind="INDICATOR_UNIT", code="COUNT"),
        management_level="TACTICAL",
        nature="OUTCOME",
        direction="AT_MOST",
        target_value=Decimal("10"),
        periodicity="MONTHLY",
        calculation_method="Average",
    )
    client.force_login(reader)
    url = reverse("management:service-detail", args=[service.pk])
    assert "Response time" not in client.get(url).content.decode()
    grant(reader, unit, "governance.indicators")
    assert "Response time" in client.get(url).content.decode()


def test_catalogue_api_retires_instead_of_deleting_and_approvers_read_agreements(unit, user_factory, client):
    from core.models import Role
    from governance.service_management_models import ServiceAgreement, ServiceImprovement
    from governance.services.service_management import can_read

    actor = user_factory(role=None)
    grant(actor, unit, "portfolio.services", "portfolio.products")
    service = Service.objects.create(name="Customer service", unit=unit, service_type="BUSINESS")
    client.force_login(actor)
    assert client.delete(reverse("service-detail", args=[service.pk])).status_code == 405
    assert client.delete(reverse("product-detail", args=[product(unit, actor).pk])).status_code == 405
    assert can_read(user_factory(role=Role.GOVERNANCE_MANAGER), ServiceAgreement)
    assert can_read(user_factory(role=Role.SERVICE_ARCHITECT), ServiceImprovement)


def test_application_and_configuration_item_api_retires_instead_of_deleting(unit, user_factory, client):
    actor = user_factory(role=None)
    grant(actor, unit, "portfolio.applications", "portfolio.configuration_items")
    app = Application.objects.create(name="Payroll", description="d", unit=unit, owner=actor)
    item = ConfigurationItem.objects.create(name="srv01", description="d", unit=unit, owner=actor)
    client.force_login(actor)
    assert client.delete(f"/api/v1/portfolio/applications/{app.pk}/").status_code == 405
    assert client.delete(f"/api/v1/portfolio/configuration-items/{item.pk}/").status_code == 405
    assert Application.objects.filter(pk=app.pk).exists()
    assert ConfigurationItem.objects.filter(pk=item.pk).exists()


def test_product_detail_links_readable_services_and_forms_require_an_active_owner(unit, user_factory, client):
    from django.forms.models import model_to_dict

    from governance.forms import ProductForm

    actor = user_factory(role=None)
    grant(actor, unit, "portfolio.products", "portfolio.services", "portfolio.topology")
    owner = user_factory(role=None)
    record = product(unit, owner)
    service = Service.objects.create(name="Customer service", unit=unit, service_type="BUSINESS")
    TopologyEdge.objects.create(
        source=service.topology_node, target=record.topology_node, relation="DEPENDS_ON"
    )
    client.force_login(actor)
    page = client.get(reverse("management:product-detail", args=[record.pk])).content.decode()
    assert reverse("management:service-detail", args=[service.pk]) in page
    owner.is_active = False
    owner.save()
    form = ProductForm(instance=record)
    assert owner in form.fields["owner"].queryset
    form = ProductForm(model_to_dict(record), instance=record)
    assert not form.is_valid() and "owner" in form.errors
