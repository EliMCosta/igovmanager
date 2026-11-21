"""Structured institutional plan (identity, themes, annual indicator targets) and the fifth indicator scope."""

from __future__ import annotations

from decimal import Decimal

import pytest
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.urls import reverse
from django.utils import timezone

from core.models import Role
from governance.models import (
    GuidingDocument,
    GuidingDocumentKind,
    GuidingDocumentRevision,
    GuidingDocumentSourceKind,
    GuidingDocumentVisibility,
    IndicatorDirection,
    IndicatorManagementLevel,
    IndicatorMeasurement,
    IndicatorNature,
    IndicatorPeriodicity,
    InstitutionalIndicatorTarget,
    InstitutionalObjective,
    InstitutionalObjectiveVersion,
    InstitutionalTheme,
    MeasurementState,
    PerformanceIndicator,
    PlanningVisibility,
)
from governance.services.guiding_documents import (
    approve_revision,
    clone_institutional_content,
    return_revision,
    revision_content_hash,
    submit_revision,
)
from governance.services.publication import prepare_draft
from tests.support.institutional_targets import TARGET_VALUE
from tests.support.institutional_targets import future_year as _future_year
from tests.support.institutional_targets import institutional_indicator as _institutional_indicator
from tests.support.institutional_targets import oei as _fixture_oei
from tests.support.institutional_targets import pei as _fixture_pei
from tests.support.institutional_targets import unit_measure as _unit_measure
from tests.support.planning_helpers import plan_execution as plan_execution
from work.forms import ProjectForm
from work.models import Project, ProjectStatus

User = get_user_model()
pei, oei = _fixture_pei, _fixture_oei


@pytest.mark.django_db
@pytest.mark.parametrize("changed", [False, True])
def test_legacy_submitted_reference_value_keeps_its_hash_contract(pei, oei, user_factory, changed):
    _, revision, manager = pei
    identity, version = oei
    target = InstitutionalIndicatorTarget.objects.create(
        institutional_objective_version=version,
        indicator=_institutional_indicator(identity, manager),
        fiscal_year=timezone.localdate().year,
        target_value=TARGET_VALUE,
    )
    # Before this upgrade the reference value was omitted, just as a null value is today.
    legacy_hash = revision_content_hash(revision)
    target.baseline_value = 20
    target.save()
    assert revision_content_hash(revision, version=1) == legacy_hash
    reviewer = user_factory(role=Role.GOVERNANCE_MANAGER)
    submit_revision(revision, manager, reviewer)
    GuidingDocumentRevision.objects.filter(pk=revision.pk).update(
        content_hash=legacy_hash,
        content_hash_version=1,
    )
    if changed:
        GuidingDocumentRevision.objects.filter(pk=revision.pk).update(title="Changed after submission")
        with pytest.raises(ValidationError, match="registered hash"):
            approve_revision(revision, reviewer)
    else:
        assert approve_revision(revision, reviewer).state == "APPROVED"


@pytest.mark.django_db
@pytest.mark.parametrize("baseline", [None, Decimal("20")])
def test_new_submissions_hash_the_reference_value_and_freeze_the_hash_version(
    pei, oei, user_factory, baseline
):
    _, revision, manager = pei
    identity, version = oei
    target = InstitutionalIndicatorTarget.objects.create(
        institutional_objective_version=version,
        indicator=_institutional_indicator(identity, manager),
        fiscal_year=timezone.localdate().year,
        target_value=TARGET_VALUE,
        baseline_value=baseline,
    )
    reviewer = user_factory(role=Role.GOVERNANCE_MANAGER)
    revision = submit_revision(revision, manager, reviewer)
    assert revision.content_hash_version == 2
    revision.content_hash_version = 1
    with pytest.raises(ValidationError):
        revision.save()
    # Even a write bypassing the frozen-content model guards cannot silently alter an approved target.
    InstitutionalIndicatorTarget.objects.filter(pk=target.pk).update(baseline_value=70)
    with pytest.raises(ValidationError, match="registered hash"):
        approve_revision(revision, reviewer)


@pytest.mark.django_db
def test_institutional_indicator_scope_rules(oei, user_factory, unit):
    identity, _ = oei
    manager = user_factory(role=Role.GOVERNANCE_MANAGER, username="indicator.owner")
    base = dict(
        name="Percentage of agreed deliveries completed",
        description="Completed deliveries over agreed deliveries.",
        owner=manager,
        unit_of_measure=_unit_measure(),
        management_level=IndicatorManagementLevel.STRATEGIC,
        nature=IndicatorNature.OUTCOME,
        direction=IndicatorDirection.AT_LEAST,
        target_value=TARGET_VALUE,
        periodicity=IndicatorPeriodicity.ANNUAL,
        calculation_method="Completed deliveries / agreed deliveries x 100.",
    )
    scoped = PerformanceIndicator(code="IE01", institutional_objective=identity, **base)
    scoped.full_clean()
    scoped.save()
    assert scoped.unit_id is None
    assert scoped.definition_snapshot()["scope"]["type"] == "INSTITUTIONAL_OBJECTIVE"

    with_unit = PerformanceIndicator(code="IE02", institutional_objective=identity, unit=unit, **base)
    with pytest.raises(ValidationError, match="do not belong to a unit"):
        with_unit.full_clean()

    tactical = PerformanceIndicator(
        code="IE03",
        institutional_objective=identity,
        management_level=IndicatorManagementLevel.TACTICAL,
        **{key: value for key, value in base.items() if key != "management_level"},
    )
    with pytest.raises(ValidationError, match="strategic management level"):
        tactical.full_clean()

    from governance.models import Service, ServiceType

    service = Service.objects.create(
        name="Test service",
        service_type=ServiceType.TECHNICAL,
        description="Service",
        unit=unit,
    )
    dual = PerformanceIndicator(
        code="IE04",
        institutional_objective=identity,
        service=service,
        unit=unit,
        **base,
    )
    with pytest.raises(
        ValidationError,
        match="exactly one service, product, application, CI, process, contract, objective or organizational goal",
    ):
        dual.full_clean()


@pytest.mark.django_db
def test_definition_digest_ignores_none_institutional_scope(oei, user_factory):
    identity, _ = oei
    manager = user_factory(role=Role.GOVERNANCE_MANAGER, username="digest.owner")
    indicator = _institutional_indicator(identity, manager)
    legacy_values = {
        field: getattr(indicator, field)
        for field in PerformanceIndicator.DEFINITION_FIELDS
        if field != "institutional_objective_id"
    }
    with_none = dict(legacy_values)
    with_none["institutional_objective_id"] = None
    assert indicator._definition_digest(legacy_values) == indicator._definition_digest(with_none)


@pytest.mark.django_db
def test_institutional_scope_immutable_after_approved_measurement(oei, user_factory):
    identity, _ = oei
    manager = user_factory(role=Role.GOVERNANCE_MANAGER, username="meas.owner")
    indicator = _institutional_indicator(identity, manager)
    plan_execution(indicator=indicator)
    IndicatorMeasurement.objects.create(
        indicator=indicator,
        period_start=timezone.localdate().replace(month=1, day=1),
        period_end=timezone.localdate().replace(month=12, day=31),
        actual_value=TARGET_VALUE,
        measured_by=manager,
        approved_by=manager,
        state=MeasurementState.APPROVED,
    )
    indicator.refresh_from_db()
    indicator.institutional_objective = InstitutionalObjective.objects.create(
        document=identity.document, code="OEI-02"
    )
    with pytest.raises(ValidationError, match="immutable"):
        indicator.save()


@pytest.mark.django_db
def test_theme_target_validation_and_state_gating(oei, user_factory):
    identity, version = oei
    revision = version.document_revision
    manager = revision.created_by

    theme = InstitutionalTheme.objects.create(
        document_revision=revision,
        code="SOC",
        title="Society",
        description="Perspective of results for society.",
    )
    version.theme = theme
    version.save()
    version.refresh_from_db()
    assert version.theme_id == theme.pk

    other_document = GuidingDocument.objects.create(
        code="PEI-OUTRO",
        kind=GuidingDocumentKind.INSTITUTIONAL_PLAN,
        owner=manager,
        visibility=GuidingDocumentVisibility.PUBLISHABLE,
    )
    other_revision = GuidingDocumentRevision.objects.create(
        document=other_document,
        revision=1,
        title="Plan of another organization",
        summary="Another plan.",
        issuer=revision.issuer,
        reference="PEI-OUTRO-R1",
        approval_body=revision.approval_body,
        effective_from=revision.effective_from,
        effective_to=revision.effective_to,
        source_kind=GuidingDocumentSourceKind.LINK,
        url="https://planning.example.invalid/pei-other",
        created_by=manager,
    )
    other_theme = InstitutionalTheme.objects.create(
        document_revision=other_revision,
        code="PROC",
        title="Internal processes",
        description="Another revision.",
    )
    version.theme = other_theme
    with pytest.raises(ValidationError, match="The theme should be the same"):
        version.save()
    version.theme = theme
    version.save()

    indicator = _institutional_indicator(identity, manager)
    target = InstitutionalIndicatorTarget(
        institutional_objective_version=version,
        indicator=indicator,
        fiscal_year=timezone.localdate().year,
        target_value=TARGET_VALUE,
    )
    target.full_clean()
    target.save()

    wrong_indicator = _institutional_indicator(
        InstitutionalObjective.objects.create(document=identity.document, code="OEI-99"),
        manager,
        code="IE99",
    )
    with pytest.raises(ValidationError, match="linked to this organizational objective"):
        InstitutionalIndicatorTarget(
            institutional_objective_version=version,
            indicator=wrong_indicator,
            fiscal_year=timezone.localdate().year,
            target_value=TARGET_VALUE,
        ).full_clean()

    with pytest.raises(ValidationError, match="cannot exceed the end of the plan"):
        InstitutionalIndicatorTarget(
            institutional_objective_version=version,
            indicator=indicator,
            fiscal_year=revision.effective_to.year + 1,
            target_value=TARGET_VALUE,
        ).full_clean()

    reviewer = user_factory(role=Role.GOVERNANCE_MANAGER, username="theme.reviewer")
    submit_revision(revision, manager, reviewer)
    theme.title = "Society and citizens"
    with pytest.raises(ValidationError, match="editable review"):
        theme.save()
    with pytest.raises(ValidationError, match="editable review"):
        InstitutionalIndicatorTarget.objects.create(
            institutional_objective_version=version,
            indicator=indicator,
            fiscal_year=timezone.localdate().year + 1,
            target_value=TARGET_VALUE,
        )


@pytest.mark.django_db
def test_clone_preserves_themes_targets_and_projects(pei, oei, user_factory):
    document, revision, manager = pei
    identity, version = oei
    theme = InstitutionalTheme.objects.create(
        document_revision=revision,
        code="SOC",
        title="Society",
        description="Perspective of results for society.",
        visibility=PlanningVisibility.PUBLIC,
    )
    version.theme = theme
    version.save()
    indicator = _institutional_indicator(identity, manager)
    InstitutionalIndicatorTarget.objects.create(
        institutional_objective_version=version,
        indicator=indicator,
        fiscal_year=timezone.localdate().year,
        target_value=TARGET_VALUE,
    )
    Project.objects.create(
        code="PRJ-01",
        title="ERP modernization",
        description="Strategic project.",
        manager=manager,
        planned_start=timezone.localdate(),
        planned_end=_future_year(timezone.localdate(), 1),
        institutional_objective=identity,
        created_by=manager,
    )

    reviewer = user_factory(role=Role.GOVERNANCE_MANAGER, username="clone.reviewer")
    submit_revision(revision, manager, reviewer)
    approve_revision(revision, reviewer)
    follow_up = GuidingDocumentRevision.objects.create(
        document=document,
        revision=2,
        title="Strategic Plan 2026–2030 — revision 2",
        summary="Annual review.",
        mission=revision.mission,
        vision=revision.vision,
        values=revision.values,
        issuer=revision.issuer,
        reference="PEI-2026-R2",
        jurisdiction=revision.jurisdiction,
        approval_body=revision.approval_body,
        effective_from=revision.effective_from,
        effective_to=revision.effective_to,
        source_kind=GuidingDocumentSourceKind.LINK,
        url="https://planning.example.invalid/pei-2026-r2",
        created_by=manager,
    )
    clone_institutional_content(revision, follow_up)
    cloned_theme = follow_up.institutional_themes.get()
    cloned_version = follow_up.institutional_objective_versions.get()
    cloned_target = cloned_version.indicator_targets.get()
    assert cloned_theme.code == theme.code
    assert cloned_version.theme_id == cloned_theme.pk
    assert cloned_version.objective_id == identity.pk
    assert cloned_target.fiscal_year == timezone.localdate().year
    assert cloned_target.target_value == TARGET_VALUE
    assert identity.work_projects.get().code == "PRJ-01"


@pytest.mark.django_db
def test_pei_management_crud_and_indicator_targets_block(client, pei, oei, user_factory):
    document, revision, manager = pei
    identity, version = oei
    indicator = _institutional_indicator(identity, manager)
    InstitutionalIndicatorTarget.objects.create(
        institutional_objective_version=version,
        indicator=indicator,
        fiscal_year=timezone.localdate().year,
        target_value=TARGET_VALUE,
    )
    manager.set_unusable_password()
    manager.save(update_fields=["password"])
    client.force_login(manager)
    detail = client.get(reverse("management:guiding-document-detail", args=[document.pk]))
    assert detail.status_code == 200
    body = detail.content.decode()
    assert "Provide integrated technology solutions" in body
    assert indicator.code in body

    theme_response = client.post(
        reverse("management:institutional-theme-create", args=[revision.pk]),
        {
            "code": "eco",
            "title": "Economy and efficiency",
            "description": "Efficiency perspective.",
            "visibility": PlanningVisibility.INTERNAL,
            "sort_order": 10,
        },
    )
    assert theme_response.status_code == 302
    theme = revision.institutional_themes.get()
    assert theme.code == "ECO"

    version.theme = theme
    version.save()
    target_response = client.post(
        reverse("management:institutional-target-create", args=[version.pk]),
        {
            "indicator": indicator.pk,
            "fiscal_year": timezone.localdate().year + 1,
            "target_value": "95.0000",
        },
    )
    assert target_response.status_code == 302
    assert version.indicator_targets.count() == 2

    blocked = client.post(reverse("management:institutional-theme-delete", args=[theme.pk]))
    assert blocked.status_code == 302
    assert revision.institutional_themes.filter(pk=theme.pk).exists()

    viewer = user_factory(username="pei.viewer")
    client.force_login(viewer)
    forbidden = client.post(
        reverse("management:institutional-theme-create", args=[revision.pk]),
        {"code": "X", "title": "X", "description": "X"},
    )
    assert forbidden.status_code == 403


@pytest.mark.django_db
def test_public_payload_includes_pei_indicator_targets_with_redaction(pei, oei, user_factory):
    document, revision, manager = pei
    identity, version = oei
    editor = user_factory(role=Role.EDITOR, username="pei.editor")
    theme = InstitutionalTheme.objects.create(
        document_revision=revision,
        code="SOC",
        title="Society",
        description="Public perspective.",
        visibility=PlanningVisibility.PUBLIC,
    )
    version.theme = theme
    version.visibility = PlanningVisibility.PUBLIC
    version.save()
    InstitutionalObjectiveVersion.objects.create(
        objective=InstitutionalObjective.objects.create(document=document, code="OEI-02"),
        document_revision=revision,
        title="Restricted objective",
        description="Restricted.",
        expected_outcome="Restricted.",
        visibility=PlanningVisibility.RESTRICTED,
    )
    indicator = _institutional_indicator(identity, manager)
    InstitutionalIndicatorTarget.objects.create(
        institutional_objective_version=version,
        indicator=indicator,
        fiscal_year=timezone.localdate().year,
        target_value=TARGET_VALUE,
    )
    plan_execution(indicator=indicator)
    IndicatorMeasurement.objects.create(
        indicator=indicator,
        period_start=timezone.localdate().replace(month=1, day=1),
        period_end=timezone.localdate().replace(month=12, day=31),
        actual_value=TARGET_VALUE,
        measured_by=manager,
        approved_by=manager,
        state=MeasurementState.APPROVED,
    )
    reviewer = user_factory(role=Role.GOVERNANCE_MANAGER, username="pei.reviewer")
    submit_revision(revision, manager, reviewer)
    approve_revision(revision, reviewer)

    publication = prepare_draft(document, editor)
    payload = publication.draft_payload
    assert payload["mission"] == revision.mission
    assert payload["institutional_themes"][0]["code"] == "SOC"
    objectives = payload["institutional_objectives"]
    public_entry = next(item for item in objectives if item.get("code") == identity.code)
    assert public_entry["theme"] == "SOC"
    assert public_entry["indicator_targets"][0]["indicator"] == indicator.code
    restricted_entry = next(item for item in objectives if item.get("redacted"))
    assert restricted_entry["marker"]

    with pytest.raises(ValidationError, match="Indicator publication"):
        prepare_draft(indicator, editor)


@pytest.mark.django_db
def test_project_portfolio_scopes_by_oei(pei, user_factory):
    document, revision, manager = pei
    identity = InstitutionalObjective.objects.create(document=document, code="OEI-01")
    project = Project.objects.create(
        code="PRJ-PORT",
        title="Strategic portfolio",
        description="PEI project.",
        manager=manager,
        planned_start=timezone.localdate(),
        planned_end=_future_year(timezone.localdate(), 1),
        institutional_objective=identity,
        created_by=manager,
    )
    assert identity.work_projects.filter(status=ProjectStatus.PLANNED).count() == 1
    project.institutional_objective = None
    project.save()
    assert identity.work_projects.count() == 0


@pytest.mark.django_db
def test_clone_skips_targets_outside_new_vigency(pei, oei, user_factory):
    document, revision, manager = pei
    identity, version = oei
    indicator = _institutional_indicator(identity, manager)
    year = revision.effective_from.year
    InstitutionalIndicatorTarget.objects.create(
        institutional_objective_version=version,
        indicator=indicator,
        fiscal_year=year,
        target_value=TARGET_VALUE,
    )
    InstitutionalIndicatorTarget.objects.create(
        institutional_objective_version=version,
        indicator=indicator,
        fiscal_year=year + 3,
        target_value=Decimal("95.0000"),
    )
    reviewer = user_factory(role=Role.GOVERNANCE_MANAGER, username="clone.vigency.reviewer")
    submit_revision(revision, manager, reviewer)
    approve_revision(revision, reviewer)
    follow_up = GuidingDocumentRevision.objects.create(
        document=document,
        revision=2,
        title="PEI with shortened term",
        summary="Revision with a shorter term.",
        mission=revision.mission,
        vision=revision.vision,
        values=revision.values,
        issuer=revision.issuer,
        reference="PEI-2026-R2-SHORT",
        jurisdiction=revision.jurisdiction,
        approval_body=revision.approval_body,
        effective_from=revision.effective_from,
        effective_to=revision.effective_from.replace(month=12, day=31, year=year + 1),
        source_kind=GuidingDocumentSourceKind.LINK,
        url="https://planning.example.invalid/pei-short",
        created_by=manager,
    )
    clone_institutional_content(revision, follow_up)
    cloned_years = set(
        follow_up.institutional_objective_versions.get().indicator_targets.values_list(
            "fiscal_year", flat=True
        )
    )
    assert cloned_years == {year}


@pytest.mark.django_db
def test_public_payload_redacts_non_public_theme_codes(pei, oei, user_factory):
    document, revision, manager = pei
    identity, version = oei
    editor = user_factory(role=Role.EDITOR, username="pei.theme.editor")
    theme = InstitutionalTheme.objects.create(
        document_revision=revision,
        code="INT",
        title="Internal",
        description="Internal theme.",
        visibility=PlanningVisibility.INTERNAL,
    )
    version.theme = theme
    version.visibility = PlanningVisibility.PUBLIC
    version.save()
    reviewer = user_factory(role=Role.GOVERNANCE_MANAGER, username="pei.theme.reviewer")
    submit_revision(revision, manager, reviewer)
    approve_revision(revision, reviewer)
    payload = prepare_draft(document, editor).draft_payload
    assert payload["institutional_themes"][0]["redacted"] is True
    public_oei = next(
        item for item in payload["institutional_objectives"] if item.get("code") == identity.code
    )
    assert public_oei["theme"] == ""


@pytest.mark.django_db
def test_project_form_limits_oei_to_approved_pei(pei, oei, user_factory):
    document, revision, manager = pei
    identity, version = oei
    draft_only = InstitutionalObjective.objects.create(document=document, code="OEI-DRAFT")
    form = ProjectForm()
    assert identity not in form.fields["institutional_objective"].queryset
    assert draft_only not in form.fields["institutional_objective"].queryset

    reviewer = user_factory(role=Role.GOVERNANCE_MANAGER, username="form.oei.reviewer")
    submit_revision(revision, manager, reviewer)
    approve_revision(revision, reviewer)
    form = ProjectForm()
    qs = form.fields["institutional_objective"].queryset
    assert identity in qs
    assert draft_only not in qs

    project = Project(
        code="PRJ-FORM",
        title="Project with legacy OEI",
        description="Keeps the current selection.",
        manager=manager,
        planned_start=timezone.localdate(),
        planned_end=_future_year(timezone.localdate(), 1),
        institutional_objective=draft_only,
        created_by=manager,
    )
    edit_form = ProjectForm(instance=project)
    assert draft_only in edit_form.fields["institutional_objective"].queryset


@pytest.mark.django_db
@pytest.mark.parametrize("approved", [False, True])
@pytest.mark.parametrize("authorized", [False, True])
@pytest.mark.parametrize("operation", ["create", "update"])
def test_project_objective_writes_require_approval_and_access(
    client, pei, oei, user_factory, approved, authorized, operation
):
    from tests.support.work import grant_work_management
    from tests.support.work_regressions import make_project
    from work.services import create_project, update_project

    _, revision, owner = pei
    objective, _ = oei
    if approved:
        reviewer = user_factory(role=Role.GOVERNANCE_MANAGER)
        submit_revision(revision, owner, reviewer)
        approve_revision(revision, reviewer)
    actor = user_factory(role=Role.VIEWER if authorized else None)
    grant_work_management(actor)
    project = make_project(actor)
    client.force_login(actor)
    values = {
        "code": "OBJECTIVE-LINK",
        "title": "Objective link",
        "description": "Check approved and authorized references",
        "manager": actor,
        "planned_start": project.planned_start,
        "planned_end": project.planned_end,
        "institutional_objective": objective,
    }
    api_values = {**values, "manager": actor.pk, "institutional_objective": str(objective.pk)}
    if operation == "create":
        response = client.post("/api/v1/portfolio/projects/", api_values)
    else:
        response = client.patch(
            f"/api/v1/portfolio/projects/{project.pk}/",
            {"institutional_objective": str(objective.pk)},
            content_type="application/json",
        )
    allowed = approved and authorized
    expected_status = (201 if operation == "create" else 200) if allowed else 400
    assert response.status_code == expected_status, response.content
    project.refresh_from_db()
    assert project.institutional_objective_id == (objective.pk if allowed and operation == "update" else None)
    if not allowed:
        assert not Project.objects.filter(code="OBJECTIVE-LINK").exists()

    # The shared service must also reject references when callers bypass serializers.
    def save():
        if operation == "create":
            return create_project(actor=actor, **{**values, "code": "SERVICE-OBJECTIVE"})
        return update_project(actor=actor, project=project, institutional_objective=objective)

    if allowed:
        assert save().institutional_objective == objective
    else:
        with pytest.raises(ValidationError, match="institutional_objective"):
            save()


@pytest.mark.django_db
def test_project_api_preserves_or_clears_existing_unavailable_objective(client, oei, user_factory):
    from tests.support.work import grant_work_management
    from tests.support.work_regressions import make_project

    objective, _ = oei
    actor = user_factory(role=None)
    grant_work_management(actor)
    project = make_project(actor)
    Project.objects.filter(pk=project.pk).update(institutional_objective=objective)
    client.force_login(actor)
    url = f"/api/v1/portfolio/projects/{project.pk}/"
    response = client.patch(
        url,
        {"title": "Preserved link", "institutional_objective": str(objective.pk)},
        content_type="application/json",
    )
    assert response.status_code == 200
    project.refresh_from_db()
    assert project.institutional_objective == objective
    assert project.title == "Preserved link"
    response = client.patch(url, {"institutional_objective": None}, content_type="application/json")
    assert response.status_code == 200
    project.refresh_from_db()
    assert project.institutional_objective is None


@pytest.mark.django_db
def test_submission_rejects_targets_outside_shortened_vigency(pei, oei, user_factory):
    _, revision, manager = pei
    identity, version = oei
    InstitutionalIndicatorTarget.objects.create(
        institutional_objective_version=version,
        indicator=_institutional_indicator(identity, manager),
        fiscal_year=revision.effective_to.year,
        target_value=TARGET_VALUE,
    )
    revision.effective_to = revision.effective_from.replace(month=12, day=31)
    revision.save()
    reviewer = user_factory(role=Role.GOVERNANCE_MANAGER, username="vigency.reviewer")
    with pytest.raises(ValidationError, match="validity period"):
        submit_revision(revision, manager, reviewer)


@pytest.mark.django_db
def test_deactivated_approval_body_allows_return_but_blocks_resubmission(pei, oei, user_factory):
    _, revision, manager = pei
    reviewer = user_factory(role=Role.GOVERNANCE_MANAGER, username="inactive.body.reviewer")
    submit_revision(revision, manager, reviewer)
    revision.approval_body.active = False
    revision.approval_body.save()
    revision = return_revision(revision, reviewer, reason="Select an active approving body.")
    assert revision.state == "RETURNED"
    with pytest.raises(ValidationError, match="active approving"):
        submit_revision(revision, manager, reviewer)


@pytest.mark.django_db
def test_target_reference_value_round_trips_through_the_api_and_the_content_hash(pei, oei, user_factory):
    from rest_framework.test import APIClient

    _, revision, manager = pei
    identity, version = oei
    api = APIClient()
    api.force_authenticate(manager)
    result = api.post(
        reverse("institutionalindicatortarget-list"),
        {
            "institutional_objective_version": str(version.pk),
            "indicator": str(_institutional_indicator(identity, manager).pk),
            "fiscal_year": timezone.localdate().year,
            "baseline_value": "20",
            "target_value": "90",
        },
        format="json",
    )
    assert result.status_code == 201, result.data
    assert Decimal(result.data["baseline_value"]) == 20
    target = InstitutionalIndicatorTarget.objects.get(pk=result.data["id"])
    assert target.baseline_value == 20
    before = revision_content_hash(revision)
    target.baseline_value = 70
    target.save()
    assert revision_content_hash(revision) != before


@pytest.mark.django_db
def test_institutional_plan_child_edits_record_edit_transition_for_sod(pei, user_factory, client):
    from governance.services.guiding_documents import revision_authors

    document, revision, manager = pei
    editor = user_factory(role=Role.GOVERNANCE_MANAGER, username="inst.child.editor")
    client.force_login(editor)

    assert (
        client.post(
            reverse("management:institutional-theme-create", args=[revision.pk]),
            {
                "code": "AXIS-SOD",
                "title": "SoD Theme",
                "description": "Desc",
                "visibility": PlanningVisibility.PUBLIC,
                "sort_order": 10,
            },
        ).status_code
        == 302
    )
    assert editor.pk in revision_authors(revision)
    with pytest.raises(ValidationError):
        submit_revision(revision, manager, editor)

    theme = InstitutionalTheme.objects.get(document_revision=revision, code="AXIS-SOD")
    assert (
        client.post(
            reverse("management:institutional-objective-create", args=[revision.pk]),
            {
                "new_code": "OEI-SOD",
                "theme": str(theme.pk),
                "title": "SoD Objective",
                "description": "Desc",
                "expected_outcome": "Outcome",
                "sort_order": 10,
                "visibility": PlanningVisibility.PUBLIC,
            },
        ).status_code
        == 302
    )
    version = InstitutionalObjectiveVersion.objects.get(document_revision=revision, objective__code="OEI-SOD")
    assert (
        client.post(
            reverse("management:institutional-target-create", args=[version.pk]),
            {
                "indicator": str(_institutional_indicator(version.objective, manager).pk),
                "fiscal_year": timezone.localdate().year,
                "baseline_value": "10",
                "target_value": "80",
            },
        ).status_code
        == 302
    )
    target = InstitutionalIndicatorTarget.objects.get(institutional_objective_version=version)
    assert client.post(reverse("management:institutional-target-delete", args=[target.pk])).status_code == 302
    # Protecting the underlying objective with an indicator returns a clean error instead of 500.
    protected_resp = client.post(
        reverse("management:institutional-objective-delete", args=[version.pk]),
        follow=True,
    )
    assert protected_resp.status_code == 200
    assert InstitutionalObjectiveVersion.objects.filter(pk=version.pk).exists()
    PerformanceIndicator.objects.filter(institutional_objective=version.objective).delete()
    assert (
        client.post(reverse("management:institutional-objective-delete", args=[version.pk])).status_code
        == 302
    )
    assert client.post(reverse("management:institutional-theme-delete", args=[theme.pk])).status_code == 302
    assert editor.pk in revision_authors(revision)


@pytest.mark.django_db
def test_discard_revision_removes_orphaned_institutional_objectives(pei):
    from governance.services.guiding_documents import discard_revision

    document, revision, manager = pei
    orphan_obj = InstitutionalObjective.objects.create(document=document, code="OEI-ORPHAN-DEL")
    InstitutionalObjectiveVersion.objects.create(
        objective=orphan_obj,
        document_revision=revision,
        title="Orphan version",
        description="Desc",
        expected_outcome="Outcome",
        sort_order=99,
        visibility=PlanningVisibility.PUBLIC,
    )
    discard_revision(revision, manager)
    assert not InstitutionalObjective.objects.filter(pk=orphan_obj.pk).exists()


@pytest.mark.django_db
@pytest.mark.parametrize("use", ["risk", "project", "architecture"])
def test_discard_preserves_linked_and_unrelated_objective_identities(pei, oei, unit, use):
    from governance.models import ArchitectureElement, ReferenceValue, ReferenceValueKind
    from governance.services.guiding_documents import discard_revision
    from tests.support.risk_governance import create_risk

    document, revision, manager = pei
    identity, _ = oei
    unrelated = InstitutionalObjective.objects.create(document=document, code="OEI-LEGACY")
    if use == "risk":
        category, _ = ReferenceValue.objects.get_or_create(
            kind=ReferenceValueKind.RISK_CATEGORY, code="CONTINUITY", defaults={"label": "Continuity"}
        )
        risk = create_risk(unit, manager, category=category)
        risk.objectives.add(identity)
    elif use == "architecture":
        element = ArchitectureElement.objects.create(
            unit=unit,
            owner=manager,
            code="OBJ-PROCESS",
            title="Strategic process",
            kind="PROCESS",
            description="A process supporting the objective.",
            source_evidence="Institutional plan",
            next_review=_future_year(timezone.localdate(), 1),
        )
        element.objectives.add(identity)
    else:
        project = Project.objects.create(
            code="OEI-PROJECT",
            title="Portfolio objective",
            manager=manager,
            created_by=manager,
            planned_start=timezone.localdate(),
            planned_end=_future_year(timezone.localdate(), 1),
            institutional_objective=identity,
        )

    discard_revision(revision, manager)

    assert set(document.institutional_objectives.values_list("pk", flat=True)) == {identity.pk, unrelated.pk}
    if use == "risk":
        assert risk.objectives.get() == identity
    elif use == "architecture":
        assert element.objectives.get() == identity
    else:
        project.refresh_from_db()
        assert project.institutional_objective_id == identity.pk


@pytest.mark.django_db
def test_discard_revision_web_preserves_protected_objectives_and_removes_orphans(pei, client, unit):
    from governance.models import PlanningDemand, PlanningNeedCategory

    document, revision, manager = pei
    oei_ind = InstitutionalObjective.objects.create(document=document, code="OEI-IND-PROT")
    InstitutionalObjectiveVersion.objects.create(
        objective=oei_ind,
        document_revision=revision,
        title="Indicator protected",
        description="Desc",
        expected_outcome="Outcome",
        sort_order=10,
        visibility=PlanningVisibility.PUBLIC,
    )
    ind = _institutional_indicator(oei_ind, manager, code="IE-DISC-PROT")

    oei_demand = InstitutionalObjective.objects.create(document=document, code="OEI-DEM-PROT")
    InstitutionalObjectiveVersion.objects.create(
        objective=oei_demand,
        document_revision=revision,
        title="Demand protected",
        description="Desc",
        expected_outcome="Outcome",
        sort_order=20,
        visibility=PlanningVisibility.PUBLIC,
    )
    demand = PlanningDemand.objects.create(
        unit=unit,
        owner=manager,
        requester=manager,
        title="Protected demand",
        category=PlanningNeedCategory.values[0],
        description="Desc",
        justification="Why",
        expected_outcome="Outcome",
        institutional_objective=oei_demand,
    )

    oei_orphan = InstitutionalObjective.objects.create(document=document, code="OEI-UNREF-ORPHAN")
    InstitutionalObjectiveVersion.objects.create(
        objective=oei_orphan,
        document_revision=revision,
        title="Unreferenced orphan",
        description="Desc",
        expected_outcome="Outcome",
        sort_order=30,
        visibility=PlanningVisibility.PUBLIC,
    )

    client.force_login(manager)
    response = client.post(reverse("management:guiding-document-revision-discard", args=[revision.pk]))
    assert response.status_code == 302
    assert not GuidingDocumentRevision.objects.filter(pk=revision.pk).exists()
    assert not InstitutionalObjective.objects.filter(pk=oei_orphan.pk).exists()
    assert InstitutionalObjective.objects.filter(pk=oei_ind.pk).exists()
    assert InstitutionalObjective.objects.filter(pk=oei_demand.pk).exists()
    assert PerformanceIndicator.objects.filter(pk=ind.pk, institutional_objective=oei_ind).exists()
    assert PlanningDemand.objects.filter(pk=demand.pk, institutional_objective=oei_demand).exists()


@pytest.mark.django_db
def test_discard_revision_api_delete_preserves_protected_objectives_and_removes_orphans(pei):
    from rest_framework.test import APIClient

    document, revision, manager = pei
    oei_ind = InstitutionalObjective.objects.create(document=document, code="OEI-API-PROT")
    InstitutionalObjectiveVersion.objects.create(
        objective=oei_ind,
        document_revision=revision,
        title="API indicator protected",
        description="Desc",
        expected_outcome="Outcome",
        sort_order=10,
        visibility=PlanningVisibility.PUBLIC,
    )
    _institutional_indicator(oei_ind, manager, code="IE-API-PROT")

    oei_orphan = InstitutionalObjective.objects.create(document=document, code="OEI-API-ORPHAN")
    InstitutionalObjectiveVersion.objects.create(
        objective=oei_orphan,
        document_revision=revision,
        title="API unreferenced orphan",
        description="Desc",
        expected_outcome="Outcome",
        sort_order=20,
        visibility=PlanningVisibility.PUBLIC,
    )

    api = APIClient()
    api.force_authenticate(user=manager)
    response = api.delete(f"/api/v1/governance/guiding-documents/revisions/{revision.pk}/")
    assert response.status_code == 204
    assert not GuidingDocumentRevision.objects.filter(pk=revision.pk).exists()
    assert not InstitutionalObjective.objects.filter(pk=oei_orphan.pk).exists()
    assert InstitutionalObjective.objects.filter(pk=oei_ind.pk).exists()


@pytest.mark.django_db
def test_discard_revision_protected_error_on_revision_delete_raises_validation_error_and_rolls_back(
    pei, client
):
    from django.contrib.messages import get_messages
    from rest_framework.test import APIClient

    from core.models import AuditEvent
    from governance.release_models import ItemVersion
    from governance.services.guiding_documents import discard_revision

    document, revision, manager = pei
    ItemVersion.objects.create(
        guiding_document=document,
        guiding_revision=revision,
        label=revision.semver,
        unit=document.unit,
        owner=manager,
        created_by=manager,
        content={"title": revision.title, "summary": revision.summary},
    )

    with pytest.raises(ValidationError, match="reference"):
        discard_revision(revision, manager)
    assert GuidingDocumentRevision.objects.filter(pk=revision.pk).exists()
    assert not AuditEvent.objects.filter(
        object_type="governance.guidingdocumentrevision",
        object_id=str(revision.pk),
        action="WORKFLOW_DISCARD",
    ).exists()

    client.force_login(manager)
    web_resp = client.post(
        reverse("management:guiding-document-revision-discard", args=[revision.pk]),
        follow=True,
    )
    assert web_resp.status_code == 200
    assert any(msg.level_tag == "error" for msg in get_messages(web_resp.wsgi_request))
    assert GuidingDocumentRevision.objects.filter(pk=revision.pk).exists()

    api = APIClient()
    api.force_authenticate(user=manager)
    api_resp = api.delete(f"/api/v1/governance/guiding-documents/revisions/{revision.pk}/")
    assert api_resp.status_code == 400
    assert GuidingDocumentRevision.objects.filter(pk=revision.pk).exists()


@pytest.mark.django_db(transaction=True)
def test_institutional_objective_version_api_delete_409_rolls_back_version_and_targets(pei, oei):
    from rest_framework.test import APIClient

    _, _, manager = pei
    identity, version = oei
    ind = _institutional_indicator(identity, manager, code="IE-IOV-409")
    target = InstitutionalIndicatorTarget.objects.create(
        institutional_objective_version=version,
        indicator=ind,
        fiscal_year=timezone.localdate().year,
        target_value=TARGET_VALUE,
    )

    api = APIClient()
    api.force_authenticate(user=manager)
    response = api.delete(
        f"/api/v1/governance/guiding-documents/institutional-objective-versions/{version.pk}/"
    )
    assert response.status_code == 409
    assert InstitutionalObjectiveVersion.objects.filter(pk=version.pk).exists()
    assert InstitutionalIndicatorTarget.objects.filter(pk=target.pk).exists()
    assert InstitutionalObjective.objects.filter(pk=identity.pk).exists()


@pytest.mark.django_db
def test_discard_revision_with_linked_institutional_theme_authored_and_cloned(
    pei, oei, user_factory, client, unit
):
    from django.contrib.messages import get_messages
    from rest_framework.test import APIClient

    from governance.models import PlanningDemand, PlanningNeedCategory
    from governance.services.guiding_documents import create_revision

    document, revision, manager = pei
    identity, version = oei

    # 1. Directly authored draft revision with linked InstitutionalTheme (Web discard).
    theme_authored = InstitutionalTheme.objects.create(
        document_revision=revision,
        code="THM-AUTH",
        title="Authored theme",
        description="Theme linked to OEI in authored draft.",
    )
    version.theme = theme_authored
    version.save()
    ind = _institutional_indicator(identity, manager, code="IE-THM-AUTH")

    oei_demand = InstitutionalObjective.objects.create(document=document, code="OEI-THM-DEM")
    InstitutionalObjectiveVersion.objects.create(
        objective=oei_demand,
        document_revision=revision,
        theme=theme_authored,
        title="Demand protected OEI",
        description="Desc",
        expected_outcome="Outcome",
    )
    demand = PlanningDemand.objects.create(
        unit=unit,
        owner=manager,
        requester=manager,
        title="Theme-linked protected demand",
        category=PlanningNeedCategory.values[0],
        description="Desc",
        justification="Why",
        expected_outcome="Outcome",
        institutional_objective=oei_demand,
    )

    oei_orphan = InstitutionalObjective.objects.create(document=document, code="OEI-THM-ORP")
    InstitutionalObjectiveVersion.objects.create(
        objective=oei_orphan,
        document_revision=revision,
        theme=theme_authored,
        title="Orphan OEI with theme",
        description="Desc",
        expected_outcome="Outcome",
    )

    client.force_login(manager)
    web_discard = client.post(reverse("management:guiding-document-revision-discard", args=[revision.pk]))
    assert web_discard.status_code == 302
    assert not any(msg.level_tag == "error" for msg in get_messages(web_discard.wsgi_request))
    assert not GuidingDocumentRevision.objects.filter(pk=revision.pk).exists()
    assert not InstitutionalTheme.objects.filter(pk=theme_authored.pk).exists()
    assert not InstitutionalObjective.objects.filter(pk=oei_orphan.pk).exists()
    assert InstitutionalObjective.objects.filter(pk=identity.pk).exists()
    assert InstitutionalObjective.objects.filter(pk=oei_demand.pk).exists()

    # 2. Directly authored draft revision with linked InstitutionalTheme (DRF API DELETE).
    draft_api = create_revision(
        GuidingDocumentRevision(
            document=document,
            title="Strategic Plan API Draft",
            summary="Authored draft for API discard.",
            mission=revision.mission,
            vision=revision.vision,
            values=revision.values,
            issuer=revision.issuer,
            reference="PEI-2026-API-DRAFT",
            jurisdiction=revision.jurisdiction,
            approval_body=revision.approval_body,
            effective_from=revision.effective_from,
            effective_to=revision.effective_to,
            source_kind=GuidingDocumentSourceKind.LINK,
        ),
        manager,
        source_kind=GuidingDocumentSourceKind.LINK,
        url="https://planning.example.invalid/pei-api-draft",
    )
    theme_api = InstitutionalTheme.objects.create(
        document_revision=draft_api,
        code="THM-API",
        title="API authored theme",
        description="Desc",
    )
    InstitutionalObjectiveVersion.objects.create(
        objective=identity,
        document_revision=draft_api,
        theme=theme_api,
        title="Re-attached protected OEI",
        description="Desc",
        expected_outcome="Outcome",
    )
    oei_api_orphan = InstitutionalObjective.objects.create(document=document, code="OEI-THM-API-ORP")
    InstitutionalObjectiveVersion.objects.create(
        objective=oei_api_orphan,
        document_revision=draft_api,
        theme=theme_api,
        title="Orphan OEI for API discard",
        description="Desc",
        expected_outcome="Outcome",
    )

    api = APIClient()
    api.force_authenticate(user=manager)
    api_discard = api.delete(f"/api/v1/governance/guiding-documents/revisions/{draft_api.pk}/")
    assert api_discard.status_code == 204
    assert not GuidingDocumentRevision.objects.filter(pk=draft_api.pk).exists()
    assert not InstitutionalTheme.objects.filter(pk=theme_api.pk).exists()
    assert not InstitutionalObjective.objects.filter(pk=oei_api_orphan.pk).exists()
    assert InstitutionalObjective.objects.filter(pk=identity.pk).exists()

    # 3. Approved PEI -> cloned draft via create_revision() -> Web 302 discard & DRF 204 discard.
    rev1 = create_revision(
        GuidingDocumentRevision(
            document=document,
            title="Strategic Plan Approved Base",
            summary="Approved base.",
            mission=revision.mission,
            vision=revision.vision,
            values=revision.values,
            issuer=revision.issuer,
            reference="PEI-2026-BASE",
            jurisdiction=revision.jurisdiction,
            approval_body=revision.approval_body,
            effective_from=revision.effective_from,
            effective_to=revision.effective_to,
            source_kind=GuidingDocumentSourceKind.LINK,
        ),
        manager,
        source_kind=GuidingDocumentSourceKind.LINK,
        url="https://planning.example.invalid/pei-base",
    )
    theme1 = InstitutionalTheme.objects.create(
        document_revision=rev1,
        code="THM-CLONE",
        title="Cloned theme",
        description="Theme cloned across revisions.",
    )
    InstitutionalObjectiveVersion.objects.create(
        objective=identity,
        document_revision=rev1,
        theme=theme1,
        title="Protected indicator OEI",
        description="Desc",
        expected_outcome="Outcome",
    )
    InstitutionalObjectiveVersion.objects.create(
        objective=oei_demand,
        document_revision=rev1,
        theme=theme1,
        title="Protected demand OEI",
        description="Desc",
        expected_outcome="Outcome",
    )
    reviewer = user_factory(role=Role.GOVERNANCE_MANAGER, username="pei.theme.discard.reviewer")
    submit_revision(rev1, manager, reviewer)
    approve_revision(rev1, reviewer)
    document.refresh_from_db()

    rev2 = create_revision(
        GuidingDocumentRevision(
            document=document,
            title="Strategic Plan Cloned Draft 2",
            summary="Cloned draft 2.",
            mission=rev1.mission,
            vision=rev1.vision,
            values=rev1.values,
            issuer=rev1.issuer,
            reference="PEI-2026-R2",
            jurisdiction=rev1.jurisdiction,
            approval_body=rev1.approval_body,
            effective_from=rev1.effective_from,
            effective_to=rev1.effective_to,
            source_kind=GuidingDocumentSourceKind.LINK,
        ),
        manager,
        source_kind=GuidingDocumentSourceKind.LINK,
        url="https://planning.example.invalid/pei-r2",
    )
    cloned_theme2 = rev2.institutional_themes.get()
    assert rev2.institutional_objective_versions.filter(theme=cloned_theme2).count() == 2
    oei_clone_orphan = InstitutionalObjective.objects.create(document=document, code="OEI-CLONE-ORP")
    InstitutionalObjectiveVersion.objects.create(
        objective=oei_clone_orphan,
        document_revision=rev2,
        theme=cloned_theme2,
        title="Draft-only cloned-revision orphan",
        description="Desc",
        expected_outcome="Outcome",
    )

    web_cloned_discard = client.post(reverse("management:guiding-document-revision-discard", args=[rev2.pk]))
    assert web_cloned_discard.status_code == 302
    assert not any(msg.level_tag == "error" for msg in get_messages(web_cloned_discard.wsgi_request))
    assert not GuidingDocumentRevision.objects.filter(pk=rev2.pk).exists()
    assert not InstitutionalTheme.objects.filter(pk=cloned_theme2.pk).exists()
    assert not InstitutionalObjective.objects.filter(pk=oei_clone_orphan.pk).exists()
    assert GuidingDocumentRevision.objects.filter(pk=rev1.pk).exists()
    assert PerformanceIndicator.objects.filter(pk=ind.pk, institutional_objective=identity).exists()
    assert PlanningDemand.objects.filter(pk=demand.pk, institutional_objective=oei_demand).exists()

    rev3 = create_revision(
        GuidingDocumentRevision(
            document=document,
            title="Strategic Plan Cloned Draft 3",
            summary="Cloned draft 3.",
            mission=rev1.mission,
            vision=rev1.vision,
            values=rev1.values,
            issuer=rev1.issuer,
            reference="PEI-2026-R3",
            jurisdiction=rev1.jurisdiction,
            approval_body=rev1.approval_body,
            effective_from=rev1.effective_from,
            effective_to=rev1.effective_to,
            source_kind=GuidingDocumentSourceKind.LINK,
        ),
        manager,
        source_kind=GuidingDocumentSourceKind.LINK,
        url="https://planning.example.invalid/pei-r3",
    )
    cloned_theme3 = rev3.institutional_themes.get()
    assert rev3.institutional_objective_versions.filter(theme=cloned_theme3).count() == 2

    api_cloned_discard = api.delete(f"/api/v1/governance/guiding-documents/revisions/{rev3.pk}/")
    assert api_cloned_discard.status_code == 204
    assert not GuidingDocumentRevision.objects.filter(pk=rev3.pk).exists()
    assert not InstitutionalTheme.objects.filter(pk=cloned_theme3.pk).exists()
    assert InstitutionalObjective.objects.filter(pk=identity.pk).exists()
    assert InstitutionalObjective.objects.filter(pk=oei_demand.pk).exists()


@pytest.mark.django_db(transaction=True)
def test_discard_revision_with_theme_protected_blocker_rolls_back_theme_and_audit(pei, oei, client):
    from django.contrib.messages import get_messages
    from rest_framework.test import APIClient

    from core.models import AuditEvent
    from governance.release_models import ItemVersion
    from governance.services.guiding_documents import discard_revision

    document, revision, manager = pei
    _, version = oei
    theme = InstitutionalTheme.objects.create(
        document_revision=revision,
        code="THM-RB",
        title="Rollback theme",
        description="Must remain linked if revision discard rolls back.",
    )
    version.theme = theme
    version.save()

    ItemVersion.objects.create(
        guiding_document=document,
        guiding_revision=revision,
        label=revision.semver,
        unit=document.unit,
        owner=manager,
        created_by=manager,
        content={"title": revision.title, "summary": revision.summary},
    )

    with pytest.raises(ValidationError, match="reference"):
        discard_revision(revision, manager)
    version.refresh_from_db()
    assert GuidingDocumentRevision.objects.filter(pk=revision.pk).exists()
    assert InstitutionalTheme.objects.filter(pk=theme.pk).exists()
    assert version.theme == theme
    assert not AuditEvent.objects.filter(
        object_type="governance.guidingdocumentrevision",
        object_id=str(revision.pk),
        action="WORKFLOW_DISCARD",
    ).exists()

    client.force_login(manager)
    web_resp = client.post(
        reverse("management:guiding-document-revision-discard", args=[revision.pk]),
        follow=True,
    )
    assert web_resp.status_code == 200
    assert any(msg.level_tag == "error" for msg in get_messages(web_resp.wsgi_request))
    version.refresh_from_db()
    assert version.theme == theme
    assert not AuditEvent.objects.filter(
        object_type="governance.guidingdocumentrevision",
        object_id=str(revision.pk),
        action="WORKFLOW_DISCARD",
    ).exists()

    api = APIClient()
    api.force_authenticate(user=manager)
    api_resp = api.delete(f"/api/v1/governance/guiding-documents/revisions/{revision.pk}/")
    assert api_resp.status_code == 400
    version.refresh_from_db()
    assert version.theme == theme
    assert not AuditEvent.objects.filter(
        object_type="governance.guidingdocumentrevision",
        object_id=str(revision.pk),
        action="WORKFLOW_DISCARD",
    ).exists()


@pytest.mark.django_db
def test_institutional_plan_child_api_edits_record_edit_transition_for_sod(pei, oei, user_factory):
    from rest_framework.test import APIClient

    from governance.services.guiding_documents import revision_authors

    document, revision, manager = pei
    _identity, _existing_version = oei
    theme_editor = user_factory(role=Role.GOVERNANCE_MANAGER, username="api.theme.editor")
    version_editor = user_factory(role=Role.GOVERNANCE_MANAGER, username="api.version.editor")
    goal_editor = user_factory(role=Role.GOVERNANCE_MANAGER, username="api.goal.editor")
    api = APIClient()

    # 1. InstitutionalThemeViewSet: POST, PATCH, DELETE
    api.force_authenticate(theme_editor)
    theme_create = api.post(
        "/api/v1/governance/guiding-documents/themes/",
        {
            "document_revision": str(revision.pk),
            "code": "AXIS-API-SOD",
            "title": "API SoD Theme",
            "description": "Created via API",
            "sort_order": 10,
            "visibility": PlanningVisibility.PUBLIC,
        },
        format="json",
    )
    assert theme_create.status_code == 201, theme_create.data
    theme_id = theme_create.data["id"]
    assert theme_editor.pk in revision_authors(revision)
    with pytest.raises(ValidationError):
        submit_revision(revision, manager, theme_editor)

    theme_patch = api.patch(
        f"/api/v1/governance/guiding-documents/themes/{theme_id}/",
        {"title": "API SoD Theme Updated"},
        format="json",
    )
    assert theme_patch.status_code == 200, theme_patch.data
    assert theme_editor.pk in revision_authors(revision)

    # 2. InstitutionalObjectiveVersionViewSet: POST, PATCH
    api.force_authenticate(version_editor)
    version_create = api.post(
        "/api/v1/governance/guiding-documents/institutional-objective-versions/",
        {
            "document_revision": str(revision.pk),
            "new_code": "OEI-API-SOD",
            "theme": theme_id,
            "title": "API SoD Objective",
            "description": "Desc",
            "expected_outcome": "Outcome",
            "sort_order": 10,
            "visibility": PlanningVisibility.PUBLIC,
        },
        format="json",
    )
    assert version_create.status_code == 201, version_create.data
    version_id = version_create.data["id"]
    assert version_editor.pk in revision_authors(revision)
    with pytest.raises(ValidationError):
        submit_revision(revision, manager, version_editor)

    version_patch = api.patch(
        f"/api/v1/governance/guiding-documents/institutional-objective-versions/{version_id}/",
        {"title": "API SoD Objective Updated"},
        format="json",
    )
    assert version_patch.status_code == 200, version_patch.data

    # 3. InstitutionalIndicatorTargetViewSet: POST, PATCH, DELETE
    version_obj = InstitutionalObjectiveVersion.objects.get(pk=version_id)
    indicator = _institutional_indicator(version_obj.objective, manager, code="IE-API-SOD")
    api.force_authenticate(goal_editor)
    goal_create = api.post(
        "/api/v1/governance/guiding-documents/goals/",
        {
            "institutional_objective_version": version_id,
            "indicator": str(indicator.pk),
            "fiscal_year": timezone.localdate().year,
            "baseline_value": "10",
            "target_value": "85",
        },
        format="json",
    )
    assert goal_create.status_code == 201, goal_create.data
    goal_id = goal_create.data["id"]
    assert goal_editor.pk in revision_authors(revision)
    with pytest.raises(ValidationError):
        submit_revision(revision, manager, goal_editor)

    goal_patch = api.patch(
        f"/api/v1/governance/guiding-documents/goals/{goal_id}/",
        {"target_value": "90"},
        format="json",
    )
    assert goal_patch.status_code == 200, goal_patch.data

    goal_delete = api.delete(f"/api/v1/governance/guiding-documents/goals/{goal_id}/")
    assert goal_delete.status_code == 204
    assert goal_editor.pk in revision_authors(revision)

    # 4. Delete objective version and theme (unlink indicator first so delete is not 409)
    PerformanceIndicator.objects.filter(pk=indicator.pk).delete()
    api.force_authenticate(version_editor)
    assert (
        api.delete(
            f"/api/v1/governance/guiding-documents/institutional-objective-versions/{version_id}/"
        ).status_code
        == 204
    )
    api.force_authenticate(theme_editor)
    assert api.delete(f"/api/v1/governance/guiding-documents/themes/{theme_id}/").status_code == 204

    # 5. API submit rejects any editor who mutated children; valid independent reviewer succeeds,
    #    and approve_revision rejects self-review if an author were forced in.
    api.force_authenticate(manager)
    for blocked_editor in (theme_editor, version_editor, goal_editor):
        bad_submit = api.post(
            f"/api/v1/governance/guiding-documents/revisions/{revision.pk}/submit/",
            {"reviewer": str(blocked_editor.pk)},
            format="json",
        )
        assert bad_submit.status_code == 400
        assert "reviewer" in bad_submit.data["error"]["detail"]
        with pytest.raises(ValidationError):
            approve_revision(revision, blocked_editor)

    independent_reviewer = user_factory(role=Role.GOVERNANCE_MANAGER, username="api.indep.reviewer")
    good_submit = api.post(
        f"/api/v1/governance/guiding-documents/revisions/{revision.pk}/submit/",
        {"reviewer": str(independent_reviewer.pk)},
        format="json",
    )
    assert good_submit.status_code == 200, good_submit.data


@pytest.mark.django_db
def test_guiding_document_revision_api_submit_and_reassign_exclude_all_revision_authors(
    pei, oei, user_factory
):
    from rest_framework.test import APIClient

    from governance.services.guiding_documents import revision_authors

    _, revision, manager = pei
    _identity, _version = oei
    child_editor = user_factory(role=Role.GOVERNANCE_MANAGER, username="api.child.author")
    submitter_1 = user_factory(role=Role.GOVERNANCE_MANAGER, username="api.submitter.one")
    submitter_2 = user_factory(role=Role.GOVERNANCE_MANAGER, username="api.submitter.two")
    reviewer_1 = user_factory(role=Role.GOVERNANCE_MANAGER, username="api.reviewer.one")
    reviewer_2 = user_factory(role=Role.GOVERNANCE_MANAGER, username="api.reviewer.two")
    api = APIClient()

    # child_editor creates a theme via API -> becomes WORKFLOW_EDIT author
    api.force_authenticate(child_editor)
    created = api.post(
        "/api/v1/governance/guiding-documents/themes/",
        {
            "document_revision": str(revision.pk),
            "code": "AXIS-REASSIGN",
            "title": "Reassign Theme",
            "description": "Desc",
            "sort_order": 5,
            "visibility": PlanningVisibility.PUBLIC,
        },
        format="json",
    )
    assert created.status_code == 201
    assert child_editor.pk in revision_authors(revision)

    # submitter_1 submits to reviewer_1; submitter_1 becomes submitted_by (and in revision_authors),
    # then reviewer_1 returns the revision.
    api.force_authenticate(submitter_1)
    assert (
        api.post(
            f"/api/v1/governance/guiding-documents/revisions/{revision.pk}/submit/",
            {"reviewer": str(reviewer_1.pk)},
            format="json",
        ).status_code
        == 200
    )
    revision.refresh_from_db()
    return_revision(revision, reviewer_1, reason="Needs revision")
    revision.refresh_from_db()

    # submitter_2 attempts to submit to child_editor or submitter_1 (prior submitter): both must be 400
    api.force_authenticate(submitter_2)
    for author_candidate in (child_editor, submitter_1):
        resp = api.post(
            f"/api/v1/governance/guiding-documents/revisions/{revision.pk}/submit/",
            {"reviewer": str(author_candidate.pk)},
            format="json",
        )
        assert resp.status_code == 400
        assert "reviewer" in resp.data["error"]["detail"]

    # submitter_2 submits to reviewer_1
    assert (
        api.post(
            f"/api/v1/governance/guiding-documents/revisions/{revision.pk}/submit/",
            {"reviewer": str(reviewer_1.pk)},
            format="json",
        ).status_code
        == 200
    )

    # On reassign, manager / child_editor / submitter_2 are all excluded via revision_authors
    api.force_authenticate(manager)
    for blocked in (manager, child_editor, submitter_2):
        reassign_resp = api.post(
            f"/api/v1/governance/guiding-documents/revisions/{revision.pk}/reassign/",
            {"reviewer": str(blocked.pk), "reason": "Reassign attempt"},
            format="json",
        )
        assert reassign_resp.status_code == 400
        assert "reviewer" in reassign_resp.data["error"]["detail"]

    ok_reassign = api.post(
        f"/api/v1/governance/guiding-documents/revisions/{revision.pk}/reassign/",
        {"reviewer": str(reviewer_2.pk), "reason": "Independent reviewer"},
        format="json",
    )
    assert ok_reassign.status_code == 200, ok_reassign.data


@pytest.mark.django_db(transaction=True)
def test_institutional_theme_and_objective_version_api_delete_409_does_not_record_edit_transition(
    pei, oei, user_factory
):
    from rest_framework.test import APIClient

    from core.models import AuditEvent

    _, revision, manager = pei
    identity, version = oei
    actor = user_factory(role=Role.GOVERNANCE_MANAGER, username="api.protected.deleter")

    theme = InstitutionalTheme.objects.create(
        document_revision=revision,
        code="THM-409-API",
        title="Protected Theme",
        description="Linked to objective version",
    )
    version.theme = theme
    version.save()

    ind = _institutional_indicator(identity, manager, code="IE-IOV-409-AUDIT")
    target = InstitutionalIndicatorTarget.objects.create(
        institutional_objective_version=version,
        indicator=ind,
        fiscal_year=timezone.localdate().year,
        target_value=TARGET_VALUE,
    )

    api = APIClient()
    api.force_authenticate(actor)

    theme_del = api.delete(f"/api/v1/governance/guiding-documents/themes/{theme.pk}/")
    assert theme_del.status_code == 409
    assert InstitutionalTheme.objects.filter(pk=theme.pk).exists()
    assert not AuditEvent.objects.filter(
        object_type="governance.guidingdocumentrevision",
        object_id=str(revision.pk),
        action="WORKFLOW_EDIT",
        actor=actor,
    ).exists()

    version_del = api.delete(
        f"/api/v1/governance/guiding-documents/institutional-objective-versions/{version.pk}/"
    )
    assert version_del.status_code == 409
    assert InstitutionalObjectiveVersion.objects.filter(pk=version.pk).exists()
    assert InstitutionalIndicatorTarget.objects.filter(pk=target.pk).exists()
    assert not AuditEvent.objects.filter(
        object_type="governance.guidingdocumentrevision",
        object_id=str(revision.pk),
        action="WORKFLOW_EDIT",
        actor=actor,
    ).exists()
