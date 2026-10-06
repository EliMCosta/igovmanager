from django.db import migrations
from django.db.models import Q

ROLE = "AUDITOR"
# The reader's catalog read grants (core.access_control.VIEWER_READ_CAPABILITIES) at this release.
CAPABILITIES = [
    "compliance.catalog.read",
    "compliance.external-audits.read",
    "compliance.findings.read",
    "compliance.programs.read",
    "compliance.read",
    "contracts.inspection.read",
    "contracts.records.read",
    "contracts.suppliers.read",
    "governance.budget.read",
    "governance.changes.read",
    "governance.continuity.read",
    "governance.guiding_documents.read",
    "governance.indicators.read",
    "governance.planning.read",
    "governance.release_execution.read",
    "governance.release_reversals.read",
    "governance.releases.read",
    "governance.strategy.read",
    "governance.supplier-evaluations.read",
    "management.acquisition-catalogs.read",
    "management.acquisition-conditions.read",
    "management.acquisition-consumption.read",
    "management.acquisition-operations.read",
    "management.acquisition-reversals.read",
    "management.tasks.read",
    "portfolio.applications.read",
    "portfolio.configuration_items.read",
    "portfolio.management_portfolios.read",
    "portfolio.processes.read",
    "portfolio.products.read",
    "portfolio.programs.read",
    "portfolio.projects.read",
    "portfolio.services.read",
    "portfolio.technical_documents.read",
    "portfolio.topology.read",
    "portfolio.versions.read",
    "publication.content.read",
    "publication.pages.read",
]


def grant(apps, schema_editor):
    """Auditors read the records they audit, so the reader role no longer conflicts with theirs."""
    AccessRole = apps.get_model("core", "AccessRole")
    Capability = apps.get_model("core", "Capability")
    SegregationRule = apps.get_model("core", "SegregationRule")
    role = AccessRole.objects.filter(code=ROLE, protected=True).first()
    if role:
        role.capabilities.add(*Capability.objects.filter(code__in=CAPABILITIES).values_list("pk", flat=True))
    pair = Q(role_a_id=ROLE, role_b_id="VIEWER") | Q(role_a_id="VIEWER", role_b_id=ROLE)
    SegregationRule.objects.filter(pair).delete()


def revoke(apps, schema_editor):
    AccessRole = apps.get_model("core", "AccessRole")
    role = AccessRole.objects.filter(code=ROLE, protected=True).first()
    if role:
        role.capabilities.remove(*CAPABILITIES)


class Migration(migrations.Migration):
    dependencies = [("core", "0014_contract_manager_acquisition_catalog_read")]

    operations = [migrations.RunPython(grant, revoke)]
