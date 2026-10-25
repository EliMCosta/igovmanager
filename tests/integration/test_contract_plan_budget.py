from datetime import date
from decimal import Decimal

import pytest
from django.core.exceptions import ValidationError
from django.urls import reverse

from governance import models as m
from governance.services import planning, planning_tactical
from governance.services.contracts import committed_by_item, contract_budget_items, item_totals
from governance.services.planning_assurance import committed_budget_issues
from tests.support.contract_integrity import contract_case as _contract_case
from tests.support.contract_integrity import financial_entry
from tests.support.planning import _approve_plan, _decision
from tests.support.planning_workspace import charged as _charged
from tests.support.planning_workspace import planning_case as _planning_case

charged = _charged
planning_case = _planning_case
contract_case = _contract_case

pytestmark = pytest.mark.django_db


def _entry(contract, entry_type, amount, reference, item, **kwargs):
    return financial_entry(
        contract, entry_type, amount, reference, budget_item=item, fiscal_year=item.fiscal_year, **kwargs
    )


def _second_contract(contract, number):
    return m.Contract.objects.create(
        number=number, year=2026, object="Other", supplier=contract.supplier, unit=contract.unit
    )


def test_commitments_are_capped_by_the_plan_budget_item(charged):
    *_, action, item, contract = charged
    assert list(contract_budget_items(contract, item.fiscal_year)) == [item]
    _entry(contract, "COMMITMENT", "60000", "NE-1", item)
    other = _second_contract(contract, "BUDGET-2")
    m.PlanningAction.contracts.through.objects.create(planningaction=action, contract=other)
    with pytest.raises(ValidationError, match="annual limit"):
        _entry(other, "COMMITMENT", "40000.01", "NE-2", item)
    _entry(other, "COMMITMENT", "40000", "NE-2", item)  # exactly the limit
    assert item_totals(item)["committed"] == Decimal("100000")


def test_linked_contracts_must_charge_an_eligible_item(charged):
    *_, item, contract = charged
    with pytest.raises(ValidationError, match="budget item"):
        financial_entry(contract, "COMMITMENT", "10", "NE-NONE", fiscal_year=item.fiscal_year)
    with pytest.raises(ValidationError, match="budget item"):
        financial_entry(
            contract,
            "COMMITMENT",
            "10",
            "NE-YEAR",
            budget_item=item,
            occurred_on=date(item.fiscal_year + 1, 1, 5),
            fiscal_year=item.fiscal_year + 1,
        )
    unlinked = _second_contract(contract, "BUDGET-FREE")
    with pytest.raises(ValidationError, match="budget item"):
        _entry(unlinked, "COMMITMENT", "10", "NE-FOREIGN", item)
    financial_entry(unlinked, "COMMITMENT", "10", "NE-FREE")  # outside the plan
    with pytest.raises(ValidationError, match="adjustment"):
        _entry(contract, "ADJUSTMENT", "10", "ADJ", item)


def test_obligations_follow_commitments_and_reversals_keep_the_item(charged):
    *_, item, contract = charged
    commitment = _entry(contract, "COMMITMENT", "1000", "NE-1", item)
    with pytest.raises(ValidationError, match="committed on the budget item"):
        _entry(contract, "SETTLEMENT", "1000.01", "NL-1", item)
    _entry(contract, "SETTLEMENT", "800", "NL-1", item)
    with pytest.raises(ValidationError, match="recognized on the budget item"):
        _entry(contract, "PAYMENT", "900", "OB-1", item)
    reversal = financial_entry(contract, "REVERSAL", "200", "EST-1", reversal_of=commitment)
    assert reversal.budget_item_id == item.pk
    with pytest.raises(ValidationError, match="Reverse the later entries first"):
        financial_entry(contract, "REVERSAL", "1", "EST-2", reversal_of=commitment)
    assert item_totals(item, contract=contract) == {
        "committed": Decimal("800"),
        "settled": Decimal("800"),
        "paid": Decimal("0"),
    }
    commitment.budget_item = None
    with pytest.raises(ValidationError, match="linked reversal"):
        commitment.save()


def test_copied_revision_drops_absence_declarations_its_items_contradict(charged):
    manager, _, revision, *_ = charged
    m.ICTPlanRevision.objects.filter(pk=revision.pk).update(
        no_budget_reason="No budget forecast.", no_personnel_reason="No personnel forecast."
    )
    revised = planning.create_plan_revision(revision.plan, manager)
    # The copy kept the budget (and personnel) items, so declaring there are none
    # would contradict the copy and block its submission.
    assert revised.planningbudgetitems.exists()
    assert revised.no_budget_reason == ""
    assert revised.no_personnel_reason == ""


def test_plan_revisions_keep_what_contracts_committed(charged):
    manager, approver, revision, action, item, contract = charged
    _entry(contract, "COMMITMENT", "70000", "NE-1", item)
    revised = planning.create_plan_revision(revision.plan, manager)
    new_item = revised.planningbudgetitems.get()
    assert committed_budget_issues(revised) == []
    type(new_item).objects.filter(pk=new_item.pk).update(planned_amount=Decimal("50000"))
    assert len(committed_budget_issues(revised)) == 1
    type(new_item).objects.filter(pk=new_item.pk).update(planned_amount=Decimal("80000"))
    # The approval workflow of revisions is covered elsewhere; only the states in force matter here.
    m.ICTPlanRevision.objects.filter(pk=revision.pk).update(state="SUPERSEDED")
    m.ICTPlanRevision.objects.filter(pk=revised.pk).update(state="APPROVED")
    new_item.refresh_from_db()

    # The earlier commitment counts against the item in force, which is the only one chargeable.
    assert list(contract_budget_items(contract, item.fiscal_year)) == [new_item]
    assert item_totals(new_item)["committed"] == Decimal("70000")
    # The batched form labels read the same history.
    assert committed_by_item([new_item, item]) == {new_item.pk: Decimal("70000"), item.pk: Decimal("70000")}
    with pytest.raises(ValidationError, match="annual limit"):
        _entry(contract, "COMMITMENT", "10000.01", "NE-2", new_item)
    with pytest.raises(ValidationError, match="budget item"):
        _entry(contract, "COMMITMENT", "1", "NE-OLD", item)
    _entry(contract, "SETTLEMENT", "70000", "NL-1", new_item)  # obligations reach earlier commitments


def test_a_text_edit_of_a_recorded_commitment_saves_after_its_item_limit_drops(charged):
    manager, approver, revision, action, item, contract = charged
    commitment = _entry(contract, "COMMITMENT", "70000", "NE-1", item)
    revised = planning.create_plan_revision(revision.plan, manager)
    new_item = revised.planningbudgetitems.get()
    type(new_item).objects.filter(pk=new_item.pk).update(planned_amount=Decimal("50000"))
    m.ICTPlanRevision.objects.filter(pk=revision.pk).update(state="SUPERSEDED")
    m.ICTPlanRevision.objects.filter(pk=revised.pk).update(state="APPROVED")

    # The amount was checked when it was recorded and cannot change: fixing a typo is not a new commitment.
    commitment.refresh_from_db()
    commitment.description = "Typo fixed"
    commitment.save()
    commitment.refresh_from_db()
    assert commitment.description == "Typo fixed"
    with pytest.raises(ValidationError, match="annual limit"):
        _entry(contract, "COMMITMENT", "1", "NE-2", new_item)


def test_reversals_and_edits_follow_the_item_across_revisions(planning_case, contract_case):
    manager, approver, _, _, _, revision, action = planning_case
    contract = contract_case[2]
    action.contracts.add(contract)
    item = revision.planningbudgetitems.get()
    first_credit, second_credit = (
        m.BudgetAppropriation.objects.create(
            fiscal_year=item.fiscal_year,
            unit=contract.unit,
            code=code,
            name=code,
            initial_amount=Decimal("500000"),
        )
        for code in ("CREDIT-A", "CREDIT-B")
    )
    type(item).objects.filter(pk=item.pk).update(appropriation=first_credit)
    type(item).objects.filter(pk=item.pk).update(planned_amount=Decimal("90000"))
    licences = m.PlanningBudgetItem.objects.create(
        plan_revision=revision,
        action=action,
        fiscal_year=item.fiscal_year,
        category="Licences",
        expense_nature="3.3.90.40",
        planned_amount=Decimal("10000"),
    )
    planning.submit_plan_revision(revision, manager, approver)
    _approve_plan(revision, approver, **_decision("ATA-LINEAGE"))
    item.refresh_from_db()
    commitment = _entry(contract, "COMMITMENT", "70000", "NE-1", item)
    _entry(contract, "COMMITMENT", "1000", "NE-LIC", licences)
    financial_entry(contract, "REVERSAL", "100", "EST-1", reversal_of=commitment)
    assert commitment.appropriation_id == first_credit.pk

    revised = planning.create_plan_revision(revision.plan, manager)
    new_item = revised.planningbudgetitems.get(category=item.category)
    type(new_item).objects.filter(pk=new_item.pk).update(appropriation=second_credit)
    m.ICTPlanRevision.objects.filter(pk=revision.pk).update(state="SUPERSEDED")
    m.ICTPlanRevision.objects.filter(pk=revised.pk).update(state="APPROVED")

    # Editing the earlier commitment keeps it, and its reversal, on the appropriation it charged.
    commitment.refresh_from_db()
    commitment.notes = "Corrected notes"
    commitment.save()
    commitment.refresh_from_db()
    assert commitment.appropriation_id == first_credit.pk
    assert second_credit.committed() == Decimal("0")

    # The reversal order holds on the item across its revisions, not only on the revision-1 item.
    _entry(contract, "SETTLEMENT", "69900", "NL-1", new_item)
    with pytest.raises(ValidationError, match="Reverse the later entries first"):
        financial_entry(contract, "REVERSAL", "1", "EST-2", reversal_of=commitment)


def test_contract_screens_and_api_charge_the_plan_budget(charged, contract_case, client):
    *_, item, contract = charged
    actor = contract_case[0]
    client.force_login(actor)
    form = client.get(reverse("management:financial-create", args=[contract.pk])).context["form"]
    assert list(form.fields["budget_item"].queryset) == [item]
    data = {
        "entry_type": "COMMITMENT",
        "budget_item": str(item.pk),
        "reference": "NE-UI",
        "occurred_on": f"{item.fiscal_year}-01-10",
        "amount": "250",
    }
    assert client.post(reverse("management:financial-create", args=[contract.pk]), data).status_code == 302
    [row] = client.get(reverse("management:contract-detail", args=[contract.pk])).context["budget_rows"]
    assert (row["available"], row["own"]["committed"]) == (Decimal("99750"), Decimal("250"))

    url = "/api/v1/portfolio/contracts/financial-entries/"
    other = _second_contract(contract, "BUDGET-API")
    entry = m.FinancialEntry.objects.get(reference="NE-UI")
    response = client.patch(f"{url}{entry.pk}/", {"contract": str(other.pk)}, content_type="application/json")
    assert response.status_code == 400 and "contract" in response.json()["error"]["detail"]
    over = {**data, "contract": str(contract.pk), "reference": "NE-API", "amount": "99750.01"}
    assert client.post(url, over, content_type="application/json").status_code == 400


def test_monitoring_freezes_contract_amounts_and_panels_add_them(charged, client):
    manager, approver, revision, action, item, contract = charged
    period = revision.monitoring_periods.order_by("period_start").first()
    m.PlanningBudgetItem.objects.filter(pk=item.pk).update(fiscal_year=period.period_end.year)
    item.refresh_from_db()
    day = {"occurred_on": period.period_end}
    _entry(contract, "COMMITMENT", "30000", "NE-1", item, **day)
    _entry(contract, "SETTLEMENT", "20000", "NL-1", item, **day)
    m.PlanningBudgetExecution.objects.create(
        period=period,
        budget_item=item,
        committed_amount=Decimal("5000"),
        executed_amount=Decimal("1000"),
        updated_by=manager,
    )
    [live] = planning.contract_budget_rows(period)
    assert (live["committed"], live["settled"]) == (Decimal("30000"), Decimal("20000"))
    client.force_login(manager)
    groups = client.get(reverse("management:planning-monitoring-detail", args=[period.pk])).context[
        "monitoring_groups"
    ]
    [budget] = next(row for group in groups for row in group["rows"] if row["item"] == action)[
        "contract_budget"
    ]
    assert (budget["item"], budget["committed"]) == (item, Decimal("30000"))

    # Freeze the report as submission does; the completeness rules of submission are covered elsewhere.
    frozen = planning._json_ready(planning.monitoring_payload(period))
    period.snapshot = {"restricted": frozen, "internal": frozen}
    period.content_hash = planning._hash(frozen)
    m.PlanningMonitoringPeriod.objects.filter(pk=period.pk).update(
        snapshot=period.snapshot, content_hash=period.content_hash, state="REVIEW"
    )
    period.refresh_from_db()
    # Later entries reach the next report without changing the submitted one.
    _entry(contract, "SETTLEMENT", "10000", "NL-2", item, **day)
    assert planning._hash(planning.monitoring_payload(period)) == period.content_hash
    m.PlanningMonitoringPeriod.objects.filter(pk=period.pk).update(state="APPROVED")
    [row] = planning_tactical.resources_panels(revision)["execution"]
    assert (row["committed"], row["executed"]) == (Decimal("35000"), Decimal("21000"))
    assert (row["contract_committed"], row["contract_executed"]) == (Decimal("30000"), Decimal("20000"))


def test_contract_and_finance_screens_mask_a_restricted_plan_action(
    charged, contract_case, client, user_factory
):
    from core.models import Role
    from governance.services import finance_imports
    from governance.services.export_registry import RESOURCES

    *_, action, item, contract = charged
    m.PlanningAction.objects.filter(pk=action.pk).update(visibility="RESTRICTED", title="Secret action title")
    _entry(contract, "COMMITMENT", "250", "NE-R", item)
    # The contract manager has no access to the plan: the balances stay, the action does not.
    client.force_login(contract_case[0])
    page = client.get(reverse("management:contract-detail", args=[contract.pk]))
    html = page.content.decode()
    assert page.context["budget_rows"] and "Restricted" in html
    assert "Secret action title" not in html and action.code not in html
    form = client.get(reverse("management:financial-create", args=[contract.pk])).context["form"]
    assert form.fields["budget_item"].label_from_instance(item).startswith("Restricted · ")
    reader = user_factory(role=Role.BUDGET_MANAGER, unit=contract.unit)
    from core.models import RoleAssignment

    RoleAssignment.objects.create(user=reader, role_id="TEST_CONTRACT_FINANCE", unit=contract.unit)
    m.BudgetAppropriation.objects.create(
        fiscal_year=item.fiscal_year,
        unit=contract.unit,
        code="IT-01",
        name="IT",
        initial_amount=Decimal("1000"),
    )
    client.force_login(reader)
    listing = client.get(reverse("management:finance-entry-list")).content.decode()
    assert "NE-R" in listing and action.code not in listing
    direct = client.get(reverse("management:finance-entry-create")).context["form"].fields["budget_item"]
    assert [direct.label_from_instance(choice)[:13] for choice in direct.queryset] == ["Restricted · "]
    entries = RESOURCES["FINANCIAL_ENTRIES"]
    [row] = entries.rows(entries.records(reader))
    assert f"Restricted · {item.category}" in row and not any(action.code in str(cell) for cell in row)
    # The import does not confirm the restricted action either.
    header = "entry_type;reference;occurred_on;amount;contract;budget_action;budget_category"
    line = f"COMMITMENT;NE-CSV;{item.fiscal_year}-01-10;10;{contract.display_number};{action.code};{item.category}"
    [result] = finance_imports.import_entries(reader, f"{header}\n{line}".encode(), commit=False)
    assert result["error"] == f"Budget item not found: {action.code}."


def test_the_action_api_lists_only_the_contracts_the_reader_reads(
    planning_case, contract_case, client, user_factory, other_unit
):
    from core.models import Role, RoleAssignment
    from tests.support.planning_workspace import add_team_member

    *_, cycle, _, _, _, action = planning_case
    contract = contract_case[2]
    foreign = _second_contract(contract, "FOREIGN-1")
    m.Contract.objects.filter(pk=foreign.pk).update(unit=other_unit)
    action.contracts.add(contract, foreign)
    planner = user_factory(role=Role.GOVERNANCE_MANAGER)  # Plans everywhere, reads contracts of one unit.
    RoleAssignment.objects.create(user=planner, role=Role.CONTRACT_MANAGER, unit=contract.unit)
    add_team_member(cycle, planner)
    client.force_login(planner)
    payload = client.get(f"/api/v1/management/planning/actions/{action.pk}/").json()
    assert payload["contracts"] == [str(contract.pk)]


def test_the_import_reads_the_restricted_actions_once_per_file(charged, contract_case, user_factory):
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    from core.models import Role
    from governance.services import finance_imports

    *_, action, item, contract = charged
    m.PlanningAction.objects.filter(pk=action.pk).update(visibility="RESTRICTED")
    reader = user_factory(role=Role.BUDGET_MANAGER, unit=contract.unit)
    from core.models import RoleAssignment

    RoleAssignment.objects.create(user=reader, role_id="TEST_CONTRACT_FINANCE", unit=contract.unit)
    header = "entry_type;reference;occurred_on;amount;contract;budget_action;budget_category"

    def queries(rows):
        lines = [
            f"COMMITMENT;NE-{i};{item.fiscal_year}-01-10;10;{contract.display_number};{action.code};{item.category}"
            for i in range(rows)
        ]
        with CaptureQueriesContext(connection) as captured:
            results = finance_imports.import_entries(
                reader, "\n".join([header, *lines]).encode(), commit=False
            )
        assert {result["error"] for result in results} == {f"Budget item not found: {action.code}."}
        return len(captured)

    one, five = queries(1), queries(5)
    # Each further row costs only its own lookups, not the restricted-action check again.
    assert (
        five - one
    ) / 4 <= 10  # Separate financial scopes add two lookups; repeated restricted-action checks cost 20.


def test_a_listed_link_follows_the_revision_in_force_and_an_award_link_stays(planning_case, contract_case):
    from tests.support.planning_value import investment, procurement

    manager, approver, cycle, foundation, _, revision, action = planning_case
    assert m.PlanningCycle.objects.get(pk=cycle.pk).current_foundation_id == foundation.pk
    # Match the stale instance returned by fresh PostgreSQL fixture preparation;
    # the shared SQLite world otherwise hides this loss of the approved basis.
    cycle.current_foundation = None
    listed = contract_case[2]
    action.contracts.add(listed)
    _, assessment, *_ = investment(planning_case)  # approves the revision
    assert m.PlanningCycle.objects.get(pk=cycle.pk).current_foundation_id == foundation.pk
    item = revision.planningbudgetitems.get()
    record = procurement(planning_case, assessment, amount=60000)
    awarded = _second_contract(listed, "AWARDED-1")
    m.ProcurementLot.objects.filter(procurement=record).update(state="AWARDED", contract=awarded)
    assert list(contract_budget_items(listed)) == [item]  # listed, it serves the action
    _entry(listed, "COMMITMENT", "1000", "NE-BEFORE", item)
    revised = planning.create_plan_revision(revision.plan, manager)
    new_action = revised.planningactions.get(code=action.code)
    new_action.contracts.remove(listed)  # the planner detaches the contract in the new revision
    # The detached link is content: the revision is deliberated again.
    assert planning.submit_plan_revision(revised, manager, approver).state == "APPRAISAL"
    _approve_plan(revised, approver, **_decision("ATA-DETACH"))
    new_item = revised.planningbudgetitems.get()
    # D4: a contract picked from the list serves the action while the revision in force lists it (S08-03);
    # one awarded a lot of a procurement the action funds keeps serving it.
    assert list(contract_budget_items(listed)) == []
    assert list(contract_budget_items(awarded)) == [new_item]
    with pytest.raises(ValidationError, match="budget item"):
        financial_entry(awarded, "COMMITMENT", "10", "NE-AWARDED", fiscal_year=item.fiscal_year)
    # Detached, it commits no more on the action, but executes what it committed before, within it.
    with pytest.raises(ValidationError, match="budget item"):
        _entry(listed, "COMMITMENT", "10", "NE-AFTER", new_item)
    _entry(listed, "SETTLEMENT", "800", "NL-BEFORE", new_item)
    with pytest.raises(ValidationError, match="committed on the budget item"):
        _entry(listed, "SETTLEMENT", "200.01", "NL-OVER", new_item)
    _entry(listed, "PAYMENT", "800", "OB-BEFORE", new_item)
    assert item_totals(new_item, contract=listed) == {
        "committed": Decimal("1000"),
        "settled": Decimal("800"),
        "paid": Decimal("800"),
    }


def test_contracts_charge_the_last_revision_of_a_plan_out_of_force(charged):
    *_, revision, action, item, contract = charged
    # What a strategic approval that no longer holds a tactical plan does to it (S08-15).
    planning._supersede_approved_plan_revisions(revision.plan)
    m.ICTPlan.objects.filter(pk=revision.plan_id).update(current_revision=None, kind="TACTICAL")
    assert list(contract_budget_items(contract)) == [item]
    with pytest.raises(ValidationError, match="budget item"):
        financial_entry(contract, "COMMITMENT", "10", "NE-NO-ITEM", fiscal_year=item.fiscal_year)
    with pytest.raises(ValidationError, match="annual limit"):
        _entry(contract, "COMMITMENT", "100000.01", "NE-OVER", item)
    _entry(contract, "COMMITMENT", "150", "NE-OUT-OF-FORCE", item)
    assert item_totals(item)["committed"] == Decimal("150")


def test_a_submitted_monitoring_period_shows_the_frozen_ledger(charged, client, user_factory, other_unit):
    from core.models import Role

    manager, _, revision, action, item, contract = charged
    period = revision.monitoring_periods.order_by("period_start").first()
    m.PlanningBudgetItem.objects.filter(pk=item.pk).update(fiscal_year=period.period_end.year)
    item.refresh_from_db()
    day = {"occurred_on": period.period_end}
    _entry(contract, "COMMITMENT", "30000", "NE-1", item, **day)
    _entry(contract, "SETTLEMENT", "20000", "NL-1", item, **day)
    frozen = planning._json_ready(planning.monitoring_payload(period))
    m.PlanningMonitoringPeriod.objects.filter(pk=period.pk).update(
        snapshot={"restricted": frozen, "internal": frozen},
        content_hash=planning._hash(frozen),
        state="APPROVED",
    )
    # A backdated entry recorded after the approval reaches the next report only (S08-02).
    _entry(contract, "SETTLEMENT", "10000", "NL-LATE", item, **day)

    def page(user):
        client.force_login(user)
        context = client.get(reverse("management:planning-monitoring-detail", args=[period.pk])).context
        groups = context["monitoring_groups"]
        budget = next(row for group in groups if group["kind"] == "budget" for row in group["rows"])
        own = next(row for group in groups if group["kind"] == "action" for row in group["rows"])
        table = sum(row["contract_executed"] for row in context["budget_execution"])
        return budget["ledger"]["settled"], own["contract_budget"][0]["settled"], table

    frozen_amounts = (Decimal("20000"), Decimal("20000"), Decimal("20000"))
    assert page(manager) == frozen_amounts
    # The frozen report reads the same for every reader of the plan, as its execution table does.
    assert page(user_factory(role=Role.VIEWER, unit=other_unit)) == frozen_amounts


def test_plan_budget_checks_cost_the_same_queries_for_more_items(charged):
    """S08-11: committed and projected amounts of all budget items come from a few batched queries."""
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    from governance.services.contracts import budget_item_lineages

    manager, approver, revision, action, item, contract = charged
    _entry(contract, "COMMITMENT", "70000", "NE-1", item)
    revised = planning.create_plan_revision(revision.plan, manager)
    new_item = revised.planningbudgetitems.get()
    type(new_item).objects.filter(pk=new_item.pk).update(planned_amount=Decimal("50000"))
    revised_action = revised.planningactions.get(code=action.code)

    def checked():
        with CaptureQueriesContext(connection) as queries:
            issues = committed_budget_issues(revised)
        return [str(issue) for issue in issues], len(queries)

    issues, few = checked()
    assert len(issues) == 1 and "already committed" in issues[0]
    m.PlanningBudgetItem.objects.bulk_create(
        [
            m.PlanningBudgetItem(
                plan_revision=revised,
                action=revised_action,
                fiscal_year=new_item.fiscal_year,
                category=f"Line {index}",
                expense_nature=new_item.expense_nature,
                planned_amount=Decimal("10"),
            )
            for index in range(5)
        ]
    )
    assert checked() == (issues, few)
    items = list(revised.planningbudgetitems.all()) + [item]
    assert budget_item_lineages(items) == {
        line.pk: set(m.budget_item_lineage(line).values_list("pk", flat=True)) for line in items
    }


def test_execution_items_cost_the_same_queries_for_more_committed_items(charged):
    """W3-12: the items a contract committed on are followed to the revision in force in a few queries."""
    from django.db import connection
    from django.db.models import QuerySet
    from django.test.utils import CaptureQueriesContext

    from governance.services.contracts import contract_execution_items
    from tests.support.planning_workspace import revise

    manager, _, revision, _action, item, contract = charged
    fields = {
        field.attname: getattr(item, field.attname)
        for field in m.PlanningBudgetItem._meta.concrete_fields
        if not field.primary_key
    }

    def commit_on(start, count):
        lines = QuerySet(m.PlanningBudgetItem).bulk_create(
            [
                m.PlanningBudgetItem(**{**fields, "category": f"Line {index}"})
                for index in range(start, start + count)
            ]
        )
        for line in lines:
            _entry(contract, "COMMITMENT", "10", f"NE-{line.category}", line)

    def executable(revision):
        with CaptureQueriesContext(connection) as queries:
            items = set(
                contract_execution_items(contract, item.fiscal_year).values_list("category", flat=True)
            )
        return items, len(queries)

    commit_on(0, 2)
    current = revise(revision, manager)
    categories, few = executable(current)
    assert categories == {item.category, "Line 0", "Line 1"}
    m.ICTPlanRevision.objects.filter(pk=current.pk).update(state="SUPERSEDED")
    m.ICTPlanRevision.objects.filter(pk=revision.pk).update(state="APPROVED")
    commit_on(2, 4)
    m.ICTPlanRevision.objects.filter(pk=revision.pk).update(state="SUPERSEDED")
    current = revise(current, manager)
    categories, many = executable(current)
    assert categories == {item.category, *(f"Line {index}" for index in range(6))}
    # Three times the items, one revision deeper: one query more for the depth, none per item.
    assert many == few + 1
