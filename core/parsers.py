from __future__ import annotations

from django.utils.translation import gettext
from rest_framework.exceptions import ParseError
from rest_framework.parsers import JSONParser


class JSONObjectParser(JSONParser):
    """JSON parser for an API whose endpoints all read named fields: an array, string or null body is a 400.

    Kept out of core.api, which imports rest_framework.views: the parser setting is read while that module loads.
    """

    def parse(self, stream, media_type=None, parser_context=None):
        data = super().parse(stream, media_type, parser_context)
        if not isinstance(data, dict):
            raise ParseError(gettext("The request body must be a JSON object."))
        return data
