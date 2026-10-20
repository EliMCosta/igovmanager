import pytest
from django.contrib.messages import get_messages
from django.contrib.messages.storage.fallback import FallbackStorage
from django.core.exceptions import PermissionDenied, ValidationError
from django.http import HttpResponseRedirect
from django.test import RequestFactory
from django.urls import reverse

from core.middleware import HtmxLoginRedirectMiddleware, ValidationErrorMiddleware


def request(method, path, **extra):
    item = getattr(RequestFactory(), method)(path, **extra)
    item.session = {}
    item._messages = FallbackStorage(item)
    return item


def test_model_guard_rejection_returns_to_form_with_reason():
    middleware = ValidationErrorMiddleware(lambda request: None)
    error = ValidationError("Execution requires a current plan.")
    post = request("post", "/manage/sources/1/?tab=status")
    post.META["HTTP_REFERER"] = "/manage/sources/1/?tab=status"
    response = middleware.process_exception(post, error)
    assert response.status_code == 302 and response.url == "/manage/sources/1/?tab=status"
    assert [str(m) for m in get_messages(post)] == ["Execution requires a current plan."]
    assert middleware.process_exception(request("get", "/manage/"), error) is None
    assert middleware.process_exception(request("post", "/api/v1/x/"), error) is None
    assert middleware.process_exception(post, ValueError()) is None


@pytest.mark.parametrize(
    "referrer",
    ["", "https://untrusted.example/", "//untrusted.example/", "javascript:alert(1)", "http://testserver/"],
)
def test_missing_or_unsafe_referrer_uses_management_home(referrer):
    middleware = ValidationErrorMiddleware(lambda request: None)
    post = request("post", "/manage/sources/1/execute/", secure=True)
    post.META["HTTP_REFERER"] = referrer
    response = middleware.process_exception(post, ValidationError("Execution rejected."))
    assert response.status_code == 302
    assert response.url == reverse("management:index")


def test_same_host_absolute_referrer_preserves_query():
    middleware = ValidationErrorMiddleware(lambda request: None)
    post = request("post", "/manage/sources/1/execute/")
    post.META["HTTP_REFERER"] = "http://testserver/manage/sources/1/?tab=status"
    response = middleware.process_exception(post, ValidationError("Execution rejected."))
    assert response.url == post.META["HTTP_REFERER"]


def test_explained_permission_refusal_on_post_returns_with_reason():
    middleware = ValidationErrorMiddleware(lambda request: None)
    post = request("post", "/manage/risks/1/edit/")
    post.META["HTTP_REFERER"] = "/manage/risks/1/edit/"
    response = middleware.process_exception(post, PermissionDenied("Only the risk owner may edit it."))
    assert response.status_code == 302 and response.url == "/manage/risks/1/edit/"
    assert [str(m) for m in get_messages(post)] == ["Only the risk owner may edit it."]
    # A bare refusal and a GET keep the 403 page.
    assert middleware.process_exception(request("post", "/manage/x/"), PermissionDenied()) is None
    assert middleware.process_exception(request("get", "/manage/x/"), PermissionDenied("No.")) is None


def test_htmx_request_with_expired_session_redirects_the_page_to_login():
    login = reverse("login")
    middleware = HtmxLoginRedirectMiddleware(lambda request: HttpResponseRedirect(f"{login}?next=/x/"))
    fragment = request(
        "get",
        "/manage/notifications/drawer/",
        HTTP_HX_REQUEST="true",
        HTTP_HX_CURRENT_URL="http://testserver/manage/tasks/?tab=mine",
    )
    response = middleware(fragment)
    assert response.status_code == 204
    assert response["HX-Redirect"] == f"{login}?next=%2Fmanage%2Ftasks%2F%3Ftab%3Dmine"
    # Plain navigation keeps Django's own redirect.
    assert middleware(request("get", "/manage/tasks/")).status_code == 302


@pytest.mark.parametrize("query", ["q=%00", "q=a%00b", "page=1&q=x%00"])
def test_query_string_with_nul_byte_is_a_bad_request(client, query):
    # PostgreSQL rejects NUL in text parameters, so it must never reach a view's queryset.
    assert client.get(f"/services/?{query}").status_code == 400
