from datetime import timedelta

from django import forms
from django.contrib import messages
from django.contrib.auth import get_user_model
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.http import Http404, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy
from django.views.decorators.http import require_http_methods

from core.models import CapabilityCode, OrganizationUnit
from core.module_access import current_availability
from core.navigation import governance_navigation_items
from core.permissions import has_action_capability
from governance import process_reference as reference
from governance.management_views.common import _limit_form_units
from governance.planning_value_views import CommandForm
from governance.services import architecture, bpm, process_reference


def destination_allowed(actor, route):
    """Use the owning modules' read capabilities; execution remains on their screens."""
    from compliance.permissions import can_access_compliance, can_import_catalog
    from governance.management_views.operations import _can_export_contracts, _can_view_contract_imports
    from governance.services import releases, service_management

    if route == "compliance:program-list":
        return can_access_compliance(actor)
    if route == "management:export-list":
        return _can_export_contracts(actor)
    if route == "management:import-list":
        return _can_view_contract_imports(actor) or can_import_catalog(actor)
    governance_items = {
        "management:guiding-document-list": "guiding_documents",
        "management:organization": "organization",
        "management:decision-list": "decisions",
    }
    if route in governance_items:
        return governance_navigation_items(actor)[governance_items[route]]
    cap = CapabilityCode
    planning = (cap.PLANNING_MANAGE, cap.PLANNING_CONTRIBUTE, cap.PLANNING_APPROVE, cap.PLANNING_MONITOR)
    processes = (cap.PROCESSES_MANAGE, cap.PROCESSES_REVIEW)
    capabilities = {
        "management:access-role-list": (cap.SETTINGS_ACCESS_ROLES_MANAGE,),
        "management:acquisition-catalog-list": (cap.ACQUISITION_CATALOG_READ,),
        "management:architecture": (cap.ARCHITECTURE_MANAGE, cap.ARCHITECTURE_REVIEW),
        "management:audit-list": (cap.AUDIT_VIEW,),
        "management:change-list": (cap.CHANGES_MANAGE, cap.CHANGES_REVIEW),
        "management:continuity-list": (cap.CONTINUITY_MANAGE, cap.CONTINUITY_REVIEW),
        "management:contract-list": (cap.CONTRACTS_MANAGE, cap.CONTRACTS_INSPECT),
        "management:contract-review-list": (cap.CONTRACTS_INSPECT, cap.CONTRACTS_INSPECT_REVIEW),
        "management:grc-report-list": (cap.GOVERNANCE_MANAGE, cap.COMPLIANCE_VIEW),
        "management:indicator-list": (cap.INDICATORS_MANAGE, cap.INDICATORS_REVIEW),
        "management:integration-list": (cap.SETTINGS_INTEGRATIONS_VIEW, cap.SETTINGS_INTEGRATIONS_MANAGE),
        "management:job-list": (cap.JOBS_VIEW, cap.JOBS_RETRY),
        "management:planning-list": planning,
        "management:planning-tactical-list": planning,
        "management:planning-value-list": planning,
        "management:ppm-dashboard": (cap.PROGRAMS_MANAGE, cap.MANAGEMENT_PORTFOLIOS_MANAGE),
        "management:process-list": processes,
        "management:process-reference-list": processes,
        "management:project-list": (cap.PROJECTS_MANAGE,),
        "management:publication-list": (cap.PUBLICATIONS_PREPARE, cap.PUBLICATIONS_REVIEW),
        "management:release-list": (releases.RELEASE_CAP,),
        "management:risk-list": (cap.GOVERNANCE_MANAGE,),
        "management:service-list": (cap.SERVICES_MANAGE,),
        "management:service-management": tuple(set(service_management.CAPABILITIES.values())),
        "management:supplier-evaluation-list": (
            cap.SUPPLIER_EVALUATIONS_MANAGE,
            cap.SUPPLIER_EVALUATIONS_REVIEW,
        ),
        "management:task-list": (cap.TASKS_MANAGE,),
        "management:topology": (cap.TOPOLOGY_MANAGE,),
    }
    global_routes = {
        "management:access-role-list",
        "management:integration-list",
        "management:audit-list",
        "management:job-list",
    }
    return any(
        has_action_capability(actor, value, "read", unit_id="" if route in global_routes else None)
        for value in capabilities.get(route, ())
    )


def require_read(actor):
    architecture.require_module("processes")
    if not any(
        has_action_capability(actor, cap, "read") for cap in (bpm.CAP, CapabilityCode.PROCESSES_REVIEW)
    ):
        raise PermissionDenied


def entry_or_404(key):
    try:
        return reference.get(key)
    except KeyError as exc:
        raise Http404 from exc


def document_context(document, actor):
    availability = current_availability()
    routes = []
    for destination in document.get("destinations", []):
        routes.append(
            {
                **destination,
                "url": reverse(destination["route"], args=destination.get("args", [])),
                "enabled": availability.route_enabled(destination["route"]),
                "allowed": destination_allowed(actor, destination["route"]),
            }
        )
    return {
        "reference_document": document,
        "reference_destinations": routes,
        "editor_config": {"xml": document.get("xml", ""), "editable": False},
    }


@login_required
@require_http_methods(["GET", "HEAD"])
def catalog(request):
    require_read(request.user)
    query = request.GET.get("q", "").strip()
    category_key = request.GET.get("category", "")
    groups = []
    for category in reference.children(""):
        if category_key and category_key != category["key"]:
            continue
        for group in reference.children(category["key"]):
            processes = reference.children(group["key"])
            processes = [
                row
                for row in processes
                if not query
                or query.casefold()
                in " ".join(
                    [
                        row["code"],
                        row["name"],
                        row["description"],
                        group["name"],
                        category["name"],
                        *(item["name"] for item in reference.branch(row["key"])[1:]),
                    ]
                ).casefold()
            ]
            if processes:
                groups.append({"category": category, "group": group, "processes": processes})
    return render(
        request,
        "management/process_reference_list.html",
        {
            "groups": groups,
            "categories": reference.children(""),
            "query": query,
            "category_key": category_key,
            "reference_version": reference.catalog()["version"],
            "process_count": sum(len(group["processes"]) for group in groups),
            "reference_tab": True,
        },
    )


@login_required
@require_http_methods(["GET", "HEAD"])
def detail(request, key):
    require_read(request.user)
    entry_or_404(key)
    entry = reference.snapshot(key)
    return render(
        request,
        "management/process_reference_detail.html",
        {
            **document_context(entry, request.user),
            "entry": entry,
            "ancestors": reference.ancestors(key),
            "children": reference.children(key),
            "reference_tab": True,
            "adoptions": bpm.processes(request.user).filter(reference_key=key),
            "can_adopt": has_action_capability(request.user, bpm.CAP, "create"),
        },
    )


@login_required
@require_http_methods(["GET", "HEAD"])
def download(request, key):
    require_read(request.user)
    entry = entry_or_404(key)
    if not reference.diagram(key):
        raise Http404
    response = HttpResponse(reference.diagram(key), content_type="application/xml")
    response["Content-Disposition"] = f'attachment; filename="{entry["code"]}.bpmn"'
    return response


class AdoptionForm(CommandForm):
    layout_navigation = False
    unit = forms.ModelChoiceField(label=gettext_lazy("Unit"), queryset=OrganizationUnit.objects.all())
    owner = forms.ModelChoiceField(
        label=gettext_lazy("Owner"), queryset=get_user_model().objects.filter(is_active=True)
    )
    next_review = forms.DateField(
        label=gettext_lazy("Next revision"), widget=forms.DateInput(attrs={"type": "date"})
    )


@login_required
@require_http_methods(["GET", "HEAD"])
def snapshot_download(request, pk):
    require_read(request.user)
    process = get_object_or_404(bpm.processes(request.user), pk=pk)
    xml = process.reference_snapshot.get("xml")
    if not xml:
        raise Http404
    response = HttpResponse(xml, content_type="application/xml")
    response["Content-Disposition"] = f'attachment; filename="process-{process.pk}.bpmn"'
    return response


@login_required
@require_http_methods(["GET", "POST"])
def adopt(request, key):
    require_read(request.user)
    entry = entry_or_404(key)
    if entry["level"] != "PROCESS":
        raise Http404
    if not has_action_capability(request.user, bpm.CAP, "create"):
        raise PermissionDenied
    form = AdoptionForm(
        request.POST or None,
        initial={
            "owner": request.user.pk,
            "next_review": timezone.localdate() + timedelta(days=365),
        },
    )
    _limit_form_units(form, request.user, bpm.CAP, action="create")
    if form.fields["unit"].queryset.count() == 1:
        form.initial["unit"] = form.fields["unit"].queryset.first().pk
    if request.method == "POST" and form.is_valid():
        try:
            process, created = process_reference.adopt(request.user, key, **form.cleaned_data)
        except ValidationError as exc:
            form.add_error(None, "; ".join(exc.messages))
        else:
            messages.success(
                request,
                _("Process adopted.") if created else _("This process is already adopted in this unit."),
            )
            return redirect("management:process-detail", pk=process.pk)
    return render(
        request,
        "management/process_reference_adopt.html",
        {
            "form": form,
            "entry": entry,
            "preview": [*reference.ancestors(key), *reference.branch(key)],
            "title": _("Adopt into my unit"),
            "reference_tab": True,
        },
    )
