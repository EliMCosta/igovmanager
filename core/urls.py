from django.contrib.auth import views as auth_views
from django.urls import path

from .views import LoginView, health

urlpatterns = [
    path("entrar/", LoginView.as_view(), name="login"),
    path("sair/", auth_views.LogoutView.as_view(), name="logout"),
    path("saude/", health, name="health"),
]
