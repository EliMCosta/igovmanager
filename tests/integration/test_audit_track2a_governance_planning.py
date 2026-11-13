from __future__ import annotations

import warnings
from datetime import date, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.core.exceptions import ValidationError
from django.core.paginator import UnorderedObjectListWarning
from django.db import IntegrityError
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient

from compliance.models import SCFCatalogRelease, SCFControl, SCFDomain
from core.access_control import granular_codes_for_capability
from core.models import AccessRole, Capability, CapabilityCode, OrganizationUnit, Role, RoleAssignment
from core.permissions import MANAGEMENT_UNIT_SCOPE_ATTR
from governance import models as m
from governance.forms import (
    DirectFinancialEntryForm,
    FinancialForecastForm,
    InstitutionalIndicatorTargetForm,
)
from governance.planning_value_models import PlanningDemand, PlanningStrategicReference
from governance.serializers import (
    PlanningGuidingDocumentSerializer,
    PlanningStrategicReferenceSerializer,
    PublicationSerializer,
)
from governance.services import planning_access, planning_solutions
from governance.services.guiding_documents import (
    approve_revision as approve_guiding_revision,
)
from governance.services.guiding_documents import (
    save_revision_source,
)
from governance.services.guiding_documents import (
    submit_revision as submit_guiding_revision,
)
from governance.services.planning import create_monitoring_periods, open_need_campaign, submit_plan_revision
from governance.services.publication import approve as approve_publication
from governance.services.publication import prepare_draft, submit_for_review, withdraw
from tests.support.client import refused_post
from tests.support.planning import (
    _approve_plan,
    _approved_foundation,
    _cycle,
    _decision,
    _future_year,
    _revision,
    _strategic_content,
    _tactical_plan,
)


def _api_errors(response):
    if isinstance(response.data, dict) and "error" in response.data:
        return response.data["error"].get("detail", response.data["error"])
    return response.data


def _draft_foundation(cycle, creator, *, state=m.PlanningFoundationState.PREPARATION_DRAFT):
    today = timezone.localdate()
    extra = {}
    if state != m.PlanningFoundationState.PREPARATION_DRAFT:
        extra = {
            "previous_plan_results": "Previous plan results.",
            "ict_organization": "ICT organization summary.",
            "execution_capacity": "Execution capacity summary.",
        }
    return m.PlanningFoundationRevision.objects.create(
        cycle=cycle,
        revision=1,
        state=state,
        methodology="Methodology.",
        organizational_strategies="Organizational strategies.",
        work_plan="Work plan.",
        work_start=today,
        work_end=today + timedelta(days=30),
        created_by=creator,
        **extra,
    )


def _scf_control():
    release = SCFCatalogRelease.objects.first()
    if release is None:
        release = SCFCatalogRelease.objects.create(
            version="2025.4",
            source_hash="a" * 64,
            is_builtin=True,
            source_name="SCF",
            summary={},
        )
    control = SCFControl.objects.filter(release=release).first()
    if control is None:
        domain, _ = SCFDomain.objects.get_or_create(
            release=release,
            code="GOV",
            defaults={"name": "Governance", "sort_order": 1},
        )
        control = SCFControl.objects.create(
            release=release,
            domain=domain,
            code="GOV-01",
            source_domain_name="Governance",
            title="Governance control",
            description="Establish cybersecurity and data governance.",
            weight=5,
            content_hash="b" * 64,
        )
    return release, control


def _approved_guiding_document(
    code: str,
    author,
    reviewer,
    *,
    kind=m.GuidingDocumentKind.INSTITUTIONAL_PLAN,
    unit=None,
    visibility="INTERNAL",
):
    today = timezone.localdate()
    body = m.GovernanceBody.objects.create(
        code=f"BODY-{code}",
        name=f"Body {code}",
        unit=unit,
        mandate="Deliberate guiding instruments.",
        chair=author,
    )
    document = m.GuidingDocument.objects.create(
        code=code,
        kind=kind,
        unit=unit,
        owner=author,
        visibility=visibility,
    )
    extra = {}
    mapped_control = None
    if kind == m.GuidingDocumentKind.POLICY:
        release, mapped_control = _scf_control()
        extra["catalog_release"] = release
    revision = m.GuidingDocumentRevision.objects.create(
        document=document,
        revision=1,
        title=f"Doc {code}",
        summary="Approved guiding document.",
        issuer="Board",
        reference=f"REF-{code}",
        jurisdiction="Unit" if unit else "Institutional",
        approval_body=body,
        published_on=today,
        effective_from=today,
        effective_to=_future_year(today, 4),
        next_review=_future_year(today, 1),
        source_kind=m.GuidingDocumentSourceKind.LINK,
        url=f"https://example.invalid/{code.lower()}",
        created_by=author,
        **extra,
    )
    save_revision_source(revision, url=revision.url)
    if kind == m.GuidingDocumentKind.INSTITUTIONAL_PLAN:
        oei = m.InstitutionalObjective.objects.create(document=document, code=f"OEI-{code}")
        m.InstitutionalObjectiveVersion.objects.create(
            objective=oei,
            document_revision=revision,
            title=f"Objective {code}",
            description="Objective description.",
            expected_outcome="Expected outcome.",
        )
    elif mapped_control is not None:
        revision.controls.add(mapped_control)
    submit_guiding_revision(revision, author, reviewer)
    approve_guiding_revision(revision, reviewer)
    document.refresh_from_db()
    revision.refresh_from_db()
    return document, revision


def _make_indicator(
    code: str,
    owner,
    *,
    unit=None,
    institutional_objective=None,
    level="STRATEGIC",
    periodicity=None,
):
    uom = m.ReferenceValue.objects.get(kind=m.ReferenceValueKind.INDICATOR_UNIT, code="PERCENT")
    extra = {}
    if institutional_objective is None:
        extra["service"], _ = m.Service.objects.get_or_create(
            name=f"Indicator Service {code}",
            unit=unit,
            defaults={"service_type": m.ServiceType.BUSINESS, "description": "Indicator subject."},
        )
    return m.PerformanceIndicator.objects.create(
        code=code,
        name=f"Indicator {code}",
        description="Indicator description.",
        calculation_method="SECRET-FORMULA-" + code,
        unit=unit,
        institutional_objective=institutional_objective,
        owner=owner,
        unit_of_measure=uom,
        nature=m.IndicatorNature.OUTCOME,
        management_level=level,
        direction=m.IndicatorDirection.AT_LEAST,
        periodicity=periodicity
        or (m.IndicatorPeriodicity.QUARTERLY if level != "STRATEGIC" else m.IndicatorPeriodicity.ANNUAL),
        target_value=Decimal("90"),
        **extra,
    )


def _active_contract(number: str, year: int, supplier, unit, *, value="50000.00"):
    contract = m.Contract.objects.create(
        number=number,
        year=year,
        object=f"Contract {number}",
        supplier=supplier,
        unit=unit,
    )
    m.ContractInstrument.objects.create(
        contract=contract,
        instrument_type="ORIGINAL",
        sequence=0,
        start_date=date(year, 1, 1),
        end_date=date(year, 12, 31),
        value=Decimal(value),
    )
    contract.refresh_from_db()
    return contract


@pytest.mark.django_db
def test_t03a_planning_viewsets_have_deterministic_ordering(planning_case, user_factory):
    _manager, *_rest, _ready_foundation, _need, revision, action = planning_case
    viewer = user_factory(role=Role.GOVERNANCE_MANAGER, username="t03a.viewer")
    swot_cycle = _cycle(
        mode=m.PlanningMode.CONSOLIDATED,
        manager=viewer,
        approver=user_factory(role=Role.GOVERNANCE_MANAGER, username="t03a.approver"),
        suffix="T03A-SWOT",
    )
    diag_foundation = _draft_foundation(
        swot_cycle, viewer, state=m.PlanningFoundationState.DIAGNOSIS_DRAFT
    )
    m.PlanningSWOTItem.objects.create(
        foundation=diag_foundation, kind="STRENGTH", description="S1", sort_order=10
    )
    m.PlanningSWOTItem.objects.create(
        foundation=diag_foundation, kind="STRENGTH", description="S2", sort_order=10
    )
    m.PlanningMilestone.objects.create(
        plan_revision=revision,
        action=action,
        title="M1",
        due_date=action.planned_end,
        acceptance_criteria="Criteria 1",
        sort_order=10,
    )
    m.PlanningMilestone.objects.create(
        plan_revision=revision,
        action=action,
        title="M2",
        due_date=action.planned_end,
        acceptance_criteria="Criteria 2",
        sort_order=10,
    )
    m.PlanningCriticalSuccessFactor.objects.create(
        plan_revision=revision,
        title="CSF",
        description="D1",
        sort_order=10,
    )
    m.PlanningCriticalSuccessFactor.objects.create(
        plan_revision=revision,
        title="CSF",
        description="D2",
        sort_order=10,
    )

    api = APIClient()
    api.force_authenticate(viewer)
    endpoints = (
        "/api/v1/management/planning/campaigns/",
        "/api/v1/management/planning/swot/",
        "/api/v1/management/planning/milestones/",
        "/api/v1/management/planning/critical-factors/",
    )
    with warnings.catch_warnings():
        warnings.simplefilter("error", UnorderedObjectListWarning)
        for endpoint in endpoints:
            res = api.get(endpoint)
            assert res.status_code == 200, endpoint
            assert "results" in res.data


@pytest.mark.django_db
def test_g01_guiding_document_and_strategic_reference_scoping_and_cycle_coverage(
    client, unit, other_unit, user_factory
):
    author_b = user_factory(role=Role.GOVERNANCE_MANAGER, unit=other_unit, username="g01.author.b")
    reviewer_b = user_factory(role=Role.GOVERNANCE_MANAGER, unit=other_unit, username="g01.rev.b")
    _, policy_rev_b = _approved_guiding_document(
        "POL-UNIT-B", author_b, reviewer_b, kind=m.GuidingDocumentKind.POLICY, unit=other_unit
    )

    author_inst = user_factory(role=Role.GOVERNANCE_MANAGER, username="g01.author.inst")
    reviewer_inst = user_factory(role=Role.GOVERNANCE_MANAGER, username="g01.rev.inst")
    _, rev_inst = _approved_guiding_document(
        "PEI-INST-G01", author_inst, reviewer_inst, unit=None, visibility="PUBLISHABLE"
    )
    doc_pei_b, rev_pei_b = _approved_guiding_document(
        "PEI-UNIT-B", author_inst, reviewer_inst, unit=None, visibility="INTERNAL"
    )
    m.GuidingDocument.objects.filter(pk=doc_pei_b.pk).update(unit=other_unit)
    rev_pei_b = m.GuidingDocumentRevision.objects.select_related("document").get(pk=rev_pei_b.pk)

    planner_a = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit, username="g01.planner.a")
    cycle = _cycle(
        mode=m.PlanningMode.CONSOLIDATED,
        units=[unit],
        manager=planner_a,
        approver=reviewer_inst,
        suffix="G01-SEL",
    )
    foundation = _draft_foundation(cycle, planner_a)

    # Serializer scoping blocks Unit B guiding document revision for Unit A planner.
    req_a = SimpleNamespace(user=planner_a)
    ser = PlanningGuidingDocumentSerializer(
        data={"foundation": str(foundation.pk), "document_revision": str(rev_pei_b.pk)},
        context={"request": req_a},
    )
    assert not ser.is_valid()
    assert "document_revision" in ser.errors

    ser_ok = PlanningGuidingDocumentSerializer(
        data={"foundation": str(foundation.pk), "document_revision": str(rev_inst.pk)},
        context={"request": req_a},
    )
    assert ser_ok.is_valid(), ser_ok.errors

    # Model clean() blocks out-of-coverage unit document even without serializer.
    with pytest.raises(ValidationError) as exc_info:
        m.PlanningGuidingDocument(foundation=foundation, document_revision=rev_pei_b).full_clean()
    assert "document_revision" in exc_info.value.message_dict

    # HTML form choices for foundation guiding document exclude Unit B.
    client.force_login(planner_a)
    html_resp = client.get(
        reverse("management:planning-content-create", args=["guiding-document", foundation.pk])
    )
    assert html_resp.status_code == 200
    offered_ids = set(html_resp.context["form"].fields["document_revision"].queryset.values_list("pk", flat=True))
    assert rev_inst.pk in offered_ids
    assert rev_pei_b.pk not in offered_ids

    # Approve foundation and test PlanningStrategicReference scoping + model unit coverage.
    sep_cycle = _cycle(
        mode=m.PlanningMode.SEPARATE,
        units=[unit],
        manager=author_inst,
        approver=reviewer_inst,
        suffix="G01-SEP",
    )
    foundation_ready, _ = _approved_foundation(sep_cycle, author_inst, reviewer_inst, unit)
    m.PlanningTeamMember.objects.bulk_create(
        [m.PlanningTeamMember(cycle=sep_cycle, user=planner_a, role="COORDINATOR", unit=unit)]
    )
    strategic_plan = sep_cycle.plans.get(kind=m.ICTPlanKind.STRATEGIC)
    strategic_rev = _revision(strategic_plan, foundation_ready, author_inst)
    _strategic_content(strategic_rev, author_inst)
    submit_plan_revision(strategic_rev, author_inst, reviewer_inst)
    _approve_plan(strategic_rev, reviewer_inst, **_decision("ATA-G01-STR"))
    strategic_rev.refresh_from_db()

    tactical_plan = _tactical_plan(sep_cycle, unit)
    tactical_rev = _revision(
        tactical_plan,
        foundation_ready,
        planner_a,
        strategic=strategic_rev,
    )

    ref_ser_bad = PlanningStrategicReferenceSerializer(
        data={
            "plan_revision": str(tactical_rev.pk),
            "document_revision": str(policy_rev_b.pk),
            "instrument": "PTD",
            "reference": "REF-1",
            "contribution": "Contribution",
        },
        context={"request": req_a},
    )
    assert not ref_ser_bad.is_valid()
    assert "document_revision" in ref_ser_bad.errors

    with pytest.raises(ValidationError) as ref_exc:
        PlanningStrategicReference(
            plan_revision=tactical_rev,
            document_revision=policy_rev_b,
            instrument="PTD",
            reference="REF-1",
            contribution="Contribution",
        ).full_clean()
    assert "document_revision" in ref_exc.value.message_dict

    # Legitimate institutional guiding document -> tactical plan continues working.
    valid_ref = PlanningStrategicReference.objects.create(
        plan_revision=tactical_rev,
        document_revision=rev_inst,
        instrument="EFGD",
        reference="EFGD-1",
        contribution="Institutional reference in tactical plan.",
    )
    assert valid_ref.pk is not None

    ref_html = client.get(
        reverse("management:planning-content-create", args=["strategic-reference", tactical_rev.pk])
    )
    assert ref_html.status_code == 200
    ref_offered = set(ref_html.context["form"].fields["document_revision"].queryset.values_list("pk", flat=True))
    assert rev_inst.pk in ref_offered
    assert policy_rev_b.pk not in ref_offered


@pytest.mark.django_db
def test_g02_performance_indicator_read_scoping_in_planning_and_institutional_targets(
    client, unit, other_unit, user_factory
):
    owner_b = user_factory(role=Role.GOVERNANCE_MANAGER, unit=other_unit, username="g02.owner.b")
    ind_b = _make_indicator("IND-SECRET-B", owner_b, unit=other_unit)
    planner_a = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit, username="g02.planner.a")
    ind_a = _make_indicator("IND-LOCAL-A", planner_a, unit=unit)

    # Planner with PLANNING_MANAGE globally but indicators only in `unit` cannot attach `other_unit` indicator.
    global_plan_role = AccessRole.objects.create(code="G02_PLAN_ONLY", name="Global planning only")
    global_plan_role.capabilities.add(
        *Capability.objects.filter(code__in=granular_codes_for_capability(CapabilityCode.PLANNING_MANAGE))
    )
    RoleAssignment.objects.create(user=planner_a, role=global_plan_role, unit=None)

    global_setup = user_factory(role=Role.GOVERNANCE_MANAGER, username="g02.setup")
    global_approver = user_factory(role=Role.GOVERNANCE_MANAGER, username="g02.approver")
    cycle = _cycle(
        mode=m.PlanningMode.CONSOLIDATED,
        manager=planner_a,
        approver=global_approver,
        suffix="G02-INST",
    )
    m.PlanningTeamMember.objects.get_or_create(
        cycle=cycle, user=global_setup, defaults={"role": "COORDINATOR"}
    )
    foundation, _ = _approved_foundation(cycle, global_setup, global_approver, unit)
    revision = _revision(cycle.plans.get(), foundation, planner_a)
    objective, _ = _strategic_content(revision, global_setup)

    api = APIClient()
    api.force_authenticate(planner_a)
    denied = api.post(
        "/api/v1/management/planning/indicator-commitments/",
        {
            "plan_revision": str(revision.pk),
            "objective": str(objective.pk),
            "indicator": str(ind_b.pk),
            "baseline_value": "10.0000",
            "target_value": "90.0000",
            "target_date": str(revision.end_date),
        },
        format="json",
    )
    assert denied.status_code == 400
    assert "indicator" in _api_errors(denied)

    allowed = api.post(
        "/api/v1/management/planning/indicator-commitments/",
        {
            "plan_revision": str(revision.pk),
            "objective": str(objective.pk),
            "indicator": str(ind_a.pk),
            "baseline_value": "10.0000",
            "target_value": "90.0000",
            "target_date": str(revision.end_date),
        },
        format="json",
    )
    assert allowed.status_code == 201, allowed.data

    client.force_login(planner_a)
    form_resp = client.get(reverse("management:planning-content-create", args=["indicator", revision.pk]))
    assert form_resp.status_code == 200
    offered = set(form_resp.context["form"].fields["indicator"].queryset.values_list("pk", flat=True))
    assert ind_a.pk in offered
    assert ind_b.pk not in offered

    # InstitutionalIndicatorTarget scoping (form + API): user with GUIDING_DOCUMENTS_MANAGE but no indicator read.
    doc_only_role = AccessRole.objects.create(code="G02_DOC_ONLY", name="Guiding docs only")
    doc_only_role.capabilities.add(
        *Capability.objects.filter(
            code__in=granular_codes_for_capability(CapabilityCode.GUIDING_DOCUMENTS_MANAGE)
        )
    )
    doc_editor = user_factory(role=None, username="g02.doc.editor")
    RoleAssignment.objects.create(user=doc_editor, role=doc_only_role, unit=None)

    today = timezone.localdate()
    pei_body = m.GovernanceBody.objects.create(
        code="BODY-G02-PEI", name="Body PEI", mandate="Approve PEI.", chair=global_setup
    )
    pei_doc = m.GuidingDocument.objects.create(
        code="PEI-G02",
        kind=m.GuidingDocumentKind.INSTITUTIONAL_PLAN,
        owner=doc_editor,
        visibility=m.GuidingDocumentVisibility.INTERNAL,
    )
    pei_rev = m.GuidingDocumentRevision.objects.create(
        document=pei_doc,
        revision=1,
        title="PEI G02",
        summary="Summary",
        issuer="Board",
        reference="PEI-G02-R1",
        jurisdiction="Institutional",
        approval_body=pei_body,
        published_on=today,
        effective_from=today,
        effective_to=_future_year(today, 4),
        next_review=_future_year(today, 1),
        source_kind=m.GuidingDocumentSourceKind.LINK,
        url="https://example.invalid/pei-g02",
        created_by=doc_editor,
    )
    oei = m.InstitutionalObjective.objects.create(document=pei_doc, code="OEI-G02")
    oei_ver = m.InstitutionalObjectiveVersion.objects.create(
        objective=oei,
        document_revision=pei_rev,
        title="OEI G02",
        description="Desc",
        expected_outcome="Outcome",
    )
    ind_oei_b = _make_indicator("IND-OEI-B", owner_b, unit=None, institutional_objective=oei)

    target_form = InstitutionalIndicatorTargetForm(objective_version=oei_ver, user=doc_editor)
    assert ind_oei_b.pk not in set(target_form.fields["indicator"].queryset.values_list("pk", flat=True))

    api.force_authenticate(doc_editor)
    api_target = api.post(
        reverse("institutionalindicatortarget-list"),
        {
            "institutional_objective_version": str(oei_ver.pk),
            "indicator": str(ind_oei_b.pk),
            "fiscal_year": today.year,
            "target_value": "85.0000",
        },
        format="json",
    )
    assert api_target.status_code == 400
    assert "indicator" in _api_errors(api_target)


@pytest.mark.django_db
def test_g03_ict_strategic_objective_unit_creation_and_cycle_bounds(client, unit, other_unit, user_factory):
    planner_a = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit, username="g03.planner.a")
    global_admin = user_factory(role=Role.GOVERNANCE_MANAGER, username="g03.global")
    global_approver = user_factory(role=Role.GOVERNANCE_MANAGER, username="g03.approver")
    cycle = _cycle(
        mode=m.PlanningMode.CONSOLIDATED,
        units=[unit],
        manager=planner_a,
        approver=global_approver,
        suffix="G03-SEL",
    )
    m.PlanningTeamMember.objects.get_or_create(
        cycle=cycle, user=global_admin, defaults={"role": "COORDINATOR"}
    )
    foundation, _ = _approved_foundation(cycle, global_admin, global_approver, unit)
    revision = _revision(cycle.plans.get(), foundation, planner_a)

    api = APIClient()
    api.force_authenticate(planner_a)

    # Unit-scoped planner cannot inject a global (unit=None) objective via API.
    res_global = api.post(
        "/api/v1/management/strategy/ict-objective-versions/",
        {
            "plan_revision": str(revision.pk),
            "new_code": "OBJ-GLOBAL-ESC",
            "new_unit": None,
            "title": "Escalated global objective",
            "description": "Should be denied.",
            "target_description": "None",
            "owner": str(planner_a.pk),
            "start_date": str(revision.start_date),
            "target_date": str(revision.end_date),
        },
        format="json",
    )
    assert res_global.status_code == 403
    assert not m.ICTStrategicObjective.objects.filter(code="OBJ-GLOBAL-ESC").exists()

    # Unit-scoped planner cannot inject an objective for other_unit via API.
    res_other = api.post(
        "/api/v1/management/strategy/ict-objective-versions/",
        {
            "plan_revision": str(revision.pk),
            "new_code": "OBJ-OTHER-ESC",
            "new_unit": str(other_unit.pk),
            "title": "Escalated other-unit objective",
            "description": "Should be denied.",
            "target_description": "None",
            "owner": str(planner_a.pk),
            "start_date": str(revision.start_date),
            "target_date": str(revision.end_date),
        },
        format="json",
    )
    assert res_other.status_code == 403
    assert not m.ICTStrategicObjective.objects.filter(code="OBJ-OTHER-ESC").exists()

    # HTML POST with blank new_unit is also rejected with 403 for unit-scoped planner.
    client.force_login(planner_a)
    html_denied = client.post(
        reverse("management:planning-content-create", args=["objective", revision.pk]),
        {
            "new_code": "OBJ-HTML-ESC",
            "new_unit": "",
            "title": "HTML global injection",
            "description": "Denied",
            "target_description": "Denied",
            "owner": str(planner_a.pk),
            "start_date": str(revision.start_date),
            "target_date": str(revision.end_date),
            "visibility": "INTERNAL",
            "sort_order": "10",
        },
    )
    assert html_denied.status_code == 403 or refused_post(html_denied)
    assert not m.ICTStrategicObjective.objects.filter(code="OBJ-HTML-ESC").exists()

    # Creating an objective scoped to `unit` succeeds.
    res_ok = api.post(
        "/api/v1/management/strategy/ict-objective-versions/",
        {
            "plan_revision": str(revision.pk),
            "new_code": "OBJ-UNIT-A-OK",
            "new_unit": str(unit.pk),
            "title": "Authorized unit objective",
            "description": "Allowed.",
            "target_description": "Outcome",
            "owner": str(planner_a.pk),
            "start_date": str(revision.start_date),
            "target_date": str(revision.end_date),
        },
        format="json",
    )
    assert res_ok.status_code == 201, res_ok.data
    assert m.ICTStrategicObjective.objects.get(code="OBJ-UNIT-A-OK").unit_id == unit.pk

    # Global planner still blocked from creating an objective in `other_unit` on a cycle covering only `unit`.
    api.force_authenticate(global_admin)
    res_uncovered = api.post(
        "/api/v1/management/strategy/ict-objective-versions/",
        {
            "plan_revision": str(revision.pk),
            "new_code": "OBJ-UNCOVERED",
            "new_unit": str(other_unit.pk),
            "title": "Uncovered unit objective",
            "description": "Uncovered.",
            "target_description": "Outcome",
            "owner": str(global_admin.pk),
            "start_date": str(revision.start_date),
            "target_date": str(revision.end_date),
        },
        format="json",
    )
    assert res_uncovered.status_code == 400
    assert "new_unit" in _api_errors(res_uncovered)


@pytest.mark.django_db
def test_g04_planning_goal_indicator_commitments_reject_cross_revision_and_hidden_links(
    planning_case, unit, user_factory
):
    manager, _approver, _cycle_a, _foundation, _need, revision_a, _action = planning_case
    commitment_a = revision_a.planningindicatorcommitments.order_by("created_at").first()
    objective_a = revision_a.ict_objective_versions.order_by("created_at").first()

    rev_approver = user_factory(role=Role.GOVERNANCE_MANAGER, username="g04.approver")
    cycle_b = _cycle(
        mode=m.PlanningMode.CONSOLIDATED,
        manager=manager,
        approver=rev_approver,
        suffix="G04-OTHER",
    )
    foundation_b, _ = _approved_foundation(cycle_b, manager, rev_approver, unit)
    revision_b = _revision(cycle_b.plans.get(), foundation_b, manager)
    _obj_b, commitment_b = _strategic_content(revision_b, manager)

    api = APIClient()
    api.force_authenticate(manager)

    # POST goal on revision_a attempting to link commitment_b from revision_b -> 400.
    bad_post = api.post(
        "/api/v1/management/planning/goals/",
        {
            "plan_revision": str(revision_a.pk),
            "strategic_objective": str(objective_a.pk),
            "code": "GOAL-G04-BAD",
            "title": "Cross-cycle goal",
            "description": "Cross-cycle link attempt",
            "target_description": "Target",
            "target_date": str(revision_a.end_date),
            "owner": str(manager.pk),
            "indicator_commitments": [str(commitment_b.pk)],
        },
        format="json",
    )
    assert bad_post.status_code == 400
    assert "indicator_commitments" in _api_errors(bad_post)

    # Valid same-revision commitment succeeds; subsequent PATCH with commitment_b fails with 400.
    ok_post = api.post(
        "/api/v1/management/planning/goals/",
        {
            "plan_revision": str(revision_a.pk),
            "strategic_objective": str(objective_a.pk),
            "code": "GOAL-G04-OK",
            "title": "Same-revision goal",
            "description": "Valid link",
            "target_description": "Target",
            "target_date": str(revision_a.end_date),
            "owner": str(manager.pk),
            "indicator_commitments": [str(commitment_a.pk)],
        },
        format="json",
    )
    assert ok_post.status_code == 201, ok_post.data
    goal = m.PlanningGoal.objects.get(pk=ok_post.data["id"])

    bad_patch = api.patch(
        f"/api/v1/management/planning/goals/{goal.pk}/",
        {"indicator_commitments": [str(commitment_b.pk)]},
        format="json",
    )
    assert bad_patch.status_code == 400
    assert "indicator_commitments" in _api_errors(bad_patch)

    # Defense-in-depth M2M signal rejects direct ORM cross-revision link.
    with pytest.raises(ValidationError):
        goal.indicator_commitments.add(commitment_b)


@pytest.mark.django_db
def test_g10a_code_normalization_api_400_and_technical_record_slug_retry(planning_case, unit, user_factory):
    manager, _approver, _cycle_a, _ready_foundation, _need, revision, _action = planning_case
    gov = user_factory(role=Role.GOVERNANCE_MANAGER, username="g10.gov")
    draft_cycle = _cycle(
        mode=m.PlanningMode.CONSOLIDATED,
        manager=gov,
        approver=user_factory(role=Role.GOVERNANCE_MANAGER, username="g10.approver"),
        suffix="G10-DRAFT",
    )
    draft_foundation = _draft_foundation(draft_cycle, gov)

    api = APIClient()
    api.force_authenticate(gov)

    # PlanningReferenceDocument: normalize in clean() + 400 on case/whitespace duplicate.
    ref1 = api.post(
        "/api/v1/management/planning/references/",
        {"foundation": str(draft_foundation.pk), "code": "ref-01", "title": "Ref 1"},
        format="json",
    )
    assert ref1.status_code == 201, ref1.data
    assert ref1.data["code"] == "REF-01"
    ref_dup = api.post(
        "/api/v1/management/planning/references/",
        {"foundation": str(draft_foundation.pk), "code": "  ref-01  ", "title": "Duplicate"},
        format="json",
    )
    assert ref_dup.status_code == 400

    # PlanningPrinciple: normalize in clean() + 400 on case/whitespace duplicate.
    prin1 = api.post(
        "/api/v1/management/planning/principles/",
        {
            "foundation": str(draft_foundation.pk),
            "code": "prin-01",
            "title": "Principle 1",
            "description": "Desc",
        },
        format="json",
    )
    assert prin1.status_code == 201, prin1.data
    assert prin1.data["code"] == "PRIN-01"
    prin_dup = api.post(
        "/api/v1/management/planning/principles/",
        {
            "foundation": str(draft_foundation.pk),
            "code": "  prin-01 ",
            "title": "Principle dup",
            "description": "Desc",
        },
        format="json",
    )
    assert prin_dup.status_code == 400

    # PlanningPersonnelAction: save() calls full_clean(), and API returns 400 on case-insensitive duplicate.
    api.force_authenticate(manager)
    pa1 = api.post(
        "/api/v1/management/planning/personnel/",
        {
            "plan_revision": str(revision.pk),
            "code": "rh-g10",
            "title": "Staffing",
            "competency_gap": "Gap",
            "planned_response": "Hire",
            "owner": str(manager.pk),
            "due_date": str(revision.end_date),
            "estimated_people": 2,
        },
        format="json",
    )
    assert pa1.status_code == 201, pa1.data
    assert pa1.data["code"] == "RH-G10"
    pa_dup = api.post(
        "/api/v1/management/planning/personnel/",
        {
            "plan_revision": str(revision.pk),
            "code": "  rh-g10 ",
            "title": "Staffing duplicate",
            "competency_gap": "Gap",
            "planned_response": "Hire",
            "owner": str(manager.pk),
            "due_date": str(revision.end_date),
            "estimated_people": 1,
        },
        format="json",
    )
    assert pa_dup.status_code == 400

    wrong_ref = m.ReferenceValue.objects.filter(kind=m.ReferenceValueKind.SERVICE_CATEGORY).first()
    if wrong_ref is None:
        wrong_ref = m.ReferenceValue.objects.create(
            kind=m.ReferenceValueKind.SERVICE_CATEGORY, code="CAT-G10", label="Category"
        )
    with pytest.raises(ValidationError):
        m.PlanningPersonnelAction(
            plan_revision=revision,
            code="rh-bad-track",
            title="Bad track",
            competency_gap="Gap",
            planned_response="Response",
            owner=manager,
            due_date=revision.end_date,
            training_track=wrong_ref,
        ).save()

    # TechnicalRecord.save() runs self.clean() and retries once on concurrent slug collision.
    wrong_cap = m.ReferenceValue.objects.get(kind=m.ReferenceValueKind.INDICATOR_UNIT, code="PERCENT")
    with pytest.raises(ValidationError):
        m.Application(
            name="Invalid Category App",
            description="Desc",
            unit=unit,
            category=wrong_cap,
        ).save()

    first_app = m.Application.objects.create(name="Collision App", description="First", unit=unit)
    assert first_app.slug == "collision-app"

    second_app = m.Application(name="Collision App", description="Concurrent second", unit=unit)
    real_free_slug = m.Application._free_slug
    calls = []

    def simulated_race(self):
        calls.append(1)
        if len(calls) == 1:
            return "collision-app"  # Simulate race: another writer took "collision-app" just before INSERT
        return real_free_slug(self)

    with patch.object(m.Application, "_free_slug", simulated_race):
        second_app.save()
    assert second_app.slug == "collision-app-2"
    assert len(calls) == 2

    # Non-slug IntegrityError still propagates.
    broken = m.ConfigurationItem(name="Broken CI", description="Desc", unit=unit)
    with (
        patch("django.db.models.Model.save", side_effect=IntegrityError("other constraint")),
        pytest.raises(IntegrityError),
    ):
        broken.save()


@pytest.mark.django_db
def test_g13_financial_entry_serializer_allows_shared_cycle_cross_unit_appropriation(
    planning_case, unit, other_unit, user_factory
):
    manager, approver, _cycle_a, _foundation, _need, revision, action = planning_case
    budget_item = revision.planningbudgetitems.order_by("created_at").first()
    shared_appropriation = m.BudgetAppropriation.objects.create(
        unit=other_unit,
        fiscal_year=budget_item.fiscal_year,
        code="SHARED-OTHER-UNIT",
        name="Shared IT budget",
        expense_nature="339040",
        initial_amount=Decimal("250000.00"),
    )
    m.PlanningBudgetItem.objects.filter(pk=budget_item.pk).update(appropriation=shared_appropriation)
    budget_item.refresh_from_db()

    exec_role = AccessRole.objects.create(code="G13_FIN_EXEC", name="Cross-unit financial executor")
    exec_role.capabilities.add(
        *Capability.objects.filter(
            code__in={
                *granular_codes_for_capability(CapabilityCode.CONTRACTS_MANAGE),
                *granular_codes_for_capability(CapabilityCode.BUDGET_MANAGE),
                *granular_codes_for_capability(CapabilityCode.FINANCIAL_EXECUTE),
            }
        )
    )
    executor = user_factory(role=None, username="g13.executor")
    RoleAssignment.objects.create(user=executor, role=exec_role, unit=unit)
    RoleAssignment.objects.create(user=executor, role=exec_role, unit=other_unit)

    occurred = date(budget_item.fiscal_year, 6, 15)
    supplier = m.Supplier.objects.create(legal_name="G13 Supplier", tax_id="TAX-G13-01", tax_country="US")
    contract = _active_contract("G13-01", budget_item.fiscal_year, supplier, unit)
    action.contracts.add(contract)
    submit_plan_revision(revision, manager, approver)
    _approve_plan(revision, approver, **_decision("ATA-G13"))

    api = APIClient()
    api.force_authenticate(executor)
    res = api.post(
        "/api/v1/portfolio/contracts/financial-entries/",
        {
            "contract": str(contract.pk),
            "entry_type": "COMMITMENT",
            "budget_item": str(budget_item.pk),
            "appropriation": str(shared_appropriation.pk),
            "fiscal_year": budget_item.fiscal_year,
            "reference": "NE-G13-SHARED",
            "occurred_on": str(occurred),
            "amount": "1500.00",
            "description": "Shared-cycle contract commitment",
        },
        format="json",
    )
    assert res.status_code == 201, res.data
    assert str(res.data["appropriation"]) == str(shared_appropriation.pk)

    # Without a plan budget item naming other_unit's appropriation, cross-unit appropriation is still rejected.
    free_contract = _active_contract("G13-999", budget_item.fiscal_year, supplier, unit)
    bad = api.post(
        "/api/v1/portfolio/contracts/financial-entries/",
        {
            "contract": str(free_contract.pk),
            "entry_type": "COMMITMENT",
            "appropriation": str(shared_appropriation.pk),
            "fiscal_year": budget_item.fiscal_year,
            "reference": "NE-G13-BAD",
            "occurred_on": str(occurred),
            "amount": "500.00",
            "description": "Unlinked contract commitment",
        },
        format="json",
    )
    assert bad.status_code == 400
    assert "appropriation" in _api_errors(bad)


@pytest.mark.django_db
def test_g14_foundation_and_plan_sections_enforce_template_ownership_and_phase(planning_case, user_factory):
    manager, _approver, cycle, _ready_foundation, _need, revision, _action = planning_case
    gov = user_factory(role=Role.GOVERNANCE_MANAGER, username="g14.gov")
    draft_cycle = _cycle(
        mode=m.PlanningMode.CONSOLIDATED,
        manager=gov,
        approver=user_factory(role=Role.GOVERNANCE_MANAGER, username="g14.approver"),
        suffix="G14-DRAFT",
    )
    draft_foundation = _draft_foundation(draft_cycle, gov)

    cycle_tpl = cycle.template
    other_tpl = m.PlanningTemplate.objects.create(code="OTHER-G14", name="Other template")
    prep_sec = m.PlanningTemplateSection.objects.create(
        template=cycle_tpl, code="PREP-G14", title="Prep section", phase="PREPARATION"
    )
    plan_sec = m.PlanningTemplateSection.objects.create(
        template=cycle_tpl, code="PLAN-G14", title="Plan section", phase="PLANNING"
    )
    other_prep_sec = m.PlanningTemplateSection.objects.create(
        template=other_tpl, code="OTHER-PREP", title="Foreign prep", phase="PREPARATION"
    )
    other_plan_sec = m.PlanningTemplateSection.objects.create(
        template=other_tpl, code="OTHER-PLAN", title="Foreign plan", phase="PLANNING"
    )

    api = APIClient()
    api.force_authenticate(gov)

    # Foundation section rejects foreign template and PLANNING phase.
    for bad_sec in (other_prep_sec, plan_sec):
        resp = api.post(
            "/api/v1/management/planning/foundation-sections/",
            {
                "foundation": str(draft_foundation.pk),
                "template_section": str(bad_sec.pk),
                "title": "Bad foundation section",
                "body": "Body",
            },
            format="json",
        )
        assert resp.status_code == 400
        assert "template_section" in _api_errors(resp)

    ok_found = api.post(
        "/api/v1/management/planning/foundation-sections/",
        {
            "foundation": str(draft_foundation.pk),
            "template_section": str(prep_sec.pk),
            "title": "Valid prep section",
            "body": "Body",
        },
        format="json",
    )
    assert ok_found.status_code == 201, ok_found.data

    # Plan section rejects foreign template and PREPARATION phase.
    api.force_authenticate(manager)
    for bad_sec in (other_plan_sec, prep_sec):
        resp = api.post(
            "/api/v1/management/planning/plan-sections/",
            {
                "plan_revision": str(revision.pk),
                "template_section": str(bad_sec.pk),
                "title": "Bad plan section",
                "body": "Body",
            },
            format="json",
        )
        assert resp.status_code == 400
        assert "template_section" in _api_errors(resp)

    ok_plan = api.post(
        "/api/v1/management/planning/plan-sections/",
        {
            "plan_revision": str(revision.pk),
            "template_section": str(plan_sec.pk),
            "title": "Valid plan section",
            "body": "Body",
        },
        format="json",
    )
    assert ok_plan.status_code == 201, ok_plan.data


@pytest.mark.django_db
def test_g15a_planning_need_catalog_scoping_supplier_forms_and_withdrawn_publication_redaction(
    client, unit, other_unit, user_factory
):
    # 1. planning_need_edit scopes Service, ITProcess, Contract via authorized_queryset.
    gov = user_factory(role=Role.GOVERNANCE_MANAGER, username="g15.gov")
    approver = user_factory(role=Role.GOVERNANCE_MANAGER, username="g15.approver")
    secret_service = m.Service.objects.create(
        name="Secret Unit Service",
        service_type=m.ServiceType.BUSINESS,
        description="Desc",
        unit=unit,
    )
    proc_cat = m.ReferenceValue.objects.filter(kind=m.ReferenceValueKind.PROCESS_CATEGORY).first()
    if proc_cat is None:
        proc_cat = m.ReferenceValue.objects.create(
            kind=m.ReferenceValueKind.PROCESS_CATEGORY, code="CAT-PRC-G15", label="Process category"
        )
    secret_process = m.ITProcess.objects.create(
        code="PRC-G15",
        name="Secret Unit Process",
        category=proc_cat,
        description="Desc",
        purpose="Purpose",
        unit=unit,
        owner=gov,
        next_review=timezone.localdate() + timedelta(days=90),
    )
    sup_a = m.Supplier.objects.create(legal_name="Supplier Unit A", tax_id="TAX-G15-A", tax_country="US")
    sup_b = m.Supplier.objects.create(legal_name="Supplier Unit B", tax_id="TAX-G15-B", tax_country="US")
    today = timezone.localdate()
    secret_contract = _active_contract("G15-A", today.year, sup_a, unit, value="10000.00")
    _active_contract("G15-B", today.year, sup_b, other_unit, value="10000.00")

    contrib_role = AccessRole.objects.create(code="G15_NEED_CONTRIB", name="Need contributor only")
    contrib_role.capabilities.add(
        *Capability.objects.filter(
            code__in=granular_codes_for_capability(CapabilityCode.PLANNING_CONTRIBUTE)
        )
    )
    contributor = user_factory(role=None, username="g15.contributor")
    RoleAssignment.objects.create(user=contributor, role=contrib_role, unit=unit)

    cycle = _cycle(
        mode=m.PlanningMode.CONSOLIDATED,
        units=[unit],
        manager=gov,
        approver=approver,
        suffix="G15-NEED",
    )
    m.PlanningTeamMember.objects.create(cycle=cycle, user=contributor, role="COLLABORATOR", unit=unit)
    foundation = _draft_foundation(cycle, gov, state=m.PlanningFoundationState.DIAGNOSIS_DRAFT)
    campaign = m.PlanningNeedCampaign.objects.create(
        foundation=foundation,
        title="Campaign G15",
        instructions="Submit unit IT needs.",
        starts_on=today - timedelta(days=1),
        ends_on=today + timedelta(days=10),
        created_by=gov,
    )
    open_need_campaign(campaign, gov)

    client.force_login(contributor)
    need_resp = client.get(reverse("management:planning-need-create", args=[campaign.pk]))
    assert need_resp.status_code == 200
    need_form = need_resp.context["form"]
    assert secret_service.pk not in set(need_form.fields["services"].queryset.values_list("pk", flat=True))
    assert secret_process.pk not in set(need_form.fields["processes"].queryset.values_list("pk", flat=True))
    assert secret_contract.pk not in set(need_form.fields["contracts"].queryset.values_list("pk", flat=True))

    # 2. DirectFinancialEntryForm & FinancialForecastForm scope supplier via scoped_suppliers(user).
    inspector_a = user_factory(role=Role.CONTRACT_INSPECTOR, unit=unit, username="g15.inspector.a")
    approp_a = m.BudgetAppropriation.objects.create(
        unit=unit,
        fiscal_year=today.year,
        code="APP-G15",
        name="Unit A appropriation",
        expense_nature="339040",
        initial_amount=Decimal("50000.00"),
    )
    direct_form = DirectFinancialEntryForm(
        appropriations=m.BudgetAppropriation.objects.filter(pk=approp_a.pk),
        user=inspector_a,
    )
    direct_suppliers = set(direct_form.fields["supplier"].queryset.values_list("pk", flat=True))
    assert sup_a.pk in direct_suppliers
    assert sup_b.pk not in direct_suppliers

    forecast_form = FinancialForecastForm(
        appropriations=m.BudgetAppropriation.objects.filter(pk=approp_a.pk),
        user=inspector_a,
    )
    forecast_suppliers = set(forecast_form.fields["supplier"].queryset.values_list("pk", flat=True))
    assert sup_a.pk in forecast_suppliers
    assert sup_b.pk not in forecast_suppliers

    # 3. PublicationSerializer redacts withdrawn snapshot payloads for non-draft-readers.
    editor = user_factory(role=Role.EDITOR, username="g15.editor")
    publisher = user_factory(role=Role.PUBLISHER, username="g15.publisher")
    viewer = user_factory(role=Role.VIEWER, username="g15.viewer")
    page = m.InstitutionalPage.objects.create(
        title="Withdrawn Page",
        slug="g15-withdrawn-page",
        body="SENSITIVE-WITHDRAWN-BODY-MARKER",
    )
    pub = prepare_draft(page, editor)
    submit_for_review(pub, editor, publisher)
    approve_publication(pub, publisher)
    withdraw(pub, publisher, reason="Withdrawn due to error.")
    pub.refresh_from_db()

    viewer_data = PublicationSerializer(pub, context={"request": SimpleNamespace(user=viewer)}).data
    assert viewer_data["snapshots"][0]["payload"] == {}
    assert "SENSITIVE-WITHDRAWN-BODY-MARKER" not in str(viewer_data)

    publisher_data = PublicationSerializer(pub, context={"request": SimpleNamespace(user=publisher)}).data
    assert "SENSITIVE-WITHDRAWN-BODY-MARKER" in str(publisher_data["snapshots"][0]["payload"])


@pytest.mark.django_db
def test_g18a_monitoring_update_indicator_scopes_before_locking_and_process_services_use_authorized_queryset(
    planning_case, unit, other_unit, user_factory
):
    manager, approver, _cycle_a, _foundation, _need, revision, _action = planning_case
    submit_plan_revision(revision, manager, approver)
    _approve_plan(revision, approver, **_decision("ATA-G18-MON"))
    create_monitoring_periods(revision)
    period = revision.monitoring_periods.order_by("period_start").first()
    commitment = revision.planningindicatorcommitments.order_by("created_at").first()

    # Foreign cycle commitment & foreign unit measurement.
    gov_b = user_factory(role=Role.GOVERNANCE_MANAGER, unit=other_unit, username="g18.gov.b")
    app_b = user_factory(role=Role.GOVERNANCE_MANAGER, unit=other_unit, username="g18.app.b")
    global_setup = user_factory(role=Role.GOVERNANCE_MANAGER, username="g18.setup")
    global_approver = user_factory(role=Role.GOVERNANCE_MANAGER, username="g18.approver")
    cycle_b = _cycle(
        mode=m.PlanningMode.CONSOLIDATED,
        units=[other_unit],
        manager=gov_b,
        approver=global_approver,
        suffix="G18-B",
    )
    m.PlanningTeamMember.objects.get_or_create(
        cycle=cycle_b, user=global_setup, defaults={"role": "COORDINATOR"}
    )
    found_b, _ = _approved_foundation(cycle_b, global_setup, global_approver, other_unit)
    rev_b = _revision(cycle_b.plans.get(), found_b, global_setup)
    _obj_b, commitment_b = _strategic_content(rev_b, global_setup)

    today = timezone.localdate()
    ind_b = _make_indicator(
        "IND-G18-B",
        gov_b,
        unit=other_unit,
        level="OPERATIONAL",
        periodicity=m.IndicatorPeriodicity.ON_DEMAND,
    )
    meas_b = m.IndicatorMeasurement.objects.create(
        indicator=ind_b,
        period_start=today - timedelta(days=10),
        period_end=today - timedelta(days=1),
        actual_value=Decimal("88"),
        measured_by=gov_b,
    )
    m.IndicatorMeasurement.objects.filter(pk=meas_b.pk).update(
        state=m.MeasurementState.APPROVED,
        approved_by=app_b,
        approved_at=timezone.now(),
    )

    planner_a = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit, username="g18.planner.a")
    mon_role = AccessRole.objects.create(code="G18_MON_GLOBAL", name="Global plan monitor only")
    mon_role.capabilities.add(
        *Capability.objects.filter(
            code__in={
                *granular_codes_for_capability(CapabilityCode.PLANNING_MANAGE),
                *granular_codes_for_capability(CapabilityCode.PLANNING_MONITOR),
            }
        )
    )
    RoleAssignment.objects.create(user=planner_a, role=mon_role, unit=None)
    m.PlanningTeamMember.objects.bulk_create(
        [m.PlanningTeamMember(cycle=revision.plan.cycle, user=planner_a, role="COORDINATOR")]
    )
    viewer_a = user_factory(role=Role.VIEWER, unit=unit, username="g18.viewer.a")

    api = APIClient()
    url = f"/api/v1/management/planning/monitoring/{period.pk}/update-indicator/"

    with patch("governance.services.planning.lock_graph") as mocked_lock:
        # 1. Foreign commitment UUID -> 404 without lock_graph().
        api.force_authenticate(planner_a)
        r_foreign_comm = api.post(
            url, {"commitment": str(commitment_b.pk), "actual_value": "50"}, format="json"
        )
        assert r_foreign_comm.status_code == 404
        assert mocked_lock.call_count == 0

        # 2. Unauthorized viewer -> 403 without lock_graph().
        api.force_authenticate(viewer_a)
        r_unauth = api.post(url, {"commitment": str(commitment.pk), "actual_value": "50"}, format="json")
        assert r_unauth.status_code == 403
        assert mocked_lock.call_count == 0

        # 3. Foreign-unit IndicatorMeasurement UUID -> 404 (not 403 oracle!) without lock_graph().
        api.force_authenticate(planner_a)
        r_foreign_meas = api.post(
            url,
            {"commitment": str(commitment.pk), "measurement": str(meas_b.pk)},
            format="json",
        )
        assert r_foreign_meas.status_code == 404
        assert mocked_lock.call_count == 0

    # 4. ITProcessViewSet._check_services uses authorized_queryset (not active_unit_scope).
    architect = user_factory(role=Role.SERVICE_ARCHITECT, unit=unit, username="g18.arch")
    RoleAssignment.objects.create(
        user=architect,
        role=AccessRole.objects.get(code=Role.SERVICE_ARCHITECT),
        unit=other_unit,
    )
    svc_b = m.Service.objects.create(
        name="Other Unit Managed Service",
        service_type=m.ServiceType.BUSINESS,
        description="Desc",
        unit=other_unit,
    )
    proc_cat = m.ReferenceValue.objects.filter(kind=m.ReferenceValueKind.PROCESS_CATEGORY).first()
    if proc_cat is None:
        proc_cat = m.ReferenceValue.objects.create(
            kind=m.ReferenceValueKind.PROCESS_CATEGORY, code="CAT-PRC-G18", label="Process category"
        )
    proc_b = m.ITProcess.objects.create(
        code="PRC-G18-B",
        name="Process in other unit",
        category=proc_cat,
        description="Desc",
        purpose="Purpose",
        inputs="Inputs",
        outputs="Outputs",
        unit=other_unit,
        owner=architect,
        next_review=timezone.localdate() + timedelta(days=60),
    )
    third_unit = OrganizationUnit.objects.create(code="G18-THIRD", name="Third Unreadable Unit")
    svc_unreadable = m.Service.objects.create(
        name="Third Unit Unreadable Service",
        service_type=m.ServiceType.BUSINESS,
        description="Desc",
        unit=third_unit,
    )
    setattr(architect, MANAGEMENT_UNIT_SCOPE_ATTR, str(unit.pk))
    api.force_authenticate(architect)
    patch_ok = api.patch(
        f"/api/v1/portfolio/processes/{proc_b.pk}/",
        {"managed_services": [str(svc_b.pk)]},
        format="json",
    )
    assert patch_ok.status_code == 200, patch_ok.data
    assert [str(pk) for pk in patch_ok.data["managed_services"]] == [str(svc_b.pk)]

    patch_unreadable = api.patch(
        f"/api/v1/portfolio/processes/{proc_b.pk}/",
        {"managed_services": [str(svc_unreadable.pk)]},
        format="json",
    )
    assert patch_unreadable.status_code == 403


@pytest.mark.django_db
def test_g19_unassigned_superuser_does_not_bypass_restricted_records_and_profile_uses_capability(
    client, planning_case, unit, user_factory
):
    _manager, _approver, cycle, _foundation, _need, revision, _action = planning_case
    gov = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit, username="g19.gov")
    contingency_super = user_factory(superuser=True, username="g19.superuser")

    restricted_demand = PlanningDemand.objects.create(
        unit=unit,
        requester=gov,
        owner=gov,
        category=m.PlanningNeedCategory.SERVICE,
        title="Restricted demand",
        description="Confidential problem",
        justification="Confidential justification",
        expected_outcome="Benefit",
        visibility="RESTRICTED",
    )
    restricted_solution = m.PlanningSolution.objects.create(
        plan_revision=revision,
        code="SOL-G19-RESTR",
        title="Restricted solution",
        description="Confidential summary",
        owner=gov,
        unit=unit,
        analysis_reason="Simplified check",
        visibility="RESTRICTED",
    )

    # Unassigned contingency superuser does NOT see restricted business demands or solutions.
    assert not planning_access.visible_demands(contingency_super).filter(pk=restricted_demand.pk).exists()
    assert not planning_solutions.visible(contingency_super).filter(pk=restricted_solution.pk).exists()

    # Non-superuser Role.ADMIN (holding SETTINGS_FLOWS_MANAGE / SETTINGS_REFERENCE_DATA_MANAGE) can update profile.
    settings_admin = user_factory(role=Role.ADMIN, username="g19.admin")
    assert not settings_admin.is_superuser
    client.force_login(settings_admin)
    profile_url = reverse("management:planning-profile", args=[cycle.template_id])
    get_resp = client.get(profile_url)
    assert get_resp.status_code == 200
    post_resp = client.post(
        profile_url,
        {
            "require_resource_envelopes": "on",
            "minimum_strategic_months": cycle.template.minimum_strategic_months or "",
            "maximum_strategic_months": cycle.template.maximum_strategic_months or "",
            "minimum_tactical_months": cycle.template.minimum_tactical_months or "",
            "maximum_review_interval_months": cycle.template.maximum_review_interval_months or "",
        },
    )
    assert post_resp.status_code == 302
    cycle.template.refresh_from_db()
    assert cycle.template.require_resource_envelopes is True

    # Non-admin viewer gets 403 on planning-profile.
    viewer = user_factory(role=Role.VIEWER, username="g19.viewer")
    client.force_login(viewer)
    assert client.get(profile_url).status_code == 403
