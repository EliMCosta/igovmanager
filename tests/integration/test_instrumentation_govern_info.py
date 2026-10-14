from collections import Counter

import pytest
from django.core.management import call_command
from django.urls import reverse

from core.access_control import granular_codes_for_capability
from core.models import (
    AccessRole,
    AssignmentSource,
    Capability,
    CapabilityCode,
    JobPosition,
    JobPositionKind,
    OrganizationUnit,
    Position,
    Role,
    RoleAssignment,
    SegregationRule,
)
from governance.models import (
    ConfigurationItem,
    NodeKind,
    OperationalEvent,
    ProcessExecution,
    RelationKind,
    Service,
    ServiceType,
    TopologyEdge,
    TopologyNode,
)
from governance.services import process_execution as monitoring
from tests.support.planning_workspace import planning_case as _planning_case

pytestmark = pytest.mark.django_db
planning_case = _planning_case


def _counted(process_key, since=0):
    rows = OperationalEvent.objects.filter(process_key=process_key, pk__gt=since)
    return Counter(rows.values_list("task_key", "unit_id"))


def _last_counted():
    return OperationalEvent.objects.order_by("-pk").values_list("pk", flat=True).first() or 0


def test_catalog_topology_counts_catalog_and_dependency_operations(client, unit, user_factory):
    manager = user_factory(role=None)
    everything = AccessRole.objects.create(code="TOPOLOGY_TEST", name="Topology test")
    everything.capabilities.add(*Capability.objects.all())
    RoleAssignment.objects.create(user=manager, role=everything)  # imported nodes have no unit yet
    since = _last_counted()
    business = Service.objects.create(
        name="Citizen services", service_type=ServiceType.BUSINESS, description="Final", unit=unit
    )
    technical = ConfigurationItem.objects.create(name="LDAP server", description="CI", unit=unit)
    edge = TopologyEdge.objects.create(
        source=business.topology_node, target=technical.topology_node, relation=RelationKind.DEPENDS_ON
    )
    imported = TopologyNode.objects.create(
        kind=NodeKind.CI, label="Imported switch", external_source="GLPI:1", external_id="ci:1"
    )
    client.force_login(manager)
    client.post(reverse("management:topology-node-scope", args=[imported.pk]), {"unit": unit.pk})
    client.post(reverse("management:edge-delete", args=[edge.pk]), {"reason": "Replaced by a new server"})
    assert not TopologyEdge.objects.filter(pk=edge.pk).exists()

    assert _counted("catalog-topology", since) == {
        ("catalog-topology-catalog-1", unit.pk): 2,
        ("catalog-topology-node-1", unit.pk): 2,
        ("catalog-topology-edge-1", unit.pk): 1,
        ("catalog-topology-scope-scope", unit.pk): 1,  # the import itself is not counted
        ("catalog-topology-remove-remove", unit.pk): 1,  # the deletion after it is not counted again
    }


def test_architecture_transition_counts_modelling_baseline_and_realization(planning_case):
    from governance.services import architecture as arch
    from tests.support.planning_value import investment

    since = _last_counted()
    _revision, _assessment, transition, element, _baseline = investment(planning_case)
    prepared = _counted("architecture-transition", since)
    unit_id = element.unit_id
    assert prepared[("architecture-transition-model-1", unit_id)] >= 1
    assert prepared[("architecture-transition-verify_baseline-1", unit_id)] >= 1
    assert prepared[("architecture-transition-baseline-1", unit_id)] == 1
    assert prepared[("architecture-transition-scenario-scenario", unit_id)] >= 2
    assert ("architecture-transition-verify-1", unit_id) not in prepared

    since = _last_counted()
    arch.realize(planning_case[0], transition, "IT validated the implemented process")
    # Realizing applies the target attributes, verifies the element through it and records the delivery.
    assert _counted("architecture-transition", since) == {
        ("architecture-transition-model-1", unit_id): 1,
        ("architecture-transition-verify-1", unit_id): 1,
        ("architecture-transition-deliver-1", unit_id): 1,
    }


def test_publication_cycles_are_observed_from_state_changes(unit, other_unit, user_factory):
    from governance.services.publication import (
        approve,
        prepare_draft,
        return_for_revision,
        submit_for_review,
        withdraw,
    )

    editor = user_factory(role=Role.EDITOR, unit=unit)
    publisher = user_factory(role=Role.PUBLISHER, unit=unit)
    service = Service.objects.create(
        name="Published service", service_type=ServiceType.BUSINESS, description="Portal.", unit=unit
    )
    publication = prepare_draft(service, editor)
    submit_for_review(publication, editor, publisher)
    return_for_revision(publication, publisher, reason="Clarify the audience.")
    prepare_draft(service, editor)  # the returned draft is updated in the same preparation
    submit_for_review(publication, editor, publisher)
    approve(publication, publisher)
    withdraw(publication, publisher, reason="Service under review.")
    prepare_draft(service, editor)

    first, second = ProcessExecution.objects.filter(
        process_key="publication", subject_id=str(publication.pk)
    ).order_by("cycle")
    assert (first.state, first.outcome, first.path, first.coverage, first.rework_count) == (
        "COMPLETED",
        "PUBLISHED",
        "publish",
        "FULL",
        1,
    )
    assert first.unit_id == unit.pk
    assert list(first.occurrences.values_list("activity", "responsible_id")) == [
        ("prepare", editor.pk),
        ("review", publisher.pk),
        ("prepare", editor.pk),
        ("review", publisher.pk),
    ]
    assert (second.state, second.cycle, second.predecessor_id) == ("RUNNING", 2, first.pk)
    assert list(second.occurrences.values_list("activity", flat=True)) == ["prepare"]
    assert monitoring.executions(publisher, "publication").count() == 2
    outsider = user_factory(role=Role.PUBLISHER, unit=other_unit)
    assert not monitoring.executions(outsider, "publication").exists()
    monitoring.reconcile()
    assert set(
        ProcessExecution.objects.filter(pk__in=[first.pk, second.pk]).values_list("divergence", flat=True)
    ) == {""}


def test_identity_access_counts_structure_assignment_sync_and_authentication(unit, user_factory, monkeypatch):
    user = user_factory(role=None)
    since = _last_counted()
    OrganizationUnit.objects.create(code="STI-2", name="Infrastructure")
    role = AccessRole.objects.create(code="AUDIT_READER", name="Audit reader")
    role.capabilities.add(*granular_codes_for_capability(CapabilityCode.AUDIT_VIEW))
    SegregationRule.objects.create(role_a=role, role_b_id=Role.PUBLISHER, reason="Four eyes")
    local = RoleAssignment.objects.create(user=user, role=role, unit=unit)
    local.delete()
    RoleAssignment.objects.create(user=user, role_id=Role.AUDITOR, source=AssignmentSource.LDAP)

    from core.positions import save_position

    career = JobPosition.objects.create(kind=JobPositionKind.CAREER, code="ATI", name="IT Analyst")
    save_position(
        Position(unit=unit, career_position=career, occupant=user), [AccessRole.objects.get(pk=Role.EDITOR)]
    )
    monkeypatch.setenv("LOCAL_ADMIN_PASSWORD", "a-long-emergency-password")
    call_command("bootstrap_admin")

    counted = _counted("identity-access", since)
    assert counted[("identity-access-structure-1", None)] == 4  # unit, role, its capability, career
    assert counted[("identity-access-structure-1", unit.pk)] >= 1  # the seat and its default roles
    assert counted[("identity-access-structure-sod", None)] == 1
    assert counted[("identity-access-assign-1", unit.pk)] == 1
    assert counted[("identity-access-review-1", unit.pk)] == 1
    assert counted[("identity-access-sync-directory", None)] == 1
    assert counted[("identity-access-sync-position", unit.pk)] == 1
    assert counted[("identity-access-authenticate-1", None)] == 1
