"""Synthetic acquisition fixture for an explicitly selected acceptance database."""

import json
import os
from pathlib import Path
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.test import Client
from django.utils import timezone

from core.models import AccessRole, Capability, OrganizationUnit, RoleAssignment, UserIdentity
from governance.models import Contract, Supplier

output = Path(os.environ["ACQUISITION_FIXTURE"])
suffix = uuid4().hex[:10]
actor = get_user_model().objects.create_user(username=f"acquisition-{suffix}")
UserIdentity.objects.filter(user=actor).update(preferred_language="en")
role = AccessRole.objects.create(code=f"ACQ-{suffix}", name="Acquisition acceptance operator")
role.capabilities.set(
    Capability.objects.filter(
        code__in=[
            "management.acquisition-catalogs.read",
            "management.acquisition-catalogs.import",
            "management.acquisition-catalogs.publish",
            "management.acquisition-catalogs.execute",
            "contracts.records.read",
            "contracts.records.update",
        ]
    )
)
RoleAssignment.objects.create(user=actor, role=role, unit=None)
unit = OrganizationUnit.objects.create(code=f"ACQ-{suffix}", name="Acquisition acceptance unit")
supplier, _ = Supplier.objects.get_or_create(
    tax_id="11222333000181", defaults={"tax_country": "BR", "legal_name": "Acceptance supplier"}
)
contract = Contract.objects.create(
    number=f"ACQ-{suffix}",
    year=timezone.localdate().year,
    unit=unit,
    supplier=supplier,
    object="Acquisition classification acceptance",
)
client = Client()
client.force_login(actor)
output.write_text(json.dumps({"session": client.cookies["sessionid"].value, "contract": str(contract.pk)}))

if os.environ.get("ACQUISITION_EXECUTION_FIXTURE"):
    from core.models import GovernanceSettings
    from governance.models import (
        ContractInstrument,
        ICTPlanKind,
        PlanningMode,
        PlanningNeed,
        PlanningNeedCampaign,
    )
    from tests.support.planning import (
        _approved_foundation,
        _cycle,
        _revision,
        _strategic_content,
        _tactical_content,
    )

    # The execution journey verifies inherited BRL amounts; installations start
    # without a currency until an administrator explicitly configures one.
    profile = GovernanceSettings.load()
    profile.currency = "BRL"
    profile.save(update_fields=["currency"])
    role.capabilities.set(Capability.objects.all())
    approver = get_user_model().objects.create_user(
        username=f"acquisition-approver-{suffix}", is_superuser=True, is_staff=True
    )
    cycle = _cycle(mode=PlanningMode.CONSOLIDATED, manager=actor, approver=approver, suffix=suffix)
    foundation, need = _approved_foundation(cycle, actor, approver, unit)
    revision = _revision(cycle.plans.get(kind=ICTPlanKind.CONSOLIDATED), foundation, actor)
    objective, indicator = _strategic_content(revision, actor)
    action, _, _ = _tactical_content(revision, objective, need, actor)
    PlanningNeed.objects.filter(pk=need.pk).update(state="DRAFT")
    PlanningNeedCampaign.objects.filter(pk=need.campaign_id).update(state="OPEN")
    instrument = ContractInstrument.objects.create(
        contract=contract,
        instrument_type="ORIGINAL",
        sequence=0,
        signed_at="2026-01-01",
        start_date="2026-01-01",
        end_date="2027-12-31",
    )
    # Whoever recorded a receipt cannot accept it, so acceptance runs in a second session.
    acceptor = get_user_model().objects.create_user(username=f"acquisition-acceptor-{suffix}")
    UserIdentity.objects.filter(user=acceptor).update(preferred_language="en")
    RoleAssignment.objects.create(user=acceptor, role=role, unit=None)
    acceptor_client = Client()
    acceptor_client.force_login(acceptor)
    payload = json.loads(output.read_text())
    payload.update(
        need=str(need.pk),
        action=str(action.pk),
        instrument=str(instrument.pk),
        acceptor_session=acceptor_client.cookies["sessionid"].value,
    )
    output.write_text(json.dumps(payload))
