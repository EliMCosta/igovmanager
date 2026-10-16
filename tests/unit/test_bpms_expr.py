from datetime import UTC, datetime, timedelta

import pytest
from django.core.exceptions import ValidationError
from django.utils import timezone

from governance.services.bpms_expr import ExpressionError, check, check_timer, evaluate, next_time

VARS = {"amount": 120, "status": "open", "tags": ["a", "b"], "request": {"unit": {"code": "IT"}, "n": 2}}


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("amount > 100 and status == 'open'", True),
        ("amount < 100 or not status", False),
        ("not missing", True),
        ("missing == null", True),
        ("true and not false", True),
        ("-amount + 20", -100),
        ("amount * 2 - 10 / 4", 237.5),
        ("amount % 7", 1),
        ("'a' in tags and 'z' not in tags", True),
        ("'pe' in status", True),
        ("'unit' in request", True),
        ("request.unit.code", "IT"),
        ("request['unit']['code'] == 'IT'", True),
        ("request.absent.code", None),
        ("tags[1]", "b"),
        ("tags[5]", None),
        ("len(tags) + request.n", 4),
        ("upper(status) + lower('X')", "OPENx"),
        ("[1, 2] + [3]", [1, 2, 3]),
        ("(1, 'x')", [1, "x"]),
        ("1 == '1'", False),
        ("1 != '1'", True),
        ("1 == 1.0", True),
        ("1 < 2 <= 2", True),
        ("'abc' < 'abd'", True),
    ],
)
def test_semantics(text, expected):
    check(text)
    assert evaluate(text, VARS) == expected


def test_today_is_the_local_date():
    assert evaluate("today()", {}) == timezone.localdate().isoformat()


@pytest.mark.parametrize(
    "text",
    [
        "__import__('os')",
        "().__class__",
        "request.__class__",
        "_private",
        "lambda: 1",
        "[x for x in tags]",
        "{1: 2}",
        "2 ** 8",
        "7 // 2",
        "1 << 3",
        "1 & 3",
        "10000000000000000",
        "f'{status}'",
        "(y := 1)",
        "open('x')",
        "len(tags, key=1)",
        "len(*tags)",
        "status.upper()",
        "tags[0:1]",
        "1 if status else 2",
        "b'bytes'",
        "...",
        "status is None",
        "x = 1",
        "",
        "a" * 1001,
        " + ".join(["1"] * 120),
    ],
)
def test_attacks_and_unsupported_syntax_are_refused(text):
    with pytest.raises(ValidationError):
        check(text)
    with pytest.raises(ExpressionError):
        evaluate(text, VARS)


@pytest.mark.parametrize(
    "text",
    [
        "status < 1",
        "'a' * 3",
        "tags * 3",
        "'%s' % status",
        "status - 1",
        "amount / 0",
        "999999999999999 * 10",
        "big + big",
        "-status",
        "status.code",
        "tags.first",
        "tags['a']",
        "upper(amount)",
        "len(amount)",
        "1 in amount",
        "true + 1",
    ],
)
def test_runtime_type_and_size_errors(text):
    check(text)
    with pytest.raises(ExpressionError):
        evaluate(text, VARS | {"big": "x" * 6000})


@pytest.mark.parametrize(
    ("kind", "text"),
    [
        ("date", "2026-11-01T09:00:00-03:00"),
        ("date", "2026-11-01T12:00:00Z"),
        ("date", "2026-11-01"),
        ("duration", "P3D"),
        ("duration", "PT4H30M"),
        ("duration", "P1DT2H"),
        ("duration", "P2W"),
        ("duration", "PT1M"),
        ("duration", "PT60S"),
        ("cycle", "R3/PT10M"),
        ("cycle", "R1000/2026-11-01T09:00:00Z/P1D"),
        ("duration", "=amount"),
        ("date", " 2026-11-01 "),
    ],
)
def test_valid_timers(kind, text):
    check_timer(kind, text)


@pytest.mark.parametrize(
    ("kind", "text", "message"),
    [
        ("date", "2026-11-01T09:00:00", "time zone"),
        ("date", "tomorrow", "date"),
        ("duration", "P1Y", "Year and month"),
        ("duration", "P2M", "Year and month"),
        ("duration", "P", "duration"),
        ("duration", "PT", "duration"),
        ("duration", "3 days", "duration"),
        ("cycle", "R/PT1H", "repetitions"),
        ("cycle", "R0/PT1H", "repetitions"),
        ("cycle", "R1001/PT1H", "repetitions"),
        ("cycle", "R2/P1M", "Year and month"),
        ("cycle", "R2/2026-11-01T09:00:00/P1D", "time zone"),
        ("cycle", "PT1H", "cycle"),
        ("duration", "=2 ** 3", "not allowed"),
        ("weekly", "P1D", "timer"),
        # Out of range or empty durations are refused, never an OverflowError.
        ("duration", "P999999999W", "100 years"),
        pytest.param("duration", "PT" + "9" * 400 + "S", "100 years", id="huge-seconds"),
        ("duration", "P3000000D", "100 years"),
        ("cycle", "R5/P99999999999D", "100 years"),
        pytest.param("cycle", "R" + "9" * 5000 + "/PT1H", "repetitions", id="huge-count"),
        ("duration", "PT0S", "at least one minute"),
        ("cycle", "R1000/PT0S", "at least one minute"),
        # Under a minute: a cycle would fire its 1,000 repetitions in a burst.
        ("duration", "PT0.5S", "at least one minute"),
        ("duration", "PT30S", "at least one minute"),
        ("duration", "PT59.9S", "at least one minute"),
        ("cycle", "R1000/PT30S", "at least one minute"),
    ],
)
def test_invalid_timers(kind, text, message):
    with pytest.raises(ValidationError, match=message):
        check_timer(kind, text)


def test_next_time():
    after = datetime(2026, 11, 1, 10, 0, tzinfo=UTC)
    assert next_time("duration", "P1DT2H", after) == after + timedelta(days=1, hours=2)
    assert next_time("duration", "P1W", after) == after + timedelta(days=7)
    assert next_time("date", "2026-12-01T09:00:00Z", after) == datetime(2026, 12, 1, 9, tzinfo=UTC)
    assert next_time("date", "2026-10-01T09:00:00Z", after) is None  # already past
    assert next_time("date", "2026-12-01", after) == timezone.make_aware(datetime(2026, 12, 1))
    assert next_time("cycle", "R3/PT10M", after) == after + timedelta(minutes=10)
    # Repetitions run from their start; the next one after ``after``, none once they are used up.
    cycle = "R3/2026-11-01T09:00:00Z/PT30M"
    assert next_time("cycle", cycle, datetime(2026, 11, 1, 8, tzinfo=UTC)) == datetime(
        2026, 11, 1, 9, tzinfo=UTC
    )
    assert next_time("cycle", cycle, datetime(2026, 11, 1, 9, 10, tzinfo=UTC)) == datetime(
        2026, 11, 1, 9, 30, tzinfo=UTC
    )
    assert next_time("cycle", cycle, datetime(2026, 11, 1, 10, tzinfo=UTC)) is None
    with pytest.raises(ExpressionError):
        next_time("duration", "=amount", after)


def test_next_time_is_safe_at_the_end_of_the_calendar():
    end = datetime(9999, 12, 30, tzinfo=UTC)
    with pytest.raises(ExpressionError):
        next_time("duration", "P10W", end)
    with pytest.raises(ExpressionError):
        next_time("cycle", "R1000/9999-12-01T00:00:00Z/P1W", end)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("[1] == [true]", False),
        ("[1, [2]] == [1, [2]]", True),
        ("[1] != [1.0]", False),
        ("1 in [true]", False),
    ],
)
def test_container_equality_is_kind_strict(text, expected):
    assert evaluate(text, {}) is expected


@pytest.mark.parametrize("value", [float("nan"), float("inf")])
def test_nan_and_infinity_are_refused(value):
    with pytest.raises(ExpressionError):
        evaluate("x", {"x": value})
    with pytest.raises(ExpressionError):
        evaluate("x + 1", {"x": value})


@pytest.mark.parametrize("text", [None, 12, ["a"], {"a": 1}])
def test_non_text_expressions_are_refused(text):
    with pytest.raises(ValidationError):
        check(text)
    with pytest.raises(ExpressionError):
        evaluate(text, {})


def test_deeply_nested_variables_are_an_expression_error():
    deep = []
    for _level in range(100_000):
        deep = [deep]
    with pytest.raises(ExpressionError):
        evaluate("a == b", {"a": deep, "b": [deep][0]})
