from copy import deepcopy
from urllib.parse import urlencode
from uuid import UUID

from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.http import Http404, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.translation import gettext as _
from django.utils.translation import pgettext
from django.views.decorators.http import require_http_methods

from core.list_filters import choice_filter, filter_values, list_filter_context, search_filter
from core.models import CapabilityCode
from core.module_access import current_availability
from core.navigation import READ_RULES, ROUTES, can_read_navigation
from core.permissions import has_action_capability
from core.unit_scope import scope_url
from governance import process_reference as reference
from governance.models import ITProcess
from governance.process_links import documentation_allowed, linked_process_ids
from governance.services import architecture, bpm
from governance.services.process_execution import counted_by_volume, readable_processes


def destination_allowed(actor, route):
    """Use the owning modules' read capabilities; execution remains on their screens."""
    from compliance.permissions import can_access_compliance
    from governance.services import releases, service_management

    if route.startswith("compliance:"):
        return can_access_compliance(actor)
    navigation_keys = {
        "management:guiding-document-list": "guiding_documents",
        "management:organization": "organization",
        "management:decision-list": "decisions",
        "management:finance-appropriation-list": "finance",
        "management:finance-entry-list": "finance",
        "management:finance-accrual": "finance",
        "management:finance-cash": "finance",
        "management:finance-carryover": "finance",
    }
    if route in navigation_keys:
        return can_read_navigation(actor, navigation_keys[route])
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
        "management:planning-list": planning,
        "management:planning-value-list": planning,
        "management:ppm-dashboard": (cap.PROGRAMS_MANAGE, cap.MANAGEMENT_PORTFOLIOS_MANAGE),
        "management:process-list": processes,
        "management:process-reference-list": processes,
        "management:project-list": (cap.PROJECTS_MANAGE,),
        "management:publication-list": (cap.PUBLICATIONS_PREPARE, cap.PUBLICATIONS_REVIEW),
        "management:release-list": (releases.RELEASE_CAP,),
        "management:risk-list": (cap.GOVERNANCE_MANAGE,),
        "management:risk-policy-list": (cap.GOVERNANCE_MANAGE,),
        "management:service-list": (cap.SERVICES_MANAGE,),
        "management:service-management": tuple(set(service_management.CAPABILITIES.values())),
        "management:supplier-evaluation-list": (
            cap.SUPPLIER_EVALUATIONS_MANAGE,
            cap.SUPPLIER_EVALUATIONS_REVIEW,
        ),
        "management:task-list": (cap.TASKS_MANAGE,),
        "management:routine-list": (cap.TASKS_MANAGE,),
        "management:flow-run-list": (cap.TASKS_MANAGE,),
        "management:user-list": (cap.SETTINGS_USERS_MANAGE,),
        "management:segregation-rule-list": (cap.SETTINGS_SOD_MANAGE,),
        "management:topology": (cap.TOPOLOGY_MANAGE,),
    }
    global_routes = {
        "management:access-role-list",
        "management:audit-list",
        "management:user-list",
        "management:segregation-rule-list",
    }
    if route not in capabilities:
        # Other destinations follow the read rule of the menu entry that owns them.
        owner = ROUTES.get(tuple(route.split(":", 1)))
        return bool(owner and owner.item in READ_RULES and can_read_navigation(actor, owner.item))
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


def document_context(document, request, process=None):
    # Work on a copy: the frozen JSON and the cached reference must never be changed by rendering.
    document = reference.localized(deepcopy(document))
    actor = request.user
    availability = current_availability()
    links = {}
    if process is not None:
        # Follow actual, visible parent relationships, not matching keys in another adoption.
        visible = list(
            bpm.processes(actor)
            .filter(unit_id=process.unit_id)
            .select_related(None)
            .only("pk", "parent_id", "reference_key")
        )
        frontier = {process.pk}
        while frontier:
            descendants = [row for row in visible if row.parent_id in frontier]
            visible = [row for row in visible if row.parent_id not in frontier]
            frontier = {row.pk for row in descendants}
            for row in descendants:
                # process_reference_complete guarantees a snapshot for every reference_key.
                if row.reference_key:
                    links[row.reference_key] = reverse("management:process-detail", args=[row.pk])
    previous = None
    for step in document.get("outline", []):
        instruction = step.get("instructions") or step.get("description")
        # A single-task activity often repeats its task's instructions verbatim.
        # Keep both entries and their links; present the shared text once in the outline.
        step["repeats_parent_instruction"] = bool(
            instruction
            and step.get("level") == "TASK"
            and previous
            and previous.get("level") == "ACTIVITY"
            and step.get("parent") == previous.get("key")
            and instruction == (previous.get("instructions") or previous.get("description"))
        )
        step["url"] = (
            links.get(step["key"], "")
            if process is not None
            else reverse("management:process-reference-detail", args=[step["key"]])
        )
        previous = step
    for related in document.get("related", []):
        # A frozen relationship is descriptive unless its managed target is available.
        related["url"] = (
            links.get(related["key"], "")
            if process is not None
            else reverse("management:process-reference-detail", args=[related["key"]])
        )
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
        "editor_config": {
            "xml": document.get("xml", ""),
            "editable": False,
            "links": {
                step["element_id"]: scope_url(request, step["url"])
                for step in document.get("outline", [])
                if step.get("level") == "ACTIVITY" and step.get("url")
            },
        },
    }


def catalog_reader(actor):
    return can_read_navigation(actor, "processes") and current_availability().enabled("processes")


def can_read_reference(actor) -> bool:
    """Who opens the iGovManager workflows: whoever is allowed the documentation of at least one entry."""
    return any(documentation_allowed(actor, row) for row in reference.entries().values())


def catalog_groups(actor, params) -> tuple[list, list, str, str]:
    """The workflows of the catalog page for a reader outside the process catalog, filtered as the page
    filters them: the groups, the category choices, the query and the category. The page and its API share it."""
    query = params.get("q", "").strip()
    category_key = params.get("category", "")
    groups = []
    categories = [reference.localized(row) for row in reference.children("")]
    for category in categories:
        if (selected_categories := filter_values(params, "category")) and category[
            "key"
        ] not in selected_categories:
            continue
        for group in map(reference.localized, reference.children(category["key"])):
            processes = map(reference.localized, reference.children(group["key"]))
            processes = [
                row
                for row in processes
                if documentation_allowed(actor, row)
                and (
                    not query
                    or query.casefold()
                    in " ".join(
                        [
                            row["code"],
                            row["name"],
                            row["description"],
                            group["name"],
                            category["name"],
                            *(reference.localized(item)["name"] for item in reference.branch(row["key"])[1:]),
                        ]
                    ).casefold()
                )
            ]
            if processes:
                groups.append({"category": category, "group": group, "processes": processes})
    category_choices = [(row["key"], f"{row['code']} · {row['name']}") for row in categories]
    return groups, category_choices, query, category_key


@login_required
@require_http_methods(["GET", "HEAD"])
def catalog(request):
    if not can_read_reference(request.user):
        raise PermissionDenied
    query = request.GET.get("q", "").strip()
    if catalog_reader(request.user):
        # One iGovManager workflow list: the section inside Managed processes (it has no category filter).
        params = {"origin": "platform", **({"q": query} if query else {})}
        return redirect(scope_url(request, f"{reverse('management:process-list')}?{urlencode(params)}"))
    groups, category_choices, query, category_key = catalog_groups(request.user, request.GET)
    process_count = sum(len(group["processes"]) for group in groups)
    return render(
        request,
        "management/process_reference_list.html",
        {
            "groups": groups,
            "process_count": process_count,
            **list_filter_context(
                clear_url=reverse("management:process-reference-list"),
                total=process_count,
                filter_id="process-reference-filters",
                controls=[
                    search_filter("q", _("Search workflows"), query),
                    choice_filter(
                        "category",
                        _("Category"),
                        category_key,
                        category_choices,
                        empty_label=_("All categories"),
                    ),
                ],
                active_labels=[
                    _("search: “{value0}”").format(value0=query) if query else None,
                    dict(category_choices).get(category_key),
                ],
            ),
            "reference_version": reference.catalog()["version"],
            "reference_tab": True,
        },
    )


@login_required
@require_http_methods(["GET", "HEAD"])
def detail(request, key):
    if legacy := reference.catalog().get("legacy_references", {}).get(key):
        return redirect(
            scope_url(
                request,
                reverse("management:process-reference-detail", args=[legacy["activity"]]) + f"?legacy={key}",
            )
        )
    context = detail_context(request, key, request.GET.get("legacy"))
    return render(request, "management/process_reference_detail.html", context)


def detail_context(request, key, legacy_key=None) -> dict:
    """What a workflow's page shows its reader (404 for an unknown key, 403 for who is not allowed its
    documentation); the page and its API share it."""
    entry_or_404(key)
    entry = reference.snapshot(key)
    if not documentation_allowed(request.user, entry):
        raise PermissionDenied
    visible = (
        bpm.processes(request.user)
        if current_availability().enabled("processes")
        else ITProcess.objects.none()
    )
    legacy = reference.catalog().get("legacy_references", {}).get(legacy_key)
    if legacy and legacy["activity"] != key:
        legacy = None
    if legacy:
        legacy = {**legacy, "name": pgettext(reference.TRANSLATION_CONTEXT, legacy["name"])}
    list_url = (
        reverse("management:process-list") + "?origin=platform"
        if catalog_reader(request.user)
        else reverse("management:process-reference-list")
    )
    ancestors = [reference.localized(row) for row in reference.ancestors(key)]
    return {
        "breadcrumb_ancestors": [
            {"label": _("iGovManager workflows"), "url": list_url},
            *(
                {
                    "label": row["name"],
                    "url": reverse("management:process-reference-detail", args=[row["key"]]),
                }
                for row in ancestors
            ),
        ],
        **document_context(entry, request),
        "entry": reference.localized(entry),
        "legacy_reference": legacy,
        "ancestors": ancestors,
        "children": [
            reference.localized(row)
            for row in reference.children(key)
            if documentation_allowed(request.user, row)
        ],
        "reference_tab": True,
        "linked_processes": visible.filter(pk__in=linked_process_ids(visible, key)),
        "execution_monitoring_key": key
        if key in readable_processes(request.user)
        and current_availability().route_enabled("management:process-monitoring-detail")
        else "",
        "counted_by_volume": counted_by_volume(key),
    }


def diagram_response(user, key):
    entry = entry_or_404(key)
    if not documentation_allowed(user, entry):
        raise PermissionDenied
    xml = reference.diagram(key)
    if not xml:
        raise Http404
    response = HttpResponse(xml, content_type="application/xml")
    response["Content-Disposition"] = f'attachment; filename="{entry["code"]}.bpmn"'
    response["X-Content-Type-Options"] = "nosniff"
    response["Cache-Control"] = "private, no-store"
    return response


@login_required
@require_http_methods(["GET", "HEAD"])
def download(request, key):
    return diagram_response(request.user, key)


def snapshot_diagram_response(user, pk):
    require_read(user)
    try:
        process_id = UUID(str(pk))
    except (TypeError, ValueError) as exc:
        raise Http404 from exc
    process = get_object_or_404(bpm.processes(user), pk=process_id)
    xml = process.reference_snapshot.get("xml")
    if not xml:
        raise Http404
    response = HttpResponse(xml, content_type="application/xml")
    response["Content-Disposition"] = f'attachment; filename="process-{process.pk}.bpmn"'
    response["X-Content-Type-Options"] = "nosniff"
    response["Cache-Control"] = "private, no-store"
    return response


@login_required
@require_http_methods(["GET", "HEAD"])
def snapshot_download(request, pk):
    return snapshot_diagram_response(request.user, pk)


@login_required
@require_http_methods(["GET", "POST"])
def adopt(request, key):
    """Keep old bookmarks safe: this endpoint no longer creates organizational copies."""
    entry = entry_or_404(key)
    if not documentation_allowed(request.user, entry):
        raise PermissionDenied
    return redirect(scope_url(request, reverse("management:process-reference-detail", args=[key])))
