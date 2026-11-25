import re
import tracemalloc
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from django.core.exceptions import ValidationError
from django.utils import timezone

from governance.services.bpms_expr import (
    ExpressionError,
    add_months,
    check,
    check_timer,
    check_value,
    evaluate,
    fill,
    next_time,
    value,
)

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
    ("moment", "count", "expected"),
    [
        ("2026-11-01", -30, "2026-10-02"),
        ("2026-11-01", 30.0, "2026-12-01"),  # a number field holds a float
        ("2026-02-28", 1, "2026-03-01"),
        ("2026-11-01T09:00:00", 0, "2026-11-01"),
        ("2026-11-01T01:00:00+00:00", 0, "2026-10-31"),  # the local date: three hours behind
        ("2026-11-01T01:00:00Z", 1, "2026-11-01"),
    ],
)
def test_days_counts_days_from_a_date_or_a_date_time(moment, count, expected):
    with timezone.override(ZoneInfo("America/Sao_Paulo")):
        assert evaluate("days(when, n)", {"when": moment, "n": count}) == expected


@pytest.mark.parametrize(
    ("moment", "count"),
    [("next week", 1), ("2026-13-01", 1), (None, 1), (20261101, 1), ("2026-11-01", "1"), ("2026-11-01", 1.5)]
    + [("2026-11-01", True), ("9999-12-31", 1), ("2026-11-01", 10**15)],
)
def test_days_refuses_what_is_no_date_or_no_whole_number_of_days(moment, count):
    with pytest.raises(
        ExpressionError, match=re.escape("days() takes a date such as 2026-11-01 and a whole number of days.")
    ):
        evaluate("days(when, n)", {"when": moment, "n": count})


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
        ("duration", "P1M"),
        ("duration", "P1Y"),
        ("duration", "P1Y2M10D"),
        ("duration", "P1MT30M"),
        ("duration", "P100Y"),
        ("duration", "P1200M"),
        ("cycle", "R12/P1M"),
        ("cycle", "R12/2026-01-31T09:00:00Z/P1M"),
        ("cycle", "R3/PT10M"),
        ("cycle", "R1000/2026-11-01T09:00:00Z/P1D"),
        ("duration", "=amount"),
        ("date", " 2026-11-01 "),
        ("duration", "{wait}"),
        ("duration", "P{months}M"),
        ("date", "{record.deadline}"),
        ("cycle", "R3/{start}/P1M"),
    ],
)
def test_valid_timers(kind, text):
    check_timer(kind, text)


@pytest.mark.parametrize(
    ("kind", "text", "message"),
    [
        ("date", "2026-11-01T09:00:00", "time zone"),
        ("date", "tomorrow", "date"),
        ("duration", "P1M2Y", "duration"),  # years come first
        ("duration", "PT1Y", "duration"),  # no years after the T
        ("duration", "P1W2M", "duration"),  # weeks stand alone
        ("duration", "P1.5M", "duration"),
        ("duration", "P101Y", "100 years"),
        ("duration", "P1201M", "100 years"),
        ("duration", "P100Y1D", "100 years"),
        pytest.param("duration", "P" + "9" * 5000 + "M", "100 years", id="huge-months"),
        ("duration", "P0M", "at least one minute"),
        ("duration", "P0Y0M0D", "at least one minute"),
        ("duration", "{bad name}", "duration"),
        ("duration", "P", "duration"),
        ("duration", "PT", "duration"),
        ("duration", "3 days", "duration"),
        ("cycle", "R/PT1H", "repetitions"),
        ("cycle", "R0/PT1H", "repetitions"),
        ("cycle", "R1001/PT1H", "repetitions"),
        ("cycle", "R2/P0M", "at least one minute"),
        ("cycle", "R2/P1Y1W", "duration"),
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


# Values: literal text by default, {placeholders}, =expressions ---------------------------------

CASE = {
    "amount": 120,
    "ratio": 2.0,
    "half": 2.5,
    "name": "Ana",
    "paid": True,
    "late": False,
    "empty": None,
    "tags": ["a", "b"],
    "record": {"label": "Intake", "unit": {"code": "IT"}, "n": 3},
    "business_key": "K-7",
}


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Request approved", "Request approved"),
        ("done", "done"),
        ("P3D", "P3D"),
        ("5", "5"),
        ("amount * 2", "amount * 2"),  # without the = it is only text
        ("Request {business_key} approved", "Request K-7 approved"),
        ("{record.label} ({record.unit.code})", "Intake (IT)"),
        ("{name} {name}", "Ana Ana"),
        ("Zoë {name} ✓", "Zoë Ana ✓"),  # non-ASCII text goes through as it is
        ("{amount} items, {ratio} and {half}", "120 items, 2 and 2.5"),
        ("{paid}/{late}", "true/false"),
        ("[{empty}]", "[]"),
        (
            "[{absent}] [{record.absent}] [{record.absent.deeper}] [{name.first}] [{amount.x}]",
            "[] [] [] [] []",
        ),
        ("{tags}", '["a","b"]'),
        (
            "{record}",
            '{"label":"Intake","n":3,"unit":{"code":"IT"}}',
        ),  # keys sorted: a database may reorder them
        ("{tags} and {record.unit}", '["a","b"] and {"code":"IT"}'),
        ("{{name}}", "{Ana}"),
        # Braces that are no placeholder stay as written.
        ("stray { and } braces", "stray { and } braces"),
        ("{ name } {1x} {a b} {} {a.} {.a} {a-b}", "{ name } {1x} {a b} {} {a.} {.a} {a-b}"),
        ("{name", "{name"),
        ("", ""),
    ],
)
def test_fill_inserts_case_values_into_text(text, expected):
    assert fill(text, CASE) == expected


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        # Literal text by default, never a number or a variable.
        ("Request approved", "Request approved"),
        ("done", "done"),
        ("P3D", "P3D"),
        ("5", "5"),
        ("true", "true"),
        ("amount", "amount"),
        ("amount * 2", "amount * 2"),
        ("Case {business_key}", "Case K-7"),
        ("{amount} items", "120 items"),
        (" {amount}", " 120"),  # exactly one placeholder: nothing around it
        ("{amount}{amount}", "120120"),
        # Exactly one placeholder keeps the kind of the value.
        ("{amount}", 120),
        ("{half}", 2.5),
        ("{ratio}", 2.0),
        ("{paid}", True),
        ("{late}", False),
        ("{name}", "Ana"),
        ("{tags}", ["a", "b"]),
        ("{record}", CASE["record"]),
        ("{record.unit}", {"code": "IT"}),
        ("{record.n}", 3),
        ("{empty}", None),
        ("{absent}", None),
        ("{record.absent.deeper}", None),
        ("{name.first}", None),
        # =expression computes.
        ("=amount * 2", 240),
        ("=lower(name) + '!'", "ana!"),
        ("=record.label", "Intake"),
        ("= amount > 100", True),
        ("=amount / 7 > 17", True),
        ("=absent", None),
        ("=['x', name]", ["x", "Ana"]),
        ("='{name}'", "{name}"),  # an expression that holds braces as text
    ],
)
def test_value_is_text_unless_it_is_one_placeholder_or_an_expression(text, expected):
    result = value(text, CASE)
    assert result == expected and type(result) is type(expected)


@pytest.mark.parametrize("text", ["=a ** b", "=", "= ", "=amount +", "=len(amount)", "=1 / 0", "=__x"])
def test_a_failing_expression_value_is_an_expression_error(text):
    with pytest.raises(ExpressionError):
        value(text, CASE)


def test_values_keep_the_bounds_of_expressions():
    big = {"big": "x" * 6000, "huge": 10**16, "nan": float("nan"), "n": 7}
    assert fill("{big}", big) == "x" * 6000
    with pytest.raises(ExpressionError, match="10,000"):
        fill("{big}{big}", big)  # filled text is bounded as an expression's text is
    with pytest.raises(ExpressionError, match="10,000"):
        value("{big}{big}", big)
    assert value("{big}", big) == "x" * 6000
    for text in ("{huge}", "{nan}"):  # a lone placeholder gives what the expression `huge` would
        with pytest.raises(ExpressionError, match="10\\^15"):
            value(text, big)
        with pytest.raises(ExpressionError, match="10\\^15"):
            evaluate(text.strip("{}"), big)
    assert value("{n}", big) == 7


@pytest.mark.parametrize(
    "big", ["x" * 20_000, {"k": ["x" * 20_000]}, ["x" * 20_000]], ids=["text", "record", "list"]
)
def test_a_huge_amplification_is_refused_at_the_first_placeholder_instead_of_being_built(big):
    """3,333 placeholders pass the check of the template (9,999 characters), but of a 20 KB value they
    would build a 66 MB text, and a record would be encoded 3,333 times, before the limit applied."""
    template, values = "{b}" * 3333, {"b": big}
    check_value(template)
    tracemalloc.start()
    try:
        with pytest.raises(ExpressionError, match="10,000"):
            fill(template, values)
        with pytest.raises(ExpressionError, match="10,000"):
            value(template, values)
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert peak < 1_000_000  # one value at most, not 3,333


def test_what_is_inserted_is_counted_across_placeholders():
    values = {"a": "x" * 4000, "none": None}
    assert fill("{a}{a}", values) == "x" * 8000
    assert fill("{a}{a}{none}{none}", values) == "x" * 8000  # nothing inserted counts for nothing
    with pytest.raises(ExpressionError, match="10,000"):
        fill("{a}{a}{a}", values)  # each is within the limit, their sum is not


@pytest.mark.parametrize(
    "text",
    [
        "Request approved",
        "",
        "Case {business_key}",
        "{record.label}",
        "{a_1.b2.c_3} and {_hidden}",
        "{{x}}",  # an inner placeholder between stray braces
        "stray { brace",
        "stray } brace",
        "} then {",
        "=amount * 2",
        "=lower(name)",
        "P{months}M",
    ],
)
def test_check_value_accepts_text_placeholders_and_expressions(text):
    check_value(text)


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("Case {1}", "{1}"),
        ("Case {1x}", "{1x}"),
        ("{a b}", "{a b}"),
        ("{ name }", "{ name }"),
        ("{}", "{}"),
        ("{a.}", "{a.}"),
        ("{.a}", "{.a}"),
        ("{a..b}", "{a..b}"),
        ("{a-b}", "{a-b}"),
        ('Body {"a": 1}', '{"a": 1}'),
        ("stray { and } braces", "{ and }"),  # a pair is taken for a placeholder, and refused
        ("{name} and {amount + 1}", "{amount + 1}"),
        ("=a ** b", "not allowed"),
        ("=", "Enter an expression"),
        ("=amount +", "Invalid expression"),
        ("x" * 10_001, "10,000"),
    ],
)
def test_check_value_names_what_is_not_allowed(text, message):
    with pytest.raises(ValidationError, match=re.escape(message)):
        check_value(text)


# Months and years ---------------------------------------------------------------------------


@pytest.fixture
def utc():
    with timezone.override(UTC):
        yield


def at(year, month, day, hour=12):
    return datetime(year, month, day, hour, tzinfo=UTC)


@pytest.mark.parametrize(
    ("after", "text", "expected"),
    [
        (at(2026, 1, 31), "P1M", at(2026, 2, 28)),  # the day the month lacks becomes its last
        (at(2028, 1, 31), "P1M", at(2028, 2, 29)),
        (at(2026, 3, 31), "P1M", at(2026, 4, 30)),
        (at(2026, 11, 15), "P1M", at(2026, 12, 15)),
        (at(2026, 12, 15), "P1M", at(2027, 1, 15)),  # into the next year
        (at(2026, 1, 31), "P13M", at(2027, 2, 28)),
        (at(2028, 2, 29), "P1Y", at(2029, 2, 28)),  # a leap day, a year on
        (at(2028, 2, 29), "P4Y", at(2032, 2, 29)),
        (at(2026, 11, 1), "P1Y2M10D", at(2028, 1, 11)),
        (at(2026, 1, 31), "P1MT12H", at(2026, 3, 1, 0)),  # months first, then the rest
        (at(2026, 1, 31), "P6M", at(2026, 7, 31)),
        (at(2026, 1, 1), "P100Y", at(2126, 1, 1)),
        # The minute and the month are different units.
        (at(2026, 1, 31), "PT1M", at(2026, 1, 31) + timedelta(minutes=1)),
        (at(2026, 1, 31), "P1M", at(2026, 2, 28)),
        (at(2026, 1, 31), "P1DT1M", at(2026, 2, 1) + timedelta(minutes=1)),
    ],
)
def test_durations_in_months_and_years_follow_the_calendar(utc, after, text, expected):
    assert next_time("duration", text, after) == expected


def test_a_cycle_without_a_start_counts_months_from_now(utc):
    assert next_time("cycle", "R3/P1M", at(2026, 1, 31)) == at(2026, 2, 28)


def test_a_cycle_without_a_start_counts_every_repetition_from_its_anchor_and_does_not_drift(utc):
    anchor, slots, after = at(2026, 1, 31), [], at(2026, 1, 31)
    while due := next_time("cycle", "R5/P1M", after, anchor):
        slots.append(due)
        after = due  # each is found from the previous one, and still counted from the anchor
    assert slots == [at(2026, month, day) for month, day in ((2, 28), (3, 31), (4, 30), (5, 31), (6, 30))]
    assert next_time("cycle", "R5/P1M", at(2026, 3, 1), anchor) == at(2026, 3, 31)  # missed slots are skipped
    assert next_time("cycle", "R5/P1M", at(2026, 6, 30), anchor) is None  # five repetitions, used up
    # From a leap day, the fourth year is a leap day again; counting on from 28 February would miss it.
    assert next_time("cycle", "R4/P1Y", at(2031, 3, 1), at(2028, 2, 29)) == at(2032, 2, 29)
    assert next_time("cycle", "R3/PT1H", at(2026, 1, 31, 12), at(2026, 1, 31, 10)) == at(2026, 1, 31, 13)


def test_a_duration_counts_from_its_anchor_and_a_start_or_a_date_ignores_it(utc):
    anchor = at(2026, 1, 31)
    assert next_time("duration", "P1M", anchor, anchor) == at(2026, 2, 28)
    assert next_time("duration", "P1M", at(2026, 2, 27), anchor) == at(2026, 2, 28)
    assert next_time("duration", "P1M", at(2026, 2, 28), anchor) is None  # that moment has come: once only
    assert next_time("duration", "P1M", anchor, None) == at(2026, 2, 28)
    cycle, far = "R3/2026-01-31T09:00:00Z/P1M", at(2030, 1, 1)
    assert next_time("cycle", cycle, at(2026, 1, 1), far) == at(2026, 1, 31, 9)
    assert next_time("date", "2026-12-01T09:00:00Z", anchor, far) == at(2026, 12, 1, 9)


def test_a_monthly_cycle_counts_every_repetition_from_its_start_and_does_not_drift(utc):
    cycle, slots, after = "R5/2026-01-31T09:00:00Z/P1M", [], at(2026, 1, 1)
    while due := next_time("cycle", cycle, after):
        slots.append(due)
        after = due
    assert slots == [at(2026, month, day, 9) for month, day in ((1, 31), (2, 28), (3, 31), (4, 30), (5, 31))]
    yearly = "R3/2028-02-29T09:00:00Z/P1Y"
    assert next_time("cycle", yearly, at(2028, 3, 1)) == at(2029, 2, 28, 9)
    assert next_time("cycle", yearly, at(2029, 3, 1)) == at(2030, 2, 28, 9)
    assert next_time("cycle", yearly, at(2030, 3, 1)) is None  # three repetitions, used up


def test_a_cycle_of_days_still_counts_from_its_start(utc):
    cycle = "R4/2026-11-01T09:00:00Z/P1D"
    assert next_time("cycle", cycle, at(2026, 10, 1)) == at(2026, 11, 1, 9)
    assert next_time("cycle", cycle, at(2026, 11, 1, 9)) == at(2026, 11, 2, 9)  # strictly after
    assert next_time("cycle", cycle, at(2026, 11, 3, 10)) == at(2026, 11, 4, 9)
    assert next_time("cycle", cycle, at(2026, 11, 4, 9)) is None


def test_add_months_works_in_local_time():
    """A month on from 1 March at noon in New York is 1 April at noon there, an hour earlier in UTC."""
    moment = datetime(2026, 3, 1, 17, tzinfo=UTC)  # 12:00 EST
    with timezone.override(ZoneInfo("America/New_York")):
        later = add_months(moment, 1)
        assert (later.year, later.month, later.day, later.hour) == (2026, 4, 1, 12)
        assert later == datetime(2026, 4, 1, 16, tzinfo=UTC)  # 12:00 EDT
        assert add_months(datetime(2026, 1, 31, 3, tzinfo=UTC), 1).day == 28  # 22:00 on 30 January there
    with timezone.override(UTC):
        assert add_months(moment, 12) == datetime(2027, 3, 1, 17, tzinfo=UTC)
        assert add_months(moment, 0) == moment


def test_months_past_the_end_of_the_calendar_are_an_expression_error(utc):
    with pytest.raises(ExpressionError, match="calendar"):
        next_time("duration", "P12M", at(9999, 6, 1))
    with pytest.raises(ExpressionError, match="calendar"):
        next_time("cycle", "R1000/9999-06-01T00:00:00Z/P1M", at(9999, 12, 15))


def test_non_string_values_and_timers_raise_clean_errors(utc):
    from governance.services.bpms_expr import check_timer, computed

    assert computed(None) is False
    assert computed(42) is False
    for bad in (None, 42, ["x"]):
        with pytest.raises(ValidationError, match="text"):
            check_value(bad)
        with pytest.raises(ValidationError):
            check_timer("duration", bad)
        with pytest.raises(ExpressionError):
            next_time("duration", bad, at(2026, 3, 1))
