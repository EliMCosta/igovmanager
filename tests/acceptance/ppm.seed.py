"""Create a management actor/session in an isolated acceptance database."""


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
    from core.models import AccessRole, Capability, CapabilityCode, RoleAssignment
    from work.models import Task
    from work.services import create_project

    if not settings.DATABASES["default"]["NAME"].startswith(("govtic_projects_ppm_", "test_govtic_")):
        raise RuntimeError("Use an isolated PPM acceptance database.")
    suffix = uuid4().hex[:8]
    actor = get_user_model().objects.create_user(username=f"ppm.browser.{suffix}")
    role = AccessRole.objects.create(code=f"PPM_BROWSER_{suffix}", name="PPM acceptance manager")
    role.capabilities.add(
        *Capability.objects.filter(
            code__in={
                code
                for cap in (
                    CapabilityCode.PROJECTS_MANAGE,
                    CapabilityCode.TASKS_MANAGE,
                    CapabilityCode.PROGRAMS_MANAGE,
                    CapabilityCode.MANAGEMENT_PORTFOLIOS_MANAGE,
                )
                for code in granular_codes_for_capability(cap)
            }
        )
    )
    RoleAssignment.objects.create(user=actor, role=role)
    today = timezone.localdate()
    projects = [
        create_project(
            actor=actor,
            code=f"PPM-{suffix}-{n}",
            title=title,
            description="Acceptance",
            manager=actor,
            planned_start=today,
            planned_end=today + timedelta(days=90),
        )
        for n, title in enumerate(("Service modernization", "Service integration"), 1)
    ]
    for project in projects:
        delivery = project.tasks.get()
        Task.objects.create(
            project=project,
            parent=delivery,
            assignee=actor,
            created_by=actor,
            title="Prepare integration",
            structure_type="ACTIVITY",
            start_date=today,
            due_date=today + timedelta(days=15),
        )
        Task.objects.create(
            project=project,
            parent=delivery,
            assignee=actor,
            created_by=actor,
            title="Acceptance testing",
            structure_type="MILESTONE",
            start_date=today + timedelta(days=15),
            due_date=today + timedelta(days=15),
        )
        Task.objects.create(
            project=project,
            assignee=actor,
            created_by=actor,
            title="Unscheduled delivery",
            structure_type="PACKAGE",
        )
    client = Client()
    client.force_login(actor)
    Path(os.environ["PPM_FIXTURE"]).write_text(
        json.dumps(
            {
                "session": client.cookies["sessionid"].value,
                "actor": actor.pk,
                "projects": [str(p.pk) for p in projects],
                "codes": [p.code for p in projects],
                "start": today.isoformat(),
                "end": (today + timedelta(days=90)).isoformat(),
                "suffix": suffix,
            }
        )
    )
    print("PPM fixture created in an isolated database.")


if __name__ == "__main__":
    main()
