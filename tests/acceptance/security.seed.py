"""Disposable application-security browser fixtures."""

import json
import os

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile

from core.models import (
    AccessRole,
    Capability,
    OrganizationUnit,
    RoleAssignment,
    TotpEnrollmentAuthorization,
    UserIdentity,
)
from governance.release_api import upload_artifact
from governance.release_models import TechnicalDocument
from governance.services.releases import create_version
from integrations.models import GLPIConnection

if os.getenv("ACCEPTANCE_MODE") != "true":
    raise RuntimeError("Security fixtures require ACCEPTANCE_MODE=true and a disposable database")

role = AccessRole.objects.create(code="SECURITY_BROWSER", name="Security browser checks")
role.capabilities.set(Capability.objects.all())
unit = OrganizationUnit.objects.create(code="SEC", name="Security verification")
people = {}
for name in ("operator", "reviewer", "victim", "contingency"):
    user = get_user_model().objects.create_user(
        username=f"security.{name}",
        password="SecurityBrowser!2026",
        is_staff=name in {"operator", "contingency"},
        is_superuser=name == "contingency",
    )
    UserIdentity.objects.filter(user=user).update(preferred_language="pt-br")
    if name in {"operator", "reviewer"}:
        RoleAssignment.objects.create(user=user, role=role)
    if name == "contingency":
        TotpEnrollmentAuthorization.objects.create(user=user)
    people[name] = user
connection = GLPIConnection.objects.create(
    name="Security GLPI",
    base_url="https://glpi.example",
    version="10",
    app_token="browser-app-token",
    user_token="browser-user-token",
    webhook_secret="browser-webhook-secret",
)
document = TechnicalDocument.objects.create(
    code="SEC-MANUAL", title="Security manual", unit=unit, owner=people["operator"]
)
version = create_version(actor=people["operator"], target=document, label="1.0.0")
upload_artifact(
    actor=people["operator"],
    version=version,
    upload=SimpleUploadedFile("manual.txt", b"Verified browser artifact"),
)
print(json.dumps({"connection": str(connection.pk), "version": str(version.pk)}))
