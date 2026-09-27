from uuid import UUID

import pytest
from django.urls import reverse

from core.models import Role
from governance.models import GuidingDocument, Publication
from tests.support import pdca as pdca_cases
from tests.support.client import without_analysis

# Fixed: parametrize-time values must be identical across pytest-xdist workers.
_MISSING_ID = str(UUID("5f4e6c1e2f7a4a5e9d0b3c8a1e7f2b44"))

catalog_factory = pdca_cases.catalog_factory
planning_case = pdca_cases.planning_case
pytestmark = pytest.mark.django_db


@pytest.mark.parametrize("value,status", [("invalid-uuid", 400), (_MISSING_ID, 404)])
@pytest.mark.parametrize("selector", ["period", "domain"])
def test_pdca_selectors_reject_invalid_references(
    client, planning_case, catalog_factory, value, status, selector
):
    manager, _, revision, _, baseline, _, _ = pdca_cases.commitment_case(planning_case, catalog_factory)
    client.force_login(manager)
    route = (
        reverse("management:planning-pdca", args=[revision.pk])
        if selector == "period"
        else reverse("management:planning-copy-controls", args=[revision.pk, baseline.pk])
    )
    assert client.get(route, {selector: value}).status_code == status
    assert client.get(route).status_code == 200


@pytest.mark.parametrize("value,status", [("invalid-uuid", 400), (_MISSING_ID, 404)])
def test_document_revision_rejects_invalid_source(client, user_factory, value, status):
    manager = user_factory(role=Role.GOVERNANCE_MANAGER)
    document = GuidingDocument.objects.create(code="REVIEW-DOC", kind="POLICY", owner=manager)
    client.force_login(manager)
    route = reverse("management:guiding-document-revision-create", args=[document.pk])
    assert client.get(route, {"source": value}).status_code == status
    assert not document.revisions.exists()
    assert client.get(route).status_code == 200


@pytest.mark.parametrize("action", ["submit", "reassign"])
def test_plan_publication_rejects_malformed_reviewer_without_changing_state(
    client, planning_case, user_factory, action
):
    admin = user_factory(role=Role.EDITOR if action == "submit" else Role.PUBLISHER)
    plan = planning_case[5].plan
    publication = Publication.objects.create(
        resource_type="PLAN",
        resource_id=plan.pk,
        slug="review-plan",
        title="Plano em revisão editorial",
        created_by=admin,
        updated_by=admin,
        state="REVIEW" if action == "reassign" else "DRAFT",
        draft_payload={"title": "Conteúdo preservado"},
    )
    client.force_login(admin)
    route = reverse(f"management:publication-{action}", args=[publication.pk])
    for reviewer in ("invalid-user", "", "99999999999999999999999999999999999999999999999999999"):
        response = client.post(route, {"reviewer": reviewer, "reason": "Revisor indisponível"})
        assert response.status_code == 302
        assert without_analysis(response.url) == reverse(
            "management:publication-detail", args=[publication.pk]
        )
        publication.refresh_from_db()
        assert publication.state == ("REVIEW" if action == "reassign" else "DRAFT")
        assert publication.reviewer_id is None
        assert publication.draft_payload == {"title": "Conteúdo preservado"}


@pytest.mark.parametrize("action", ["submit", "reassign"])
def test_plan_publication_api_rejects_malformed_reviewer(client, planning_case, user_factory, action):
    admin = user_factory(role=Role.EDITOR if action == "submit" else Role.PUBLISHER)
    publication = Publication.objects.create(
        resource_type="PLAN",
        resource_id=planning_case[5].plan_id,
        slug="api-review-plan",
        title="Plano em revisão",
        created_by=admin,
        updated_by=admin,
        state="REVIEW" if action == "reassign" else "DRAFT",
    )
    client.force_login(admin)
    for reviewer in ("invalid-user", "", "9" * 60, [], {}, None):
        response = client.post(
            f"/api/v1/operation/publications/{publication.pk}/{action}/",
            {"reviewer": reviewer, "reason": "Revisor indisponível"},
            content_type="application/json",
        )
        assert response.status_code == 400
        publication.refresh_from_db()
        assert publication.state == ("REVIEW" if action == "reassign" else "DRAFT")
        assert publication.reviewer_id is None


@pytest.mark.parametrize(
    "resource_type,resource_id",
    [
        ([], _MISSING_ID),
        ({}, _MISSING_ID),
        ("INVALID", _MISSING_ID),
        ("SERVICE", {}),
        ("SERVICE", []),
        ("SERVICE", "invalid"),
    ],
)
def test_publication_api_rejects_malformed_resource(client, user_factory, resource_type, resource_id):
    client.force_login(user_factory(role=Role.ADMIN))
    response = client.post(
        "/api/v1/operation/publications/prepare/",
        {"resource_type": resource_type, "resource_id": resource_id},
        content_type="application/json",
    )
    assert response.status_code == 400
    assert not Publication.objects.exists()


def test_planning_project_api_rejects_malformed_operation(client, planning_case):
    from datetime import timedelta

    from django.utils import timezone

    from work.models import PlanningActionProjectLink
    from work.services import create_project

    admin = planning_case[0]
    today = timezone.localdate()
    project = create_project(
        actor=admin,
        manager=admin,
        code="API-OPERATION",
        title="Projeto",
        description="Projeto para validação",
        planned_start=today,
        planned_end=today + timedelta(days=30),
    )
    client.force_login(admin)
    action = planning_case[6]
    route = f"/api/v1/management/planning/actions/{action.pk}/projects/"
    assert (
        client.post(
            route,
            {"project": str(project.pk)},
            content_type="application/json",
        ).status_code
        == 200
    )
    for operation in ([], {}, None, "invalid"):
        response = client.post(
            route,
            {"project": str(project.pk), "operation": operation},
            content_type="application/json",
        )
        assert response.status_code == 400
        assert PlanningActionProjectLink.objects.filter(action=action, project=project).exists()
