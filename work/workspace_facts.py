"""Facts owned by one workspace render, never reused for mutation authorization."""

from collections import defaultdict

from django.db.models import F, Q, prefetch_related_objects

from .models import Task, TaskDependency
from .project_services import execution_not_started, execution_start

# Siblings without an explicit order follow the schedule, so the outline and the Gantt read top-down.
HIERARCHY_ORDER = ("position", F("start_date").asc(nulls_last=True), "title", "pk")


class WorkspaceFacts:
    def __init__(self, projects, *, task_ids=None):
        self.projects = {project.pk: project for project in projects}
        prefetch_related_objects(list(self.projects.values()), "calendar_exceptions", "memberships")
        task_query = Task.objects.filter(project_id__in=self.projects)
        if task_ids is not None:
            task_query = task_query.filter(pk__in=task_ids)
        self.tasks = {
            str(task.pk): task
            for task in task_query.select_related(
                "parent", "assignee", "required_role", "required_capability", "unit"
            )
            .prefetch_related("activities", "followers", "checklist")
            .order_by(*HIERARCHY_ORDER)
        }
        for task in self.tasks.values():
            task.project = self.projects[task.project_id]
            task._workspace_execution_start = execution_start(task)
            task._workspace_execution_unstarted = execution_not_started(task)
        dependency_query = TaskDependency.objects.filter(
            Q(predecessor__project_id__in=self.projects) | Q(successor__project_id__in=self.projects)
        )
        if task_ids is not None:
            dependency_query = dependency_query.filter(
                Q(predecessor_id__in=task_ids) | Q(successor_id__in=task_ids)
            )
        self.dependencies = list(dependency_query.order_by("pk"))
        endpoint_ids = {pk for dep in self.dependencies for pk in (dep.predecessor_id, dep.successor_id)}
        endpoints = dict(self.tasks)
        endpoints.update(
            {
                str(task.pk): task
                for task in Task.objects.filter(
                    pk__in=endpoint_ids - {task.pk for task in self.tasks.values()}
                )
                .select_related("project")
                .prefetch_related("activities", "project__calendar_exceptions")
            }
        )
        self.incoming, self.outgoing = defaultdict(list), defaultdict(list)
        for dep in self.dependencies:
            dep.predecessor = endpoints[str(dep.predecessor_id)]
            dep.successor = endpoints[str(dep.successor_id)]
            self.incoming[dep.successor_id].append(dep)
            self.outgoing[dep.predecessor_id].append(dep)
        self.validated_policies = set()

    def calendar(self):
        return sorted(
            (c for p in self.projects.values() for c in p.calendar_exceptions.all()),
            key=lambda c: (c.project_id, c.date),
        )
