"""Accessible table and form workspace for the institutional architecture repository."""

import io

from django import forms
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.http import Http404, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.http import url_has_allowed_host_and_scheme
from django.utils.translation import gettext as _

from core.forms import person_label
from core.list_filters import (
    PAGE_SIZE,
    choice_filter,
    filter_values,
    list_filter_context,
    search_filter,
)
from core.localization import display_value
from core.models import OrganizationUnit
from core.navigation import navigation_read_required
from core.permissions import has_action_capability
from core.spreadsheets import safe_csv_writer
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
    if not has_action_capability(actor, service.CAP, "read"):
        raise PermissionDenied


def action_units(actor, action):
    units = service.related(actor, OrganizationUnit)
    return units.filter(
        pk__in=[
            unit.pk
            for unit in units
            if has_action_capability(actor, service.CAP, action, unit_id=str(unit.pk))
        ]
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
        "release_stage": _("Accepted release stage"),
        "change": _("Implemented change"),
    }
    return labels.get(field.name, _(field.verbose_name))


def record_form(model, actor, *args, **kwargs):
    model_fields = service.editable_fields(model)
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
    for name in ("kind", "parent", "visibility"):
        if name in form.fields:
            form.fields[name].help_text = ""
            form.fields[name].description = ""
    if model is m.ArchitectureElement:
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
    query = request.GET.get("q", "").strip()
    if query:
        rows = rows.filter(title__icontains=query)
    domain = request.GET.get("domain", "") if kind == "elements" else ""
    pending = request.GET.get("pending", "") if kind in {"elements", "relations"} else ""
    if domain:
        rows = rows.filter(
            kind__in=filter_values(request.GET, "domain", allowed=m.ArchitectureElement.Kind.values)
        )
    if pending:
        rows = rows.filter(
            pk__in=[row.pk for row in service.with_definitions(rows) if not service.is_current(row)]
        )
    domains = m.ArchitectureElement.Kind.choices
    pending_choices = [("1", _("Pending verification or reconciliation"))]
    return render(
        request,
        "management/architecture_list.html",
        {
            "title": title,
            "kind": kind,
            "query": query,
            "resources": service.RESOURCES,
            "page_obj": (page := Paginator(rows, PAGE_SIZE).get_page(request.GET.get("page"))),
            **list_filter_context(
                clear_url=reverse("management:architecture-list", args=[kind]),
                total=page.paginator.count,
                filter_id="architecture-filters",
                controls=[
                    search_filter("q", _("Search"), query),
                    *([choice_filter("domain", _("Domain"), domain, domains)] if kind == "elements" else []),
                    *(
                        [choice_filter("pending", _("Status"), pending, pending_choices)]
                        if kind in {"elements", "relations"}
                        else []
                    ),
                ],
                active_labels=[
                    _("search: “{value0}”").format(value0=query) if query else None,
                    dict(domains).get(domain),
                    dict(pending_choices).get(pending),
                ],
            ),
            "can_create": kind != "snapshots" and action_units(request.user, "create").exists(),
            "can_read": has_action_capability(request.user, service.CAP, "read"),
            "can_capture": action_units(request.user, "review").exists(),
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
    else:
        if not action_units(request.user, "create").exists():
            raise PermissionDenied
        item = model(owner=request.user)
    form = record_form(model, request.user, request.POST or None, instance=item)
    # A solution assessment links here to create its target scenario and expects to come back.
    back = request.GET.get("next", "")
    if not url_has_allowed_host_and_scheme(back, {request.get_host()}, require_https=request.is_secure()):
        back = ""
    if not pk:
        for name in ("plan_revision", "unit"):
            if name in form.fields and request.GET.get(name):
                form.initial[name] = request.GET[name]
    if request.method == "POST" and form.is_valid():
        try:
            values = form.cleaned_data.copy()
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
            return redirect(back or url(kind, item.pk))
    return render(
        request,
        "management/form.html",
        {"title": title, "form": form, "item": item, "kind": kind, "cancel_url": back or url(kind, pk)},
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
    can_edit = kind != "snapshots" and has_action_capability(
        request.user, service.CAP, "update", unit_id=str(item.unit_id)
    )
    can_verify = (
        kind in {"elements", "relations"}
        and item.state != "RETIRED"
        and has_action_capability(request.user, service.REVIEW, "review", unit_id=str(item.unit_id))
    )
    can_realize = (
        kind == "transitions"
        and not item.realized_at
        and has_action_capability(request.user, service.REVIEW, "review", unit_id=str(item.unit_id))
    )
    next_action, workflow_steps = _architecture_next_action(
        kind, item, current=current, can_verify=can_verify, can_realize=can_realize
    )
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
            "comparison": [
                {
                    "transition": row,
                    "current": next(
                        (
                            e.get("definition", {})
                            for e in item.baseline.content.get("elements", [])
                            if e["id"] == str(row.element_id)
                        ),
                        {},
                    ),
                }
                for row in service.visible(request.user, m.ArchitectureTransition).filter(scenario=item)
            ]
            if kind == "scenarios"
            else [],
            "can_edit": can_edit,
            "can_verify": can_verify,
            "can_realize": can_realize,
            "next_action": next_action,
            "workflow_steps": workflow_steps,
        },
    )


@login_required
def command(request, operation, kind="elements", pk=None):
    check_read(request.user)
    model = resource(kind)[0]
    supported = {
        ("verify", "elements"),
        ("verify", "relations"),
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
    repository = service.repository(actor)
    relations = [
        row
        for row in service.with_definitions(
            service.visible(actor, m.ArchitectureRelation).filter(state="VERIFIED")
        )
        if service.is_current(row)
    ]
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
    elements = list(service.visible(actor, m.ArchitectureElement).select_related("parent"))
    visible_ids = {element.pk for element in elements}
    for element in elements:
        element.visible_parent = (
            element.parent
            if element.parent_id in visible_ids
            else (_("Restricted") if element.parent_id else "")
        )
    return {
        "repository": repository,
        "coverage": coverage,
        "public_services": public_services,
        "duplicates": duplicates,
        "data_flows": [row for row in relations if row.kind in {"USES", "PRODUCES"}],
        "relations": service.visible(actor, m.ArchitectureRelation).select_related("source", "target"),
        "elements": elements,
    }


@login_required
def matrices(request):
    check_read(request.user)
    return render(
        request,
        "management/architecture_matrices.html",
        {"title": _("Architecture coverage and dependencies"), **matrices_data(request.user)},
    )


def graph_data(actor):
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
        "nodes": [{"data": {"id": str(row.pk), "label": row.title, "kind": row.kind}} for row in elements],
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
    return JsonResponse(graph_data(request.user))
