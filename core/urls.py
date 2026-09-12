from django.contrib.auth import views as auth_views
from django.urls import path

from .views import LoginView, health, set_language, totp_setup, totp_setup_qr

urlpatterns = [
    path("language/", set_language, name="set-language"),
    path("entrar/", LoginView.as_view(), name="login"),
    path("sair/", auth_views.LogoutView.as_view(), name="logout"),
    path("mfa/configurar/", totp_setup, name="totp-setup"),
    path("mfa/configurar/qr.svg", totp_setup_qr, name="totp-setup-qr"),
    path("saude/", health, name="health"),
]
