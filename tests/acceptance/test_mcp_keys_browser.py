import json
import subprocess
from pathlib import Path

import pytest
from django.urls import reverse
from django.utils import timezone

from core.models import AccessToken, UserIdentity
from tests.support.access_tokens import mcp_key


@pytest.mark.browser
@pytest.mark.django_db(transaction=True, serialized_rollback=True)
def test_mcp_key_tabs_browser(client, user_factory, live_server):
    user = user_factory()
    UserIdentity.objects.filter(user=user).update(preferred_language="pt-br")
    archived = [mcp_key(user)[0] for _ in range(32)]
    AccessToken.objects.filter(pk__in=[key.pk for key in archived]).update(expires_at=timezone.now())
    archived[-1].revoke(user)
    mcp_key(user)
    client.force_login(user)
    artifacts = Path("/tmp/govtic-mcp-keys-browser")
    artifacts.mkdir(exist_ok=True)
    result = subprocess.run(
        ["node", "tests/acceptance/mcp-keys.browser.cjs"],
        input=json.dumps(
            {
                "base": live_server.url,
                "session": client.session.session_key,
                "url": reverse("management:my-mcp-keys"),
                "artifacts": str(artifacts),
            }
        ),
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, result.stdout + result.stderr
