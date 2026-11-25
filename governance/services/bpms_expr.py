"""Safe expressions, values and timers of executable process models.

An expression is a whitelisted subset of Python syntax evaluated over a dict of variables: no
attribute access on objects (``a.b`` reads the key ``b`` of the dict ``a``), no imports, no
lambdas or comprehensions, only the functions in FUNCTIONS, and bounded sizes. Nothing here uses
eval, compile or getattr.

A value is what a modeler types in a parameter, preset, due time or timer: text as written, with
each ``{name}`` placeholder replaced by the case value of that name, or ``=expression`` to compute
it. Conditions and correlation keys are expressions.
"""

import ast
import calendar
import json
import math
import re
from datetime import date, datetime, time, timedelta
from functools import lru_cache

from django.core.exceptions import ValidationError
from django.utils import timezone
from django.utils.translation import gettext as _

MAX_TEXT, MAX_NODES, MAX_NUMBER, MAX_SIZE = 1000, 200, 10**15, 10_000
MAX_DURATION = timedelta(days=36525)  # 100 years: keeps every timer computation within the calendar
ALIASES = {"true": True, "false": False, "null": None}
FUNCTIONS = {
    "len": lambda value: len(_kind(value, "str", "list", "dict")),
    "lower": lambda value: _kind(value, "str").lower(),
    "upper": lambda value: _kind(value, "str").upper(),
    "today": lambda: timezone.localdate().isoformat(),
    "days": lambda moment, count: _days(moment, count),
}
NODES = (
    *(ast.Expression, ast.BoolOp, ast.UnaryOp, ast.Compare, ast.BinOp, ast.Constant, ast.Name),
    *(ast.List, ast.Tuple, ast.Subscript, ast.Attribute, ast.Call),
)
# Operators are checked on the node using them, so a refusal quotes that node's text.
OPERATORS = (
    *(ast.And, ast.Or, ast.Not, ast.USub, ast.UAdd, ast.Add, ast.Sub, ast.Mult, ast.Div, ast.Mod),
    *(ast.Eq, ast.NotEq, ast.Lt, ast.LtE, ast.Gt, ast.GtE, ast.In, ast.NotIn, ast.Load),
)


class ExpressionError(ValueError):
    """An expression that cannot be evaluated over these variables."""


def _kind(value, *kinds):
    """``value`` itself if its kind is one of ``kinds``; refuses any other kind."""
    if _kind_of(value) not in kinds:
        raise ExpressionError(_("This operation does not apply to that kind of value."))
    return value


def _kind_of(value):
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "bool"
    if isinstance(value, (int, float)):
        return "number"
    if isinstance(value, str):
        return "str"
    if isinstance(value, (list, tuple)):
        return "list"
    if isinstance(value, dict):
        return "dict"
    return "other"


def _days(moment, count):
    """``days(date, n)``: the ISO date ``n`` days after the ISO date or date-time ``moment`` (before it when ``n``
    is negative); a date-time counts from its local date. days("2026-11-01", -30) is "2026-10-02"."""
    try:
        parsed = datetime.fromisoformat(_kind(moment, "str"))
        if _kind(count, "number") != int(count):
            raise ValueError(count)
        day = timezone.localdate(parsed) if timezone.is_aware(parsed) else parsed.date()
        return (day + timedelta(days=int(count))).isoformat()
    except (TypeError, ValueError, OverflowError) as exc:
        raise ExpressionError(
            _("days() takes a date such as 2026-11-01 and a whole number of days.")
        ) from exc


def _parse(text):
    if not isinstance(text, str) or not text.strip():
        raise ValidationError(_("Enter an expression."))
    return _parse_text(text)


@lru_cache(maxsize=512)
def _parse_text(text):
    if len(text) > MAX_TEXT:
        raise ValidationError(_("Expressions are limited to 1,000 characters."))
    try:
        tree = ast.parse(text.strip(), mode="eval")
    except (SyntaxError, ValueError) as exc:
        raise ValidationError(
            _("Invalid expression: %(error)s") % {"error": getattr(exc, "msg", exc)}
        ) from exc
    nodes = list(ast.walk(tree))
    if len(nodes) > MAX_NODES:
        raise ValidationError(_("This expression is too long; split it into simpler conditions."))
    for node in nodes:
        if isinstance(node, OPERATORS):
            continue
        operators = [getattr(node, "op", None), *getattr(node, "ops", ())]
        refused = not isinstance(node, NODES) or not all(
            isinstance(op, (OPERATORS, type(None))) for op in operators
        )
        if isinstance(node, ast.Constant):
            value = node.value
            refused = not (value is None or isinstance(value, (str, int, float))) or (
                _kind_of(value) == "number" and abs(value) > MAX_NUMBER
            )
        elif isinstance(node, ast.Name):
            refused = node.id.startswith("_")
        elif isinstance(node, ast.Attribute):
            refused = node.attr.startswith("_")
        elif isinstance(node, ast.Subscript):
            refused = isinstance(node.slice, ast.Slice)
        elif isinstance(node, ast.Call):
            refused = not isinstance(node.func, ast.Name) or node.func.id not in FUNCTIONS or node.keywords
            refused = refused or any(isinstance(arg, ast.Starred) for arg in node.args)
        if refused:
            raise ValidationError(
                _("“%(part)s” is not allowed in an expression.")
                % {"part": ast.get_source_segment(text.strip(), node) or type(node).__name__}
            )
    return tree


def check(text):
    """Raises ValidationError naming what the expression may not contain."""
    _parse(text)


def evaluate(text, variables):
    try:
        tree = _parse(text)
    except ValidationError as exc:
        raise ExpressionError(exc.messages[0]) from exc
    try:
        return _value(_eval(tree.body, variables))
    except (TypeError, ZeroDivisionError, OverflowError) as exc:
        raise ExpressionError(_("This expression cannot be evaluated: %(error)s") % {"error": exc}) from exc
    except (RecursionError, MemoryError) as exc:  # e.g. comparing values nested thousands deep
        raise ExpressionError(_("The values are nested too deeply or are too large to evaluate.")) from exc


def _value(value):
    kind = _kind_of(value)
    if kind == "number" and not (math.isfinite(value) and abs(value) <= MAX_NUMBER):
        raise ExpressionError(_("Numbers are limited to 10^15."))
    if kind in {"str", "list"} and len(value) > MAX_SIZE:
        raise ExpressionError(_("Texts and lists are limited to 10,000 items."))
    return value


def _lookup(container, key):
    if container is None:
        return None
    if isinstance(container, dict):
        return (
            container.get(key) if isinstance(key, (str, int, float)) and not isinstance(key, bool) else None
        )
    if isinstance(container, (list, tuple)) and _kind_of(key) == "number" and isinstance(key, int):
        return container[key] if -len(container) <= key < len(container) else None
    raise ExpressionError(_("Only keys of records and positions in lists can be read."))


def _equal(left, right):
    """Equality without coercion, down through lists and records (1 is not true)."""
    kind = _kind_of(left)
    if kind != _kind_of(right):
        return False
    if kind == "list":
        return len(left) == len(right) and all(map(_equal, left, right))
    if kind == "dict":
        return left.keys() == right.keys() and all(_equal(value, right[key]) for key, value in left.items())
    return left == right


def _compare(op, left, right):
    if isinstance(op, (ast.Eq, ast.NotEq)):
        same = _equal(left, right)
        return same if isinstance(op, ast.Eq) else not same
    if isinstance(op, (ast.In, ast.NotIn)):
        kind = _kind_of(right)
        if kind == "str":
            found = _kind(left, "str") in right
        elif kind == "list":
            found = any(_compare(ast.Eq(), left, item) for item in right)
        elif kind == "dict":
            found = left in right if _kind_of(left) in {"str", "number"} else False
        else:
            raise ExpressionError(_("“in” needs a text, a list or a record on its right."))
        return found if isinstance(op, ast.In) else not found
    if _kind_of(left) != _kind_of(right) or _kind_of(left) not in {"number", "str"}:
        raise ExpressionError(_("Only numbers with numbers, or texts with texts, can be ordered."))
    return {ast.Lt: left < right, ast.LtE: left <= right, ast.Gt: left > right, ast.GtE: left >= right}[
        type(op)
    ]


def _arithmetic(op, left, right):
    kinds = (_kind_of(left), _kind_of(right))
    if isinstance(op, ast.Add) and kinds[0] == kinds[1] and kinds[0] in {"number", "str", "list"}:
        return [*left, *right] if kinds[0] == "list" else left + right
    if kinds != ("number", "number"):
        raise ExpressionError(_("Arithmetic applies to numbers only (texts and lists can be added)."))
    if isinstance(op, ast.Sub):
        return left - right
    if isinstance(op, ast.Mult):
        return left * right
    if isinstance(op, ast.Div):
        return left / right
    return left % right


def _eval(node, variables):
    if isinstance(node, ast.Constant):
        return node.value
    if isinstance(node, ast.Name):
        return ALIASES[node.id] if node.id in ALIASES else variables.get(node.id)
    if isinstance(node, (ast.List, ast.Tuple)):
        return _value([_eval(item, variables) for item in node.elts])
    if isinstance(node, ast.Attribute):
        return _lookup(_eval(node.value, variables), node.attr)
    if isinstance(node, ast.Subscript):
        return _lookup(_eval(node.value, variables), _eval(node.slice, variables))
    if isinstance(node, ast.BoolOp):
        for item in node.values:
            value = _eval(item, variables)
            if bool(value) != isinstance(node.op, ast.And):
                return value
        return value
    if isinstance(node, ast.UnaryOp):
        value = _eval(node.operand, variables)
        if isinstance(node.op, ast.Not):
            return not value
        _kind(value, "number")
        return -value if isinstance(node.op, ast.USub) else value
    if isinstance(node, ast.Compare):
        left = _eval(node.left, variables)
        for op, comparator in zip(node.ops, node.comparators, strict=True):
            right = _eval(comparator, variables)
            if not _compare(op, left, right):
                return False
            left = right
        return True
    if isinstance(node, ast.BinOp):
        return _value(_arithmetic(node.op, _eval(node.left, variables), _eval(node.right, variables)))
    # ast.Call: _parse admits only the FUNCTIONS names with positional arguments.
    return _value(FUNCTIONS[node.func.id](*(_eval(arg, variables) for arg in node.args)))


# Values ---------------------------------------------------------------------------------------

PLACEHOLDER = re.compile(r"\{([A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*)\}")
BRACES = re.compile(r"\{([^{}]*)\}")  # anything between braces, which ``check_value`` takes for a placeholder


def computed(text):
    """Whether a value is worked out from the case when it is used: an ``=expression`` or text with a
    placeholder."""
    return isinstance(text, str) and (text.startswith("=") or bool(PLACEHOLDER.search(text)))


def _read(path, values):
    """The case value at a dotted path of record keys; whatever is not there is null."""
    for key in path.split("."):
        values = values.get(key) if isinstance(values, dict) else None
    return values


def as_text(item):
    """A value as it reads inside a text: numbers plain, ``true`` and ``false``, nothing for null, lists
    and records as compact JSON (keys sorted, as PostgreSQL does not keep their order)."""
    kind = _kind_of(item)
    if kind == "null":
        return ""
    if kind == "bool":
        return "true" if item else "false"
    if kind == "number" and isinstance(item, float) and item.is_integer():
        return str(int(item))
    if kind in {"list", "dict"}:
        return json.dumps(item, separators=(",", ":"), ensure_ascii=False, sort_keys=True)
    return str(item)


def fill(text, values):
    """``text`` with each ``{name}`` replaced by the case value of that name (``{record.label}`` reads
    the key ``label`` of the record ``record``); a missing value inserts nothing. Any other brace stays
    as written. What is inserted is counted as it goes, so a text that would pass the size limit is
    refused at the placeholder that passes it instead of being built."""
    inserted = 0

    def insert(found):
        nonlocal inserted
        piece = as_text(_read(found[1], values))
        inserted += len(piece)
        if inserted > MAX_SIZE:
            raise ExpressionError(_("Texts and lists are limited to 10,000 items."))
        return piece

    return _value(PLACEHOLDER.sub(insert, text))


def value(text, values):
    """What a typed value gives over the case ``values``: ``=expression`` is computed, text that is exactly
    one ``{name}`` is that case value as it is (a number stays a number, a record a record), and any
    other text is ``fill``ed."""
    if text.startswith("="):
        return evaluate(text[1:], values)
    if found := PLACEHOLDER.fullmatch(text):
        return _value(_read(found[1], values))
    return fill(text, values)


def check_value(text):
    """Raises ValidationError naming what a value may not contain: after an ``=``, a valid expression;
    otherwise only ``{name}`` placeholders between braces."""
    if not isinstance(text, str):
        raise ValidationError(_("Enter a text value."))
    if text.startswith("="):
        check(text[1:])
    elif len(text) > MAX_SIZE:
        raise ValidationError(_("Texts and lists are limited to 10,000 items."))
    else:
        for found in BRACES.finditer(text):
            if not PLACEHOLDER.fullmatch(found[0]):
                raise ValidationError(
                    _(
                        "“%(part)s” is not a valid placeholder; "
                        "write the name of a case value, such as {amount} or {record.label}."
                    )
                    % {"part": found[0]}
                )


# Timers ---------------------------------------------------------------------------------------

DURATION = re.compile(
    r"\AP(?:(?P<weeks>\d+)W|(?:(?P<years>\d+)Y)?(?:(?P<months>\d+)M)?(?:(?P<days>\d+)D)?"
    r"(?:T(?:(?P<hours>\d+)H)?(?:(?P<minutes>\d+)M)?(?:(?P<seconds>\d+(?:\.\d+)?)S)?)?)\Z"
)
CYCLE = re.compile(r"\AR(?P<count>\d{0,4})/(?:(?P<start>[^/]+)/)?(?P<duration>[^/]+)\Z")
UNITS = {"weeks": 604800, "days": 86400, "hours": 3600, "minutes": 60, "seconds": 1}
MONTH = 2629800  # seconds of an average month (a year of 365.25 days over 12), for the limits only


def add_months(moment, count):
    """``moment`` (an aware datetime) plus ``count`` months of local time; a day the month lacks becomes
    its last (31 January plus a month is 28 or 29 February)."""
    local = timezone.localtime(moment)
    year, month = divmod(local.year * 12 + local.month - 1 + count, 12)
    try:
        return local.replace(
            year=year, month=month + 1, day=min(local.day, calendar.monthrange(year, month + 1)[1])
        )
    except ValueError as exc:  # beyond the year 9999
        raise OverflowError("date value out of range") from exc


def _duration(text):
    """(months, timedelta) of an ISO 8601 duration: years and months are calendar months, the rest exact."""
    match = DURATION.match(text)
    if not match or text in {"P", "PT"} or text.endswith("T"):
        raise ValidationError(_("Enter a duration such as P3D, PT4H or P2W."))
    given = {key: float(number) for key, number in match.groupdict().items() if number}
    months = given.pop("years", 0) * 12 + given.pop("months", 0)
    seconds = sum(number * UNITS[key] for key, number in given.items())
    total = seconds + months * MONTH
    if total > MAX_DURATION.total_seconds():
        raise ValidationError(_("Durations are limited to 100 years."))
    if total < 60:  # a cycle of shorter steps would fire its repetitions in a burst
        raise ValidationError(_("A duration must be at least one minute."))
    return int(months), timedelta(seconds=seconds)


def _later(moment, step, times=1):
    """``moment`` plus ``times`` steps: the months by the calendar, then the rest exactly."""
    months, exact = step
    return (add_months(moment, months * times) if months else moment) + exact * times


def _moment(text):
    if "T" not in text:
        try:
            day = date.fromisoformat(text)
        except ValueError as exc:
            raise ValidationError(
                _("Enter a timer date such as 2026-11-01 or 2026-11-01T09:00:00Z.")
            ) from exc
        return timezone.make_aware(datetime.combine(day, time()))
    try:
        moment = datetime.fromisoformat(text)
    except ValueError as exc:
        raise ValidationError(_("Enter a timer date such as 2026-11-01 or 2026-11-01T09:00:00Z.")) from exc
    if moment.tzinfo is None:
        raise ValidationError(_("Include the time zone in the timer date (for example Z or -03:00)."))
    return moment


def _cycle(text):
    match = CYCLE.match(text)
    if not match and re.match(r"\AR\d{5,}/", text):
        raise ValidationError(_("A cycle takes between 1 and 1,000 repetitions (R1 to R1000)."))
    if not match:
        raise ValidationError(_("Enter a cycle such as R3/PT1H or R3/2026-11-01T09:00:00Z/P1D."))
    if not match["count"] or not 1 <= int(match["count"]) <= 1000:
        raise ValidationError(_("A cycle takes between 1 and 1,000 repetitions (R1 to R1000)."))
    return int(match["count"]), match["start"] and _moment(match["start"]), _duration(match["duration"])


def _timer(kind, text):
    parsers = {"date": _moment, "duration": _duration, "cycle": _cycle}
    if kind not in parsers:
        raise ValidationError(_("Unknown timer type."))
    if not isinstance(text, str):
        return parsers[kind]("")
    return parsers[kind](text.strip())


def check_timer(kind, text):
    """Timer values are ISO 8601; one starting with ``=`` is an expression and one with ``{name}``
    placeholders is completed from the case when the timer is set."""
    text = text.strip() if isinstance(text, str) else ""
    if computed(text):
        if kind not in {"date", "duration", "cycle"}:
            raise ValidationError(_("Unknown timer type."))
        check_value(text)
        return
    _timer(kind, text)


def next_time(kind, text, after, anchor=None):
    """The first due moment strictly after ``after``, or None when the timer has no further one.

    A duration, and a cycle without a start, count from ``anchor`` (by default ``after``, the moment
    the timer is set); a cycle with a start counts from that start. Every repetition of a cycle is
    counted from there, never from the previous one, so a monthly cycle does not drift (31 January,
    28 February, 31 March). Values (``=expression`` or ``{name}``) are worked out by the caller and
    their result passed here.
    """
    if not isinstance(text, str):
        text = ""
    if text.strip().startswith("="):
        raise ExpressionError(_("Evaluate the timer expression first."))
    try:
        parsed = _timer(kind, text)
    except ValidationError as exc:
        raise ExpressionError(exc.messages[0]) from exc
    anchor = after if anchor is None else anchor
    try:
        if kind == "date":
            return parsed if parsed > after else None
        if kind == "duration":
            return due if (due := _later(anchor, parsed)) > after else None
        count, start, step = parsed
        base, first = (start, 0) if start else (anchor, 1)
        # ponytail: a linear scan of at most 1000 repetitions per call, each counted from its base so that
        # months do not drift; estimate the repetition from the elapsed time if that limit is ever raised.
        for index in range(first, first + count):
            if (due := _later(base, step, index)) > after:
                return due
        return None
    except OverflowError as exc:
        raise ExpressionError(_("This timer falls outside the calendar.")) from exc
