from __future__ import annotations

from django.contrib.auth import views as auth_views
from django.db import connection
from django.http import JsonResponse
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET

from .forms import TotpAuthenticationForm


class LoginView(auth_views.LoginView):
    authentication_form = TotpAuthenticationForm
    template_name = "registration/login.html"


@require_GET
@never_cache
def health(request):
    with connection.cursor() as cursor:
        cursor.execute("SELECT 1")
        cursor.fetchone()
    return JsonResponse({"status": "ok", "database": "ok"})
