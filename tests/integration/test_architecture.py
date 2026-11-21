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
    for index in range(5):
        item = element(architect, unit, f"BULK-{index}")
        arch.verify(architect, item, "Verified")
    with django_assert_num_queries(count):
        result = arch.repository(architect)
    assert len(result["elements"]) == len(first["elements"]) + 5
    assert result["pending"] == 0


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


def test_revoked_source_document_makes_principle_stale(architect, unit, user_factory):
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
