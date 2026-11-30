"""Accessible table and form workspace for the institutional architecture repository."""

import io
from datetime import timedelta

from django import forms
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.db.models import Q
from django.http import Http404, HttpResponse, HttpResponseBadRequest, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme
from django.utils.translation import gettext as _
from django.utils.translation import ngettext

from core.forms import person_label
from core.list_filters import (
    PAGE_SIZE,
    choice_filter,
    filter_options,
    filter_values,
    list_filter_context,
    search_filter,
)
from core.localization import display_value
from core.models import OrganizationUnit
from core.module_access import ModuleDisabled, availability_for_request, current_availability
from core.navigation import navigation_read_required
from core.permissions import has_action_capability
from core.spreadsheets import safe_csv_writer
from core.unit_scope import scope_url
from governance import models as m
from governance.forms import StyledModelForm
from governance.planning_value_views import CommandForm
from governance.services import architecture as service


def resource(kind):
    if kind not in service.RESOURCES:
        raise Http404
    return service.RESOURCES[kind]


def url(kind="elements", pk=None):
    return (
        reverse("management:architecture-detail", args=[kind, pk])
        if pk
        else reverse("management:architecture-list", args=[kind])
    )


def check_read(actor):
    service.require_module()
    if not (
        has_action_capability(actor, service.CAP, "read")
        or has_action_capability(actor, service.REVIEW, "read")
    ):
        raise PermissionDenied


def action_units(actor, action):
    cap = service.REVIEW if action == "review" else service.CAP
    units = service.related(actor, OrganizationUnit)
    return units.filter(
        pk__in=[unit.pk for unit in units if has_action_capability(actor, cap, action, unit_id=str(unit.pk))]
    )


def field_label(field):
    # Default Django field names are lowercase and are not lazy translations.
    labels = {
        "unit": _("Unit"),
        "owner": _("Owner"),
        "visibility": _("Visibility"),
        "kind": _("Relationship")
        if field.model is m.ArchitectureRelation
        else _("Type")
        if field.model is m.ArchitectureTransition
        else _("Domain"),
        "parent": _("Parent architecture element"),
        "guiding_revision": _("Guiding document revision"),
        "source": _("Origin"),
        "target": _("Destination"),
        "code": _("Code"),
        "beneficiaries": _("Beneficiaries"),
        "inputs": _("Inputs"),
        "outputs": _("Outputs"),
        "next_review": _("Next review"),
        "capability": _("Organizational capability"),
        "resource": _("Catalog resource"),
        "value_stream": _("Value stream"),
        "decision": _("Decision"),
        "objectives": _("Objectives"),
        "state": _("Status"),
        "scenario": _("Target scenario"),
        "baseline": _("Architecture baseline"),
        "plan_revision": _("Plan revision"),
        "element": _("Architecture element"),
        "action": _("Planning action"),
        "addressed_gaps": _("Addressed gaps"),
        "release_stage": _("Accepted release stage"),
        "change": _("Implemented change"),
    }
    return labels.get(field.name, _(field.verbose_name))


CANONICAL_LINK_BY_KIND = {
    "CAPABILITY": "capability",
    "RESOURCE": "resource",
    "VALUE_STREAM": "value_stream",
    "PRINCIPLE": "guiding_revision",
    "DECISION": "decision",
}
ALL_CANONICAL_LINK_FIELDS = ("capability", "resource", "value_stream", "guiding_revision", "decision")
CONTEXT_IO_KINDS = {"CAPABILITY", "PROCESS", "PUBLIC_SERVICE", "VALUE_STREAM", "DATA", "INTERFACE"}
RESOURCE_CATALOG_MODULES = ("services", "products", "applications", "configuration-items", "processes")


def _available_element_kinds(availability):
    resource_enabled = any(availability.enabled(key) for key in RESOURCE_CATALOG_MODULES)
    allowed = []
    for value, label in m.ArchitectureElement.Kind.choices:
        if value == m.ArchitectureElement.Kind.RESOURCE and not resource_enabled:
            continue
        if value == m.ArchitectureElement.Kind.VALUE_STREAM and not availability.enabled("planning-demands"):
            continue
        if value == m.ArchitectureElement.Kind.DECISION and not availability.enabled("decisions"):
            continue
        if value == m.ArchitectureElement.Kind.PRINCIPLE and not availability.enabled("guiding_documents"):
            continue
        allowed.append((value, label))
    return allowed


def _available_relation_kinds(availability, *, include_kind: str = ""):
    enabled_kinds = {value for value, _ in _available_element_kinds(availability)}
    service_resources_enabled = any(availability.enabled(k) for k in ("services", "products", "applications"))
    processes_enabled = availability.enabled("processes")
    allowed = []
    for value, label in m.ArchitectureRelation._meta.get_field("kind").choices:
        if value == include_kind:
            allowed.append((value, label))
            continue
        pair = m.ArchitectureRelation.ALLOWED_ENDPOINTS.get(value)
        if not pair or not (pair[0] & enabled_kinds) or not (pair[1] & enabled_kinds):
            continue
        if value == "SUPPORTED_BY" and not service_resources_enabled:
            continue
        if value == "ALIGNED_WITH" and not processes_enabled:
            continue
        allowed.append((value, label))
    return allowed


def record_form(model, actor, *args, element_kind=None, availability=None, **kwargs):
    availability = availability or current_availability()
    model_fields = service.editable_fields(model)
    instance = kwargs.get("instance")
    active_kind = None
    if model is m.ArchitectureElement:
        if instance is not None and not instance._state.adding:
            active_kind = instance.kind
        elif element_kind in m.ArchitectureElement.Kind.values:
            active_kind = element_kind
        if active_kind:
            keep_link = CANONICAL_LINK_BY_KIND.get(active_kind)
            drop = {f for f in ALL_CANONICAL_LINK_FIELDS if f != keep_link}
            if active_kind not in {"CAPABILITY", "PROCESS"}:
                drop.add("parent")
            if active_kind != "DATA":
                drop.add("classification")
            if active_kind not in {"DATA", "PUBLIC_SERVICE"}:
                drop.add("authoritative_source")
            if active_kind not in CONTEXT_IO_KINDS:
                drop.update({"beneficiaries", "inputs", "outputs"})
            model_fields = [name for name in model_fields if name not in drop]
        else:
            existing = instance is not None and not instance._state.adding
            resource_enabled = any(availability.enabled(key) for key in RESOURCE_CATALOG_MODULES)
            drop = set()
            if not resource_enabled and not getattr(instance, "resource_id", None):
                drop.add("resource")
            if not availability.enabled("planning-demands") and not getattr(instance, "value_stream_id", None):
                drop.add("value_stream")
            if not availability.enabled("decisions") and not getattr(instance, "decision_id", None):
                drop.add("decision")
            if not availability.enabled("guiding_documents") and not getattr(
                instance, "guiding_revision_id", None
            ):
                drop.add("guiding_revision")
            if not availability.enabled("planning-objectives") and (
                not existing or not instance.objectives.exists()
            ):
                drop.add("objectives")
            model_fields = [name for name in model_fields if name not in drop]
        if active_kind and not availability.enabled("planning-objectives"):
            existing = instance is not None and not instance._state.adding
            if not existing or not instance.objectives.exists():
                model_fields = [name for name in model_fields if name != "objectives"]
    if model is m.ArchitectureTransition:
        model_fields = [name for name in model_fields if name != "target_attributes"]
    form_class = forms.modelform_factory(model, form=StyledModelForm, fields=model_fields)
    form = form_class(*args, **kwargs)
    for name, field in form.fields.items():
        field.label = field_label(model._meta.get_field(name))
        if hasattr(field, "queryset"):
            field.queryset = service.related(actor, field.queryset.model)
    if "unit" in form.fields:
        form.fields["unit"].queryset = action_units(
            actor, "create" if form.instance._state.adding else "update"
        )
    if "description" in form.fields:
        form.fields["description"].label = _("Purpose and scope")
    if model is m.ArchitectureRelation and "kind" in form.fields:
        include_kind = "" if form.instance._state.adding else form.instance.kind
        form.fields["kind"].choices = _available_relation_kinds(availability, include_kind=include_kind)
    if model is m.ArchitectureTransition and "addressed_gaps" in form.fields:
        form.fields["addressed_gaps"].queryset = service.visible(actor, m.ArchitectureElement).filter(
            kind=m.ArchitectureElement.Kind.GAP
        )
    for name in ("kind", "parent", "visibility"):
        if name in form.fields:
            form.fields[name].help_text = ""
            form.fields[name].description = ""
    if model is m.ArchitectureElement:
        if form.instance._state.adding and "kind" in form.fields:
            form.fields["kind"].choices = _available_element_kinds(availability)
        if active_kind:
            form.fields["kind"].initial = active_kind
            if form.instance._state.adding:
                form.fields["kind"].widget = forms.HiddenInput()
            else:
                form.fields["kind"].disabled = True
            keep_link = CANONICAL_LINK_BY_KIND.get(active_kind)
            if keep_link and keep_link in form.fields:
                form.fields[keep_link].required = True
            if active_kind == "DATA":
                form.fields["classification"].required = True
                form.fields["authoritative_source"].required = True
            if active_kind == "PUBLIC_SERVICE":
                form.fields["authoritative_source"].required = True
                form.fields["authoritative_source"].label = _("Service Charter URL")
            primary_fields = ["unit", "owner", "title", "visibility", "kind"]
            if keep_link and keep_link in form.fields:
                primary_fields.append(keep_link)
            primary_fields.extend(["code", "description"])
            if "classification" in form.fields:
                primary_fields.append("classification")
            if "authoritative_source" in form.fields:
                primary_fields.append("authoritative_source")
            primary_fields.extend(["source_evidence", "next_review"])
            context_fields = [
                name
                for name in ("beneficiaries", "inputs", "outputs", "parent", "objectives")
                if name in form.fields
            ]
            form.layout_sections = [
                {"title": _("Identity and evidence"), "fields": primary_fields},
                *(
                    [{"title": _("Business context"), "fields": context_fields, "secondary": True}]
                    if context_fields
                    else []
                ),
            ]
        else:
            form.layout_sections = [
                {
                    "title": _("Identity and evidence"),
                    "fields": [
                        "unit",
                        "owner",
                        "title",
                        "visibility",
                        "kind",
                        "code",
                        "description",
                        "source_evidence",
                        "next_review",
                    ],
                },
                {
                    "title": _("Business context"),
                    "fields": ["beneficiaries", "inputs", "outputs", "parent", "objectives"],
                    "secondary": True,
                },
                {
                    "title": _("Data governance"),
                    "fields": ["classification", "authoritative_source"],
                    "secondary": True,
                },
                {
                    "title": _("Canonical links"),
                    "fields": ["capability", "resource", "value_stream", "guiding_revision", "decision"],
                    "secondary": True,
                },
            ]
    if model is m.ArchitectureTransition:
        target_fields = []
        for name in (
            "title",
            "description",
            "beneficiaries",
            "inputs",
            "outputs",
            "classification",
            "authoritative_source",
        ):
            label = field_label(m.ArchitectureElement._meta.get_field(name))
            form.fields[f"change_{name}"] = forms.BooleanField(
                label=_("Change: %(field)s") % {"field": label},
                required=False,
                initial=name in form.instance.target_attributes,
                widget=forms.CheckboxInput(attrs={"class": "ui-choice"}),
            )
            form.fields[f"future_{name}"] = forms.CharField(
                label=label,
                required=False,
                initial=form.instance.target_attributes.get(name, ""),
                widget=forms.Textarea(attrs={"rows": 2, "class": "ui-input"}),
            )
            target_fields.extend([f"change_{name}", f"future_{name}"])
        form.layout_sections = [
            {"title": _("Transition and acceptance"), "fields": model_fields},
            {"title": _("Proposed changes to the element"), "fields": target_fields, "secondary": True},
        ]
    return form


@navigation_read_required("architecture")
def workspace(request, kind="elements"):
    service.require_module()
    model, title = resource(kind)
    rows = service.visible(request.user, model)
    if kind == "elements":
        rows = rows.select_related("unit", "owner", "resource")
    elif kind == "relations":
        rows = rows.select_related("unit", "owner", "source", "target")
    elif kind == "snapshots":
        rows = rows.select_related("unit", "owner", "captured_by")
    elif kind == "scenarios":
        rows = rows.select_related("unit", "owner", "plan_revision__plan__cycle", "baseline")
    elif kind == "transitions":
        rows = rows.select_related("unit", "owner", "scenario__plan_revision", "element", "action")
    query = request.GET.get("q", "").strip()
    if query:
        if kind == "elements":
            rows = rows.filter(Q(title__icontains=query) | Q(code__icontains=query))
        else:
            rows = rows.filter(title__icontains=query)
    layer_values = (
        filter_values(request.GET, "layer", allowed=m.ArchitectureLayer.values) if kind == "elements" else []
    )
    domain_values = (
        filter_values(request.GET, "domain", allowed=m.ArchitectureElement.Kind.values)
        if kind == "elements"
        else []
    )
    pending = request.GET.get("pending", "") if kind in {"elements", "relations"} else ""
    realized = request.GET.get("realized", "") if kind == "transitions" else ""
    today = timezone.localdate()
    if layer_values:
        rows = filter_options(
            rows, request.GET, "layer", "", service.filter_by_layer, allowed=m.ArchitectureLayer.values
        )
    if domain_values:
        rows = rows.filter(kind__in=domain_values)
    pending_choices = [("1", _("Pending verification or reconciliation"))]
    if kind == "elements":
        pending_choices += [("active", _("Active elements")), ("overdue", _("Review overdue"))]
    if pending == "1":
        active_rows = service.with_definitions(rows.exclude(state="RETIRED"))
        rows = rows.filter(pk__in=[row.pk for row in active_rows if not service.is_current(row)])
    elif kind == "elements" and pending == "active":
        rows = rows.exclude(state="RETIRED")
    elif kind == "elements" and pending == "overdue":
        rows = rows.exclude(state="RETIRED").filter(next_review__lt=today)
    else:
        pending = ""
    if realized == "1":
        rows = rows.filter(realized_at__isnull=False)
    elif realized == "0":
        rows = rows.filter(realized_at__isnull=True)
    elif realized == "approved":
        rows = rows.filter(scenario__plan_revision__state="APPROVED", realized_at__isnull=True)
    else:
        realized = ""
    availability = availability_for_request(request)
    layers = m.ArchitectureLayer.choices
    domains = _available_element_kinds(availability)
    if domain_values:
        domain_set = {value for value, _ in domains}
        domains = list(domains) + [
            (value, label)
            for value, label in m.ArchitectureElement.Kind.choices
            if value in domain_values and value not in domain_set
        ]
    realized_choices = [
        ("0", _("Pending realization")),
        ("1", _("Realized")),
        ("approved", _("Approved and pending realization")),
    ]
    page = Paginator(rows, PAGE_SIZE).get_page(request.GET.get("page"))
    if kind == "elements":
        for row in page.object_list:
            row.review_overdue = row.state != "RETIRED" and row.next_review < today
    elif kind == "snapshots":
        for row in page.object_list:
            content = row.content or {}
            row.element_count = len(content.get("elements", [])) if "elements" in content else 1
            row.relation_count = len(content.get("relations", []))
            row.is_baseline = "elements" in content
    elif kind == "scenarios":
        visible_transitions = list(
            service.visible(request.user, m.ArchitectureTransition).filter(
                scenario_id__in=[row.pk for row in page.object_list]
            )
        )
        for row in page.object_list:
            sc_transitions = [t for t in visible_transitions if t.scenario_id == row.pk]
            row.total_transitions = len(sc_transitions)
            row.realized_transitions = sum(1 for t in sc_transitions if t.realized_at)
    review_units = action_units(request.user, "review")
    can_review = review_units.exists()
    review_unit_ids = set(review_units.values_list("pk", flat=True)) if can_review else set()
    if kind in {"elements", "relations"}:
        for row in page.object_list:
            row.can_bulk_verify = row.state != "RETIRED" and row.unit_id in review_unit_ids
    can_create_unit = action_units(request.user, "create").exists()
    planning_disabled = kind in {"scenarios", "transitions"} and not availability.enabled("planning-cycles")
    return render(
        request,
        "management/architecture_list.html",
        {
            "title": title,
            "kind": kind,
            "query": query,
            "resources": service.RESOURCES,
            "page_obj": page,
            "health": service.architecture_health(request.user) if kind == "elements" else None,
            "disabled_dependency_notice": (
                _("Target scenarios and architecture transitions require the IT planning module.")
                if planning_disabled
                else ""
            ),
            **list_filter_context(
                clear_url=reverse("management:architecture-list", args=[kind]),
                total=page.paginator.count,
                filter_id="architecture-filters",
                controls=[
                    search_filter("q", _("Search"), query),
                    *(
                        [choice_filter("layer", _("TOGAF layer"), layer_values, layers)]
                        if kind == "elements"
                        else []
                    ),
                    *(
                        [choice_filter("domain", _("Domain"), domain_values, domains)]
                        if kind == "elements"
                        else []
                    ),
                    *(
                        [choice_filter("pending", _("Status"), pending, pending_choices, multiple=False)]
                        if kind in {"elements", "relations"}
                        else []
                    ),
                    *(
                        [
                            choice_filter(
                                "realized", _("Realization"), realized, realized_choices, multiple=False
                            )
                        ]
                        if kind == "transitions"
                        else []
                    ),
                ],
                active_labels=[
                    _("search: “{value0}”").format(value0=query) if query else None,
                    *(dict(layers).get(value) for value in layer_values),
                    *(dict(domains).get(value) for value in domain_values),
                    dict(pending_choices).get(pending),
                    dict(realized_choices).get(realized),
                ],
            ),
            "can_create": kind != "snapshots" and can_create_unit and not planning_disabled,
            "can_sync": kind == "elements" and can_create_unit,
            "can_verify_bulk": kind in {"elements", "relations"} and can_review,
            "can_read": has_action_capability(request.user, service.CAP, "read")
            or has_action_capability(request.user, service.REVIEW, "read"),
            "can_capture": can_review,
            "can_import": action_units(request.user, "import").exists(),
            "can_export": service.can_export(request.user),
        },
    )


@login_required
def edit(request, kind, pk=None):
    check_read(request.user)
    model, title = resource(kind)
    if kind == "snapshots":
        raise Http404
    if pk:
        item = get_object_or_404(service.visible(request.user, model), pk=pk)
        service.require(request.user, item)
        if getattr(item, "state", None) == "RETIRED":
            raise PermissionDenied(_("A retired architecture record cannot be edited."))
    else:
        availability = availability_for_request(request)
        if kind in {"scenarios", "transitions"} and not availability.enabled("planning-cycles"):
            raise ModuleDisabled(_("This module has been disabled by the administrator."))
        if not action_units(request.user, "create").exists():
            raise PermissionDenied
        item = model(owner=request.user)
    availability = availability_for_request(request)
    allowed_element_kinds = _available_element_kinds(availability) if model is m.ArchitectureElement else []
    allowed_element_kind_values = {value for value, _ in allowed_element_kinds}
    selected_kind = None
    if model is m.ArchitectureElement and not pk:
        candidate = (request.POST.get("kind") or request.GET.get("kind") or "").strip()
        if candidate in allowed_element_kind_values:
            selected_kind = candidate
    form = record_form(
        model,
        request.user,
        request.POST or None,
        instance=item,
        element_kind=selected_kind,
        availability=availability,
    )
    # A solution assessment links here to create its target scenario and expects to come back.
    back = request.GET.get("next", "")
    if not url_has_allowed_host_and_scheme(back, {request.get_host()}, require_https=request.is_secure()):
        back = ""
    if not pk:
        for name in ("plan_revision", "unit", "scenario", "element"):
            if name in form.fields and request.GET.get(name):
                form.initial[name] = request.GET[name]
    if request.method == "POST" and form.is_valid():
        try:
            values = form.cleaned_data.copy()
            if model is m.ArchitectureElement and pk:
                values.pop("kind", None)
            if model is m.ArchitectureTransition:
                values["target_attributes"] = {}
                for name in list(values):
                    if name.startswith("change_"):
                        field = name.removeprefix("change_")
                        enabled = values.pop(name)
                        target = values.pop(f"future_{field}")
                        if enabled:
                            values["target_attributes"][field] = target
            item = service.save_record(request.user, item, values)
        except ValidationError as exc:
            form.add_error(None, exc)
        else:
            if kind == "scenarios" and not pk:
                messages.success(request, _("Scenario saved."))
                # The assessment that asked for it comes back with it chosen (R3-PLAN-10).
                if back:
                    back += ("&" if "?" in back else "?") + f"scenario={item.pk}"
            else:
                messages.success(request, _("Architecture record saved."))
            return redirect(back or url(kind, item.pk))
    heading_choice = None
    if model is m.ArchitectureElement and not pk:
        heading_choice = {
            "name": "kind",
            "label": _("Domain"),
            "value": selected_kind or "",
            "choices": allowed_element_kinds,
        }
    return render(
        request,
        "management/form.html",
        {
            "title": title,
            "form": form,
            "item": item,
            "kind": kind,
            "heading_choice": heading_choice,
            "cancel_url": back or url(kind, pk),
        },
    )


def _architecture_next_action(kind, item, *, current=None, can_verify=False, can_realize=False):
    if kind in {"elements", "relations"}:
        steps = (_("Draft / Unverified"), _("Verified and current"), _("Retired"))
        if getattr(item, "state", "") == "RETIRED":
            return ({"action": _("Architecture record retired"), "responsible": "", "step": 4}, steps)
        responsible = person_label(item.owner) if getattr(item, "owner_id", None) else ""
        if current is False:
            payload = {
                "action": _("Verify this record so the confirmed baseline reflects the latest update"),
                "responsible": responsible,
                "step": 1,
                "can_act": can_verify,
            }
            if can_verify:
                payload["action_label"] = _("Verify realized architecture")
                payload["action_url"] = reverse(
                    "management:architecture-command", args=[kind, item.pk, "verify"]
                )
            return payload, steps
        return (
            {
                "action": _("Verified in current architecture; review periodically by the next review date"),
                "responsible": responsible,
                "step": 2,
                "deadline": getattr(item, "next_review", None),
            },
            steps,
        )
    if kind == "transitions":
        steps = (_("Scenario approval"), _("Change / Release execution"), _("Transition realized"))
        responsible = person_label(item.owner) if getattr(item, "owner_id", None) else ""
        if item.realized_at:
            return (
                {
                    "action": _("Transition confirmed in the current architecture"),
                    "responsible": "",
                    "step": 4,
                },
                steps,
            )
        if item.scenario.plan_revision.state != "APPROVED":
            return (
                {
                    "action": _("Approve the planning revision with this target scenario before realization"),
                    "responsible": responsible,
                    "step": 1,
                    "can_act": False,
                },
                steps,
            )
        payload = {
            "action": (
                _("Confirm transition acceptance after an accepted release stage or implemented change")
                if item.element.kind in {"RESOURCE", "INTERFACE"}
                else _("Confirm transition acceptance with execution evidence")
            ),
            "responsible": responsible,
            "step": 2,
            "can_act": can_realize,
        }
        if can_realize:
            payload["action_label"] = _("Confirm transition acceptance")
            payload["action_url"] = reverse(
                "management:architecture-command", args=["transitions", item.pk, "realize"]
            )
        return payload, steps
    return None, ()


@login_required
def detail(request, kind, pk):
    check_read(request.user)
    model, title = resource(kind)
    item = get_object_or_404(service.visible(request.user, model), pk=pk)
    fields = []
    for name in service.editable_fields(model):
        field = model._meta.get_field(name)
        value = getattr(item, name)
        if field.is_relation:
            allowed = service.readable_related(request.user, field.related_model)
            if field.many_to_many:
                visible = ", ".join(str(row) for row in value.filter(pk__in=allowed))
                value = visible or (
                    _("Outside your access scope") if value.exists() else _("No link recorded")
                )
            elif value is None:
                value = _("No link recorded")
            elif allowed.filter(pk=value.pk).exists():
                value = str(display_value(field, value))
            else:
                value = _("Outside your access scope")
        else:
            value = display_value(field, value)
        fields.append((field_label(field), value))
    current = service.is_current(item) if kind in {"elements", "relations"} else None
    can_edit = (
        kind != "snapshots"
        and getattr(item, "state", None) != "RETIRED"
        and has_action_capability(request.user, service.CAP, "update", unit_id=str(item.unit_id))
    )
    can_delete = service.can_delete_draft(request.user, item)
    can_verify = (
        kind in {"elements", "relations"}
        and item.state != "RETIRED"
        and has_action_capability(request.user, service.REVIEW, "review", unit_id=str(item.unit_id))
    )
    can_retire_element = kind == "elements" and service.can_retire_element(request.user, item)
    can_realize = (
        kind == "transitions"
        and not item.realized_at
        and has_action_capability(request.user, service.REVIEW, "review", unit_id=str(item.unit_id))
    )
    next_action, workflow_steps = _architecture_next_action(
        kind, item, current=current, can_verify=can_verify, can_realize=can_realize
    )
    scenario_transitions = (
        list(
            service.visible(request.user, m.ArchitectureTransition)
            .filter(scenario=item)
            .select_related("element", "action")
            .prefetch_related("addressed_gaps")
        )
        if kind == "scenarios"
        else []
    )
    visible_element_ids = (
        set(service.visible(request.user, m.ArchitectureElement).values_list("pk", flat=True))
        if kind == "scenarios"
        else set()
    )
    comparison = [
        {
            "transition": row,
            "addressed_gaps": [gap for gap in row.addressed_gaps.all() if gap.pk in visible_element_ids],
            "current": next(
                (
                    e.get("definition", {})
                    for e in item.baseline.content.get("elements", [])
                    if e["id"] == str(row.element_id)
                ),
                {},
            ),
        }
        for row in scenario_transitions
    ]
    scenario_progress = None
    if kind == "scenarios":
        total = len(scenario_transitions)
        realized_count = sum(1 for row in scenario_transitions if row.realized_at)
        scenario_progress = {
            "total": total,
            "realized": realized_count,
            "percent": round((realized_count / total) * 100) if total else 0,
            "can_add_transition": item.plan_revision.state in {"DRAFT", "RETURNED"}
            and has_action_capability(request.user, service.CAP, "create", unit_id=str(item.unit_id)),
        }
    gap_context = None
    if kind == "elements" and item.kind == m.ArchitectureElement.Kind.GAP:
        gap_context = {
            "affected": list(
                service.visible(request.user, m.ArchitectureRelation)
                .filter(source=item, kind="AFFECTS")
                .select_related("target")
            ),
            "transitions": list(
                service.visible(request.user, m.ArchitectureTransition)
                .filter(addressed_gaps=item)
                .select_related("scenario", "element")
            ),
        }
    return render(
        request,
        "management/architecture_detail.html",
        {
            "title": str(item),
            "item": item,
            "kind": kind,
            "fields": fields,
            "current": current,
            "impact": service.impact(request.user, item) if kind == "elements" else None,
            "snapshot": item.content if kind == "snapshots" else None,
            "comparison": comparison,
            "scenario_progress": scenario_progress,
            "gap_context": gap_context,
            "can_edit": can_edit,
            "can_delete": can_delete,
            "can_verify": can_verify,
            "can_retire_element": can_retire_element,
            "can_realize": can_realize,
            "next_action": next_action,
            "workflow_steps": workflow_steps,
        },
    )


@login_required
def delete_record(request, kind, pk):
    check_read(request.user)
    model, _title = resource(kind)
    if kind == "snapshots":
        raise Http404
    item = get_object_or_404(service.visible(request.user, model), pk=pk)
    if not service.can_delete_draft(request.user, item):
        raise PermissionDenied
    if request.method == "POST":
        try:
            service.delete_draft(request.user, item, request.POST.get("reason", ""))
        except ValidationError as exc:
            messages.error(request, " ".join(exc.messages))
            return redirect(url(kind, item.pk))
        messages.success(request, _("Draft architecture record deleted."))
        return redirect(url(kind))
    return render(
        request,
        "management/confirm_action.html",
        {
            "title": _("Delete draft"),
            "description": str(item),
            "warning": _(
                "This permanently removes this unverified draft record. Verified or referenced records cannot be deleted."
            ),
            "submit_label": _("Delete draft"),
            "cancel_url": url(kind, item.pk),
            "item": item,
        },
    )


@login_required
def bulk_verify_view(request, kind):
    check_read(request.user)
    if kind not in {"elements", "relations"}:
        raise Http404
    model, _title = resource(kind)
    review_units = action_units(request.user, "review")
    if not review_units.exists():
        raise PermissionDenied
    selected_ids = request.POST.getlist("ids") if request.method == "POST" else request.GET.getlist("ids")
    if not selected_ids:
        messages.warning(request, _("Select at least one record to verify."))
        return redirect(url(kind))
    uuid_field = forms.UUIDField()
    try:
        selection = list(dict.fromkeys(uuid_field.clean(pk) for pk in selected_ids))
    except ValidationError as exc:
        return HttpResponseBadRequest(" ".join(exc.messages), content_type="text/plain")
    selected_records = list(
        service.visible(request.user, model).filter(pk__in=selection).order_by("title", "pk")
    )
    if len(selected_records) != len(selection):
        messages.warning(request, _("Some selected records are unavailable. Select the records again."))
        return redirect(url(kind))
    review_unit_ids = set(review_units.values_list("pk", flat=True))
    if any(record.unit_id not in review_unit_ids for record in selected_records):
        raise PermissionDenied

    class BulkVerifyForm(CommandForm):
        evidence = forms.CharField(
            label=_("Shared verification evidence"), widget=forms.Textarea(attrs={"rows": 3})
        )

    form = BulkVerifyForm(request.POST if request.POST.get("confirm") else None)
    if request.method == "POST" and request.POST.get("confirm") and form.is_valid():
        try:
            verified = service.bulk_verify(
                request.user,
                model,
                selection,
                form.cleaned_data["evidence"],
            )
        except ValidationError as exc:
            form.add_error(None, exc)
        else:
            count = len(verified)
            messages.success(
                request,
                ngettext(
                    "%(count)d architecture record verified.",
                    "%(count)d architecture records verified.",
                    count,
                )
                % {"count": count},
            )
            return redirect(url(kind))
    return render(
        request,
        "management/architecture_bulk_verify.html",
        {
            "title": _("Bulk verify"),
            "kind": kind,
            "form": form,
            "records": selected_records,
            "cancel_url": url(kind),
        },
    )


@login_required
def sync_catalog(request):
    check_read(request.user)
    units = action_units(request.user, "create")
    if not units.exists():
        raise PermissionDenied
    try:
        unit_id = forms.UUIDField(required=False).clean(request.POST.get("unit") or request.GET.get("unit"))
    except ValidationError as exc:
        return HttpResponseBadRequest(" ".join(exc.messages), content_type="text/plain")
    selected_unit = units.filter(pk=unit_id).first() if unit_id else units.first()
    if unit_id and selected_unit is None:
        raise PermissionDenied
    candidates = service.catalog_sync_candidates(request.user, selected_unit) if selected_unit else []
    default_review = (timezone.localdate() + timedelta(days=180)).isoformat()
    next_review_raw = request.POST.get("next_review") or default_review
    errors = []
    if request.method == "POST" and request.POST.get("confirm"):
        selected_keys = request.POST.getlist("items")
        try:
            parsed_review = forms.DateField().clean(next_review_raw)
            created = service.sync_from_catalog(
                request.user, selected_unit, selected_keys, next_review=parsed_review
            )
        except ValidationError as exc:
            errors = exc.messages
        else:
            count = len(created)
            messages.success(
                request,
                ngettext(
                    "%(count)d element imported from the institutional catalogs as draft.",
                    "%(count)d elements imported from the institutional catalogs as drafts.",
                    count,
                )
                % {"count": count},
            )
            return redirect(url("elements"))
    grouped = []
    for layer in m.ArchitectureLayer.values:
        items = [row for row in candidates if row["layer"] == layer]
        if items:
            grouped.append({"layer": layer, "label": m.ArchitectureLayer(layer).label, "items": items})
    return render(
        request,
        "management/architecture_sync.html",
        {
            "title": _("Import from catalogs"),
            "units": units,
            "selected_unit": selected_unit,
            "grouped_candidates": grouped,
            "candidate_total": len(candidates),
            "next_review": next_review_raw,
            "errors": errors,
            "cancel_url": url("elements"),
        },
    )


@login_required
def command(request, operation, kind="elements", pk=None):
    check_read(request.user)
    model = resource(kind)[0]
    supported = {
        ("verify", "elements"),
        ("verify", "relations"),
        ("retire", "elements"),
        ("retire", "relations"),
        ("realize", "transitions"),
    }
    if operation in {"verify", "realize", "retire"}:
        if (operation, kind) not in supported or not pk:
            raise Http404
    elif operation == "capture":
        if kind != "elements" or pk is not None:
            raise Http404
    else:
        raise Http404
    item = get_object_or_404(service.visible(request.user, model), pk=pk) if pk else None
    fields = {}
    if operation in {"verify", "realize", "retire"}:
        service.require(request.user, item, "review")
        fields["evidence"] = forms.CharField(
            label=_("Acceptance or verification evidence"), widget=forms.Textarea
        )
        if operation == "realize":
            fields["stage"] = forms.ModelChoiceField(
                label=_("Accepted release stage"),
                queryset=service.related(request.user, m.ReleaseStage).filter(state="ACCEPTED"),
                required=False,
            )
            fields["change"] = forms.ModelChoiceField(
                label=_("Implemented change"),
                queryset=service.related(request.user, m.ChangeAssessment).filter(status="IMPLEMENTED"),
                required=False,
            )
    else:
        units = action_units(request.user, "review")
        if not units.exists():
            raise PermissionDenied
        fields["unit"] = forms.ModelChoiceField(label=_("Unit"), queryset=units)
        fields["title"] = forms.CharField(label=_("Baseline title"))
    form = type("ArchitectureCommand", (CommandForm,), fields)(request.POST or None)
    if request.method == "POST" and form.is_valid():
        try:
            if operation == "capture":
                result = service.capture(request.user, **form.cleaned_data)
                return redirect(url("snapshots", result.pk))
            if operation == "verify" and kind in {"elements", "relations"}:
                service.verify(request.user, item, **form.cleaned_data)
            elif operation == "retire" and kind == "elements":
                service.retire_element(request.user, item, **form.cleaned_data)
            elif operation == "retire" and kind == "relations":
                service.retire_relation(request.user, item, **form.cleaned_data)
            elif operation == "realize" and kind == "transitions":
                service.realize(request.user, item, **form.cleaned_data)
            else:
                raise Http404
        except ValidationError as exc:
            form.add_error(None, exc)
        else:
            messages.success(request, _("Architecture evidence recorded."))
            return redirect(url(kind, pk))
    return render(
        request,
        "management/form.html",
        {
            "form": form,
            "title": _("Record architecture evidence"),
            "item": item,
            "kind": kind,
            "cancel_url": url("snapshots" if operation == "capture" else kind, pk),
        },
    )


@login_required
def export(request):
    check_read(request.user)
    rows = service.visible(request.user, m.ArchitectureElement)
    if not service.can_export(request.user):
        raise PermissionDenied
    if request.GET.get("format") == "csv":
        output = io.StringIO()
        writer = safe_csv_writer(output)
        writer.writerow(["id", "code", "kind", "title", "state", "verified_at", "next_review"])
        for row in rows:
            writer.writerow(
                [
                    str(row.pk),
                    row.code,
                    row.kind,
                    row.title,
                    row.state,
                    row.verified_at or "",
                    row.next_review,
                ]
            )
        result = HttpResponse(output.getvalue(), content_type="text/csv; charset=utf-8")
        result["Content-Disposition"] = 'attachment; filename="architecture.csv"'
        result["X-Content-Type-Options"] = "nosniff"
        result["Cache-Control"] = "private, no-store"
        return result
    result = JsonResponse(service.repository(request.user))
    result["Content-Disposition"] = 'attachment; filename="architecture.json"'
    result["X-Content-Type-Options"] = "nosniff"
    result["Cache-Control"] = "private, no-store"
    return result


@login_required
def import_records(request):
    check_read(request.user)
    units = action_units(request.user, "import")
    if not units.exists():
        raise PermissionDenied

    class ImportForm(CommandForm):
        unit = forms.ModelChoiceField(label=_("Unit"), queryset=units)
        content = forms.CharField(
            label=_("CSV content"), widget=forms.Textarea, help_text=", ".join(service.CSV_FIELDS)
        )
        preview_digest = forms.CharField(widget=forms.HiddenInput, required=False)

    form = ImportForm(request.POST or None)
    preview = None
    if request.method == "POST" and form.is_valid():
        values = form.cleaned_data
        try:
            if request.POST.get("confirm"):
                service.import_csv(request.user, values["unit"], values["content"], values["preview_digest"])
                return redirect(url())
            preview = service.preview_csv(request.user, values["unit"], values["content"])
            data = request.POST.copy()
            data["preview_digest"] = service.digest(values["content"])
            form = ImportForm(data)
        except ValidationError as exc:
            form.add_error(None, exc)
    return render(
        request,
        "management/architecture_import.html",
        {"title": _("Import architecture"), "form": form, "preview": preview},
    )


def matrices_data(actor):
    """What the matrices page renders, in the actor's scope; the page and its API share it."""
    elements = list(
        service.with_definitions(service.visible(actor, m.ArchitectureElement)).select_related("parent")
    )
    all_relations = list(service.with_definitions(service.visible(actor, m.ArchitectureRelation)))
    scenarios = list(
        service.visible(actor, m.ArchitectureScenario)
        .select_related("plan_revision__plan__cycle", "baseline")
        .order_by("title", "pk")
    )
    transitions = list(
        service.visible(actor, m.ArchitectureTransition)
        .select_related("scenario__plan_revision", "element", "action")
        .prefetch_related("addressed_gaps")
    )
    health = service.architecture_health(
        actor, elements=elements, relations=all_relations, transitions=transitions
    )
    repository = {"pending": health["pending_total"]}
    relations = [row for row in all_relations if row.state == "VERIFIED" and service.is_current(row)]
    supported = {}
    for relation in relations:
        if relation.kind == "SUPPORTED_BY":
            supported.setdefault(relation.source_id, []).append(relation.target)
    coverage, public_services = [], []
    for relation in relations:
        if relation.kind == "REALIZED_BY":
            (public_services if relation.source.kind == "PUBLIC_SERVICE" else coverage).append(
                {
                    "capability": relation.source,
                    "process": relation.target,
                    "resources": supported.get(relation.target_id, []),
                }
            )
    duplicates = [
        {"process": row.source, "resources": supported[row.source_id]}
        for row in relations
        if row.kind == "SUPPORTED_BY" and len(supported[row.source_id]) > 1
    ]
    duplicates = list({row["process"].pk: row for row in duplicates}.values())
    visible_ids = {element.pk for element in elements}
    for element in elements:
        element.visible_parent = (
            element.parent
            if element.parent_id in visible_ids
            else (_("Restricted") if element.parent_id else "")
        )
    principles = [
        {
            "element": el,
            "source_in_force": service.source_in_force(el.guiding_revision)
            if el.guiding_revision_id
            else False,
            "governed_count": sum(1 for r in relations if r.kind == "GOVERNED_BY" and r.target_id == el.pk),
        }
        for el in elements
        if el.kind == m.ArchitectureElement.Kind.PRINCIPLE and el.state != "RETIRED"
    ]
    roadmap = []
    for scenario in scenarios:
        sc_transitions = [t for t in transitions if t.scenario_id == scenario.pk]
        total = len(sc_transitions)
        realized = sum(1 for t in sc_transitions if t.realized_at)
        gaps = list(
            {
                gap.pk: gap for t in sc_transitions for gap in t.addressed_gaps.all() if gap.pk in visible_ids
            }.values()
        )
        roadmap.append(
            {
                "scenario": scenario,
                "realized_count": realized,
                "total_count": total,
                "progress_percent": round((realized / total) * 100) if total else 0,
                "addressed_gaps": gaps,
            }
        )
    togaf_legend = [
        (m.ArchitectureLayer.MOTIVATION, _("Diamond"), m.ArchitectureLayer.MOTIVATION.label),
        (m.ArchitectureLayer.BUSINESS, _("Hexagon"), m.ArchitectureLayer.BUSINESS.label),
        (m.ArchitectureLayer.DATA, _("Cylinder"), m.ArchitectureLayer.DATA.label),
        (m.ArchitectureLayer.APPLICATION, _("Rounded rectangle"), m.ArchitectureLayer.APPLICATION.label),
        (m.ArchitectureLayer.TECHNOLOGY, _("Octagon"), m.ArchitectureLayer.TECHNOLOGY.label),
    ]
    return {
        "repository": repository,
        "health": health,
        "coverage": coverage,
        "public_services": public_services,
        "duplicates": duplicates,
        "data_flows": [row for row in relations if row.kind in {"USES", "PRODUCES"}],
        "integrations": [row for row in relations if row.kind == "INTEGRATES"],
        "governance_traceability": [
            row for row in relations if row.kind in {"GOVERNED_BY", "SATISFIES", "DECIDED_BY", "AFFECTS"}
        ],
        "principles": principles,
        "roadmap": roadmap,
        "togaf_legend": togaf_legend,
        "relations": all_relations,
        "elements": elements,
    }


@login_required
def matrices(request):
    check_read(request.user)
    return render(
        request,
        "management/architecture_matrices.html",
        {"title": _("TOGAF views and matrices"), **matrices_data(request.user)},
    )


def graph_data(actor, *, request=None):
    """The verified graph the matrices page draws: up to 500 current elements and their current relations."""
    rows = list(
        service.with_definitions(service.visible(actor, m.ArchitectureElement).filter(state="VERIFIED"))[:501]
    )
    elements = [row for row in rows[:500] if service.is_current(row)]
    ids = {row.pk for row in elements}
    edges = service.with_definitions(
        service.visible(actor, m.ArchitectureRelation).filter(
            source_id__in=ids, target_id__in=ids, state="VERIFIED"
        )
    )
    return {
        "nodes": [
            {
                "data": {
                    "id": str(row.pk),
                    "label": row.title,
                    "kind": row.kind,
                    "kind_label": str(row.get_kind_display()),
                    "layer": row.togaf_layer,
                    "layer_label": str(row.get_togaf_layer_display()),
                    "url": scope_url(request, url(pk=row.pk)),
                }
            }
            for row in elements
        ],
        "edges": [
            {
                "data": {
                    "id": str(row.pk),
                    "source": str(row.source_id),
                    "target": str(row.target_id),
                    "label": row.get_kind_display(),
                }
            }
            for row in edges
            if service.is_current(row)
        ],
        "truncated": len(rows) > 500,
        "scope_limited": True,
    }


@login_required
def graph(request):
    check_read(request.user)
    return JsonResponse(graph_data(request.user, request=request))
