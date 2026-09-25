from datetime import date
from decimal import Decimal as D

import pytest

from governance import performance as p


@pytest.mark.parametrize(
    ("direction", "value", "target", "warning", "expected"),
    [
        ("AT_LEAST", "95", "95", "90", p.MET),
        ("AT_LEAST", "92", "95", "90", p.WARNING),
        ("AT_LEAST", "80", "95", "90", p.MISSED),
        ("AT_LEAST", "92", "95", None, p.MISSED),
        ("AT_MOST", "95", "96", "99", p.MET),
        ("AT_MOST", "97", "96", "99", p.WARNING),
        ("AT_MOST", "100", "96", "99", p.MISSED),
        ("EXACT", "95", "95", None, p.MET),
        ("EXACT", "96", "95", None, p.MISSED),
    ],
)
def test_evaluate(direction, value, target, warning, expected):
    assert p.evaluate(direction, D(value), D(target), warning and D(warning)) == expected


def test_progress_handles_both_directions_and_clamps():
    assert p.progress(D("50"), D("90"), D("70")) == D("50.00")
    assert p.progress(D("10"), D("2"), D("6")) == D("50.00")  # decreasing target
    assert p.progress(D("50"), D("90"), D("120")) == D("100")
    assert p.progress(D("50"), D("90"), D("30")) == D("0")
    assert p.progress(None, D("90"), D("70")) is None
    assert p.progress(D("90"), D("90"), D("70")) is None


def test_ambition_changes_success_and_pace():
    assert p.achieved(D("70"), p.ASPIRATIONAL) and not p.achieved(D("70"), p.COMMITTED)
    assert p.score(D("70")) == D("0.70")
    assert p.pace(D("50"), p.COMMITTED, 0.5) == p.ON_TRACK
    assert p.pace(D("36"), p.COMMITTED, 0.5) == p.AT_RISK
    assert p.pace(D("20"), p.COMMITTED, 0.5) == p.OFF_TRACK
    assert p.pace(D("35"), p.ASPIRATIONAL, 0.5) == p.ON_TRACK
    assert p.elapsed_fraction(date(2026, 1, 1), date(2026, 1, 11), date(2026, 1, 6)) == 0.5


@pytest.mark.parametrize(
    ("ambition", "percent", "expected"),
    [
        (p.COMMITTED, "99.50", False),
        (p.COMMITTED, "99.99", False),
        (p.COMMITTED, "100", True),
        (p.ASPIRATIONAL, "69.50", False),
        (p.ASPIRATIONAL, "69.99", False),
        (p.ASPIRATIONAL, "70", True),
    ],
)
def test_achievement_uses_progress_before_score_rounding(ambition, percent, expected):
    assert p.achieved(D(percent), ambition) is expected


@pytest.mark.parametrize(
    ("baseline", "value", "expected"),
    [
        ("50", "70", "50"),
        ("50", "90", "100"),
        ("50", "110", "50"),
        ("50", "150", "0"),
        ("130", "110", "50"),
        ("130", "70", "50"),
        ("130", "90", "100"),
        ("50", "89.9999", "99.99"),
        ("50", "90.0001", "99.99"),
    ],
)
def test_exact_key_results_measure_distance_to_target(baseline, value, expected):
    summary = p.key_result(
        direction="EXACT",
        baseline=D(baseline),
        target=D("90"),
        value=D(value),
        start=date(2026, 1, 1),
        end=date(2026, 12, 31),
        today=date(2026, 12, 31),
    )
    assert summary["progress"] == D(expected)
    assert summary["achieved"] is (D(value) == D("90"))
    assert (summary["result"] == p.MET) is summary["achieved"]
    assert (summary["pace"] == p.ON_TRACK) is summary["achieved"]
