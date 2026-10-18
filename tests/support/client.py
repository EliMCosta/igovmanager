"""Browser-like navigation for tests of collection content.

A collection's initial URL is canonicalized to carry its analysis parameters.
Follow only that same-path redirect; login, permission and workflow redirects
remain observable. Protocol tests opt out with follow_scope=False.
"""

from urllib.parse import parse_qs, urlsplit

from django.test import Client


class NavigationClient(Client):
    def get(self, path, data=None, follow=False, *, follow_scope=True, **extra):
        response = super().get(path, data, follow=follow, **extra)
        if follow_scope and not follow and response.status_code == 302:
            target = urlsplit(response.url)
            request = response.wsgi_request
            if (
                getattr(request, "analysis_canonicalize", False)
                and target.path == request.path
                and "scope_unit" in parse_qs(target.query)
            ):
                response = super().get(response.url, follow=False, **extra)
        return response


def without_analysis(url):
    """Compare workflow destinations independently of their explicit analysis context."""
    from urllib.parse import parse_qsl, urlencode, urlunsplit

    if "scope_" not in str(url):
        return url
    parts = urlsplit(url)
    query = [
        (key, value)
        for key, value in parse_qsl(parts.query, keep_blank_values=True)
        if not key.startswith("scope_")
    ]
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), parts.fragment))


def without_analysis_html(body):
    """Keep existing workflow HTML checks independent of query context."""
    import re
    from html import escape, unescape

    def clean(match):
        return match[1] + '="' + escape(without_analysis(unescape(match[2])), quote=True) + '"'

    return re.sub(r'(href|action)="([^"\n]*scope_[^"\n]*)"', clean, body)


def compact_html(body):
    """HTML with whitespace around tags removed, so checks follow structure and text, not formatting."""
    import re

    return re.sub(r"\s*(<[^>]+>)\s*", r"\1", re.sub(r"\s+", " ", body)).strip()


def institutional_url(url):
    from urllib.parse import parse_qsl, urlencode, urlunsplit

    parts = urlsplit(url)
    params = dict(parse_qsl(parts.query, keep_blank_values=True))
    params.update(scope_unit="all", scope_content="institutional")
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(params), parts.fragment))


def refused_post(response):
    """An explained management refusal on POST: back to the origin (the home without one) and a message."""
    from django.contrib.messages import get_messages
    from django.urls import reverse

    return (
        response.status_code == 302
        and without_analysis(response.url) == reverse("management:index")
        and any(message.level_tag == "error" for message in get_messages(response.wsgi_request))
    )


def staff_user(user_factory, unit, role="CONTRACT_MANAGER"):
    """A user of ``role`` at ``unit`` who can sign in to the admin site."""
    from core.models import Role

    user = user_factory(role=getattr(Role, role), unit=unit)
    user.is_staff = True
    user.save(update_fields=["is_staff"])
    return user
