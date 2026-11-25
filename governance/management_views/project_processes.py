"""A project's Processes tab: the instances of processes started in it, starting one, changing who performs
its steps and cancelling it (the project manager or the process operators)."""

from collections import Counter, defaultdict
from uuid import UUID, uuid4

from django import forms
from django.contrib import messages
from django.contrib.auth import get_user_model
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.db.models import Case, IntegerField, Value, When
from django.http import HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext, gettext_lazy
from django.views.decorators.http import require_http_methods, require_POST

from core.forms import person_label
from core.models import AccessRole, Capability
from core.unit_scope import scope_url
from governance.bpms_models import OPEN_STATES, ProcessIncident, ProcessInstance, ProcessToken, listed
from governance.forms import FieldlessErrorsMixin
from governance.services import bpms_engine as engine
from work.forms import add_custom_value_fields, pop_custom_values
from work.models import Task, TaskStatus, TaskStructure, TaskTemplate
from work.permissions import is_project_manager
from work.project_views import project_for_request


def _tab(project):
    return redirect("management:project-processes", pk=project.pk)


def pool_label(value):
    """A pool performer (``role:<id>``, ``capability:<code>``) in words."""
    kind, _sep, reference = (value or "").partition(":")
    if kind == "role":
        row = AccessRole.objects.filter(id=reference).first()
        return gettext("Pool · %(name)s") % {"name": row.display_name if row else reference}
    if kind == "capability":
        row = Capability.objects.filter(code=reference).first()
        return gettext("Pool · %(name)s") % {"name": row.display_name if row else reference}
    return value


def team_choices(project):
    """(``user:<pk>``, name) of the active project manager and members: who may hold a responsibility."""
    people = {project.manager_id: project.manager} if project.manager_id and project.manager.is_active else {}
    for member in project.memberships.select_related("user"):
        if member.user.is_active:
            people.setdefault(member.user_id, member.user)
    return sorted(((f"user:{pk}", person_label(user)) for pk, user in people.items()), key=lambda c: c[1])


def holder_choices(item, team):
    """The choices of who holds the declared responsibility ``item``: its default pool first, then the team."""
    default = item.get("default")
    return [(default, pool_label(default))] + team if default else [("", "—")] + team


def _valid_uuids(values):
    valid = []
    for value in values:
        try:
            valid.append(UUID(str(value)))
        except (TypeError, ValueError):
            continue
    return valid


def _responsibility_choices(base_choices, current):
    if not current or any(value == current for value, _label in base_choices):
        return base_choices
    label = current
    if current.startswith("user:"):
        ref = current.removeprefix("user:")
        if ref.isascii() and ref.isdigit():
            person = get_user_model().objects.filter(pk=int(ref)).first()
            if person is not None:
                label = person_label(person)
    elif current.startswith(("role:", "capability:")):
        label = pool_label(current)
    return [*base_choices, (current, label)]


@login_required
@require_http_methods(["GET", "HEAD"])
def project_process_list(request: HttpRequest, pk) -> HttpResponse:
    project = project_for_request(request, pk)
    instances = list(
        listed(project.process_instances.all()).order_by(
            Case(When(state__in=OPEN_STATES, then=Value(0)), default=Value(1), output_field=IntegerField()),
            "-started_at",
            "pk",
        )
    )
    running = [instance for instance in instances if instance.state in OPEN_STATES]  # suspended: paused
    # Open steps per instance: the project's open process tasks, by their token's instance.
    open_tokens = Task.objects.filter(project=project, source_type=engine.SOURCE).exclude(
        status__in=[TaskStatus.DONE, TaskStatus.CANCELLED]
    )
    steps = list(open_tokens.values_list("source_object_id", "due_date"))
    token_runs = {
        str(pk): instance_id
        for pk, instance_id in ProcessToken.objects.filter(
            pk__in=_valid_uuids(pk for pk, _due in steps)
        ).values_list("pk", "instance_id")
    }
    today = timezone.localdate()
    open_tasks = Counter(token_runs[pk] for pk, _due in steps if pk in token_runs)
    late_steps = Counter(token_runs[pk] for pk, due in steps if pk in token_runs and due and due < today)
    incidents = defaultdict(list)
    for instance_id, kind in ProcessIncident.objects.filter(
        instance__in=running, state=ProcessIncident.State.OPEN
    ).values_list("instance_id", "kind"):
        incidents[instance_id].append(ProcessIncident.Kind(kind).label)
    in_force = {}
    team = team_choices(project) if running else []
    # Who changes who performs and cancels a run: the project manager or its process's operators (the engine
    # checks it again).
    manages = is_project_manager(request.user, project)
    operates, choices = {}, {}
    for instance in instances:
        process = instance.process
        if process.pk not in in_force:
            in_force[process.pk] = engine.live_deployment(process)
        live = in_force[process.pk]
        instance.in_force = (
            live.revision.semver if live and live.pk != instance.deployment_id else ""
        )  # a newer version was adopted since it started
        instance.open_tasks = open_tasks.get(instance.pk, 0)
        instance.incident_kinds = sorted(set(incidents.get(instance.pk, [])))
        if instance.state in OPEN_STATES and not manages and process.pk not in operates:
            operates[process.pk] = engine.can_start_manually(request.user, process)
        instance.can_act = instance.state in OPEN_STATES and (manages or operates[process.pk])
        if instance.can_act:
            declared = engine.declared_responsibilities(instance.deployment.graph)
            if instance.deployment_id not in choices:  # once per version: a pool's name is a query
                choices[instance.deployment_id] = {
                    key: holder_choices(item, team) for key, item in declared.items()
                }
            instance.responsibility_fields = [
                {
                    "key": key,
                    "name": item["name"],
                    "choices": _responsibility_choices(
                        choices[instance.deployment_id][key],
                        instance.responsibilities.get(key) or item.get("default") or "",
                    ),
                    "current": instance.responsibilities.get(key) or item.get("default") or "",
                }
                for key, item in declared.items()
            ]
    startable = engine.project_processes(request.user, project).exists()
    states = Counter(instance.state for instance in instances)
    summary = {
        "running": states[ProcessInstance.State.RUNNING],
        "paused": states[ProcessInstance.State.SUSPENDED],
        "completed": states[ProcessInstance.State.COMPLETED],
        # A paused run's steps wait: they are not late while it is suspended.
        "late_steps": sum(
            late_steps[instance.pk] for instance in running if instance.state == ProcessInstance.State.RUNNING
        ),
        "incidents": sum(instance.open_incidents for instance in running),
        "projected_end": max((row.projected_end for row in running if row.projected_end), default=None),
    }
    return render(
        request,
        "management/project_processes.html",
        {
            "project": project,
            "tab": "processes",
            "instances": instances,
            "summary": summary,
            "can_start": startable,
        },
    )


class ProjectStartForm(FieldlessErrorsMixin, forms.Form):
    """A start in a project: its reference, its delivery, who holds each responsibility the version declares
    (``resp_<key>``) and the fields of its start's form (``cf_<key>``)."""

    business_key = forms.CharField(
        label=gettext_lazy("Reference"),
        max_length=120,
        widget=forms.TextInput(attrs={"class": "ui-input"}),
        help_text=gettext_lazy(
            "Tells this run apart from the others, such as “Product X · review 2”. Don't use personal data."
        ),
    )
    parent = forms.ModelChoiceField(
        label=gettext_lazy("Delivery"),
        queryset=Task.objects.none(),
        widget=forms.Select(attrs={"class": "ui-select"}),
        help_text=gettext_lazy("The process's tasks are placed under it."),
    )
    start_key = forms.CharField(max_length=64, widget=forms.HiddenInput, required=False)
    deployment = forms.UUIDField(required=False, widget=forms.HiddenInput)

    def __init__(self, *args, project, deployment, template=None, **kwargs):
        super().__init__(*args, **kwargs)
        deliveries = project.tasks.filter(structure_type=TaskStructure.PACKAGE).exclude(
            status=TaskStatus.CANCELLED
        )
        parent = self.fields["parent"]
        parent.queryset = deliveries.order_by("position", "title")
        parent.required = not project.is_agile
        open_deliveries = list(deliveries.exclude(status=TaskStatus.DONE)[:2])
        if len(open_deliveries) == 1:
            parent.initial = open_deliveries[0].pk
        team = team_choices(project)
        self.responsibilities = []
        for key, item in engine.declared_responsibilities(deployment.graph).items():
            name = f"resp_{key}"
            self.fields[name] = forms.ChoiceField(
                label=item["name"],
                choices=holder_choices(item, team),
                required=not item.get("default"),
                widget=forms.Select(attrs={"class": "ui-select"}),
                help_text=gettext_lazy("Who performs the steps of this responsibility."),
            )
            self.responsibilities.append((key, name))
        fields = template.task_fields.filter(active=True) if template else ()
        self.form_fields = add_custom_value_fields(self, fields, None)

    def clean(self):
        cleaned = super().clean()
        cleaned["responsibilities"] = {
            key: cleaned.pop(name) for key, name in self.responsibilities if cleaned.get(name)
        }
        cleaned["variables"] = pop_custom_values(cleaned, self.form_fields) if self.form_fields else None
        return cleaned


@login_required
@require_http_methods(["GET", "POST"])
def project_process_start(request: HttpRequest, pk) -> HttpResponse:
    """The project manager starts a process available for projects (``?process=``, the only one by default)."""
    project = project_for_request(request, pk)
    if not is_project_manager(request.user, project):
        raise PermissionDenied(gettext("Only the project manager can start processes in this project."))
    processes = list(engine.project_processes(request.user, project).order_by("code"))
    chosen = request.GET.get("process") or (str(processes[0].pk) if len(processes) == 1 else "")
    process = next((row for row in processes if str(row.pk) == chosen), None)
    # Each render below names it: the cancel destination stays deterministic.
    cancel_url = reverse("management:project-processes", args=[project.pk])
    page = {
        "project": project,
        "title": gettext("Start process"),
        # Choosing another process reloads the form with its responsibilities and fields.
        "heading_choice": {
            "name": "process",
            "label": gettext("Process"),
            "value": str(process.pk) if process else "",
            "choices": [(str(row.pk), f"{row.code} · {row.name}") for row in processes],
        }
        if len(processes) > 1
        else None,
    }
    if process is None:
        description = (
            gettext("Choose the process to start.")
            if processes
            else gettext("No process is available to start in this project.")
        )
        return render(
            request,
            "management/form.html",
            {**page, "description": description, "guidance_only": True, "cancel_url": cancel_url},
        )
    if blocker := engine.can_start_in_project(request.user, process, project):
        return render(
            request,
            "management/form.html",
            {**page, "description": blocker, "guidance_only": True, "cancel_url": cancel_url},
        )
    deployment = engine.live_deployment(process)
    starts = engine.person_starts(deployment) if deployment else []
    if not starts:
        return render(
            request,
            "management/form.html",
            {
                **page,
                "description": gettext("This process has no version available to start in projects."),
                "guidance_only": True,
                "cancel_url": cancel_url,
            },
        )
    # ponytail: the first start event a person starts; an element choice if a project process needs several
    element = starts[0]
    form_id = deployment.graph["nodes"][element].get("form")
    template = TaskTemplate.objects.filter(pk=form_id).first() if form_id else None
    form = ProjectStartForm(
        request.POST if request.method == "POST" else None,
        project=project,
        deployment=deployment,
        template=template,
        initial={"start_key": uuid4().hex, "deployment": deployment.pk},  # a form sent twice starts once
    )
    if form.is_valid():
        data = form.cleaned_data
        try:
            engine.start_in_project(
                request.user,
                process,
                project,
                business_key=data["business_key"],
                parent=data["parent"],
                responsibilities=data["responsibilities"],
                variables=data["variables"],
                start_key=data["start_key"],
                element_id=element,
                expected_deployment_id=data["deployment"],
            )
        except ValidationError as exc:
            if getattr(exc, "code", None) == "deployment_changed":
                messages.warning(request, exc.message)
                query = (
                    {"process": str(process.pk)} if len(processes) > 1 or request.GET.get("process") else None
                )
                url = reverse("management:project-process-start", args=[project.pk], query=query)
                return redirect(scope_url(request, url))
            form.add_error(None, exc)
        else:
            messages.success(request, gettext("Process started. Its tasks appear in the project shortly."))
            return _tab(project)
    return render(
        request,
        "management/form.html",
        {
            **page,
            "form": form,
            "description": f"{process.code} · {process.name}.",
            "submit_label": gettext("Start process"),
            "cancel_url": cancel_url,
        },
    )


def _instance(request, pk, instance_pk):
    project = project_for_request(request, pk)
    return get_object_or_404(project.process_instances.select_related("process", "project"), pk=instance_pk)


@login_required
@require_POST
def project_process_cancel(request: HttpRequest, pk, instance_pk) -> HttpResponse:
    instance = _instance(request, pk, instance_pk)
    reason = request.POST.get("reason", "").strip()
    if not reason:
        messages.error(request, gettext("Please state a justification."))
        return _tab(instance.project)
    engine.cancel(request.user, instance, reason=reason)  # its refusals come back as messages
    messages.success(request, gettext("Process instance cancelled."))
    return _tab(instance.project)


@login_required
@require_POST
def project_process_responsibility(request: HttpRequest, pk, instance_pk) -> HttpResponse:
    instance = _instance(request, pk, instance_pk)
    engine.change_responsibility(
        request.user, instance, key=request.POST.get("key", ""), value=request.POST.get("value", "")
    )
    messages.success(request, gettext("Who performs it was changed; its open tasks follow."))
    return _tab(instance.project)
