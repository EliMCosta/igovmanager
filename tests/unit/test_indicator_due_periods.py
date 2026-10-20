from datetime import date
from types import SimpleNamespace

from governance.services.planning import commitment_due_in_period


def _period(start, end, *, cadence="QUARTERLY", plan_start=date(2026, 1, 1), plan_end=date(2027, 12, 31)):
    cycle = SimpleNamespace(monitoring_cadence=cadence)
    revision = SimpleNamespace(plan=SimpleNamespace(cycle=cycle), start_date=plan_start, end_date=plan_end)
    return SimpleNamespace(plan_revision=revision, period_start=start, period_end=end)


def _commitment(periodicity):
    # The shape PerformanceIndicator.definition_snapshot() stores.
    return SimpleNamespace(
        definition_snapshot={"periodicity": {"code": periodicity, "label": periodicity}}, indicator=None
    )


def test_annual_indicator_in_a_quarterly_plan_falls_due_every_fourth_period():
    quarters = [
        (date(2026, 1, 1), date(2026, 3, 31)),
        (date(2026, 4, 1), date(2026, 6, 30)),
        (date(2026, 7, 1), date(2026, 9, 30)),
        (date(2026, 10, 1), date(2026, 12, 31)),
        (date(2027, 1, 1), date(2027, 3, 31)),
    ]
    annual = [commitment_due_in_period(_commitment("ANNUAL"), _period(*q)) for q in quarters]
    assert annual == [False, False, False, True, False]
    assert all(commitment_due_in_period(_commitment("QUARTERLY"), _period(*q)) for q in quarters)


def test_the_last_period_always_expects_a_measurement():
    last = _period(date(2027, 10, 1), date(2027, 12, 31))
    assert commitment_due_in_period(_commitment("ANNUAL"), last)
    short_plan = _period(date(2026, 4, 1), date(2026, 5, 31), plan_end=date(2026, 5, 31))
    assert commitment_due_in_period(_commitment("SEMIANNUAL"), short_plan)
    assert not commitment_due_in_period(_commitment("ON_DEMAND"), last)


def test_measurement_window_spans_the_indicator_period():
    from governance.services.planning import measurement_window

    fourth = _period(date(2026, 10, 1), date(2026, 12, 31))
    assert measurement_window(_commitment("ANNUAL"), fourth) == (date(2026, 1, 1), date(2026, 12, 31))
    assert measurement_window(_commitment("QUARTERLY"), fourth) == (date(2026, 10, 1), date(2026, 12, 31))
    # A short last span starts where the previous one ended (G16).
    final = _period(date(2027, 4, 1), date(2027, 6, 30), plan_end=date(2027, 6, 30))
    assert measurement_window(_commitment("ANNUAL"), final) == (date(2027, 1, 1), date(2027, 6, 30))
