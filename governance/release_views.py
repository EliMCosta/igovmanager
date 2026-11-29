"""Server-rendered release workspace using the same services as the API."""

import json
from datetime import timedelta
from pathlib import Path
from uuid import UUID

from django import forms
from django.contrib import messages
from django.contrib.auth import get_user_model
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Q
from django.forms import modelform_factory
from django.http import FileResponse, Http404, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.html import format_html, format_html_join
from django.utils.http import url_has_allowed_host_and_scheme, urlencode
from django.utils.text import capfirst, format_lazy
from django.utils.translation import gettext, gettext_lazy, pgettext, pgettext_lazy
from django.views.decorators.http import require_POST
from rest_framework.exceptions import ValidationError as APIValidationError

from core.issues import Issue
from core.list_filters import (
    PAGE_SIZE,
    apply_sort,
    choice_filter,
    filter_values,
    list_filter_context,
    search_filter,
)
from core.localization import display_value, format_date, stored_text
from core.navigation import navigation_read_required
from core.permissions import has_action_capability
from core.semver import automatic, suggest
from core.semver_forms import SemVerField
from core.unit_scope import scope_url
from governance import release_api as api
from governance.catalog_versions import (
    TARGETS,
    item_context,
    related_version,
    resolve_target,
    version_context,
)
from governance.forms import FIELD_LABELS
from governance.management_views.common import _api_error_message, _limit_form_units
from governance.release_models import (
    TARGET_FIELDS,
    DeploymentTarget,
    ItemVersion,
    Release,
    ReleaseItem,
    ReleaseStage,
    StageItem,
    TechnicalDocument,
    VersionDependency,
)
from governance.services import releases as services
from integrations.release_models import ReleaseExecution, ReleaseExecutor
from integrations.release_transport import resolve_execution
from work.release_models import ReleaseDelivery, VersionProject

RESOURCES = {
    "releases": (Release, api.ReleaseSerializer, gettext_lazy("Releases")),
    "versions": (ItemVersion, api.VersionSerializer, gettext_lazy("All versions")),
    "documents": (TechnicalDocument, api.DocumentSerializer, gettext_lazy("Technical documents")),
    "targets": (DeploymentTarget, api.TargetSerializer, gettext_lazy("Environment and public")),
    "executors": (ReleaseExecutor, api.ExecutorSerializer, gettext_lazy("Executors")),
    "items": (ReleaseItem, api.ReleaseItemSerializer, gettext_lazy("Release items")),
    "stages": (ReleaseStage, api.StageSerializer, gettext_lazy("Stages")),
    "stage-items": (StageItem, api.StageItemSerializer, gettext_lazy("Stage items")),
    "dependencies": (VersionDependency, api.DependencySerializer, gettext_lazy("Dependencies accepted")),
    "projects": (VersionProject, api.ContributionSerializer, gettext_lazy("Contributing projects")),
    "deliveries": (ReleaseDelivery, api.DeliverySerializer, gettext_lazy("Deliveries and milestones")),
}
# The page of each record kind, for links to related records.
DETAIL_KINDS = {model: kind for kind, (model, _serializer, _title) in RESOURCES.items()}
TABS = ("releases", "versions", "documents", "targets", "executors")
RELEASE_SORT_FIELDS = {"code": "code", "status": "state"}


def _readable(user, kind):
    model = RESOURCES[kind][0]
    return has_action_capability(user, api.MODEL_CAPABILITIES[model], "read") or (
        model is ReleaseExecutor and services.can_configure_executors(user)
    )


def _can_write(user, model, action, unit_id=None):
    """``has_action_capability`` for a release record; executors also accept integration configuration."""
    if model is ReleaseExecutor:
        return services.can_configure_executors(user, unit_id, action)
    return has_action_capability(user, api.MODEL_CAPABILITIES[model], action, unit_id=unit_id)


def detail_url(kind, obj):
    return reverse("management:release-record", args=[kind, obj.pk])


def row_data(kind, obj):
    if kind == "items":
        label = str(obj.version)
    elif kind == "stage-items":
        label = str(obj.item.version)
    elif kind == "dependencies":
        label = f"{obj.get_relation_display()} {obj.accepted_version}"
    elif kind == "projects":
        label = str(obj.project)
    elif kind == "deliveries":
        label = str(obj.task)
    else:
        label = str(obj)
    return {
        **(
            {"target": obj.target, "target_type": TARGETS[obj.target_field][1], "version_label": obj.label}
            if kind == "versions"
            else {}
        ),
        "label": label,
        "url": detail_url(kind, obj),
        "state": obj.get_state_display() if hasattr(obj, "get_state_display") else "",
        "object": obj,
    }


@navigation_read_required("releases")
def workspace(request, kind="releases"):
    if kind not in RESOURCES:
        raise Http404
    if not _readable(request.user, kind):
        first = next((key for key in TABS if _readable(request.user, key)), None)
        if first is None:
            raise PermissionDenied
        return redirect("management:release-workspace", first)
    model, _, title = RESOURCES[kind]
    queryset = api.scoped(request.user, model)
    query = request.GET.get("q", "").strip()
    if request.GET.get("project") and kind in {"releases", "versions"}:
        from work.permissions import project_queryset_for_user

        try:
            project_id = UUID(request.GET["project"])
        except ValueError as exc:
            raise Http404 from exc
        get_object_or_404(project_queryset_for_user(request.user, detail=True), pk=project_id)
    if kind == "releases":
        if query:
            queryset = queryset.filter(Q(code__icontains=query) | Q(title__icontains=query))
        if filter_values(request.GET, "state", allowed=Release.State.values):
            queryset = queryset.filter(
                state__in=filter_values(request.GET, "state", allowed=Release.State.values)
            )
        if request.GET.get("project"):
            from work.catalog_links import visible_releases

            queryset = queryset.filter(
                pk__in=visible_releases(request.user),
                items__project_links__contribution__project_id=request.GET["project"],
            ).distinct()
    if kind == "versions":
        if request.GET.get("target"):
            field, target = resolve_target(request, request.GET["target"])
            context = item_context(request, field, target, version_screen=True)
            query = request.GET.copy()
            query.pop("target", None)
            query["tab"] = "versions"
            return redirect(context["catalog_overview_url"] + "?" + query.urlencode())
        if request.GET.get("project"):
            queryset = queryset.filter(project_links__project_id=request.GET["project"])
    if kind == "versions":
        queryset = queryset.select_related(*TARGET_FIELDS)
    sort_fields = RELEASE_SORT_FIELDS if kind == "releases" else {}
    queryset = apply_sort(queryset, request, sort_fields, ("-created_at", "-pk"))
    page = Paginator(queryset, PAGE_SIZE).get_page(request.GET.get("page"))
    stages = (
        api.scoped(request.user, ReleaseStage).order_by("planned_start")[:100] if kind == "releases" else []
    )
    selected_state = request.GET.get("state", "")
    return render(
        request,
        "management/release_list.html",
        {
            "kind": kind,
            "title": title,
            "rows": [row_data(kind, obj) for obj in page],
            "page": page,
            "calendar": stages,
            "tabs": [(key, RESOURCES[key][2]) for key in TABS if _readable(request.user, key)],
            **(
                list_filter_context(
                    clear_url=reverse("management:release-workspace", args=[kind]),
                    total=page.paginator.count,
                    filter_id="release-filters",
                    hidden={"project": request.GET.get("project", "")},
                    controls=[
                        search_filter(
                            "q", gettext("Search releases"), query, placeholder=gettext("Code or title")
                        ),
                        choice_filter(
                            "state",
                            gettext("Status"),
                            selected_state,
                            Release.State.choices,
                            empty_label=gettext("All statuses"),
                        ),
                    ],
                    active_labels=[
                        gettext("search: “{value0}”").format(value0=query) if query else None,
                        dict(Release.State.choices).get(selected_state),
                    ],
                )
                if kind == "releases"
                else {}
            ),
            "can_create": kind != "versions" and _can_write(request.user, model, "create"),
        },
    )


def edit_form(model, serializer, actor, data=None, files=None, instance=None, initial=None):
    readonly = set(serializer.Meta.read_only_fields)
    fields = [name for name in serializer.Meta.fields if name not in readonly]
    form_class = modelform_factory(model, fields=fields)
    form = form_class(data, files, instance=instance, initial=initial)
    for name, field in form.fields.items():
        field.label = {
            "release": pgettext("release record", "Release"),
            "stage": gettext("Stage"),
            "item": gettext("Release item"),
            "rollback_plan": gettext("Rollback plan"),
            "source": gettext("Source version"),
            "accepted_version": gettext("Accepted version"),
            "version": gettext("Version"),
            "contribution": gettext("Project contribution"),
            "target": gettext("Environment and public"),
            "secret": gettext("Shared secret"),
            "required": gettext("Mandatory"),
        }.get(name, FIELD_LABELS.get(name, field.label))
        if hasattr(field, "queryset"):
            field.queryset = api.scoped(actor, field.queryset.model)
        if name == "unit":
            # The unit owns the record, so offer only units where the action is allowed.
            capability = api.MODEL_CAPABILITIES[model]
            action = "update" if instance else "create"
            if model is ReleaseExecutor:
                from core.unit_scope import suggest_analysis_unit

                field.queryset = field.queryset.model.objects.filter(
                    services.configurable_executor_units_q(actor, action)
                )
                suggest_analysis_unit(form, actor)
            else:
                _limit_form_units(form, actor, capability, action=action)
        if isinstance(field, forms.DateTimeField):
            field.widget = forms.DateTimeInput(format="%Y-%m-%dT%H:%M", attrs={"type": "datetime-local"})
        if model is ReleaseExecutor and name == "manual":
            field.widget.attrs["data-hides-fields"] = "endpoint secret protocol_version supports_activation"
        if model is ReleaseExecutor and name == "protocol_version":
            # Hidden, so not posted, for a manual executor, which no protocol reaches (XCUT-05).
            field.required, field.empty_value = False, getattr(instance, "protocol_version", 1)
        if model is ReleaseStage and name == "change":
            # A stage carries out a change in preparation, under decision or approved; its own change
            # stays (XCUT-11). Drafts are offered so every stage is planned before the one decision
            # (R4-XCUT-01); each option says where its change stands.
            if instance and instance.change_id and not field.queryset.filter(pk=instance.change_id).exists():
                field.queryset = field.queryset.none()
                field.disabled = True
                field.required = False
                form.initial["change"] = None
            else:
                field.queryset = field.queryset.filter(
                    Q(status__in=["DRAFT", "RETURNED", "ASSESSED", "APPROVED"])
                    | Q(pk=getattr(instance, "change_id", None))
                )
            field.label_from_instance = lambda change: f"{change} ({change.get_status_display()})"
            # Choosing an approved change widens its authorized scope: the form says so on the spot
            # (static/js/form-sections.js), as it does on re-display (R4-XCUT-02).
            field.widget.attrs["data-option-warnings"] = json.dumps(
                {
                    str(change.pk): gettext(
                        "Change %(change)s is approved: adding this stage changes its authorized scope, "
                        "and the change goes back for decision before its stages run."
                    )
                    % {"change": str(change)}
                    for change in field.queryset.filter(status="APPROVED").exclude(
                        pk=getattr(instance, "change_id", None)
                    )
                }
            )
            if not instance:
                field.help_text = gettext(
                    "Adding a stage to an approved change sends the change back for decision: plan the "
                    "stages before submitting it."
                )
        if (
            model in {ReleaseStage, ReleaseItem}
            and name == "release"
            or model is StageItem
            and name == "stage"
        ):
            # A completed or cancelled release takes no new stage, item or stage item; the record's own
            # release or stage stays (R5-XCUT-04, R7-XCUT-01).
            state = "state__in" if name == "release" else "release__state__in"
            field.queryset = field.queryset.filter(
                ~Q(**{state: [Release.State.COMPLETED, Release.State.CANCELLED]})
                | Q(pk=getattr(instance, f"{name}_id", None))
            )
        if model is StageItem and name == "item":
            stage = (
                (data or {}).get("stage")
                or (initial or {}).get("stage")
                or getattr(instance, "stage_id", None)
            )
            try:  # only the items of the stage's own release
                field.queryset = field.queryset.filter(release__stages=stage) if stage else field.queryset
            except (ValidationError, ValueError):
                field.queryset = field.queryset.none()
        if model is DeploymentTarget and name == "audience" and field.initial == "General":
            # The model default, offered in the reader's language; clean() stores it back.
            field.initial = gettext("General")
        if model is ReleaseExecutor and name == "endpoint":
            field.help_text = gettext(
                "Required for automatic delivery. Without an endpoint, check “Manual execution”: people "
                "deploy outside the system and confirm the result here."
            )
        if model is Release and name == "owner":
            field.help_text = gettext(
                "The owner approves and closes the release: choose someone allowed to approve and run "
                "releases in the unit."
            )
        if name == "secret":
            field.widget = forms.PasswordInput(render_value=False, attrs={"autocomplete": "new-password"})
            if instance:
                field.required = False
                field.help_text = gettext("Leave it empty to keep the current secret.")
        field.widget.attrs["class"] = (
            "ui-choice"
            if isinstance(field.widget, forms.CheckboxInput)
            else "ui-select"
            if isinstance(field.widget, forms.Select)
            else "ui-input"
        )
        if isinstance(field.widget, forms.Textarea):
            field.widget.attrs["rows"] = 3
    from core.forms import picker_label
    from core.people import people
    from work.permissions import eligible_users

    for name, field in form.fields.items():
        if getattr(getattr(field, "queryset", None), "model", None) is get_user_model():
            field.label_from_instance = picker_label
            # The record's current person stays offered, or an edit drops them.
            field.queryset = people(field.queryset, [getattr(instance, f"{name}_id", None)])
    person_field = "owner" if model is Release else "acceptance_owner" if model is ReleaseStage else None
    if person_field and person_field in form.fields:
        if model is Release:
            units = form.fields["unit"].queryset
            selected_unit = (
                (data or {}).get("unit") or (initial or {}).get("unit") or getattr(instance, "unit_id", None)
            )
            if selected_unit:
                try:
                    units = units.filter(pk=selected_unit)
                except (ValidationError, ValueError):
                    units = units.none()
            unit_ids = list(units.values_list("pk", flat=True))
        else:
            release_id = (
                (data or {}).get("release")
                or (initial or {}).get("release")
                or getattr(instance, "release_id", None)
            )
            try:
                parents = api.scoped(actor, Release)
                if release_id:
                    parents = parents.filter(pk=release_id)
                unit_ids = list(parents.values_list("unit_id", flat=True).distinct())
            except (ValidationError, ValueError):
                unit_ids = []
        candidates = set()
        if model is ReleaseStage and unit_ids:
            candidates.update(
                eligible_users(set(unit_ids), capability=services.RELEASE_CAP, action="approve").values_list(
                    "pk", flat=True
                )
            )
        elif model is Release:
            # Both grants must hold in the same unit, so each unit is checked on its own.
            for unit_id in unit_ids:
                candidates.update(
                    eligible_users({unit_id}, capability=services.RELEASE_CAP, action="approve")
                    .filter(
                        pk__in=eligible_users(
                            {unit_id}, capability=services.EXECUTE_CAP, action="execute"
                        ).values("pk")
                    )
                    .values_list("pk", flat=True)
                )
        current = getattr(instance, f"{person_field}_id", None)
        form.fields[person_field].queryset = form.fields[person_field].queryset.filter(
            Q(pk__in=candidates) | Q(pk=current)
        )
        if not candidates:
            form.fields[person_field].help_text = gettext(
                "No eligible owner is available for this unit. Ask an administrator to review the existing role assignments."
            )
    return form


@login_required
def edit_record(request, kind, pk=None):
    if kind not in RESOURCES or kind == "versions":
        raise Http404
    model, serializer_class, title = RESOURCES[kind]
    # save_record checks the exact units; this keeps the form (and its user lists) closed.
    if not _can_write(request.user, model, "update" if pk else "create"):
        raise PermissionDenied
    instance = get_object_or_404(api.scoped(request.user, model), pk=pk) if pk else None
    if instance is not None:
        if not _can_write(request.user, model, "update", str(api.unit_of(instance) or "")):
            raise PermissionDenied
        if model in {VersionProject, ReleaseDelivery}:
            from work.permissions import can_manage_project

            project = instance.project if model is VersionProject else instance.contribution.project
            if not can_manage_project(request.user, project):
                raise PermissionDenied
    # Validation copies the posted change onto the instance: what the stage carried until now.
    stored_change = str(getattr(instance, "change_id", None) or "")
    initial = {name: request.GET[name] for name in serializer_class.Meta.fields if name in request.GET}
    if not pk:
        initial.setdefault("owner", request.user.pk)
    form = edit_form(
        model, serializer_class, request.user, request.POST or None, request.FILES or None, instance, initial
    )
    # A release created from a stage form goes back to it with the release chosen (R4-XCUT-01).
    back = request.GET.get("next", "") if kind == "releases" and not instance else ""
    if not (back.startswith("/") and url_has_allowed_host_and_scheme(back, {request.get_host()})):
        back = ""
    planned_change = None
    if kind == "stages" and not instance:
        # Sent by a change to plan its stages: they need a release, which can be created on the way.
        try:
            planned_change = (
                form.fields["change"].queryset.filter(pk=initial["change"]).select_related("unit").first()
                if initial.get("change")
                else None
            )
        except (ValidationError, ValueError):
            planned_change = None
        if _can_write(request.user, Release, "create"):
            query = {"unit": planned_change.unit_id} if planned_change else {}
            link = format_html(
                '<a href="{}">{}</a>',
                reverse("management:release-create", args=["releases"])
                + "?"
                + urlencode({**query, "next": request.get_full_path()}),
                gettext("New release"),
            )
            if (
                planned_change
                and not form.fields["release"].queryset.filter(unit=planned_change.unit).exists()
            ):
                link = format_html(
                    "{} {}",
                    gettext("A stage belongs to a release of the change's unit, and %(unit)s has none yet.")
                    % {"unit": planned_change.unit},
                    link,
                )
            form.fields["release"].help_text = link
    contextual_version = related_version(instance) if instance else None
    if not instance and kind in {"dependencies", "projects", "deliveries"}:
        parameter, related_model = {
            "dependencies": ("source", ItemVersion),
            "projects": ("version", ItemVersion),
            "deliveries": ("contribution", VersionProject),
        }[kind]
        if key := request.GET.get(parameter):
            try:
                key = UUID(key)
            except ValueError as exc:
                raise Http404 from exc
            parent = get_object_or_404(api.scoped(request.user, related_model), pk=key)
            contextual_version = related_version(parent)
    catalog_context = version_context(request, contextual_version) if contextual_version else {}
    if contextual_version and kind in {"dependencies", "projects", "deliveries"}:
        parameter = {"dependencies": "source", "projects": "version", "deliveries": "contribution"}[kind]
        bound_pk = getattr(instance, f"{parameter}_id") if instance else key
        if request.method == "POST" and request.POST.get(parameter, str(bound_pk)) != str(bound_pk):
            raise Http404
        form.fields[parameter].initial = bound_pk
        form.fields[parameter].disabled = True
    # Preserve a write-only secret before ModelForm's model validation, unless the destination changes.
    if request.method == "POST" and kind == "executors" and instance and not request.POST.get("secret"):
        posted_endpoint = request.POST.get("endpoint", "").strip()
        posted_manual = bool(request.POST.get("manual"))
        if not posted_manual and not instance.manual and posted_endpoint == instance.endpoint:
            data = request.POST.copy()
            data["secret"] = instance.secret
            form = edit_form(model, serializer_class, request.user, data, instance=instance)
    if request.method == "POST" and form.is_valid():
        data = {}
        for name, value in form.cleaned_data.items():
            data[name] = (
                [str(v.pk) for v in value]
                if model._meta.get_field(name).many_to_many
                else value.pk
                if hasattr(value, "pk")
                else value
            )
        serializer = serializer_class(instance=instance, data=data, context={"request": request})
        if serializer.is_valid():
            try:
                view = api.ReleaseResourceViewSet(request=request, kwargs={"pk": pk})
                view.serializer_class = serializer_class
                view.save_record(serializer, creating=not bool(pk))
                if back:
                    messages.success(request, gettext("Record saved."))
                    return redirect(f"{back}{'&' if '?' in back else '?'}release={serializer.instance.pk}")
                if planned_change and serializer.instance.change_id == planned_change.pk:
                    # Planned from its change, the stage goes back there, to plan the next (R5-XCUT-01).
                    messages.success(request, gettext("Stage saved."))
                    return redirect("management:change-detail", pk=planned_change.pk)
                if (
                    kind == "stage-items"
                    and not pk
                    and initial.get("stage") == str(serializer.instance.stage_id)
                ):
                    # Added from its stage, the item goes back there, as a stage to its change (R7-XCUT-01).
                    messages.success(request, gettext("Item added."))
                    return redirect(detail_url("stages", serializer.instance.stage))
                messages.success(request, gettext("Record saved."))
                return redirect(detail_url(kind, serializer.instance))
            except (ValidationError, APIValidationError) as exc:
                form.add_error(None, _api_error_message(exc))
        else:
            form.add_error(None, _api_error_message(APIValidationError(serializer.errors)))
    stage = instance if kind == "stages" else getattr(instance, "stage", None)
    if kind == "stage-items" and not instance and request.GET.get("stage"):
        try:
            stage = api.scoped(request.user, ReleaseStage).filter(pk=request.GET["stage"]).first()
        except ValidationError:
            stage = None
    chosen = str(form["change"].value() or "") if kind == "stages" else ""
    if kind == "stages" and (not instance or chosen != stored_change):
        # A stage joining an approved change widens its scope: say so before it is saved, on a new
        # stage (R3-XCUT-02) as on an existing one linked to it (R4-XCUT-02).
        try:
            change = (
                form.fields["change"].queryset.filter(pk=chosen, status="APPROVED").first()
                if chosen
                else None
            )
        except (ValidationError, ValueError):
            change = None
        stage = ReleaseStage(change=change) if change else None
    return render(
        request,
        "management/form.html",
        {
            "title": f"{gettext('Edit') if pk else gettext('New record')} · {capfirst(model._meta.verbose_name)}",
            "form": form,
            "form_warning": _change_window_warning(stage),
            "cancel_url": detail_url("versions", contextual_version)
            if contextual_version
            else detail_url(kind, instance)
            if instance
            else back
            or (
                reverse("management:change-detail", args=[planned_change.pk])
                if planned_change
                else reverse("management:release-workspace", args=[kind])
            ),
            **catalog_context,
        },
    )


def _change_window_warning(stage):
    """What keeps the approval of the stage's change, said on its stage and stage item forms (XCUT-01)."""
    change = stage.change if stage and stage.change_id else None
    if not change or change.status != "APPROVED":
        return ""
    if stage._state.adding:
        return gettext(
            "Change %(change)s is approved: adding this stage changes its authorized scope, and the change "
            "goes back for decision before its stages run."
        ) % {"change": str(change)}
    return gettext(
        "This stage belongs to approved change %(change)s. Moving its window inside %(start)s – %(end)s "
        "keeps the authorization; changing the environment, executor, items or the mandatory/activation "
        "flags sends the change back for decision."
    ) % {"change": str(change), **services.window(change.planned_start, change.planned_end)}


@login_required
def version_edit(request, pk=None):
    from core.permissions import has_action_capability

    if not has_action_capability(request.user, services.VERSION_CAP, "update" if pk else "create"):
        raise PermissionDenied
    version = get_object_or_404(api.scoped(request.user, ItemVersion), pk=pk) if pk else None
    for parameter in ("origin", "release"):
        if request.GET.get(parameter):
            try:
                UUID(request.GET[parameter])
            except ValueError as exc:
                raise Http404 from exc
    # Started from a release: stay in release management and return there with the new version.
    release = (
        get_object_or_404(api.scoped(request.user, Release), pk=request.GET["release"])
        if request.GET.get("release")
        else None
    )
    origin = (
        get_object_or_404(api.scoped(request.user, ItemVersion), pk=request.GET["origin"])
        if request.GET.get("origin")
        else None
    )
    selection = (
        version.target_key if version else origin.target_key if origin else request.GET.get("target", "")
    )
    if version and origin and version.target_key != origin.target_key:
        raise Http404
    if selection and request.GET.get("target", selection) != selection:
        raise Http404
    if request.method == "POST" and request.POST.get("target", selection) != selection:
        raise Http404
    choices, targets = [], {}
    catalog_context = {}
    if selection:
        field_name, target = resolve_target(request, selection)
        catalog_context = item_context(request, field_name, target, version_screen=True)
        if release:
            request.catalog_navigation_match = request.catalog_breadcrumbs = None
        from core.permissions import has_action_capability

        if not has_action_capability(
            request.user,
            services.VERSION_CAP,
            "update" if version else "create",
            unit_id=str(target.unit_id or ""),
        ):
            raise PermissionDenied
        if version and version.state != ItemVersion.State.DRAFT:
            raise PermissionDenied
        targets[selection] = target
        choices.append((selection, f"{TARGETS[field_name][1]} · {target}"))
    else:
        if request.method == "POST":
            raise Http404
        from core.module_access import availability_for_request
        from core.permissions import has_action_capability

        for name, (route, label) in TARGETS.items():
            if not availability_for_request(request).route_enabled(route):
                continue
            model = ItemVersion._meta.get_field(name).related_model
            for target in api.scoped(request.user, model):
                if has_action_capability(
                    request.user, services.VERSION_CAP, "create", unit_id=str(target.unit_id or "")
                ):
                    choices.append((f"{name}:{target.pk}", f"{label} · {target}"))

    class VersionForm(forms.Form):
        target = forms.ChoiceField(label=gettext("Catalog item"), choices=choices)
        label = SemVerField()
        notes = forms.CharField(
            label=gettext("Amendment notes"), required=False, widget=forms.Textarea(attrs={"rows": 3})
        )
        url = forms.URLField(label=gettext("Artefact link"), required=False)
        file = forms.FileField(label=gettext("Artifact file"), required=False)

    target = targets.get(selection)
    initial = {
        "target": selection,
        "label": suggest(origin.label, change="phase" if "-" in origin.label else "patch")
        if origin
        else "0.1.0-alpha.1",
    }
    form = VersionForm(request.POST or None, request.FILES or None, initial=initial)
    if target and not version:
        import json

        labels = list(
            services.visible_versions(request.user)
            .filter(**{selection.split(":")[0]: target})
            .values_list("label", flat=True)
        )
        form.fields["label"].widget.attrs["data-existing"] = json.dumps(labels)
        form.initial["label"] = (
            suggest(origin.label, change="phase" if "-" in origin.label else "patch", existing=labels)
            if origin
            else automatic(labels)
        )
    if origin:
        form.fields["label"].widget.attrs["data-origin"] = origin.label
    if version:
        form.initial["label"] = version.label
        form.fields["label"].disabled = True
    if target:
        form.fields["target"].disabled = True
    if target:
        field_name = selection.split(":")[0]
        content = (
            version.content
            if version
            else origin.content
            if origin
            else services.content_for(target)
            if field_name != "guiding_document"
            else {"title": "", "summary": ""}
        )
        for name in services.CATALOG_FIELDS[field_name] if field_name != "guiding_document" else ():
            field = (
                target._meta.get_field(name).formfield()
                if field_name != "guiding_document"
                else forms.CharField(required=True)
            )
            field.label = FIELD_LABELS.get(name, field.label)
            field.initial = content.get(name)
            form.fields[f"content_{name}"] = field
        if field_name == "guiding_document":
            from governance.models import GuidingDocumentRevisionState

            revision_filter = Q(state=GuidingDocumentRevisionState.APPROVED)
            if version and version.guiding_revision_id:
                revision_filter |= Q(pk=version.guiding_revision_id)
            form.fields["guiding_revision"] = forms.ModelChoiceField(
                label=gettext("Document review"),
                queryset=target.revisions.filter(revision_filter),
                initial=version.guiding_revision_id if version else None,
            )
        if version:
            for name in ("label", "notes", "url"):
                form.fields[name].initial = getattr(version, name)
    for field in form.fields.values():
        field.widget.attrs["class"] = "ui-select" if isinstance(field.widget, forms.Select) else "ui-input"
        if isinstance(field.widget, forms.Textarea):
            field.widget.attrs["rows"] = 3
    if request.method == "POST" and target and form.is_valid():
        try:
            with transaction.atomic():
                values = form.cleaned_data
                content = (
                    {"title": values["guiding_revision"].title, "summary": values["guiding_revision"].summary}
                    if field_name == "guiding_document"
                    else {name: values[f"content_{name}"] for name in services.CATALOG_FIELDS[field_name]}
                )
                from core.audit import json_value

                if version:
                    services.lock_releases()
                    version = ItemVersion.objects.select_for_update().get(pk=version.pk)
                    services.require_version(request.user, version, "update")
                    if version.state != ItemVersion.State.DRAFT:
                        raise PermissionDenied
                    version.label, version.notes, version.content, version.url = (
                        values["label"],
                        values["notes"],
                        json_value(content),
                        values["url"],
                    )
                    update_fields = ["label", "notes", "content", "url", "updated_at"]
                    if field_name == "guiding_document":
                        version.guiding_revision = values["guiding_revision"]
                        update_fields.append("guiding_revision")
                    version.save(update_fields=update_fields)
                else:
                    version = services.create_version(
                        actor=request.user,
                        target=target,
                        label=values["label"],
                        content=json_value(content),
                        notes=values["notes"],
                        origin=origin,
                        guiding_revision=values.get("guiding_revision"),
                    )
                    version.url = values["url"]
                    version.save()
                if values.get("file"):
                    api.upload_artifact(actor=request.user, version=version, upload=values["file"])
            if release:
                messages.success(request, gettext("Version saved. Add it to the release."))
                return redirect(
                    reverse("management:release-create", args=["items"])
                    + f"?release={release.pk}&version={version.pk}"
                )
            return redirect(detail_url("versions", version))
        except ValidationError as exc:
            if hasattr(exc, "message_dict"):
                for field, errors in exc.message_dict.items():
                    form.add_error(field if field in form.fields else None, errors)
            else:
                form.add_error(None, exc)
    if not target:
        return render(
            request, "management/release_select_target.html", {"choices": choices, "release": release}
        )
    return render(
        request,
        "management/form.html",
        {
            "title": gettext("Edit release version") if pk else gettext("New release version"),
            "form": form,
            **(
                {"cancel_url": detail_url("releases", release)}
                if release
                else {"cancel_url": catalog_context["catalog_versions_url"], **catalog_context}
            ),
        },
    )


RELEASE_STEPS = (
    gettext_lazy("Plan items and stages"),
    gettext_lazy("Approve"),
    gettext_lazy("Run and accept stages"),
    pgettext_lazy("workflow stage", "Close"),
)


def _stage_next_action(user, release):
    """The approved release's next step: its first open mandatory stage, run or accepted, then closing."""
    from core.forms import person_label
    from core.permissions import has_action_capability

    unit_id = str(release.unit_id or "")
    stage = (
        release.stages.filter(required=True)
        .exclude(state__in=["ACCEPTED", "FAILED", "ROLLED_BACK"])
        .select_related("acceptance_owner", "target", "executor", "change")
        .order_by("position")
        .first()
    )
    if stage is None:
        return {
            "step": 4,
            "steps": RELEASE_STEPS,
            "action": gettext("Accept results and close"),
            "responsible": person_label(release.owner),
            "can_act": release.state == "RUNNING"
            and has_action_capability(user, services.RELEASE_CAP, "approve", unit_id=unit_id),
        }
    values = {"step": 3, "steps": RELEASE_STEPS}
    if stage.state == ReleaseStage.State.DEPLOYED:
        # accept_stage's rule: the stage's acceptance owner, else the release owner, with approval.
        acceptor = stage.acceptance_owner or release.owner
        decides = acceptor.pk == user.pk and has_action_capability(
            user, services.RELEASE_CAP, "approve", unit_id=unit_id
        )
        return {
            **values,
            "action": gettext("Accept stage %(stage)s") % {"stage": stage.title},
            "responsible": person_label(acceptor),
            "can_act": decides,
            "viewer_decides": decides,
            "decide_url": detail_url("stages", stage),
        }
    if stage.state in {ReleaseStage.State.RUNNING, ReleaseStage.State.VERIFYING}:
        return {
            **values,
            "action": gettext("Confirm the result of stage %(stage)s") % {"stage": stage.title},
            "responsible": person_label(release.owner),
            "can_act": None,
        }
    pending = services.readiness(stage, viewer=user)["blockers"]
    if window := services.window_issue(stage):
        pending.append(window)
    return {
        **values,
        "action": gettext("Run stage %(stage)s") % {"stage": stage.title},
        "responsible": person_label(release.owner),
        "can_act": has_action_capability(user, services.EXECUTE_CAP, "execute", unit_id=unit_id),
        "pending": pending + ([stage.display_blocker] if stage.blocker else []),
        "action_url": detail_url("stages", stage) + "#stage-readiness"
        if api.scoped(user, ReleaseStage).filter(pk=stage.pk).exists()
        else "",
    }


def release_next_action(user, release):
    """Who moves the release on: its owner's approval (approve_release) and what it still refuses, then its stages."""
    from core.forms import person_label
    from work.permissions import eligible_users

    if release.state in {Release.State.APPROVED, Release.State.RUNNING}:
        return _stage_next_action(user, release)
    owner, able = release.owner, services.owner_can_approve(release)
    pending = []
    if not able:
        units = {release.unit_id} if release.unit_id else set()
        approvers = eligible_users(units, capability=services.RELEASE_CAP, action="approve").filter(
            pk__in=eligible_users(units, capability=services.EXECUTE_CAP, action="execute").values("pk")
        )
        values = {"owner": person_label(owner), "names": ", ".join(person_label(p) for p in approvers)}
        issue = Issue(
            gettext(
                "%(owner)s cannot approve this release: its owner needs permission to approve and run "
                "releases in its unit. Edit the release and choose as owner someone who can: %(names)s."
            )
            % values
            if values["names"]
            else gettext(
                "%(owner)s cannot approve this release, and nobody in its unit may approve and run "
                "releases: ask the access administrator to grant that permission."
            )
            % values,
            url=reverse("management:release-edit", args=["releases", release.pk])
            if _can_write(user, Release, "update", str(release.unit_id or ""))
            else None,
        )
        issue.linked = True
        pending.append(issue)
    pending.extend(services.approval_blockers(release, actor=None, viewer=user))
    return {
        "step": 2 if services.awaits_approval(release) else 1,
        "steps": RELEASE_STEPS,
        "action": gettext("Approve the release"),
        "responsible": person_label(owner),
        # The owner who cannot approve reads what to fix, not that the work waits for them.
        "can_act": None if owner.pk == user.pk and not able else able and owner.pk == user.pk,
        "pending": pending,
    }


@login_required
def record_detail(request, kind="releases", pk=None):
    if kind not in RESOURCES:
        raise Http404
    model, serializer, title = RESOURCES[kind]
    obj = get_object_or_404(api.scoped(request.user, model), pk=pk)
    groups, actions = [], []
    verifying_cap = services.EXECUTE_CAP
    context = {
        "kind": kind,
        "object": obj,
        "title": row_data(kind, obj)["label"],
        "groups": groups,
        "actions": actions,
    }

    def create_url(child_kind, parameter, allowed=True):
        """The child's create link when its state allows it and the user may create it here."""
        if not allowed or not _can_write(
            request.user, RESOURCES[child_kind][0], "create", str(api.unit_of(obj) or "")
        ):
            return ""
        return reverse("management:release-create", args=[child_kind]) + f"?{parameter}={obj.pk}"

    if kind == "documents":
        context.update(item_context(request, "technical_document", obj))
        if context["catalog_tab"] == "versions":
            return render(request, "management/catalog_versions.html", context)
    elif contextual_version := related_version(obj):
        context.update(version_context(request, contextual_version))
    if kind == "releases":
        release_stage = (
            api.scoped(request.user, ReleaseStage)
            .filter(release=obj)
            .exclude(state__in=["ACCEPTED", "FAILED", "ROLLED_BACK"])
            .select_related("acceptance_owner", "executor")
            .order_by("-required", "position")
            .first()
        )
        context["release_stage"] = release_stage
        for child_kind, queryset, parameter in (
            ("items", api.scoped(request.user, ReleaseItem).filter(release=obj), "release"),
            ("stages", api.scoped(request.user, ReleaseStage).filter(release=obj), "release"),
        ):
            rows = [row_data(child_kind, row) for row in queryset]
            if child_kind == "stages":
                for data in rows:
                    row = data["object"]
                    if services.stage_requires_missing_change(row) and services.can_create_change_from_stage(
                        request.user, row
                    ):
                        data["create_change_url"] = reverse("management:change-create") + f"?stage={row.pk}"
            groups.append(
                {
                    "title": RESOURCES[child_kind][2],
                    "rows": rows,
                    "create": create_url(child_kind, parameter, obj.state == "DRAFT"),
                }
            )
        # A new release continues with its first missing part, not with cancellation.
        missing = next((group for group in groups if group["create"] and not group["rows"]), None)
        for group in groups:
            group["next_step"] = group is missing
        if groups[0]["create"] and _can_write(request.user, ItemVersion, "create"):
            groups[0]["new_version"] = reverse("management:release-version-create") + f"?release={obj.pk}"
        for relation, label, route in (
            ("risks", gettext("Related institutional risks"), "management:risk-detail"),
            ("contracts", gettext("Related contracts"), "management:contract-detail"),
            ("continuity_plans", gettext("Continuity plans"), "management:continuity-detail"),
            ("evidence", gettext("Evidence of compliance"), None),
        ):
            manager = getattr(obj, relation)
            records = manager.filter(pk__in=api.scoped(request.user, manager.model).values("pk"))
            if records.exists():
                groups.append(
                    {
                        "title": label,
                        "rows": [
                            {"label": str(row), "url": reverse(route, args=[row.pk]) if route else ""}
                            for row in records
                        ],
                        "create": "",
                    }
                )
        context["events"] = list(obj.events.select_related("actor", "stage")[:100])
        for row in context["events"]:
            row.notes = stored_text(row.notes)
        if obj.state in {"DRAFT", "APPROVED"} and not obj.stages.filter(actual_start__isnull=False).exists():
            actions.append(("cancel", gettext("Cancel release"), True))
        if obj.state not in {"COMPLETED", "CANCELLED"} and has_action_capability(
            request.user, services.RELEASE_CAP, "reassign", unit_id=str(obj.unit_id or "")
        ):
            from core.people import people
            from work.permissions import eligible_users

            context["owner_choices"] = people(
                eligible_users(
                    {obj.unit_id} if obj.unit_id else set(),
                    capability=services.RELEASE_CAP,
                    action="read",
                ).exclude(pk=obj.owner_id)
            )
            context["can_reassign_owner"] = True
        if obj.state in {"DRAFT", "APPROVED", "RUNNING"}:
            context["next_action"] = release_next_action(request.user, obj)
        if obj.state == "DRAFT":
            # The button follows approve_release: only the owner, holding approval and execution.
            next_action = context["next_action"]
            if next_action["pending"]:
                next_action["action_url"] = "#release-readiness"
                if release_stage and not release_stage.executor.enabled:
                    next_action["action_url"] = detail_url("stages", release_stage) + "#stage-readiness"
                if next_action["can_act"]:
                    next_action["action"] = gettext("Resolve prerequisites for approval")
            elif next_action["can_act"]:
                next_action["action_url"] = "#release-approval"
            if next_action["can_act"]:
                actions.append(("approve-release", gettext("Approve release"), False))
        elif obj.state in {"APPROVED", "RUNNING"}:
            actions.append(("replan", gettext("Replan"), True))
        if (
            obj.state == "RUNNING"
            and not obj.stages.filter(required=True)
            .exclude(state__in=["ACCEPTED", "ROLLED_BACK", "FAILED"])
            .exists()
        ):
            actions.append(("close", gettext("Accept results and close"), True))
    elif kind == "stages":
        context["manual_execution"] = obj.executor.manual
        if obj.state in {"PLANNED", "BLOCKED"}:
            context["readiness"] = services.readiness(obj, actor=request.user, viewer=request.user)
            # Running checks the window too: say it before the click, and keep the button off (R3-XCUT-06).
            if window := services.window_issue(obj):
                context["readiness"]["blockers"].append(window)
                context["readiness"]["ready"] = False
                context["window_closed"] = True
                context["window_issue"] = window
            context["stage_readiness_owner"] = obj.release.owner
            if (
                not obj.executor.enabled
                and _can_write(request.user, ReleaseExecutor, "update", str(obj.executor.unit_id or ""))
                and api.scoped(request.user, ReleaseExecutor).filter(pk=obj.executor_id).exists()
            ):
                context["executor_edit_url"] = reverse(
                    "management:release-edit", args=["executors", obj.executor_id]
                )
        else:
            # Once run, readiness is history: the panel says where the stage stands.
            from core.forms import person_label

            context["readiness"] = {
                "status": gettext("Awaiting acceptance by %(person)s")
                % {"person": person_label(obj.acceptance_owner or obj.release.owner)}
                if obj.state == ReleaseStage.State.DEPLOYED and not obj.functional_accepted_at
                else gettext("Accepted by %(person)s on %(date)s")
                % {"person": person_label(obj.accepted_by), "date": format_date(obj.accepted_at)}
                if obj.state == ReleaseStage.State.ACCEPTED and obj.accepted_by_id and obj.accepted_at
                else obj.get_state_display()
            }
        if obj.state in {"PLANNED", "BLOCKED"} and obj.release.state not in {"COMPLETED", "CANCELLED"}:
            from work.project_configuration import planning_gate

            # Running the stage passes the release's planning gate (require_source_execution): show it now.
            context["planning_gate"] = planning_gate(obj.release, request.user)
            if context["planning_gate"]:
                context["readiness"]["ready"] = False
        context["graph"] = services.version_graph(actor=request.user, stage=obj)
        groups.append(
            {
                "title": gettext_lazy("Stage items"),
                "rows": [
                    row_data("stage-items", row)
                    for row in api.scoped(request.user, StageItem).filter(stage=obj)
                ],
                "create": create_url("stage-items", "stage", obj.release.state == "DRAFT"),
            }
        )
        executions = list(api.scoped(request.user, ReleaseExecution).filter(stage=obj))
        results = [(execution, execution.result.get("items", [])) for execution in executions]
        names = {
            str(version.pk): str(version)
            for version in api.scoped(request.user, ItemVersion).filter(
                pk__in=[
                    item["version_id"] for _, items in results for item in items if item.get("version_id")
                ]
            )
        }
        states = dict(ReleaseExecution.State.choices)
        for execution, items in results:
            execution.error = stored_text(execution.error)
            # Name each item and its result for people, not by its internal key and status code.
            execution.display_items = [
                {
                    "label": names.get(str(item.get("version_id")), gettext("No log access")),
                    "status": states.get(item.get("status"), item.get("status")),
                    "evidence": item.get("evidence", ""),
                }
                for item in items
            ]
        context["executions"] = executions
        if obj.state in {"PLANNED", "BLOCKED"} and obj.release.state in {"APPROVED", "RUNNING"}:
            actions.append(("execute", gettext("Run in window"), False))
        if obj.state == "DEPLOYED":
            # accept_stage's rule: only the acceptance owner (else the release owner) accepts (R4-XCUT-06).
            acceptor = obj.acceptance_owner or obj.release.owner
            if acceptor.pk == request.user.pk:
                actions.append(
                    (
                        "accept-stage",
                        gettext("Record functional acceptance")
                        if obj.activation_required
                        else gettext("Accept and make available"),
                        True,
                    )
                )
            else:
                from core.forms import person_label

                context["acceptance_note"] = gettext("Only %(person)s accepts this stage.") % {
                    "person": person_label(acceptor)
                }
            if obj.activation_required and obj.functional_accepted_at:
                actions.append(("activate", gettext("Activate for users"), True))
        if obj.state == "ACCEPTED" and obj.activation_required:
            actions.append(("deactivate", gettext("Deactivate for users"), True))
        if obj.state in {"DEPLOYED", "ACCEPTED", "FAILED"}:
            actions.append(("rollback", gettext("Request reversion"), True))
        if obj.state == "VERIFYING":
            verifying = obj.executions.filter(state="VERIFYING").first()
            if verifying:
                verifying_cap = (
                    services.EXECUTE_CAP
                    if verifying.action in {"DEPLOY", "ACTIVATE"}
                    else services.ROLLBACK_CAP
                )
                actions.append(("confirm-result", gettext("Confirm result"), True))
                if verifying.executor.manual:
                    context["manual_confirmation"] = True
                    from core.forms import person_label

                    context["performed_by"] = person_label(request.user)
                    # Native datetime inputs accept milliseconds. Choose the next representable instant
                    # so a dispatch within this second is never silently moved backwards by the default.
                    now = timezone.localtime()
                    now += timedelta(microseconds=(-now.microsecond) % 1000)
                    if verifying.action != "ROLLBACK" and now > obj.planned_end:
                        # A deployment must fall inside the window: after it closes, default to its end.
                        now = timezone.localtime(obj.planned_end)
                        now -= timedelta(microseconds=now.microsecond % 1000)
                    context["performed_at"] = now.isoformat(timespec="milliseconds")[:23]
    elif kind == "versions":
        context["content"] = [
            (FIELD_LABELS.get(key, key.replace("_", " ").capitalize()), value)
            for key, value in obj.content.items()
        ]
        context["comparison_choices"] = (
            api.scoped(request.user, ItemVersion).filter(**obj.target_values()).exclude(pk=obj.pk)
        )
        if request.GET.get("other"):
            try:
                UUID(request.GET["other"])
            except ValueError as exc:
                raise Http404 from exc
            other = get_object_or_404(context["comparison_choices"], pk=request.GET["other"])
            context["comparison"] = [
                (FIELD_LABELS.get(key, key.replace("_", " ").capitalize()), other.content.get(key), value)
                for key, value in obj.content.items()
                if other.content.get(key) != value
            ]
            context["compared"] = other

        context["graph"] = services.version_graph(actor=request.user, version=obj)
        for child_kind, queryset, parameter in (
            ("dependencies", api.scoped(request.user, VersionDependency).filter(source=obj), "source"),
            ("projects", api.scoped(request.user, VersionProject).filter(version=obj), "version"),
        ):
            groups.append(
                {
                    "title": RESOURCES[child_kind][2],
                    "rows": [row_data(child_kind, row) for row in queryset],
                    "create": create_url(
                        child_kind, parameter, child_kind != "dependencies" or obj.state == "DRAFT"
                    ),
                }
            )
        groups.append(
            {
                "title": pgettext_lazy("release record", "Releases"),
                "rows": [
                    row_data("releases", row)
                    for row in api.scoped(request.user, Release).filter(items__version=obj)
                ],
                "create": "",
            }
        )
        # Its owner, creator and editors never approve it (approve_version).
        if obj.state == "DRAFT" and request.user.pk not in services.version_authors(obj):
            actions.append(("approve-version", gettext("Approve version"), False))
        if obj.state != "RETIRED" and not obj.installed_at.exists() and not obj.available_at.exists():
            actions.append(("retire", gettext("Remove version"), False))
        context["new_version_url"] = (
            reverse("management:release-version-create") + f"?origin={obj.pk}"
            if context["catalog_create_url"]
            else ""
        )
        context["new_project_url"] = (
            reverse("management:release-project-create", args=[obj.pk])
            if has_action_capability(
                request.user, services.VERSION_CAP, "update", unit_id=str(obj.unit_id or "")
            )
            and has_action_capability(request.user, "portfolio.projects.manage", "create")
            else ""
        )
        can_download = has_action_capability(
            request.user, services.VERSION_CAP, "export", unit_id=str(obj.unit_id or "")
        )
        context["download_url"] = (
            reverse("management:release-version-download", args=[obj.pk]) if obj.file and can_download else ""
        )
    elif kind == "projects":
        groups.append(
            {
                "title": gettext_lazy("Deliveries and milestones"),
                "rows": [
                    row_data("deliveries", row)
                    for row in api.scoped(request.user, ReleaseDelivery).filter(contribution=obj)
                ],
                "create": create_url("deliveries", "contribution"),
            }
        )
    elif kind == "deliveries" and not obj.accepted_at:
        actions.append(("accept-delivery", gettext("Accept delivery"), True))
    elif kind == "targets":
        context["graph"] = services.version_graph(actor=request.user, target=obj)
        context["baseline_versions"] = api.scoped(request.user, ItemVersion).filter(
            state__in=["LEGACY", "READY"]
        )

    permissions = {
        "close": (services.RELEASE_CAP, "approve"),
        "cancel": (services.RELEASE_CAP, "delete"),
        "retire": (services.VERSION_CAP, "update"),
        "approve-release": (services.RELEASE_CAP, "approve"),
        "replan": (services.RELEASE_CAP, "update"),
        "approve-version": (services.VERSION_CAP, "approve"),
        "execute": (services.EXECUTE_CAP, "execute"),
        "rollback": (services.ROLLBACK_CAP, "execute"),
        "activate": (services.EXECUTE_CAP, "execute"),
        "deactivate": (services.ROLLBACK_CAP, "execute"),
        "accept-stage": (services.RELEASE_CAP, "approve"),
        "confirm-result": (verifying_cap, "execute"),
        "accept-delivery": ("portfolio.projects.manage", "update"),
        "reassign-owner": (services.RELEASE_CAP, "reassign"),
    }
    context["actions"] = [
        row
        for row in actions
        if has_action_capability(request.user, *permissions[row[0]], unit_id=str(api.unit_of(obj) or ""))
    ]
    labels = {
        **FIELD_LABELS,
        "state": gettext("Status"),
        "approved_at": gettext("Approved at"),
        "completed_at": gettext("Done at"),
        "actual_start": gettext("Actual start"),
        "actual_end": gettext("Actual end"),
        "accepted_at": gettext("Accepted at"),
        "rollback_plan": gettext("Rollback plan"),
        "acceptance_notes": gettext("Evidence of acceptance"),
        "blocker": gettext("Pending item"),
        "unit": gettext("Unit"),
        "owner": gettext("Owner"),
        "target": gettext("Environment and public"),
        "release": pgettext("release record", "Release"),
        "version": gettext("Version"),
        "source": gettext("Source version"),
        "accepted_version": gettext("Accepted version"),
        "change": gettext("Change"),
        "executor": gettext("Executor"),
        "project": gettext("Project"),
        "task": gettext("Delivery / milestone"),
        "origin": gettext("Previous version"),
        "guiding_revision": gettext("Document review"),
        "relation": gettext("Relationship"),
        "required": gettext("Mandatory"),
        "url": gettext("Artefact link"),
        "sha256": gettext("File integrity"),
        "original_name": gettext("File"),
        "size": gettext("Size (bytes)"),
        "approved_by": gettext("Approved by"),
        "accepted_by": gettext("Accepted by"),
        "contribution": gettext("Project contribution"),
        "created_by": gettext("Created by"),
        "legacy_label": gettext("Legacy label"),
        "functional_accepted_at": gettext("Functional acceptance"),
    }
    fields = []
    for field in obj._meta.fields:
        if field.name not in serializer.Meta.fields or field.name in {
            "id",
            "secret",
            "content",
            "created_at",
            "updated_at",
        }:
            continue
        value = getattr(obj, field.name)
        if field.name == "unit" and value:
            value = str(value)  # whoever reads the record may read the name of the unit that owns it
        elif field.name == "blocker":
            value = obj.display_blocker
        elif kind == "targets" and field.name == "audience":
            value = obj.audience_label
        elif field.is_relation and value:
            if not api.scoped(request.user, field.related_model).filter(pk=value.pk).exists():
                value = gettext("No log access")
            elif field.related_model is get_user_model():
                value = display_value(field, value)
            elif field.name == "change" or field.related_model in DETAIL_KINDS:
                # Every related record with a page opens from here (R5-XCUT-01, R7-XCUT-01).
                url = (
                    reverse("management:change-detail", args=[value.pk])
                    if field.name == "change"
                    else detail_url(DETAIL_KINDS[field.related_model], value)
                )
                value = format_html('<a href="{}">{}</a>', scope_url(request, url), value)
            else:
                value = str(value)
        else:
            value = display_value(field, value)
        fields.append((labels.get(field.name, field.verbose_name), value))
    context["fields"] = fields
    editable = _can_write(request.user, model, "update", str(api.unit_of(obj) or ""))
    if kind in {"releases", "versions"}:
        editable = editable and obj.state == "DRAFT"
    elif kind == "stages":
        editable = editable and obj.release.state == "DRAFT" and not obj.actual_start
    elif kind == "dependencies":
        editable = editable and obj.source.state == "DRAFT"
    elif kind in {"projects", "targets"}:
        editable = False
    if editable:
        context["edit_url"] = (
            reverse("management:release-version-edit", args=[obj.pk])
            if kind == "versions"
            else reverse("management:release-edit", args=[kind, obj.pk])
        )
    return render(request, "management/release_detail.html", context)


OPERATION_DONE = {
    ("releases", "close"): gettext_lazy("Release closed."),
    ("releases", "cancel"): gettext_lazy("Release cancelled."),
    ("releases", "approve-release"): gettext_lazy("Release approved."),
    ("releases", "replan"): gettext_lazy("Release replanned."),
    ("releases", "reassign-owner"): gettext_lazy("Release owner reassigned."),
    ("versions", "retire"): gettext_lazy("Version removed."),
    ("versions", "approve-version"): gettext_lazy("Version approved."),
    ("stages", "execute"): gettext_lazy("Deployment requested."),
    ("stages", "rollback"): gettext_lazy("Reversion requested."),
    ("stages", "activate"): gettext_lazy("Activation requested."),
    ("stages", "deactivate"): gettext_lazy("Deactivation requested."),
    ("stages", "accept-stage"): gettext_lazy("Stage accepted."),
    ("stages", "confirm-result"): gettext_lazy("Result confirmed."),
    ("deliveries", "accept-delivery"): gettext_lazy("Delivery accepted."),
    ("targets", "confirm"): gettext_lazy("Initial status confirmed."),
}


@login_required
@require_POST
def record_action(request, kind, pk, operation):
    if kind not in RESOURCES:
        raise Http404
    obj = get_object_or_404(api.scoped(request.user, RESOURCES[kind][0]), pk=pk)
    if contextual_version := related_version(obj):
        version_context(request, contextual_version)
    allowed = {
        ("releases", "close"): (services.close_release, "release", True),
        ("releases", "cancel"): (services.cancel_release, "release", True),
        ("versions", "retire"): (services.retire_version, "version", False),
        ("releases", "approve-release"): (services.approve_release, "release", False),
        ("releases", "replan"): (services.replan_release, "release", True),
        ("versions", "approve-version"): (services.approve_version, "version", False),
        ("stages", "execute"): (services.start_execution, "stage", False),
        ("stages", "rollback"): (services.start_execution, "stage", True),
        ("stages", "activate"): (services.start_execution, "stage", True),
        ("stages", "deactivate"): (services.start_execution, "stage", True),
        ("stages", "accept-stage"): (services.accept_stage, "stage", True),
        ("stages", "confirm-result"): (resolve_execution, "stage", True),
        ("deliveries", "accept-delivery"): (services.accept_delivery, "delivery", True),
    }
    try:
        if kind == "targets" and operation == "confirm":
            services.require(request.user, services.EXECUTE_CAP, "execute", obj.unit_id)
            version_raw = request.POST.get("version") or ""
            try:
                version_pk = UUID(version_raw)
            except (TypeError, ValueError) as exc:
                raise ValidationError(gettext_lazy("Select a valid version.")) from exc
            version = get_object_or_404(api.scoped(request.user, ItemVersion), pk=version_pk)
            services.confirm_baseline(
                actor=request.user, target=obj, version=version, notes=request.POST.get("notes", "")
            )
        elif kind == "releases" and operation == "reassign-owner":
            services.require(request.user, services.RELEASE_CAP, "reassign", obj.unit_id)
            try:
                assignee = get_object_or_404(
                    get_user_model().objects.filter(is_active=True), pk=request.POST.get("assignee")
                )
            except (TypeError, ValueError) as exc:
                raise ValidationError(gettext_lazy("Select an active owner.")) from exc
            services.reassign_release_owner(
                obj, request.user, assignee, reason=request.POST.get("reason", "")
            )
        else:
            if (kind, operation) not in allowed:
                raise Http404
            fn, name, notes = allowed[(kind, operation)]
            kwargs = {"actor": request.user, name: obj}
            if notes:
                kwargs["notes"] = request.POST.get("notes", "")
            if operation == "rollback":
                kwargs["action"] = "ROLLBACK"
            elif operation in {"activate", "deactivate"}:
                kwargs["action"] = operation.upper()
            elif operation == "confirm-result":
                unit_id = str(obj.unit_id or "")
                if not (
                    has_action_capability(request.user, services.EXECUTE_CAP, "execute", unit_id=unit_id)
                    or has_action_capability(request.user, services.ROLLBACK_CAP, "execute", unit_id=unit_id)
                ):
                    raise PermissionDenied(
                        gettext("You do not have this permission in the scope of the registration.")
                    )
                # resolve_execution refuses any other result.
                kwargs["status"] = request.POST.get("result", "")
                kwargs["performed_by"] = request.POST.get("performed_by", "")
                if request.POST.get("performed_at"):
                    kwargs["performed_at"] = forms.DateTimeField().clean(request.POST["performed_at"])
            fn(**kwargs)
        done = OPERATION_DONE[kind, operation]
        if kind == "stages" and operation == "accept-stage" and obj.activation_required:
            done = gettext_lazy("Functional acceptance recorded.")
        elif kind == "stages" and operation == "execute" and obj.executor.manual:
            # No system deploys it: the one who ran it does, then confirms (R7-XCUT-02).
            done = gettext_lazy("Stage started: deploy it and confirm the result.")
        messages.success(request, done)
    except ValidationError as exc:
        messages.error(request, _linked_errors(exc))
    return redirect(detail_url(kind, obj))


def _linked_errors(exc):
    """The refusal, linking each blocker that names its record (a conflicting change or stage)."""
    if not hasattr(exc, "error_list"):
        return " ".join(exc.messages)
    return format_html_join(
        " ",
        "{}{}",
        (
            (
                error.message % error.params if error.params else error.message,
                format_html(' <a href="{}">{}</a>', error.message.url, gettext("Open record"))
                if getattr(error.message, "url", None)
                else "",
            )
            for error in exc.error_list
        ),
    )


@login_required
def version_download(request, pk):
    version = get_object_or_404(api.scoped(request.user, ItemVersion), pk=pk)
    services.require_version(request.user, version, "export")
    version_context(request, version)
    if not version.file:
        raise Http404

    from governance.services.artifacts import verified_artifact

    try:
        snapshot = verified_artifact(version, actor=request.user, request=request)
    except ValidationError:
        return HttpResponse("Artifact integrity verification failed.", status=409)
    response = FileResponse(
        snapshot,
        as_attachment=True,
        filename=version.original_name or Path(version.file.name).name or "artifact",
        content_type="application/octet-stream",
    )
    response["X-Content-Type-Options"] = "nosniff"
    response["Cache-Control"] = "private, no-store"
    return response


@login_required
def project_create(request, pk):
    from work.forms import ProjectForm
    from work.services import create_project

    version = get_object_or_404(api.scoped(request.user, ItemVersion), pk=pk)
    services.require_version(request.user, version, "update")
    if not has_action_capability(request.user, "portfolio.projects.manage", "create"):
        raise PermissionDenied
    catalog_context = version_context(request, version)
    form = ProjectForm(request.POST or None, actor=request.user)
    if request.method == "POST" and form.is_valid():
        try:
            with transaction.atomic():
                services.require_version(request.user, version, "update")
                project = create_project(actor=request.user, **form.cleaned_data)
                from work.catalog_links import link_version

                link_version(actor=request.user, version=version, project=project)
            return redirect("management:project-detail", pk=project.pk)
        except ValidationError as exc:
            if hasattr(exc, "message_dict"):
                for field, errors in exc.message_dict.items():
                    form.add_error(field if field in form.fields else None, errors)
            else:
                form.add_error(None, exc)
    return render(
        request,
        "management/form.html",
        {
            "title": format_lazy(gettext_lazy("New project · {value0}"), value0=f"{version}"),
            "form": form,
            "cancel_url": detail_url("versions", version),
            **catalog_context,
        },
    )
