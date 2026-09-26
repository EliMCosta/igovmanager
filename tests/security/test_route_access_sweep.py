"""Resolver-driven GET sweep over every named /manage/ and /api/v1/ route.

With an empty database it proves: no route errors, anonymous users are always
rejected, and a user without roles sees no listed data and cannot open create forms
(which list units and users).
"""

from uuid import UUID

import pytest
from django.urls import URLPattern, URLResolver, get_resolver, reverse
from django.urls.converters import IntConverter, UUIDConverter

PK = UUID("12345678-1234-4234-8234-123456789abc")
CHUNKS = 4
ANONYMOUS = {302, 401, 403, 405}
FORM_WORDS = ("create", "new", "edit", "import", "upload")


def _routes(patterns, namespace=""):
    for entry in patterns:
        if isinstance(entry, URLResolver):
            if entry.namespace != "admin":
                prefix = namespace + (f"{entry.namespace}:" if entry.namespace else "")
                yield from _routes(entry.url_patterns, prefix)
        elif isinstance(entry, URLPattern) and entry.name:
            yield namespace + entry.name, entry.pattern


def _paths():
    paths = {}
    for name, pattern in _routes(get_resolver().url_patterns):
        converters = getattr(pattern, "converters", {})
        kwargs = {}
        for key in pattern.regex.groupindex:
            converter = converters.get(key)
            if key == "format":
                kwargs[key] = "json"
            elif isinstance(converter, IntConverter):
                kwargs[key] = 1
            elif converter is None or isinstance(converter, UUIDConverter):
                kwargs[key] = PK
            else:
                kwargs[key] = "example"
        try:
            path = reverse(name, kwargs=kwargs)
        except Exception:  # noqa: S112 - converters that reject the sample value
            continue
        if path.startswith(("/manage/", "/api/v1/")):
            paths.setdefault(path, name)
    return sorted(paths.items())


def _listed(payload):
    if isinstance(payload, list):
        return payload
    if isinstance(payload, dict) and isinstance(payload.get("results"), list):
        return payload["results"]
    return []


@pytest.mark.django_db
@pytest.mark.parametrize("chunk", range(CHUNKS))
def test_routes_reject_anonymous_and_expose_nothing_without_roles(client, user_factory, chunk):
    paths = _paths()[chunk::CHUNKS]
    assert len(paths) > 300
    client.raise_request_exception = False
    failures = []
    for path, name in paths:
        status = client.get(path).status_code
        if status not in ANONYMOUS:
            failures.append(f"anonymous {status} {name} {path}")

    client.force_login(user_factory(role=None))
    for path, name in paths:
        response = client.get(path)
        status = response.status_code
        if status >= 500:
            failures.append(f"no-role {status} {name} {path}")
        elif status == 200 and response.get("Content-Type", "").startswith("application/json"):
            if _listed(response.json()):
                failures.append(f"no-role sees data {name} {path}")
        elif status == 200 and PK.hex not in path.replace("-", "") and any(w in name for w in FORM_WORDS):
            failures.append(f"no-role opens form {name} {path}")
    assert not failures, "\n".join(failures)
