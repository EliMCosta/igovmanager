"""Create isolated fixtures for approach and assignment browser acceptance."""


def main():
    import json
    import os
    from datetime import timedelta
    from pathlib import Path
    from uuid import uuid4

    import django

    django.setup()
    from django.conf import settings
    from django.contrib.auth import get_user_model
    from django.test import Client
    from django.utils import timezone

    from core.access_control import granular_codes_for_capability
    from core.models import AccessRole, Capability, CapabilityCode, RoleAssignment, UserIdentity
    from tests.support import planning_helpers
    from work.services import create_project, create_task, transition_project

    if not str(settings.DATABASES["default"]["NAME"]).startswith(("govtic_projects_", "test_govtic_")):
        raise RuntimeError("Approach acceptance requires a disposable database")
    suffix = uuid4().hex[:8]
    planning_helpers._counter = int(suffix, 16)
    actor = get_user_model().objects.create_user(username=f"approaches.{suffix}")
    UserIdentity.objects.update_or_create(user=actor, defaults={"preferred_language": "en"})
    role = AccessRole.objects.create(code=f"APPROACH_{suffix}", name="Approach acceptance")
    role.capabilities.add(
        *Capability.objects.filter(
            code__in={
                *granular_codes_for_capability(CapabilityCode.PROJECTS_MANAGE),
                *granular_codes_for_capability(CapabilityCode.TASKS_MANAGE),
                *granular_codes_for_capability(CapabilityCode.PRODUCTS_MANAGE),
                *granular_codes_for_capability(CapabilityCode.SERVICES_MANAGE),
            }
        )
    )
    RoleAssignment.objects.create(user=actor, role=role)
    fixture = {}
    today = timezone.localdate()
    for browser in ("chromium", "firefox", "webkit"):
        fixture[browser] = {}
        for approach in ("SCRUM", "TRADITIONAL"):
            project = create_project(
                actor=actor,
                code=f"{browser}-{approach}-{suffix}",
                title=f"{approach} project",
                description="Approach acceptance",
                manager=actor,
                approach=approach,
                manager_role="TECHNICAL_LEAD" if approach == "SCRUM" else "PROJECT_MANAGER",
                planned_start=today - timedelta(days=30),
                planned_end=today + timedelta(days=365),
            )
            planning_helpers.plan_execution(project=project)
            project = transition_project(actor=actor, project=project, target_status="ACTIVE")
            create_task(actor=actor, project=project, title="Existing work", assignee=actor)
            fixture[browser][approach] = str(project.pk)
    client = Client()
    client.force_login(actor)
    fixture["session"] = client.cookies["sessionid"].value
    Path(os.environ["APPROACH_FIXTURE"]).write_text(json.dumps(fixture))
    print("Approach fixtures created")


if __name__ == "__main__":
    main()
