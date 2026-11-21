import hashlib
import re
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.files.base import ContentFile
from django.urls import reverse
from django.utils import timezone

from core.localization import format_date
from core.models import Capability, Notification, RoleAssignment
from governance.models import ChangeAssessment, Product, Service
from governance.release_models import (
    DeploymentState,
    DeploymentTarget,
    ItemVersion,
    Release,
    ReleaseEvent,
    ReleaseItem,
    ReleaseStage,
    StageItem,
    VersionDependency,
)
from governance.services.releases import (
    accept_stage,
    approve_release,
    approve_version,
    confirm_baseline,
    create_version,
    event,
    readiness,
    reassign_release_owner,
    replan_release,
    start_execution,
    version_approvers,
    window,
)
from integrations.release_models import ReleaseExecution, ReleaseExecutor
from tests.support.client import without_analysis_html
from tests.support.frontend import has_control
from tests.support.planning_helpers import plan_source_execution
from tests.support.releases import callback as callback
from tests.support.releases import dispatch as dispatch
from tests.support.releases import release_actor as _fixture_release_actor
from tests.support.releases import release_reviewer as _fixture_release_reviewer
from tests.support.releases import release_setup as _fixture_release_setup

release_actor = _fixture_release_actor

release_reviewer = _fixture_release_reviewer

release_setup = _fixture_release_setup

pytestmark = pytest.mark.django_db


def test_versions_are_immutable_and_unique(release_setup):
    v = ItemVersion.objects.get(pk=release_setup["new"].pk)
    v.content["description"] = "Changed"
    with pytest.raises(ValidationError, match="immutable"):
        v.save()
    with pytest.raises(ValidationError):
        create_version(actor=release_setup["actor"], target=v.target, label="2.0.0")
    with pytest.raises(ValidationError, match="immutable"):
        VersionDependency.objects.create(source=v, accepted_version=release_setup["service"])


def test_approved_dependency_cannot_be_deleted(release_setup):
    dep = VersionDependency.objects.get(source=release_setup["service"])
    with pytest.raises(ValidationError, match="immutable"):
        VersionDependency.objects.filter(pk=dep.pk).delete()


def test_dependency_cycle_is_rejected_between_development_versions(release_setup):
    s = release_setup
    left = Service.objects.create(
        name="Left", description="Technical service", unit=s["target"].unit, service_type="TECHNICAL"
    )
    right = Service.objects.create(
        name="Right", description="Technical service", unit=s["target"].unit, service_type="TECHNICAL"
    )
    lv = create_version(actor=s["actor"], target=left, label="0.1.0-alpha.1")
    rv = create_version(actor=s["actor"], target=right, label="0.1.0-alpha.1")
    VersionDependency.objects.create(source=lv, accepted_version=rv)
    with pytest.raises(ValidationError, match="cycle"):
        VersionDependency.objects.create(source=rv, accepted_version=lv)


def test_release_read_permission_does_not_expose_executor_or_results(release_setup, client):
    from rest_framework.test import APIRequestFactory

    from governance.release_api import ReleaseSerializer, scoped

    s = release_setup
    role = s["actor"].role_assignments.get().role
    role.capabilities.remove(*Capability.objects.filter(code__startswith="operation.release_executors."))
    # Integration administration also configures executors.
    role.capabilities.remove(*Capability.objects.filter(code__startswith="settings.integrations."))
    role.capabilities.remove(*Capability.objects.filter(code__startswith="governance.release_execution."))
    # Permissions are evaluated from a fresh user, as on an HTTP request.
    actor = type(s["actor"]).objects.get(pk=s["actor"].pk)
    assert not scoped(actor, ReleaseExecutor).exists()
    assert not scoped(actor, ReleaseExecution).exists()
    request = APIRequestFactory().get("/")
    request.user = actor
    assert ReleaseSerializer(s["release"], context={"request": request}).data["id"] == str(s["release"].pk)
    client.force_login(actor)
    response = client.get(f"/manage/management/releases/records/stages/{s['stage'].pk}/")
    assert response.status_code == 200
    assert "No log access" in without_analysis_html(response.content.decode())
    assert "x" * 40 not in without_analysis_html(response.content.decode())


def test_full_release_separates_installed_from_available(release_setup):
    s = release_setup
    plan_source_execution(s["release"])
    approve_release(actor=s["actor"], release=s["release"])
    op = dispatch(start_execution(actor=s["actor"], stage=s["stage"]))
    assert op.state == "RUNNING"
    callback(op)
    assert DeploymentState.objects.filter(installed=s["new"], available__isnull=True).exists()
    accept_stage(actor=s["actor"], stage=s["stage"], notes="Criteria met")
    assert DeploymentState.objects.filter(available=s["new"]).exists()
    s["release"].refresh_from_db()
    assert s["release"].state == "COMPLETED"


def test_changed_executor_endpoint_invalidates_release_approval(release_setup):
    s = release_setup
    plan_source_execution(s["release"])
    approve_release(actor=s["actor"], release=s["release"])
    s["executor"].endpoint = "https://executor.example/other"
    s["executor"].save()
    with pytest.raises(ValidationError, match="Planning changed"):
        start_execution(actor=s["actor"], stage=s["stage"])


def test_cancel_and_retire_keep_records_and_reject_active_versions(release_setup):
    from governance.services.releases import cancel_release, retire_version

    s = release_setup
    with pytest.raises(ValidationError, match="open release"):
        retire_version(actor=s["actor"], version=s["new"])
    cancel_release(actor=s["actor"], release=s["release"], notes="Replaced during planning")
    assert retire_version(actor=s["actor"], version=s["new"]).state == "RETIRED"
    assert Release.objects.filter(pk=s["release"].pk, state="CANCELLED").exists()


def test_native_document_revocation_blocks_availability(release_setup, client):
    from compliance.models import SCFCatalogRelease
    from governance.models import GuidingDocument, GuidingDocumentRevision
    from governance.services.guiding_documents import revoke_revision

    s = release_setup
    plan_source_execution(s["release"])
    catalog = SCFCatalogRelease.objects.create(
        version="release-norma", source_hash="a" * 64, source_name="fixture.csv", imported_by=s["actor"]
    )
    document = GuidingDocument.objects.create(
        code="NORMA", kind="POLICY", unit=s["target"].unit, owner=s["actor"]
    )
    revision = GuidingDocumentRevision.objects.create(
        document=document,
        revision=1,
        title="Standard",
        summary="Rules",
        issuer="Agency",
        reference="STD-1",
        catalog_release=catalog,
        source_kind="FILE",
        file=ContentFile(b"Rules", name="standard.txt"),
        size=5,
        source_sha256=hashlib.sha256(b"Rules").hexdigest(),
        created_by=s["actor"],
        effective_from=timezone.localdate(),
        effective_to=timezone.localdate() + timedelta(days=30),
    )
    from django.urls import reverse

    client.force_login(s["actor"])
    downloads = [
        reverse("management:guiding-document-revision-download", args=[revision.pk]),
        f"/api/v1/governance/guiding-documents/revisions/{revision.pk}/download/",
    ]
    for url in downloads:
        response = client.get(url)
        assert response.status_code == 200
        assert b"".join(response.streaming_content) == b"Rules"
    with revision.file.open("wb") as stored:
        stored.write(b"wrong")
    for url in downloads:
        response = client.get(url)
        assert response.status_code == 409 and b"wrong" not in response.content
    with revision.file.open("wb") as stored:
        stored.write(b"Rules")
    version = create_version(
        actor=s["actor"], target=document, label=revision.semver, guiding_revision=revision
    )
    with pytest.raises(ValidationError, match="approved"):
        approve_version(actor=s["reviewer"], version=version)
    # Native review/segregation is covered in test_grc_governance; reuse its approved state here.
    GuidingDocumentRevision.objects.filter(pk=revision.pk).update(state="APPROVED")
    version = approve_version(actor=s["reviewer"], version=version)
    item = ReleaseItem.objects.create(release=s["release"], version=version)
    StageItem.objects.create(stage=s["stage"], item=item)
    approve_release(actor=s["actor"], release=s["release"])
    callback(dispatch(start_execution(actor=s["actor"], stage=s["stage"])))
    revoke_revision(revision, s["actor"], reason="Standard withdrawn")
    with pytest.raises(ValidationError, match="duration"):
        accept_stage(actor=s["actor"], stage=s["stage"], notes="Accept")
    assert not DeploymentState.objects.filter(available=version).exists()


def test_replanning_clears_approval(release_setup):
    s = release_setup
    approve_release(actor=s["actor"], release=s["release"])
    s["stage"].planned_end += timedelta(days=1)
    with pytest.raises(ValidationError, match="Replan"):
        s["stage"].save()
    result = replan_release(actor=s["actor"], release=s["release"], notes="New schedule")
    assert result.state == "DRAFT"
    assert result.approved_at is None


def test_incompatible_dependency_blocks_release(release_setup):
    s = release_setup
    StageItem.objects.filter(stage=s["stage"], item__version=s["new"]).delete()
    with pytest.raises(ValidationError, match="Dependency"):
        approve_release(actor=s["actor"], release=s["release"])


def test_scope_is_required(release_setup, user_factory, other_unit):
    s = release_setup
    user = user_factory(role="GOVERNANCE_MANAGER", unit=other_unit)
    with pytest.raises(PermissionDenied):
        approve_release(actor=user, release=s["release"])


def test_release_pages_and_api_are_available(release_setup, client):
    from django.urls import reverse

    s = release_setup
    client.force_login(s["actor"])
    for url in [
        reverse("management:release-list"),
        reverse("management:release-workspace", args=["versions"]),
        reverse("management:release-record", args=["releases", s["release"].pk]),
        reverse("management:release-record", args=["stages", s["stage"].pk]),
        reverse("management:release-record", args=["versions", s["new"].pk]),
        reverse("management:release-create", args=["stages"]),
        reverse("management:release-version-create") + f"?target={s['new'].target_key}",
        "/api/v1/releasestub/",
    ][:-1]:
        response = client.get(url)
        assert response.status_code == 200, (url, response.content[:1000])
    response = client.get("/api/v1/management/releases/versions/")
    assert response.status_code == 200
    response = client.get("/api/v1/management/releases/executors/")
    assert response.status_code == 200
    assert b"xxxxxxxx" not in response.content


@pytest.mark.parametrize("field", ["release", "target", "executor"])
@pytest.mark.parametrize("value", ["", "invalid-id"])
def test_stage_form_reports_invalid_relationships(release_setup, client, field, value):
    from django.urls import reverse

    s = release_setup
    client.force_login(s["actor"])
    data = {
        "release": str(s["release"].pk),
        "target": str(s["target"].pk),
        "executor": str(s["executor"].pk),
        "title": "New stage",
        "position": 2,
        "planned_start": s["stage"].planned_start.isoformat(),
        "planned_end": s["stage"].planned_end.isoformat(),
        field: value,
    }
    response = client.post(reverse("management:release-create", args=["stages"]), data)
    assert response.status_code == 200
    assert field in response.context["form"].errors
    assert s["release"].stages.count() == 1


def test_edit_release_through_ui(release_setup, client):
    from django.urls import reverse

    s = release_setup
    client.force_login(s["actor"])
    release = s["release"]
    data = {
        name: getattr(release, name)
        for name in (
            "code",
            "title",
            "justification",
            "notes",
            "acceptance_criteria",
            "communication",
            "deployment_plan",
            "rollback_plan",
        )
    }
    data.update(unit=str(release.unit_id), owner=release.owner_id, title="Edited title")
    response = client.post(reverse("management:release-edit", args=["releases", release.pk]), data)
    assert response.status_code == 302, response.content[:2000]
    release.refresh_from_db()
    assert release.title == "Edited title"


@pytest.mark.parametrize(
    ("kind", "field"),
    [
        ("items", "release"),
        ("items", "version"),
        ("stage-items", "stage"),
        ("stage-items", "item"),
        ("dependencies", "source"),
        ("dependencies", "accepted_version"),
        ("deliveries", "contribution"),
        ("deliveries", "task"),
    ],
)
@pytest.mark.parametrize("value", ["", "invalid-id"])
def test_release_forms_report_invalid_relationships(release_setup, client, kind, field, value):
    from django.urls import reverse

    from governance.release_views import RESOURCES
    from work.release_models import VersionProject
    from work.services import create_project

    s = release_setup
    draft = create_version(actor=s["actor"], target=s["service"].target, label="3.0.0-alpha.1")
    item = s["release"].items.get(version=s["new"])
    data = {
        "items": {"release": s["release"].pk, "version": draft.pk},
        "stage-items": {"stage": s["stage"].pk, "item": item.pk},
        "dependencies": {"source": draft.pk, "accepted_version": s["new"].pk, "relation": "DEPENDS_ON"},
    }
    if kind == "deliveries":
        project = create_project(
            actor=s["actor"],
            code="FORM",
            title="Deliveries",
            description="Validate form",
            manager=s["actor"],
            unit=s["target"].unit,
            planned_start=timezone.localdate(),
            planned_end=timezone.localdate() + timedelta(days=1),
        )
        contribution = VersionProject.objects.create(version=s["new"], project=project)
        data[kind] = {"contribution": contribution.pk, "task": project.tasks.get(structure_type="PACKAGE").pk}
    model = RESOURCES[kind][0]
    count = model.objects.count()
    client.force_login(s["actor"])
    response = client.post(reverse("management:release-create", args=[kind]), {**data[kind], field: value})
    assert response.status_code == 200
    assert field in response.context["form"].errors
    assert model.objects.count() == count


def test_guiding_document_links_to_its_versions(release_actor, unit, client):
    from django.urls import reverse

    from governance.models import GuidingDocument

    document = GuidingDocument.objects.create(code="LINK", kind="POLICY", unit=unit, owner=release_actor)
    client.force_login(release_actor)
    response = client.get(reverse("management:guiding-document-detail", args=[document.pk]))
    assert response.status_code == 200
    url = reverse("management:guiding-document-detail", args=[document.pk]) + "?tab=versions"
    assert f'href="{url}"' in without_analysis_html(response.content.decode())
    assert client.get(url).status_code == 200


@pytest.mark.parametrize("disabled", [False, True])
@pytest.mark.parametrize("object_type", ["work.project", "governance.changeassessment"])
def test_release_relations_respect_module_availability(disabled, object_type):
    from types import SimpleNamespace

    from django.template import Context, Template
    from django.test import RequestFactory

    from core.module_access import ModuleAvailability

    request = RequestFactory().get("/manage/governance/overview/")
    request.user = object()
    request.module_availability = ModuleAvailability(["releases"] if disabled else [])
    obj = SimpleNamespace(pk="record-id", _meta=SimpleNamespace(label_lower=object_type))
    stage = ReleaseStage(pk="00000000-0000-0000-0000-000000000001", planned_start=timezone.now())
    stage.release = Release(code="LINK", title="Linked release")
    stage.title = "Linked stage"
    with (
        patch("work.release_services.project_release_rows", return_value=[{"title": "Linked stage"}]),
        patch("governance.release_api.scoped") as scoped,
    ):
        scoped.return_value.filter.return_value.select_related.return_value = [stage]
        body = Template("{% load release_links %}{% release_relations obj %}").render(
            Context({"request": request, "obj": obj})
        )
    assert ("Linked stage" in body) is not disabled


def test_api_rejects_cross_scope_references(release_setup, other_unit, client):
    s = release_setup
    hidden = Product.objects.create(
        name="Hidden",
        description="Confidential",
        purpose="Internal",
        expected_results="Result",
        unit=other_unit,
        owner=s["actor"],
    )
    client.force_login(s["actor"])
    response = client.post(
        "/api/v1/management/releases/versions/",
        {"product": str(hidden.pk), "label": "1.0.0"},
        content_type="application/json",
    )
    assert response.status_code == 400
    assert not ItemVersion.objects.filter(product=hidden).exists()


def test_scheduler_and_responsibilities(release_setup):
    from governance.services.releases import schedule_releases
    from work.models import Task

    s = release_setup
    approve_release(actor=s["actor"], release=s["release"])
    from tests.support.planning_helpers import plan_source_execution

    plan_source_execution(s["release"])
    schedule_releases()
    schedule_releases()
    assert ReleaseExecution.objects.filter(stage=s["stage"]).count() == 1
    assert Task.objects.filter(source_type="release", source_object_id=str(s["release"].pk)).count() == 1


@pytest.mark.parametrize("language", ["en", "pt-br", "es"])
@pytest.mark.parametrize("audience", ["General", "Geral"])
def test_two_production_audiences_keep_independent_versions(release_setup, client, language, audience):
    s = release_setup
    general = DeploymentTarget.objects.create(
        unit=s["target"].unit, environment="PRODUCTION", audience=audience
    )
    pilot = DeploymentTarget.objects.create(unit=s["target"].unit, environment="PRODUCTION", audience="Pilot")
    confirm_baseline(actor=s["actor"], target=general, version=s["old"], notes="General inventory")
    confirm_baseline(actor=s["actor"], target=pilot, version=s["new"], notes="Pilot inventory")
    assert DeploymentState.objects.get(target_environment=general).installed_id == s["old"].pk
    assert DeploymentState.objects.get(target_environment=pilot).installed_id == s["new"].pk
    client.force_login(s["actor"])
    response = client.get("/api/v1/management/releases/deployment-states/", HTTP_ACCEPT_LANGUAGE=language)
    assert response.status_code == 200
    assert [row["available"] for row in response.json()["results"]] == [str(s["old"].pk)]
    response = client.get(
        "/api/v1/management/releases/deployment-states/?audience=Pilot", HTTP_ACCEPT_LANGUAGE=language
    )
    assert [row["available"] for row in response.json()["results"]] == [str(s["new"].pk)]


def test_catalog_changes_require_a_version_after_confirmation(release_setup):
    from django.forms.models import model_to_dict

    from governance.forms import ProductForm

    s = release_setup
    confirm_baseline(actor=s["actor"], target=s["target"], version=s["old"], notes="Inventory")
    product = Product.objects.get(pk=s["old"].product_id)
    product.description = "Bypass"
    with pytest.raises(ValidationError, match="new version"):
        product.save()
    product.refresh_from_db()
    product.criticality = "HIGH"
    product.save()
    values = model_to_dict(product)
    values["description"] = "Direct change"
    form = ProductForm(data=values, instance=product)
    assert not form.is_valid()
    assert "new version" in str(form.errors)


def test_release_milestones_roll_up_to_program_portfolio_and_gantt(release_setup):
    from work.ppm_queries import ManagementData
    from work.ppm_services import associate, save_group
    from work.release_models import VersionProject
    from work.services import create_project

    s = release_setup
    values = dict(
        title="Improvement",
        description="Digital services",
        unit=s["target"].unit,
        manager=s["actor"],
        planned_start=timezone.localdate(),
        planned_end=timezone.localdate() + timedelta(days=10),
    )
    project = create_project(actor=s["actor"], code="PROJ-REL", **values)
    contribution = VersionProject.objects.create(project=project, version=s["new"])
    from work.release_models import ProjectReleaseLink

    ProjectReleaseLink.objects.create(
        contribution=contribution, item=ReleaseItem.objects.get(release=s["release"], version=s["new"])
    )
    program = save_group(
        actor=s["actor"],
        kind="program",
        values={**values, "code": "PROG-REL", "objective": "Deliver new versions"},
    )
    portfolio = save_group(
        actor=s["actor"],
        kind="portfolio",
        values={**values, "code": "PORT-REL", "objective": "Coordinate services"},
    )
    associate(actor=s["actor"], parent=program, child=project)
    associate(actor=s["actor"], parent=portfolio, child=program)
    data = ManagementData(s["actor"])
    for obj in (project, program, portfolio):
        assert [row["id"] for row in data.row(obj)["releases"]] == [str(s["stage"].pk)]
    rows = data.gantt_rows([data.row(project)])
    assert any(row["kind"] == "release" and str(s["stage"].pk) in row["key"] for row in rows)


def test_technical_document_file_and_executor_download(release_setup, client, tmp_path, settings):
    import time

    from django.core.files.uploadedfile import SimpleUploadedFile
    from django.urls import reverse

    from governance.release_api import upload_artifact
    from governance.release_models import TechnicalDocument
    from integrations.release_transport import signature

    settings.MEDIA_ROOT = tmp_path
    s = release_setup
    plan_source_execution(s["release"])
    document = TechnicalDocument.objects.create(
        code="MANUAL", title="Service manual", unit=s["target"].unit, owner=s["actor"]
    )
    version = create_version(actor=s["actor"], target=document, label="2.0.0")
    version = upload_artifact(
        actor=s["actor"], version=version, upload=SimpleUploadedFile("manual.txt", b"Version 2 manual")
    )
    approve_version(actor=s["reviewer"], version=version)
    item = ReleaseItem.objects.create(release=s["release"], version=version)
    StageItem.objects.create(stage=s["stage"], item=item)
    approve_release(actor=s["actor"], release=s["release"])
    op = dispatch(start_execution(actor=s["actor"], stage=s["stage"]))
    url = reverse("release-artifact", args=[op.pk, version.pk])
    stamp = str(int(time.time()))
    assert client.get(url).status_code == 401
    response = client.get(
        url,
        HTTP_X_GOVTIC_TIMESTAMP=stamp,
        HTTP_X_GOVTIC_SIGNATURE=signature(s["executor"].secret, url.encode(), stamp),
    )
    assert response.status_code == 200
    assert b"".join(response.streaming_content) == b"Version 2 manual"
    assert response["Content-Disposition"].startswith("attachment")
    with version.file.open("wb") as stored:
        stored.write(b"corrupted")
    assert (
        client.get(
            url,
            HTTP_X_GOVTIC_TIMESTAMP=stamp,
            HTTP_X_GOVTIC_SIGNATURE=signature(s["executor"].secret, url.encode(), stamp),
        ).status_code
        == 409
    )
    client.force_login(s["actor"])
    assert client.get(reverse("management:release-version-download", args=[version.pk])).status_code == 409
    response = client.get(f"/api/v1/management/releases/versions/{version.pk}/download/")
    assert response.status_code == 400 and b"corrupted" not in response.content


@pytest.mark.postgres
def test_postgresql_freezes_version_content(release_setup):
    from django.db import IntegrityError, connection, transaction

    if connection.vendor != "postgresql":
        pytest.skip("Production database protection")
    s = release_setup
    with pytest.raises(IntegrityError), transaction.atomic():
        ItemVersion.objects.filter(pk=s["new"].pk).update(content={"name": "Changed"})


@pytest.mark.locale("en")
def test_creator_and_current_owner_cannot_approve_after_reassignment(release_setup, user_factory):
    s = release_setup
    version = create_version(actor=s["actor"], target=s["new"].product, label="3.0.0")
    version.owner = s["reviewer"]
    version.save()
    for disqualified in (s["actor"], s["reviewer"]):
        with pytest.raises(ValidationError, match="creator and owner"):
            approve_version(actor=disqualified, version=version)
    independent = user_factory(role=None)
    RoleAssignment.objects.create(user=independent, role_id="RELEASE_TEST", unit=s["target"].unit)
    assert approve_version(actor=independent, version=version).state == "READY"
    unattributed = ItemVersion.objects.create(
        product=s["new"].product,
        label="0.0.1",
        owner=s["actor"],
        unit=s["target"].unit,
        content=s["new"].content,
    )
    with pytest.raises(ValidationError, match="attributable"):
        approve_version(actor=independent, version=unattributed)


@pytest.mark.locale("en")
def test_an_editor_of_a_draft_version_cannot_approve_it(release_setup, user_factory, client):
    """G09: whoever edited the draft (here over the API) is no independent approver of its content."""
    from governance.services.responsibilities import collect_open_responsibilities

    s = release_setup
    draft = create_version(actor=s["actor"], target=s["new"].product, label="3.0.0", origin=s["new"])
    task = f"releases:workflow:version-approval:{draft.pk}"

    def tasks(user):
        found = collect_open_responsibilities(user, raw_domain="releases", include_internal=True)["tasks"]
        return {item["_key"] for item in found}

    assert task in tasks(s["reviewer"])
    client.force_login(s["reviewer"])
    url = f"/api/v1/management/releases/versions/{draft.pk}/"
    content = {**draft.content, "description": "Rewritten by the reviewer"}
    assert client.patch(url, {"content": content}, content_type="application/json").status_code == 200
    assert client.post(url + "approve/").status_code == 400
    page = client.get(reverse("management:release-record", args=["versions", draft.pk]))
    assert "approve-version" not in [row[0] for row in page.context["actions"]]
    assert task not in tasks(s["reviewer"]) and s["reviewer"] not in version_approvers(draft)
    with pytest.raises(ValidationError, match="independent authority"):
        approve_version(actor=s["reviewer"], version=draft)
    independent = user_factory(role=None)
    RoleAssignment.objects.create(user=independent, role_id="RELEASE_TEST", unit=s["target"].unit)
    assert task in tasks(independent)
    assert approve_version(actor=independent, version=draft).state == "READY"


def test_corrupt_artifact_blocks_approval_and_preserves_security_audit(release_actor, release_reviewer, unit):
    from core.models import AuditEvent
    from governance.release_models import TechnicalDocument
    from governance.services.artifacts import ArtifactIntegrityError

    document = TechnicalDocument.objects.create(
        code="INTEGRITY", title="Integrity", unit=unit, owner=release_actor
    )
    version = create_version(actor=release_actor, target=document, label="1.0.0")
    version.file.save("integrity.txt", ContentFile(b"original"), save=False)
    version.sha256 = hashlib.sha256(b"original").hexdigest()
    version.size = 8
    version.save()
    with version.file.open("wb") as stored:
        stored.write(b"tampered")
    with pytest.raises(ArtifactIntegrityError):
        approve_version(actor=release_reviewer, version=version)
    version.refresh_from_db()
    assert version.state == "DRAFT"
    assert AuditEvent.objects.filter(action="ARTIFACT_INTEGRITY_FAILED", actor=release_reviewer).exists()


def test_url_only_version_is_reference_only(release_actor, release_reviewer, unit):
    from governance.release_models import TechnicalDocument
    from governance.services.artifacts import check_artifact

    document = TechnicalDocument.objects.create(
        code="REFERENCE", title="Reference", unit=unit, owner=release_actor
    )
    version = create_version(actor=release_actor, target=document, label="1.0.0")
    version.url = "https://example.org/manual"
    version.save()
    assert version.sha256 == ""
    assert approve_version(actor=release_reviewer, version=version).state == "READY"
    with pytest.raises(ValidationError, match="uploaded, verified"):
        check_artifact(version, actor=release_actor, automatic=True)


def test_version_comparison_keeps_selected_version(release_setup, client):
    from django.urls import reverse

    from tests.support.frontend import Elements

    setup = release_setup
    version = create_version(
        actor=setup["actor"], target=setup["new"].target, label="3.0.0", origin=setup["new"]
    )
    client.force_login(setup["actor"])
    url = reverse("management:release-record", args=["versions", version.pk])
    initial = client.get(url)
    assert initial.status_code == 200
    # Choose a non-default option; a reload must not silently reset it to the first.
    other = list(initial.context["comparison_choices"])[-1]
    response = client.get(url, {"other": str(other.pk)})
    assert response.status_code == 200
    assert response.context["compared"].pk == other.pk
    html = (
        without_analysis_html(response.content.decode())
        .split('id="compare-version"', 1)[1]
        .split("</select>", 1)[0]
    )
    selected = [
        attrs["value"] for tag, attrs in Elements(html).elements if tag == "option" and "selected" in attrs
    ]
    assert selected == [str(other.pk)]


def test_release_event_notifies_owner_and_acceptance_owner_skips_actor(release_setup, user_factory):
    setup = release_setup
    release, stage, owner = setup["release"], setup["stage"], setup["actor"]
    acceptance_owner = setup["reviewer"]
    stage.acceptance_owner = acceptance_owner
    stage.save(update_fields=["acceptance_owner"])
    deployer = user_factory()

    event(release, deployer, "ACCEPTED", "Ready for acceptance", stage=stage)

    release_event = ReleaseEvent.objects.get(release=release, action="ACCEPTED")
    notifications = Notification.objects.filter(dedup_key__startswith=f"release-event:{release_event.pk}:")
    assert notifications.count() == 2
    assert set(notifications.values_list("recipient_id", flat=True)) == {owner.pk, acceptance_owner.pk}
    assert not Notification.objects.filter(recipient=deployer).exists()

    # Owner and acceptance owner are the same user: dedupe to a single notification.
    stage.acceptance_owner = owner
    stage.save(update_fields=["acceptance_owner"])
    event(release, deployer, "DEPLOY", "", stage=stage)
    deploy_event = ReleaseEvent.objects.get(release=release, action="DEPLOY")
    assert Notification.objects.filter(dedup_key=f"release-event:{deploy_event.pk}:{owner.pk}").count() == 1
    assert Notification.objects.filter(dedup_key__startswith=f"release-event:{deploy_event.pk}:").count() == 1

    # Another acceptor hears of the stage once deployed, not when it starts; the owner reads the start as an
    # outcome (R5-XCUT-04).
    from core.models import NotificationSeverity

    stage.acceptance_owner = acceptance_owner
    stage.save(update_fields=["acceptance_owner"])
    event(release, deployer, "DEPLOY", "", stage=stage)
    started = ReleaseEvent.objects.filter(release=release, action="DEPLOY").exclude(pk=deploy_event.pk).get()
    [notice] = Notification.objects.filter(dedup_key__startswith=f"release-event:{started.pk}:")
    assert notice.recipient == owner and notice.severity == NotificationSeverity.INFO
    assert str(notice.title).endswith(": Stage started")
    # Once deployed, the acceptor is asked by name; the owner reads the outcome (R7-XCUT-02).
    event(release, deployer, "DEPLOYED", "", stage=stage)
    deployed = ReleaseEvent.objects.get(release=release, action="DEPLOYED")
    titles = {
        notice.recipient_id: str(notice.title)
        for notice in Notification.objects.filter(dedup_key__startswith=f"release-event:{deployed.pk}:")
    }
    assert titles[acceptance_owner.pk] == f"Accept stage: {release.code} · {stage.title}"
    assert titles[owner.pk].endswith(": Deployment confirmed")


def test_reassign_release_owner_notifies_and_records_transition(release_setup, user_factory):
    from core.models import AccessRole, AuditEvent

    s = release_setup
    approve_release(actor=s["actor"], release=s["release"])
    new_owner = user_factory(role=None)
    RoleAssignment.objects.create(
        user=new_owner, role=AccessRole.objects.get(pk="RELEASE_TEST"), unit=s["target"].unit
    )

    result = reassign_release_owner(s["release"], s["actor"], new_owner, reason="Owner went on leave")

    assert result.owner_id == new_owner.pk
    assert Notification.objects.filter(
        recipient=new_owner, dedup_key__startswith=f"release-owner-reassigned:{s['release'].pk}:"
    ).exists()
    assert AuditEvent.objects.filter(
        action="WORKFLOW_REASSIGN", object_id=str(s["release"].pk), metadata__to=new_owner.pk
    ).exists()
    with pytest.raises(ValidationError):
        reassign_release_owner(s["release"], s["actor"], new_owner, reason="")


def test_reassign_release_owner_rejects_ineligible_assignee(release_setup, other_unit, user_factory):
    s = release_setup
    approve_release(actor=s["actor"], release=s["release"])
    outsider = user_factory(role="GOVERNANCE_MANAGER", unit=other_unit)
    with pytest.raises(PermissionDenied):
        reassign_release_owner(s["release"], s["actor"], outsider, reason="Out-of-scope attempt")
    s["release"].refresh_from_db()
    assert s["release"].owner_id == s["actor"].pk


def test_administrator_configures_a_manual_executor(release_setup, user_factory, client):
    from django.urls import reverse

    admin = user_factory(role="ADMIN")
    client.force_login(admin)
    response = client.get(reverse("management:release-list"), follow=True)
    assert response.status_code == 200
    assert [key for key, _ in response.context["tabs"]] == ["executors"]
    assert response.context["can_create"]
    response = client.post(
        reverse("management:release-create", args=["executors"]),
        {
            "name": "Manual deploy",
            "unit": str(release_setup["target"].unit_id),
            "manual": "on",
            "enabled": "on",
            "timeout_minutes": 60,
            "protocol_version": 1,
        },
    )
    assert response.status_code == 302, response.context["form"].errors
    executor = ReleaseExecutor.objects.get(name="Manual deploy")
    assert executor.manual and not executor.endpoint


def test_governance_manager_picks_executors_but_cannot_configure_them(release_setup, user_factory, client):
    from django.urls import reverse

    s = release_setup
    manager = user_factory(role="GOVERNANCE_MANAGER", unit=s["target"].unit)
    client.force_login(manager)
    response = client.get(
        reverse("management:release-create", args=["stages"]) + f"?release={s['release'].pk}"
    )
    assert response.status_code == 200
    assert s["executor"] in response.context["form"].fields["executor"].queryset
    assert (
        client.get(reverse("management:release-edit", args=["executors", s["executor"].pk])).status_code
        == 403
    )
    assert client.get(reverse("management:release-create", args=["executors"])).status_code == 403


def test_executor_requires_an_endpoint_unless_manual(release_setup):
    unit = release_setup["target"].unit
    with pytest.raises(ValidationError) as error:
        ReleaseExecutor.objects.create(unit=unit, name="No endpoint", secret="x" * 40)
    assert "endpoint" in error.value.message_dict
    with pytest.raises(ValidationError):
        ReleaseExecutor.objects.create(
            unit=unit, name="Manual activation", manual=True, protocol_version=2, supports_activation=True
        )
    assert ReleaseExecutor.objects.create(unit=unit, name="By hand", manual=True).secret == ""


def test_reader_does_not_see_add_on_release_pages(release_setup, user_factory, client):
    from django.urls import reverse

    s = release_setup
    client.force_login(user_factory(role="VIEWER", unit=s["target"].unit))
    for kind, pk in (("releases", s["release"].pk), ("stages", s["stage"].pk), ("versions", s["new"].pk)):
        response = client.get(reverse("management:release-record", args=[kind, pk]))
        assert response.status_code == 200
        assert not any(group["create"] for group in response.context["groups"]), kind


def test_new_release_leads_to_items_and_versions_inside_releases(release_setup, client):
    from django.urls import reverse

    s = release_setup
    release = Release.objects.create(
        code="R2",
        title="Empty release",
        unit=s["release"].unit,
        owner=s["actor"],
        justification="Improvement",
        acceptance_criteria="Test approved",
        communication="Notify users",
        deployment_plan="Deploy",
        rollback_plan="Restore previous version",
    )
    client.force_login(s["actor"])
    response = client.get(reverse("management:release-record", args=["releases", release.pk]))
    items, stages = response.context["groups"][:2]
    assert items["next_step"] and not stages["next_step"]
    version_url = reverse("management:release-version-create") + f"?release={release.pk}"
    assert items["new_version"] == version_url
    html = response.content.decode()
    assert f'class="ui-button ui-button-primary" href="{items["create"]}' in html.replace("&amp;", "&")
    # Tucked away in a closed workflow popover, as on the other screens (R5-XCUT-04).
    popover = r'<details class="workflow-action col-span-12 md:col-span-6">(<summary\b[^>]*>.*?</summary>)'
    assert any(
        has_control(summary, "Cancel release", tag="summary") for summary in re.findall(popover, html, re.S)
    )
    Release.objects.filter(pk=release.pk).update(state="APPROVED")
    html = client.get(reverse("management:release-record", args=["releases", release.pk])).content.decode()
    assert any(has_control(summary, "Replan", tag="summary") for summary in re.findall(popover, html, re.S))
    Release.objects.filter(pk=release.pk).update(state="DRAFT")

    response = client.get(version_url + f"&target={s['new'].target_key}")
    assert response.status_code == 200
    assert response.context["cancel_url"] == reverse(
        "management:release-record", args=["releases", release.pk]
    )
    assert not getattr(response.wsgi_request, "catalog_navigation_match", None)
    content = {f"content_{key}": value for key, value in s["new"].content.items()}
    response = client.post(
        version_url + f"&target={s['new'].target_key}",
        {"target": s["new"].target_key, "label": "3.0.0", **content},
    )
    version = ItemVersion.objects.get(label="3.0.0")
    assert response.status_code == 302
    assert response.url.startswith(
        reverse("management:release-create", args=["items"]) + f"?release={release.pk}&version={version.pk}"
    )
    html = client.get(response.url).content.decode()  # the item form opens with both chosen (XCUT-11)
    assert (
        f'<option value="{release.pk}" selected>' in html
        and f'<option value="{version.pk}" selected>' in html
    )
    # A completed release takes no new item, as it takes no new stage (R5-XCUT-04).
    Release.objects.filter(pk=s["release"].pk).update(state="COMPLETED")
    offered = client.get(response.url).context["form"].fields["release"].queryset
    assert release in offered and s["release"] not in offered


def test_release_list_offers_a_new_release(release_setup, client):
    from django.urls import reverse

    client.force_login(release_setup["actor"])
    response = client.get(reverse("management:release-workspace", args=["releases"]))
    assert "New release" in response.content.decode()


@pytest.mark.parametrize("result,expected", [("SUCCEEDED", "DEPLOYED"), ("FAILED", "FAILED")])
def test_manual_stage_confirmation_form_records_the_performer(release_setup, client, result, expected):
    from django.urls import reverse

    s = release_setup
    plan_source_execution(s["release"])
    s["executor"].manual, s["executor"].endpoint, s["executor"].secret = True, "", ""
    s["executor"].save()
    approve_release(actor=s["actor"], release=s["release"])
    start_execution(actor=s["actor"], stage=s["stage"])
    s["stage"].executions.update(dispatched_at=timezone.now() - timedelta(minutes=1))
    client.force_login(s["actor"])
    response = client.get(reverse("management:release-record", args=["stages", s["stage"].pk]))
    assert response.context["manual_execution"]
    assert response.context["manual_confirmation"]
    assert response.context["actions"] == [("confirm-result", "Confirm result", True)]
    markup = response.content.decode()
    assert markup.count('name="performed_by"') == markup.count('name="performed_at"') == 1
    assert markup.count('name="result"') == 2
    assert 'value="SUCCEEDED" required' in markup and 'value="FAILED" required' in markup
    assert 'name="result" value="SUCCEEDED" checked' not in markup
    assert 'step="0.001" name="performed_at" value="' in response.content.decode()
    assert response.context["performed_by"] == s["actor"].username
    assert len(response.context["performed_at"]) == 23
    performed_at = timezone.localtime(timezone.now() - timedelta(seconds=5)).replace(microsecond=123000)

    client.post(
        reverse("management:release-action", args=["stages", s["stage"].pk, "confirm-result"]),
        {
            "result": result,
            "notes": "Deployed by hand",
            "performed_by": "Ops team",
            "performed_at": performed_at.isoformat(timespec="milliseconds")[:23],
        },
    )

    s["stage"].refresh_from_db()
    assert (s["stage"].state, s["stage"].actual_end) == (expected, performed_at)
    assert s["stage"].executions.get().state == result
    assert s["stage"].executions.get().result["performed"]["by"] == "Ops team"
    # The record names each item and its result, not its internal key and status code.
    response = client.get(reverse("management:release-record", args=["stages", s["stage"].pk]))
    labels = {item["label"] for item in response.context["executions"][0].display_items}
    assert labels == {str(s["new"]), str(s["service"])}


@pytest.mark.parametrize("result", [None, "", "UNKNOWN"])
def test_stage_confirmation_requires_an_explicit_valid_result(release_setup, client, result):
    from django.urls import reverse

    s = release_setup
    plan_source_execution(s["release"])
    s["executor"].manual, s["executor"].endpoint, s["executor"].secret = True, "", ""
    s["executor"].save()
    approve_release(actor=s["actor"], release=s["release"])
    start_execution(actor=s["actor"], stage=s["stage"])
    client.force_login(s["actor"])
    data = {"notes": "Checked", "performed_by": "Ops", "performed_at": timezone.now().isoformat()}
    if result is not None:
        data["result"] = result
    client.post(reverse("management:release-action", args=["stages", s["stage"].pk, "confirm-result"]), data)
    s["stage"].refresh_from_db()
    assert s["stage"].state == "VERIFYING"
    assert s["stage"].actual_end is None
    assert s["stage"].executions.get().state == "VERIFYING"


def test_stage_result_confirmation_preserves_execution_permission(release_setup, client, user_factory):
    from django.urls import reverse

    from core.models import Role
    from tests.support.client import refused_post

    s = release_setup
    plan_source_execution(s["release"])
    s["executor"].manual, s["executor"].endpoint, s["executor"].secret = True, "", ""
    s["executor"].save()
    approve_release(actor=s["actor"], release=s["release"])
    start_execution(actor=s["actor"], stage=s["stage"])
    reader = user_factory(role=Role.VIEWER, unit=s["target"].unit)
    client.force_login(reader)
    detail = client.get(reverse("management:release-record", args=["stages", s["stage"].pk]))
    assert not detail.context["actions"]
    response = client.post(
        reverse("management:release-action", args=["stages", s["stage"].pk, "confirm-result"]),
        {
            "result": "SUCCEEDED",
            "notes": "Checked",
            "performed_by": "Ops",
            "performed_at": timezone.now().isoformat(),
        },
    )
    assert refused_post(response)
    s["stage"].refresh_from_db()
    assert s["stage"].state == "VERIFYING"


@pytest.mark.browser
@pytest.mark.django_db(transaction=True)
def test_manual_result_form_browser(release_setup, live_server, client, tmp_path):
    import json
    import os
    import subprocess

    from django.urls import reverse

    from tests.support.paths import REPO_ROOT

    s = release_setup
    plan_source_execution(s["release"])
    s["actor"].first_name, s["actor"].last_name = "Dana", "Architect"
    s["actor"].save()
    s["executor"].manual, s["executor"].endpoint, s["executor"].secret = True, "", ""
    s["executor"].save()
    approve_release(actor=s["actor"], release=s["release"])
    start_execution(actor=s["actor"], stage=s["stage"])
    client.force_login(s["actor"])
    (tmp_path / "screenshots").mkdir()
    (tmp_path / "fixture.json").write_text(
        json.dumps(
            {
                "base_url": live_server.url,
                "path": reverse("management:release-record", args=["stages", s["stage"].pk]),
                "session": client.cookies["sessionid"].value,
            }
        )
    )
    result = subprocess.run(
        [
            "podman",
            "run",
            "--rm",
            "--shm-size=1g",
            "--security-opt",
            "label=disable",
            "--network",
            "host",
            "-v",
            f"{REPO_ROOT}:/app:ro",
            "-v",
            f"{tmp_path}:/fixtures:ro",
            "-v",
            f"{tmp_path / 'screenshots'}:/screenshots",
            "-w",
            "/app",
            "-e",
            "NODE_PATH=/work/node_modules",
            os.environ.get("GOVTIC_PLAYWRIGHT_IMAGE", "localhost/govtic-playwright:1.62.1"),
            "node",
            "tests/acceptance/release-confirmation.browser.cjs",
        ],
        capture_output=True,
        text=True,
        timeout=180,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_only_the_owner_who_may_approve_sees_approve_and_others_read_who(release_setup, user_factory, client):
    from django.urls import reverse

    from core.forms import person_label
    from core.models import AccessRole

    s = release_setup
    url = reverse("management:release-record", args=["releases", s["release"].pk])
    client.force_login(s["reviewer"])  # may approve releases, but is not the owner
    response = client.get(url)
    assert "approve-release" not in dict((a[0], a[1]) for a in response.context["actions"])
    assert response.context["next_action"]["responsible"] == person_label(s["actor"])
    assert response.context["next_action"]["can_act"] is False
    client.force_login(s["actor"])
    assert "approve-release" in [a[0] for a in client.get(url).context["actions"]]

    planner = user_factory(role=None)
    planner.first_name, planner.last_name = "Pat", "Planner"
    planner.save()
    role = AccessRole.objects.create(code="RELEASE_PLANNER", name="Release planner")
    role.capabilities.add(*Capability.objects.exclude(code__startswith="governance.release"))
    role.capabilities.add(*Capability.objects.filter(code__in=["governance.releases.read"]))
    RoleAssignment.objects.create(user=planner, role=role, unit=s["release"].unit)
    Release.objects.filter(pk=s["release"].pk).update(owner=planner)
    client.force_login(s["reviewer"])
    [issue] = client.get(url).context["next_action"]["pending"]
    assert issue.startswith("Pat Planner") and person_label(s["reviewer"]) in issue and issue.url
    client.force_login(planner)
    response = client.get(url)
    assert response.context["next_action"]["can_act"] is None
    assert "approve-release" not in [a[0] for a in response.context["actions"]]


@pytest.mark.locale("en")
def test_manual_executor_runs_a_link_only_version(release_actor, release_reviewer, unit, settings):
    settings.RELEASE_ALLOWED_ORIGINS = {"https://executor.example"}
    settings.RELEASE_ALLOWED_PRIVATE_ORIGINS = set()
    product = Product.objects.create(
        name="Linked",
        description="Product",
        purpose="Serve",
        unit=unit,
        owner=release_actor,
        expected_results="X",
    )
    version = create_version(actor=release_actor, target=product, label="1.0.0")
    version.url = "https://example.org/build.zip"
    version.save()
    approve_version(actor=release_reviewer, version=version)
    target = DeploymentTarget.objects.create(unit=unit, environment="TEST", audience="Linked")
    executor = ReleaseExecutor.objects.create(unit=unit, name="By hand", manual=True)
    release = Release.objects.create(
        code="RL",
        title="Linked",
        unit=unit,
        owner=release_actor,
        justification="J",
        acceptance_criteria="A",
        communication="C",
        deployment_plan="D",
        rollback_plan="R",
    )
    stage = ReleaseStage.objects.create(
        release=release,
        position=1,
        title="Manual",
        target=target,
        executor=executor,
        planned_start=timezone.now() - timedelta(minutes=1),
        planned_end=timezone.now() + timedelta(hours=1),
    )
    StageItem.objects.create(stage=stage, item=ReleaseItem.objects.create(release=release, version=version))
    plan_source_execution(release)
    approve_release(actor=release_actor, release=release)
    assert start_execution(actor=release_actor, stage=stage).state == "VERIFYING"
    # An automatic executor still needs the uploaded, verified bytes.
    ReleaseStage.objects.filter(pk=stage.pk).update(
        executor=ReleaseExecutor.objects.create(
            unit=unit, name="CI", endpoint="https://executor.example/deploy", secret="x" * 40
        )
    )
    stage.refresh_from_db()
    assert (
        "Automatic delivery requires an uploaded, verified artifact."
        in readiness(stage, execution=True)["blockers"]
    )


def test_window_conflict_refusal_links_the_change_and_states_its_window(release_setup, unit, client):
    from django.urls import reverse

    from tests.support.releases import make_change

    s = release_setup
    change = make_change(s, unit)
    ChangeAssessment.objects.filter(pk=change.pk).update(status="APPROVED")
    client.force_login(s["actor"])
    response = client.post(
        reverse("management:release-action", args=["releases", s["release"].pk, "approve-release"]),
        follow=True,
    )
    [message] = [str(m) for m in response.context["messages"]]
    assert reverse("management:change-detail", args=[change.pk]) in message
    assert format_date(change.planned_start) in message
    assert window(change.planned_start, change.planned_end)["end"] in message


def test_stage_readiness_shows_the_planning_gate_execution_will_run(release_setup, client):
    from django.urls import reverse

    from work.release_services import reconcile_release_tasks

    s = release_setup
    approve_release(actor=s["actor"], release=s["release"])
    reconcile_release_tasks()  # the release's coordination task, not linked to a plan action
    client.force_login(s["actor"])
    response = client.get(reverse("management:release-record", args=["stages", s["stage"].pk]))
    gate = response.context["planning_gate"]
    assert gate and not response.context["readiness"]["ready"]
    assert 'disabled aria-describedby="stage-readiness"' in response.content.decode()
    with pytest.raises(ValidationError) as refused:
        start_execution(actor=s["actor"], stage=s["stage"])
    assert refused.value.messages == [str(issue) for issue in gate["issues"]]


def test_execution_cannot_bypass_planning_before_the_scheduler_creates_tasks(release_setup):
    from work.models import Task

    s = release_setup
    # Simulate restored/legacy approval data whose task projection has not run yet.
    with patch("work.release_services.reconcile_release_task"):
        approve_release(actor=s["actor"], release=s["release"])
    assert not Task.objects.filter(source_type="release", source_object_id=str(s["release"].pk)).exists()
    with pytest.raises(ValidationError, match="authorized plan action"):
        start_execution(actor=s["actor"], stage=s["stage"])
    assert not ReleaseExecution.objects.filter(stage=s["stage"]).exists()


def test_change_gate_asks_to_link_before_completing(release_setup, unit):
    from django.utils.translation import gettext

    from tests.support.releases import make_change
    from work.project_configuration import planning_gate
    from work.reconciliation import reconcile_responsibilities

    s = release_setup
    change = make_change(s, unit)
    ChangeAssessment.objects.filter(pk=change.pk).update(status="APPROVED")
    reconcile_responsibilities({s["actor"].pk})
    [issue] = planning_gate(change, s["actor"])["issues"]
    assert issue.startswith(
        gettext(
            "Link this change's activity or its routine to an authorized plan action before completing it."
        )
    )


@pytest.mark.locale("pt-br")
def test_release_pages_show_stored_texts_and_values_for_people(release_setup, user_factory, unit, client):
    from django.urls import reverse
    from django.utils.translation import gettext

    from governance.models import Criticality
    from tests.support.releases import make_change

    s = release_setup
    event(s["release"], None, "BLOCKED", "Window expired; replan the step.", s["stage"])
    client.force_login(s["actor"])
    response = client.get(reverse("management:release-record", args=["releases", s["release"].pk]))
    assert response.context["events"][0].notes == "Janela vencida; replaneje a etapa."
    change = make_change(s, unit)
    ChangeAssessment.objects.filter(pk=change.pk).update(
        impact_snapshot={
            "services": [{"id": "1", "label": "Portal", "criticality": "CRITICAL"}],
            "processes": [],
        }
    )
    html = client.get(reverse("management:change-detail", args=[change.pk])).content.decode()
    assert f"{gettext('Criticality:')} {Criticality.CRITICAL.label}" in html
    client.force_login(user_factory(role="ADMIN"))
    response = client.get(reverse("management:release-record", args=["executors", s["executor"].pk]))
    assert (gettext("Unit"), str(unit)) in response.context["fields"]
    form = client.get(reverse("management:release-create", args=["executors"])).content.decode()
    assert 'data-hides-fields="endpoint secret protocol_version supports_activation"' in form


def test_approved_change_shows_stale_authorization(release_setup, unit, client):
    from django.urls import reverse
    from django.utils.translation import gettext

    from governance.services.oversight import assess_change, decide_change
    from tests.support.releases import make_change

    s = release_setup
    change = make_change(s, unit)
    s["stage"].change = change
    s["stage"].planned_start, s["stage"].planned_end = change.planned_start, change.planned_end
    s["stage"].save()
    decide_change(assess_change(change, s["actor"], s["reviewer"]), s["reviewer"], approve=True, notes="Go")
    client.force_login(s["actor"])
    stage_url = reverse("management:release-edit", args=["stages", s["stage"].pk])
    minute = lambda moment: timezone.localtime(moment).strftime("%Y-%m-%dT%H:%M")  # noqa: E731
    data = {
        "release": s["release"].pk,
        "position": 1,
        "title": "Staging",
        "target": s["target"].pk,
        "executor": s["executor"].pk,
        "change": change.pk,
        "planned_start": minute(timezone.now() + timedelta(minutes=2)),
        "planned_end": minute(timezone.now() + timedelta(minutes=15)),
        "required": "on",
    }
    assert client.post(stage_url, data).status_code == 302
    change_url = reverse("management:change-detail", args=[change.pk])
    response = client.get(change_url)
    assert 'id="change-authorization-outdated"' not in response.content.decode()
    assert response.context["next_action"]["step"] == 3

    assert client.post(stage_url, {**data, "required": ""}).status_code == 302
    response = client.get(change_url)
    assert 'id="change-authorization-outdated"' in response.content.decode()
    next_action = response.context["next_action"]
    assert next_action["action"] == gettext("Get a new authorization: resubmit for decision")
    assert next_action["can_act"] and next_action["step"] == 2


def test_draft_next_action_lists_approval_blockers(release_setup, client):
    from django.urls import reverse
    from django.utils.translation import gettext

    s = release_setup
    url = reverse("management:release-record", args=["releases", s["release"].pk])
    client.force_login(s["actor"])
    empty = Release.objects.create(
        code="R0",
        title="Nothing planned",
        unit=s["release"].unit,
        owner=s["actor"],
        justification="J",
        acceptance_criteria="A",
        communication="C",
        deployment_plan="D",
        rollback_plan="R",
    )
    response = client.get(reverse("management:release-record", args=["releases", empty.pk]))
    assert response.context["next_action"]["step"] == 1
    assert (
        gettext("Plan at least one stage before you approve.") in response.context["next_action"]["pending"]
    )
    cancel = reverse("management:release-action", args=["releases", empty.pk, "cancel"])
    response = client.post(cancel, {"notes": "Cancelled before approval."}, follow=True)
    assert response.context["object"].state == Release.State.CANCELLED
    assert gettext("Ready for approval") not in response.content.decode()

    s["executor"].enabled = False
    s["executor"].save()
    other = Product.objects.create(
        name="Y", description="P", purpose="S", unit=s["release"].unit, owner=s["actor"], expected_results="R"
    )
    ReleaseItem.objects.create(
        release=s["release"], version=create_version(actor=s["actor"], target=other, label="1.0.0")
    )
    pending = client.get(url).context["next_action"]["pending"]
    expected = [
        gettext("Executor disabled."),
        gettext("Distribute all items of the release in the stages."),
    ]
    assert all(message in pending for message in expected)
    with pytest.raises(ValidationError) as refused:
        approve_release(actor=s["actor"], release=s["release"])
    assert all(message in refused.value.messages for message in expected)  # all at once


def test_approved_release_next_action_runs_then_accepts_the_stage(release_setup, client):
    from django.urls import reverse
    from django.utils.translation import gettext

    s = release_setup
    plan_source_execution(s["release"])
    approve_release(actor=s["actor"], release=s["release"])
    url = reverse("management:release-record", args=["releases", s["release"].pk])
    client.force_login(s["actor"])
    next_action = client.get(url).context["next_action"]
    assert next_action["action"] == gettext("Run stage %(stage)s") % {"stage": s["stage"].title}
    assert next_action["step"] == 3
    callback(dispatch(start_execution(actor=s["actor"], stage=s["stage"])))
    next_action = client.get(url).context["next_action"]
    assert next_action["action"] == gettext("Accept stage %(stage)s") % {"stage": s["stage"].title}
    assert next_action["viewer_decides"]
    assert next_action["decide_url"] == reverse("management:release-record", args=["stages", s["stage"].pk])
    client.force_login(s["reviewer"])
    assert not client.get(url).context["next_action"]["viewer_decides"]


def test_stage_window_not_started_says_when_it_starts(release_setup):
    from django.utils.translation import gettext

    s = release_setup
    stage = s["stage"]
    stage.planned_start = timezone.now() + timedelta(minutes=10)
    stage.save()
    approve_release(actor=s["actor"], release=s["release"])
    stage.refresh_from_db()
    blockers = readiness(stage, execution=True)["blockers"]
    assert (
        gettext("The window starts at %(start)s; run the stage from then on.")
        % {"start": format_date(stage.planned_start)}
        in blockers
    )
    assert gettext("Outside the authorized window; replan the stage.") not in blockers


def _release_running_a_change(s, unit):
    from tests.support.releases import make_change
    from work.reconciliation import reconcile_responsibilities
    from work.release_services import reconcile_release_tasks

    change = make_change(s, unit)
    s["stage"].change = change
    s["stage"].planned_start, s["stage"].planned_end = change.planned_start, change.planned_end
    s["stage"].save()
    ChangeAssessment.objects.filter(pk=change.pk).update(status="APPROVED")
    reconcile_responsibilities({s["actor"].pk})
    reconcile_release_tasks()  # the release's coordination task, with no plan link of its own
    approve_release(actor=s["actor"], release=s["release"])
    return change


def test_release_inherits_the_plan_coverage_of_its_change(release_setup, unit):
    from django.urls import reverse

    from governance.models import ICTPlanRevision, PlanningAction
    from governance.services.execution_authority import source_tasks
    from tests.support.planning_helpers import plan_execution
    from work.project_configuration import planning_gate

    s = release_setup
    change = _release_running_a_change(s, unit)
    plan_execution(task=source_tasks(change).get())
    assert planning_gate(s["release"], s["actor"]) is None
    action = PlanningAction.objects.get(task_links__task__in=source_tasks(change))
    ICTPlanRevision.objects.filter(pk=action.plan_revision_id).update(state="DRAFT")
    [issue] = planning_gate(s["release"], s["actor"])["issues"]  # the known action, not the cycle list
    assert issue.url == reverse("management:planning-action-projects", args=[action.pk])
    ICTPlanRevision.objects.filter(pk=action.plan_revision_id).update(state="APPROVED")
    assert start_execution(actor=s["actor"], stage=s["stage"]).state == "QUEUED"


def _second_stage_change(s, unit):
    from tests.support.releases import make_change
    from work.reconciliation import reconcile_responsibilities

    change = make_change(s, unit)
    ReleaseStage.objects.create(
        release=s["release"],
        position=2,
        title="Second",
        target=s["target"],
        executor=s["executor"],
        change=change,
        planned_start=change.planned_start,
        planned_end=change.planned_end,
    )
    ChangeAssessment.objects.filter(pk=change.pk).update(status="APPROVED")
    reconcile_responsibilities({s["actor"].pk})
    return change


def test_release_with_one_uncovered_live_change_inherits_nothing(release_setup, unit):
    from governance.services.execution_authority import source_tasks
    from tests.support.planning_helpers import plan_execution
    from tests.support.releases import make_change
    from work.project_configuration import planning_gate
    from work.reconciliation import reconcile_responsibilities
    from work.release_services import reconcile_release_tasks

    s = release_setup
    covered = make_change(s, unit)
    s["stage"].change = covered
    s["stage"].planned_start, s["stage"].planned_end = covered.planned_start, covered.planned_end
    s["stage"].save()
    ChangeAssessment.objects.filter(pk=covered.pk).update(status="APPROVED")
    reconcile_responsibilities({s["actor"].pk})
    plan_execution(task=source_tasks(covered).get())
    _second_stage_change(s, unit)
    reconcile_release_tasks()
    assert planning_gate(s["release"], s["actor"])  # the second change still needs coverage


def test_cancelled_change_no_longer_covers_its_release(release_setup, unit):
    from governance.services.execution_authority import source_tasks
    from governance.services.oversight import close_change
    from tests.support.planning_helpers import plan_execution
    from work.project_configuration import planning_gate

    s = release_setup
    change = _release_running_a_change(s, unit)
    plan_execution(task=source_tasks(change).get())
    assert planning_gate(s["release"], s["actor"]) is None
    close_change(change, s["actor"], outcome="CANCELLED", notes="Dropped")
    assert planning_gate(s["release"], s["actor"])


def test_release_of_an_uncovered_change_stays_blocked(release_setup, unit):
    from work.project_configuration import planning_gate

    s = release_setup
    _release_running_a_change(s, unit)
    assert planning_gate(s["release"], s["actor"])
    with pytest.raises(ValidationError):
        start_execution(actor=s["actor"], stage=s["stage"])


def test_change_shows_its_plan_coverage_from_the_draft_on(release_setup, unit, client):
    from django.urls import reverse

    from governance.services.execution_authority import source_tasks
    from governance.services.oversight import assess_change
    from tests.support.planning_helpers import plan_execution
    from tests.support.releases import make_change
    from work.project_configuration import PLANNING_GATE_TITLES
    from work.reconciliation import reconcile_responsibilities

    s = release_setup
    change = make_change(s, unit)
    url = reverse("management:change-detail", args=[change.pk])
    client.force_login(s["actor"])
    title = PLANNING_GATE_TITLES["governance.changeassessment"]
    assert client.get(url).context["planning_gate"]["title"] == title  # no task yet: what it will need
    reconcile_responsibilities({s["actor"].pk})
    assert client.get(url).context["planning_gate"]["title"] == title
    assess_change(change, s["actor"], s["reviewer"])
    reconcile_responsibilities({s["actor"].pk, s["reviewer"].pk})
    response = client.get(url)
    assert response.context["planning_gate"]["title"] == title  # under decision, its task is a review
    assert 'id="planning-gate"' in response.content.decode()
    plan_execution(task=source_tasks(change).get())
    assert client.get(url).context["planning_gate"] is None


def test_stage_pickers_offer_usable_changes_and_the_stage_release_items(release_setup, unit, client):
    from django.urls import reverse

    from tests.support.releases import make_change

    s = release_setup
    statuses = ("DRAFT", "RETURNED", "REJECTED", "CANCELLED", "IMPLEMENTED", "FAILED", "ASSESSED", "APPROVED")
    changes = {status: make_change(s, unit) for status in statuses}
    for status, change in changes.items():
        ChangeAssessment.objects.filter(pk=change.pk).update(status=status)
    client.force_login(s["actor"])
    url = reverse("management:release-create", args=["stages"]) + f"?release={s['release'].pk}"
    offered = client.get(url).context["form"].fields["change"].queryset
    # Changes in preparation too: every stage is planned before the decision (R4-XCUT-01).
    assert set(offered) == {changes[status] for status in ("DRAFT", "RETURNED", "ASSESSED", "APPROVED")}
    s["stage"].change = changes["FAILED"]  # its own change stays offered
    s["stage"].save()
    offered = client.get(reverse("management:release-edit", args=["stages", s["stage"].pk])).context["form"]
    assert changes["FAILED"] in offered.fields["change"].queryset

    other = Release.objects.create(
        code="R9",
        title="Other",
        unit=unit,
        owner=s["actor"],
        justification="J",
        acceptance_criteria="A",
        communication="C",
        deployment_plan="D",
        rollback_plan="R",
    )
    ReleaseItem.objects.create(release=other, version=s["old"])
    url = reverse("management:release-create", args=["stage-items"]) + f"?stage={s['stage'].pk}"
    items = client.get(url).context["form"].fields["item"].queryset
    assert set(items) == set(ReleaseItem.objects.filter(release=s["release"]))


def test_a_stage_item_added_from_its_stage_returns_there_and_opens_its_records(release_setup, client):
    from django.urls import reverse

    s = release_setup
    second = ReleaseStage.objects.create(
        release=s["release"],
        position=2,
        title="Production",
        target=s["target"],
        executor=s["executor"],
        planned_start=timezone.now() + timedelta(hours=2),
        planned_end=timezone.now() + timedelta(hours=3),
    )
    closed = Release.objects.create(
        code="R8",
        title="Closed",
        unit=s["release"].unit,
        owner=s["actor"],
        justification="J",
        acceptance_criteria="A",
        communication="C",
        deployment_plan="D",
        rollback_plan="R",
    )
    old_stage = ReleaseStage.objects.create(
        release=closed,
        position=1,
        title="Old",
        target=s["target"],
        executor=s["executor"],
        planned_start=timezone.now(),
        planned_end=timezone.now() + timedelta(hours=1),
    )
    Release.objects.filter(pk=closed.pk).update(state=Release.State.COMPLETED)
    client.force_login(s["actor"])
    create = reverse("management:release-create", args=["stage-items"]) + f"?stage={second.pk}"
    # A completed release's stages take no new item (R7-XCUT-01).
    stages = client.get(create).context["form"].fields["stage"].queryset
    assert second in stages and old_stage not in stages
    item = s["release"].items.first()
    response = client.post(create, {"stage": second.pk, "item": item.pk}, follow=True)
    # Back to the stage it was added from, as a stage to its change.
    assert response.redirect_chain[-1][0].split("?")[0] == reverse(
        "management:release-record", args=["stages", second.pk]
    )
    assert [str(message) for message in response.context["messages"]] == ["Item added."]
    # Its stage and item open from it.
    added = StageItem.objects.get(stage=second)
    html = client.get(reverse("management:release-record", args=["stage-items", added.pk])).content.decode()
    for kind, pk in (("stages", second.pk), ("items", item.pk)):
        assert f'<a href="{reverse("management:release-record", args=[kind, pk])}' in html


@pytest.mark.locale("pt-br")
def test_new_target_offers_the_general_audience_in_the_reader_language(release_setup, unit, client):
    from django.urls import reverse
    from django.utils.translation import gettext

    client.force_login(release_setup["actor"])
    url = reverse("management:release-create", args=["targets"])
    assert client.get(url).context["form"]["audience"].value() == gettext("General") == "Geral"
    response = client.post(url, {"unit": unit.pk, "environment": "PRODUCTION", "audience": "Geral"})
    assert response.status_code == 302, response.context["form"].errors
    target = DeploymentTarget.objects.get(environment="PRODUCTION")
    assert target.audience == "General"  # the stored identifier the catalog projection reads
    assert str(target) == f"{target.get_environment_display()} / Geral"


def test_administrator_reaches_release_executors_from_settings(release_setup, user_factory, client):
    from django.urls import reverse
    from django.utils.translation import gettext

    s = release_setup
    executors = reverse("management:release-workspace", args=["executors"])
    client.force_login(user_factory(role="ADMIN"))
    assert f'href="{executors}' in client.get(reverse("management:settings-overview")).content.decode()
    form = client.get(reverse("management:release-create", args=["executors"])).content.decode()
    assert 'data-hides-fields="endpoint secret protocol_version supports_activation"' in form
    response = client.post(  # hidden for a manual executor, the protocol fields are not posted
        reverse("management:release-create", args=["executors"]),
        {
            "name": "By hand",
            "unit": str(s["target"].unit_id),
            "manual": "on",
            "enabled": "on",
            "timeout_minutes": 60,
        },
    )
    assert response.status_code == 302, response.context["form"].errors
    assert ReleaseExecutor.objects.get(name="By hand").protocol_version == 1

    client.force_login(user_factory(role="GOVERNANCE_MANAGER", unit=s["target"].unit))
    response = client.get(executors)
    assert not response.context["can_create"]
    assert gettext("Ask the Administrator") in response.content.decode()
    assert f'href="{executors}' not in client.get(reverse("management:settings-overview")).content.decode()


def test_edit_release_preserves_existing_owner_and_event_action_labels(release_setup, client):
    from django.urls import reverse

    from governance.release_models import ReleaseEvent

    s = release_setup
    assert s["release"].owner_id == s["actor"].pk
    client.force_login(s["reviewer"])
    response = client.get(reverse("management:release-edit", args=["releases", s["release"].pk]))
    assert response.status_code == 200
    assert response.context["form"]["owner"].value() == s["actor"].pk

    for action in ("FUNCTIONAL_ACCEPTANCE", "ACTIVATE", "DEACTIVATE"):
        event = ReleaseEvent(release=s["release"], actor=s["actor"], action=action, notes="n")
        assert event.action_label != action


@pytest.mark.locale("pt-br")
def test_release_event_action_labels_translate_in_pt_br(release_setup):
    from django.utils import translation

    from governance.release_models import ReleaseEvent

    s = release_setup
    expected_pt = {
        "APPROVED": "Implantação aprovada",
        "DEPLOY": "Etapa iniciada",
        "DEPLOYED": "Implantação confirmada",
        "FUNCTIONAL_ACCEPTANCE": "Aceite funcional registrado.",
        "ACTIVATE": "Ativação solicitada.",
        "DEACTIVATE": "Desativação solicitada.",
        "ACCEPTED": "Etapa aceita e disponibilizada",
        "COMPLETED": "Implantação concluída",
        "REPLANNED": "Implantação replanejada",
        "ROLLBACK": "Reversão solicitada",
        "ROLLED_BACK": "Reversão confirmada",
        "FAILED": "Falha confirmada",
        "BLOCKED": "Etapa bloqueada",
        "VERIFYING": "Aguardando confirmação",
        "CANCELLED": "Implantação cancelada",
    }
    for action, pt_label in expected_pt.items():
        event = ReleaseEvent(release=s["release"], actor=s["actor"], action=action, notes="n")
        with translation.override("en"):
            en_label = str(event.action_label)
        localized = str(event.action_label)
        assert localized != action
        assert localized != en_label
        assert localized == pt_label
