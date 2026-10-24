from __future__ import annotations

from datetime import timedelta

import pytest
from django.core.exceptions import ValidationError
from django.db import connection
from django.urls import reverse
from django.utils import timezone

from compliance.forms import ControlResponsibilityForm
from compliance.models import (
    BaselineDirectControl,
    BaselineRevision,
    ComplianceProgram,
    ControlCadence,
    ControlResponsibility,
    ResponsibilityKind,
)
from compliance.services.programs import activate_baseline, create_next_baseline, rebuild_baseline_controls
from core.models import Role
from governance.models import (
    DecisionStatus,
    GovernanceBody,
    GovernanceDecision,
    GuidingDocument,
    GuidingDocumentVisibility,
)
from governance.services.guiding_documents import approve_revision, submit_revision
from tests.support.client import institutional_url, refused_post, without_analysis_html
from tests.support.grc_governance import _catalog as _catalog
from tests.support.grc_governance import _draft_revision as _draft_revision
from tests.support.planning_helpers import plan_execution as plan_execution


@pytest.mark.django_db
def test_organization_and_decision_detail_respect_scope(client, unit, other_unit, user_factory):
    manager = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    outsider = user_factory(role=Role.GOVERNANCE_MANAGER, unit=other_unit)
    body = GovernanceBody.objects.create(
        code="CGOV",
        name="Governance Committee",
        unit=unit,
        mandate="Direct and oversee the GRC system.",
        chair=manager,
    )
    body.members.add(manager)
    decision = GovernanceDecision.objects.create(
        reference="DEC-01",
        title="Approve GRC strategy",
        unit=unit,
        decision_body=body,
        decided_on=timezone.localdate(),
        decision="Strategy approved.",
        rationale="Alignment with the SCF.",
        owner=manager,
        due_date=timezone.localdate() + timedelta(days=30),
        status=DecisionStatus.OPEN,
    )

    client.force_login(manager)
    organization = client.get(reverse("management:organization"))
    assert organization.status_code == 200
    assert "Governance Committee" in without_analysis_html(organization.content.decode())
    detail = client.get(reverse("management:decision-detail", args=[decision.pk]))
    assert detail.status_code == 200
    assert "Strategy approved" in without_analysis_html(detail.content.decode())

    client.force_login(outsider)
    assert client.get(reverse("management:decision-detail", args=[decision.pk])).status_code == 404
    assert client.get(reverse("management:governance-body-edit", args=[body.pk])).status_code == 403


@pytest.mark.django_db
def test_decision_detail_names_its_demands_and_their_own_states(client, unit, user_factory):
    from governance import models as m

    manager = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    body = GovernanceBody.objects.create(
        code="CGOV-DEMAND", name="Governance Committee", unit=unit, mandate="Direct.", chair=manager
    )
    decision = GovernanceDecision.objects.create(
        reference="DEC-DEMAND",
        title="Improve access reviews",
        unit=unit,
        decision_body=body,
        decided_on=timezone.localdate(),
        decision="Review accesses monthly.",
        rationale="Reduce improper access.",
        owner=manager,
        status=DecisionStatus.IMPLEMENTED,
    )
    m.PlanningDemand.objects.create(
        unit=unit,
        owner=manager,
        requester=manager,
        title="Monthly access review routine",
        category="SERVICE",
        description="Review accesses",
        justification="Decision DEC-DEMAND",
        expected_outcome="Improper accesses revoked",
        source_decision=decision,
    )
    client.force_login(manager)
    page = client.get(reverse("management:decision-detail", args=[decision.pk])).content.decode()
    assert "Demands from this decision" in page
    assert "Monthly access review routine" in page and "Awaiting triage" in page


@pytest.mark.django_db
def test_rasci_is_scoped_hashed_immutable_and_copied(client, unit, other_unit, user_factory):
    manager = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    consulted = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    outsider = user_factory(role=Role.VIEWER, unit=other_unit)
    release, control = _catalog(manager)
    program = ComplianceProgram.objects.create(code="TIC", name="TIC", unit=unit)
    baseline = BaselineRevision.objects.create(
        program=program,
        release=release,
        revision=1,
        created_by=manager,
    )
    BaselineDirectControl.objects.create(baseline=baseline, control=control)
    [item] = rebuild_baseline_controls(baseline)
    item.owner = manager
    item.target_maturity = 3
    item.cadence = ControlCadence.ANNUAL
    item.full_clean(exclude=["services", "processes", "contracts"])
    item.save()
    assert set(item.responsibilities.values_list("responsibility", flat=True)) == {"R", "A"}

    duplicate_a = ControlResponsibility(
        program_control=item,
        user=consulted,
        responsibility=ResponsibilityKind.ACCOUNTABLE,
    )
    with pytest.raises(ValidationError, match="exactly an A-role"):
        duplicate_a.full_clean()
    outside_scope = ControlResponsibility(
        program_control=item,
        user=outsider,
        responsibility=ResponsibilityKind.INFORMED,
    )
    with pytest.raises(ValidationError, match="scope"):
        outside_scope.full_clean()
    client.force_login(manager)
    added = client.post(
        reverse("compliance:control-responsibility-add", args=[item.pk]),
        {
            "user": str(consulted.pk),
            "responsibility": ResponsibilityKind.CONSULTED,
        },
    )
    assert added.status_code == 302
    consulted_assignment = item.responsibilities.get(
        user=consulted,
        responsibility=ResponsibilityKind.CONSULTED,
    )

    assert client.get(reverse("compliance:baseline-detail", args=[baseline.pk])).status_code == 200
    assert client.get(reverse("compliance:program-control-edit", args=[item.pk])).status_code == 200
    owner_responsibility = item.responsibilities.get(
        user=manager,
        responsibility=ResponsibilityKind.RESPONSIBLE,
    )
    protected_update = client.patch(
        f"/api/v1/management/compliance/responsibilities/{owner_responsibility.pk}/",
        {"responsibility": ResponsibilityKind.CONSULTED},
        content_type="application/json",
    )
    assert protected_update.status_code == 400
    owner_responsibility.refresh_from_db()
    assert owner_responsibility.responsibility == ResponsibilityKind.RESPONSIBLE

    plan_execution(baseline=baseline)
    activate_baseline(baseline, manager)
    baseline.refresh_from_db()
    assert baseline.snapshot_hash
    with pytest.raises(ValidationError, match="unchangeable"):
        consulted_assignment.delete()
    protected_remove = client.post(
        reverse("compliance:control-responsibility-remove", args=[consulted_assignment.pk])
    )
    assert refused_post(protected_remove)
    assert ControlResponsibility.objects.filter(pk=consulted_assignment.pk).exists()

    next_baseline, warnings = create_next_baseline(program, release, manager)
    assert warnings == []
    next_item = next_baseline.controls.get(control__code="GOV-01")
    assert set(next_item.responsibilities.values_list("user_id", "responsibility")) == set(
        item.responsibilities.values_list("user_id", "responsibility")
    )


@pytest.mark.django_db(transaction=True)
def test_rasci_mutations_lock_the_baseline(user_factory, monkeypatch):
    manager = user_factory(role=Role.GOVERNANCE_MANAGER)
    consulted = user_factory(role=Role.VIEWER)
    release, control = _catalog(manager, "19")
    program = ComplianceProgram.objects.create(code="RASCI-LOCK", name="RASCI lock")
    baseline = BaselineRevision.objects.create(
        program=program,
        release=release,
        revision=1,
        created_by=manager,
    )
    BaselineDirectControl.objects.create(baseline=baseline, control=control)
    item = rebuild_baseline_controls(baseline)[0]
    lock_states = []
    select_for_update = BaselineRevision.objects.select_for_update

    def tracked_select_for_update(*args, **kwargs):
        lock_states.append(connection.in_atomic_block)
        return select_for_update(*args, **kwargs)

    monkeypatch.setattr(BaselineRevision.objects, "select_for_update", tracked_select_for_update)
    assignment = ControlResponsibility(
        program_control=item,
        user=consulted,
        responsibility=ResponsibilityKind.CONSULTED,
    )

    assignment.save()
    assignment.delete()

    assert lock_states == [True, True]


@pytest.mark.django_db
def test_next_baseline_omits_an_owner_who_became_invalid(user_factory):
    manager = user_factory(role=Role.GOVERNANCE_MANAGER)
    owner = user_factory(role=Role.GOVERNANCE_MANAGER)
    release, control = _catalog(manager, "16")
    program = ComplianceProgram.objects.create(code="OWNER-REV", name="Owner revision")
    baseline = BaselineRevision.objects.create(
        program=program,
        release=release,
        revision=1,
        created_by=manager,
    )
    BaselineDirectControl.objects.create(baseline=baseline, control=control)
    item = rebuild_baseline_controls(baseline)[0]
    item.owner = owner
    item.target_maturity = 3
    item.cadence = ControlCadence.ANNUAL
    item.save()
    plan_execution(baseline=baseline)
    activate_baseline(baseline, manager)

    owner.is_active = False
    owner.save(update_fields=["is_active"])

    next_baseline, warnings = create_next_baseline(program, release, manager)
    next_item = next_baseline.controls.get(control=control)

    assert next_item.owner is None
    assert not next_item.responsibilities.exists()
    assert any("Responsible for GOV-01 was not copied" in warning for warning in warnings)
    assert any("Invalid liabilities of GOV-01" in warning for warning in warnings)


@pytest.mark.django_db
def test_dashboard_counts_inactive_and_out_of_scope_rasci_assignments(
    client,
    user_factory,
):
    manager = user_factory(role=Role.GOVERNANCE_MANAGER)
    owner = user_factory(role=Role.GOVERNANCE_MANAGER)
    viewer = user_factory(role=Role.VIEWER)
    release, control = _catalog(manager, "17")
    program = ComplianceProgram.objects.create(code="RASCI-GAP", name="RASCI gap")
    baseline = BaselineRevision.objects.create(
        program=program,
        release=release,
        revision=1,
        created_by=manager,
    )
    BaselineDirectControl.objects.create(baseline=baseline, control=control)
    item = rebuild_baseline_controls(baseline)[0]
    item.owner = owner
    item.target_maturity = 3
    item.cadence = ControlCadence.ANNUAL
    item.save()
    plan_execution(baseline=baseline)
    activate_baseline(baseline, manager)
    client.force_login(viewer)

    dashboard_url = institutional_url(reverse("management:grc-overview"))

    def rasci_gaps():
        return next(
            kpi["value"] for kpi in client.get(dashboard_url).context["kpis"] if kpi["label"] == "RASCI gaps"
        )

    assert rasci_gaps() == 0

    owner.role_assignments.all().delete()
    assert rasci_gaps() == 1

    owner.role_assignments.create(role=Role.VIEWER)
    owner.is_active = False
    owner.save(update_fields=["is_active"])
    assert rasci_gaps() == 1


@pytest.mark.django_db
def test_required_rasci_user_returns_form_error(user_factory):
    manager = user_factory(role=Role.GOVERNANCE_MANAGER)
    release, control = _catalog(manager, "14")
    program = ComplianceProgram.objects.create(code="RASCI-FORM", name="RASCI form")
    baseline = BaselineRevision.objects.create(
        program=program,
        release=release,
        revision=1,
        created_by=manager,
    )
    BaselineDirectControl.objects.create(baseline=baseline, control=control)
    item = rebuild_baseline_controls(baseline)[0]
    form = ControlResponsibilityForm(
        {"user": "", "responsibility": ResponsibilityKind.CONSULTED},
        program_control=item,
    )

    assert not form.is_valid()
    assert "user" in form.errors


@pytest.mark.django_db
def test_institutional_governance_body_api_updates_remain_scoped(
    client,
    unit,
    user_factory,
):
    global_manager = user_factory(role=Role.GOVERNANCE_MANAGER)
    local_manager = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    body = GovernanceBody.objects.create(
        code="CGOV-GLOBAL",
        name="Global Committee",
        mandate="Institutional governance.",
        chair=global_manager,
    )

    client.force_login(global_manager)
    updated = client.patch(
        f"/api/v1/governance/organization/bodies/{body.pk}/",
        {"name": "Institutional Committee"},
        content_type="application/json",
    )
    assert updated.status_code == 200
    body.refresh_from_db()
    assert body.name == "Institutional Committee"

    local_body = GovernanceBody.objects.create(
        code="CGOV-LOCAL",
        name="Local Committee",
        unit=unit,
        mandate="Local governance.",
        chair=local_manager,
    )
    client.force_login(local_manager)
    promoted = client.patch(
        f"/api/v1/governance/organization/bodies/{local_body.pk}/",
        {"unit": None, "chair": global_manager.pk},
        content_type="application/json",
    )
    assert promoted.status_code == 403
    local_body.refresh_from_db()
    assert local_body.unit_id == unit.pk


@pytest.mark.django_db
def test_api_rejects_inactive_governance_bodies(client, unit, user_factory):
    manager = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    release, control = _catalog(manager, "8")
    body = GovernanceBody.objects.create(
        code="CGOV-INACTIVE",
        name="Inactive committee",
        unit=unit,
        mandate="Body closed.",
        chair=manager,
        active=False,
    )
    document = GuidingDocument.objects.create(
        code="POL-INACTIVE-BODY",
        kind="POLICY",
        unit=unit,
        owner=manager,
        visibility=GuidingDocumentVisibility.INTERNAL,
    )
    client.force_login(manager)

    decision = client.post(
        "/api/v1/governance/decisions/",
        {
            "reference": "DEC-INACTIVE",
            "title": "Invalid decision",
            "unit": str(unit.pk),
            "decision_body": str(body.pk),
            "decided_on": timezone.localdate().isoformat(),
            "decision": "Must not be recorded.",
            "rationale": "The body is inactive.",
            "owner": manager.pk,
        },
        content_type="application/json",
    )
    assert decision.status_code == 400
    assert "decision_body" in decision.json()["error"]["detail"]

    revision = client.post(
        "/api/v1/governance/guiding-documents/revisions/",
        {
            "document": str(document.pk),
            "title": "Invalid policy",
            "summary": "Summary",
            "issuer": "iGovManager",
            "semver": "0.1.0-alpha.1",
            "reference": "POL-INACTIVE-BODY-1",
            "approval_body": str(body.pk),
            "catalog_release": str(release.pk),
            "controls": [str(control.pk)],
            "source_kind": "LINK",
            "url": "https://example.gov/politica-invalida",
        },
        content_type="application/json",
    )
    assert revision.status_code == 400
    assert "approval_body" in revision.json()["error"]["detail"]


@pytest.mark.django_db
def test_governance_body_scope_change_validates_existing_members_and_decisions(
    client,
    unit,
    other_unit,
    user_factory,
):
    global_manager = user_factory(role=Role.GOVERNANCE_MANAGER)
    local_member = user_factory(role=Role.VIEWER, unit=unit)
    body = GovernanceBody.objects.create(
        code="CGOV-MEMBERS",
        name="Committee with members",
        unit=unit,
        mandate="Local governance.",
        chair=global_manager,
    )
    body.members.add(local_member)
    client.force_login(global_manager)

    member_move = client.patch(
        f"/api/v1/governance/organization/bodies/{body.pk}/",
        {"unit": str(other_unit.pk)},
        content_type="application/json",
    )

    assert member_move.status_code == 400
    body.refresh_from_db()
    assert body.unit_id == unit.pk

    decision_body = GovernanceBody.objects.create(
        code="CGOV-DECISIONS",
        name="Committee with decisions",
        unit=unit,
        mandate="Local governance.",
        chair=global_manager,
    )
    GovernanceDecision.objects.create(
        reference="DEC-SCOPE",
        title="Local decision",
        unit=unit,
        decision_body=decision_body,
        decided_on=timezone.localdate(),
        decision="Stay in scope.",
        rationale="Referential integrity.",
        owner=global_manager,
    )

    decision_move = client.patch(
        f"/api/v1/governance/organization/bodies/{decision_body.pk}/",
        {"unit": str(other_unit.pk)},
        content_type="application/json",
    )

    assert decision_move.status_code == 400
    decision_body.refresh_from_db()
    assert decision_body.unit_id == unit.pk

    protected_delete = client.delete(f"/api/v1/governance/organization/bodies/{decision_body.pk}/")
    assert protected_delete.status_code == 400
    assert GovernanceBody.objects.filter(pk=decision_body.pk).exists()


@pytest.mark.django_db
def test_governance_body_scope_change_validates_normative_revisions(
    client,
    unit,
    other_unit,
    user_factory,
):
    author = user_factory(role=Role.GOVERNANCE_MANAGER)
    approver = user_factory(role=Role.GOVERNANCE_MANAGER)
    release, control = _catalog(author, "12")
    body = GovernanceBody.objects.create(
        code="CGOV-NORMATIVES",
        name="Regulations committee",
        unit=unit,
        mandate="Approve local regulations.",
        chair=author,
    )
    document = GuidingDocument.objects.create(
        code="POL-BODY-SCOPE",
        kind="POLICY",
        unit=unit,
        owner=author,
        visibility=GuidingDocumentVisibility.INTERNAL,
    )
    revision = _draft_revision(document, release, control, author)
    revision.approval_body = body
    revision.save()
    submit_revision(revision, author, approver)
    approve_revision(revision, approver)
    client.force_login(author)

    response = client.patch(
        f"/api/v1/governance/organization/bodies/{body.pk}/",
        {"unit": str(other_unit.pk)},
        content_type="application/json",
    )

    assert response.status_code == 400
    body.refresh_from_db()
    assert body.unit_id == unit.pk
