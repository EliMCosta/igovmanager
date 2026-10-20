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
    GovernanceBody,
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
    ReferenceValue,
    ReferenceValueKind,
)
from governance.services.guiding_documents import (
    approve_revision,
    clone_institutional_content,
    return_revision,
    revision_content_hash,
    submit_revision,
)
from governance.services.publication import prepare_draft
from tests.support.planning_helpers import plan_execution as plan_execution
from work.forms import ProjectForm
from work.models import Project, ProjectStatus

User = get_user_model()

TARGET_VALUE = Decimal("90.0000")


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


def _unit_measure() -> ReferenceValue:
    return ReferenceValue.objects.get(kind=ReferenceValueKind.INDICATOR_UNIT, code="PERCENT")


def _future_year(value, years: int):
    try:
        return value.replace(year=value.year + years)
    except ValueError:
        return value.replace(year=value.year + years, day=28)


@pytest.fixture
def pei(user_factory):
    manager = user_factory(role=Role.GOVERNANCE_MANAGER, username="pei.manager")
    today = timezone.localdate()
    january = today.replace(month=1, day=1)
    body = GovernanceBody.objects.create(
        code="CONS-PEI",
        name="Board of Directors",
        mandate="Approve the strategic plan.",
        chair=manager,
    )
    document = GuidingDocument.objects.create(
        code="PEI-2026",
        kind=GuidingDocumentKind.INSTITUTIONAL_PLAN,
        owner=manager,
        visibility=GuidingDocumentVisibility.PUBLISHABLE,
    )
    revision = GuidingDocumentRevision.objects.create(
        document=document,
        revision=1,
        title="Strategic Plan 2026–2030",
        summary="Institutional strategic plan.",
        mission="Provide solutions that develop the organization.",
        vision="Be a national reference in public management.",
        values="Integrity\nInnovation\nTransparency",
        issuer="Senior management",
        reference="PEI-2026-R1",
        jurisdiction="Institutional",
        approval_body=body,
        published_on=today,
        effective_from=january,
        effective_to=_future_year(january, 4).replace(month=12, day=31),
        next_review=_future_year(today, 1),
        source_kind=GuidingDocumentSourceKind.LINK,
        url="https://planning.example.invalid/pei-2026",
        created_by=manager,
    )
    return document, revision, manager


@pytest.fixture
def oei(pei):
    document, revision, _ = pei
    identity = InstitutionalObjective.objects.create(document=document, code="OEI-01")
    version = InstitutionalObjectiveVersion.objects.create(
        objective=identity,
        document_revision=revision,
        title="Provide integrated technology solutions",
        description="Strategic technology guideline.",
        expected_outcome="Integrated and measurable digital services.",
    )
    return identity, version


def _institutional_indicator(identity, manager, *, code="IE01") -> PerformanceIndicator:
    return PerformanceIndicator.objects.create(
        code=code,
        name="Percentage of agreed deliveries completed",
        description="Completed deliveries over agreed deliveries in the fiscal year.",
        owner=manager,
        institutional_objective=identity,
        unit_of_measure=_unit_measure(),
        management_level=IndicatorManagementLevel.STRATEGIC,
        nature=IndicatorNature.OUTCOME,
        direction=IndicatorDirection.AT_LEAST,
        target_value=TARGET_VALUE,
        periodicity=IndicatorPeriodicity.ANNUAL,
        calculation_method="Completed deliveries / agreed deliveries x 100.",
    )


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
