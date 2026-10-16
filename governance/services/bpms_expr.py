"""Safe expressions and timers of executable process models.

An expression is a whitelisted subset of Python syntax evaluated over a dict of variables: no
attribute access on objects (``a.b`` reads the key ``b`` of the dict ``a``), no imports, no
lambdas or comprehensions, only the functions in FUNCTIONS, and bounded sizes. Nothing here uses
eval, compile or getattr.
"""

import ast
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


# Timers ---------------------------------------------------------------------------------------

DURATION = re.compile(
    r"\AP(?:(?P<weeks>\d+)W|(?:(?P<days>\d+)D)?(?:T(?:(?P<hours>\d+)H)?(?:(?P<minutes>\d+)M)?"
    r"(?:(?P<seconds>\d+(?:\.\d+)?)S)?)?)\Z"
)
CYCLE = re.compile(r"\AR(?P<count>\d{0,4})/(?:(?P<start>[^/]+)/)?(?P<duration>[^/]+)\Z")


def _duration(text):
    if re.match(r"\AP[^T]*[YM]", text):
        raise ValidationError(_("Year and month durations are not supported; use weeks, days or hours."))
    match = DURATION.match(text)
    if not match or text in {"P", "PT"} or text.endswith("T"):
        raise ValidationError(_("Enter a duration such as P3D, PT4H or P2W."))
    units = {"weeks": 604800, "days": 86400, "hours": 3600, "minutes": 60, "seconds": 1}
    seconds = sum(float(value) * units[key] for key, value in match.groupdict().items() if value)
    if seconds > MAX_DURATION.total_seconds():
        raise ValidationError(_("Durations are limited to 100 years."))
    if seconds < 60:  # a cycle of shorter steps would fire its repetitions in a burst
        raise ValidationError(_("A duration must be at least one minute."))
    return timedelta(seconds=seconds)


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
    return parsers[kind](text.strip())


def check_timer(kind, text):
    """Timer values are ISO 8601; one starting with ``=`` is an expression."""
    text = (text or "").strip()
    if text.startswith("="):
        if kind not in {"date", "duration", "cycle"}:
            raise ValidationError(_("Unknown timer type."))
        check(text[1:])
        return
    _timer(kind, text)


def next_time(kind, text, after):
    """The first due moment strictly after ``after``, or None when the timer has no further one.

    A duration, and a cycle without a start, count from ``after``; a cycle with a start repeats
    from it. Expressions are evaluated by the caller and their result passed here.
    """
    if (text or "").strip().startswith("="):
        raise ExpressionError(_("Evaluate the timer expression first."))
    try:
        value = _timer(kind, text)
    except ValidationError as exc:
        raise ExpressionError(exc.messages[0]) from exc
    try:
        if kind == "date":
            return value if value > after else None
        if kind == "duration":
            return after + value
        count, start, step = value
        if not start:
            return after + step
        index = 0 if after < start else int((after - start) / step) + 1
        return start + index * step if index < count else None
    except OverflowError as exc:
        raise ExpressionError(_("This timer falls outside the calendar.")) from exc
