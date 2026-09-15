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
    return save_scrum(
        actor=actor,
        project=project,
        kind="sprints",
        values={
            "title": title,
            "goal": "Entregar valor",
            "start_date": project.planned_start,
            "end_date": project.planned_end,
            **values,
        },
    )


def act(actor, project, operation, **values):
    return scrum_action(actor=actor, project=project, operation=operation, **values)
