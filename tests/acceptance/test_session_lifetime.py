import json
import subprocess

import pytest
from django.urls import reverse

from core.models import Role


@pytest.mark.browser
@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    "browser_engine",
    [pytest.param("chromium", marks=pytest.mark.locale("pt-br")), "firefox"],
)
def test_session_warning_expiry_and_editing_recovery(
    client, user_factory, unit, live_server, settings, tmp_path, browser_engine
):
    # Keep a recovered session active through the second-tab login and manual checks.
    settings.SESSION_IDLE_TIMEOUT = 30
    settings.SESSION_WARNING_SECONDS = 8
    settings.SESSION_ABSOLUTE_TIMEOUT = 120
    settings.SESSION_COOKIE_SECURE = False
    settings.CSRF_COOKIE_SECURE = False
    settings.SECURE_SSL_REDIRECT = False
    user = user_factory(role=Role.SERVICE_ARCHITECT, unit=unit)
    other = user_factory(role=Role.SERVICE_ARCHITECT, unit=unit)
    client.force_login(user)
    result = subprocess.run(
        ["node", "tests/acceptance/session-lifetime.browser.cjs"],
        input=json.dumps(
            {
                "base": live_server.url,
                "session": client.session.session_key,
                "url": reverse("management:service-create"),
                "username": user.username,
                "other": other.username,
                "artifacts": str(tmp_path),
                "browser": browser_engine,
                "check_label": (
                    "Já entrei, verificar sessão"
                    if browser_engine == "chromium"
                    else "I signed in, check session"
                ),
                "login_label": "Entrar novamente" if browser_engine == "chromium" else "Sign in again",
            }
        ),
        capture_output=True,
        text=True,
        timeout=180,
    )
    assert result.returncode == 0, result.stdout + result.stderr
