from django.urls import path

from .health import live, ready
from .sessions import session_status
from .views import (
    LoginView,
    LogoutView,
    csrf_token,
    health,
    password_change,
    set_display_preferences,
    set_language,
    totp_setup,
    totp_setup_qr,
)

urlpatterns = [
    path("session/", session_status, name="session-status"),
    path("csrf/", csrf_token, name="csrf-token"),
    path("language/", set_language, name="set-language"),
    path("preferences/", set_display_preferences, name="set-display-preferences"),
    path("login/", LoginView.as_view(), name="login"),
    path("logout/", LogoutView.as_view(), name="logout"),
    path("password/change/", password_change, name="password-change"),
    path("mfa/setup/", totp_setup, name="totp-setup"),
    path("mfa/setup/qr.svg", totp_setup_qr, name="totp-setup-qr"),
    path("live/", live, name="health-live"),
    path("ready/", ready, name="health-ready"),
    path("health/", health, name="health"),
]
