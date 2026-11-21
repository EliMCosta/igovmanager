from __future__ import annotations

from datetime import date, timedelta

import pytest
from django.contrib import admin
from django.contrib.auth import get_user_model
from django.test import RequestFactory
from django.urls import reverse
from django.utils import timezone

from core.access_control import ensure_access_catalog
from core.holders import holder_for
from core.models import (
    AccessRole,
    Holder,
    JobPosition,
    JobPositionKind,
    Position,
    Role,
    RoleAssignment,
)
from core.positions import save_position
from governance.bpm_models import ProcessCycle, ProcessModelRevision
from governance.bpms_models import ProcessDeployment
from governance.models import (
    ITProcess,
    Supplier,
    SupplierEvaluation,
)
from governance.services.bpms_engine import can_change_owner
from tests.support.it_processes import make_process


def _form_post_data(form, **overrides):
    data = {}
    for name, field in form.fields.items():
        value = form.initial.get(name, field.initial)
        if value is None:
            data[name] = ""
        elif isinstance(value, bool):
            if value:
                data[name] = "on"
        elif isinstance(value, (list, tuple)):
            if hasattr(field, "queryset"):
                data[name] = [str(getattr(item, "pk", item)) for item in value]
            else:
                import json

                data[name] = json.dumps(list(value))
        elif isinstance(value, dict):
            import json

            data[name] = json.dumps(value)
        else:
            data[name] = str(getattr(value, "pk", value))
    data.update(overrides)
    return data


@pytest.mark.django_db
def test_admin_locked_itprocess_locks_owner_holder_and_handles_owner_validation_errors(
    client, user_factory, unit, other_unit
):
    ensure_access_catalog()
    owner_user = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    owner_user.is_staff = True
    owner_user.save(update_fields=["is_staff"])
    other_user = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)

    proc_updater = user_factory(role=None)
    proc_updater.is_staff = True
    proc_updater.save(update_fields=["is_staff"])
    edit_role = AccessRole.objects.create(code="PROC_UPDATER_ADMIN", name="Process updater")
    edit_role.capabilities.set(["portfolio.processes.read", "portfolio.processes.update"])
    RoleAssignment.objects.create(user=proc_updater, role=edit_role, unit=unit)
    RoleAssignment.objects.create(user=proc_updater, role=edit_role, unit=other_unit)

    career = JobPosition.objects.create(kind=JobPositionKind.CAREER, code="ATI-ADM", name="IT Analyst")
    pos1 = save_position(Position(unit=unit, career_position=career, leadership="HEAD", occupant=owner_user))
    pos2 = save_position(
        Position(unit=unit, career_position=career, leadership="DEPUTY", occupant=other_user)
    )
    h1 = holder_for(position=pos1)
    h2 = holder_for(position=pos2)
    role_holder = Holder.objects.create(role_id=Role.GOVERNANCE_MANAGER, unit=unit)

    proc = make_process(unit, owner_user, owner_holder=h1)
    cycle = ProcessCycle.objects.create(
        process=proc,
        unit=unit,
        owner=owner_user,
        created_by=owner_user,
        title="Deployed procedure",
        problem="Need automation",
        expected_outcome="Automated",
        due_date=timezone.localdate() + timedelta(days=30),
    )
    revision = ProcessModelRevision.objects.create(
        cycle=cycle,
        purpose="TO_BE",
        title="Deployed v1",
        xml="<bpmn:definitions />",
        created_by=owner_user,
        edited_by=owner_user,
        state="APPROVED",
    )
    ProcessDeployment.objects.create(
        revision=revision,
        process=proc,
        graph={"nodes": {}, "flows": []},
        digest="0" * 64,
    )

    assert not can_change_owner(proc_updater, proc)
    assert can_change_owner(owner_user, proc)

    proc_admin = admin.site._registry[ITProcess]
    request = RequestFactory().get("/admin/")
    request.user = proc_updater
    readonly = proc_admin.get_readonly_fields(request, proc)
    assert {"owner", "owner_holder", "unit"}.issubset(set(readonly))

    change_url = reverse("admin:governance_itprocess_change", args=[proc.pk])
    client.force_login(proc_updater)
    get_resp = client.get(change_url)
    assert get_resp.status_code == 200
    form = get_resp.context["adminform"].form
    assert "owner" not in form.fields
    assert "owner_holder" not in form.fields
    assert "unit" not in form.fields

    tamper_post = _form_post_data(
        form,
        description="Updated description",
        owner=str(other_user.pk),
        owner_holder=str(h2.pk),
        unit=str(other_unit.pk),
    )
    post_resp = client.post(change_url, tamper_post)
    assert post_resp.status_code == 302
    proc.refresh_from_db()
    assert proc.description == "Updated description"
    assert proc.owner_id == owner_user.pk
    assert proc.owner_holder_id == h1.pk
    assert proc.unit_id == unit.pk

    # Legacy role-based owner_holder: clean() raises ValidationError({"owner": ...}) even though
    # "owner" is excluded by readonly_fields; ReadOnlyErrorsForm remaps it to non_field_errors.
    ITProcess.objects.filter(pk=proc.pk).update(owner=None, owner_holder=role_holder)
    role_resp = client.post(change_url, _form_post_data(form, description="Edited with legacy role"))
    assert role_resp.status_code == 200
    err_form = role_resp.context["adminform"].form
    assert any(
        "The process owner must be a person or a position, not a role." in msg
        for msg in err_form.non_field_errors()
    )

    # Unlocked (owner_user has can_change_owner=True): fields are editable and errors stay on "owner".
    ITProcess.objects.filter(pk=proc.pk).update(owner=owner_user, owner_holder=h1)
    client.force_login(owner_user)
    unlocked_get = client.get(change_url)
    assert unlocked_get.status_code == 200
    unlocked_form = unlocked_get.context["adminform"].form
    assert {"owner", "owner_holder", "unit"}.issubset(set(unlocked_form.fields))

    unlocked_post = client.post(
        change_url,
        _form_post_data(unlocked_form, owner="", owner_holder=str(role_holder.pk)),
    )
    assert unlocked_post.status_code == 200
    unlocked_err_form = unlocked_post.context["adminform"].form
    assert "owner" in unlocked_err_form.errors
    assert any(
        "The process owner must be a person or a position, not a role." in msg
        for msg in unlocked_err_form.errors["owner"]
    )


@pytest.mark.django_db
def test_admin_supplierevaluation_handles_readonly_evaluator_validation_error(client, user_factory, unit):
    eval_mgr = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    eval_mgr.is_staff = True
    eval_mgr.save(update_fields=["is_staff"])
    inactive_eval = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)

    supplier = Supplier.objects.create(legal_name="Evaluated Supplier")
    evaluation = SupplierEvaluation.objects.create(
        supplier=supplier,
        unit=unit,
        period_start=date(2026, 1, 1),
        period_end=date(2026, 1, 31),
        evaluator=inactive_eval,
        quality_score=4,
        timeliness_score=4,
        support_score=4,
        compliance_score=4,
        findings="Initial findings",
    )
    get_user_model().objects.filter(pk=inactive_eval.pk).update(is_active=False)

    change_url = reverse("admin:governance_supplierevaluation_change", args=[evaluation.pk])
    client.force_login(eval_mgr)
    get_resp = client.get(change_url)
    assert get_resp.status_code == 200
    form = get_resp.context["adminform"].form
    assert "evaluator" not in form.fields

    post_resp = client.post(change_url, _form_post_data(form, findings="Updated findings"))
    assert post_resp.status_code == 200
    err_form = post_resp.context["adminform"].form
    assert any("The selected evaluator is not active." in msg for msg in err_form.non_field_errors())
