"""Extend the isolated project acceptance fixture with versioned catalog records."""

import json
import os
import runpy
from pathlib import Path

runpy.run_path(str(Path(__file__).with_name("project-workspace.seed.py")), run_name="__main__")

from core.access_control import granular_codes_for_capability  # noqa: E402
from core.models import Capability  # noqa: E402
from governance.release_models import Release, ReleaseItem  # noqa: E402
from governance.services.releases import create_version  # noqa: E402
from work.models import Project  # noqa: E402

path = Path(os.environ["PROJECT_WORKSPACE_FIXTURE"])
fixture = json.loads(path.read_text())
project = Project.objects.get(pk=fixture["project"])
actor = project.manager
role = actor.role_assignments.first().role
role.capabilities.add(
    *Capability.objects.filter(
        code__in={
            *granular_codes_for_capability("portfolio.versions.manage"),
            *granular_codes_for_capability("governance.releases.manage"),
        }
    )
)
product = project.products.get(pk=fixture["product"])
version = create_version(actor=actor, target=product, label="2.0.0")
other_version = create_version(actor=actor, target=product, label="3.0.0")
releases = []
for index, selected_version in enumerate((version, version, other_version), 1):
    release = Release.objects.create(
        code=f"CAT-{project.code}-{index}",
        title=f"Release {index}",
        unit=product.unit,
        owner=actor,
        justification="Acceptance",
        acceptance_criteria="Verified",
        communication="Notify",
        deployment_plan="Deploy",
        rollback_plan="Restore",
    )
    ReleaseItem.objects.create(release=release, version=selected_version)
    releases.append(str(release.pk))
fixture.update(version=str(version.pk), other_version=str(other_version.pk), releases=releases)
path.write_text(json.dumps(fixture))
