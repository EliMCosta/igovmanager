"""Regression tests for Suppliers & Supplier Evaluations workflow hardening."""

from __future__ import annotations

from datetime import date, timedelta

import pytest
from django.core.exceptions import PermissionDenied, ValidationError
from django.urls import reverse
from django.utils import timezone

from core.models import (
    AccessRole,
    OrganizationUnit,
    Role,
    RoleAssignment,
)
from governance.forms import SupplierEvaluationForm, SupplierForm
from governance.models import (
    Contract,
    ContractObligation,
    ReferenceValue,
    ReferenceValueKind,
    Supplier,
    SupplierEvaluation,
    SupplierStatus,
)
from governance.services.oversight import (
    discard_supplier_evaluation,
    submit_supplier_evaluation,
)
from governance.services.supplier_evidence import supplier_period_evidence

pytestmark = [pytest.mark.django_db, pytest.mark.locale("en")]


def _make_role(code: str, capabilities: list[str]) -> AccessRole:
    role = AccessRole.objects.create(code=code, name=code)
    role.capabilities.add(*capabilities)
    return role


def _make_evaluation(unit, evaluator, supplier, **kwargs) -> SupplierEvaluation:
    defaults = {
        "period_start": date(2026, 1, 1),
        "period_end": date(2026, 6, 30),
        "quality_score": 4,
        "timeliness_score": 4,
        "support_score": 4,
        "compliance_score": 4,
        "findings": "Observed performance",
    }
    defaults.update(kwargs)
    return SupplierEvaluation.objects.create(
        supplier=supplier,
        unit=unit,
        evaluator=evaluator,
        **defaults,
    )


def test_htmx_draft_evidence_preview_with_unset_unit_does_not_crash(client, unit, user_factory):
    """P0 #1: Picking supplier + period without a contract or unit must not raise HTTP 500."""
    evaluator = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    supplier = Supplier.objects.create(legal_name="Alpha Services")
    Contract.objects.create(number="10", year=2026, object="Svc", supplier=supplier, unit=unit)
    client.force_login(evaluator)

    url = reverse("management:supplier-evaluation-create")
    response = client.get(
        url,
        {
            "supplier": str(supplier.pk),
            "period_start": "2026-01-01",
            "period_end": "2026-06-30",
        },
        HTTP_HX_REQUEST="true",
    )
    assert response.status_code == 200
    body = response.content.decode()
    assert "#id_unit" in body

    # Direct service guard when unit_id is None
    draft = SupplierEvaluation(
        supplier=supplier,
        unit_id=None,
        evaluator=evaluator,
        period_start=date(2026, 1, 1),
        period_end=date(2026, 6, 30),
    )
    evidence = supplier_period_evidence(draft, evaluator)
    assert evidence["obligations_total"] == 0
    assert evidence["measured"] == 0


def test_web_edit_blocks_evaluator_reassignment(client, unit, user_factory):
    """P0 #2: Web edit form disables evaluator and form.clean() rejects changing it."""
    role = _make_role(
        "EVAL_NO_REASSIGN",
        [
            "governance.supplier-evaluations.read",
            "governance.supplier-evaluations.create",
            "governance.supplier-evaluations.update",
            "contracts.suppliers.read",
        ],
    )
    evaluator = user_factory(role=None)
    other = user_factory(role=None)
    RoleAssignment.objects.create(user=evaluator, role=role, unit=unit)
    RoleAssignment.objects.create(user=other, role=role, unit=unit)
    supplier = Supplier.objects.create(legal_name="Beta Corp")
    evaluation = _make_evaluation(unit, evaluator, supplier)

    client.force_login(evaluator)
    edit_url = reverse("management:supplier-evaluation-edit", args=[evaluation.pk])
    get_resp = client.get(edit_url)
    assert get_resp.status_code == 200
    assert get_resp.context["form"].fields["evaluator"].disabled is True

    post_resp = client.post(
        edit_url,
        {
            "supplier": str(supplier.pk),
            "unit": str(unit.pk),
            "evaluator": str(other.pk),
            "period_start": "2026-01-01",
            "period_end": "2026-06-30",
            "quality_score": 4,
            "timeliness_score": 4,
            "support_score": 4,
            "compliance_score": 4,
            "findings": "Edited findings",
        },
    )
    assert post_resp.status_code == 302
    evaluation.refresh_from_db()
    assert evaluation.evaluator_id == evaluator.pk
    assert evaluation.findings == "Edited findings"

    # Direct form clean guard
    form = SupplierEvaluationForm(
        {
            "supplier": str(supplier.pk),
            "unit": str(unit.pk),
            "evaluator": str(other.pk),
            "period_start": "2026-01-01",
            "period_end": "2026-06-30",
            "quality_score": 4,
            "timeliness_score": 4,
            "support_score": 4,
            "compliance_score": 4,
            "findings": "Direct form attempt",
        },
        instance=evaluation,
    )
    assert not form.is_valid()
    assert "evaluator" in form.errors


def test_api_rbac_reassign_for_reviewer_and_complete_denied_for_manage_only(client, unit, user_factory):
    """P0 #3: Segregated reviewer can reassign via API; manage-only user gets 403 on complete."""
    manage_role = _make_role(
        "SUP_EVAL_MANAGE_ONLY",
        [
            "governance.supplier-evaluations.read",
            "governance.supplier-evaluations.create",
            "governance.supplier-evaluations.update",
            "contracts.suppliers.read",
        ],
    )
    review_role = _make_role(
        "SUP_EVAL_REVIEW_ONLY",
        [
            "governance.supplier-evaluations.read",
            "governance.supplier-evaluations.review",
            "governance.supplier-evaluations.approve",
            "governance.supplier-evaluations.reassign",
            "governance.supplier-evaluations.execute",
        ],
    )
    evaluator = user_factory(role=None)
    reviewer_a = user_factory(role=None)
    reviewer_b = user_factory(role=None)
    RoleAssignment.objects.create(user=evaluator, role=manage_role, unit=unit)
    RoleAssignment.objects.create(user=reviewer_a, role=review_role, unit=unit)
    RoleAssignment.objects.create(user=reviewer_b, role=review_role, unit=unit)

    supplier = Supplier.objects.create(legal_name="Gamma Tech")
    evaluation = _make_evaluation(
        unit,
        evaluator,
        supplier,
        action_plan="Fix SLA",
        action_due=timezone.localdate() + timedelta(days=30),
    )
    submit_supplier_evaluation(evaluation, evaluator, reviewer_a)

    # Segregated reviewer can reassign via API (previously 403)
    client.force_login(reviewer_a)
    resp = client.post(
        f"/api/v1/management/suppliers/assessments/{evaluation.pk}/reassign/",
        {"reviewer": reviewer_b.pk, "reason": "Vacation handover"},
        content_type="application/json",
    )
    assert resp.status_code == 200, resp.content
    evaluation.refresh_from_db()
    assert evaluation.reviewer_id == reviewer_b.pk

    # Approve and verify manage-only user gets 403 on complete (not 400 probing responsible)
    client.force_login(reviewer_b)
    approve_resp = client.post(f"/api/v1/management/suppliers/assessments/{evaluation.pk}/approve/")
    assert approve_resp.status_code == 200

    client.force_login(evaluator)
    complete_resp = client.post(
        f"/api/v1/management/suppliers/assessments/{evaluation.pk}/complete/",
        {
            "responsible": reviewer_b.pk,
            "notes": "Done",
            "evidence_url": "https://example.org/done",
        },
        content_type="application/json",
    )
    assert complete_resp.status_code == 403


def test_api_patch_contract_null_blocked_for_unreadable_contract(client, unit, user_factory):
    """P0 #4: Evaluator without contract read access cannot detach a locked contract via PATCH null."""
    evaluator = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    supplier = Supplier.objects.create(legal_name="Delta Systems")
    contract = Contract.objects.create(number="44", year=2026, object="Locked", supplier=supplier, unit=unit)
    evaluation = _make_evaluation(unit, evaluator, supplier, contract=contract)

    client.force_login(evaluator)
    resp = client.patch(
        f"/api/v1/management/suppliers/assessments/{evaluation.pk}/",
        {"contract": None},
        content_type="application/json",
    )
    assert resp.status_code == 403
    evaluation.refresh_from_db()
    assert evaluation.contract_id == contract.pk


def test_discard_requires_delete_capability_and_detail_hides_unauthorized_controls(client, unit, user_factory):
    """P0 #5: discard_supplier_evaluation enforces delete capability; detail gates edit/submit/discard."""
    read_only_eval = _make_role(
        "SUP_EVAL_READ_ONLY",
        ["governance.supplier-evaluations.read"],
    )
    evaluator = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    supplier = Supplier.objects.create(legal_name="Epsilon Co")
    evaluation = _make_evaluation(unit, evaluator, supplier)

    # Demote evaluator to read-only role
    RoleAssignment.objects.filter(user=evaluator).delete()
    RoleAssignment.objects.create(user=evaluator, role=read_only_eval, unit=unit)

    with pytest.raises(PermissionDenied):
        discard_supplier_evaluation(evaluation, evaluator)

    client.force_login(evaluator)
    detail = client.get(reverse("management:supplier-evaluation-detail", args=[evaluation.pk]))
    assert detail.status_code == 200
    assert detail.context["workflow"]["can_edit"] is False
    assert detail.context["workflow"]["can_submit"] is False
    assert detail.context["can_discard"] is False


def test_existing_sanction_cannot_be_silently_neutralized():
    """P0 #6: Editing an existing blocked supplier refuses clearing sanction_reference or backdating blocked_until."""
    supplier = Supplier.objects.create(
        legal_name="Blocked Inc",
        status=SupplierStatus.BLOCKED,
        sanction="BARRED",
        sanction_reason="Breach",
        sanction_reference="PROC-2026-01",
        blocked_until=timezone.localdate() + timedelta(days=60),
    )

    # Clearing sanction_reference while keeping same sanction must fail
    supplier.sanction_reference = ""
    with pytest.raises(ValidationError) as exc:
        supplier.clean()
    assert "sanction_reference" in exc.value.message_dict

    # Setting blocked_until to the past while keeping same sanction must fail
    supplier.refresh_from_db()
    supplier.blocked_until = timezone.localdate() - timedelta(days=1)
    with pytest.raises(ValidationError) as exc:
        supplier.clean()
    assert "blocked_until" in exc.value.message_dict

    # Legacy block with unchanged past blocked_until and empty reference remains editable for other fields
    legacy = Supplier.objects.create(legal_name="Legacy Blocked")
    Supplier.objects.filter(pk=legacy.pk).update(
        status=SupplierStatus.BLOCKED,
        sanction="FINE",
        sanction_reason="Legacy reason",
        sanction_reference="",
        blocked_until=timezone.localdate() - timedelta(days=5),
    )
    legacy.refresh_from_db()
    legacy.notes = "Updated note"
    legacy.save()


def test_supplier_period_evidence_scopes_unit_and_allows_segregated_reviewer(unit, user_factory):
    """P1 #7: Evidence without contract stays within evaluation.unit; segregated reviewer sees aggregates."""
    other_unit = OrganizationUnit.objects.create(code="OTHER-EVID", name="Other Evidence Unit")
    supplier = Supplier.objects.create(legal_name="Zeta Corp")
    c_here = Contract.objects.create(number="H-1", year=2026, object="Here", supplier=supplier, unit=unit)
    c_other = Contract.objects.create(
        number="O-1", year=2026, object="Other", supplier=supplier, unit=other_unit
    )
    ContractObligation.objects.create(
        contract=c_here, title="Here Obl", description="D", due_date=date(2026, 3, 1), status="PENDING"
    )
    ContractObligation.objects.create(
        contract=c_other, title="Other Obl", description="D", due_date=date(2026, 3, 1), status="PENDING"
    )

    # Multi-unit manager sees only c_here for unit-scoped evaluation (not c_other)
    multi = user_factory(role=Role.CONTRACT_MANAGER, unit=unit)
    RoleAssignment.objects.create(user=multi, role_id=Role.CONTRACT_MANAGER, unit=other_unit)
    RoleAssignment.objects.create(user=multi, role_id=Role.GOVERNANCE_MANAGER, unit=unit)
    evaluation = _make_evaluation(unit, multi, supplier)

    evidence = supplier_period_evidence(evaluation, multi)
    assert evidence["obligations_total"] == 1

    # Segregated reviewer without contract read gets aggregates_only=True
    review_role = _make_role(
        "SUP_REV_EVID",
        [
            "governance.supplier-evaluations.read",
            "governance.supplier-evaluations.review",
            "governance.supplier-evaluations.approve",
        ],
    )
    reviewer = user_factory(role=None)
    RoleAssignment.objects.create(user=reviewer, role=review_role, unit=unit)
    rev_evidence = supplier_period_evidence(evaluation, reviewer)
    assert rev_evidence["aggregates_only"] is True
    assert rev_evidence["obligations_total"] == 1
    assert rev_evidence["reviews"] == []


def test_legacy_unit_mismatched_evaluation_editable_and_locked_contract_hides_unit(
    client, unit, user_factory
):
    """P1 #8: Legacy unit-mismatched evaluation edits work via web & API; locked contract disables supplier."""
    other_unit = OrganizationUnit.objects.create(code="LEG-OTHER", name="Legacy Other Unit")
    evaluator = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    supplier = Supplier.objects.create(legal_name="Eta Ltd")
    contract = Contract.objects.create(
        number="L-1", year=2026, object="Legacy", supplier=supplier, unit=other_unit
    )
    evaluation = _make_evaluation(unit, evaluator, supplier)
    # Create legacy unit mismatch directly in DB (as historical rows pre-dating unit derivation)
    SupplierEvaluation.objects.filter(pk=evaluation.pk).update(contract=contract)
    evaluation.refresh_from_db()

    client.force_login(evaluator)
    edit_url = reverse("management:supplier-evaluation-edit", args=[evaluation.pk])
    get_resp = client.get(edit_url)
    assert get_resp.status_code == 200
    form = get_resp.context["form"]
    assert form.fields["contract"].disabled is True
    assert form.fields["supplier"].disabled is True
    assert form.initial.get("unit") != other_unit.pk

    # Web POST succeeds preserving unit
    post_resp = client.post(
        edit_url,
        {
            "period_start": "2026-01-01",
            "period_end": "2026-06-30",
            "quality_score": 5,
            "timeliness_score": 4,
            "support_score": 4,
            "compliance_score": 4,
            "findings": "Updated legacy findings",
        },
    )
    assert post_resp.status_code == 302
    evaluation.refresh_from_db()
    assert evaluation.unit_id == unit.pk
    assert evaluation.findings == "Updated legacy findings"

    # API PUT succeeds without 403 on contract.unit_id
    put_resp = client.put(
        f"/api/v1/management/suppliers/assessments/{evaluation.pk}/",
        {
            "supplier": str(supplier.pk),
            "contract": str(contract.pk),
            "unit": str(unit.pk),
            "evaluator": evaluator.pk,
            "period_start": "2026-01-01",
            "period_end": "2026-06-30",
            "quality_score": 5,
            "timeliness_score": 5,
            "support_score": 4,
            "compliance_score": 4,
            "findings": "API PUT legacy findings",
        },
        content_type="application/json",
    )
    assert put_resp.status_code == 200, put_resp.content
    evaluation.refresh_from_db()
    assert evaluation.unit_id == unit.pk


def test_contract_linked_evaluation_cannot_drift_unit_via_api_or_form(client, unit, user_factory):
    """Contract-linked evaluation unit cannot be changed via API PATCH/PUT or direct SupplierEvaluationForm."""
    other_unit = OrganizationUnit.objects.create(code="DRIFT-U2", name="Drift Unit 2")
    evaluator = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    RoleAssignment.objects.create(user=evaluator, role_id=Role.GOVERNANCE_MANAGER, unit=other_unit)
    supplier = Supplier.objects.create(legal_name="Drift Corp")
    contract = Contract.objects.create(number="DR-1", year=2026, object="Drift", supplier=supplier, unit=unit)
    evaluation = _make_evaluation(unit, evaluator, supplier, contract=contract)

    client.force_login(evaluator)
    patch_resp = client.patch(
        f"/api/v1/management/suppliers/assessments/{evaluation.pk}/",
        {"unit": str(other_unit.pk)},
        content_type="application/json",
    )
    assert patch_resp.status_code == 400
    assert "unit" in patch_resp.json()["error"]["detail"]

    put_resp = client.put(
        f"/api/v1/management/suppliers/assessments/{evaluation.pk}/",
        {
            "supplier": str(supplier.pk),
            "contract": str(contract.pk),
            "unit": str(other_unit.pk),
            "evaluator": evaluator.pk,
            "period_start": "2026-01-01",
            "period_end": "2026-06-30",
            "quality_score": 4,
            "timeliness_score": 4,
            "support_score": 4,
            "compliance_score": 4,
            "findings": "Attempted unit drift",
        },
        content_type="application/json",
    )
    assert put_resp.status_code == 400
    assert "unit" in put_resp.json()["error"]["detail"]

    form = SupplierEvaluationForm(
        {
            "supplier": str(supplier.pk),
            "contract": str(contract.pk),
            "unit": str(other_unit.pk),
            "evaluator": str(evaluator.pk),
            "period_start": "2026-01-01",
            "period_end": "2026-06-30",
            "quality_score": 4,
            "timeliness_score": 4,
            "support_score": 4,
            "compliance_score": 4,
            "findings": "Direct form unit drift",
        },
        instance=evaluation,
    )
    assert not form.is_valid()
    assert "unit" in form.errors

    evaluation.refresh_from_db()
    assert evaluation.unit_id == unit.pk


def test_edit_assigned_evaluation_when_supplier_has_no_contract_in_unit(client, unit, user_factory):
    """P1 #9: Evaluator can still edit assigned evaluation even if supplier has no contracts in unit."""
    evaluator = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    supplier = Supplier.objects.create(legal_name="No Contract Supplier")
    evaluation = _make_evaluation(unit, evaluator, supplier)

    client.force_login(evaluator)
    edit_url = reverse("management:supplier-evaluation-edit", args=[evaluation.pk])
    resp = client.post(
        edit_url,
        {
            "supplier": str(supplier.pk),
            "unit": str(unit.pk),
            "period_start": "2026-01-01",
            "period_end": "2026-06-30",
            "quality_score": 5,
            "timeliness_score": 5,
            "support_score": 5,
            "compliance_score": 5,
            "findings": "Updated without contract",
        },
    )
    assert resp.status_code == 302

    patch_resp = client.patch(
        f"/api/v1/management/suppliers/assessments/{evaluation.pk}/",
        {"findings": "API updated without contract"},
        content_type="application/json",
    )
    assert patch_resp.status_code == 200, patch_resp.content


def test_inactive_category_punctuation_tax_id_and_api_missing_unit(client, unit, user_factory):
    """P1 #11: Inactive supplier category rejected, punctuation-only tax_id rejected, API requires unit."""
    active_cat = ReferenceValue.objects.create(
        kind=ReferenceValueKind.SUPPLIER_CATEGORY, code="CAT_ACT", label="Active Cat", active=True
    )
    inactive_cat = ReferenceValue.objects.create(
        kind=ReferenceValueKind.SUPPLIER_CATEGORY, code="CAT_INACT", label="Inactive Cat", active=False
    )

    # SupplierForm hides inactive category on create
    create_form = SupplierForm()
    cat_pks = set(create_form.fields["category"].queryset.values_list("pk", flat=True))
    assert active_cat.pk in cat_pks
    assert inactive_cat.pk not in cat_pks

    # Model clean rejects assigning inactive category
    s = Supplier(legal_name="Cat Test", category=inactive_cat)
    with pytest.raises(ValidationError) as exc:
        s.clean()
    assert "category" in exc.value.message_dict

    # Punctuation-only tax_id rejected
    s_punct = Supplier(legal_name="Punct Test", tax_id="---", tax_country="BR")
    with pytest.raises(ValidationError) as exc:
        s_punct.clean()
    assert "tax_id" in exc.value.message_dict

    # Duplicate tax_id (exact and punctuation variant) rejected as ValidationError
    Supplier.objects.create(legal_name="Dup 1", tax_id="12.345.678/0001-95", tax_country="BR")
    with pytest.raises(ValidationError) as exc:
        Supplier.objects.create(legal_name="Dup 2", tax_id="12345678000195", tax_country="BR")
    assert "tax_id" in exc.value.message_dict

    # API evaluation POST without contract or unit reports unit error
    manager = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    supplier = Supplier.objects.create(legal_name="Unit Req Supplier")
    Contract.objects.create(number="UR-1", year=2026, object="O", supplier=supplier, unit=unit)
    client.force_login(manager)
    resp = client.post(
        "/api/v1/management/suppliers/assessments/",
        {
            "supplier": str(supplier.pk),
            "evaluator": manager.pk,
            "period_start": "2026-01-01",
            "period_end": "2026-06-30",
            "quality_score": 4,
            "timeliness_score": 4,
            "support_score": 4,
            "compliance_score": 4,
            "findings": "Missing unit",
        },
        content_type="application/json",
    )
    assert resp.status_code == 400
    assert "unit" in resp.json()["error"]["detail"]


def test_api_filters_http_methods_and_template_polish(client, unit, user_factory):
    """P1 #12/#13/#14 & P2 #15/#16/#17: API filters, HTTP 405, inspector link hiding, notes & tax_id UI."""
    manager = user_factory(role=Role.CONTRACT_MANAGER)
    RoleAssignment.objects.create(user=manager, role_id=Role.GOVERNANCE_MANAGER, unit=unit)
    inspector = user_factory(role=Role.CONTRACT_INSPECTOR, unit=unit)
    s_open = Supplier.objects.create(legal_name="Open Supplier", notes="Important note here")
    s_blocked = Supplier.objects.create(
        legal_name="Blocked Supplier",
        tax_id="99887766",
        tax_country="US",
        status=SupplierStatus.BLOCKED,
        sanction="FINE",
        sanction_reason="Reason",
        sanction_reference="REF-99",
    )
    contract = Contract.objects.create(number="55", year=2026, object="Work", supplier=s_open, unit=unit)
    evaluation = _make_evaluation(unit, manager, s_open, contract=contract)

    # SupplierViewSet query filters + 409 on protected delete
    client.force_login(manager)
    r_blocked = client.get("/api/v1/portfolio/suppliers/?currently_blocked=true")
    assert r_blocked.status_code == 200
    assert [row["id"] for row in r_blocked.json()["results"]] == [str(s_blocked.pk)]

    r_search = client.get("/api/v1/portfolio/suppliers/?q=Open")
    assert [row["id"] for row in r_search.json()["results"]] == [str(s_open.pk)]

    r_del = client.delete(f"/api/v1/portfolio/suppliers/{s_open.pk}/")
    assert r_del.status_code == 409

    # SupplierEvaluationViewSet query filters
    r_eval = client.get(
        f"/api/v1/management/suppliers/assessments/?supplier={s_open.pk}&contract={contract.pk}&state=DRAFT"
    )
    assert r_eval.status_code == 200
    assert [row["id"] for row in r_eval.json()["results"]] == [str(evaluation.pk)]

    # HTTP method enforcement
    assert client.post(reverse("management:supplier-list")).status_code == 405
    assert client.post(reverse("management:supplier-detail", args=[s_open.pk])).status_code == 405
    assert client.post(reverse("management:supplier-evaluation-list")).status_code == 405
    assert client.post(reverse("management:supplier-evaluation-detail", args=[evaluation.pk])).status_code == 405

    # Web evaluation list preserves hidden supplier/contract filters & shows active labels
    list_resp = client.get(
        f"{reverse('management:supplier-evaluation-list')}?supplier={s_open.pk}&contract={contract.pk}"
    )
    assert list_resp.status_code == 200
    list_html = list_resp.content.decode()
    assert f'name="supplier" value="{s_open.pk}"' in list_html
    assert f'name="contract" value="{contract.pk}"' in list_html
    assert "Supplier performance" in list_html

    # Supplier detail shows notes, omits empty tax_id chip, and hides evaluations link for CONTRACT_INSPECTOR
    mgr_detail = client.get(reverse("management:supplier-detail", args=[s_open.pk])).content.decode()
    assert "Important note here" in mgr_detail
    assert '<span class="ui-chip"></span>' not in mgr_detail
    assert "Contracts in your scope" in mgr_detail
    assert "View evaluations" in mgr_detail

    client.force_login(inspector)
    insp_detail = client.get(reverse("management:supplier-detail", args=[s_open.pk]))
    assert insp_detail.status_code == 200
    insp_html = insp_detail.content.decode()
    assert "View evaluations" not in insp_html
    assert reverse("management:supplier-evaluation-list") not in insp_html
