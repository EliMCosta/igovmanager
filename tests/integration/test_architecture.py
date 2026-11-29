from datetime import timedelta

import pytest
from django.core.exceptions import PermissionDenied, ValidationError
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient

from core.models import Role, RoleAssignment
from governance import models as m
from governance.services import architecture as arch
from tests.support.architecture import architect as _fixture_architect
from tests.support.architecture import element as element
from tests.support.paths import REPO_ROOT as REPO_ROOT

architect = _fixture_architect

pytestmark = pytest.mark.django_db


@pytest.fixture
def architecture_reader(unit, user_factory):
    from core.models import AccessRole, Capability

    reader = user_factory(role=None)
    role = AccessRole.objects.create(code="ARCHITECTURE-READ-TEST", name="Architecture reader")
    role.capabilities.add(Capability.objects.get(code="governance.architecture.read"))
    RoleAssignment.objects.create(user=reader, role=role, unit=unit)
    return reader


def test_architecture_admin_applies_repository_visibility(architect, architecture_reader, unit, rf):
    from django.contrib import admin

    parent = element(architect, unit, "RESTRICTED", visibility="RESTRICTED")
    child = element(architect, unit, "VISIBLE", parent=parent)
    model_admin = admin.site.get_model_admin(m.ArchitectureElement)
    request = rf.get("/")
    request.user = architecture_reader
    assert model_admin.has_view_permission(request)
    assert list(model_admin.get_queryset(request)) == [child]
    assert model_admin.has_view_permission(request, child)
    assert not model_admin.has_view_permission(request, parent)
    assert "parent" not in model_admin.get_fields(request, child)

    request.user = architect
    assert set(model_admin.get_queryset(request)) == {parent, child}
    assert model_admin.has_view_permission(request, parent)
    assert "parent" in model_admin.get_fields(request, child)


def test_review_notices_use_current_repository_visibility(architect, architecture_reader, unit):
    from core.models import Notification

    due = timezone.localdate() + timedelta(days=2)
    visible = element(architect, unit, "PUBLIC-REVIEW", owner=architecture_reader, next_review=due)
    restricted = element(
        architect,
        unit,
        "RESTRICTED-REVIEW",
        owner=architecture_reader,
        visibility="RESTRICTED",
        next_review=due,
    )
    assert arch.schedule_architecture_alerts()["created"] == 2
    notices = Notification.objects.filter(dedup_key__startswith="architecture-review:")
    assert notices.get(link__endswith=f"/{visible.pk}/").recipient_id == architecture_reader.pk
    assert notices.get(link__endswith=f"/{restricted.pk}/").recipient_id == architect.pk


def test_verified_baseline_does_not_follow_draft_changes(architect, unit):
    item = element(architect, unit)
    item = arch.verify(architect, item, "Verified with the responsible unit")
    baseline = arch.capture(architect, unit, "Current architecture")
    assert arch.is_current(item)
    item = arch.save_record(architect, item, {"description": "Proposed changed process"})
    assert not arch.is_current(item)
    assert item.current_snapshot["definition"]["description"] == "Institutional case handling"
    baseline.refresh_from_db()
    assert baseline.content["elements"][0]["definition"]["description"] == "Institutional case handling"
    with pytest.raises(ValidationError):
        baseline.save()


def test_hierarchy_rejects_cycles_but_enterprise_flows_allow_them(architect, unit):
    parent = element(architect, unit)
    child = element(architect, unit, "P2", parent=parent)
    with pytest.raises(ValidationError):
        arch.save_record(architect, parent, {"parent": child})
    one = element(architect, unit, "I1", kind="INTERFACE")
    two = element(architect, unit, "I2", kind="INTERFACE")
    for source, target in ((one, two), (two, one)):
        arch.save_record(
            architect,
            m.ArchitectureRelation(),
            {
                "unit": unit,
                "owner": architect,
                "title": "Exchange",
                "source": source,
                "target": target,
                "kind": "INTEGRATES",
                "rationale": "Bidirectional information flow",
            },
        )
    assert m.ArchitectureRelation.objects.count() == 2
    assert not m.TopologyEdge.objects.exists()


def test_scope_and_csv_preview_are_enforced(architect, unit, other_unit):
    with pytest.raises(PermissionDenied):
        element(architect, other_unit)
    content = "kind,code,title,description,source_evidence,next_review\nPROCESS,P1,Case handling,Handle cases,Owner interview,2030-01-01\n"
    assert not arch.preview_csv(architect, unit, content)[0]["errors"]
    with pytest.raises(ValidationError):
        arch.import_csv(architect, unit, content, "changed")
    rows = arch.import_csv(architect, unit, content, arch.digest(content))
    assert len(rows) == 1 and rows[0].state == "DRAFT"


def test_forms_api_and_readonly_snapshot_surface(architect, unit, client):
    item = element(architect, unit)
    client.force_login(architect)
    for route, args in (
        ("architecture", []),
        ("architecture-detail", ["elements", item.pk]),
        ("architecture-edit", ["elements", item.pk]),
        ("architecture-matrices", []),
        ("architecture-import", []),
    ):
        assert client.get(reverse("management:" + route, args=args)).status_code == 200
    api = APIClient()
    api.force_authenticate(architect)
    result = api.post(
        reverse("architecture-elements-verify", args=[item.pk]), {"evidence": "Acceptance record"}
    )
    assert result.status_code == 200, result.data


def test_export_neutralizes_formula_payloads_in_csv(architect, unit, client):
    element(architect, unit, code="=cmd|'/c calc'!A1")
    client.force_login(architect)
    response = client.get(reverse("management:architecture-export"), {"format": "csv"})
    assert response.status_code == 200
    content = response.content.decode()
    assert "'=cmd" in content
    assert "\n=cmd" not in content


def test_frozen_reference_is_hidden_after_scope_revocation(architect, unit, other_unit, client):
    assignment = RoleAssignment.objects.create(
        user=architect, role_id=Role.SERVICE_ARCHITECT, unit=other_unit
    )
    parent = element(architect, other_unit, "PRIVATE-PARENT", visibility="RESTRICTED")
    child = element(architect, unit, "CHILD", parent=parent)
    arch.verify(architect, parent, "Parent verified")
    arch.verify(architect, child, "Child verified")
    baseline = arch.capture(architect, unit, "Previous scope")
    assignment.delete()
    assert not arch.visible(architect, m.ArchitectureSnapshot).filter(pk=baseline.pk).exists()
    exported = arch.repository(architect, unit)
    assert str(parent.pk) not in str(exported)
    assert exported["elements"][0]["pending"]["references_omitted"]
    client.force_login(architect)
    response = client.get(reverse("management:architecture-matrices"))
    assert response.status_code == 200
    assert parent.title.encode() not in response.content


def test_verified_information_cycle_has_bounded_explained_impact(architect, unit):
    one = arch.verify(architect, element(architect, unit, "I1", kind="INTERFACE"), "Interface contract")
    two = arch.verify(architect, element(architect, unit, "I2", kind="INTERFACE"), "Interface contract")
    for source, target in ((one, two), (two, one)):
        relationship = arch.save_record(
            architect,
            m.ArchitectureRelation(),
            {
                "unit": unit,
                "owner": architect,
                "title": "Information exchange",
                "source": source,
                "target": target,
                "kind": "INTEGRATES",
                "rationale": "Request and response contract",
            },
        )
        arch.verify(architect, relationship, "Integration confirmed")
    impact = arch.impact(architect, one)
    assert len(impact["paths"]) == 2 and not impact["truncated"]
    assert impact["paths"][1]["path"][0]["relation"] == "INTEGRATES"
    assert not m.TopologyEdge.objects.exists()


def test_retired_relation_keeps_confirmed_history_without_active_coverage(architect, unit):
    one = arch.verify(architect, element(architect, unit, "I1", kind="INTERFACE"), "Verified")
    two = arch.verify(architect, element(architect, unit, "I2", kind="INTERFACE"), "Verified")
    relation = arch.save_record(
        architect,
        m.ArchitectureRelation(),
        {
            "unit": unit,
            "owner": architect,
            "title": "Exchange",
            "source": one,
            "target": two,
            "kind": "INTEGRATES",
            "rationale": "Interface contract",
        },
    )
    relation = arch.verify(architect, relation, "Integration confirmed")
    baseline = arch.capture(architect, unit, "Before retirement")
    relation = arch.retire_relation(architect, relation, "Integration removed and verified")
    assert relation.state == "RETIRED" and arch.is_current(relation)
    assert len(arch.impact(architect, one)["paths"]) == 1
    baseline.refresh_from_db()
    assert baseline.content["relations"][0]["state"] == "VERIFIED"


def test_repository_definition_queries_do_not_grow_per_element(architect, unit, django_assert_num_queries):
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    item = element(architect, unit)
    arch.verify(architect, item, "Verified")
    with CaptureQueriesContext(connection) as queries:
        first = arch.repository(architect)
    count = len(queries)
    with CaptureQueriesContext(connection) as health_queries:
        arch.architecture_health(architect)
    for index in range(5):
        item = element(architect, unit, f"BULK-{index}")
        arch.verify(architect, item, "Verified")
    with django_assert_num_queries(count):
        result = arch.repository(architect)
    with django_assert_num_queries(len(health_queries)):
        health = arch.architecture_health(architect)
    assert len(result["elements"]) == len(first["elements"]) + 5
    assert result["pending"] == 0
    assert health["verified_current"] == len(result["elements"])


def test_bulk_definitions_preserve_canonical_content_and_detect_source_changes(
    user_factory, unit, django_assert_num_queries
):
    actor = user_factory(superuser=True)
    service = m.Service.objects.create(
        name="Canonical service", service_type="BUSINESS", unit=unit, owner=actor, description="Original"
    )
    node = m.TopologyNode.objects.get(service=service)
    item = m.ArchitectureElement.objects.create(
        unit=unit,
        owner=actor,
        title="Catalog resource",
        code="RESOURCE",
        kind="RESOURCE",
        resource=node,
        description="Canonical service",
        source_evidence="Catalog owner confirmation",
        next_review=timezone.localdate() + timedelta(days=90),
    )
    expected = arch.definition(m.ArchitectureElement.objects.get(pk=item.pk))
    m.ArchitectureElement.objects.filter(pk=item.pk).update(
        state="VERIFIED",
        current_snapshot={"definition": expected},
    )
    loaded = arch.with_definitions(m.ArchitectureElement.objects.all()).get(pk=item.pk)
    with django_assert_num_queries(0):
        assert arch.definition(loaded) == expected
        assert arch.is_current(loaded)
    service.name = "Updated canonical service"
    service.save()
    loaded = arch.with_definitions(m.ArchitectureElement.objects.all()).get(pk=item.pk)
    with django_assert_num_queries(0):
        assert not arch.is_current(loaded)
        assert arch.definition(loaded)["canonical"]["label"] == str(service)


def test_unit_scoped_architect_sees_organizational_objectives(architect, unit, client, user_factory):
    from core.models import AccessRole, Capability

    def grant(user, scope, *actions):
        role = AccessRole.objects.create(code=f"ARCH-GD-{user.pk}", name="Guiding documents")
        codes = [f"governance.guiding_documents.{action}" for action in actions]
        role.capabilities.set(Capability.objects.filter(code__in=codes))
        RoleAssignment.objects.create(user=user, role=role, unit=scope)

    grant(architect, unit, "read")
    owner = user_factory(role=None)
    grant(owner, None, "read", "create")
    document = m.GuidingDocument.objects.create(code="PI", kind="INSTITUTIONAL_PLAN", owner=owner)
    objective = m.InstitutionalObjective.objects.create(document=document, code="OBJ")
    client.force_login(architect)
    response = client.get(reverse("management:architecture-create", args=["elements"]))
    assert response.status_code == 200
    assert list(response.context["form"].fields["objectives"].queryset) == [objective]


def test_public_service_links_its_charter_entry_and_is_impacted_through_its_process(architect, unit, client):
    with pytest.raises(ValidationError):
        element(architect, unit, "S1", kind="PUBLIC_SERVICE")
    charter = "https://www.gov.br/orgao/pt-br/servicos/emitir-certidao"
    public = arch.verify(
        architect,
        element(architect, unit, "S1", kind="PUBLIC_SERVICE", authoritative_source=charter),
        "Service Charter",
    )
    process = arch.verify(architect, element(architect, unit, "P1"), "Process owner")
    values = {
        "unit": unit,
        "owner": architect,
        "title": "Certificate issuance",
        "kind": "REALIZED_BY",
        "rationale": "Charter steps",
    }
    with pytest.raises(ValidationError):
        arch.save_record(architect, m.ArchitectureRelation(), {**values, "source": process, "target": public})
    relation = arch.save_record(
        architect, m.ArchitectureRelation(), {**values, "source": public, "target": process}
    )
    arch.verify(architect, relation, "Confirmed")
    assert [row["title"] for row in arch.impact(architect, process)["paths"]] == ["P1", "S1"]
    client.force_login(architect)
    response = client.get(reverse("management:architecture-matrices"))
    assert response.context["public_services"][0]["process"] == process
    assert not response.context["coverage"]


def test_value_stream_is_enabled_by_capability_and_inherits_its_impact(architect, unit):
    reference = m.ReferenceValue.objects.create(
        kind="BUSINESS_CAPABILITY", code="ATD", label="Service delivery"
    )
    stream = m.ValueStream.objects.create(
        unit=unit,
        owner=architect,
        title="Certificate",
        beneficiaries="Citizens",
        expected_outcome="Certificate issued",
        description="Request to delivery",
    )
    capability = arch.verify(
        architect, element(architect, unit, "C1", kind="CAPABILITY", capability=reference), "Map"
    )
    value_stream = arch.verify(
        architect, element(architect, unit, "V1", kind="VALUE_STREAM", value_stream=stream), "Map"
    )
    values = {
        "unit": unit,
        "owner": architect,
        "title": "Enablement",
        "kind": "ENABLED_BY",
        "rationale": "Stage",
    }
    with pytest.raises(ValidationError):
        arch.save_record(
            architect, m.ArchitectureRelation(), {**values, "source": capability, "target": value_stream}
        )
    relation = arch.save_record(
        architect, m.ArchitectureRelation(), {**values, "source": value_stream, "target": capability}
    )
    arch.verify(architect, relation, "Confirmed")
    assert [row["title"] for row in arch.impact(architect, capability)["paths"]] == ["C1", "V1"]


def test_revoked_source_document_makes_principle_stale(architect, unit, user_factory, monkeypatch):
    from core.models import Notification
    from governance.models import GuidingDocument, GuidingDocumentVisibility
    from governance.services.guiding_documents import approve_revision, revoke_revision, submit_revision
    from tests.support.grc_governance import _catalog, _draft_revision

    author = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    approver = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    document = GuidingDocument.objects.create(
        code="POL-ARCH", kind="POLICY", unit=unit, owner=author, visibility=GuidingDocumentVisibility.INTERNAL
    )
    revision = _draft_revision(document, *_catalog(author), author)
    submit_revision(revision, author, approver)
    revision = approve_revision(revision, approver)
    principle = element(architect, unit, "PR1", kind="PRINCIPLE", guiding_revision=revision)
    principle = arch.verify(architect, principle, "Derived from the approved policy")
    assert arch.is_current(principle)

    revoke_revision(revision, author, reason="Policy withdrawn.")
    principle = m.ArchitectureElement.objects.get(pk=principle.pk)
    assert not arch.is_current(principle)
    with pytest.raises(ValidationError, match="Verify the scoped"):
        arch.capture(architect, unit, "Baseline on a revoked policy")
    assert arch.schedule_architecture_alerts()["created"] == 1
    tomorrow = timezone.localdate() + timedelta(days=1)
    monkeypatch.setattr(arch.timezone, "localdate", lambda *args, **kwargs: tomorrow)
    assert arch.schedule_architecture_alerts()["created"] == 0
    assert (
        Notification.objects.filter(
            dedup_key__startswith=f"architecture-stale-source:{principle.pk}:"
        ).count()
        == 1
    )
    # Retiring is how a stale principle is resolved, so the revoked source must not block it.
    assert arch.retire_element(architect, principle, "Policy withdrawn").state == "RETIRED"


def test_architecture_pages_name_the_owner(architect, unit, client):
    architect.first_name, architect.last_name = "Aline", "Architect"
    architect.save()
    item = element(architect, unit)
    client.force_login(architect)
    html = client.get(reverse("management:architecture-list", args=["elements"])).content.decode()
    assert " · Aline Architect</td>" in html and f" · {architect.username}</td>" not in html
    detail = client.get(reverse("management:architecture-detail", args=["elements", item.pk]))
    assert ("Owner", "Aline Architect") in [(str(label), value) for label, value in detail.context["fields"]]
    assert f">{architect.username}<" not in detail.content.decode()


@pytest.mark.parametrize("event", ["superseded", "expired"])
def test_replaced_or_expired_source_makes_principle_stale(architect, unit, user_factory, event):
    from governance.models import GuidingDocument
    from governance.services.guiding_documents import approve_revision, submit_revision
    from tests.support.grc_governance import _catalog, _draft_revision

    author = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    approver = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    document = GuidingDocument.objects.create(code="POL-STALE", kind="POLICY", unit=unit, owner=author)
    release, control = _catalog(author)
    revision = _draft_revision(document, release, control, author)
    submit_revision(revision, author, approver)
    revision = approve_revision(revision, approver)
    principle = arch.verify(
        architect, element(architect, unit, "PR1", kind="PRINCIPLE", guiding_revision=revision), "Checked"
    )
    if event == "superseded":
        newer = _draft_revision(document, release, control, author, number=2)
        submit_revision(newer, author, approver)
        approve_revision(newer, approver)
    else:
        m.GuidingDocumentRevision.objects.filter(pk=revision.pk).update(
            effective_from=timezone.localdate() - timedelta(days=365),
            effective_to=timezone.localdate() - timedelta(days=1),
        )
    principle = m.ArchitectureElement.objects.get(pk=principle.pk)
    assert not arch.is_current(principle)
    with pytest.raises(ValidationError, match="Verify the scoped"):
        arch.capture(architect, unit, "Baseline on a stale policy")
    with pytest.raises(ValidationError, match="current revision in force"):
        arch.verify(architect, principle, "Re-checked")


def test_detail_distinguishes_empty_links_from_out_of_scope_links(architect, unit, other_unit, client):
    child = element(architect, unit, "EMPTY-LINKS")
    client.force_login(architect)
    target = reverse("management:architecture-detail", args=["elements", child.pk])
    response = client.get(target)
    fields = dict(response.context["fields"])
    assert fields["Parent architecture element"] == "No link recorded"
    assert fields["Objectives"] == "No link recorded"

    assignment = RoleAssignment.objects.create(
        user=architect, role_id=Role.SERVICE_ARCHITECT, unit=other_unit
    )
    parent = element(architect, other_unit, "HIDDEN-PARENT", visibility="RESTRICTED")
    arch.save_record(architect, child, {"parent": parent})
    assignment.delete()
    response = client.get(target)
    fields = dict(response.context["fields"])
    assert fields["Parent architecture element"] == "Outside your access scope"
    assert parent.title.encode() not in response.content
    assert parent.code.encode() not in response.content


def test_deactivated_owner_and_capability_preserve_snapshots_and_keep_pickers_active(
    architect, unit, client, user_factory
):
    former_owner = user_factory(role=Role.SERVICE_ARCHITECT, unit=unit)
    former_owner.first_name, former_owner.last_name = "Paula", "Former"
    former_owner.save()
    capability = m.ReferenceValue.objects.create(
        kind="BUSINESS_CAPABILITY", code="CAP-OLD", label="Legacy capability"
    )
    record = arch.verify(
        architect,
        element(architect, unit, "C-OLD", kind="CAPABILITY", owner=former_owner, capability=capability),
        "Verified capability",
    )
    baseline = arch.capture(architect, unit, "Baseline before deactivation")

    former_owner.is_active = False
    former_owner.save()
    RoleAssignment.objects.filter(user=former_owner).delete()
    assert baseline in arch.visible(architect, m.ArchitectureSnapshot)
    owner_deactivated_baseline = arch.capture(architect, unit, "Baseline after owner deactivation")
    assert owner_deactivated_baseline in arch.visible(architect, m.ArchitectureSnapshot)

    capability.active = False
    capability.save()
    assert baseline in arch.visible(architect, m.ArchitectureSnapshot)
    record.refresh_from_db()
    record = arch.verify(architect, record, "Re-verified after capability deactivation")
    second_baseline = arch.capture(architect, unit, "Baseline after capability deactivation")
    assert second_baseline in arch.visible(architect, m.ArchitectureSnapshot)

    client.force_login(architect)
    detail = client.get(reverse("management:architecture-detail", args=["elements", record.pk]))
    assert detail.status_code == 200
    fields = dict(detail.context["fields"])
    assert fields["Owner"] == "Paula Former"
    assert str(capability) in fields["Organizational capability"]

    api = APIClient()
    api.force_authenticate(architect)
    api_resp = api.get(reverse("architecture-elements-detail", args=[record.pk]))
    assert api_resp.status_code == 200
    assert api_resp.data["owner"] == former_owner.pk
    assert api_resp.data["capability"] == capability.pk
    assert api_resp.data["current_snapshot"] != {"omitted": True}

    create_form = client.get(reverse("management:architecture-create", args=["elements"])).context["form"]
    assert former_owner not in create_form.fields["owner"].queryset
    assert capability not in create_form.fields["capability"].queryset


def test_retired_architecture_record_cannot_be_reverified(architect, unit, client):
    source = arch.verify(architect, element(architect, unit, "I-SRC", kind="INTERFACE"), "Verified source")
    target = arch.verify(architect, element(architect, unit, "I-TGT", kind="INTERFACE"), "Verified target")
    relation = arch.save_record(
        architect,
        m.ArchitectureRelation(),
        {
            "unit": unit,
            "owner": architect,
            "title": "Integration",
            "source": source,
            "target": target,
            "kind": "INTEGRATES",
            "rationale": "Exchanges data",
        },
    )
    arch.verify(architect, relation, "Initial verification")
    arch.retire_relation(architect, relation, "Decommissioned")
    relation.refresh_from_db()
    assert relation.state == "RETIRED"

    with pytest.raises(ValidationError, match="retired"):
        arch.verify(architect, relation, "Attempt to re-verify")

    client.force_login(architect)
    detail = client.get(reverse("management:architecture-detail", args=["relations", relation.pk]))
    assert detail.status_code == 200
    assert detail.context["can_verify"] is False


def test_architecture_edit_and_command_enforce_capabilities_and_valid_pairs_on_get(
    architect, unit, client, user_factory
):
    from core.models import AccessRole, Capability

    reader = user_factory(role=None)
    role = AccessRole.objects.create(code="ARCH_READ_ONLY", name="Arch reader")
    role.capabilities.set(Capability.objects.filter(code="governance.architecture.read"))
    RoleAssignment.objects.create(user=reader, role=role, unit=unit)

    item = element(architect, unit, "P-GUARD")
    client.force_login(reader)
    assert client.get(reverse("management:architecture-create", args=["elements"])).status_code == 403
    assert (
        client.get(
            reverse("management:architecture-command", args=["elements", item.pk, "verify"])
        ).status_code
        == 403
    )

    client.force_login(architect)
    assert (
        client.get(
            reverse("management:architecture-command", args=["scenarios", item.pk, "verify"])
        ).status_code
        == 404
    )


def test_togaf_layer_classification_and_list_filtering(architect, unit, client, user_factory):
    admin = user_factory(superuser=True)
    app = m.Application.objects.create(
        name="Portal App", description="Main web portal", unit=unit, owner=admin
    )
    ci = m.ConfigurationItem.objects.create(
        name="DB Cluster", description="Primary database cluster", unit=unit, owner=admin
    )
    proc = element(architect, unit, "B-PROC", kind="PROCESS")
    data = element(
        architect,
        unit,
        "D-DATA",
        kind="DATA",
        classification="Internal",
        authoritative_source="https://example.org/data-catalog/citizens",
    )
    app_el = element(architect, unit, "A-APP", kind="RESOURCE", resource=app.topology_node)
    tech_el = element(architect, unit, "T-CI", kind="RESOURCE", resource=ci.topology_node)
    gap = element(architect, unit, "M-GAP", kind="GAP")

    assert proc.togaf_layer == m.ArchitectureLayer.BUSINESS
    assert data.togaf_layer == m.ArchitectureLayer.DATA
    assert app_el.togaf_layer == m.ArchitectureLayer.APPLICATION
    assert tech_el.togaf_layer == m.ArchitectureLayer.TECHNOLOGY
    assert gap.togaf_layer == m.ArchitectureLayer.MOTIVATION

    client.force_login(architect)
    resp = client.get(
        reverse("management:architecture-list", args=["elements"]),
        {"layer": m.ArchitectureLayer.APPLICATION},
    )
    assert resp.status_code == 200
    assert list(resp.context["page_obj"].object_list) == [app_el]
    resp_code = client.get(
        reverse("management:architecture-list", args=["elements"]),
        {"q": "T-CI"},
    )
    assert list(resp_code.context["page_obj"].object_list) == [tech_el]


def test_gap_affects_relation_and_transition_addressed_gaps(unit, client, user_factory):
    from governance.services import planning, planning_assurance
    from tests.support.planning import _approve_plan, _decision
    from tests.support.planning_workspace import _build_planning_case

    manager, approver, _cycle, _foundation, _need, revision, action = _build_planning_case(
        unit, lambda: user_factory(superuser=True)
    )
    RoleAssignment.objects.create(user=manager, role_id=Role.SERVICE_ARCHITECT, unit=unit)
    proc = arch.verify(manager, element(manager, unit, "P-GAP"), "Confirmed process")
    gap = arch.verify(manager, element(manager, unit, "G-1", kind="GAP"), "Confirmed gap")
    affects = arch.save_record(
        manager,
        m.ArchitectureRelation(),
        {
            "unit": unit,
            "owner": manager,
            "title": "Legacy bottleneck",
            "source": gap,
            "target": proc,
            "kind": "AFFECTS",
            "rationale": "Manual intake causes delays",
        },
    )
    arch.verify(manager, affects, "Gap impact confirmed")
    baseline = arch.capture(manager, unit, "Baseline before gap resolution")
    scenario = arch.save_record(
        manager,
        m.ArchitectureScenario(),
        {
            "unit": unit,
            "owner": manager,
            "title": "Target modernization",
            "baseline": baseline,
            "plan_revision": revision,
            "target_description": "Automate intake",
            "gaps": "Manual steps",
            "transition_strategy": "Phased rollout",
        },
    )
    with pytest.raises(ValidationError, match="gap"):
        arch.save_record(
            manager,
            m.ArchitectureTransition(),
            {
                "unit": unit,
                "owner": manager,
                "title": "Invalid gap link",
                "scenario": scenario,
                "element": proc,
                "action": action,
                "kind": "CHANGE",
                "target_definition": "Automate",
                "addressed_gaps": [proc],
            },
        )
    transition = arch.save_record(
        manager,
        m.ArchitectureTransition(),
        {
            "unit": unit,
            "owner": manager,
            "title": "Automate intake process",
            "scenario": scenario,
            "element": proc,
            "action": action,
            "kind": "CHANGE",
            "target_definition": "Digital form",
            "addressed_gaps": [gap],
        },
    )
    assert list(transition.addressed_gaps.all()) == [gap]
    health = arch.architecture_health(manager)
    assert gap not in health["unaddressed_gaps"]

    client.force_login(manager)
    gap_detail = client.get(reverse("management:architecture-detail", args=["elements", gap.pk]))
    assert gap_detail.status_code == 200
    assert gap_detail.context["gap_context"]["affected"][0].target_id == proc.pk
    assert gap_detail.context["gap_context"]["transitions"] == [transition]
    sc_detail = client.get(reverse("management:architecture-detail", args=["scenarios", scenario.pk]))
    assert sc_detail.context["scenario_progress"]["total"] == 1
    assert sc_detail.context["comparison"][0]["addressed_gaps"] == [gap]

    definition = planning_assurance.scenario_definition(scenario)
    assert definition["transitions"][0]["addressed_gaps_digest"] == arch.digest([str(gap.pk)])
    arch.save_record(manager, transition, {"addressed_gaps": []})
    legacy_shape = planning_assurance.scenario_definition(scenario)
    assert "addressed_gaps_digest" not in legacy_shape["transitions"][0]
    assert definition != legacy_shape
    arch.save_record(manager, transition, {"addressed_gaps": [gap]})
    assert planning_assurance.scenario_definition(scenario) == definition

    planning.submit_plan_revision(revision, manager, approver)
    _approve_plan(revision, approver, **_decision("ATA-ARCHITECTURE-GAPS"))
    revision.refresh_from_db()
    assert revision.snapshot["restricted"]["assurance"]["scenarios"] == [definition]
    successor = planning.create_plan_revision(revision.plan, manager)
    copied = successor.architecture_scenarios.get().transitions.get()
    assert list(copied.addressed_gaps.all()) == [gap]
    overview = client.get(reverse("management:governance-overview")).context
    card = next(row for row in overview["kpis"] if row["label"] == "Approved architecture transitions")
    assert card["value"] == 1
    assert list(client.get(card["value_url"]).context["page_obj"]) == [transition]


def test_draft_deletion_and_direct_element_retirement(architect, unit, client, user_factory):
    from core.models import AccessRole, Capability

    draft = element(architect, unit, "DRAFT-DEL")
    deleter = user_factory(role=None)
    role = AccessRole.objects.create(code="ARCH-FULL-DEL", name="Arch deleter")
    role.capabilities.set(
        Capability.objects.filter(
            code__in=[
                "governance.architecture.read",
                "governance.architecture.create",
                "governance.architecture.update",
                "governance.architecture.delete",
                "governance.architecture.review",
            ]
        )
    )
    RoleAssignment.objects.create(user=deleter, role=role, unit=unit)

    api = APIClient()
    api.force_authenticate(deleter)
    assert api.delete(reverse("architecture-elements-detail", args=[draft.pk])).status_code == 204
    assert not m.ArchitectureElement.objects.filter(pk=draft.pk).exists()

    # Verified records cannot be deleted, but can be retired directly when free of active relations.
    verified = arch.verify(deleter, element(deleter, unit, "VER-RET"), "Checked")
    assert api.delete(reverse("architecture-elements-detail", args=[verified.pk])).status_code == 400
    partner = arch.verify(deleter, element(deleter, unit, "VER-PARTNER", kind="GAP"), "Checked gap")
    rel = arch.verify(
        deleter,
        arch.save_record(
            deleter,
            m.ArchitectureRelation(),
            {
                "unit": unit,
                "owner": deleter,
                "title": "Gap link",
                "source": partner,
                "target": verified,
                "kind": "AFFECTS",
                "rationale": "Active link",
            },
        ),
        "Link verified",
    )
    with pytest.raises(ValidationError, match="Retire active relationships"):
        arch.retire_element(deleter, verified, "Trying to retire with active link")

    arch.retire_relation(deleter, rel, "Link retired first")
    retire_resp = api.post(
        reverse("architecture-elements-retire", args=[verified.pk]),
        {"evidence": "Process decommissioned"},
    )
    assert retire_resp.status_code == 200
    verified.refresh_from_db()
    assert verified.state == "RETIRED"
    assert arch.is_current(verified)


def test_retirement_respects_supplier_catalog_state(architect, unit):
    RoleAssignment.objects.create(user=architect, role_id=Role.SERVICE_ARCHITECT, unit=None)
    supplier = m.Supplier.objects.create(legal_name="Catalog supplier")
    wrapper = element(architect, unit, "SUPPLIER", kind="RESOURCE", resource=supplier.topology_node)
    with pytest.raises(ValidationError, match="canonical catalog"):
        arch.retire_element(architect, wrapper, "Check catalog state")
    supplier.status = "INACTIVE"
    supplier.save()
    retired = arch.retire_element(architect, wrapper, "Supplier deactivated")
    assert retired.state == "RETIRED"
    assert arch.is_current(retired)


def test_catalog_sync_and_bulk_verify_for_small_team(architect, unit, client, user_factory):
    admin = user_factory(superuser=True)
    app = m.Application.objects.create(
        name="Institutional ERP", description="Core institutional ERP", unit=unit, owner=admin
    )
    cap = m.ReferenceValue.objects.create(
        kind="BUSINESS_CAPABILITY", code="CAP-SYNC", label="Budget execution"
    )
    stream = m.ValueStream.objects.create(
        unit=unit,
        owner=architect,
        title="Budget disbursement",
        beneficiaries="Citizens",
        expected_outcome="Timely payments",
        description="End-to-end disbursement",
    )
    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    RoleAssignment.objects.create(user=architect, role_id=Role.GOVERNANCE_MANAGER, unit=unit)
    body = m.GovernanceBody.objects.create(
        unit=unit, code="COMMITTEE", name="Governance committee", mandate="Direct governance", chair=owner
    )
    decision = m.GovernanceDecision.objects.create(
        unit=unit,
        title="Replace manual intake",
        reference="DEC-SYNC",
        decision_body=body,
        decided_on=timezone.localdate(),
        decision="Adopt a digital intake service",
        rationale="Need for tracking",
        owner=owner,
    )

    candidates = arch.catalog_sync_candidates(architect, unit)
    keys = {row["key"] for row in candidates}
    assert f"RESOURCE:{app.topology_node.pk}" in keys
    assert f"CAPABILITY:{cap.pk}" in keys
    assert f"VALUE_STREAM:{stream.pk}" in keys
    assert f"DECISION:{decision.pk}" in keys

    client.force_login(architect)
    sync_url = reverse("management:architecture-sync")
    assert client.get(sync_url).status_code == 200
    assert client.get(sync_url, {"unit": "not-a-uuid"}).status_code == 400
    past = client.post(
        sync_url,
        {
            "unit": str(unit.pk),
            "confirm": "1",
            "next_review": (timezone.localdate() - timedelta(days=1)).isoformat(),
            "items": [f"CAPABILITY:{cap.pk}"],
        },
    )
    assert past.status_code == 200 and "Schedule a future architecture review." in past.context["errors"]
    resp = client.post(
        sync_url,
        {
            "unit": str(unit.pk),
            "confirm": "1",
            "next_review": (timezone.localdate() + timedelta(days=180)).isoformat(),
            "items": [f"RESOURCE:{app.topology_node.pk}", f"CAPABILITY:{cap.pk}", f"DECISION:{decision.pk}"],
        },
    )
    assert resp.status_code == 302
    created = list(m.ArchitectureElement.objects.filter(unit=unit).order_by("code"))
    assert len(created) == 3
    assert all(row.state == "DRAFT" for row in created)
    assert next(row for row in created if row.decision_id == decision.pk).description == decision.decision
    # Already-imported items disappear from sync candidates.
    remaining = {row["key"] for row in arch.catalog_sync_candidates(architect, unit)}
    assert f"RESOURCE:{app.topology_node.pk}" not in remaining

    # Bulk verify creates individual snapshots for every selected draft.
    bulk_url = reverse("management:architecture-bulk-verify", args=["elements"])
    resp_bulk = client.post(
        bulk_url,
        {
            "confirm": "1",
            "ids": [str(row.pk) for row in created],
            "evidence": "Confirmed against production catalog",
        },
    )
    assert resp_bulk.status_code == 302
    for row in created:
        row.refresh_from_db()
        assert row.state == "VERIFIED" and arch.is_current(row)
    assert m.ArchitectureSnapshot.objects.filter(unit=unit).count() == 3


def test_bulk_verification_rejects_a_selection_changed_since_preview(architect, unit, client):
    remaining = element(architect, unit, "KEEP")
    removed = element(architect, unit, "REMOVE")
    selection = [str(remaining.pk), str(removed.pk)]
    client.force_login(architect)
    bulk_url = reverse("management:architecture-bulk-verify", args=["elements"])
    assert client.post(bulk_url, {"ids": selection}).status_code == 200
    removed.delete()
    response = client.post(
        bulk_url, {"ids": selection, "confirm": "1", "evidence": "Catalog verified"}, follow=True
    )
    assert response.status_code == 200
    assert b"Some selected records are unavailable." in response.content
    remaining.refresh_from_db()
    assert remaining.state == "DRAFT"
    assert not m.ArchitectureSnapshot.objects.filter(unit=unit).exists()


def test_adaptive_element_form_prunes_irrelevant_fields(architect, unit, client):
    client.force_login(architect)
    data_form = client.get(
        reverse("management:architecture-create", args=["elements"]), {"kind": "DATA"}
    ).context["form"]
    assert "classification" in data_form.fields and data_form.fields["classification"].required
    assert "authoritative_source" in data_form.fields and data_form.fields["authoritative_source"].required
    assert "resource" not in data_form.fields and "capability" not in data_form.fields

    principle_form = client.get(
        reverse("management:architecture-create", args=["elements"]), {"kind": "PRINCIPLE"}
    ).context["form"]
    assert "guiding_revision" in principle_form.fields and principle_form.fields["guiding_revision"].required
    assert "classification" not in principle_form.fields and "parent" not in principle_form.fields


def test_architecture_alerts_and_governance_overview(architect, unit, client):
    from core.models import ModuleConfiguration, Notification
    from governance.jobs import architecture_reviews

    overdue = element(architect, unit, "OVERDUE-EL", next_review=timezone.localdate() - timedelta(days=5))
    result = architecture_reviews({})
    assert result["created"] == 1
    assert Notification.objects.filter(recipient=architect, link__contains=str(overdue.pk)).count() == 1
    # Deduplicated on second run.
    assert architecture_reviews({})["created"] == 0

    gap = element(architect, unit, "MISSING-IT", kind="GAP")
    relation = arch.save_record(
        architect,
        m.ArchitectureRelation(),
        {
            "unit": unit,
            "owner": architect,
            "title": "Gap affects overdue process",
            "source": gap,
            "target": overdue,
            "kind": "AFFECTS",
            "rationale": "Manual steps",
        },
    )
    client.force_login(architect)
    overview = client.get(reverse("management:governance-overview"))
    assert overview.status_code == 200
    cards = {row["label"]: row for row in overview.context["kpis"]}
    pending = cards["Architecture elements pending verification"]
    assert pending["value"] == 2
    assert set(client.get(pending["value_url"]).context["page_obj"]) == {gap, overdue}
    assert list(client.get(pending["detail_url"]).context["page_obj"]) == [relation]
    overdue_card = cards["Overdue architecture reviews"]
    assert overdue_card["value"] == 1
    assert list(client.get(overdue_card["value_url"]).context["page_obj"]) == [overdue]
    assert "architecture_layers" in overview.context["charts"]

    # Urgency, not title order, decides which items survive the priority limit.
    from governance.services.dashboard import SCOPE_PRIORITY_LIMIT, _architecture_overview

    today = timezone.localdate()
    for index in range(SCOPE_PRIORITY_LIMIT):
        element(architect, unit, f"A-DUE-{index:02}", next_review=today + timedelta(days=5))
    _kpis, priorities, _chart = _architecture_overview(
        horizon=today + timedelta(days=30), selected_scope=None, today=today, user=architect
    )
    assert priorities[0]["title"].startswith("OVERDUE-EL")

    # Disabled module hides architecture from overview and skips scheduled job.
    ModuleConfiguration.objects.update_or_create(pk=1, defaults={"disabled_keys": ["architecture"]})
    assert architecture_reviews({}) == {"skipped": "architecture disabled"}
    overview_disabled = client.get(reverse("management:governance-overview"))
    assert "architecture_layers" not in overview_disabled.context["charts"]


def test_review_fixes_layer_multiselect_api_gates_sync_unit_and_team_delete(
    architect, architecture_reader, unit, other_unit, client, user_factory, rf
):
    from django.contrib import admin

    from core.models import AccessRole, Capability, ModuleConfiguration
    from tests.support.planning_workspace import _build_planning_case

    # 1. Multi-select TOGAF layer filter returns union of selected layers.
    app = m.Application.objects.create(
        name="Multi Layer App", description="App", unit=unit, owner=user_factory(superuser=True)
    )
    app_el = element(architect, unit, "ML-APP", kind="RESOURCE", resource=app.topology_node)
    data_el = element(
        architect,
        unit,
        "ML-DATA",
        kind="DATA",
        classification="Internal",
        authoritative_source="https://example.org/data",
    )
    proc_el = element(architect, unit, "ML-PROC", kind="PROCESS")
    client.force_login(architect)
    resp = client.get(
        reverse("management:architecture-list", args=["elements"]),
        {"layer": [m.ArchitectureLayer.APPLICATION, m.ArchitectureLayer.DATA]},
    )
    assert resp.status_code == 200
    assert set(resp.context["page_obj"].object_list) == {app_el, data_el}
    assert proc_el not in resp.context["page_obj"].object_list

    # 2. Unauthorized unit UUID on sync_catalog (UI + API) returns 403.
    sync_url = reverse("management:architecture-sync")
    assert client.get(sync_url, {"unit": str(other_unit.pk)}).status_code == 403
    assert (
        client.post(
            sync_url,
            {"unit": str(other_unit.pk), "confirm": "1", "items": ["CAPABILITY:missing"]},
        ).status_code
        == 403
    )

    api = APIClient()
    stranger = user_factory(role=None)
    api.force_authenticate(stranger)
    assert api.get(reverse("architecture-elements-health")).status_code == 403
    assert api.get(reverse("architecture-elements-catalog-sync")).status_code == 403

    api.force_authenticate(architecture_reader)
    assert api.get(reverse("architecture-elements-health")).status_code == 200
    assert api.get(reverse("architecture-elements-catalog-sync")).status_code == 403

    api.force_authenticate(architect)
    assert (
        api.get(reverse("architecture-elements-catalog-sync"), {"unit": str(other_unit.pk)}).status_code
        == 403
    )

    # 3. can_delete_draft enforces planning team membership on scenarios/transitions,
    #    and superseded revisions do not count as addressing gaps.
    manager, _approver, _cycle, _foundation, _need, revision, action = _build_planning_case(
        unit, lambda: user_factory(superuser=True)
    )
    RoleAssignment.objects.create(user=manager, role_id=Role.SERVICE_ARCHITECT, unit=unit)
    gap = arch.verify(manager, element(manager, unit, "ML-GAP", kind="GAP"), "Confirmed")
    for item in (app_el, data_el, proc_el):
        arch.verify(manager, item, "Confirmed")
    baseline = arch.capture(manager, unit, "Baseline")
    scenario = arch.save_record(
        manager,
        m.ArchitectureScenario(),
        {
            "unit": unit,
            "owner": manager,
            "title": "Team-guarded scenario",
            "baseline": baseline,
            "plan_revision": revision,
            "target_description": "Target",
            "gaps": "Gap",
            "transition_strategy": "Strategy",
        },
    )
    transition = arch.save_record(
        manager,
        m.ArchitectureTransition(),
        {
            "unit": unit,
            "owner": manager,
            "title": "Team-guarded transition",
            "scenario": scenario,
            "element": proc_el,
            "action": action,
            "kind": "CHANGE",
            "target_definition": "Update process",
            "addressed_gaps": [gap],
        },
    )
    outsider = user_factory(role=None)
    del_role = AccessRole.objects.create(code="ARCH-DEL-OUTSIDER", name="Arch deleter outsider")
    del_role.capabilities.set(
        Capability.objects.filter(
            code__in=["governance.architecture.read", "governance.architecture.delete"]
        )
    )
    RoleAssignment.objects.create(user=outsider, role=del_role, unit=None)
    RoleAssignment.objects.create(user=outsider, role_id=Role.SERVICE_ARCHITECT, unit=None)
    RoleAssignment.objects.create(user=outsider, role_id=Role.GOVERNANCE_MANAGER, unit=None)
    assert arch.visible(outsider, m.ArchitectureTransition).filter(pk=transition.pk).exists()
    assert not arch.can_delete_draft(outsider, transition)
    assert not arch.can_delete_draft(outsider, scenario)

    assert gap not in arch.architecture_health(manager)["unaddressed_gaps"]
    m.ICTPlanRevision.objects.filter(pk=revision.pk).update(state="SUPERSEDED")
    assert gap in arch.architecture_health(manager)["unaddressed_gaps"]

    # 4. Reviewer-only user can inspect ArchitectureElement in Django admin.
    reviewer_only = user_factory(role=None)
    rev_role = AccessRole.objects.create(code="ARCH-REV-ONLY", name="Arch reviewer only")
    rev_role.capabilities.set(
        Capability.objects.filter(
            code__in=["governance.architecture.read", "governance.architecture.review"]
        )
    )
    RoleAssignment.objects.create(user=reviewer_only, role=rev_role, unit=unit)
    req = rf.get("/")
    req.user = reviewer_only
    model_admin = admin.site.get_model_admin(m.ArchitectureElement)
    assert model_admin.has_view_permission(req)
    assert model_admin.has_view_permission(req, proc_el)

    # 5. Disabled architecture module blocks health, catalog-sync, and bulk-verify API endpoints.
    ModuleConfiguration.objects.update_or_create(pk=1, defaults={"disabled_keys": ["architecture"]})
    assert api.get(reverse("architecture-elements-health")).status_code == 403
    assert api.get(reverse("architecture-elements-catalog-sync")).status_code == 403
    assert (
        api.post(
            reverse("architecture-elements-bulk-verify"),
            {"pks": [str(proc_el.pk)], "evidence": "Check"},
            format="json",
        ).status_code
        == 403
    )


def test_review_fixes_bpm_delete_hidden_gaps_bulk_scope_and_badges(
    architect, unit, other_unit, client, user_factory
):
    from core.models import AccessRole, Capability
    from governance.bpm_models import ProcessCycle, ProcessDelivery
    from governance.models import GuidingDocument, GuidingDocumentVisibility
    from governance.services.guiding_documents import approve_revision, revoke_revision, submit_revision
    from tests.support.grc_governance import _catalog, _draft_revision
    from tests.support.it_processes import make_process
    from tests.support.planning_workspace import _build_planning_case

    # 1. Draft transition referenced by a BPM ProcessDelivery cannot be deleted (ValidationError, not ProtectedError).
    manager, _approver, _cycle, _foundation, _need, revision, action = _build_planning_case(
        unit, lambda: user_factory(superuser=True)
    )
    del_role = AccessRole.objects.create(code="ARCH-ALL-UNIT", name="Arch full unit")
    del_role.capabilities.set(
        Capability.objects.filter(
            code__in=[
                "governance.architecture.read",
                "governance.architecture.create",
                "governance.architecture.update",
                "governance.architecture.delete",
                "governance.architecture.review",
            ]
        )
    )
    RoleAssignment.objects.create(user=manager, role=del_role, unit=unit)
    other_unit_grant = RoleAssignment.objects.create(user=manager, role=del_role, unit=other_unit)
    proc_el = arch.verify(manager, element(manager, unit, "BPM-PROC"), "Confirmed")
    visible_gap = arch.verify(manager, element(manager, unit, "BPM-GAP-1", kind="GAP"), "Confirmed")
    hidden_gap = arch.verify(manager, element(manager, other_unit, "BPM-GAP-2", kind="GAP"), "Confirmed")
    baseline = arch.capture(manager, unit, "Baseline for BPM check")
    scenario = arch.save_record(
        manager,
        m.ArchitectureScenario(),
        {
            "unit": unit,
            "owner": manager,
            "title": "BPM-linked scenario",
            "baseline": baseline,
            "plan_revision": revision,
            "target_description": "Target",
            "gaps": "Gaps",
            "transition_strategy": "Strategy",
        },
    )
    transition = arch.save_record(
        manager,
        m.ArchitectureTransition(),
        {
            "unit": unit,
            "owner": manager,
            "title": "BPM-linked transition",
            "scenario": scenario,
            "element": proc_el,
            "action": action,
            "kind": "CHANGE",
            "target_definition": "Update",
            "addressed_gaps": [visible_gap, hidden_gap],
        },
    )
    it_process = make_process(unit, manager)
    bpm_cycle = ProcessCycle.objects.create(
        process=it_process,
        unit=unit,
        owner=manager,
        created_by=manager,
        title="Intake cycle",
        problem="Manual steps",
        expected_outcome="Automated",
        due_date=timezone.localdate() + timedelta(days=30),
    )
    ProcessDelivery.objects.create(
        cycle=bpm_cycle,
        kind="transition",
        key="tr-1",
        reason="Deliver architecture change",
        created_by=manager,
        transition=transition,
    )
    assert not arch.can_delete_draft(manager, transition)
    with pytest.raises(ValidationError, match="without linked history or references"):
        arch.delete_draft(manager, transition)

    # 2. Editing a transition without visibility to a linked gap preserves that gap.
    other_unit_grant.delete()
    assert not arch.visible(manager, m.ArchitectureElement).filter(pk=hidden_gap.pk).exists()
    arch.save_record(
        manager,
        transition,
        {"title": "Updated title", "addressed_gaps": [visible_gap]},
    )
    assert set(transition.addressed_gaps.values_list("pk", flat=True)) == {visible_gap.pk, hidden_gap.pk}
    RoleAssignment.objects.create(user=manager, role=del_role, unit=other_unit)

    # 3. Mixed review/read unit reviewer only gets bulk-verify checkboxes for reviewable units and 403 on read-only unit preview.
    mixed = user_factory(role=None)
    rev_role = AccessRole.objects.create(code="ARCH-REV-MIX", name="Arch reviewer mixed")
    rev_role.capabilities.set(
        Capability.objects.filter(code__in=["governance.architecture.read", "governance.architecture.review"])
    )
    read_role = AccessRole.objects.create(code="ARCH-READ-MIX", name="Arch reader mixed")
    read_role.capabilities.set(Capability.objects.filter(code__in=["governance.architecture.read"]))
    RoleAssignment.objects.create(user=mixed, role=rev_role, unit=unit)
    RoleAssignment.objects.create(user=mixed, role=read_role, unit=other_unit)
    other_el = element(manager, other_unit, "OTHER-EL")

    assert not arch.can_retire_element(mixed, m.ArchitectureElement(unit=unit))
    assert not arch.can_retire_element(mixed, other_el)
    assert arch.can_retire_element(mixed, proc_el)

    client.force_login(mixed)
    list_resp = client.get(reverse("management:architecture-list", args=["elements"]))
    assert list_resp.status_code == 200
    rows_by_pk = {row.pk: row for row in list_resp.context["page_obj"].object_list}
    assert rows_by_pk[proc_el.pk].can_bulk_verify is True
    assert rows_by_pk[other_el.pk].can_bulk_verify is False
    assert (
        client.post(
            reverse("management:architecture-bulk-verify", args=["elements"]),
            {"ids": [str(other_el.pk)]},
        ).status_code
        == 403
    )

    # 4. Warning badges use ui-tone-warning and layer badges include pending=active.
    overdue = element(manager, unit, "BADGE-OVERDUE", next_review=timezone.localdate() - timedelta(days=2))
    author = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    doc_approver = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    doc = GuidingDocument.objects.create(
        code="DOC-BADGE",
        kind="POLICY",
        unit=unit,
        owner=author,
        visibility=GuidingDocumentVisibility.INTERNAL,
    )
    doc_rev = _draft_revision(doc, *_catalog(author), author)
    submit_revision(doc_rev, author, doc_approver)
    doc_rev = approve_revision(doc_rev, doc_approver)
    principle = arch.verify(
        manager,
        element(manager, unit, "BADGE-PRINCIPLE", kind="PRINCIPLE", guiding_revision=doc_rev),
        "Verified",
    )
    revoke_revision(doc_rev, author, reason="Revoked")

    client.force_login(manager)
    list_html = client.get(reverse("management:architecture-list", args=["elements"])).content.decode()
    assert "ui-badge-warning" not in list_html
    assert "ui-tone-warning" in list_html
    assert f"layer={overdue.togaf_layer}&amp;pending=active" in list_html

    matrices_html = client.get(reverse("management:architecture-matrices")).content.decode()
    assert "ui-badge-warning" not in matrices_html
    assert "ui-tone-warning" in matrices_html
    assert f"layer={principle.togaf_layer}&amp;pending=active" in matrices_html
