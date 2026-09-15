"""Process workspace: inherit context, expose next steps, retain domain authority."""

import json
from datetime import timedelta
from uuid import UUID, uuid4

from django import forms
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.http import Http404, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext as _
from django.views.decorators.http import require_http_methods

from core.models import CapabilityCode
from core.permissions import has_action_capability
from governance import models as m
from governance.bpm_models import ProcessCycle, ProcessModelRevision
from governance.forms import StyledModelForm
from governance.planning_value_views import CommandForm
from governance.services import bpm


def cycle_url(cycle):
    return reverse("management:bpm-cycle", args=[cycle.pk])


def query_uuid(request, name):
    try:
        return UUID(request.GET.get(name, ""))
    except ValueError as exc:
        raise Http404 from exc


def target_url(row):
    target = row.target
    if not target:
        return ""
    routes = {
        "improvement": ("service-management-detail", ["improvements", target.pk]),
        "practice": ("service-management-detail", ["practices", target.pk]),
        "task": ("task-detail", [target.pk]),
        "project": ("project-detail", [target.pk]),
        "program": ("ppm-detail", ["program", target.pk]),
        "demand": ("planning-value-detail", ["needs", target.pk]),
        "change": ("change-detail", [target.pk]),
        "stage": ("release-record", ["stages", target.pk]),
        "transition": ("architecture-detail", ["transitions", target.pk]),
        "handover": ("planning-handover", [target.action_id])
        if row.kind == "handover"
        else ("planning-list", []),
        "risk": ("risk-detail", [target.pk]),
        "continuity": ("continuity-detail", [target.pk]),
        "contract": ("contract-detail", [target.pk]),
    }
    route = routes.get(row.kind)
    return reverse("management:" + route[0], args=route[1]) if route else ""


def decision_form(data=None, *, cycle=None, revision=None):
    fields = {
        "evidence": forms.CharField(
            label=_("Evidence or decision reason"), required=False, widget=forms.Textarea(attrs={"rows": 3})
        ),
        "version": forms.IntegerField(
            widget=forms.HiddenInput, initial=revision.version if revision else cycle.version
        ),
    }
    if cycle and cycle.state == "MEASURE":
        fields["outcome"] = forms.ChoiceField(
            label=_("Observed outcome"), choices=ProcessCycle._meta.get_field("outcome").choices
        )
    return type("BPMDecision", (CommandForm,), fields)(data)


@login_required
def workspace(request, pk):
    bpm.architecture.require_module("processes")
    process = get_object_or_404(bpm.processes(request.user), pk=pk)
    baseline = bpm.latest_baseline(process)
    if baseline and not bpm.visible(request.user).filter(pk=baseline.cycle_id).exists():
        baseline = None
    return render(
        request,
        "management/bpm_workspace.html",
        {
            "process": process,
            "cycles": bpm.visible(request.user).filter(process=process),
            "baseline": baseline,
            "can_create": has_action_capability(
                request.user, bpm.CAP, "create", unit_id=str(process.unit_id)
            ),
        },
    )


def cycle_form(actor, *args, create=False, **kwargs):
    fields = ["title", "problem", "expected_outcome", "due_date", "indicator", "target_value"]
    fields += ["participants"]
    if not create:
        fields += ["analysis", "baseline_evidence"]
    cls = forms.modelform_factory(
        ProcessCycle,
        form=StyledModelForm,
        fields=fields,
        widgets={
            "due_date": forms.DateInput(attrs={"type": "date"}),
            **{
                name: forms.Textarea(attrs={"rows": 3})
                for name in ("problem", "expected_outcome", "analysis", "baseline_evidence")
            },
        },
    )
    form = cls(*args, **kwargs)
    form.fields["indicator"].queryset = bpm.related(actor, m.PerformanceIndicator)
    form.fields["participants"].queryset = bpm.processes(actor)
    if not create:
        form.fields["version"] = forms.IntegerField(widget=forms.HiddenInput, initial=form.instance.version)
    form.layout_sections = [
        {"title": _("Outcome and scope"), "fields": ["title", "problem", "expected_outcome", "due_date"]},
        {
            "title": _("Performance and participating processes"),
            "fields": [f for f in ("indicator", "target_value", "participants") if f in form.fields],
            "secondary": True,
        },
    ]
    if not create:
        form.layout_sections.append({"title": _("Analysis"), "fields": ["analysis", "baseline_evidence"]})
    return form


@login_required
def start(request, pk):
    process = get_object_or_404(bpm.processes(request.user), pk=pk)
    instance = ProcessCycle(process=process, unit=process.unit, owner=process.owner, created_by=request.user)
    bpm.require(request.user, instance, "create")
    previous = (
        get_object_or_404(bpm.visible(request.user), pk=query_uuid(request, "previous"), process=process)
        if request.GET.get("previous")
        else None
    )
    source = None
    if request.GET.get("project"):
        source = get_object_or_404(
            bpm.related(request.user, bpm.target_model("project")), pk=query_uuid(request, "project")
        )
    initial = {
        "title": previous.title if previous else source.title if source else process.name,
        "problem": previous.verification
        if previous
        else source.description
        if source
        else process.description,
        "expected_outcome": previous.expected_outcome if previous else process.purpose,
        "due_date": timezone.localdate() + timedelta(days=30),
    }
    form = cycle_form(request.user, request.POST or None, instance=instance, initial=initial, create=True)
    if request.method == "POST" and form.is_valid():
        from django.db import transaction

        try:
            with transaction.atomic():
                cycle = bpm.start(request.user, process, **form.cleaned_data, previous=previous)
                if source:
                    bpm.refer(
                        request.user, cycle, kind="project", target=source, reason=cycle.expected_outcome
                    )
        except ValidationError as exc:
            form.add_error(None, "; ".join(exc.messages))
        else:
            return redirect(cycle_url(cycle))
    return render(
        request,
        "management/form.html",
        {
            "title": _("Start process improvement"),
            "form": form,
            "cancel_url": reverse("management:bpm-workspace", args=[pk]),
        },
    )


@login_required
def launch(request):
    from urllib.parse import urlencode

    source = get_object_or_404(
        bpm.related(request.user, bpm.target_model("project")), pk=query_uuid(request, "project")
    )
    form = type(
        "BPMProcess",
        (CommandForm,),
        {
            "process": forms.ModelChoiceField(
                label=_("Process to improve"), queryset=bpm.processes(request.user)
            )
        },
    )(request.POST or None)
    if request.method == "POST" and form.is_valid():
        return redirect(
            reverse("management:bpm-start", args=[form.cleaned_data["process"].pk])
            + "?"
            + urlencode({"project": source.pk})
        )
    return render(
        request,
        "management/form.html",
        {
            "title": _("Start process improvement from project"),
            "form": form,
            "cancel_url": reverse("management:project-detail", args=[source.pk]),
        },
    )


@login_required
def edit(request, pk):
    cycle = get_object_or_404(bpm.visible(request.user), pk=pk)
    bpm.require(request.user, cycle)
    form = cycle_form(request.user, request.POST or None, instance=cycle)
    if request.method == "POST" and form.is_valid():
        try:
            values = form.cleaned_data.copy()
            bpm.update_analysis(request.user, cycle, version=values.pop("version"), values=values)
        except ValidationError as exc:
            form.add_error(None, "; ".join(exc.messages))
        else:
            return redirect(cycle_url(cycle))
    return render(
        request,
        "management/form.html",
        {"title": _("Analyze process improvement"), "form": form, "cancel_url": cycle_url(cycle)},
    )


@login_required
def detail(request, pk):
    cycle = get_object_or_404(bpm.visible(request.user), pk=pk)
    bpm.require(request.user, cycle, "read")
    form = decision_form(request.POST or None, cycle=cycle)
    if cycle.state == "MEASURE" and cycle.indicator_id:
        form.fields["measurement"] = forms.ModelChoiceField(
            label=_("Approved measurement"),
            queryset=bpm.related(request.user, m.IndicatorMeasurement).filter(indicator=cycle.indicator),
            required=True,
        )
    if request.method == "POST" and form.is_valid():
        try:
            bpm.transition(request.user, cycle, request.POST.get("operation"), **form.cleaned_data)
        except ValidationError as exc:
            form.add_error(None, "; ".join(exc.messages))
        else:
            messages.success(request, _("Process cycle updated."))
            return redirect(cycle_url(cycle))
    rows = []
    for row in cycle.deliveries.select_related(*bpm.BPM_TARGETS):
        allowed = (
            not row.target or bpm.related(request.user, type(row.target)).filter(pk=row.target.pk).exists()
        )
        rows.append(
            {
                "row": row,
                "label": bpm.LABELS[row.kind],
                "name": str(row.target)
                if row.target and allowed
                else _("Restricted record")
                if row.target
                else _("Awaiting referral"),
                "url": target_url(row) if allowed else "",
                "ready": bpm.delivery_ready(row) if allowed else None,
                "pending": not row.target,
            }
        )
    actions = []
    if cycle.state == "IMPLEMENT":
        actions += [
            ("adopt", _("Accept and adopt TO BE"), "execute"),
            ("redesign", _("Return to design"), "update"),
        ]
    if cycle.state == "MEASURE":
        actions.append(("verify", _("Record effectiveness review"), "review"))
    if cycle.state in {"ANALYZE", "DESIGN", "IMPLEMENT"}:
        actions.append(("defer", _("Defer"), "update"))
    if cycle.state == "DEFERRED":
        actions.append(("resume", _("Resume"), "update"))
    if cycle.state not in bpm.TERMINAL:
        actions.append(("cancel", _("Cancel cycle"), "update"))
    actions = [
        (op, label)
        for op, label, cap in actions
        if has_action_capability(request.user, bpm.CAP, cap, unit_id=str(cycle.unit_id))
        and (op != "adopt" or request.user.pk == cycle.owner_id)
        and (op != "verify" or request.user.pk not in {cycle.owner_id, cycle.created_by_id})
    ]
    from core.models import AuditEvent

    return render(
        request,
        "management/bpm_cycle.html",
        {
            "cycle": cycle,
            "revisions": cycle.revisions.all(),
            "deliveries": rows,
            "form": form,
            "actions": actions,
            "issues": bpm.readiness(cycle) if cycle.state == "IMPLEMENT" else [],
            "can_edit": has_action_capability(request.user, bpm.CAP, "update", unit_id=str(cycle.unit_id)),
            "can_followup": cycle.state in {"CLOSED", "CANCELLED"}
            or (cycle.state == "IMPLEMENT" and bpm.latest_baseline(cycle.process).pk != cycle.baseline_id),
            "designing": cycle.state in {"ANALYZE", "DESIGN"},
            "kinds": bpm.LABELS,
            "history": AuditEvent.objects.filter(object_id=str(cycle.pk)).order_by("-occurred_at")[:20],
        },
    )


@login_required
def referral(request, pk, kind):
    cycle = get_object_or_404(bpm.visible(request.user), pk=pk)
    bpm.require(request.user, cycle)
    if kind not in bpm.BPM_TARGETS:
        raise Http404
    pending = (
        get_object_or_404(cycle.deliveries, pk=query_uuid(request, "referral"), kind=kind)
        if request.GET.get("referral")
        else None
    )
    fields = {
        "mode": forms.ChoiceField(
            label=_("Delivery route"),
            choices=[
                ("link", _("Link existing")),
                ("create", _("Create with cycle context")),
                ("pending", _("Request referral from responsible manager")),
            ],
        ),
        "target": forms.ModelChoiceField(
            label=_("Existing record"),
            queryset=bpm.related(request.user, bpm.target_model(kind)),
            required=False,
        ),
        "reason": forms.CharField(
            label=_("Expected contribution"),
            initial=pending.reason if pending else cycle.expected_outcome,
            widget=forms.Textarea(attrs={"rows": 3}),
        ),
        "required": forms.BooleanField(
            label=_("Required before adoption"),
            initial=pending.required if pending else kind not in bpm.CONTEXT,
            required=False,
        ),
        "referral_key": forms.CharField(
            widget=forms.HiddenInput,
            required=False,
            initial=f"{kind}:{uuid4()}" if request.GET.get("new") else f"{kind}:primary",
        ),
    }
    if kind in {"project", "program"}:
        fields["title"] = forms.CharField(
            label=_("Initiative name"), initial=cycle.title, max_length=220, required=False
        )
    create_capabilities = {
        "task": CapabilityCode.TASKS_MANAGE,
        "project": CapabilityCode.PROJECTS_MANAGE,
        "program": CapabilityCode.PROGRAMS_MANAGE,
        "change": CapabilityCode.CHANGES_MANAGE,
        "improvement": CapabilityCode.GOVERNANCE_MANAGE,
        "demand": CapabilityCode.PLANNING_MANAGE,
    }
    can_create = kind in create_capabilities and has_action_capability(
        request.user, create_capabilities[kind], "create", unit_id=str(cycle.unit_id)
    )
    if not can_create:
        fields["mode"].choices = [
            ("link", _("Link existing")),
            ("pending", _("Request referral from responsible manager")),
        ]
    initial = {"mode": "create" if can_create else "link"}
    if pending and cycle.state == "IMPLEMENT":
        for field in ("reason", "required"):
            fields[field].disabled = True
    if kind == "change":
        fields.update(
            {
                "change_type": forms.ModelChoiceField(
                    label=_("Type of change"),
                    queryset=m.ReferenceValue.objects.filter(kind="CHANGE_TYPE", active=True),
                    required=False,
                ),
                "planned_start": forms.DateTimeField(
                    label=_("Change window start"),
                    required=False,
                    widget=forms.DateTimeInput(attrs={"type": "datetime-local"}),
                ),
                "planned_end": forms.DateTimeField(
                    label=_("Change window end"),
                    required=False,
                    widget=forms.DateTimeInput(attrs={"type": "datetime-local"}),
                ),
                "likelihood": forms.IntegerField(
                    label=_("Probability (1–5)"), min_value=1, max_value=5, required=False
                ),
            }
        )
    form = type("BPMReferral", (CommandForm,), fields)(request.POST or None, initial=initial)
    if request.method == "POST" and form.is_valid():
        data = form.cleaned_data.copy()
        mode = data.pop("mode")
        key = data.pop("referral_key") or None
        values = {
            name: data.pop(name)
            for name in ("change_type", "planned_start", "planned_end", "likelihood")
            if name in data
        }
        if "title" in data:
            values["title"] = data.pop("title") or cycle.title
        if mode == "link" and not data["target"]:
            form.add_error("target", _("Select an existing record."))
        elif mode == "create" and kind == "change" and any(value is None for value in values.values()):
            form.add_error(None, _("Provide the change type, probability and execution window."))
        else:
            if mode != "link":
                data["target"] = None
            from django.db import transaction

            try:
                with transaction.atomic():
                    bpm.refer(
                        request.user,
                        cycle,
                        kind=kind,
                        create=mode == "create",
                        values=values,
                        key=pending.key if pending else key if mode != "link" else None,
                        **data,
                    )
            except ValidationError as exc:
                form.add_error(None, "; ".join(exc.messages))
            else:
                return redirect(cycle_url(cycle))
    return render(
        request,
        "management/form.html",
        {
            "title": _("Route process work: %(kind)s") % {"kind": bpm.LABELS[kind]},
            "form": form,
            "cancel_url": cycle_url(cycle),
        },
    )


@login_required
@require_http_methods(["GET", "POST"])
def model(request, pk):
    revision = get_object_or_404(
        ProcessModelRevision.objects.filter(cycle__in=bpm.visible(request.user)), pk=pk
    )
    cycle = revision.cycle
    bpm.require(request.user, cycle, "read")
    form = decision_form(request.POST or None, revision=revision)
    if revision.purpose == "TO_BE" and revision.state == "DRAFT":
        form.fields["solution"] = forms.ModelChoiceField(
            label=_("Planning alternative (optional)"),
            required=False,
            queryset=bpm.related(request.user, m.PlanningSolutionOption)
            .filter(demand__bpm_deliveries__cycle=cycle)
            .distinct(),
            initial=revision.solution_id,
        )
    if request.method == "POST" and form.is_valid():
        try:
            operation = request.POST.get("operation")
            if operation == "unlink":
                reference = get_object_or_404(revision.element_references, pk=request.POST.get("reference"))
                bpm.unlink_element(request.user, revision, reference.pk, form.cleaned_data["version"])
                return redirect("management:bpm-model", pk=pk)
            if operation == "derive":
                new = bpm.create_revision(request.user, cycle, revision.purpose, parent=revision)
                return redirect("management:bpm-model", pk=new.pk)
            bpm.model_decision(request.user, revision, operation, **form.cleaned_data)
        except ValidationError as exc:
            form.add_error(None, "; ".join(exc.messages))
        else:
            return redirect(cycle_url(cycle))
    editable = (
        revision.state == "DRAFT"
        and cycle.state in {"ANALYZE", "DESIGN"}
        and has_action_capability(request.user, bpm.CAP, "update", unit_id=str(cycle.unit_id))
    )
    can_approve = (
        revision.state == "REVIEW"
        and has_action_capability(request.user, bpm.CAP, "approve", unit_id=str(cycle.unit_id))
        and request.user.pk not in {revision.created_by_id, revision.edited_by_id, revision.submitted_by_id}
    )
    comparison = cycle.baseline if revision.purpose == "TO_BE" else None
    element_links = []
    for link in revision.element_references.select_related("delivery"):
        target = link.delivery.target
        allowed = target and bpm.related(request.user, type(target)).filter(pk=target.pk).exists()
        element_links.append(
            {
                "id": link.pk,
                "element": link.element_id,
                "name": str(target) if allowed else _("Restricted or pending context"),
                "url": target_url(link.delivery) if allowed else "",
            }
        )
    return render(
        request,
        "management/bpm_model.html",
        {
            "revision": revision,
            "cycle": cycle,
            "form": form,
            "editable": editable,
            "can_export": has_action_capability(request.user, bpm.CAP, "export", unit_id=str(cycle.unit_id)),
            "can_approve": can_approve,
            "can_derive": cycle.state == "DESIGN"
            and revision.purpose == "TO_BE"
            and has_action_capability(request.user, bpm.CAP, "update", unit_id=str(cycle.unit_id)),
            "outline": bpm.parse_xml(revision.xml),
            "element_links": element_links,
            "editor_config": {
                "xml": revision.xml,
                "version": revision.version,
                "editable": editable,
                "url": reverse("management:bpm-model-data", args=[pk]),
                "baseline": comparison.xml if comparison else None,
            },
        },
    )


@login_required
def element_link(request, pk):
    revision = get_object_or_404(
        ProcessModelRevision.objects.filter(cycle__in=bpm.visible(request.user)), pk=pk
    )
    bpm.require(request.user, revision.cycle)
    candidates = [
        row
        for row in revision.cycle.deliveries.all()
        if row.target and bpm.related(request.user, type(row.target)).filter(pk=row.target.pk).exists()
    ]
    form = type(
        "BPMElementContext",
        (CommandForm,),
        {
            "element_id": forms.ChoiceField(
                label=_("Process element"),
                choices=[(e["id"], e["name"] or e["id"]) for e in bpm.parse_xml(revision.xml)],
            ),
            "delivery": forms.ModelChoiceField(
                label=_("Linked practice, control, indicator or delivery"),
                queryset=m.ProcessDelivery.objects.filter(pk__in=[row.pk for row in candidates]),
            ),
        },
    )(request.POST or None, initial={"element_id": request.GET.get("element")})
    form.fields["delivery"].label_from_instance = lambda row: f"{bpm.LABELS[row.kind]} · {row.target}"
    if request.method == "POST" and form.is_valid():
        try:
            bpm.link_element(request.user, revision, **form.cleaned_data)
        except ValidationError as exc:
            form.add_error(None, "; ".join(exc.messages))
        else:
            return redirect("management:bpm-model", pk=pk)
    return render(
        request,
        "management/form.html",
        {
            "title": _("Link process element to existing context"),
            "form": form,
            "cancel_url": reverse("management:bpm-model", args=[pk]),
        },
    )


@login_required
@require_http_methods(["GET", "POST"])
def model_data(request, pk):
    revision = get_object_or_404(
        ProcessModelRevision.objects.filter(cycle__in=bpm.visible(request.user)), pk=pk
    )
    bpm.require(request.user, revision.cycle, "export" if request.method == "GET" else "update")
    if request.method == "GET":
        response = HttpResponse(revision.xml, content_type="application/xml")
        response["Content-Disposition"] = f'attachment; filename="process-{revision.pk}.bpmn"'
        return response
    try:
        data = json.loads(request.body)
        if not isinstance(data, dict) or not isinstance(data.get("version"), int):
            raise ValueError
        revision = bpm.save_revision(request.user, revision, xml=data.get("xml"), version=data["version"])
    except (ValueError, UnicodeError):
        return JsonResponse({"error": _("Invalid model request.")}, status=400)
    except ValidationError as exc:
        return JsonResponse({"error": "; ".join(exc.messages)}, status=409)
    return JsonResponse({"version": revision.version, "digest": revision.digest})
