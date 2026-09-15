"""A deterministic executor for the isolated browser acceptance scenario."""

import hashlib
import json
import sys
import time
from unittest.mock import patch

import django
import httpx

django.setup()

from django.test import Client  # noqa: E402
from django.urls import reverse  # noqa: E402

from governance.release_models import ReleaseStage  # noqa: E402
from governance.services.releases import start_execution  # noqa: E402
from integrations.release_transport import dispatch_release, signature  # noqa: E402

stage = ReleaseStage.objects.select_related("release__owner", "executor").get(pk=sys.argv[1])
operation = start_execution(actor=stage.release.owner, stage=stage)
with (
    patch("integrations.release_transport.validate_endpoint", return_value="203.0.113.8"),
    patch("httpx.HTTPTransport.handle_request", autospec=True, return_value=httpx.Response(202)) as post,
):
    dispatch_release({"execution_id": str(operation.pk)})
    sent = post.call_args.args[1]
    body, headers = sent.content, sent.headers
    assert headers["Idempotency-Key"] == str(operation.pk)
    assert headers["X-GovTIC-Signature"] == signature(
        stage.executor.secret, body, headers["X-GovTIC-Timestamp"]
    )
operation.refresh_from_db()
assert operation.state == "RUNNING"
result = {
    "schema_version": 1,
    "operation_id": str(operation.pk),
    "event_id": "acceptance-result",
    "sequence": 1,
    "status": "SUCCEEDED",
    "items": [
        {
            "item_key": item["item_key"],
            "version_id": item["version_id"],
            "status": "SUCCEEDED",
            "evidence": "Simulated executor: deployment and checks completed",
        }
        for item in operation.payload["items"]
    ],
}
body = json.dumps(result).encode()
stamp = str(int(time.time()))
response = Client(HTTP_HOST="localhost").post(
    reverse("release-callback", args=[operation.pk]),
    body,
    content_type="application/json",
    HTTP_X_GOVTIC_TIMESTAMP=stamp,
    HTTP_X_GOVTIC_SIGNATURE=signature(stage.executor.secret, body, stamp),
)
assert response.status_code == 202, response.content
print(hashlib.sha256(body).hexdigest())
