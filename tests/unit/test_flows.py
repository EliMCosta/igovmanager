from datetime import date

import pytest
from django.core.exceptions import ValidationError

from work.flows import (
    StepActual,
    StepDefinition,
    latest_start,
    longest_path_days,
    parse_predecessors,
    plan,
    schedule_status,
    topological_order,
)
from work.project_services import WorkCalendar

MONDAY = date(2026, 10, 5)
CALENDAR = WorkCalendar(exceptions={})


def steps(*rows):
    return [StepDefinition(code, days, tuple(preds)) for code, days, preds in rows]


def test_sequential_flow_skips_weekends():
    flow = steps(("a", 3, ()), ("b", 4, ("a",)))
    dates = plan(flow, start=MONDAY, today=MONDAY, calendar=CALENDAR)
    assert dates["a"] == (MONDAY, date(2026, 10, 7))
    assert dates["b"] == (date(2026, 10, 8), date(2026, 10, 13))
    assert longest_path_days(flow) == 7


def test_parallel_branches_end_with_the_longest():
    flow = steps(("a", 1, ()), ("b", 5, ("a",)), ("c", 2, ("a",)), ("d", 1, ("b", "c")))
    dates = plan(flow, start=MONDAY, today=MONDAY, calendar=CALENDAR)
    assert dates["b"][0] == dates["c"][0] == date(2026, 10, 6)
    assert dates["d"] == (date(2026, 10, 13), date(2026, 10, 13))
    assert longest_path_days(flow) == 7


def test_institutional_holiday_shifts_dates():
    calendar = WorkCalendar(exceptions={date(2026, 10, 6): False})
    dates = plan(steps(("a", 2, ())), start=MONDAY, today=MONDAY, calendar=calendar)
    assert dates["a"] == (MONDAY, date(2026, 10, 7))


def test_actuals_reproject_successors():
    flow = steps(("a", 2, ()), ("b", 2, ("a",)))
    today = date(2026, 10, 12)
    late = plan(
        flow,
        start=MONDAY,
        today=today,
        calendar=CALENDAR,
        actuals={"a": StepActual(MONDAY, date(2026, 10, 9))},
    )
    assert late["a"] == (MONDAY, date(2026, 10, 9))
    # The successor cannot start in the past: the floor is today.
    assert late["b"] == (today, date(2026, 10, 13))
    early = plan(
        flow, start=MONDAY, today=MONDAY, calendar=CALENDAR, actuals={"a": StepActual(MONDAY, MONDAY)}
    )
    assert early["b"] == (date(2026, 10, 6), date(2026, 10, 7))


def test_started_step_overrunning_ends_no_earlier_than_today():
    today = date(2026, 10, 14)
    dates = plan(
        steps(("a", 2, ())), start=MONDAY, today=today, calendar=CALENDAR, actuals={"a": StepActual(MONDAY)}
    )
    assert dates["a"] == (MONDAY, today)


def test_cancelled_step_counts_as_closed():
    flow = steps(("a", 10, ()), ("b", 1, ("a",)))
    dates = plan(flow, start=MONDAY, today=MONDAY, calendar=CALENDAR, actuals={"a": StepActual(None, MONDAY)})
    assert dates["b"] == (date(2026, 10, 6), date(2026, 10, 6))


@pytest.mark.parametrize(
    "flow",
    [
        steps(("a", 1, ("b",)), ("b", 1, ("a",))),
        steps(("a", 1, ("x",))),
        steps(("a", 1, ()), ("a", 1, ())),
        steps(("a", 1, ("a",))),
        [],
    ],
)
def test_invalid_graphs_are_rejected(flow):
    with pytest.raises(ValidationError):
        topological_order(flow)


def test_latest_start_and_status():
    target = date(2026, 10, 30)  # Friday
    start = latest_start(target, 5, 2, CALENDAR)
    assert start == date(2026, 10, 22)
    end = plan(steps(("a", 5, ())), start=start, today=start, calendar=CALENDAR)["a"][1]
    assert end == date(2026, 10, 28)
    assert schedule_status(end, target, 2, CALENDAR) == "ON_TRACK"
    assert schedule_status(end, target, 3, CALENDAR) == "AT_RISK"
    assert schedule_status(date(2026, 11, 2), target, 0, CALENDAR) == "LATE"
    # A weekend target counts back from the previous working day.
    assert latest_start(date(2026, 11, 1), 5, 2, CALENDAR) == start


def test_predecessor_shorthand():
    assert parse_predecessors("", previous="3") == ("3",)
    assert parse_predecessors("", previous=None) == ()
    assert parse_predecessors("-", previous="3") == ()
    assert parse_predecessors("1, 2;2", previous="3") == ("1", "2")
