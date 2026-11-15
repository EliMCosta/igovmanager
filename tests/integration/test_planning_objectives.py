from __future__ import annotations

from datetime import timedelta
from urllib.parse import urlsplit

import pytest
from django.contrib import admin as django_admin
from django.core.exceptions import ValidationError
from django.db import IntegrityError
from django.urls import resolve, reverse
from django.utils import timezone

from core.models import Notification, Role, RoleAssignment
from governance.admin import ICTStrategicObjectiveAdmin
from governance.models import (
    GuidingDocument,
    GuidingDocumentKind,
    GuidingDocumentRevision,
    GuidingDocumentSourceKind,
    GuidingDocumentVisibility,
    ICTObjectiveAlignment,
    ICTPlanKind,
    ICTPlanRevision,
    ICTPlanRevisionState,
    ICTStrategicObjective,
    ICTStrategicObjectiveVersion,
    InstitutionalObjective,
    InstitutionalObjectiveVersion,
    ITProcess,
    PlanningGuidingDocument,
    PlanningMode,
    PlanningNeed,
    PlanningNeedAlignment,
    PlanningNeedCategory,
    PlanningVisibility,
    ReferenceValue,
    ReferenceValueKind,
)
from governance.services.guiding_documents import approve_revision as approve_guiding_document_revision
from governance.services.guiding_documents import clone_institutional_content, save_revision_source
from governance.services.guiding_documents import revoke_revision as revoke_guiding_document_revision
from governance.services.guiding_documents import submit_revision as submit_guiding_document_revision
from governance.services.objectives import objective_catalog, resolve_objective_definition
from governance.services.planning import clone_annual_cycle, submit_plan_revision
from tests.support.client import without_analysis_html
from tests.support.planning import _approve_plan as _approve_plan
from tests.support.planning import _approved_foundation as _approved_foundation
from tests.support.planning import _cycle as _cycle
from tests.support.planning import _decision as _decision
from tests.support.planning import _future_year as _future_year
from tests.support.planning import _revision as _revision
from tests.support.planning import _strategic_content as _strategic_content
from tests.support.planning import _tactical_content as _tactical_content


@pytest.mark.django_db
def test_multiple_oei_alignments_reject_external_links_and_populate_snapshot(
    unit,
    user_factory,
):
    manager = user_factory(superuser=True, username="alignment.manager")
    approver = user_factory(superuser=True, username="alignment.approver")
    cycle = _cycle(
        mode=PlanningMode.CONSOLIDATED,
        manager=manager,
        approver=approver,
        suffix="MULTI-ALIGNMENT",
    )
    foundation, need = _approved_foundation(
        cycle,
        manager,
        approver,
        unit,
        institutional_objective_count=2,
    )
    source_objectives = list(
        InstitutionalObjectiveVersion.objects.filter(
            document_revision__planning_sources__foundation=foundation
        ).order_by("sort_order", "objective__code")
    )
    assert len(source_objectives) == 2
    assert need.institutional_alignments.count() == 2

    revision = _revision(cycle.plans.get(), foundation, manager)
    objective, indicator = _strategic_content(revision, manager)
    ICTObjectiveAlignment.objects.create(
        ict_objective_version=objective,
        institutional_objective_version=source_objectives[1],
        contribution="The IT strategic objective also turns institutional quality into a measurable result.",
        visibility=PlanningVisibility.PUBLIC,
        sort_order=20,
    )

    today = timezone.localdate()
    external_document = GuidingDocument.objects.create(
        code="PEI-EXTERNO-MULTI",
        kind=GuidingDocumentKind.INSTITUTIONAL_PLAN,
        owner=manager,
        visibility=GuidingDocumentVisibility.PUBLISHABLE,
    )
    external_revision = GuidingDocumentRevision.objects.create(
        document=external_document,
        revision=1,
        title="Institutional plan outside the cycle",
        summary="Institutional source not selected.",
        issuer="Senior management",
        reference="PEI-EXTERNO-MULTI-R1",
        jurisdiction="Institutional",
        approval_body=cycle.preparation_body,
        published_on=today,
        effective_from=today,
        effective_to=_future_year(today, 4),
        next_review=_future_year(today, 1),
        source_kind=GuidingDocumentSourceKind.LINK,
        url="https://planejamento.example.invalid/pei-externo-multi",
        created_by=manager,
    )
    save_revision_source(external_revision, url=external_revision.url)
    external_identity = InstitutionalObjective.objects.create(
        document=external_document,
        code="OEI-EXTERNO-MULTI",
    )
    external_objective = InstitutionalObjectiveVersion.objects.create(
        objective=external_identity,
        document_revision=external_revision,
        title="External institutional result",
        description="Objective that does not ground this cycle.",
        expected_outcome="External result demonstrated.",
    )
    submit_guiding_document_revision(external_revision, manager, approver)
    approve_guiding_document_revision(external_revision, approver)

    with pytest.raises(ValidationError, match="document selected for the cycle|consolidated inventory"):
        ICTObjectiveAlignment.objects.create(
            ict_objective_version=objective,
            institutional_objective_version=external_objective,
            contribution="Improper external contribution.",
        )

    unsubmitted_need = PlanningNeed.objects.create(
        campaign=need.campaign,
        code="NEC-EXTERNAL",
        unit=unit,
        requester=manager,
        category=PlanningNeedCategory.SERVICE,
        title="Need with an external link attempt",
        description="Need kept as a draft.",
        justification="Validate the strategic context boundary.",
        expected_outcome="External link rejected.",
    )
    with pytest.raises(ValidationError, match="document selected for the cycle|consolidated inventory"):
        PlanningNeedAlignment.objects.create(
            need=unsubmitted_need,
            institutional_objective_version=external_objective,
            rationale="Improper external justification.",
        )

    _tactical_content(revision, objective, need, manager)
    submit_plan_revision(revision, manager, approver)
    _approve_plan(revision, approver, **_decision("ATA-MULTI-ALINHAMENTO"))
    revision.refresh_from_db()

    internal = revision.snapshot["internal"]
    public = revision.snapshot["public"]
    assert len(internal["alignment_matrix"]) == 2
    assert len(public["alignment_matrix"]) == 2
    assert {item["institutional_objective"] for item in internal["alignment_matrix"]} == {
        item.code for item in source_objectives
    }
    source_payload = internal["foundation"]["preparation"]["guiding_documents"]
    assert source_payload[0]["revision_id"] == str(source_objectives[0].document_revision_id)
    assert len(source_payload[0]["institutional_objectives"]) == 2


@pytest.mark.django_db
def test_new_institutional_revision_requires_realigning_future_plan_revisions(
    unit,
    user_factory,
):
    manager = user_factory(superuser=True, username="realignment.manager")
    approver = user_factory(superuser=True, username="realignment.approver")
    cycle = _cycle(
        mode=PlanningMode.CONSOLIDATED,
        manager=manager,
        approver=approver,
        suffix="REALIGNMENT",
    )
    foundation, need = _approved_foundation(cycle, manager, approver, unit)
    plan = cycle.plans.get()
    approved_plan_revision = _revision(plan, foundation, manager)
    objective, indicator = _strategic_content(approved_plan_revision, manager)
    _tactical_content(
        approved_plan_revision,
        objective,
        need,
        manager,
    )
    submit_plan_revision(approved_plan_revision, manager, approver)
    _approve_plan(
        approved_plan_revision,
        approver,
        **_decision("ATA-PLANO-ANTES-PEI-2"),
    )

    source = PlanningGuidingDocument.objects.get(foundation=foundation)
    previous_institutional_revision = source.document_revision
    previous_objective = previous_institutional_revision.institutional_objective_versions.get()
    current_document = previous_institutional_revision.document
    current_revision = GuidingDocumentRevision.objects.create(
        document=current_document,
        revision=2,
        title=f"{previous_institutional_revision.title} — revision 2",
        summary="Revision of the institutional strategy.",
        issuer=previous_institutional_revision.issuer,
        reference=f"{previous_institutional_revision.reference}-R2",
        jurisdiction=previous_institutional_revision.jurisdiction,
        approval_body=previous_institutional_revision.approval_body,
        published_on=timezone.localdate(),
        effective_from=timezone.localdate(),
        effective_to=_future_year(timezone.localdate(), 4),
        next_review=_future_year(timezone.localdate(), 1),
        source_kind=GuidingDocumentSourceKind.LINK,
        url="https://planejamento.example.invalid/pei-revisao-2",
        created_by=manager,
    )
    save_revision_source(current_revision, url=current_revision.url)
    clone_institutional_content(
        previous_institutional_revision,
        current_revision,
    )
    current_objective = current_revision.institutional_objective_versions.get()
    current_objective.title = "Expand institutional continuity and quality"
    current_objective.save()
    submit_guiding_document_revision(current_revision, manager, approver)
    approve_guiding_document_revision(current_revision, approver)

    previous_institutional_revision.refresh_from_db()
    current_document.refresh_from_db()
    approved_plan_revision.refresh_from_db()
    plan.refresh_from_db()
    assert previous_institutional_revision.state == "SUPERSEDED"
    assert current_document.current_revision == current_revision
    assert current_objective.objective_id == previous_objective.objective_id
    assert approved_plan_revision.state == ICTPlanRevisionState.APPROVED
    assert plan.current_revision == approved_plan_revision
    assert approved_plan_revision.requires_strategic_realignment
    realignment = Notification.objects.get(
        recipient=manager,
        dedup_key=f"planning-realignment:{cycle.pk}:{current_revision.pk}",
    )
    assert resolve(urlsplit(realignment.link).path).url_name == "planning-cycle-detail"

    stale_revision = _revision(
        plan,
        foundation,
        manager,
        predecessor=approved_plan_revision,
    )
    with pytest.raises(ValidationError, match="Strategic realignment pending"):
        submit_plan_revision(stale_revision, manager, approver)
    stale_revision.delete()

    cloned_foundation, cloned_revisions = clone_annual_cycle(cycle, manager, coordinated=True)
    cloned_source = PlanningGuidingDocument.objects.get(foundation=cloned_foundation)
    cloned_objective = ICTStrategicObjectiveVersion.objects.get(plan_revision=cloned_revisions[0])
    assert cloned_source.document_revision == current_revision
    assert cloned_objective.institutional_alignments.get().institutional_objective_version == (
        current_objective
    )

    revoke_guiding_document_revision(
        current_revision,
        manager,
        reason="Revocation to validate the realignment with the revocation notice.",
    )
    revoked_realignment = Notification.objects.get(
        recipient=manager,
        dedup_key=f"planning-realignment:{cycle.pk}:{current_revision.pk}:revoked",
    )
    assert resolve(urlsplit(revoked_realignment.link).path).url_name == "planning-cycle-detail"
    assert "revoked" in revoked_realignment.message.lower()
    realignment.refresh_from_db()
    assert "approved" in realignment.message.lower()


@pytest.mark.django_db
def test_objective_catalog_resolves_current_history_upcoming_and_hides_drafts(client, unit, user_factory):
    manager = user_factory(superuser=True, username="catalog.manager")
    approver = user_factory(superuser=True, username="catalog.approver")
    cycle = _cycle(
        mode=PlanningMode.CONSOLIDATED,
        manager=manager,
        approver=approver,
        suffix="CATALOG",
    )
    foundation, _need = _approved_foundation(cycle, manager, approver, unit)
    plan = cycle.plans.get(kind=ICTPlanKind.CONSOLIDATED)
    start = timezone.localdate()
    identity = ICTStrategicObjective.objects.create(code="CAT-001")

    revisions = []
    versions = []
    for number, offset in enumerate((0, 31, 61), start=1):
        predecessor = revisions[-1] if revisions else None
        revision = _revision(
            plan,
            foundation,
            manager,
            predecessor=predecessor,
        )
        version = ICTStrategicObjectiveVersion.objects.create(
            objective=identity,
            plan_revision=revision,
            title=f"Definition {number}",
            description=f"Description {number}",
            target_description=f"Result {number}",
            start_date=start + timedelta(days=offset),
            target_date=start + timedelta(days=offset + 29),
            owner=manager,
            visibility=PlanningVisibility.PUBLIC,
        )
        ICTPlanRevision.objects.filter(pk=revision.pk).update(
            state=(ICTPlanRevisionState.APPROVED if number == 3 else ICTPlanRevisionState.SUPERSEDED),
            approved_at=timezone.now(),
        )
        revision.refresh_from_db()
        revisions.append(revision)
        versions.append(version)

    resolved = resolve_objective_definition(
        identity,
        today=start + timedelta(days=45),
    )
    assert resolved.resolved_definition == versions[1]
    assert resolved.next_definition == versions[2]
    assert resolved.definition_state == "CURRENT"
    assert resolved.definition_history == [versions[1], versions[0]]

    upcoming_identity = ICTStrategicObjective.objects.create(code="CAT-FUTURE")
    future = ICTStrategicObjectiveVersion.objects.create(
        objective=upcoming_identity,
        plan_revision=ICTPlanRevision.objects.create(
            plan=plan,
            foundation=foundation,
            revision=4,
            predecessor=revisions[-1],
            start_date=start,
            end_date=_future_year(start, 3),
            next_review=start + timedelta(days=300),
            presentation="Future definition.",
            introduction="Future definition.",
            created_by=manager,
        ),
        title="Future definition",
        description="Not yet in force.",
        target_description="Future result.",
        start_date=start + timedelta(days=100),
        target_date=start + timedelta(days=150),
        owner=manager,
    )
    process = ITProcess.objects.create(
        code="PRC-CATALOG-FUTURE",
        name="Process linked to a future objective",
        description="Process used in catalog resolution.",
        purpose="Validate objectives not yet in force.",
        category=ReferenceValue.objects.get(
            kind=ReferenceValueKind.PROCESS_CATEGORY,
            code="OPERATION",
        ),
        unit=unit,
        owner=manager,
        inputs="Inputs.",
        outputs="Outputs.",
        next_review=start + timedelta(days=180),
    )
    future.processes.add(process)
    ICTPlanRevision.objects.filter(pk=revisions[-1].pk).update(state=ICTPlanRevisionState.SUPERSEDED)
    ICTPlanRevision.objects.filter(pk=future.plan_revision_id).update(
        state=ICTPlanRevisionState.APPROVED,
        approved_at=timezone.now(),
    )
    future.plan_revision.refresh_from_db()
    future_only = resolve_objective_definition(
        upcoming_identity,
        today=start + timedelta(days=45),
    )
    assert future_only.resolved_definition is None
    assert future_only.next_definition == future
    assert future_only.definition_state == "UPCOMING"
    manager.set_unusable_password()
    manager.save(update_fields=["password"])
    RoleAssignment.objects.create(user=manager, role=Role.SERVICE_ARCHITECT, unit=None)
    client.force_login(manager)
    process_response = client.get(reverse("management:process-detail", args=[process.pk]))
    assert process_response.status_code == 200
    assert upcoming_identity.code in without_analysis_html(process_response.content.decode())

    draft_cycle = _cycle(
        mode=PlanningMode.CONSOLIDATED,
        manager=manager,
        approver=approver,
        suffix="CATALOG-DRAFT",
    )
    draft_foundation, _ = _approved_foundation(
        draft_cycle,
        manager,
        approver,
        unit,
    )
    draft_revision = _revision(
        draft_cycle.plans.get(kind=ICTPlanKind.CONSOLIDATED),
        draft_foundation,
        manager,
    )
    draft_identity = ICTStrategicObjective.objects.create(code="CAT-DRAFT")
    ICTStrategicObjectiveVersion.objects.create(
        objective=draft_identity,
        plan_revision=draft_revision,
        title="Invisible draft",
        description="Draft.",
        target_description="Draft.",
        start_date=draft_revision.start_date,
        target_date=draft_revision.end_date,
        owner=manager,
    )
    visible_ids = {item.pk for item in objective_catalog(manager)}
    assert identity.pk in visible_ids
    assert upcoming_identity.pk in visible_ids
    assert draft_identity.pk not in visible_ids


@pytest.mark.django_db
def test_objective_version_api_creates_identity_atomically_and_removes_draft(client, unit, user_factory):
    manager = user_factory(superuser=True, username="objective.api.manager")
    approver = user_factory(superuser=True, username="objective.api.approver")
    cycle = _cycle(
        mode=PlanningMode.CONSOLIDATED,
        manager=manager,
        approver=approver,
        suffix="OBJECTIVE-API",
    )
    foundation, _ = _approved_foundation(cycle, manager, approver, unit)
    manager.set_unusable_password()
    manager.save(update_fields=["password"])
    client.force_login(manager)
    versions_url = "/api/v1/management/strategy/ict-objective-versions/"
    # Existing identities must be in the catalog with a previously approved
    # definition before they can be reused in a new plan revision.
    plan = cycle.plans.get(kind=ICTPlanKind.CONSOLIDATED)
    approved_revision = _revision(plan, foundation, manager)
    existing_identity = ICTStrategicObjective.objects.create(
        code="API-EXISTING",
        unit=unit,
    )
    ICTStrategicObjectiveVersion.objects.create(
        objective=existing_identity,
        plan_revision=approved_revision,
        title="Reusable objective",
        description="Definition approved in the previous revision.",
        target_description="Approved result.",
        start_date=approved_revision.start_date,
        target_date=approved_revision.end_date,
        owner=manager,
    )
    ICTPlanRevision.objects.filter(pk=approved_revision.pk).update(
        state=ICTPlanRevisionState.APPROVED,
        approved_by=manager,
        approved_at=timezone.now(),
    )
    revision = _revision(plan, foundation, manager, predecessor=approved_revision)
    assert existing_identity.pk in {item.pk for item in objective_catalog(manager)}
    incorporated_response = client.post(
        versions_url,
        {
            "objective": str(existing_identity.pk),
            "plan_revision": str(revision.pk),
            "title": "Reused objective",
            "description": "Formal definition reused.",
            "target_description": "Formal result.",
            "start_date": revision.start_date.isoformat(),
            "target_date": revision.end_date.isoformat(),
            "owner": manager.pk,
            "visibility": PlanningVisibility.INTERNAL,
        },
    )
    assert incorporated_response.status_code == 201, incorporated_response.json()
    incorporated = ICTStrategicObjectiveVersion.objects.get(pk=incorporated_response.json()["id"])
    assert incorporated.objective == existing_identity

    response = client.post(
        versions_url,
        {
            "new_code": "API-OBJ-01",
            "new_unit": str(unit.pk),
            "plan_revision": str(revision.pk),
            "title": "Objective created through the API",
            "description": "Versioned definition.",
            "target_description": "Expected result.",
            "start_date": revision.start_date.isoformat(),
            "target_date": revision.end_date.isoformat(),
            "owner": manager.pk,
            "visibility": PlanningVisibility.INTERNAL,
        },
    )
    assert response.status_code == 201, response.json()
    version = ICTStrategicObjectiveVersion.objects.get(pk=response.json()["id"])
    assert version.objective.code == "API-OBJ-01"
    assert version.objective.unit == unit
    assert version.objective not in objective_catalog(manager)
    version.objective.code = "API-CHANGED"
    with pytest.raises(ValidationError, match="immutable"):
        version.objective.save()

    immutable = client.patch(
        f"{versions_url}{version.pk}/",
        {"new_code": "API-CHANGED"},
        content_type="application/json",
    )
    assert immutable.status_code == 400
    assert (
        client.post(
            "/api/v1/management/strategy/ict-objectives/",
            {},
        ).status_code
        == 405
    )
    assert client.get("/api/v1/governance/objectives/").status_code == 404
    assert client.get("/manage/governance/objectives/").status_code == 404

    deleted = client.delete(f"{versions_url}{version.pk}/")
    assert deleted.status_code == 204
    assert not ICTStrategicObjective.objects.filter(pk=version.objective_id).exists()
    assert client.delete(f"{versions_url}{incorporated.pk}/").status_code == 204
    assert ICTStrategicObjective.objects.filter(pk=existing_identity.pk).exists()


@pytest.mark.django_db
def test_overlapping_objective_versions_are_rechecked_at_submission_and_approval(unit, user_factory):
    manager = user_factory(superuser=True, username="overlap.manager")
    approver = user_factory(superuser=True, username="overlap.approver")

    def complete_revision(suffix):
        cycle = _cycle(
            mode=PlanningMode.CONSOLIDATED,
            manager=manager,
            approver=approver,
            suffix=suffix,
        )
        foundation, need = _approved_foundation(cycle, manager, approver, unit)
        revision = _revision(
            cycle.plans.get(kind=ICTPlanKind.CONSOLIDATED),
            foundation,
            manager,
        )
        objective, indicator = _strategic_content(revision, manager)
        _tactical_content(revision, objective, need, manager)
        return revision

    first = complete_revision("OVERLAP-1")
    second = complete_revision("OVERLAP-2")
    submit_plan_revision(first, manager, approver)
    submit_plan_revision(second, manager, approver)
    _approve_plan(first, approver, **_decision("ATA-OVERLAP-1"))

    with pytest.raises(ValidationError, match="overlapping definition"):
        _approve_plan(second, approver, **_decision("ATA-OVERLAP-2"))
    second.refresh_from_db()
    assert second.state == ICTPlanRevisionState.APPRAISAL
    assert not second.decisions.exists()

    third = complete_revision("OVERLAP-3")
    with pytest.raises(ValidationError, match="overlapping definition"):
        submit_plan_revision(third, manager, approver)
    third.refresh_from_db()
    assert third.state == ICTPlanRevisionState.DRAFT


@pytest.mark.django_db
def test_objective_definition_requires_plan_revision(client, unit, user_factory):
    manager = user_factory(superuser=True, username="objective.no.plan.manager")
    approver = user_factory(superuser=True, username="objective.no.plan.approver")
    cycle = _cycle(
        mode=PlanningMode.CONSOLIDATED,
        manager=manager,
        approver=approver,
        unit=unit,
        suffix="NO-PLAN",
    )
    foundation, _ = _approved_foundation(cycle, manager, approver, unit)
    revision = _revision(cycle.plans.get(kind=ICTPlanKind.CONSOLIDATED), foundation, manager)
    identity = ICTStrategicObjective.objects.create(code="NO-PLAN", unit=unit)

    definition = ICTStrategicObjectiveVersion(
        objective=identity,
        title="Apocryphal objective",
        description="Definition without a plan revision.",
        target_description="Result without a plan.",
        start_date=revision.start_date,
        target_date=revision.end_date,
        owner=manager,
    )
    with pytest.raises(ValidationError, match="plan review"):
        definition.save()
    with pytest.raises(IntegrityError):
        ICTStrategicObjectiveVersion.objects.bulk_create([definition])


@pytest.mark.django_db
def test_admin_cannot_create_bare_objective_identities(rf, user_factory):
    request = rf.get("/admin/governance/ictstrategicobjective/add/")
    request.user = user_factory(superuser=True, username="objective.admin.check")
    admin_instance = ICTStrategicObjectiveAdmin(ICTStrategicObjective, django_admin.site)
    assert admin_instance.has_add_permission(request) is False


@pytest.mark.django_db
def test_objective_detail_renders_key_results_alignments_tactical_objectives_and_next_action(
    client, unit, user_factory
):
    from django.utils import timezone

    from core.mfa import MFA_VERIFIED_USER_SESSION_KEY
    from core.models import TotpCredential
    from governance.models import PlanningTacticalObjective

    manager = user_factory(superuser=True, username="objective.detail.manager")
    approver = user_factory(superuser=True, username="objective.detail.approver")
    cycle = _cycle(
        mode=PlanningMode.CONSOLIDATED,
        manager=manager,
        approver=approver,
        suffix="OBJ-DETAIL",
    )
    foundation, need = _approved_foundation(cycle, manager, approver, unit)
    revision = _revision(cycle.plans.get(), foundation, manager)
    objective, _ = _strategic_content(revision, manager)
    _tactical_content(revision, objective, need, manager)
    tactical = PlanningTacticalObjective.objects.get(plan_revision=revision, strategic_objective=objective)
    submit_plan_revision(revision, manager, approver)
    _approve_plan(revision, approver, **_decision("ATA-OBJ"))

    TotpCredential.objects.create(user=manager, secret="JBSWY3DPEHPK3PXP", confirmed_at=timezone.now())
    client.force_login(manager)
    session = client.session
    session[MFA_VERIFIED_USER_SESSION_KEY] = str(manager.pk)
    session.save()

    response = client.get(reverse("management:objective-detail", args=[objective.objective_id]))
    assert response.status_code == 200
    assert response.context["next_action"] is not None
    assert len(response.context["key_results"]) == 1
    assert len(response.context["alignments"]) == 1
    assert [item.pk for item in response.context["tactical_objectives"]] == [tactical.pk]

    html = response.content.decode()
    assert "Objective stages" in html
    assert "Key results (committed targets)" in html
    assert "Organizational alignment" in html
    assert "Tactical breakdown" in html
    assert tactical.code in html
