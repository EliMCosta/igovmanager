"""Batched, permission-scoped executive summaries shared by HTML and REST."""

from collections import Counter, defaultdict
from copy import copy
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from uuid import UUID

from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.db.models import F, Q, Sum, Window
from django.db.models.functions import RowNumber
from django.urls import reverse
from django.utils import timezone
from django.utils.functional import cached_property
from django.utils.translation import gettext

from core.list_filters import PAGE_SIZE
from core.localization import localized_date
from core.permissions import apply_active_unit_scope
from core.unit_scope import authorization_only
from work.models import TaskStatus, TaskStructure

from .models import (
    ExecutiveReport,
    ManagementMembership,
    PlanningActionProjectLink,
    ProjectCost,
    ProjectRisk,
    ProjectStatus,
    Task,
    TaskDependency,
    leaves_done_share,
)
from .permissions import project_queryset_for_user, task_queryset_for_user
from .ppm_forms import FilterForm
from .ppm_services import graph_key, kind_of, relation_rows, visible
from .project_services import calculate_rollup, dependency_ready


def record_url(obj):
    return reverse("management:ppm-detail", args=[kind_of(obj), obj.pk])


REPORT_STALE_DAYS = 30


def report_data(report):
    if report is None:
        return None
    return {
        "stale": (timezone.now() - report.created_at).days > REPORT_STALE_DAYS,
        "id": str(report.pk),
        "comment": report.comment,
        "health": report.health,
        "health_label": report.get_health_display(),
        "next_steps": report.next_steps,
        "author": report.created_by.get_full_name() or report.created_by.username,
        "date": report.created_at.isoformat(),
        "date_label": str(localized_date(timezone.localtime(report.created_at))),
    }


def serialize_relation(relation):
    source, target = graph_key(relation.source), graph_key(relation.target)
    predecessor = relation.target
    pending = relation.kind == "DEPENDS" and predecessor.status != "COMPLETED"
    conflict = relation.kind == "DEPENDS" and predecessor.planned_end >= relation.source.planned_start
    return {
        "id": str(relation.pk),
        "source": source,
        "target": target,
        "source_title": str(relation.source),
        "target_title": str(predecessor),
        "kind": relation.kind,
        "label": relation.get_kind_display(),
        "origin": gettext("Management"),
        "origin_code": "MANAGEMENT",
        "pending": pending,
        "conflict": conflict,
        "review": relation.kind == "DEPENDS" and predecessor.status == "CANCELLED",
        "justification": relation.justification,
    }


def ratio(done, total):
    return round(done * 100 / total) if total else None


@dataclass(slots=True)
class _SummaryTask:
    """Only the task facts required by portfolio health, rollups and timelines."""

    pk: UUID
    project_id: UUID
    parent_id: UUID | None
    title: str
    status: str
    structure_type: str
    start_date: date | None
    due_date: date | None
    closed_at: datetime | None
    estimated_hours: Decimal | None
    percent_complete: int

    @property
    def is_terminal(self):
        return self.status in {"DONE", "CANCELLED"}


class ManagementData:
    def __init__(self, actor, *, project_filters=None, defer_task_facts=False):
        self.actor = actor
        self.objects = {}
        for kind in ("project", "program", "portfolio"):
            records = apply_active_unit_scope(visible(actor, kind), actor)
            if kind == "project" and project_filters is not None:
                records = records.filter(**project_filters)
            self.objects[kind] = {obj.pk: obj for obj in records}
        self.by_key = {graph_key(obj): obj for items in self.objects.values() for obj in items.values()}
        self.program_projects = defaultdict(set)
        self.portfolio_projects = defaultdict(set)
        self.portfolio_programs = defaultdict(set)
        self.memberships = []
        self.planning_projects = defaultdict(set)
        from governance.services.planning_access import can_view_cycle, scoped_planning_cycles

        cycle_ids = {
            obj.planning_plan.cycle_id for obj in self.objects["portfolio"].values() if obj.planning_plan_id
        }
        with authorization_only(actor):
            cycles = {cycle.pk: cycle for cycle in scoped_planning_cycles(actor).filter(pk__in=cycle_ids)}
        plan_portfolios = {
            obj.planning_plan_id: obj
            for obj in self.objects["portfolio"].values()
            if obj.planning_plan_id and obj.planning_plan.cycle_id in cycles
        }
        restricted_cycles = {
            pk for pk, cycle in cycles.items() if can_view_cycle(actor, cycle, restricted=True)
        }
        for link in (
            PlanningActionProjectLink.objects.filter(
                action__plan_revision__plan_id__in=plan_portfolios,
                project_id__in=self.objects["project"],
            )
            .filter(
                Q(action__plan_revision__plan__current_revision__isnull=True)
                | Q(action__plan_revision=F("action__plan_revision__plan__current_revision"))
            )
            .filter(
                ~Q(action__visibility="RESTRICTED")
                | Q(action__plan_revision__plan__cycle_id__in=restricted_cycles)
            )
            .select_related("action__plan_revision")
        ):
            portfolio = plan_portfolios[link.action.plan_revision.plan_id]
            self.planning_projects[portfolio.pk].add(link.project_id)
            self.portfolio_projects[portfolio.pk].add(link.project_id)
        for link in ManagementMembership.objects.filter(
            Q(project_id__in=self.objects["project"]) | Q(program_id__in=self.objects["program"])
        ).select_related("project", "program", "portfolio"):
            if link.portfolio_id:
                if link.portfolio_id not in self.objects["portfolio"]:
                    continue
                if link.project_id in self.objects["project"]:
                    self.portfolio_projects[link.portfolio_id].add(link.project_id)
                elif link.program_id in self.objects["program"] and not link.project_id:
                    self.portfolio_programs[link.portfolio_id].add(link.program_id)
                else:
                    continue
            elif link.program_id in self.objects["program"] and link.project_id in self.objects["project"]:
                self.program_projects[link.program_id].add(link.project_id)
            else:
                continue
            self.memberships.append(link)
        for portfolio, programs in self.portfolio_programs.items():
            for program in programs:
                self.portfolio_projects[portfolio].update(self.program_projects[program])
        self.reports = {}
        reports = (
            ExecutiveReport.objects.filter(
                Q(project_id__in=self.objects["project"])
                | Q(program_id__in=self.objects["program"])
                | Q(portfolio_id__in=self.objects["portfolio"])
            )
            .select_related("created_by")
            .annotate(
                latest_rank=Window(
                    expression=RowNumber(),
                    partition_by=[F("project_id"), F("program_id"), F("portfolio_id")],
                    order_by=[F("created_at").desc(), F("pk").desc()],
                )
            )
            .filter(latest_rank=1)
        )
        for report in reports:
            kind = "project" if report.project_id else "program" if report.program_id else "portfolio"
            self.reports.setdefault(f"{kind}:{getattr(report, kind + '_id')}", report_data(report))
        self.detail_ids = set(
            project_queryset_for_user(actor, detail=True)
            .filter(pk__in=self.objects["project"])
            .values_list("pk", flat=True)
        )
        self.tasks = defaultdict(list)
        self.visible_task_ids = set()
        self.project_metrics = {}
        self.loaded_project_ids = set()
        self.loaded_dependency_ids = set()
        self.relations = []
        self.pending = defaultdict(int)
        visible_projects = self.objects["project"]
        visible_programs = self.objects["program"]
        if visible_projects or visible_programs:
            relations_qs = (
                relation_rows()
                .filter(Q(source_project_id__in=visible_projects) | Q(source_program_id__in=visible_programs))
                .filter(Q(target_project_id__in=visible_projects) | Q(target_program_id__in=visible_programs))
            )
            for relation in relations_qs:
                row = serialize_relation(relation)
                if row["source"] not in self.by_key or row["target"] not in self.by_key:
                    continue
                self.pending[row["source"]] += int(row["pending"])
                self.relations.append(row)
        self._release_rows = {}
        self._release_project_ids = set()
        self.operational = []
        if not defer_task_facts:
            self.load_task_facts(self.objects["project"])

    def load_task_facts(self, project_ids):
        """Load health and timeline facts only for projects required by this view."""
        project_ids = set(project_ids) - self.loaded_project_ids
        if not project_ids:
            return
        actor = self.actor
        for values in (
            Task.objects.filter(project_id__in=project_ids)
            .order_by("position", "pk")
            .values_list(
                "pk",
                "project_id",
                "parent_id",
                "title",
                "status",
                "structure_type",
                "start_date",
                "due_date",
                "closed_at",
                "estimated_hours",
                "percent_complete",
            )
        ):
            task = _SummaryTask(*values)
            self.tasks[task.project_id].append(task)
        # One access check covers the loaded tasks and the far ends of their dependencies,
        # in either direction, so partial loads keep the edges that cross into other projects.
        detail = project_ids & self.detail_ids
        touching = TaskDependency.objects.filter(
            Q(successor__project_id__in=detail) | Q(predecessor__project_id__in=detail)
        )
        visible = dict(
            task_queryset_for_user(
                actor,
                Task.objects.filter(project_id__in=self.detail_ids).filter(
                    Q(project_id__in=detail)
                    | Q(pk__in=touching.values("successor_id"))
                    | Q(pk__in=touching.values("predecessor_id"))
                ),
            ).values_list("pk", "project_id")
        )
        visible_ids = {pk for pk, project_id in visible.items() if project_id in detail}
        today = timezone.localdate()
        for pk in project_ids:
            project = self.objects["project"][pk]
            tasks = self.tasks[pk]
            calculate_rollup(tasks)
            health = project.health_from_tasks(tasks, today=today)
            parents = {task.parent_id for task in tasks}
            leaves = [
                t
                for t in tasks
                if t.structure_type == TaskStructure.ACTIVITY
                and t.pk not in parents
                and t.status != "CANCELLED"
            ]
            deliveries = [
                t
                for t in tasks
                if t.structure_type == TaskStructure.PACKAGE
                and t.parent_id is None
                and t.status != "CANCELLED"
            ]
            # As on the project page (Project.forecast_finish): the latest due date of any
            # task that isn't cancelled; open work already overdue can't finish before today.
            forecast = max(
                (t.due_date for t in tasks if t.due_date and t.status != "CANCELLED"), default=None
            )
            if any(t.due_date and t.due_date < today and t.status != TaskStatus.DONE for t in leaves):
                forecast = max(forecast, today)
            self.project_metrics[pk] = {
                "deliveries_total": len(deliveries),
                "deliveries_done": sum(t.status == TaskStatus.DONE for t in deliveries),
                "tasks_total": len(leaves),
                "tasks_done": sum(t.status == TaskStatus.DONE for t in leaves),
                "tasks_progress": leaves_done_share(
                    (t.status, t.estimated_hours, t.percent_complete) for t in leaves
                ),
                "overdue": health == "OVERDUE",
                "automatic_health": health,
                # Days the latest open task finishes after the planned end (negative: ahead).
                "finish_variance_days": (forecast - project.planned_end).days if forecast else None,
                **self.costs.get(pk, {"cost_estimated": None, "cost_actual": None}),
            }
        self.visible_task_ids.update(visible_ids)

        for dep in (
            touching.filter(successor_id__in=list(visible), predecessor_id__in=list(visible))
            .exclude(pk__in=self.loaded_dependency_ids)
            .select_related("predecessor", "successor__project")
            .prefetch_related("predecessor__activities", "successor__project__calendar_exceptions")
        ):
            self.loaded_dependency_ids.add(dep.pk)
            pending = not dependency_ready(dep)
            self.pending[f"project:{dep.successor.project_id}"] += int(pending)
            self.operational.append(
                {
                    "id": str(dep.pk),
                    "source": f"project:{dep.successor.project_id}",
                    "target": f"project:{dep.predecessor.project_id}",
                    "source_title": dep.successor.title,
                    "target_title": dep.predecessor.title,
                    "kind": dep.dependency_type,
                    "label": dep.get_dependency_type_display(),
                    "origin": gettext("Operational"),
                    "origin_code": "OPERATIONAL",
                    "source_task": str(dep.successor_id),
                    "target_task": str(dep.predecessor_id),
                    "pending": pending,
                    "lag": dep.lag,
                    "justification": gettext("Range: {value0} business days").format(value0=f"{dep.lag}"),
                }
            )
        self.loaded_project_ids.update(project_ids)

    @cached_property
    def costs(self):
        """Estimated and actual cost per project, only where the actor sees the project in detail."""
        if not self.detail_ids:
            return {}
        visible_deliveries = task_queryset_for_user(
            self.actor,
            Task.objects.filter(project_id__in=self.detail_ids, structure_type=TaskStructure.PACKAGE),
        )
        rows = (
            ProjectCost.objects.filter(project_id__in=self.detail_ids)
            .filter(Q(delivery__isnull=True) | Q(delivery__in=visible_deliveries))
            .values("project_id")
            .annotate(estimated=Sum("estimated"), actual=Sum("actual"))
        )
        return {
            row["project_id"]: {"cost_estimated": row["estimated"], "cost_actual": row["actual"]}
            for row in rows
        }

    def project_ids(self, obj):
        if kind_of(obj) == "project":
            return {obj.pk}
        return (self.program_projects if kind_of(obj) == "program" else self.portfolio_projects)[obj.pk]

    def metrics(self, ids, programs=()):
        rows = [self.project_metrics[pk] for pk in ids]
        result = {
            name: sum(row[name] for row in rows)
            for name in (
                "deliveries_total",
                "deliveries_done",
                "tasks_total",
                "tasks_done",
                "tasks_progress",
                "overdue",
            )
        }
        variances = [row["finish_variance_days"] for row in rows if row["finish_variance_days"] is not None]
        estimated = [row["cost_estimated"] for row in rows if row["cost_estimated"] is not None]
        actual = [row["cost_actual"] for row in rows if row["cost_actual"] is not None]
        result.update(
            finish_variance_days=max(variances) if variances else None,
            cost_estimated=sum(estimated) if estimated else None,
            cost_actual=sum(actual) if actual else None,
        )
        result["cost_variance"] = (
            result["cost_actual"] - result["cost_estimated"]
            if result["cost_actual"] is not None and result["cost_estimated"] is not None
            else None
        )
        result.update(
            projects=len(ids),
            statuses=dict(Counter(self.objects["project"][pk].status for pk in ids)),
            pending_dependencies=sum(self.pending[f"project:{pk}"] for pk in ids)
            + sum(self.pending[f"program:{pk}"] for pk in programs),
        )
        result["status_counts"] = [
            {"label": ProjectStatus(value).label, "count": count}
            for value, count in result["statuses"].items()
        ]
        result["progress"] = ratio(result["tasks_progress"], result["tasks_total"])
        return result

    def load_releases(self, project_ids):
        missing = set(project_ids) - self._release_project_ids
        if not missing:
            return
        from .release_services import project_release_rows

        for row in project_release_rows(self.actor, missing):
            existing = self._release_rows.get(row["id"])
            if existing is None:
                self._release_rows[row["id"]] = row
            else:
                existing["project_ids"] = list(dict.fromkeys([*existing["project_ids"], *row["project_ids"]]))
        self._release_project_ids.update(missing)

    def row(self, obj, ids=None, *, include_releases=True):
        kind = kind_of(obj)
        ids = self.project_ids(obj) if ids is None else ids
        metrics = self.metrics(
            ids,
            {obj.pk} if kind == "program" else self.portfolio_programs[obj.pk] if kind == "portfolio" else (),
        )
        start = min((self.objects["project"][pk].planned_start for pk in ids), default=None)
        end = max((self.objects["project"][pk].planned_end for pk in ids), default=None)
        if include_releases:
            self.load_releases(ids)
            releases = sorted(
                (row for row in self._release_rows.values() if ids.intersection(row["project_ids"])),
                key=lambda row: row["start"],
            )
        else:
            releases = []
        return {
            "releases": releases,
            "id": str(obj.pk),
            "key": graph_key(obj),
            "kind": kind,
            "code": obj.code,
            "title": obj.title,
            "url": record_url(obj),
            "manager": obj.manager.get_full_name() or obj.manager.username,
            "unit": str(obj.unit or gettext("Organizational")),
            "status": obj.status,
            "status_label": obj.get_status_display(),
            "planned_start": obj.planned_start.isoformat(),
            "planned_end": obj.planned_end.isoformat(),
            "start": start.isoformat() if start else None,
            "end": end.isoformat() if end else None,
            "report": self.reports.get(graph_key(obj)),
            "metrics": metrics,
            "pending": self.pending[graph_key(obj)],
            "automatic_health": self.project_metrics[obj.pk]["automatic_health"]
            if kind == "project"
            else "OVERDUE"
            if metrics["overdue"]
            else "ATTENTION"
            if metrics["pending_dependencies"]
            else "ON_TRACK"
            if ids
            else None,
            "shared": sum(obj.pk in members for members in self.program_projects.values()) > 1
            if kind == "project"
            else False,
        }

    def filter_ids(self, filters):
        ids = set(self.objects["project"])
        if filters.get("portfolio"):
            ids &= set().union(*(self.portfolio_projects[item.pk] for item in filters["portfolio"]))
        if filters.get("program"):
            ids &= set().union(*(self.program_projects[item.pk] for item in filters["program"]))
        if filters.get("unassigned"):
            ids -= set().union(*self.program_projects.values(), *self.portfolio_projects.values())
        query = filters.get("q", "").casefold()
        matched_program_projects = set().union(
            *(
                members
                for program, members in self.program_projects.items()
                if query in str(self.objects["program"][program]).casefold()
            )
        )
        for pk in list(ids):
            obj = self.objects["project"][pk]
            report = self.reports.get(graph_key(obj))
            if (
                filters.get("q")
                and filters["q"].casefold()
                not in f"{obj.code} {obj.title} {obj.description if pk in self.detail_ids else ''}".casefold()
                and pk not in matched_program_projects
                or filters.get("unit")
                and obj.unit_id not in {item.pk for item in filters["unit"]}
                or filters.get("manager")
                and obj.manager_id not in {item.pk for item in filters["manager"]}
                or filters.get("status")
                and obj.status not in filters["status"]
                or filters.get("health")
                and (report or {}).get("health", "NONE") not in filters["health"]
                or filters.get("automatic_health")
                and not any(
                    self.project_metrics[pk]["automatic_health"] in {"OVERDUE", "ATTENTION"}
                    if value == "ACTION_REQUIRED"
                    else self.project_metrics[pk]["automatic_health"] == value
                    for value in filters["automatic_health"]
                )
                or filters.get("start")
                and obj.planned_end < filters["start"]
                or filters.get("end")
                and obj.planned_start > filters["end"]
            ):
                ids.remove(pk)
        return ids

    def gantt_rows(self, rows, period_start=None, period_end=None):
        output = []
        for row in rows:
            output.append(
                {
                    **row,
                    "parent": None,
                    "name": f"{row['code']} — {row['title']}",
                    "progress": row["metrics"]["progress"] or 0,
                }
            )
            project_rows = row.get("children", []) if row["kind"] == "program" else [row]
            for project in project_rows:
                project_key = f"{row['key']}/{project['key']}" if row["kind"] == "program" else row["key"]
                if row["kind"] == "program":
                    output.append(
                        {
                            **project,
                            "key": project_key,
                            "parent": row["key"],
                            "name": f"{project['code']} — {project['title']}",
                            "progress": project["metrics"]["progress"] or 0,
                        }
                    )

                project_id = UUID(project["id"])
                for release in project.get("releases", []):
                    output.append(
                        {
                            "key": f"{project_key}/release:{release['id']}",
                            "parent": project_key,
                            "kind": "release",
                            "name": f"{release['title']} · {release['destination']}",
                            "start": release["start"][:10],
                            "end": release["end"][:10],
                            "progress": 100 if release["state"] == "ACCEPTED" else 0,
                            "url": release["url"],
                        }
                    )
                if project_id not in self.detail_ids:
                    continue
                tasks = [copy(task) for task in self.tasks[project_id] if task.pk in self.visible_task_ids]
                calculate_rollup(tasks)
                by_id = {t.pk: t for t in tasks}
                children = defaultdict(list)
                for item in tasks:
                    children[item.parent_id].append(item)
                for task in tasks:
                    if task.pk not in self.visible_task_ids or task.status == "CANCELLED":
                        continue
                    if task.structure_type == TaskStructure.PACKAGE and task.parent_id is None:
                        parent = project_key
                    elif task.structure_type == TaskStructure.MILESTONE:
                        root = task
                        while root.parent_id in by_id:
                            root = by_id[root.parent_id]
                        if root.pk not in self.visible_task_ids:
                            continue
                        parent = (
                            f"{project_key}/{root.pk}"
                            if root.structure_type == TaskStructure.PACKAGE and root.parent_id is None
                            else project_key
                        )
                    else:
                        continue
                    pending = [task]
                    leaves = []
                    while pending:
                        item = pending.pop()
                        if item.status == "CANCELLED":
                            continue
                        if children[item.pk]:
                            pending.extend(children[item.pk])
                        elif item.structure_type == TaskStructure.ACTIVITY:
                            leaves.append((item.status, item.estimated_hours, item.percent_complete))
                    output.append(
                        {
                            "key": f"{project_key}/{task.pk}",
                            "parent": parent,
                            "kind": "milestone"
                            if task.structure_type == TaskStructure.MILESTONE
                            else "delivery",
                            "task_id": str(task.pk),
                            "name": task.title,
                            "start": task.start_date.isoformat() if task.start_date else None,
                            "end": task.due_date.isoformat() if task.due_date else None,
                            "progress": ratio(leaves_done_share(leaves), len(leaves))
                            if leaves
                            else 100
                            if task.status == TaskStatus.DONE
                            else 0,
                            "url": reverse("management:project-workspace", args=[project_id, "gantt"]),
                        }
                    )
        hierarchy = defaultdict(list)
        for row in output:
            hierarchy[row["parent"]].append(row)
        ordered = []

        def append_children(parent):
            for row in hierarchy[parent]:
                ordered.append(row)
                append_children(row["key"])

        append_children(None)
        output = ordered
        for row in output:
            if not row["start"] or not row["end"]:
                continue
            row["original_start"], row["original_end"] = row["start"], row["end"]
            row["outside_period"] = bool(
                period_start
                and row["end"] < period_start.isoformat()
                or period_end
                and row["start"] > period_end.isoformat()
            )
            if not row["outside_period"]:
                row["start"] = max(row["start"], period_start.isoformat()) if period_start else row["start"]
                row["end"] = min(row["end"], period_end.isoformat()) if period_end else row["end"]
        return output

    def detail_sections(self, ids):
        ids = set(ids) & self.detail_ids
        if not ids:
            return {"costs": [], "risks": []}
        visible_deliveries = task_queryset_for_user(
            self.actor,
            Task.objects.filter(project_id__in=ids, structure_type=TaskStructure.PACKAGE),
        )
        costs = [
            {
                "project": str(row.project),
                "description": row.description,
                "estimated": str(row.estimated),
                "actual": str(row.actual),
            }
            for row in ProjectCost.objects.filter(project_id__in=ids)
            .filter(Q(delivery__isnull=True) | Q(delivery__in=visible_deliveries))
            .select_related("project")
        ]
        risks = sorted(
            (
                {
                    "project": str(row.project),
                    "title": row.title,
                    "exposure": row.exposure,
                    "status": row.get_status_display(),
                    "assessment": row.assessment,
                    "response": row.response,
                }
                for row in ProjectRisk.objects.filter(project_id__in=ids)
                .exclude(status="CLOSED")
                .select_related("project")
            ),
            key=lambda row: -row["exposure"],
        )
        return {"costs": costs, "risks": risks}


def dashboard_data(actor, params, subject=None):
    form = FilterForm(params, actor=actor)
    if not form.is_valid():
        raise ValidationError(form.errors)
    data = ManagementData(actor, defer_task_facts=True)
    if form.cleaned_data.get("automatic_health"):
        data.load_task_facts(data.objects["project"])
    ids = data.filter_ids(form.cleaned_data)
    if subject:
        ids &= data.project_ids(subject)
    # Summary, rows and timeline read only the filtered projects.
    data.load_task_facts(ids)
    ordered = sorted(ids, key=lambda pk: (data.objects["project"][pk].code, str(pk)))
    page = Paginator(ordered, PAGE_SIZE).get_page(params.get("page"))
    page_ids = set(page.object_list)
    programs = list(data.objects["program"].values())
    if subject and kind_of(subject) == "project":
        programs = []
    elif subject and kind_of(subject) == "program":
        programs = [subject]
    portfolios = (
        [subject] if subject and kind_of(subject) == "portfolio" else form.cleaned_data.get("portfolio")
    )
    if portfolios:
        program_ids = set().union(*(data.portfolio_programs[item.pk] for item in portfolios))
        programs = [p for p in programs if p.pk in program_ids]
    if form.cleaned_data.get("program"):
        programs = [p for p in programs if p.pk in {item.pk for item in form.cleaned_data["program"]}]
    if form.cleaned_data.get("unassigned"):
        programs = []
    has_project_filter = any(
        form.cleaned_data.get(name)
        for name in ("q", "unit", "manager", "status", "health", "automatic_health", "start", "end")
    )
    if has_project_filter:
        programs = [p for p in programs if data.program_projects[p.pk] & ids]
    group_page = Paginator(programs, PAGE_SIZE).get_page(params.get("groups"))
    displayed_ids = set(page_ids)
    for program in group_page:
        displayed_ids |= data.program_projects[program.pk] & ids
    data.load_releases(displayed_ids)
    rows, grouped = [], set()
    for program in group_page:
        children = data.program_projects[program.pk] & page_ids
        grouped.update(children)
        row = data.row(program, data.program_projects[program.pk] & ids)
        row["children"] = [data.row(data.objects["project"][pk]) for pk in ordered if pk in children]
        rows.append(row)
    rows += [data.row(data.objects["project"][pk]) for pk in page.object_list if pk not in grouped]
    keys = {row["key"] for row in rows} | {child["key"] for row in rows for child in row.get("children", [])}
    relations = [
        {**rel, "outside": rel["source"] not in keys or rel["target"] not in keys}
        for rel in [*data.relations, *data.operational]
        if rel["source"] in keys or rel["target"] in keys
    ]
    payload = {
        "summary": data.metrics(ids, {p.pk for p in programs}),
        "rows": rows,
        "gantt": data.gantt_rows(rows, form.cleaned_data.get("start"), form.cleaned_data.get("end")),
        "relations": relations,
        "page": page.number,
        "pages": page.paginator.num_pages,
        "groups_page": group_page.number,
        "groups_pages": group_page.paginator.num_pages,
        "scope": gettext("Indicators of the authorized and filtered set; projects counted only once."),
    }
    return data, form, page, group_page, payload
