import pytest

from tests.support.project_workspace import project_setup as project_setup
from tests.support.project_workspace import task_for as task_for
from work.scrum_services import save_scrum, scrum_action
from work.services import update_project


@pytest.fixture
def scrum_setup(project_setup):  # noqa: F811
    actor, project = project_setup
    project = update_project(
        actor=actor, project=project, approach="SCRUM", manager_role="SCRUM_MASTER", scrum_enabled=True
    )
    return actor, project


def item_for(actor, project, title="Demanda"):
    return save_scrum(actor=actor, project=project, kind="backlog", values={"title": title})


def sprint_for(actor, project, title="Sprint 1", **values):
    # Consecutive two-week windows: sprints of one project may not overlap.
    from datetime import date, timedelta

    last_end = (
        project.sprints.exclude(state="CANCELLED")
        .order_by("-end_date")
        .values_list("end_date", flat=True)
        .first()
    )
    start = values.pop("start_date", None) or (
        last_end + timedelta(days=1) if last_end else max(project.planned_start, date.today())
    )
    end = values.pop("end_date", None) or min(start + timedelta(days=13), project.planned_end)
    return save_scrum(
        actor=actor,
        project=project,
        kind="sprints",
        values={"title": title, "goal": "Entregar valor", "start_date": start, "end_date": end, **values},
    )


def act(actor, project, operation, **values):
    return scrum_action(actor=actor, project=project, operation=operation, **values)
