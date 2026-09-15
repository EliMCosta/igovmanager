from copy import deepcopy

from tests.support.project_workspace import project_setup as project_setup
from tests.support.project_workspace import task_for as task_for
from work.services import update_project


def policy(actor, project, **values):
    project.refresh_from_db()
    workflow = deepcopy(project.task_workflow)
    workflow.update(values)
    return update_project(
        actor=actor,
        project=project,
        task_workflow=workflow,
        task_workflow_version=project.task_workflow_version,
    )
