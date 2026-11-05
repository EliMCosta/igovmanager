import json
import subprocess
from pathlib import Path

import pytest
from django.urls import reverse
from django.utils.translation import gettext, override

from compliance.models import (
    SCFCatalogRelease,
    SCFControl,
    SCFDomain,
    SCFRiskCatalogEntry,
    SCFThreatCatalogEntry,
)
from compliance.services.scf_references import entry_controls
from core.models import Role, RoleAssignment, UserIdentity
from tests.support.risk_governance import create_risk


@pytest.mark.browser
@pytest.mark.locale()
@pytest.mark.parametrize("language", ["en", "en-gb", "pt-br", "es"])
@pytest.mark.django_db(transaction=True, serialized_rollback=True)
def test_catalog_search_ratings_and_persisted_risk_references(
    language, client, user_factory, unit, live_server
):
    owner = user_factory(role=Role.GOVERNANCE_MANAGER, unit=unit)
    RoleAssignment.objects.create(user=owner, role=Role.COMPLIANCE_MANAGER, unit=unit)
    UserIdentity.objects.filter(user=owner).update(preferred_language=language)
    risk = create_risk(unit, owner)
    reference = SCFRiskCatalogEntry.objects.get(code="R-AC-1")
    threat = SCFThreatCatalogEntry.objects.get(code="NT-1")
    source_control = entry_controls(reference)[0]
    release = SCFCatalogRelease.objects.create(
        version="2026.3",
        source_hash="b" * 64,
        source_name="browser-fixture.csv",
        imported_by=owner,
        summary={},
    )
    domain = SCFDomain.objects.create(release=release, code="GOV", name="Governance")
    control = SCFControl.objects.create(
        release=release,
        domain=domain,
        code=source_control["code"],
        title=source_control["title"],
        description="Test imported control",
        weight=5,
        content_hash="c" * 64,
    )
    client.force_login(owner)
    artifacts = Path("artifacts/tests/scf-reference-catalogs/browser") / language
    artifacts.mkdir(parents=True, exist_ok=True)
    with override(language):
        payload = {
            "base": live_server.url,
            "session": client.session.session_key,
            "language": language,
            "artifacts": str(artifacts.resolve()),
            "catalog": reverse("management:scf-reference-list"),
            "detail": reverse("management:scf-reference-detail", args=["risks", reference.pk]),
            "threat": reverse("management:scf-reference-detail", args=["threats", threat.pk]),
            "control": reverse("compliance:control-detail", args=[control.pk]),
            "edit": reverse("management:risk-edit", args=[risk.pk]),
            "risk": reverse("management:risk-detail", args=[risk.pk]),
            "riskId": str(reference.pk),
            "threatId": str(threat.pk),
            "heading": gettext("SCF catalogs"),
            "apply": gettext("Apply filters"),
            "save": gettext("Save"),
            "references": gettext("SCF references"),
        }
    before = risk.assessments.count()
    result = subprocess.run(
        ["node", "tests/acceptance/scf-reference-catalogs.browser.cjs"],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        timeout=240,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert risk.scf_risks.filter(pk=reference.pk).exists()
    assert risk.scf_threats.filter(pk=threat.pk).exists()
    assert risk.assessments.count() == before
