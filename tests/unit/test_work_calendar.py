import random
from datetime import date, timedelta
from types import SimpleNamespace

import pytest
from django.core.exceptions import ValidationError

from work.project_services import WorkCalendar


def calendar(exceptions):
    rows = [SimpleNamespace(date=day, working=working) for day, working in exceptions.items()]
    return WorkCalendar(SimpleNamespace(calendar_exceptions=SimpleNamespace(all=lambda: rows)))


def stepwise_add(cal, day, count):
    direction = 1 if count >= 0 else -1
    while count:
        day += timedelta(days=direction)
        if cal.working(day):
            count -= direction
    return day


def stepwise_duration(cal, start, end):
    return sum(cal.working(start + timedelta(days=i)) for i in range((end - start).days + 1))


def test_week_jumps_match_the_day_by_day_walk():
    rng = random.Random(7)
    origin = date(2026, 1, 1)
    for _ in range(300):
        cal = calendar(
            {
                origin + timedelta(days=rng.randrange(800)): rng.random() < 0.3
                for _ in range(rng.randrange(80))
            }
        )
        day = origin + timedelta(days=rng.randrange(700))
        count = rng.randint(-150, 150)
        assert cal.add(day, count) == stepwise_add(cal, day, count), (day, count)
        end = day + timedelta(days=rng.randrange(-5, 200))
        expected = stepwise_duration(cal, day, end) if end >= day else 0
        assert cal.duration(day, end) == expected, (day, end)


def test_calendar_range_overflow_is_a_validation_error():
    with pytest.raises(ValidationError):
        calendar({}).add(date(9999, 12, 1), 400)
