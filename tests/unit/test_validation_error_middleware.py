import pytest
from django.contrib.messages import get_messages
from django.contrib.messages.storage.fallback import FallbackStorage
from django.core.exceptions import ValidationError
from django.test import RequestFactory
from django.urls import reverse

from core.middleware import ValidationErrorMiddleware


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
