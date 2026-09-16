import json
import subprocess
from pathlib import Path

import pytest
from django.urls import reverse

from core.models import UserIdentity
from governance.models import Product
from governance.release_models import ItemVersion
from governance.services.releases import create_version
from tests.support.releases import release_actor as _release_actor

release_actor = _release_actor


@pytest.mark.browser
@pytest.mark.django_db(transaction=True)
def test_semver_browser(release_actor, unit, client, live_server):
    UserIdentity.objects.filter(user=release_actor).update(preferred_language="pt-br")
    product = Product.objects.create(
        name="SemVer browser",
        description="Description",
        purpose="Purpose",
        expected_results="Results",
        unit=unit,
        owner=release_actor,
    )
    create_version(actor=release_actor, target=product, label="1.0.0")
    client.force_login(release_actor)
    artifacts = Path("artifacts/tests/acceptance/semver")
    artifacts.mkdir(parents=True, exist_ok=True)
    data = {
        "base": live_server.url,
        "session": client.session.session_key,
        "path": reverse("management:release-version-create") + f"?target=product:{product.pk}",
        "artifacts": str(artifacts.resolve()),
    }
    result = subprocess.run(
        ["node", "tests/acceptance/semver.browser.cjs"],
        input=json.dumps(data),
        text=True,
        capture_output=True,
        timeout=150,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert ItemVersion.objects.filter(product=product, label="1.1.0-beta.1").count() == 1
    assert ItemVersion.objects.filter(product=product, label="1.1.0").count() == 1
    assert ItemVersion.objects.filter(product=product, label="2.0.0").count() == 1
