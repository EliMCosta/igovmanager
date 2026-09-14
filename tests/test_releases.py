import hashlib
import json
from datetime import timedelta
from unittest.mock import patch

import httpx
import pytest
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.files.base import ContentFile
from django.utils import timezone

from core.models import AccessRole, Capability, RoleAssignment
from governance.models import Product, Service
from governance.release_models import (
    DeploymentState,
    DeploymentTarget,
    ItemVersion,
    Release,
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
    readiness,
    replan_release,
    start_execution,
)
from integrations.release_models import ReleaseExecution, ReleaseExecutor
from integrations.release_transport import apply_callback, dispatch_release, signature

pytestmark = pytest.mark.django_db


@pytest.fixture
def release_actor(user_factory, unit):
    actor = user_factory(role=None)
    role = AccessRole.objects.create(code="RELEASE_TEST", name="Responsável de releases")
    role.capabilities.add(*Capability.objects.all())
    RoleAssignment.objects.create(user=actor, role=role, unit=unit)
    return actor


@pytest.fixture
def release_reviewer(user_factory, release_actor, unit):
    reviewer = user_factory(role=None)
    RoleAssignment.objects.create(user=reviewer, role=AccessRole.objects.get(pk="RELEASE_TEST"), unit=unit)
    return reviewer


@pytest.fixture
def release_setup(release_actor, release_reviewer, unit, settings):
    settings.RELEASE_ALLOWED_ORIGINS = {"https://executor.example"}
    settings.RELEASE_ALLOWED_PRIVATE_ORIGINS = set()
    settings.RELEASE_CALLBACK_BASE_URL = "https://govtic.example"
    product = Product.objects.create(
        name="X",
        description="Produto",
        purpose="Atender",
        unit=unit,
        owner=release_actor,
        expected_results="Serviço digital",
    )
    service = Service.objects.create(
        name="Serviços Online", description="Atendimento digital", unit=unit, service_type="BUSINESS"
    )
    old = create_version(actor=release_actor, target=product, label="1.0")
    approve_version(actor=release_reviewer, version=old)
    new = create_version(actor=release_actor, target=product, label="2.0", origin=old)
    approve_version(actor=release_reviewer, version=new)
    sv = create_version(actor=release_actor, target=service, label="2")
    VersionDependency.objects.create(source=sv, accepted_version=new)
    approve_version(actor=release_reviewer, version=sv)
    target = DeploymentTarget.objects.create(unit=unit, environment="TEST", audience="Geral")
    executor = ReleaseExecutor.objects.create(
        unit=unit, name="CI", endpoint="https://executor.example/deploy", secret="x" * 40
    )
    release = Release.objects.create(
        code="R1",
        title="Serviços Online 2",
        unit=unit,
        owner=release_actor,
        justification="Evolução",
        acceptance_criteria="Teste aprovado",
        communication="Avisar usuários",
        deployment_plan="Implantar",
        rollback_plan="Restaurar versão anterior",
    )
    stage = ReleaseStage.objects.create(
        release=release,
        position=1,
        title="Homologação",
        target=target,
        executor=executor,
        planned_start=timezone.now() - timedelta(minutes=1),
        planned_end=timezone.now() + timedelta(hours=1),
    )
    for version in [new, sv]:
        item = ReleaseItem.objects.create(release=release, version=version)
        StageItem.objects.create(stage=stage, item=item)
    return {
        "actor": release_actor,
        "reviewer": release_reviewer,
        "old": old,
        "new": new,
        "service": sv,
        "target": target,
        "release": release,
        "stage": stage,
        "executor": executor,
    }


def callback(operation, status="SUCCEEDED", sequence=1, failed=None):
    data = {
        "schema_version": 1,
        "operation_id": str(operation.pk),
        "event_id": f"event-{sequence}",
        "sequence": sequence,
        "status": status,
        "items": [
            {
                "item_key": item["item_key"],
                "version_id": item["version_id"],
                "status": "FAILED" if item["item_key"] == failed else "SUCCEEDED",
                "evidence": "Resultado verificado",
            }
            for item in operation.payload["items"]
        ],
    }
    return apply_callback(
        execution_id=operation.pk, data=data, digest=hashlib.sha256(json.dumps(data).encode()).hexdigest()
    )


def dispatch(operation):
    with (
        patch("integrations.release_transport.validate_endpoint", return_value="203.0.113.8"),
        patch("httpx.HTTPTransport.handle_request", autospec=True, return_value=httpx.Response(202)) as post,
    ):
        dispatch_release({"execution_id": str(operation.pk)})
        post.assert_called_once()
    operation.refresh_from_db()
    return operation


@pytest.mark.parametrize("status_code", [200, 202, 302, 500])
def test_dispatch_builds_signed_request_with_pinned_ip_and_original_sni(release_setup, status_code):
    s = release_setup
    approve_release(actor=s["actor"], release=s["release"])
    operation = start_execution(actor=s["actor"], stage=s["stage"])
    with (
        patch("core.outbound.socket.getaddrinfo", return_value=[(0, 0, 0, "", ("8.8.8.8", 443))]),
        patch(
            "httpx.HTTPTransport.handle_request",
            autospec=True,
            return_value=httpx.Response(status_code, headers={"Location": "https://other.example/"}),
        ) as transport,
    ):
        dispatch_release({"execution_id": str(operation.pk)})
        dispatch_release({"execution_id": str(operation.pk)})
        transport.assert_called_once()
    sent = transport.call_args.args[1]
    assert sent.method == "POST"
    assert str(sent.url) == "https://8.8.8.8/deploy"
    assert sent.headers["Host"] == "executor.example"
    assert sent.extensions["sni_hostname"] == "executor.example"
    assert sent.headers["Idempotency-Key"] == str(operation.pk)
    assert json.loads(sent.content) == operation.payload
    assert sent.headers["X-GovTIC-Signature"] == signature(
        s["executor"].secret, sent.content, sent.headers["X-GovTIC-Timestamp"]
    )
    operation.refresh_from_db()
    assert operation.state == ("RUNNING" if status_code in {200, 202} else "VERIFYING")


def test_versions_are_immutable_and_unique(release_setup):
    v = ItemVersion.objects.get(pk=release_setup["new"].pk)
    v.content["description"] = "Alterado"
    with pytest.raises(ValidationError, match="imutável"):
        v.save()
    with pytest.raises(ValidationError):
        create_version(actor=release_setup["actor"], target=v.target, label="2.0")
    with pytest.raises(ValidationError, match="imutáveis"):
        VersionDependency.objects.create(source=v, accepted_version=release_setup["service"])


def test_approved_dependency_cannot_be_deleted(release_setup):
    dep = VersionDependency.objects.get(source=release_setup["service"])
    with pytest.raises(ValidationError, match="imutáveis"):
        VersionDependency.objects.filter(pk=dep.pk).delete()


def test_dependency_cycle_is_rejected_between_development_versions(release_setup):
    s = release_setup
    left = Service.objects.create(
        name="Esquerda", description="Serviço técnico", unit=s["target"].unit, service_type="TECHNICAL"
    )
    right = Service.objects.create(
        name="Direita", description="Serviço técnico", unit=s["target"].unit, service_type="TECHNICAL"
    )
    lv = create_version(actor=s["actor"], target=left, label="create")
    rv = create_version(actor=s["actor"], target=right, label="create")
    VersionDependency.objects.create(source=lv, accepted_version=rv)
    with pytest.raises(ValidationError, match="ciclo"):
        VersionDependency.objects.create(source=rv, accepted_version=lv)


def test_release_read_permission_does_not_expose_executor_or_results(release_setup, client):
    from rest_framework.test import APIRequestFactory

    from governance.release_api import ReleaseSerializer, scoped

    s = release_setup
    role = s["actor"].role_assignments.get().role
    role.capabilities.remove(*Capability.objects.filter(code__startswith="operation.release_executors."))
    role.capabilities.remove(*Capability.objects.filter(code__startswith="governance.release_execution."))
    # Permissions are evaluated from a fresh user, as on an HTTP request.
    actor = type(s["actor"]).objects.get(pk=s["actor"].pk)
    assert not scoped(actor, ReleaseExecutor).exists()
    assert not scoped(actor, ReleaseExecution).exists()
    request = APIRequestFactory().get("/")
    request.user = actor
    assert ReleaseSerializer(s["release"], context={"request": request}).data["id"] == str(s["release"].pk)
    client.force_login(actor)
    response = client.get(f"/management/releases/records/stages/{s['stage'].pk}/")
    assert response.status_code == 200
    assert "Sem acesso ao registro" in response.content.decode()
    assert "x" * 40 not in response.content.decode()


def test_full_release_separates_installed_from_available(release_setup):
    s = release_setup
    approve_release(actor=s["actor"], release=s["release"])
    op = dispatch(start_execution(actor=s["actor"], stage=s["stage"]))
    assert op.state == "RUNNING"
    callback(op)
    assert DeploymentState.objects.filter(installed=s["new"], available__isnull=True).exists()
    accept_stage(actor=s["actor"], stage=s["stage"], notes="Critérios atendidos")
    assert DeploymentState.objects.filter(available=s["new"]).exists()
    s["release"].refresh_from_db()
    assert s["release"].state == "COMPLETED"


def test_reversing_completed_release_reopens_it_until_result(release_setup):
    from governance.services.releases import close_release

    s = release_setup
    confirm_baseline(actor=s["actor"], target=s["target"], version=s["old"], notes="Inventário")
    approve_release(actor=s["actor"], release=s["release"])
    callback(dispatch(start_execution(actor=s["actor"], stage=s["stage"])))
    accept_stage(actor=s["actor"], stage=s["stage"], notes="Aceite")
    operation = start_execution(actor=s["actor"], stage=s["stage"], action="ROLLBACK", notes="Reverter")
    s["release"].refresh_from_db()
    assert s["release"].state == "RUNNING"
    assert s["release"].completed_at is None
    with pytest.raises(ValidationError, match="resultados"):
        close_release(actor=s["actor"], release=s["release"], notes="Encerrar")
    callback(dispatch(operation))
    s["stage"].refresh_from_db()
    assert s["stage"].state == "ROLLED_BACK"
    close_release(actor=s["actor"], release=s["release"], notes="Reversão confirmada e resultados aceitos")
    s["stage"].refresh_from_db()
    assert s["stage"].state == "ROLLED_BACK"


@pytest.mark.parametrize("stage_state", ["DEPLOYED", "ACCEPTED", "FAILED", "FAILED_ROLLBACK"])
def test_cancelled_rollback_preserves_stage_and_can_retry(release_setup, stage_state):
    from governance.services.releases import schedule_releases

    s = release_setup
    approve_release(actor=s["actor"], release=s["release"])
    deployment = dispatch(start_execution(actor=s["actor"], stage=s["stage"]))
    callback(
        deployment,
        status="FAILED" if stage_state == "FAILED" else "SUCCEEDED",
        failed=s["service"].target_key if stage_state == "FAILED" else None,
    )
    if stage_state in {"ACCEPTED", "FAILED_ROLLBACK"}:
        accept_stage(actor=s["actor"], stage=s["stage"], notes="Aceite")
    if stage_state == "FAILED_ROLLBACK":
        rollback = dispatch(
            start_execution(actor=s["actor"], stage=s["stage"], action="ROLLBACK", notes="Reverter")
        )
        callback(rollback, status="FAILED", failed=s["service"].target_key)

    s["stage"].refresh_from_db()
    previous_state = s["stage"].state
    before = list(DeploymentState.objects.order_by("pk").values())
    rollback = start_execution(actor=s["actor"], stage=s["stage"], action="ROLLBACK", notes="Reverter")
    s["executor"].enabled = False
    s["executor"].save()
    with (
        patch("integrations.release_transport.validate_endpoint", return_value="203.0.113.8"),
        patch("httpx.HTTPTransport.handle_request", autospec=True, return_value=httpx.Response(202)) as post,
    ):
        dispatch_release({"execution_id": str(rollback.pk)})
        post.assert_not_called()
    rollback.refresh_from_db()
    s["stage"].refresh_from_db()
    assert rollback.state == "CANCELLED"
    assert s["stage"].state == previous_state
    assert list(DeploymentState.objects.order_by("pk").values()) == before

    s["executor"].enabled = True
    s["executor"].save()
    count = s["stage"].executions.count()
    schedule_releases()
    assert s["stage"].executions.count() == count
    retry = dispatch(
        start_execution(actor=s["actor"], stage=s["stage"], action="ROLLBACK", notes="Tentar novamente")
    )
    callback(retry)
    s["stage"].refresh_from_db()
    assert s["stage"].state == "ROLLED_BACK"


def test_rollback_stages_in_reverse_order(release_setup):
    s = release_setup
    confirm_baseline(actor=s["actor"], target=s["target"], version=s["old"], notes="Inventário")
    later = ReleaseStage.objects.create(
        release=s["release"],
        position=2,
        title="Segunda etapa",
        target=s["target"],
        executor=s["executor"],
        planned_start=s["stage"].planned_start,
        planned_end=s["stage"].planned_end,
    )
    for item in s["release"].items.all():
        StageItem.objects.create(stage=later, item=item)
    approve_release(actor=s["actor"], release=s["release"])
    for stage in (s["stage"], later):
        callback(dispatch(start_execution(actor=s["actor"], stage=stage)))
        accept_stage(actor=s["actor"], stage=stage, notes="Aceite")

    with pytest.raises(ValidationError, match="etapas posteriores"):
        start_execution(actor=s["actor"], stage=s["stage"], action="ROLLBACK", notes="Reverter")
    for stage in (later, s["stage"]):
        operation = dispatch(
            start_execution(actor=s["actor"], stage=stage, action="ROLLBACK", notes="Reverter")
        )
        assert operation.state == "RUNNING"
        callback(operation)
        stage.refresh_from_db()
        assert stage.state == "ROLLED_BACK"
    state = DeploymentState.objects.get(target_environment=s["target"], product=s["new"].product)
    assert state.installed_id == state.available_id == s["old"].pk


@pytest.mark.parametrize("same_versions", [False, True])
def test_rollback_cannot_overwrite_a_later_release(release_setup, same_versions):
    s = release_setup
    confirm_baseline(actor=s["actor"], target=s["target"], version=s["old"], notes="Inventário")
    approve_release(actor=s["actor"], release=s["release"])
    callback(dispatch(start_execution(actor=s["actor"], stage=s["stage"])))
    accept_stage(actor=s["actor"], stage=s["stage"], notes="Aceite")
    versions = [s["new"], s["service"]]
    if not same_versions:
        versions = [
            approve_version(
                actor=s["reviewer"],
                version=create_version(actor=s["actor"], target=version.target, label="3.0"),
            )
            for version in versions
        ]
    later_release = Release.objects.create(
        code="R2",
        title="Lançamento posterior",
        unit=s["target"].unit,
        owner=s["actor"],
        justification="Evolução",
        acceptance_criteria="Teste aprovado",
        communication="Avisar usuários",
        deployment_plan="Implantar",
        rollback_plan="Restaurar versão anterior",
    )
    later = ReleaseStage.objects.create(
        release=later_release,
        position=1,
        title="Etapa posterior",
        target=s["target"],
        executor=s["executor"],
        planned_start=s["stage"].planned_start,
        planned_end=s["stage"].planned_end,
    )
    for version in versions:
        StageItem.objects.create(
            stage=later, item=ReleaseItem.objects.create(release=later_release, version=version)
        )
    approve_release(actor=s["actor"], release=later_release)
    callback(dispatch(start_execution(actor=s["actor"], stage=later)))
    accept_stage(actor=s["actor"], stage=later, notes="Aceite")

    with pytest.raises(ValidationError, match="implantação posterior"):
        start_execution(actor=s["actor"], stage=s["stage"], action="ROLLBACK", notes="Reverter")
    assert not s["stage"].executions.filter(action="ROLLBACK").exists()
    state = DeploymentState.objects.get(target_environment=s["target"], product=s["new"].product)
    assert state.installed_id == state.available_id == versions[0].pk

    # Once the newer release is reverted, the older release can also be restored.
    for stage in (later, s["stage"]):
        operation = dispatch(
            start_execution(actor=s["actor"], stage=stage, action="ROLLBACK", notes="Reverter")
        )
        assert operation.state == "RUNNING"
        callback(operation)
    state.refresh_from_db()
    assert state.installed_id == state.available_id == s["old"].pk


def test_changed_executor_endpoint_invalidates_release_approval(release_setup):
    s = release_setup
    approve_release(actor=s["actor"], release=s["release"])
    s["executor"].endpoint = "https://executor.example/other"
    s["executor"].save()
    with pytest.raises(ValidationError, match="planejamento mudou"):
        start_execution(actor=s["actor"], stage=s["stage"])


def test_cancel_and_retire_keep_records_and_reject_active_versions(release_setup):
    from governance.services.releases import cancel_release, retire_version

    s = release_setup
    with pytest.raises(ValidationError, match="lançamento aberto"):
        retire_version(actor=s["actor"], version=s["new"])
    cancel_release(actor=s["actor"], release=s["release"], notes="Substituído no planejamento")
    assert retire_version(actor=s["actor"], version=s["new"]).state == "RETIRED"
    assert Release.objects.filter(pk=s["release"].pk, state="CANCELLED").exists()


def test_native_document_revocation_blocks_availability(release_setup, client):
    from compliance.models import SCFCatalogRelease
    from governance.models import GuidingDocument, GuidingDocumentRevision
    from governance.services.guiding_documents import revoke_revision

    s = release_setup
    catalog = SCFCatalogRelease.objects.create(
        version="release-norma", source_hash="a" * 64, source_name="fixture.csv", imported_by=s["actor"]
    )
    document = GuidingDocument.objects.create(
        code="NORMA", kind="POLICY", unit=s["target"].unit, owner=s["actor"]
    )
    revision = GuidingDocumentRevision.objects.create(
        document=document,
        revision=1,
        title="Norma",
        summary="Regras",
        issuer="Órgão",
        reference="NORMA-1",
        catalog_release=catalog,
        source_kind="FILE",
        file=ContentFile(b"Norma", name="norma.txt"),
        size=5,
        source_sha256=hashlib.sha256(b"Norma").hexdigest(),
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
        assert b"".join(response.streaming_content) == b"Norma"
    with revision.file.open("wb") as stored:
        stored.write(b"wrong")
    for url in downloads:
        response = client.get(url)
        assert response.status_code == 409 and b"wrong" not in response.content
    with revision.file.open("wb") as stored:
        stored.write(b"Norma")
    version = create_version(actor=s["actor"], target=document, label="primeira", guiding_revision=revision)
    with pytest.raises(ValidationError, match="aprovad"):
        approve_version(actor=s["reviewer"], version=version)
    # Native review/segregation is covered in test_grc_governance; reuse its approved state here.
    GuidingDocumentRevision.objects.filter(pk=revision.pk).update(state="APPROVED")
    version = approve_version(actor=s["reviewer"], version=version)
    item = ReleaseItem.objects.create(release=s["release"], version=version)
    StageItem.objects.create(stage=s["stage"], item=item)
    approve_release(actor=s["actor"], release=s["release"])
    callback(dispatch(start_execution(actor=s["actor"], stage=s["stage"])))
    revoke_revision(revision, s["actor"], reason="Norma retirada")
    with pytest.raises(ValidationError, match="vigência"):
        accept_stage(actor=s["actor"], stage=s["stage"], notes="Aceitar")
    assert not DeploymentState.objects.filter(available=version).exists()


def test_partial_failure_and_rollback_preserve_per_item_state(release_setup):
    s = release_setup
    confirm_baseline(
        actor=s["actor"], target=s["target"], version=s["old"], notes="Situação inicial observada"
    )
    approve_release(actor=s["actor"], release=s["release"])
    op = dispatch(start_execution(actor=s["actor"], stage=s["stage"]))
    callback(op, "FAILED", failed=s["service"].target_key)
    state = DeploymentState.objects.get(target_environment=s["target"], product=s["new"].product)
    assert state.installed_id == s["new"].pk
    assert state.available_id == s["old"].pk
    reverse = dispatch(
        start_execution(actor=s["actor"], stage=s["stage"], action="ROLLBACK", notes="Falha do serviço")
    )
    callback(reverse)
    state.refresh_from_db()
    assert state.installed_id == state.available_id == s["old"].pk


def test_timeout_does_not_retry_or_assume_success(release_setup):
    s = release_setup
    approve_release(actor=s["actor"], release=s["release"])
    op = start_execution(actor=s["actor"], stage=s["stage"])
    with (
        patch("integrations.release_transport.validate_endpoint", return_value="203.0.113.8"),
        patch(
            "httpx.HTTPTransport.handle_request", autospec=True, side_effect=httpx.ReadTimeout("timeout")
        ) as post,
    ):
        dispatch_release({"execution_id": str(op.pk)})
        dispatch_release({"execution_id": str(op.pk)})
        assert post.call_count == 1
    op.refresh_from_db()
    assert op.state == "VERIFYING"
    assert not DeploymentState.objects.exists()
    with pytest.raises(ValidationError, match="pendente"):
        start_execution(actor=s["actor"], stage=s["stage"])
    callback(op)
    op.refresh_from_db()
    assert op.state == "SUCCEEDED"


def test_callback_dedup_and_late_events(release_setup):
    s = release_setup
    approve_release(actor=s["actor"], release=s["release"])
    op = dispatch(start_execution(actor=s["actor"], stage=s["stage"]))
    callback(op, sequence=2)
    assert callback(op, sequence=2)["duplicate"]
    assert callback(op, sequence=1)["ignored"]
    with pytest.raises(ValidationError, match="novos resultados"):
        callback(op, sequence=3)


def test_production_requires_change_and_prior_homologation(release_setup):
    s = release_setup
    prod = DeploymentTarget.objects.create(unit=s["target"].unit, environment="PRODUCTION")
    s["stage"].target = prod
    s["stage"].save()
    report = readiness(s["stage"])
    assert not report["ready"]
    assert any("mudança aprovada" in msg for msg in report["blockers"])
    assert any("Homologação" in msg for msg in report["blockers"])


def test_replanning_clears_approval(release_setup):
    s = release_setup
    approve_release(actor=s["actor"], release=s["release"])
    s["stage"].planned_end += timedelta(days=1)
    with pytest.raises(ValidationError, match="Replaneje"):
        s["stage"].save()
    result = replan_release(actor=s["actor"], release=s["release"], notes="Novo cronograma")
    assert result.state == "DRAFT"
    assert result.approved_at is None


def test_incompatible_dependency_blocks_release(release_setup):
    s = release_setup
    StageItem.objects.filter(stage=s["stage"], item__version=s["new"]).delete()
    with pytest.raises(ValidationError, match="Dependência"):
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
    response = client.get("/api/v1/versions/")
    assert response.status_code == 200
    response = client.get("/api/v1/release-executors/")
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
        "title": "Nova etapa",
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
    data.update(unit=str(release.unit_id), owner=release.owner_id, title="Título editado")
    response = client.post(reverse("management:release-edit", args=["releases", release.pk]), data)
    assert response.status_code == 302, response.content[:2000]
    release.refresh_from_db()
    assert release.title == "Título editado"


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
    draft = create_version(actor=s["actor"], target=s["service"].target, label="draft")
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
            title="Entregas",
            description="Validar formulário",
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
    url = (
        reverse("management:release-workspace", args=["versions"]) + f"?target=guiding_document:{document.pk}"
    )
    assert f'href="{url}"' in response.content.decode()
    assert client.get(url).status_code == 200


@pytest.mark.parametrize("disabled", [False, True])
@pytest.mark.parametrize("object_type", ["work.project", "governance.changeassessment"])
def test_release_relations_respect_module_availability(disabled, object_type):
    from types import SimpleNamespace

    from django.template import Context, Template
    from django.test import RequestFactory

    from core.module_access import ModuleAvailability

    request = RequestFactory().get("/management/")
    request.user = object()
    request.module_availability = ModuleAvailability(["releases"] if disabled else [])
    obj = SimpleNamespace(pk="record-id", _meta=SimpleNamespace(label_lower=object_type))
    stage = ReleaseStage(pk="00000000-0000-0000-0000-000000000001", planned_start=timezone.now())
    stage.release = Release(code="LINK", title="Release vinculado")
    stage.title = "Etapa vinculada"
    with (
        patch("work.release_services.project_release_rows", return_value=[{"title": "Etapa vinculada"}]),
        patch("governance.release_api.scoped") as scoped,
    ):
        scoped.return_value.filter.return_value.select_related.return_value = [stage]
        body = Template("{% load release_links %}{% release_relations obj %}").render(
            Context({"request": request, "obj": obj})
        )
    assert ("Etapa vinculada" in body) is not disabled


def test_api_rejects_cross_scope_references(release_setup, other_unit, client):
    s = release_setup
    hidden = Product.objects.create(
        name="Oculto",
        description="Confidencial",
        purpose="Interno",
        expected_results="Resultado",
        unit=other_unit,
        owner=s["actor"],
    )
    client.force_login(s["actor"])
    response = client.post(
        "/api/v1/versions/", {"product": str(hidden.pk), "label": "1"}, content_type="application/json"
    )
    assert response.status_code == 400
    assert not ItemVersion.objects.filter(product=hidden).exists()


def test_signed_callback_checks_signature_and_sequence(release_setup, client):
    import time

    from django.urls import reverse

    from integrations.release_transport import signature

    s = release_setup
    approve_release(actor=s["actor"], release=s["release"])
    op = dispatch(start_execution(actor=s["actor"], stage=s["stage"]))
    body = json.dumps(
        {
            "schema_version": 1,
            "operation_id": str(op.pk),
            "event_id": "running-1",
            "sequence": 1,
            "status": "RUNNING",
        }
    ).encode()
    stamp = str(int(time.time()))
    url = reverse("release-callback", args=[op.pk])
    assert (
        client.post(url, body, content_type="application/json", HTTP_X_GOVTIC_TIMESTAMP=stamp).status_code
        == 401
    )
    response = client.post(
        url,
        body,
        content_type="application/json",
        HTTP_X_GOVTIC_TIMESTAMP=stamp,
        HTTP_X_GOVTIC_SIGNATURE=signature(s["executor"].secret, body, stamp),
    )
    assert response.status_code == 202, response.content


def test_scheduler_and_responsibilities(release_setup):
    from governance.services.releases import schedule_releases
    from work.models import Task

    s = release_setup
    approve_release(actor=s["actor"], release=s["release"])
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
    pilot = DeploymentTarget.objects.create(
        unit=s["target"].unit, environment="PRODUCTION", audience="Piloto"
    )
    confirm_baseline(actor=s["actor"], target=general, version=s["old"], notes="Inventário geral")
    confirm_baseline(actor=s["actor"], target=pilot, version=s["new"], notes="Inventário piloto")
    assert DeploymentState.objects.get(target_environment=general).installed_id == s["old"].pk
    assert DeploymentState.objects.get(target_environment=pilot).installed_id == s["new"].pk
    client.force_login(s["actor"])
    response = client.get("/api/v1/deployment-states/", HTTP_ACCEPT_LANGUAGE=language)
    assert response.status_code == 200
    assert [row["available"] for row in response.json()["results"]] == [str(s["old"].pk)]
    response = client.get("/api/v1/deployment-states/?audience=Piloto", HTTP_ACCEPT_LANGUAGE=language)
    assert [row["available"] for row in response.json()["results"]] == [str(s["new"].pk)]


def test_catalog_changes_require_a_version_after_confirmation(release_setup):
    from django.forms.models import model_to_dict

    from governance.forms import ProductForm

    s = release_setup
    confirm_baseline(actor=s["actor"], target=s["target"], version=s["old"], notes="Inventário")
    product = Product.objects.get(pk=s["old"].product_id)
    product.description = "Bypass"
    with pytest.raises(ValidationError, match="nova versão"):
        product.save()
    product.refresh_from_db()
    product.criticality = "HIGH"
    product.save()
    values = model_to_dict(product)
    values["description"] = "Alteração direta"
    form = ProductForm(data=values, instance=product)
    assert not form.is_valid()
    assert "nova versão" in str(form.errors)


def test_delivery_acceptance_and_date_changes_block_execution(release_setup):
    from governance.services.releases import accept_delivery
    from work.release_models import ReleaseDelivery, VersionProject
    from work.services import create_project

    s = release_setup
    project = create_project(
        actor=s["actor"],
        code="P2",
        title="Desenvolver X 2",
        description="Evolução",
        manager=s["actor"],
        unit=s["target"].unit,
        planned_start=timezone.localdate(),
        planned_end=timezone.localdate() + timedelta(days=10),
    )
    task = project.tasks.get(structure_type="PACKAGE")
    contribution = VersionProject.objects.create(version=s["new"], project=project)
    delivery = ReleaseDelivery.objects.create(contribution=contribution, task=task)
    assert any("aceite" in message for message in readiness(s["stage"])["blockers"])
    task.status = "DONE"
    task.due_date = timezone.localdate()
    task.save()
    accept_delivery(actor=s["actor"], delivery=delivery, notes="Evidência de homologação")
    approve_release(actor=s["actor"], release=s["release"])
    type(task).objects.filter(pk=task.pk).update(due_date=timezone.localdate() + timedelta(days=3))
    with pytest.raises(ValidationError):
        start_execution(actor=s["actor"], stage=s["stage"])


def test_release_milestones_roll_up_to_program_portfolio_and_gantt(release_setup):
    from work.ppm_queries import ManagementData
    from work.ppm_services import associate, save_group
    from work.release_models import VersionProject
    from work.services import create_project

    s = release_setup
    values = dict(
        title="Evolução",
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
        values={**values, "code": "PROG-REL", "objective": "Entregar novas versões"},
    )
    portfolio = save_group(
        actor=s["actor"],
        kind="portfolio",
        values={**values, "code": "PORT-REL", "objective": "Coordenar serviços"},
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
    document = TechnicalDocument.objects.create(
        code="MANUAL", title="Manual do serviço", unit=s["target"].unit, owner=s["actor"]
    )
    version = create_version(actor=s["actor"], target=document, label="2")
    version = upload_artifact(
        actor=s["actor"], version=version, upload=SimpleUploadedFile("manual.txt", b"Manual da versao 2")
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
    assert b"".join(response.streaming_content) == b"Manual da versao 2"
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
    response = client.get(f"/api/v1/versions/{version.pk}/download/")
    assert response.status_code == 400 and b"corrupted" not in response.content


@pytest.mark.parametrize("audience", ["General", "Geral"])
def test_production_after_homologation_updates_catalog(release_setup, audience):
    from governance.models import ChangeAssessment, ReferenceValue, ReferenceValueKind

    s = release_setup
    stage = s["stage"]
    stage.planned_start = timezone.now() - timedelta(minutes=5)
    stage.planned_end = timezone.now() - timedelta(minutes=2)
    stage.save()
    target = DeploymentTarget.objects.create(
        unit=stage.target.unit, environment="PRODUCTION", audience=audience
    )
    change_type = ReferenceValue.objects.create(
        kind=ReferenceValueKind.CHANGE_TYPE, code="RELEASE_TEST_NORMAL", label="Normal"
    )
    change = ChangeAssessment.objects.create(
        title="Nova versão",
        description="Implantação",
        unit=target.unit,
        owner=s["actor"],
        change_type=change_type,
        planned_start=timezone.now() - timedelta(minutes=1),
        planned_end=timezone.now() + timedelta(hours=1),
        likelihood=1,
    )
    change.target_nodes.set([s["new"].target.topology_node, s["service"].target.topology_node])
    change.status = "APPROVED"
    change.save()
    assert change.external_reference.startswith("MUD-")
    production = ReleaseStage.objects.create(
        release=s["release"],
        position=2,
        title="Produção",
        target=target,
        executor=s["executor"],
        change=change,
        planned_start=change.planned_start,
        planned_end=change.planned_end,
    )
    for item in s["release"].items.all():
        StageItem.objects.create(stage=production, item=item)
    approve_release(actor=s["actor"], release=s["release"])
    # Run the already-approved homologation in its own window.
    with patch("django.utils.timezone.now", return_value=stage.planned_start + timedelta(seconds=30)):
        op = dispatch(start_execution(actor=s["actor"], stage=stage))
        callback(op)
        accept_stage(actor=s["actor"], stage=stage, notes="Homologação concluída")
    op = dispatch(start_execution(actor=s["actor"], stage=production))
    callback(op)
    accept_stage(actor=s["actor"], stage=production, notes="Aceite de produção")
    assert (
        DeploymentState.objects.get(target_environment=target, product=s["new"].product).available_id
        == s["new"].pk
    )
    assert (
        s["service"].target.topology_node.outgoing_edges.filter(target=s["new"].target.topology_node).exists()
    )


@pytest.mark.django_db(transaction=True)
def test_postgresql_concurrent_dispatch_and_callback(release_setup):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from django.db import close_old_connections, connection, connections

    if connection.vendor != "postgresql":
        pytest.skip("Garantia de concorrência usa PostgreSQL")
    s = release_setup
    approve_release(actor=s["actor"], release=s["release"])
    barrier = Barrier(2)

    def execute():
        close_old_connections()
        try:
            barrier.wait(timeout=10)
            try:
                return str(start_execution(actor=s["actor"], stage=s["stage"]).pk)
            except ValidationError:
                return "blocked"
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: execute(), range(2)))
    assert results.count("blocked") == 1
    assert ReleaseExecution.objects.filter(stage=s["stage"]).count() == 1
    op = dispatch(ReleaseExecution.objects.get(stage=s["stage"]))
    barrier = Barrier(2)

    def complete():
        close_old_connections()
        try:
            barrier.wait(timeout=10)
            return callback(op)
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: complete(), range(2)))
    assert sum(bool(value.get("duplicate")) for value in results) == 1
    assert op.callbacks.count() == 1


def test_postgresql_freezes_version_content(release_setup):
    from django.db import IntegrityError, connection, transaction

    if connection.vendor != "postgresql":
        pytest.skip("Proteção do banco de produção")
    s = release_setup
    with pytest.raises(IntegrityError), transaction.atomic():
        ItemVersion.objects.filter(pk=s["new"].pk).update(content={"name": "Alterado"})


def test_creator_and_current_owner_cannot_approve_after_reassignment(release_setup, user_factory):
    s = release_setup
    version = create_version(actor=s["actor"], target=s["new"].product, label="independent")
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
        label="legacy-unknown",
        owner=s["actor"],
        unit=s["target"].unit,
        content=s["new"].content,
    )
    with pytest.raises(ValidationError, match="attributable"):
        approve_version(actor=independent, version=unattributed)


def test_corrupt_artifact_blocks_approval_and_preserves_security_audit(release_actor, release_reviewer, unit):
    from core.models import AuditEvent
    from governance.release_models import TechnicalDocument
    from governance.services.artifacts import ArtifactIntegrityError

    document = TechnicalDocument.objects.create(
        code="INTEGRITY", title="Integrity", unit=unit, owner=release_actor
    )
    version = create_version(actor=release_actor, target=document, label="1")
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
    version = create_version(actor=release_actor, target=document, label="1")
    version.url = "https://example.org/manual"
    version.save()
    assert version.sha256 == ""
    assert approve_version(actor=release_reviewer, version=version).state == "READY"
    with pytest.raises(ValidationError, match="uploaded, verified"):
        check_artifact(version, actor=release_actor, automatic=True)
