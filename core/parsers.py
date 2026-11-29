from __future__ import annotations

import json

from django.utils.translation import gettext
from rest_framework.exceptions import ParseError
from rest_framework.parsers import JSONParser

MAX_JSON_DEPTH = 32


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
    """Parse JSON safely, rejecting excessive nesting depth and RecursionError as ValueError."""
    try:
        data = json.loads(raw)
    except RecursionError as exc:
        raise ValueError("JSON nesting depth limit exceeded.") from exc
    _check_json_depth(data, max_depth=max_depth)
    return data


class JSONObjectParser(JSONParser):
    """JSON parser for an API whose endpoints all read named fields: an array, string or null body is a 400.

    Kept out of core.api, which imports rest_framework.views: the parser setting is read while that module loads.
    """

    def parse(self, stream, media_type=None, parser_context=None):
        try:
            data = super().parse(stream, media_type, parser_context)
        except RecursionError as exc:
            raise ParseError(gettext("JSON nesting depth limit exceeded.")) from exc
        try:
            _check_json_depth(data)
        except ValueError as exc:
            raise ParseError(gettext("JSON nesting depth limit exceeded.")) from exc
        if not isinstance(data, dict):
            raise ParseError(gettext("The request body must be a JSON object."))
        return data
