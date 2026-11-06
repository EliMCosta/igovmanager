import json
import subprocess
from decimal import Decimal
from pathlib import Path

import pytest
from django.urls import reverse

from core.models import UserIdentity
from tests.support.contract_integrity import contract_case as _contract_case
from tests.support.contract_integrity import measured_contract as _measured_contract
from tests.support.contract_integrity import month_period

contract_case = _contract_case
measured_contract = _measured_contract


@pytest.mark.browser
@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("language", ["en", "pt-br", "es"])
def test_contract_review_month_browser(measured_contract, client, live_server, language):
    actor, contract, current, previous = measured_contract
    UserIdentity.objects.filter(user=actor).update(preferred_language=language)
    client.force_login(actor)
    artifacts = Path("artifacts/tests/acceptance/contract-integrity")
    artifacts.mkdir(parents=True, exist_ok=True)
    data = {
        "base": live_server.url,
        "session": client.session.session_key,
        "path": reverse("management:contract-review-create", args=[contract.pk]),
        **{
            key: {
                "id": str(item.pk),
                **{name: day.isoformat() for name, day in month_period(item.period_end).items()},
            }
            for key, item in (("current", current), ("previous", previous))
        },
        "artifacts": str(artifacts.resolve()),
        "language": language,
    }
    result = subprocess.run(
        ["node", "tests/acceptance/contract-integrity.browser.cjs"],
        input=json.dumps(data),
        text=True,
        capture_output=True,
        timeout=150,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    review = contract.performance_reviews.get()
    assert (review.period_start, review.period_end) == tuple(month_period(previous.period_end).values())
    assert review.gross_amount == Decimal("1000.00")
    assert list(review.measurements.all()) == [previous]
