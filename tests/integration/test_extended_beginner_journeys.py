"""Next-turn clarity, live incident priority, contract history and searchable links."""

from urllib.parse import parse_qs, urlsplit

import pytest
from django.urls import reverse

from compliance.models import ComplianceProgram, ControlAssessment
from core.models import Role
from governance.models import ContractPerformanceReview
from tests.support.beginner_journey import beginner_campaign
from tests.support.bpm import actors as _fixture_actors
from tests.support.bpm import process as _fixture_process
from tests.support.bpms import run_jobs
from tests.support.compliance import catalog_factory as _fixture_catalog_factory
from tests.support.contract_integrity import contract_case as _fixture_contract_case
from tests.support.extended_journey import extended_work
from tests.support.frontend import Elements, assert_references_resolve

actors = _fixture_actors
process = _fixture_process
catalog_factory = _fixture_catalog_factory
contract_case = _fixture_contract_case

pytestmark = pytest.mark.django_db


@pytest.fixture
def case(catalog_factory, user_factory, unit):
    return beginner_campaign(catalog_factory, user_factory, unit)


@pytest.fixture
def work(case, actors, process, contract_case, user_factory):
    return extended_work(case, actors, process, contract_case, user_factory)


@pytest.mark.parametrize(
    "actor,expected",
    [("manager", "draft"), ("reviewer", "submitted"), ("other_reviewer", None), ("auditor", None)],
)
def test_assessment_inbox_reuses_detail_action_gates(client, case, actor, expected):
    client.force_login(getattr(case, actor))
    response = client.get(reverse("compliance:assessment-list"), {"assessments": "mine"})
    assert response.status_code == 200
    assert [item.pk for item in response.context["assessments"] if item.guidance["can_act"]] == (
        [getattr(case, expected).pk] if expected else []
    )
    assert len(response.context["assessments"]) == 2
    assert response.context["assessment_selection"] == "pending"
    assert all(key != "mine" for key, _, _ in response.context["assessment_filters"])
    roles = {item.pk: item.user_roles for item in response.context["assessments"]}
    if actor == "manager":
        assert "Executor" in roles[case.draft.pk] and "Program manager" in roles[case.draft.pk]
    elif actor == "reviewer":
        assert "Reviewer" in roles[case.submitted.pk]
    elif actor == "auditor":
        assert all(value == ["Auditor"] for value in roles.values())
    else:
        assert "Reviewer" not in roles[case.submitted.pk]
    assert "Your role:" in response.text
    assert bool(response.context["next_action"]) == bool(expected)
    if expected:
        assert response.context["assessments"][0].guidance["can_act"]
        assert ("Review assessment" if actor == "reviewer" else "Perform assessment") in response.text
    assert_references_resolve(response.text)


def test_assessment_default_history_filters_and_navigation(client, case):
    client.force_login(case.manager)
    url = reverse("compliance:assessment-list")
    response = client.get(url)
    assert [item.pk for item in response.context["assessments"]] == [case.draft.pk, case.submitted.pk]
    history = client.get(url, {"assessments": "all", "campaign": case.campaign.pk, "q": "GOV", "page": 2})
    assert len(history.context["assessments"]) == 4
    tabs = [
        attrs
        for tag, attrs in Elements(history.text).elements
        if tag == "a"
        and "ui-tab" in attrs.get("class", "").split()
        and "assessments=" in attrs.get("href", "")
    ]
    assert len(tabs) == 2
    for tab in tabs:
        params = parse_qs(urlsplit(tab["href"]).query)
        assert params["q"] == ["GOV"] and params["campaign"] == [str(case.campaign.pk)]
        assert "page" not in params
    approved = client.get(url, {"focus": "latest-approved"})
    assert [item.pk for item in approved.context["assessments"]] == [case.approved.pk]
    assert approved.context["assessment_selection"] == "all"
    assert client.get(url, {"assessments": "invalid"}).context["assessment_selection"] == "pending"


def test_pending_actions_exclude_submitter_and_archived_programs(client, case):
    ControlAssessment.objects.filter(pk=case.submitted.pk).update(
        executor=case.reviewer, reviewer=case.manager
    )
    client.force_login(case.manager)
    page = client.get(reverse("compliance:assessment-list"), {"assessments": "mine"})
    assert [item.pk for item in page.context["assessments"] if item.guidance["can_act"]] == [case.draft.pk]
    ComplianceProgram.objects.filter(pk=case.program.pk).update(status="ARCHIVED")
    history = client.get(reverse("compliance:assessment-list"), {"program_archived": "true"})
    assert len(history.context["assessments"]) == 4 and not history.context["next_action"]
    assert not any(item.guidance["can_act"] for item in history.context["assessments"])
    assert (
        len(
            client.get(
                reverse("compliance:assessment-list"), {"assessments": "mine", "program_archived": "true"}
            ).context["assessments"]
        )
        == 4
    )


def test_live_incidents_stay_above_diagram_and_resolved_history_is_separate(client, work, unit, user_factory):
    url = reverse("management:process-instance-detail", args=[work.instance.pk])
    client.force_login(work.operator)
    response = client.get(url)
    assert len(response.context["open_incidents"]) == 1 and len(response.context["resolved_incidents"]) == 5
    assert (
        response.text.index('id="current-heading"')
        < response.text.index('id="process-open-incidents"')
        < response.text.index("data-bpm-editor")
    )
    assert '<details class="panel mb-4" id="process-resolved-incidents">' in response.text
    assert response.context["can_correct"]
    assert_references_resolve(response.text)
    viewer = user_factory(role=Role.VIEWER, unit=unit)
    client.force_login(viewer)
    response = client.get(url)
    assert not response.context["can_correct"]
    assert reverse("management:process-incident-retry", args=[work.incident.pk]) not in response.text
    client.force_login(work.operator)
    assert (
        client.post(
            reverse("management:process-instance-correct", args=[work.instance.pk]),
            {"name": "amount", "value": "=20", "reason": "Confirmed amount"},
        ).status_code
        == 302
    )
    assert (
        client.post(reverse("management:process-incident-retry", args=[work.incident.pk])).status_code == 302
    )
    run_jobs()
    work.instance.refresh_from_db()
    assert work.instance.state == "COMPLETED"
    response = client.get(url)
    assert not response.context["open_incidents"] and len(response.context["resolved_incidents"]) == 6
    assert not response.context["can_correct"]


def test_contract_pending_records_remain_visible_above_completed_history(client, work):
    client.force_login(work.inspector)
    response = client.get(reverse("management:contract-detail", args=[work.contract.pk]))
    assert '<details class="panel mt-4" id="contract-monitoring" open>' in response.text
    assert [item.pk for item in response.context["pending_performance_reviews"]] == [work.review.pk]
    assert {item.pk for item in response.context["historical_performance_reviews"]} == {
        item.pk for item in work.history
    }
    assert '<details class="mt-4" id="contract-monitoring-history">' in response.text
    ContractPerformanceReview.objects.filter(pk=work.review.pk).update(state="CANCELLED")
    response = client.get(reverse("management:contract-detail", args=[work.contract.pk]))
    assert not response.context["pending_performance_reviews"]
    assert '<details class="panel mt-4" id="contract-monitoring">' in response.text
    ContractPerformanceReview.objects.filter(pk=work.review.pk).update(
        state="APPROVED", approved_by=work.contract_reviewer
    )
    response = client.get(reverse("management:contract-detail", args=[work.contract.pk]))
    assert [item.pk for item in response.context["pending_performance_reviews"]] == [
        work.review.pk
    ]  # financial recognition still outstanding
    type(work.contract).objects.filter(pk=work.contract.pk).update(status="CLOSED")
    response = client.get(reverse("management:contract-detail", args=[work.contract.pk]))
    assert [item.pk for item in response.context["pending_performance_reviews"]] == [work.review.pk]
    assert reverse("management:financial-create", args=[work.contract.pk]) in response.text
    ContractPerformanceReview.objects.filter(pk=work.review.pk).update(
        state="REVIEW", reviewer=work.contract_reviewer
    )
    client.force_login(work.contract_reviewer)
    response = client.get(reverse("management:contract-detail", args=[work.contract.pk]))
    assert not response.context["pending_performance_reviews"]
    assert reverse("management:contract-review-approve", args=[work.review.pk]) not in response.text


def test_control_search_keeps_native_widgets_and_server_scope(client, case, work):
    client.force_login(case.manager)
    url = reverse("compliance:program-control-edit", args=[work.control.pk])
    response = client.get(url)
    assert response.status_code == 200
    form = response.context["form"]
    names = ("owner", "services", "products", "applications", "configuration_items", "processes", "contracts")
    assert all(form.fields[name].widget.attrs["data-searchable"] == "true" for name in names)
    assert set(form.fields["services"].queryset) == set(work.services)
    assert work.foreign_service not in form.fields["services"].queryset
    assert_references_resolve(response.text)
    payload = {
        "owner": case.manager.pk,
        "target_maturity": 3,
        "cadence": work.control.cadence,
        "execution_mode": work.control.execution_mode,
        "services": [str(item.pk) for item in work.services],
    }
    assert client.post(url, payload).status_code == 302
    assert set(work.control.services.all()) == set(work.services)
    invalid = client.post(url, {**payload, "services": [work.foreign_service.pk]})
    assert invalid.status_code == 200 and "services" in invalid.context["form"].errors
    assert set(work.control.services.all()) == set(work.services)
    # The active revision still refuses this same edit route.
    assert (
        client.get(
            reverse("compliance:program-control-edit", args=[case.draft.program_control_id])
        ).status_code
        == 403
    )


@pytest.mark.parametrize("selection", ["pending", "mine"])
@pytest.mark.parametrize(
    "criterion", [{"focus": "latest-approved"}, {"state": "APPROVED"}, {"program_archived": "true"}]
)
def test_historical_filters_from_the_inbox_form_open_history(client, case, selection, criterion):
    client.force_login(case.manager)
    if criterion.get("program_archived"):
        ComplianceProgram.objects.filter(pk=case.program.pk).update(status="ARCHIVED")
    # Submit the actual GET form's hidden fields, as a browser does.
    first = client.get(reverse("compliance:assessment-list"), {"assessments": selection})
    params = {**dict(first.context["filter_hidden"]), **criterion}
    response = client.get(reverse("compliance:assessment-list"), params)
    assert response.context["assessment_selection"] == "all"
    assert case.approved.pk in {item.pk for item in response.context["assessments"]}


def test_filtered_empty_inbox_does_not_claim_the_user_has_no_work(client, case):
    client.force_login(case.manager)
    response = client.get(
        reverse("compliance:assessment-list"), {"assessments": "pending", "q": "no-match-anywhere"}
    )
    assert "Adjust or clear the filters to see more results." in response.text
    assert "No assessments need your action now." not in response.text
    assert response.context["clear_filter_url"].endswith("?assessments=pending")


def test_closed_unfinished_contract_history_does_not_claim_completion(client, work):
    type(work.contract).objects.filter(pk=work.contract.pk).update(status="CLOSED")
    client.force_login(work.inspector)
    response = client.get(reverse("management:contract-detail", args=[work.contract.pk]))
    assert "Monitoring history" in response.text
    assert "Completed monitoring records" not in response.text
    assert ContractPerformanceReview.objects.get(pk=work.review.pk).state == "DRAFT"


def test_assessment_guidance_is_bounded_by_the_rendered_page(client, case):
    import json
    import os
    from pathlib import Path
    from statistics import median
    from time import perf_counter
    from unittest.mock import patch

    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    from compliance.models import ProgramControl, SCFControl
    from compliance.services.journey import assessment_guidance

    # Model a migrated backlog, using the existing record values and valid unique keys.
    def values(obj):
        return {
            field.attname: getattr(obj, field.attname)
            for field in obj._meta.concrete_fields
            if field.name not in {"id", "created_at", "updated_at"}
        }

    source = case.draft.program_control
    controls = SCFControl.objects.bulk_create(
        [
            SCFControl(
                **{
                    **values(source.control),
                    "code": f"AUDIT-{index:04}",
                    "content_hash": f"{index + 8000:064x}",
                }
            )
            for index in range(int(os.environ.get("GOVTIC_REVIEW_BACKLOG", "60")))
        ]
    )
    program_controls = ProgramControl.objects.bulk_create(
        [ProgramControl(**{**values(source), "control_id": item.pk}) for item in controls]
    )
    ControlAssessment.objects.bulk_create(
        [
            ControlAssessment(
                campaign=case.campaign,
                program_control=item,
                executor=case.manager,
                due_date=case.draft.due_date,
            )
            for item in program_controls
        ]
    )
    client.force_login(case.manager)
    observations = []
    for selection in ("pending", "all"):
        samples = []
        for _ in range(3 if os.environ.get("GOVTIC_REVIEW_MEASUREMENTS") else 1):
            with (
                patch(
                    "compliance.services.journey.assessment_guidance", wraps=assessment_guidance
                ) as project,
                CaptureQueriesContext(connection) as queries,
            ):
                started = perf_counter()
                response = client.get(reverse("compliance:assessment-list"), {"assessments": selection})
                elapsed = perf_counter() - started
            assert response.status_code == 200
            samples.append(
                {
                    "seconds": elapsed,
                    "queries": len(queries),
                    "projections": project.call_count,
                    "rows": len(response.context["assessments"]),
                }
            )
        observations.append(
            {
                "selection": selection,
                "median_seconds": median(item["seconds"] for item in samples),
                "samples": samples,
            }
        )
    path = os.environ.get("GOVTIC_REVIEW_MEASUREMENTS")
    if path:
        Path(path).write_text(json.dumps(observations, indent=2) + "\n")
    for observation in observations:
        for sample in observation["samples"]:
            assert sample["projections"] <= sample["rows"] + 1


def test_inbox_query_matches_detail_for_each_reviewer_and_submitter_combination(client, case):
    from itertools import product

    from compliance.services.journey import assessment_guidance

    for executor, submitter, reviewer in product(
        (case.manager, case.reviewer),
        (case.manager, case.reviewer),
        (None, case.reviewer, case.other_reviewer),
    ):
        ControlAssessment.objects.filter(pk=case.submitted.pk).update(
            executor=executor, submitted_by=submitter, reviewer=reviewer
        )
        case.submitted.refresh_from_db()
        for actor in (case.manager, case.reviewer, case.other_reviewer, case.auditor):
            client.force_login(actor)
            response = client.get(reverse("compliance:assessment-list"), {"assessments": "mine"})
            found = {item.pk for item in response.context["assessments"] if item.guidance["can_act"]}
            expected = {
                item.pk
                for item in (case.draft, case.submitted)
                if assessment_guidance(item, actor, include_pending=False)["can_act"]
            }
            assert found == expected, (executor.pk, submitter.pk, reviewer.pk if reviewer else None, actor.pk)
            assert bool(response.context["next_action"]) == bool(expected)
            if expected:
                first = min(
                    (item for item in (case.draft, case.submitted) if item.pk in expected),
                    key=lambda item: (item.due_date, item.program_control.control.code, item.pk),
                )
                assert (
                    response.context["next_action"]["action_url"]
                    == assessment_guidance(first, actor, include_pending=False)["action_url"]
                )
                assert response.context["assessments"][0].pk == first.pk


@pytest.mark.parametrize("foreign_role", [Role.GOVERNANCE_MANAGER, Role.AUDITOR])
def test_assessment_roles_use_the_record_unit_not_roles_in_other_units(
    client, case, user_factory, foreign_role
):
    from core.models import RoleAssignment

    reader = user_factory(role=Role.VIEWER, unit=case.program.unit)
    RoleAssignment.objects.create(user=reader, role_id=foreign_role, unit=case.foreign.unit)
    client.force_login(reader)
    for url, key in (
        (reverse("compliance:assessment-list"), "assessments"),
        (reverse("compliance:campaign-detail", args=[case.campaign.pk]), "visible_assessments"),
    ):
        response = client.get(url)
        assert len(response.context[key]) == 2
        assert all(item.user_roles == ["Reader"] for item in response.context[key])
        assert all(not item.guidance["can_act"] for item in response.context[key])
