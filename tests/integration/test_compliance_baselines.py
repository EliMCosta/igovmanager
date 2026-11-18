from __future__ import annotations

import csv
import io
import os
from datetime import timedelta
from pathlib import Path

import pytest
from django.core.exceptions import ValidationError
from django.urls import reverse
from django.utils import timezone

from compliance.models import (
    BaselineDirectControl,
    BaselineRequirementSnapshot,
    BaselineRevision,
    BaselineState,
    ComplianceProgram,
    ComplianceReport,
    ConformityResult,
    ControlCadence,
    ControlTest,
    ExecutionMode,
    ReferenceSourceKind,
    ReportFormat,
    RequirementClass,
    ResponsibilityKind,
    SCFCatalogRelease,
    SCFControl,
    SCFDomain,
)
from compliance.services.catalog import (
    CatalogParseError,
    parse_scf_csv,
)
from compliance.services.evidence import create_evidence
from compliance.services.programs import (
    _snapshot_hash,
    activate_baseline,
    apply_baseline_defaults,
    archive_program,
    create_next_baseline,
    rebuild_baseline_controls,
)
from compliance.services.reports import build_report_snapshot
from compliance.services.workflow import (
    add_assessment_test,
    approve_assessment,
    inherited_result,
    start_campaign,
    submit_assessment,
)
from core.models import AuditEvent, Notification, Role
from tests.support import legacy_scf as catalog_service
from tests.support.client import refused_post
from tests.support.compliance import catalog_factory as _fixture_catalog_factory
from tests.support.compliance import configured_baseline as configured_baseline
from tests.support.compliance import evidence_file
from tests.support.compliance import synthetic_scf_csv as synthetic_scf_csv
from tests.support.frontend import Elements, has_control
from tests.support.legacy_scf import confirm_catalog_import, create_catalog_import, stage_catalog_import
from tests.support.paths import ARTIFACTS, REPO_ROOT
from tests.support.planning_helpers import plan_execution as plan_execution
from tests.support.procedure_helpers import approve_test as approve_test
from tests.support.procedure_helpers import prepare_procedures as prepare_procedures

catalog_factory = _fixture_catalog_factory


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("endpoint", "parameter"),
    [("domains", "release"), ("controls", "release"), ("sources", "release")],
)
def test_catalog_filters_reject_malformed_identifiers(client, user_factory, endpoint, parameter):
    client.force_login(user_factory(role=Role.VIEWER))
    response = client.get(f"/api/v1/management/compliance/{endpoint}/", {parameter: "invalid-uuid"})
    assert response.status_code == 400


@pytest.mark.django_db
def test_baseline_adoption_rejects_invalid_identifier_without_creating_revision(client, user_factory):
    manager = user_factory(role=Role.GOVERNANCE_MANAGER)
    program = ComplianceProgram.objects.create(code="ADOPT", name="Adopt catalog")
    client.force_login(manager)
    response = client.post(
        f"/api/v1/management/compliance/programs/{program.pk}/adopt/", {"release": "invalid"}
    )
    assert response.status_code == 400
    assert not program.baselines.exists()


@pytest.mark.django_db
def test_parser_supports_bom_multiline_dynamic_sources_and_hierarchy():
    parsed = parse_scf_csv(synthetic_scf_csv(bad_cadence=True))
    assert parsed.version == "2026.2"
    assert parsed.summary == {
        "controls": 2,
        "domains": 1,
        "profiles": 1,
        "external_sources": 1,
        "active_external_sources": 1,
        "external_mappings": 4,
        "profile_mappings": 2,
        "risk_mappings": 2,
        "threat_mappings": 2,
        "erl_mappings": 2,
        "warnings": 1,
    }
    assert parsed.controls[0].description == "Literal\nmultiline description"
    assert parsed.controls[1].parent_code == "GOV-01"
    assert parsed.controls[0].cadence == ControlCadence.UNSPECIFIED

    with pytest.raises(CatalogParseError, match="duplicate SCF code"):
        parse_scf_csv(synthetic_scf_csv(duplicate=True))
    with pytest.raises(CatalogParseError, match="NUL"):
        parse_scf_csv(synthetic_scf_csv() + b"\x00")
    with pytest.raises(CatalogParseError, match="Structurally invalid CSV"):
        parse_scf_csv(synthetic_scf_csv() + b'"unterminated record')


@pytest.mark.parametrize(
    "omitted_columns",
    [
        ("Risk Threat Summary",),
        ("Control Threat Summary",),
        ("Risk Threat Summary", "Control Threat Summary"),
    ],
)
def test_parser_accepts_missing_risk_and_threat_summaries(omitted_columns):
    expected = parse_scf_csv(synthetic_scf_csv())
    parsed = parse_scf_csv(synthetic_scf_csv(omit_columns=omitted_columns))

    assert parsed == expected


@pytest.mark.parametrize(
    ("summary_header", "omitted_header", "warning"),
    [
        ("Risk Threat Summary", "Control Threat Summary", "risk summary differs"),
        ("Control Threat Summary", "Risk Threat Summary", "threat summary differs"),
    ],
)
def test_parser_checks_a_present_summary_when_the_other_is_missing(summary_header, omitted_header, warning):
    content = synthetic_scf_csv(omit_columns=(omitted_header,))
    rows = list(csv.reader(io.StringIO(content.decode("utf-8-sig"), newline="")))
    rows[1][rows[0].index(summary_header)] = "unmatched reference"
    output = io.StringIO(newline="")
    csv.writer(output).writerows(rows)

    parsed = parse_scf_csv(output.getvalue().encode())

    assert len(parsed.warnings) == 1
    assert warning in parsed.warnings[0]
    assert parsed.controls[0].risk_codes == ["Risk R-01"]
    assert parsed.controls[0].threat_codes == ["Threat MT-01"]


def test_parser_still_requires_control_identity_columns():
    with pytest.raises(CatalogParseError, match="Compulsory column absent: SCF #"):
        parse_scf_csv(synthetic_scf_csv(omit_columns=("SCF #",)))


@pytest.mark.external
def test_provided_scf_2026_2_has_expected_totals():
    source = ARTIFACTS / "fixtures/scf-2026-2.csv"
    if not source.exists():
        source = Path(os.environ.get("SCF_CSV_PATH") or REPO_ROOT / "fixtures/scf.csv")
    if not source.exists():
        pytest.fail("The external SCF CSV fixture is required for this selected test.")
    parsed = parse_scf_csv(source.read_bytes())
    assert parsed.version == "2026.2"
    assert parsed.summary["controls"] == 1_534
    assert parsed.summary["domains"] == 34
    assert parsed.summary["external_sources"] == 252
    assert parsed.summary["active_external_sources"] == 249
    assert parsed.summary["external_mappings"] == 69_791


@pytest.mark.django_db
@pytest.mark.parametrize("omitted_columns", [(), ("Risk Threat Summary", "Control Threat Summary")])
def test_catalog_import_rolls_back_and_confirmation_is_idempotent(user_factory, monkeypatch, omitted_columns):
    user = user_factory(role=Role.ADMIN)
    batch = create_catalog_import(synthetic_scf_csv(omit_columns=omitted_columns), "scf.csv", user)
    batch = stage_catalog_import(batch)
    assert batch.status == "VALIDATED"
    original = catalog_service._bulk_create_catalog

    def fail_after_insert(parsed, target):
        original(parsed, target)
        raise RuntimeError("induced failure")

    monkeypatch.setattr(catalog_service, "_bulk_create_catalog", fail_after_insert)
    with pytest.raises(RuntimeError, match="induced"):
        confirm_catalog_import(batch)
    assert not SCFCatalogRelease.objects.filter(is_builtin=False).exists()
    batch.refresh_from_db()
    assert batch.status == "VALIDATED"

    monkeypatch.setattr(catalog_service, "_bulk_create_catalog", original)
    release = confirm_catalog_import(batch)
    assert release.controls.count() == 2
    assert release.reference_sources.filter(kind=ReferenceSourceKind.EXTERNAL).count() == 1
    for control in release.controls.all():
        assert list(control.risk_references.values_list("code", flat=True)) == ["Risk R-01"]
        assert list(control.threat_references.values_list("code", flat=True)) == ["Threat MT-01"]
    assert confirm_catalog_import(batch).pk == release.pk
    assert AuditEvent.objects.filter(action="SCF_CATALOG_IMPORTED").count() == 1


@pytest.mark.django_db
def test_mcr_precedes_dsr_and_all_origins_are_preserved(catalog_factory, user_factory):
    release, control, source = catalog_factory()
    manager = user_factory(role=Role.GOVERNANCE_MANAGER)
    program = ComplianceProgram.objects.create(code="INST", name="Institutional")
    baseline = BaselineRevision.objects.create(
        program=program, release=release, revision=1, created_by=manager
    )
    selected_source = BaselineRequirementSnapshot.objects.create(
        baseline=baseline,
        source_type="SCF_SOURCE",
        classification=RequirementClass.DSR,
        title=source.name,
        reference=source.key,
        description=source.raw_header,
        content_hash="1" * 64,
    )
    selected_source.controls.add(control)
    obligation = BaselineRequirementSnapshot.objects.create(
        baseline=baseline,
        source_type="LOCAL",
        classification=RequirementClass.MCR,
        title="Obligation",
        reference="Law 1",
        description="Mandatory",
        content_hash="2" * 64,
    )
    obligation.controls.add(control)
    BaselineDirectControl.objects.create(baseline=baseline, control=control, rationale="Choice")

    [item] = rebuild_baseline_controls(baseline)
    assert item.classification == RequirementClass.MCR
    assert {origin["type"] for origin in item.origins} == {
        "SCF_SOURCE",
        "LOCAL",
        "DIRECT",
    }


@pytest.mark.django_db
def test_baseline_activation_validates_configuration_and_becomes_immutable(catalog_factory, user_factory):
    release, control, _ = catalog_factory()
    manager = user_factory(role=Role.GOVERNANCE_MANAGER)
    program = ComplianceProgram.objects.create(code="INST", name="Institutional")
    baseline = BaselineRevision.objects.create(
        program=program, release=release, revision=1, created_by=manager
    )
    BaselineDirectControl.objects.create(baseline=baseline, control=control)
    obligation = BaselineRequirementSnapshot.objects.create(
        baseline=baseline,
        source_type="LOCAL",
        classification=RequirementClass.MCR,
        title="Obligation",
        reference="Law",
        description="Test",
        content_hash="3" * 64,
    )
    obligation.controls.add(control)
    rebuild_baseline_controls(baseline)
    with pytest.raises(ValidationError, match="Define the controller"):
        activate_baseline(baseline, manager)
    item = baseline.controls.get()
    item.owner = manager
    item.target_maturity = 4
    item.cadence = ControlCadence.ANNUAL
    item.save()
    plan_execution(baseline=baseline)
    activate_baseline(baseline, manager)
    baseline.refresh_from_db()
    assert baseline.state == BaselineState.ACTIVE
    assert baseline.snapshot_hash
    baseline.notes = "attempt"
    with pytest.raises(ValidationError, match="immutable"):
        baseline.save()
    item.local_title = "Improper change"
    with pytest.raises(ValidationError, match="unchangeable"):
        item.save()
    ControlTest.objects.create(
        program_control=item,
        name="Reusable test",
        objective="Validate",
        procedure="Inspect",
        expected_result="Sufficient evidence",
        default_executor=manager,
    )
    next_baseline, warnings = create_next_baseline(program, release, manager)
    # Only the reminder that carried-over tests are reviewed again: nothing was skipped.
    assert [warning for warning in warnings if "Procedures requiring independent review" not in warning] == []
    copied_test = next_baseline.controls.get().tests.get()
    assert copied_test.name == "Reusable test"
    assert copied_test.default_executor == manager
    with pytest.raises(ValidationError, match="cannot be deleted"):
        item.delete()
    with pytest.raises(ValidationError, match="immutable"):
        obligation.controls.clear()


@pytest.mark.django_db
def test_preparation_guides_the_first_blocker_until_activation(client, catalog_factory, user_factory):
    release, control, _ = catalog_factory()
    manager = user_factory(role=Role.GOVERNANCE_MANAGER)
    program = ComplianceProgram.objects.create(code="GUIDED", name="Guided preparation")
    baseline, _ = create_next_baseline(program, release, manager)
    detail = reverse("compliance:baseline-detail", args=[baseline.pk])
    program_url = reverse("compliance:program-detail", args=[program.pk])
    client.force_login(manager)
    step = client.get(detail).context["preparation_step"]
    assert step["url"] == detail + "#baseline-direct"
    assert "planning" in step["after"].lower()

    BaselineDirectControl.objects.create(
        baseline=baseline, control=control, rationale="Selected for this cycle"
    )
    rebuild_baseline_controls(baseline)
    assert client.get(detail).context["preparation_step"]["label"] == "Responsible parties"
    apply_baseline_defaults(
        baseline, manager, owner=manager, target_maturity=3, execution_mode="LOCAL", cadence="ANNUAL"
    )

    page = client.get(detail)
    assert page.context["preparation_step"]["responsible"] == "Planning manager"
    assert page.context["preparation_step"]["url"]
    assert (
        page.context["preparation_step"]["after"]
        == "Resolving this item makes the revision ready to activate."
    )
    assert not page.context["baseline_ready"]
    plan_execution(baseline=baseline)
    page = client.get(detail)
    assert page.context["preparation_step"]["label"] == "Ready to activate"
    assert page.context["baseline_ready"]
    activate_baseline(baseline, manager)
    page = client.get(program_url)
    assert [action["code"] for action in page.context["journey"]["actions"]].count("assess") == 1
    assert has_control(page.text, "New campaign", tag="a")
    assert not has_control(page.text, "Assess now", tag="a")


@pytest.mark.django_db
def test_control_configuration_reopens_with_saved_default_reviewer(
    client, catalog_factory, user_factory, unit, other_unit
):
    manager = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    reviewer = user_factory(role=Role.COMPLIANCE_MANAGER, unit=unit)
    replacement = user_factory(role=Role.COMPLIANCE_MANAGER, unit=unit)
    outsider = user_factory(role=Role.COMPLIANCE_MANAGER, unit=other_unit)
    release, control, _ = catalog_factory()
    program = ComplianceProgram.objects.create(code="REVIEWER", name="Reviewer assignment", unit=unit)
    _, item = configured_baseline(program, release, control, manager)
    url = reverse("compliance:program-control-edit", args=[item.pk])
    client.force_login(manager)
    data = {
        "owner": manager.pk,
        "target_maturity": item.target_maturity,
        "cadence": item.cadence,
        "execution_mode": item.execution_mode,
        "default_reviewer": reviewer.pk,
    }

    assert client.post(url, data).status_code == 302
    item.refresh_from_db()
    assert item.default_reviewer_id == reviewer.pk

    response = client.get(url)
    assert response.status_code == 200
    assert response.context["form"]["default_reviewer"].value() == reviewer.pk
    assert set(response.context["form"].fields["default_reviewer"].queryset) == {reviewer, replacement}
    assert client.post(url, data).status_code == 302

    reviewer.is_active = False
    reviewer.save(update_fields=["is_active"])
    response = client.get(url)
    assert response.status_code == 200
    field = response.context["form"]["default_reviewer"]
    assert field.value() == reviewer.pk
    assert set(field.field.queryset) == {reviewer, replacement}

    for invalid in (reviewer, outsider):
        response = client.post(url, {**data, "default_reviewer": invalid.pk})
        assert response.status_code == 200
        assert "default_reviewer" in response.context["form"].errors
        item.refresh_from_db()
        assert item.default_reviewer_id == reviewer.pk

    assert client.post(url, {**data, "default_reviewer": replacement.pk}).status_code == 302
    item.refresh_from_db()
    assert item.default_reviewer_id == replacement.pk
    assert client.get(url).context["form"]["default_reviewer"].value() == replacement.pk

    assert client.post(url, {**data, "default_reviewer": ""}).status_code == 302
    item.refresh_from_db()
    assert item.default_reviewer_id is None


@pytest.mark.django_db
def test_next_baseline_clears_ineligible_owner_and_reviewer(catalog_factory, user_factory):
    release, control, _ = catalog_factory()
    owner = user_factory(role=Role.GOVERNANCE_MANAGER)
    reviewer = user_factory(role=Role.COMPLIANCE_MANAGER)
    manager = user_factory(role=Role.GOVERNANCE_MANAGER)
    program = ComplianceProgram.objects.create(code="ASSIGNEES", name="Assignee turnover")
    baseline, item = configured_baseline(program, release, control, owner)
    original_hash = _snapshot_hash([item])
    item.default_reviewer = reviewer
    item.save()
    plan_execution(baseline=baseline)
    activated = activate_baseline(baseline, manager)
    assert activated.snapshot_hash != original_hash
    item.default_reviewer = None
    assert _snapshot_hash([item]) == original_hash

    for person in (owner, reviewer):
        person.is_active = False
        person.save(update_fields=["is_active"])
    draft, warnings = create_next_baseline(program, release, manager)
    copied = draft.controls.get()
    assert copied.owner_id is None
    assert copied.default_reviewer_id is None
    assert any("Responsible for" in warning for warning in warnings)
    assert any("Default assurance reviewer for" in warning for warning in warnings)


@pytest.mark.django_db
def test_baseline_defaults_rechecks_state_before_bulk_update(
    client,
    catalog_factory,
    user_factory,
    monkeypatch,
):
    release, control, _ = catalog_factory()
    original_owner = user_factory(role=Role.GOVERNANCE_MANAGER)
    replacement_owner = user_factory(role=Role.GOVERNANCE_MANAGER)
    program = ComplianceProgram.objects.create(code="DEFAULTS-LOCK", name="Defaults lock")
    baseline, item = configured_baseline(program, release, control, original_owner)

    class RacingDefaultsForm:
        def __init__(self, *args, **kwargs):
            self.cleaned_data = {
                "owner": replacement_owner,
                "target_maturity": 5,
                "execution_mode": ExecutionMode.CENTRAL,
                "cadence": ControlCadence.ANNUAL,
                "only_unset": False,
                "domains": [],
            }

        def is_valid(self):
            BaselineRevision.objects.filter(pk=baseline.pk).update(state=BaselineState.ACTIVE)
            return True

    monkeypatch.setattr("compliance.views.BaselineDefaultsForm", RacingDefaultsForm)
    client.force_login(original_owner)

    response = client.post(reverse("compliance:baseline-defaults", args=[baseline.pk]), {"confirm": "1"})

    assert refused_post(response)
    item.refresh_from_db()
    assert item.owner_id == original_owner.pk
    assert item.target_maturity == 3
    assert item.execution_mode == ExecutionMode.LOCAL


@pytest.mark.django_db
def test_apply_baseline_defaults_only_unset_and_domain_scope_and_accountable_reassignment(
    catalog_factory, user_factory
):
    release, control, _ = catalog_factory()
    other_domain = SCFDomain.objects.create(release=release, code="RSK", name="Risks", sort_order=2)
    other_control = SCFControl.objects.create(
        release=release,
        domain=other_domain,
        code="RSK-01",
        source_domain_name="Risk",
        title="Risk",
        description="Description",
        cadence=ControlCadence.ANNUAL,
        source_cadence="Annual",
        question="Is it implemented?",
        weight=5,
        content_hash="f" * 64,
    )
    owner_a = user_factory(role=Role.GOVERNANCE_MANAGER)
    owner_b = user_factory(role=Role.GOVERNANCE_MANAGER)
    program = ComplianceProgram.objects.create(code="DEFAULTS-SCOPE", name="Defaults scope")
    baseline, configured_item = configured_baseline(program, release, control, owner_a)
    BaselineDirectControl.objects.create(baseline=baseline, control=other_control, rationale="DSR")
    rebuild_baseline_controls(baseline)
    unset_item = baseline.controls.get(control=other_control)
    assert unset_item.owner_id is None

    changed = apply_baseline_defaults(
        baseline,
        owner_a,
        owner=owner_b,
        target_maturity=4,
        execution_mode=ExecutionMode.LOCAL,
        cadence=None,
        only_unset=True,
        domain_ids=[other_domain.pk],
    )

    assert changed == 1
    configured_item.refresh_from_db()
    unset_item.refresh_from_db()
    # Already-set control, outside the domain scope, untouched.
    assert configured_item.owner_id == owner_a.pk
    assert configured_item.target_maturity == 3
    assert (
        configured_item.responsibilities.get(responsibility=ResponsibilityKind.ACCOUNTABLE).user_id
        == owner_a.pk
    )
    # Unset control inside the domain scope received the defaults, including a
    # freshly created Accountable assignment (owner was actually applied here).
    assert unset_item.owner_id == owner_b.pk
    assert unset_item.target_maturity == 4
    assert (
        unset_item.responsibilities.get(responsibility=ResponsibilityKind.ACCOUNTABLE).user_id == owner_b.pk
    )


@pytest.mark.django_db
def test_apply_baseline_defaults_skips_execution_mode_on_inherited_central_controls_and_reassigns_accountable(
    catalog_factory, user_factory, unit
):
    release, control, _ = catalog_factory()
    executor = user_factory(role=Role.GOVERNANCE_MANAGER)
    institutional = ComplianceProgram.objects.create(code="INST-DEFAULTS", name="Institutional")
    parent_baseline, _ = configured_baseline(
        institutional, release, control, executor, mode=ExecutionMode.CENTRAL
    )
    prepare_procedures(institutional)

    unit_program = ComplianceProgram.objects.create(code="UNIT-DEFAULTS", name="Unit", unit=unit)
    unit_baseline = BaselineRevision.objects.create(
        program=unit_program,
        release=release,
        parent_revision=parent_baseline,
        revision=1,
        created_by=executor,
    )
    rebuild_baseline_controls(unit_baseline)
    inherited_item = unit_baseline.controls.get(control=control)
    assert inherited_item.inherited is True
    assert inherited_item.execution_mode == ExecutionMode.CENTRAL
    original_owner_id = inherited_item.owner_id

    new_owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    changed = apply_baseline_defaults(
        unit_baseline,
        executor,
        owner=new_owner,
        target_maturity=4,
        execution_mode=ExecutionMode.LOCAL,
        cadence=None,
        only_unset=False,
        domain_ids=None,
    )

    assert changed == 1
    inherited_item.refresh_from_db()
    # execution_mode is left alone: it stays inherited from the CENTRAL parent.
    assert inherited_item.execution_mode == ExecutionMode.CENTRAL
    assert inherited_item.target_maturity == 4
    assert inherited_item.owner_id == new_owner.pk
    assert original_owner_id != new_owner.pk
    accountable = inherited_item.responsibilities.filter(responsibility=ResponsibilityKind.ACCOUNTABLE)
    assert accountable.count() == 1
    assert accountable.get().user_id == new_owner.pk


@pytest.mark.django_db
@pytest.mark.locale("en")
def test_baseline_add_validation_error_keeps_the_form_open_with_the_reason(
    client, catalog_factory, user_factory
):
    release, control, _ = catalog_factory()
    owner = user_factory(role=Role.GOVERNANCE_MANAGER)
    manager = user_factory(role=Role.GOVERNANCE_MANAGER)
    program = ComplianceProgram.objects.create(code="VALIDATION-RETURN", name="Validation return")
    baseline, item = configured_baseline(program, release, control, owner)
    values = {
        field.attname: getattr(control, field.attname)
        for field in control._meta.concrete_fields
        if field.name not in {"id", "created_at", "updated_at"}
    }
    values.update(code="GOV-02", content_hash="f" * 64)
    second_control = SCFControl.objects.create(**values)
    owner.is_active = False
    owner.save(update_fields=["is_active"])
    client.force_login(manager)
    response = client.post(
        reverse("compliance:baseline-add-direct", args=[baseline.pk]),
        {"control": str(second_control.pk), "rationale": "Additional control"},
    )
    assert response.status_code == 200
    assert b"The operational manager shall be active." in response.content
    form = response.context["direct_form"]
    assert form.non_field_errors()
    assert form["rationale"].value() == "Additional control"
    details = {attrs.get("id"): attrs for tag, attrs in Elements(response.text).elements if tag == "details"}
    assert "open" in details["baseline-direct"]
    assert not baseline.direct_controls.filter(control=second_control).exists()
    assert baseline.controls.get().pk == item.pk


@pytest.mark.django_db
def test_baseline_defaults_view_requires_confirmation_before_applying(client, catalog_factory, user_factory):
    release, control, _ = catalog_factory()
    owner = user_factory(role=Role.GOVERNANCE_MANAGER)
    new_owner = user_factory(role=Role.GOVERNANCE_MANAGER)
    program = ComplianceProgram.objects.create(code="DEFAULTS-CONFIRM", name="Defaults confirm")
    baseline, item = configured_baseline(program, release, control, owner)
    client.force_login(owner)

    payload = {
        "owner": str(new_owner.pk),
        "target_maturity": "4",
        "execution_mode": ExecutionMode.LOCAL,
        "cadence": "",
    }
    response = client.post(reverse("compliance:baseline-defaults", args=[baseline.pk]), payload)
    assert response.status_code == 200
    from django.utils.translation import ngettext

    expected_preview = ngettext(
        "This will change %(count)s control.", "This will change %(count)s controls.", 1
    ) % {"count": 1}
    assert expected_preview in response.content.decode()
    item.refresh_from_db()
    assert item.owner_id == owner.pk  # preview only: nothing applied yet

    response = client.post(
        reverse("compliance:baseline-defaults", args=[baseline.pk]), {**payload, "confirm": "1"}
    )
    assert response.status_code == 302
    item.refresh_from_db()
    assert item.owner_id == new_owner.pk
    assert item.target_maturity == 4


def test_baseline_defaults_form_keeps_the_mode_and_fills_only_unset_fields_by_default():
    from compliance.forms import BaselineDefaultsForm

    form = BaselineDefaultsForm()
    assert form.fields["only_unset"].initial is True
    assert form.fields["execution_mode"].required is False
    assert form.fields["execution_mode"].choices[0][0] == ""


@pytest.mark.django_db
def test_apply_baseline_defaults_keeps_the_execution_mode_when_blank_or_only_unset(
    catalog_factory, user_factory
):
    release, control, _ = catalog_factory()
    owner = user_factory(role=Role.GOVERNANCE_MANAGER)
    program = ComplianceProgram.objects.create(code="DEFAULTS-MODE", name="Defaults mode")
    baseline, item = configured_baseline(program, release, control, owner)

    for options in (
        {"execution_mode": ExecutionMode.CENTRAL, "only_unset": True},
        {"execution_mode": None},
    ):
        apply_baseline_defaults(baseline, owner, owner=owner, target_maturity=3, cadence=None, **options)
        item.refresh_from_db()
        assert item.execution_mode == ExecutionMode.LOCAL


@pytest.mark.django_db
def test_baseline_defaults_preview_lists_each_change_before_applying(client, catalog_factory, user_factory):
    from core.forms import person_label

    release, control, _ = catalog_factory()
    owner = user_factory(role=Role.GOVERNANCE_MANAGER)
    new_owner = user_factory(role=Role.GOVERNANCE_MANAGER)
    program = ComplianceProgram.objects.create(code="DEFAULTS-PREVIEW", name="Defaults preview")
    baseline, item = configured_baseline(program, release, control, owner)
    client.force_login(owner)
    url = reverse("compliance:baseline-defaults", args=[baseline.pk])

    response = client.post(
        url,
        {
            "owner": str(new_owner.pk),
            "target_maturity": "3",
            "execution_mode": ExecutionMode.CENTRAL,
            "cadence": "",
        },
    )

    assert response.context["changes"] == [
        (control.code, "Owner", person_label(owner), person_label(new_owner)),
        (control.code, "Execution mode", "Local", "Central"),
    ]
    assert person_label(new_owner) in response.content.decode()

    unchanged = client.post(
        url,
        {"owner": str(new_owner.pk), "target_maturity": "3", "execution_mode": "", "only_unset": "on"},
    )
    assert unchanged.context["changes"] == []
    assert "No control matches the chosen options" in unchanged.content.decode()
    item.refresh_from_db()
    assert (item.owner_id, item.execution_mode) == (owner.pk, ExecutionMode.LOCAL)


@pytest.mark.django_db
def test_baseline_defaults_warns_when_a_mode_is_ignored_by_only_unset(client, catalog_factory, user_factory):
    release, control, _ = catalog_factory()
    owner = user_factory(role=Role.GOVERNANCE_MANAGER)
    program = ComplianceProgram.objects.create(code="DEFAULTS-WARN", name="Defaults warn")
    baseline, item = configured_baseline(program, release, control, owner)
    client.force_login(owner)
    url = reverse("compliance:baseline-defaults", args=[baseline.pk])
    payload = {
        "owner": str(owner.pk),
        "target_maturity": "3",
        "execution_mode": ExecutionMode.CENTRAL,
        "only_unset": "on",
    }
    from django.utils.translation import gettext

    warning = gettext("Execution mode not applied: “Only fill fields that are still unset” is checked.")

    preview = client.post(url, payload)
    assert preview.status_code == 200
    assert warning in preview.text
    assert client.post(url, {**payload, "confirm": "1"}).status_code == 302
    item.refresh_from_db()
    assert item.execution_mode == ExecutionMode.LOCAL
    assert warning not in client.post(url, {**payload, "only_unset": ""}).text


@pytest.mark.django_db
def test_explicit_unit_adoption_and_central_result_inheritance(client, catalog_factory, user_factory, unit):
    release, control, _ = catalog_factory()
    executor = user_factory(role=Role.GOVERNANCE_MANAGER)
    second_line = user_factory(role=Role.COMPLIANCE_MANAGER)
    institutional = ComplianceProgram.objects.create(code="INST", name="Institutional")
    parent_baseline, parent_item = configured_baseline(
        institutional, release, control, executor, mode=ExecutionMode.CENTRAL
    )
    plan_execution(baseline=parent_baseline)
    activate_baseline(parent_baseline, executor)
    prepare_procedures(institutional)
    campaign = start_campaign(
        program=institutional,
        name="Central",
        starts_on=timezone.localdate(),
        due_date=timezone.localdate() + timedelta(days=10),
        actor=executor,
        reviewer=second_line,
    )
    assessment = campaign.assessments.get()
    test = ControlTest.objects.create(
        program_control=parent_item,
        name="Institutional test",
        objective="Standardize the verification",
        procedure="Review the policy",
        expected_result="Policy approved",
    )
    approve_test(test)
    assessment.test_runs.update(result="PASS")
    run = add_assessment_test(assessment, executor, test.pk)
    run.result = "PASS"
    run.save()
    assessment.result = ConformityResult.CONFORMS
    assessment.actual_maturity = 3
    assessment.save()
    create_evidence(
        actor=executor,
        program=institutional,
        assessment=assessment,
        title="Restricted policy",
        upload=evidence_file("https://example.org/restricted-policy"),
    )
    shared_evidence = create_evidence(
        actor=executor,
        program=institutional,
        assessment=assessment,
        title="Shared policy",
        upload=evidence_file("https://example.org/shared-policy"),
        shared=True,
    )
    submit_assessment(assessment, executor)
    approve_assessment(assessment, second_line)
    submitted = Notification.objects.filter(dedup_key__startswith=f"compliance-submitted:{assessment.pk}:")
    assert submitted.exists() and not submitted.filter(read_at=None).exists()

    unit_manager = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    child = ComplianceProgram.objects.create(code="LOCAL", name="Unit", unit=unit, parent=institutional)
    child_baseline, warnings = create_next_baseline(
        child, release, unit_manager, parent_revision=parent_baseline
    )
    assert [warning for warning in warnings if "Procedures requiring independent review" not in warning] == []
    child_item = child_baseline.controls.get()
    assert child_item.inherited and child_item.execution_mode == ExecutionMode.CENTRAL
    assert child_item.tests.filter(name="Institutional test").exists()
    plan_execution(baseline=child_baseline)
    activate_baseline(child_baseline, unit_manager)
    child.refresh_from_db()
    assert inherited_result(child_item).pk == assessment.pk
    assert child.baseline_outdated is False
    report = ComplianceReport.objects.create(
        program=child,
        format=ReportFormat.CSV,
        requested_by=unit_manager,
    )
    snapshot = build_report_snapshot(report)
    assert snapshot["results"][0]["assessment_id"] == str(assessment.pk)
    assert snapshot["results"][0]["inherited"] is True
    assert [item["sha256"] for item in snapshot["evidence_manifest"]] == [shared_evidence.sha256]
    client.force_login(unit_manager)
    response = client.get(
        reverse("compliance:effective-control-list"),
        {"result": ConformityResult.CONFORMS},
    )
    assert response.status_code == 200
    assert response.context["total"] == 1
    row = response.context["page"].object_list[0]
    assert row["program_control"] == child_item
    assert row["assessment"] == assessment
    assert row["inherited_assessment"] is True
    assert response.context["posture"]["coverage"] == 100


@pytest.mark.django_db
def test_direct_control_uses_search_picker_and_preserves_singular_post_field(catalog_factory, user_factory):
    from django.template.loader import render_to_string

    from compliance.forms import DirectControlForm

    release, control, _ = catalog_factory()
    manager = user_factory(role=Role.GOVERNANCE_MANAGER)
    program = ComplianceProgram.objects.create(code="PICKER", name="Program")
    baseline = BaselineRevision.objects.create(
        program=program, release=release, revision=1, created_by=manager
    )
    form = DirectControlForm(
        data={"control": str(control.pk), "rationale": "Justification"}, baseline=baseline
    )
    assert form.is_valid(), form.errors
    body = render_to_string("management/_form_field.html", {"form": form, "field": form["control"]})
    assert "data-control-picker" in body
    assert 'data-multiple="false"' in body
    assert f'name="control" value="{control.pk}"' in body
    assert "<select" not in body


@pytest.mark.django_db
def test_unit_draft_stranded_by_a_replaced_parent_can_be_discarded(
    client, catalog_factory, user_factory, unit
):
    from compliance.services.programs import discard_baseline
    from compliance.services.workflow import request_exception

    release, control, _ = catalog_factory()
    manager = user_factory(role=Role.GOVERNANCE_MANAGER)
    institutional = ComplianceProgram.objects.create(code="INST", name="Institutional")
    first, _ = configured_baseline(institutional, release, control, manager)
    plan_execution(baseline=first)
    activate_baseline(first, manager)
    unit_manager = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    child = ComplianceProgram.objects.create(code="LOCAL", name="Unit", unit=unit, parent=institutional)
    stranded, _ = create_next_baseline(child, release, unit_manager, parent_revision=first)
    second, _ = create_next_baseline(institutional, release, manager)
    plan_execution(baseline=second)
    activate_baseline(second, manager)

    with pytest.raises(ValidationError, match="needs to be active"):
        activate_baseline(stranded, unit_manager)
    with pytest.raises(ValidationError):
        request_exception(
            first.controls.get(),
            manager,
            justification="Old revision",
            compensating_controls="None",
            valid_until=timezone.localdate() + timedelta(days=30),
        )
    client.force_login(unit_manager)
    client.post(reverse("compliance:baseline-discard", args=[stranded.pk]))
    stranded.refresh_from_db()
    assert stranded.state == BaselineState.SUPERSEDED and stranded.activated_at is None
    with pytest.raises(ValidationError):
        discard_baseline(stranded, unit_manager)
    with pytest.raises(ValidationError, match="needs to be active"):
        create_next_baseline(child, release, unit_manager, parent_revision=first)
    fresh, _ = create_next_baseline(child, release, unit_manager, parent_revision=second)
    assert fresh.state == BaselineState.DRAFT


@pytest.mark.postgres
@pytest.mark.django_db(transaction=True)
def test_discard_baseline_opens_its_own_program_write_transaction(catalog_factory, user_factory):
    from compliance.lifecycle import ProgramArchived
    from compliance.services.programs import discard_baseline

    manager = user_factory(role=Role.GOVERNANCE_MANAGER)
    release, _, _ = catalog_factory()
    program = ComplianceProgram.objects.create(code="DISCARD-BOUNDARY", name="Discard boundary")
    baseline = BaselineRevision.objects.create(
        program=program, release=release, revision=1, created_by=manager
    )
    discarded = discard_baseline(baseline, manager)
    assert discarded.state == BaselineState.SUPERSEDED
    baseline.refresh_from_db()
    assert baseline.state == BaselineState.SUPERSEDED

    draft = BaselineRevision.objects.create(program=program, release=release, revision=2, created_by=manager)
    archive_program(program, manager, reason="Preserve the remaining draft")
    with pytest.raises(ProgramArchived):
        discard_baseline(draft, manager)
    draft.refresh_from_db()
    assert draft.state == BaselineState.DRAFT


@pytest.mark.postgres
@pytest.mark.django_db(transaction=True)
def test_draft_control_writes_take_the_audit_lock_before_the_row(catalog_factory, user_factory, unit):
    from compliance.services.workflow import request_exception
    from tests.support.lock_order import AUDIT_LOCK, advisory_lock_before_rows

    # Approvals and removals move next_due on draft rows while already holding the audit lock.
    release, control, _ = catalog_factory()
    manager = user_factory(role=Role.GOVERNANCE_MANAGER)
    institutional = ComplianceProgram.objects.create(code="LOCKS", name="Lock order")
    parent, _ = configured_baseline(institutional, release, control, manager)
    plan_execution(baseline=parent)
    activate_baseline(parent, manager)
    # Exceptions apply to inherited controls, so the draft belongs to a unit program.
    unit_manager = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    child = ComplianceProgram.objects.create(code="LOCKS-U", name="Unit", unit=unit, parent=institutional)
    baseline, _ = create_next_baseline(child, release, unit_manager, parent_revision=parent)
    item = baseline.controls.get()
    with advisory_lock_before_rows("compliance_programcontrol", AUDIT_LOCK):
        item.local_title = "Local wording"
        item.save()
    with advisory_lock_before_rows("compliance_programcontrol", AUDIT_LOCK):
        request_exception(
            item,
            unit_manager,
            justification="Pending replacement",
            compensating_controls="Manual review",
            valid_until=timezone.localdate() + timedelta(days=30),
        )


@pytest.mark.django_db
def test_program_form_and_page_offer_only_what_the_revision_rules_accept(
    client, catalog_factory, user_factory
):
    from compliance.forms import ProgramForm
    from compliance.models import ProgramStatus

    release, control, _ = catalog_factory()
    manager = user_factory(role=Role.GOVERNANCE_MANAGER)
    active = ComplianceProgram.objects.create(code="ACT", name="Active")
    baseline, _ = configured_baseline(active, release, control, manager)
    plan_execution(baseline=baseline)
    activate_baseline(baseline, manager)
    ComplianceProgram.objects.create(code="DRF", name="Draft without active revision")
    archived = ComplianceProgram.objects.create(code="ARC", name="Archived")
    retired, _ = configured_baseline(archived, release, control, manager)
    plan_execution(baseline=retired)
    activate_baseline(retired, manager)
    ComplianceProgram.objects.filter(pk=archived.pk).update(status=ProgramStatus.ARCHIVED)
    assert list(ProgramForm().fields["parent"].queryset) == [active]

    create_next_baseline(active, release, manager)
    client.force_login(manager)
    page = client.get(reverse("compliance:program-detail", args=[active.pk])).text
    assert reverse("compliance:baseline-create", args=[active.pk]) not in page
    assert "Continue preparation" in page


@pytest.mark.postgres
@pytest.mark.django_db(transaction=True)
def test_archive_and_next_baseline_take_the_task_graph_lock_first(catalog_factory, user_factory):
    from tests.support.lock_order import GRAPH_LOCK, advisory_lock_before_rows, graph_before_audit

    # The daily workflow job is graph first; these lock the program row, then write audited rows.
    release, control, _ = catalog_factory()
    manager = user_factory(role=Role.GOVERNANCE_MANAGER)
    program = ComplianceProgram.objects.create(code="LOCK-G", name="Graph first")
    with advisory_lock_before_rows("compliance_complianceprogram", GRAPH_LOCK), graph_before_audit():
        create_next_baseline(program, release, manager)
    with advisory_lock_before_rows("compliance_complianceprogram", GRAPH_LOCK), graph_before_audit():
        archive_program(program, manager, reason="Replaced.")
