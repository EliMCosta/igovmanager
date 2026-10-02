"""Isolated release acceptance fixture; execute with manage.py shell."""

import json
import uuid
from datetime import timedelta

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client
from django.utils import timezone

from core.models import AccessRole, Capability, OrganizationUnit, RoleAssignment
from governance.catalog_versions import item_url
from governance.models import (
    Application,
    ChangeAssessment,
    ConfigurationItem,
    GuidingDocument,
    Product,
    ReferenceValue,
    Service,
)
from governance.release_api import upload_artifact
from governance.release_models import (
    DeploymentTarget,
    Release,
    ReleaseItem,
    ReleaseStage,
    StageItem,
    TechnicalDocument,
    VersionDependency,
)
from governance.services.releases import accept_delivery, approve_version, confirm_baseline, create_version
from integrations.release_models import ReleaseExecutor
from tests.support.planning_helpers import plan_source_execution
from work.release_models import ReleaseDelivery, VersionProject
from work.services import create_project

suffix = uuid.uuid4().hex[:8]
unit = OrganizationUnit.objects.create(code=f"REL-{suffix}", name="Release acceptance")
actor = get_user_model().objects.create_user(username=f"release-{suffix}", password="ReleaseDemo!2026")
role = AccessRole.objects.create(code=f"RELEASE-{suffix}", name="Release management — acceptance")
role.capabilities.set(Capability.objects.exclude(category="SETTINGS"))
RoleAssignment.objects.create(user=actor, role=role, unit=unit)
reviewer = get_user_model().objects.create_user(
    username=f"release-reviewer-{suffix}", password="ReleaseDemo!2026"
)
RoleAssignment.objects.create(user=reviewer, role=role, unit=unit)
product = Product.objects.create(
    name="Product X",
    description="Service platform",
    purpose="Serve citizens",
    expected_results="Available digital services",
    unit=unit,
    owner=actor,
)
service = Service.objects.create(
    name="Online Services",
    description="Digital citizen services",
    service_type="BUSINESS",
    unit=unit,
    owner=actor,
)
old = create_version(actor=actor, target=product, label="1.0.0")
old = approve_version(actor=reviewer, version=old)
new = create_version(actor=actor, target=product, label="2.0.0", origin=old)
new.content["description"] = "Platform with new digital services"
new.save()
new = approve_version(actor=reviewer, version=new)
manual = TechnicalDocument.objects.create(
    code=f"MAN-{suffix}", title="Online Services Manual", unit=unit, owner=actor
)
manual_version = create_version(actor=actor, target=manual, label="2.0.0")
manual_version = upload_artifact(
    actor=actor,
    version=manual_version,
    upload=SimpleUploadedFile("manual.txt", b"Online Services Manual"),
)
manual_version = approve_version(actor=reviewer, version=manual_version)
sv = create_version(actor=actor, target=service, label="2.0.0")
VersionDependency.objects.create(source=sv, accepted_version=new)
VersionDependency.objects.create(source=sv, accepted_version=manual_version, relation="DOCUMENTED_BY")
sv = approve_version(actor=reviewer, version=sv)
project = create_project(
    actor=actor,
    code=f"X2-{suffix}",
    title="Product X evolution",
    description="Deliver version 2.0 and integrate Online Services",
    manager=actor,
    unit=unit,
    planned_start=timezone.localdate(),
    planned_end=timezone.localdate() + timedelta(days=30),
    products=[product],
)
link = VersionProject.objects.create(version=new, project=project)
VersionProject.objects.create(version=sv, project=project)
task = project.tasks.get(structure_type="PACKAGE")
task.status = "DONE"
task.save()
delivery = ReleaseDelivery.objects.create(contribution=link, task=task)
accept_delivery(actor=actor, delivery=delivery, notes="Delivery verified by the project team")
executor = ReleaseExecutor.objects.create(
    unit=unit,
    name="Acceptance executor",
    endpoint="https://executor.example/deploy",
    secret="release-acceptance-secret-32-characters",
)
change_type, _ = ReferenceValue.objects.get_or_create(
    kind="CHANGE_TYPE", code="RELEASE_ACCEPTANCE", defaults={"label": "Normal change"}
)
start, end = timezone.now() - timedelta(minutes=1), timezone.now() + timedelta(hours=2)
change = ChangeAssessment.objects.create(
    title="Launch Product X 2.0",
    description="Pilot deployment and general availability",
    unit=unit,
    owner=actor,
    change_type=change_type,
    planned_start=start,
    planned_end=end,
    likelihood=1,
)
change.target_nodes.set([product.topology_node, service.topology_node])
# This fixture represents an independently approved change; approval workflow has its own regression tests.
change.status = "APPROVED"
change.save()
release = Release.objects.create(
    code=f"REL-{suffix}",
    title="Online Services 2.0",
    unit=unit,
    owner=actor,
    justification="Expand digital services",
    acceptance_criteria="Services and functional tests approved",
    communication="Notify support and users at each stage",
    deployment_plan="Validate, deploy to the pilot, and expand to the general public",
    rollback_plan="Restore the previous version after the owner decides",
)
items = [ReleaseItem.objects.create(release=release, version=v) for v in (new, sv, manual_version)]
# Like a planning manager would, authorize the change and release coordination tasks through a plan action.
for source in (change, release):
    plan_source_execution(source)
stages = []
targets = []
for position, environment, audience, title in [
    (1, "TEST", "General", "Acceptance testing"),
    (2, "PRODUCTION", "Pilot", "Controlled pilot"),
    (3, "PRODUCTION", "General", "General availability"),
]:
    target = DeploymentTarget.objects.create(unit=unit, environment=environment, audience=audience)
    confirm_baseline(actor=actor, target=target, version=old, notes="Initial inventory: X 1.0 installed")
    stage = ReleaseStage.objects.create(
        release=release,
        position=position,
        title=title,
        target=target,
        executor=executor,
        change=change if environment == "PRODUCTION" else None,
        planned_start=start,
        planned_end=end,
    )
    for item in items:
        StageItem.objects.create(stage=stage, item=item)
    stages.append(str(stage.pk))
    targets.append(str(target.pk))
application = Application.objects.create(
    name="Catalog application", description="Application description", unit=unit, owner=actor
)
configuration_item = ConfigurationItem.objects.create(
    name="Catalog configuration item", description="Configuration description", unit=unit, owner=actor
)
guiding_document = GuidingDocument.objects.create(
    code=f"GUIDE-{suffix}", kind="POLICY", unit=unit, owner=actor
)

catalog_items = [
    {"url": item_url(field, item), "field": field, "pk": str(item.pk)}
    for field, item in [
        ("product", product),
        ("service", service),
        ("application", application),
        ("configuration_item", configuration_item),
        ("technical_document", manual),
        ("guiding_document", guiding_document),
    ]
]
client = Client()
client.force_login(actor)
print(
    json.dumps(
        {
            "catalog_items": catalog_items,
            "session": client.session.session_key,
            "actor": actor.pk,
            "release": str(release.pk),
            "stages": stages,
            "targets": targets,
            "old": str(old.pk),
            "project": str(project.pk),
            "version": str(new.pk),
            "product": str(product.pk),
            "suffix": suffix,
        }
    )
)
