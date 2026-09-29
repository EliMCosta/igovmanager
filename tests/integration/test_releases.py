import hashlib
import json
from datetime import timedelta
from unittest.mock import patch

import httpx
import pytest
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.files.base import ContentFile
from django.utils import timezone

from core.models import Capability, Notification, RoleAssignment
from governance.models import ChangeAssessment, Product, ReferenceValue, Service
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
    impacted_nodes,
    readiness,
    reassign_release_owner,
    replan_release,
    stage_versions,
    start_execution,
)
from integrations.release_models import ReleaseExecution, ReleaseExecutor
from integrations.release_transport import dispatch_release, resolve_execution, signature
from tests.support.client import without_analysis, without_analysis_html
from tests.support.releases import callback as callback
from tests.support.releases import dispatch as dispatch
from tests.support.releases import make_change as make_change
from tests.support.releases import release_actor as _fixture_release_actor
from tests.support.releases import release_reviewer as _fixture_release_reviewer
from tests.support.releases import release_setup as _fixture_release_setup

release_actor = _fixture_release_actor

release_reviewer = _fixture_release_reviewer

release_setup = _fixture_release_setup

pytestmark = pytest.mark.django_db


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
        create_version(actor=release_setup["actor"], target=v.target, label="2.0.0")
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
    lv = create_version(actor=s["actor"], target=left, label="0.1.0-alpha.1")
    rv = create_version(actor=s["actor"], target=right, label="0.1.0-alpha.1")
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
    response = client.get(f"/manage/management/releases/records/stages/{s['stage'].pk}/")
    assert response.status_code == 200
    assert "Sem acesso ao registro" in without_analysis_html(response.content.decode())
    assert "x" * 40 not in without_analysis_html(response.content.decode())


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
                version=create_version(actor=s["actor"], target=version.target, label="3.0.0"),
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
    version = create_version(
        actor=s["actor"], target=document, label=revision.semver, guiding_revision=revision
    )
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


def _conflicting_stage(s, code="R2", title="Etapa conflitante"):
    other_release = Release.objects.create(
        code=code,
        title=f"Outra release {code}",
        unit=s["target"].unit,
        owner=s["actor"],
        justification="Evolução",
        acceptance_criteria="Teste aprovado",
        communication="Avisar usuários",
        deployment_plan="Implantar",
        rollback_plan="Restaurar versão anterior",
        state="DRAFT",
    )
    other_item = ReleaseItem.objects.create(release=other_release, version=s["new"])
    other_stage = ReleaseStage.objects.create(
        release=other_release,
        position=1,
        title=title,
        target=s["target"],
        executor=s["executor"],
        planned_start=s["stage"].planned_start,
        planned_end=s["stage"].planned_end,
    )
    StageItem.objects.create(stage=other_stage, item=other_item)
    # Bypass full_clean (which forbids adding items/stages once approved): the
    # readiness conflict check only cares about the release's state column.
    Release.objects.filter(pk=other_release.pk).update(state="APPROVED")
    return other_stage


def _conflicting_change(s, title="Service change"):
    change = make_change(s, s["target"].unit)
    ChangeAssessment.objects.filter(pk=change.pk).update(status="ASSESSED", title=title)
    change.refresh_from_db()
    return change


def test_readiness_lists_every_conflicting_stage_and_change(release_setup):
    s = release_setup
    other_stage_1 = _conflicting_stage(s, code="R2", title="Etapa conflitante 1")
    other_stage_2 = _conflicting_stage(s, code="R3", title="Etapa conflitante 2")
    change_1 = _conflicting_change(s, title="Mudança conflitante 1")
    change_2 = _conflicting_change(s, title="Mudança conflitante 2")

    report = readiness(s["stage"])
    stage_hits = [msg for msg in report["blockers"] if "outra etapa de release" in msg]
    change_hits = [msg for msg in report["blockers"] if "uma mudança" in msg]
    assert len(stage_hits) == 2
    assert any(other_stage_1.title in msg for msg in stage_hits)
    assert any(other_stage_2.title in msg for msg in stage_hits)
    assert len(change_hits) == 2
    assert any(change_1.title in msg for msg in change_hits)
    assert any(change_2.title in msg for msg in change_hits)


def test_readiness_links_conflicts_only_for_readable_items(release_setup, user_factory):
    from django.urls import reverse

    s = release_setup
    other_stage = _conflicting_stage(s)
    change = _conflicting_change(s)

    report = readiness(s["stage"], viewer=s["actor"])
    stage_issue = next(msg for msg in report["blockers"] if "outra etapa de release" in msg)
    change_issue = next(msg for msg in report["blockers"] if "uma mudança" in msg)
    assert stage_issue.url == reverse("management:release-record", args=["stages", other_stage.pk])
    assert change_issue.url == reverse("management:change-detail", args=[change.pk])

    outsider = user_factory(role=None)
    report = readiness(s["stage"], viewer=outsider)
    stage_issue = next(msg for msg in report["blockers"] if "outra etapa de release" in msg)
    change_issue = next(msg for msg in report["blockers"] if "uma mudança" in msg)
    assert stage_issue.url is None
    assert change_issue.url is None

    report = readiness(s["stage"])
    stage_issue = next(msg for msg in report["blockers"] if "outra etapa de release" in msg)
    assert stage_issue.url is None


def test_create_change_from_stage_prefills_links_the_stage_and_is_authorized(
    client, release_setup, user_factory, other_unit
):
    from django.urls import reverse

    s = release_setup
    prod = DeploymentTarget.objects.create(unit=s["target"].unit, environment="PRODUCTION")
    s["stage"].target = prod
    s["stage"].save()
    url = reverse("management:change-create") + f"?stage={s['stage'].pk}"

    outsider = user_factory(role="GOVERNANCE_MANAGER", unit=other_unit)
    client.force_login(outsider)
    assert client.get(url).status_code == 403

    client.force_login(s["actor"])
    response = client.get(url)
    assert response.status_code == 200
    initial = response.context["form"].initial
    assert initial["title"] == s["stage"].title
    assert initial["unit"] == s["stage"].unit_id
    assert initial["planned_start"] == s["stage"].planned_start
    assert initial["planned_end"] == s["stage"].planned_end
    nodes = impacted_nodes(stage_versions(s["stage"]))
    assert set(initial["target_nodes"]) == nodes

    reference = ReferenceValue.objects.get_or_create(
        kind="CHANGE_TYPE", code="NORMAL", defaults={"label": "Normal"}
    )[0]
    values = dict(
        title=s["stage"].title,
        description="Mudança planejada a partir da etapa",
        unit=str(s["stage"].unit_id),
        owner=s["actor"].pk,
        requester=s["actor"].pk,
        change_type=str(reference.pk),
        planned_start=s["stage"].planned_start.strftime("%Y-%m-%dT%H:%M"),
        planned_end=s["stage"].planned_end.strftime("%Y-%m-%dT%H:%M"),
        likelihood=1,
        operational_class="NORMAL",
        target_nodes=[str(pk) for pk in nodes],
    )
    response = client.post(url, values)
    if response.status_code != 302:
        assert response.status_code == 200, response.status_code
        pytest.fail(response.context["form"].errors)
    assert without_analysis(response.url) == reverse(
        "management:release-record", args=["releases", s["release"].pk]
    )
    s["stage"].refresh_from_db()
    assert s["stage"].change_id is not None
    assert s["stage"].change.title == s["stage"].title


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
    response = client.get("/api/v1/management/versions/")
    assert response.status_code == 200
    response = client.get("/api/v1/management/release-executors/")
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
        "/api/v1/management/versions/",
        {"product": str(hidden.pk), "label": "1.0.0"},
        content_type="application/json",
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
    pilot = DeploymentTarget.objects.create(
        unit=s["target"].unit, environment="PRODUCTION", audience="Piloto"
    )
    confirm_baseline(actor=s["actor"], target=general, version=s["old"], notes="Inventário geral")
    confirm_baseline(actor=s["actor"], target=pilot, version=s["new"], notes="Inventário piloto")
    assert DeploymentState.objects.get(target_environment=general).installed_id == s["old"].pk
    assert DeploymentState.objects.get(target_environment=pilot).installed_id == s["new"].pk
    client.force_login(s["actor"])
    response = client.get("/api/v1/management/deployment-states/", HTTP_ACCEPT_LANGUAGE=language)
    assert response.status_code == 200
    assert [row["available"] for row in response.json()["results"]] == [str(s["old"].pk)]
    response = client.get(
        "/api/v1/management/deployment-states/?audience=Piloto", HTTP_ACCEPT_LANGUAGE=language
    )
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
    version = create_version(actor=s["actor"], target=document, label="2.0.0")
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
    response = client.get(f"/api/v1/management/versions/{version.pk}/download/")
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
    from tests.support.planning_helpers import plan_source_execution

    plan_source_execution(s["release"])
    plan_source_execution(change)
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


@pytest.mark.postgres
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


@pytest.mark.postgres
def test_postgresql_freezes_version_content(release_setup):
    from django.db import IntegrityError, connection, transaction

    if connection.vendor != "postgresql":
        pytest.skip("Proteção do banco de produção")
    s = release_setup
    with pytest.raises(IntegrityError), transaction.atomic():
        ItemVersion.objects.filter(pk=s["new"].pk).update(content={"name": "Alterado"})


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

    event(release, deployer, "ACCEPTED", "Pronto para aceite", stage=stage)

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


def stall_dispatch(operation):
    """Drive dispatch into VERIFYING, as a lost executor callback would."""
    with (
        patch("integrations.release_transport.validate_endpoint", return_value="203.0.113.8"),
        patch("httpx.HTTPTransport.handle_request", autospec=True, side_effect=httpx.ReadTimeout("timeout")),
    ):
        dispatch_release({"execution_id": str(operation.pk)})
    operation.refresh_from_db()
    return operation


def test_operator_resolves_stuck_deploy_execution(release_setup):
    s = release_setup
    approve_release(actor=s["actor"], release=s["release"])
    op = stall_dispatch(start_execution(actor=s["actor"], stage=s["stage"]))
    assert op.state == "VERIFYING"

    resolve_execution(actor=s["actor"], stage=s["stage"], status="SUCCEEDED", notes="Confirmado no destino")

    op.refresh_from_db()
    s["stage"].refresh_from_db()
    assert op.state == "SUCCEEDED"
    assert s["stage"].state == "DEPLOYED"
    deployment = DeploymentState.objects.get(target_environment=s["target"], **s["new"].target_values())
    assert deployment.confirmed_by_id == s["actor"].pk
    assert deployment.confirmation_notes == "Confirmado no destino"
    assert ReleaseEvent.objects.filter(
        release=s["release"], stage=s["stage"], action="DEPLOYED", actor=s["actor"]
    ).exists()


def test_operator_resolves_stuck_deploy_execution_as_failed(release_setup):
    s = release_setup
    approve_release(actor=s["actor"], release=s["release"])
    op = stall_dispatch(start_execution(actor=s["actor"], stage=s["stage"]))

    resolve_execution(actor=s["actor"], stage=s["stage"], status="FAILED", notes="Sem resposta do executor")

    op.refresh_from_db()
    s["stage"].refresh_from_db()
    assert op.state == "FAILED"
    assert s["stage"].state == "FAILED"


def test_resolve_execution_requires_notes(release_setup):
    s = release_setup
    approve_release(actor=s["actor"], release=s["release"])
    op = stall_dispatch(start_execution(actor=s["actor"], stage=s["stage"]))
    with pytest.raises(ValidationError):
        resolve_execution(actor=s["actor"], stage=s["stage"], status="SUCCEEDED", notes="   ")
    op.refresh_from_db()
    assert op.state == "VERIFYING"


def test_resolve_execution_rejects_stage_without_verifying_execution(release_setup):
    s = release_setup
    approve_release(actor=s["actor"], release=s["release"])
    with pytest.raises(ValidationError):
        resolve_execution(actor=s["actor"], stage=s["stage"], status="SUCCEEDED", notes="Confirmado")


def test_resolve_execution_requires_dispatch_permission(release_setup, user_factory):
    s = release_setup
    approve_release(actor=s["actor"], release=s["release"])
    op = stall_dispatch(start_execution(actor=s["actor"], stage=s["stage"]))
    unprivileged = user_factory()
    with pytest.raises(PermissionDenied):
        resolve_execution(actor=unprivileged, stage=s["stage"], status="SUCCEEDED", notes="Confirmado")
    op.refresh_from_db()
    assert op.state == "VERIFYING"


def test_operator_resolves_stuck_activation_and_failure_restores_previous_state(release_setup):
    s = release_setup
    s["executor"].protocol_version, s["executor"].supports_activation = 2, True
    s["executor"].save()
    s["stage"].activation_required = True
    s["stage"].save()
    approve_release(actor=s["actor"], release=s["release"])
    deploy = dispatch(start_execution(actor=s["actor"], stage=s["stage"]))
    callback(deploy)
    accept_stage(actor=s["actor"], stage=s["stage"], notes="Functional tests passed")

    activation = stall_dispatch(
        start_execution(actor=s["actor"], stage=s["stage"], action="ACTIVATE", notes="Make available")
    )
    assert activation.state == "VERIFYING"

    resolve_execution(
        actor=s["actor"], stage=s["stage"], status="SUCCEEDED", notes="Disponibilidade confirmada"
    )
    activation.refresh_from_db()
    s["stage"].refresh_from_db()
    assert activation.state == "SUCCEEDED"
    assert s["stage"].state == "ACCEPTED"
    assert ReleaseEvent.objects.filter(
        release=s["release"], stage=s["stage"], action="ACCEPTED", actor=s["actor"]
    ).exists()

    deactivation = stall_dispatch(
        start_execution(actor=s["actor"], stage=s["stage"], action="DEACTIVATE", notes="Take down")
    )
    assert deactivation.state == "VERIFYING"

    resolve_execution(actor=s["actor"], stage=s["stage"], status="FAILED", notes="Falha na confirmação")
    deactivation.refresh_from_db()
    s["stage"].refresh_from_db()
    assert deactivation.state == "FAILED"
    # R2: the stage is restored to what it was before this activation attempt, not hard-FAILED.
    assert s["stage"].state == "ACCEPTED"
    restore_event = ReleaseEvent.objects.filter(
        release=s["release"], stage=s["stage"], action="ACCEPTED", actor=s["actor"]
    ).latest("created_at")
    assert "restaurado" in restore_event.notes


def test_late_executor_callback_rejected_after_operator_resolution(release_setup):
    s = release_setup
    approve_release(actor=s["actor"], release=s["release"])
    op = stall_dispatch(start_execution(actor=s["actor"], stage=s["stage"]))
    resolve_execution(actor=s["actor"], stage=s["stage"], status="FAILED", notes="Sem resposta do executor")
    op.refresh_from_db()
    assert op.state == "FAILED"

    # The operator's synthetic callback consumed last_sequence + 1; a late executor
    # callback with a lower/equal sequence is silently ignored...
    assert callback(op, sequence=op.last_sequence)["ignored"]
    # ...but one with a higher sequence hits "operation does not accept new results" (409 at the view).
    with pytest.raises(ValidationError, match="novos resultados"):
        callback(op, sequence=op.last_sequence + 1)


def test_reassign_release_owner_notifies_and_records_transition(release_setup, user_factory):
    from core.models import AccessRole, AuditEvent

    s = release_setup
    approve_release(actor=s["actor"], release=s["release"])
    new_owner = user_factory(role=None)
    RoleAssignment.objects.create(
        user=new_owner, role=AccessRole.objects.get(pk="RELEASE_TEST"), unit=s["target"].unit
    )

    result = reassign_release_owner(s["release"], s["actor"], new_owner, reason="Titular saiu de licença")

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
        reassign_release_owner(s["release"], s["actor"], outsider, reason="Tentativa fora do escopo")
    s["release"].refresh_from_db()
    assert s["release"].owner_id == s["actor"].pk
