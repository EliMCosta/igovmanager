"""Shared KPI and key-result arithmetic: threshold results, progress from a baseline and OKR scoring.

A KPI is an indicator's standing level (target plus optional warning). A key result is a dated target
over the same indicator, measured from a baseline. Both read the same approved measurements.
"""

from decimal import Decimal

from django.utils.translation import gettext_lazy

MET, WARNING, MISSED = "MET", "WARNING", "MISSED"
COMMITTED, ASPIRATIONAL = "COMMITTED", "ASPIRATIONAL"
ON_TRACK, AT_RISK, OFF_TRACK = "ON_TRACK", "AT_RISK", "OFF_TRACK"

# Committed key results are expected in full; aspirational ones count as delivered at 70%.
SUCCESS_SCORE = {COMMITTED: Decimal("1"), ASPIRATIONAL: Decimal("0.7")}
PACE_LABELS = {
    ON_TRACK: gettext_lazy("On track"),
    AT_RISK: gettext_lazy("At risk"),
    OFF_TRACK: gettext_lazy("Off track"),
}


def evaluate(direction, value, target, warning=None) -> str:
    if direction == "AT_LEAST":
        if value >= target:
            return MET
        return WARNING if warning is not None and value >= warning else MISSED
    if direction == "AT_MOST":
        if value <= target:
            return MET
        return WARNING if warning is not None and value <= warning else MISSED
    return MET if value == target else MISSED


def progress(baseline, target, value, *, direction=None):
    """Share of the baseline-to-target distance covered, clamped to 0-100; None when undefined."""
    if baseline is None or target is None or value is None or target == baseline:
        return None
    if direction == "EXACT":
        # Moving past an exact target increases the remaining distance again.
        share = (1 - abs(Decimal(target) - value) / abs(Decimal(target) - baseline)) * 100
    else:
        share = (Decimal(value) - baseline) * 100 / (Decimal(target) - baseline)
    percent = round(max(Decimal(0), min(Decimal(100), share)), 2)
    if direction == "EXACT" and value != target:
        return min(percent, Decimal("99.99"))
    return percent


def score(percent):
    return None if percent is None else round(Decimal(percent) / 100, 2)


def achieved(percent, ambition=COMMITTED) -> bool:
    return percent is not None and Decimal(percent) >= SUCCESS_SCORE[ambition] * 100


def pace(percent, ambition, elapsed):
    """Compare progress with the share of the period elapsed (0-1) against the ambition's success level."""
    if percent is None:
        return None
    expected = SUCCESS_SCORE[ambition] * 100 * Decimal(str(max(0, min(1, elapsed))))
    # ponytail: linear pacing; use per-KR milestones if seasonal indicators need a curve.
    if percent >= expected:
        return ON_TRACK
    return AT_RISK if percent >= expected * Decimal("0.7") else OFF_TRACK


def elapsed_fraction(start, end, today):
    if end <= start:
        return 1
    return max(0, min(1, (today - start).days / (end - start).days))


def key_result(*, direction, baseline, target, value, ambition=COMMITTED, start=None, end=None, today=None):
    """One summary for every key-result shape (plan commitment, institutional target, project KR)."""
    percent = progress(baseline, target, value, direction=direction)
    status = pace(percent, ambition, elapsed_fraction(start, end, today)) if start and end and today else None
    return {
        "value": value,
        "progress": percent,
        "score": score(percent),
        "result": None if value is None else evaluate(direction, value, target),
        "achieved": achieved(percent, ambition),
        "pace": status,
        "pace_label": PACE_LABELS.get(status, ""),
        "ambition": ambition,
    }
