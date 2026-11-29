"""A small JQL-like task query language compiled to Django Q objects.

    status = IN_PROGRESS AND (priority IN (HIGH, URGENT) OR due < today+7) ORDER BY due ASC
    assignee = me AND cf.severity = High AND title ~ "report"

Fields are whitelisted and values are passed as ORM parameters, never as SQL.
"""

import re
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation
from math import isfinite

from django.core.exceptions import ValidationError
from django.db.models import F, Q
from django.utils import timezone
from django.utils.translation import gettext

# Query field -> (model lookup, kind).
FIELDS = {
    "status": ("status", "choice"),
    "priority": ("priority", "choice"),
    "type": ("structure_type", "choice"),
    "kind": ("kind", "choice"),
    "assignee": ("assignee__username", "user"),
    "project": ("project__code", "text"),
    "title": ("title", "text"),
    "description": ("description", "text"),
    "domain": ("domain", "text"),
    "start": ("start_date", "date"),
    "due": ("due_date", "date"),
    "deadline": ("deadline", "date"),
    "created": ("created_at__date", "date"),
    "updated": ("updated_at__date", "date"),
    "closed": ("closed_at__date", "date"),
    "percent": ("percent_complete", "number"),
    "estimate": ("estimated_hours", "number"),
}
OPERATORS = {
    "=": "exact",
    "!=": "exact",
    ">": "gt",
    ">=": "gte",
    "<": "lt",
    "<=": "lte",
    "~": "icontains",
    "!~": "icontains",
}
# What an API client needs to write a query, from the grammar itself (OpenAPI description of ?query=).
SYNTAX = (
    "Conditions joined by AND/OR, grouped with parentheses, negated with NOT, then ORDER BY <field> [ASC|DESC]. "
    f"Fields: {', '.join(FIELDS)}, cf.<custom field key>. Operators: {' '.join(OPERATORS)}, IN (...), NOT IN (...), "
    "IS EMPTY, IS NOT EMPTY; ~ means contains. Quote text with spaces. Dates: YYYY-MM-DD or today±N; "
    "assignee = me is the caller. Example: assignee = me AND status IN (TODO, IN_PROGRESS) AND due <= today+7 "
    'AND title ~ "report" ORDER BY due.'
)
TOKEN = re.compile(
    r"""\s*(?:
        (?P<string>"(?:[^"\\]|\\.)*")
      | (?P<op>!=|>=|<=|!~|=|>|<|~)
      | (?P<paren>[(),])
      | (?P<word>[^\s()",=<>!~]+)
    )""",
    re.VERBOSE,
)
MAX_LENGTH = 1000
MAX_DEPTH = 20


def _tokens(text):
    position, tokens = 0, []
    text = text.strip()
    while position < len(text):
        match = TOKEN.match(text, position)
        if not match or match.end() == position:
            raise ValidationError(
                gettext("Unexpected text at position %(position)s.") % {"position": position + 1}
            )
        kind = match.lastgroup
        value = match.group(kind)
        if kind == "string":
            value = re.sub(r"\\(.)", r"\1", value[1:-1])
        tokens.append((kind, value))
        position = match.end()
    return tokens


class _Parser:
    def __init__(self, text, user):
        if len(text) > MAX_LENGTH:
            raise ValidationError(gettext("The query is too long."))
        self.tokens = _tokens(text)
        self.index = 0
        self.depth = 0
        self.user = user
        self.fields = set()

    def peek(self, upper=False):
        if self.index >= len(self.tokens):
            return None
        kind, value = self.tokens[self.index]
        return value.upper() if upper and kind == "word" else value

    def take(self):
        if self.index >= len(self.tokens):
            raise ValidationError(gettext("The query ends unexpectedly."))
        self.index += 1
        return self.tokens[self.index - 1]

    def expect(self, value):
        kind, found = self.take()
        if (found.upper() if kind == "word" else found) != value:
            raise ValidationError(
                gettext("Expected %(expected)s near “%(found)s”.") % {"expected": value, "found": found}
            )

    def parse(self):
        condition = Q() if self.peek(upper=True) in (None, "ORDER") else self.expression()
        order = []
        if self.peek(upper=True) == "ORDER":
            self.take()
            self.expect("BY")
            while True:
                kind, name = self.take()
                if kind != "word":
                    raise ValidationError(gettext("Expected a field near “%(found)s”.") % {"found": name})
                lookup = self.lookup(name.lower())
                direction = self.peek(upper=True)
                if direction in {"ASC", "DESC"}:
                    self.take()
                field = F(lookup)
                order.append(
                    field.desc(nulls_last=True) if direction == "DESC" else field.asc(nulls_last=True)
                )
                if self.peek() != ",":
                    break
                self.take()
        if self.peek() is not None:
            raise ValidationError(gettext("Unexpected “%(found)s”.") % {"found": self.peek()})
        return condition, order

    def expression(self):
        result = self.conjunction()
        while self.peek(upper=True) == "OR":
            self.take()
            result |= self.conjunction()
        return result

    def conjunction(self):
        result = self.term()
        while self.peek(upper=True) == "AND":
            self.take()
            result &= self.term()
        return result

    def term(self):
        if self.peek(upper=True) == "NOT":
            self.take()
            self.depth += 1
            if self.depth > MAX_DEPTH:
                raise ValidationError(gettext("The query nesting is too deep."))
            try:
                return ~self.term()
            finally:
                self.depth -= 1
        if self.peek() == "(":
            self.take()
            self.depth += 1
            if self.depth > MAX_DEPTH:
                raise ValidationError(gettext("The query nesting is too deep."))
            try:
                result = self.expression()
                self.expect(")")
                return result
            finally:
                self.depth -= 1
        return self.condition()

    def lookup(self, name):
        if name.startswith("cf.") and re.fullmatch(r"cf\.[a-z][a-z0-9_]*", name):
            key = name[3:]
            # Every filter ends in an explicit lookup, so Django reads the key as a JSON key even when it is
            # named like a lookup (range, contains, ...). "__" alone would descend into a nested key.
            if "__" in key:
                raise ValidationError(gettext("Invalid custom field “%(field)s”.") % {"field": name})
            return f"custom_values__{key}"
        field, colon, value = name.partition(":")
        if colon and field in FIELDS:
            raise ValidationError(
                gettext("Separate the field from its value with an operator, as in %(example)s.")
                % {"example": f'{field} ~ "{value}"'}
            )
        if name not in FIELDS:
            raise ValidationError(
                gettext("Unknown field “%(field)s”. Use %(fields)s or cf.<key>.")
                % {"field": name, "fields": ", ".join(FIELDS)}
            )
        return FIELDS[name][0]

    def value(self, name, raw, *, quoted=False):
        kind = "custom" if name.startswith("cf.") else FIELDS[name][1]
        if kind == "custom" and quoted:
            return raw
        lowered = raw.lower()
        if kind == "user" and lowered in {"me", "currentuser()"}:
            return self.user.get_username()
        if kind == "choice":
            return raw.upper()
        if kind == "date":
            try:
                match = re.fullmatch(r"today(?:([+-])(\d+)d?)?", lowered)
                if match:
                    offset = int(match.group(2) or 0) * (-1 if match.group(1) == "-" else 1)
                    return timezone.localdate() + timedelta(days=offset)
                return date.fromisoformat(raw)
            except (ValueError, OverflowError) as exc:
                raise ValidationError(
                    gettext("“%(value)s” is not a date (YYYY-MM-DD or today±N).") % {"value": raw}
                ) from exc
        if kind in {"number", "custom"}:
            try:
                number = Decimal(raw)
            except InvalidOperation as exc:
                if kind == "custom":
                    return raw
                raise ValidationError(gettext("“%(value)s” is not a number.") % {"value": raw}) from exc
            if not number.is_finite() or not isfinite(float(number)):
                raise ValidationError(gettext("“%(value)s” is not a number.") % {"value": raw})
            if kind == "number":
                return number
            # JSON queries bind native numbers; integers outside the database's range use a float.
            if number == number.to_integral_value() and abs(number) <= 2**63 - 1:
                return int(number)
            return float(number)
        return raw

    def take_value(self, name):
        token_kind, raw = self.take()
        if token_kind not in {"word", "string"}:
            raise ValidationError(gettext("Expected a value near “%(found)s”.") % {"found": raw})
        if token_kind == "word" and raw.lower() == "currentuser" and self.peek() == "(":
            self.take()
            self.expect(")")
            raw = f"{raw}()"
        return self.value(name, raw, quoted=token_kind == "string")

    def condition(self):
        kind, name = self.take()
        if kind != "word":
            raise ValidationError(gettext("Expected a field near “%(found)s”.") % {"found": name})
        name = name.lower()
        lookup = self.lookup(name)
        self.fields.add(name)
        if self.peek(upper=True) == "IS":
            self.take()
            negate = self.peek(upper=True) == "NOT"
            if negate:
                self.take()
            self.expect("EMPTY")
            empty = Q(**{f"{lookup}__isnull": True})
            if FIELDS.get(name, ("", ""))[1] == "text":
                empty |= Q(**{lookup: ""})
            return ~empty if negate else empty
        # A custom field's condition also requires its key: negated (!=, NOT IN, NOT ...), it then keeps the
        # tasks lacking it, as Django does for the NULLs of a nullable column.
        present = Q(**{f"{lookup}__isnull": False}) if name.startswith("cf.") else Q()
        negate = self.peek(upper=True) == "NOT"
        if negate:
            self.take()
            if self.peek(upper=True) != "IN":
                raise ValidationError(gettext("Use NOT IN, or != for a single value."))
        if self.peek(upper=True) == "IN":
            self.take()
            self.expect("(")
            values = []
            while True:
                values.append(self.take_value(name))
                if self.peek() == ")":
                    self.take()
                    break
                self.expect(",")
            result = Q(**{f"{lookup}__in": values}) & present
            return ~result if negate else result
        kind, operator = self.take()
        if kind != "op":
            raise ValidationError(gettext("Expected an operator after %(field)s.") % {"field": name})
        value = self.take_value(name)
        lookup_type = OPERATORS[operator]
        if name.startswith("cf.") and operator in {"=", "!="} and isinstance(value, str):
            # Matches a text or choice value, or one of a labels field's entries.
            result = Q(**{f"{lookup}__exact": value}) | Q(**{f"{lookup}__icontains": f'"{value}"'})
        else:
            result = Q(**{f"{lookup}__{lookup_type}": value})
        result &= present
        return ~result if operator in {"!=", "!~"} else result


def compile_query(text, user):
    """(Q filter, order_by expressions, field names used) for a task query."""
    parser = _Parser(text, user)
    condition, order = parser.parse()
    return condition, order, parser.fields
