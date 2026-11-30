from __future__ import annotations

import json
import math

from django.utils.translation import gettext
from rest_framework.exceptions import ParseError
from rest_framework.parsers import JSONParser
from rest_framework.utils.json import strict_constant

MAX_JSON_DEPTH = 32


def _strip_bom(raw: bytes | str) -> bytes | str:
    if isinstance(raw, bytes) and raw.startswith(b"\xef\xbb\xbf"):
        return raw[3:]
    if isinstance(raw, str) and raw.startswith("\ufeff"):
        return raw[1:]
    return raw


def _finite_float(literal: str) -> float:
    value = float(literal)
    if not math.isfinite(value):
        raise ValueError("JSON number is outside the supported floating-point range.")
    return value


def _loads(raw: bytes | str):
    # The stdlib preserves integer tokens beyond the native decoder's integer range.
    return json.loads(_strip_bom(raw), parse_constant=strict_constant, parse_float=_finite_float)


def _check_json_depth(value, max_depth: int = MAX_JSON_DEPTH) -> None:
    """Iteratively verify parsed JSON nesting depth without risking Python stack overflow."""
    stack = [(value, 1)]
    while stack:
        current, depth = stack.pop()
        if isinstance(current, dict):
            if depth > max_depth:
                raise ValueError("JSON nesting depth limit exceeded.")
            for item in current.values():
                if isinstance(item, (dict, list)):
                    stack.append((item, depth + 1))
        elif isinstance(current, list):
            if depth > max_depth:
                raise ValueError("JSON nesting depth limit exceeded.")
            for item in current:
                if isinstance(item, (dict, list)):
                    stack.append((item, depth + 1))


def load_bounded_json(raw: bytes | str, *, max_depth: int = MAX_JSON_DEPTH):
    """Parse JSON with exact integers and bounded nesting."""
    try:
        text = raw.decode("utf-8") if isinstance(raw, bytes) else raw
        data = _loads(text)
    except RecursionError as exc:
        raise ValueError("JSON nesting depth limit exceeded.") from exc
    _check_json_depth(data, max_depth=max_depth)
    return data


class JSONObjectParser(JSONParser):
    """JSON parser for an API whose endpoints all read named fields: an array, string or null body is a 400.

    Kept out of core.api, which imports rest_framework.views: the parser setting is read while that module loads.
    """

    def parse(self, stream, media_type=None, parser_context=None):
        parser_context = parser_context or {}
        encoding = (parser_context.get("encoding") or "utf-8").lower()
        raw = stream.read()
        try:
            text = raw.decode(encoding) if isinstance(raw, bytes) else raw
            data = _loads(text)
        except ValueError as exc:
            raise ParseError(f"JSON parse error - {exc}") from exc
        except RecursionError as exc:
            raise ParseError(gettext("JSON nesting depth limit exceeded.")) from exc
        try:
            _check_json_depth(data)
        except ValueError as exc:
            raise ParseError(gettext("JSON nesting depth limit exceeded.")) from exc
        if not isinstance(data, dict):
            raise ParseError(gettext("The request body must be a JSON object."))
        return data
