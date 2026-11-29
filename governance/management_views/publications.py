from __future__ import annotations

from urllib.parse import urlencode

from django.contrib import messages
from django.contrib.auth import get_user_model
from django.contrib.auth.decorators import login_required
from django.core.exceptions import FieldDoesNotExist, PermissionDenied, ValidationError
from django.db import IntegrityError, transaction
from django.db.models import (
    Q,
)
from django.forms import ModelChoiceField
from django.http import FileResponse, Http404, HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.html import format_html
from django.utils.text import capfirst
from django.utils.translation import gettext, gettext_lazy
from django.views.decorators.http import require_POST

from core.audit import json_value
from core.list_filters import (
    apply_sort,
    choice_filter,
    filter_field,
    filter_values,
    list_filter_context,
    search_filter,
)
from core.models import (
    CapabilityCode,
)
from core.navigation import navigation_read_required
from core.permissions import has_action_capability
from core.unit_scope import active_unit_scope, authorization_only
from governance.forms import (
    InstitutionalPageForm,
    PublicationDraftForm,
)
from governance.management_views.common import (
    _error_message,
    _page,
    _posted_reason,
    _posted_reassignment,
    _posted_reviewer,
    _workflow_actions,
    capabilities_required,
)
from governance.models import (
    Contract,
    GuidingDocument,
    GuidingDocumentRevision,
    ICTPlan,
    ICTPlanRevision,
    InstitutionalPage,
    ITProcess,
    PlanningArtifact,
    PlanningArtifactKind,
    PlanningScope,
    Publication,
    PublicationCorrectionRequest,
    PublicationResource,
    PublicationState,
    Service,
    Supplier,
)
from governance.services.publication import (
    _publication_scope_ids,
    approve,
    can_prepare_resource,
    can_see_publication_drafts,
    can_withdraw_publication,
    has_publication_capability,
    is_publication_administrator,
    prepare_draft,
    publication_unit_id,
    reassign_publication,
    resource_payload,
    return_for_revision,
    scoped_publications,
    submit_for_review,
    withdraw,
)
from governance.services.publication_sources import (
    RESOURCE_MODELS,
    SOURCE_ROUTES,
    _can_open_publication_source,
)
from governance.snapshot_choices import payload_code, payload_label


def filter_pages(params) -> tuple:
    """The organizational pages as their page lists them; returns the queryset, query and status.

    The page and the API share it so they list the same pages.
    """
    queryset = InstitutionalPage.objects.all()
    query = params.get("q", "").strip()
    active = params.get("active", "").strip()
    if active not in {"", "yes", "no"}:
        active = ""
    if query:
        queryset = queryset.filter(
            Q(title__icontains=query)
            | Q(slug__icontains=query)
            | Q(summary__icontains=query)
            | Q(body__icontains=query)
        )

    queryset = filter_field(
        queryset, params, "active", "active", default=active, allowed=("yes", "no"), true_value="yes"
    )
    return queryset, query, active


def can_manage_pages(user, action: str) -> bool:
    """Opening a page's form (its detail) or creating one: a global grant to manage pages."""
    return has_action_capability(user, CapabilityCode.PAGES_MANAGE, action, unit_id="")


@navigation_read_required("pages")
def page_list(request: HttpRequest) -> HttpResponse:
    queryset, query, active = filter_pages(request.GET)
    page = _page(request, queryset)
    filters = list_filter_context(
        clear_url=reverse("management:page-list"),
        total=page.paginator.count,
        filter_id="page-filters",
        controls=[
            search_filter("q", gettext("Search"), query, placeholder=gettext("Title, slug or content")),
            choice_filter(
                "active",
                gettext("Status"),
                active,
                [("yes", gettext("Active")), ("no", gettext("Inactive"))],
                empty_label=gettext("All statuses"),
            ),
        ],
        active_labels=[
            gettext("search: “{value0}”").format(value0=f"{query}") if query else None,
            {"yes": gettext("active pages"), "no": gettext("inactive pages")}.get(active),
        ],
    )
    return render(
        request,
        "management/page_list.html",
        {
            "pages": page,
            "page": page,
            "query": query,
            "active": active,
            "updated_page": request.GET.get("updated", ""),
            **filters,
        },
    )


@login_required
def page_edit(request: HttpRequest, pk=None) -> HttpResponse:
    action = "update" if pk else "create"
    if not can_manage_pages(request.user, action):
        raise PermissionDenied
    page = get_object_or_404(InstitutionalPage, pk=pk) if pk else None
    form = InstitutionalPageForm(request.POST or None, instance=page)
    if request.method == "POST" and form.is_valid():
        try:
            with transaction.atomic():
                page = form.save()
        except IntegrityError:
            # Another save took the identifier between the form's check and this one.
            form.add_error("slug", gettext("This URL ID is already in use. Leave it blank or type another."))
        else:
            returned = Publication.objects.filter(
                resource_type=PublicationResource.PAGE, resource_id=page.pk, state=PublicationState.RETURNED
            ).first()
            if returned and can_prepare_resource(request.user, page):
                # A returned draft waits for this fix: go on to it, not to a new publication (R3-XCUT-10).
                messages.success(
                    request,
                    format_html(
                        gettext(
                            'Organizational page saved. <a href="{}">Back to the returned publication</a> to update its draft.'
                        ),
                        reverse("management:publication-detail", args=[returned.pk]),
                    ),
                )
            elif page.active and any(
                can_prepare_resource(request.user, page, action=action) for action in ("create", "update")
            ):
                # Saving the page does not publish it: say what comes next.
                messages.success(
                    request,
                    format_html(
                        gettext(
                            'Organizational page saved. <a href="{}">Prepare its publication</a> to send it to the portal.'
                        ),
                        f"{reverse('management:publication-source-list')}?"
                        + urlencode({"type": PublicationResource.PAGE, "q": page.title}),
                    ),
                )
            else:
                messages.success(request, gettext("Organizational page saved."))
            if returned:
                return redirect(
                    reverse(
                        "management:page-list",
                        query={"q": page.slug, "updated": page.pk},
                        fragment=f"page-{page.pk}",
                    )
                )
            return redirect("management:page-list")
    return render(
        request,
        "management/form.html",
        {
            "form": form,
            "title": gettext_lazy("Organizational page"),
            "cancel_url": reverse("management:page-list"),
        },
    )


def _publication_source(publication, user=None):
    """The record the draft was prepared from, its management page, and whether it changed since."""
    model = RESOURCE_MODELS.get(publication.resource_type)
    resource = model.objects.filter(pk=publication.resource_id).first() if model else None
    if resource is None:
        return None, "", False
    readable = user is not None and _can_open_publication_source(user, resource)
    if isinstance(resource, ICTPlan):
        from governance.services.planning_workspace import cycle_url

        url = cycle_url(resource.cycle, plan=resource)
    else:
        url = reverse(SOURCE_ROUTES[publication.resource_type], args=[resource.pk])
    try:
        current = json_value(resource_payload(resource)[2])
        draft = publication.draft_payload
        kind = publication.resource_type
        changed = {key: payload_code(key, value, kind) for key, value in current.items()} != {
            key: payload_code(key, value, kind) for key, value in draft.items()
        }
    except ValidationError:  # e.g. a plan whose public PDF is not ready: nothing newer to prepare
        changed = False
    return resource, url if readable else "", changed


PUBLICATION_SORT_FIELDS = {
    "title": "display_title",
    "status": "display_state",
    "updated": "display_updated_at",
}


@navigation_read_required("publications")
def publication_list(request: HttpRequest) -> HttpResponse:
    queryset = scoped_publications(request.user).select_related("updated_by", "submitted_by")
    state = request.GET.get("state", "").strip()
    query = request.GET.get("q", "").strip()
    if state not in {"", *PublicationState.values}:
        state = ""

    queryset = filter_field(
        queryset, request.GET, "state", "display_state", default=state, allowed={"", *PublicationState.values}
    )
    if query:
        queryset = queryset.filter(display_title__icontains=query)
    queryset = apply_sort(queryset, request, PUBLICATION_SORT_FIELDS)
    page = _page(request, queryset)
    filters = list_filter_context(
        clear_url=reverse("management:publication-list"),
        total=page.paginator.count,
        filter_id="publication-filters",
        controls=[
            search_filter("q", gettext("Search"), query, placeholder=gettext("Title of publication")),
            choice_filter(
                "state",
                gettext("Status"),
                state,
                PublicationState.choices,
                empty_label=gettext("All statuses"),
            ),
        ],
        active_labels=[
            gettext("search: “{value0}”").format(value0=f"{query}") if query else None,
            dict(PublicationState.choices).get(state),
        ],
    )
    return render(
        request,
        "management/publication_list.html",
        {
            "page": page,
            "state": state,
            "query": query,
            **filters,
        },
    )


def _publication_source_title(resource) -> str:
    if isinstance(resource, GuidingDocument):
        revision = resource.current_revision
        return f"{resource.code} — {revision.title}" if revision else resource.code
    if isinstance(resource, ICTPlan):
        return f"{resource.code} — {resource.title}"
    if isinstance(resource, Contract):
        return f"{resource.display_number} — {resource.supplier.legal_name}"
    if isinstance(resource, ITProcess):
        return f"{resource.code} — {resource.name}"
    return str(resource)


def _publication_source_units(resource) -> tuple[list[str], str]:
    if isinstance(resource, ICTPlan):
        if resource.unit_id is not None:
            unit = resource.unit
            return [str(unit.pk)], f"{unit.code} — {unit.name}"
        if resource.cycle.scope == PlanningScope.INSTITUTIONAL:
            return ["global"], gettext("Organizational")
        units = list(resource.cycle.covered_units.all())
        return [str(unit.pk) for unit in units], ", ".join(unit.code for unit in units)
    unit = getattr(resource, "unit", None)
    if unit is None:
        return ["global"], gettext("Organizational")
    return [str(unit.pk)], f"{unit.code} — {unit.name}"


def _source_queryset(resource_type: str):
    querysets = {
        PublicationResource.SERVICE: Service.objects.select_related("unit"),
        PublicationResource.PROCESS: ITProcess.objects.select_related("unit", "category"),
        PublicationResource.SUPPLIER: Supplier.objects.select_related("category"),
        PublicationResource.CONTRACT: Contract.objects.select_related("unit", "supplier").prefetch_related(
            "instruments"
        ),
        PublicationResource.PAGE: InstitutionalPage.objects.filter(active=True),
        PublicationResource.GUIDING_DOCUMENT: GuidingDocument.objects.select_related(
            "unit", "current_revision"
        ),
        PublicationResource.PLAN: ICTPlan.objects.select_related(
            "unit", "cycle", "current_revision"
        ).prefetch_related("cycle__covered_units", "current_revision__artifacts"),
    }
    return querysets[resource_type]


@navigation_read_required("publication-sources")
def publication_source_list(request: HttpRequest) -> HttpResponse:
    selected_type = request.GET.get("type", "").strip()
    query = request.GET.get("q", "").strip()
    selected_unit = request.GET.get("unit", "").strip()
    selected_types = filter_values(request.GET, "type", allowed=PublicationResource.values)
    selected_type = selected_types[-1] if selected_types else ""

    source_querysets = {
        resource_type: _source_queryset(resource_type)
        for resource_type in (
            PublicationResource.SERVICE,
            PublicationResource.PROCESS,
            PublicationResource.SUPPLIER,
            PublicationResource.CONTRACT,
            PublicationResource.PAGE,
            PublicationResource.GUIDING_DOCUMENT,
            PublicationResource.PLAN,
        )
    }
    scope = active_unit_scope(request.user)
    type_labels = dict(PublicationResource.choices)
    candidates = []
    unit_options: dict[str, str] = {}
    extra_counts = {"local": 0, "institutional": 0}
    for resource_type, queryset in source_querysets.items():
        if selected_type and resource_type not in filter_values(
            request.GET, "type", allowed=PublicationResource.values
        ):
            continue
        for resource in queryset.iterator(chunk_size=200):
            if not any(
                can_prepare_resource(request.user, resource, action=action) for action in ("create", "update")
            ):
                continue
            title = _publication_source_title(resource)
            if query and query.casefold() not in title.casefold():
                continue
            try:
                resource_payload(resource)
            except ValidationError:
                continue
            unit_ids, unit_label = _publication_source_units(resource)
            is_institutional = unit_ids == ["global"]
            if scope is not None:
                if (
                    not is_institutional
                    and scope.unit_ids is not None
                    and not (set(unit_ids) & scope.unit_ids)
                ):
                    continue
                extra_counts["institutional" if is_institutional else "local"] += 1
                if scope.content == "local" and is_institutional:
                    continue
                if scope.content == "institutional" and not is_institutional:
                    continue
            for unit_id in unit_ids:
                if unit_id == "global":
                    unit_options[unit_id] = gettext("Organizational / without unit")
                elif scope is None or scope.unit_ids is None or unit_id in scope.unit_ids:
                    unit = next(
                        (
                            candidate
                            for candidate in (
                                [getattr(resource, "unit", None)]
                                if not isinstance(resource, ICTPlan) or resource.unit_id is not None
                                else list(resource.cycle.covered_units.all())
                            )
                            if candidate and str(candidate.pk) == unit_id
                        ),
                        None,
                    )
                    if unit:
                        unit_options[unit_id] = f"{unit.code} — {unit.name}"
            candidates.append(
                {
                    "resource_type": resource_type,
                    "type_label": type_labels[resource_type],
                    "resource_id": resource.pk,
                    "title": title,
                    "unit_ids": unit_ids,
                    "unit_label": unit_label,
                }
            )
    if scope is not None:
        request.analysis_extra_counts = extra_counts

    selected_units = filter_values(request.GET, "unit", allowed=unit_options)
    selected_unit = selected_units[-1] if selected_units else ""
    if selected_unit:
        candidates = [
            item
            for item in candidates
            if set(filter_values(request.GET, "unit", allowed=unit_options)) & set(item["unit_ids"])
        ]

    existing = {
        (publication.resource_type, publication.resource_id): publication
        for publication in Publication.objects.filter(
            resource_id__in=[item["resource_id"] for item in candidates]
        )
    }
    for item in candidates:
        item["publication"] = existing.get((item["resource_type"], item["resource_id"]))
    candidates.sort(key=lambda item: (item["type_label"].casefold(), item["title"].casefold()))
    ordered_units = sorted(
        unit_options.items(),
        key=lambda item: (item[0] != "global", item[1].casefold()),
    )
    return render(
        request,
        "management/publication_source_list.html",
        {
            "page": _page(request, candidates),
            "query": query,
            "selected_type": selected_type,
            "selected_unit": selected_unit,
            "type_choices": [c for c in PublicationResource.choices if c[0] != PublicationResource.INDICATOR],
            "unit_options": ordered_units,
        },
    )


@capabilities_required(CapabilityCode.PUBLICATIONS_PREPARE)
@require_POST
def publication_prepare(request: HttpRequest, resource_type: str, pk) -> HttpResponse:
    model = RESOURCE_MODELS.get(resource_type)
    if not model:
        raise PermissionDenied
    resource = get_object_or_404(model, pk=pk)
    started = timezone.now()
    try:
        publication = prepare_draft(resource, request.user)
    except ValidationError as exc:
        messages.error(request, _error_message(exc))
        return redirect("management:publication-list")
    if publication.created_at >= started:
        messages.success(request, gettext("Draft created with the authorized public fields."))
    else:
        messages.success(request, gettext("Draft updated."))
    return redirect("management:publication-detail", pk=publication.pk)


@login_required
def publication_plan_preview_download(request: HttpRequest, pk) -> HttpResponse:
    with authorization_only(request.user):
        publication = get_object_or_404(
            scoped_publications(request.user), pk=pk, resource_type=PublicationResource.PLAN
        )
    sees_drafts = can_see_publication_drafts(request.user, publication)
    can_export_draft = sees_drafts and has_publication_capability(
        request.user,
        CapabilityCode.PUBLICATIONS_REVIEW,
        publication,
        action="export",
    )
    scope_ids = _publication_scope_ids(publication)
    can_export_published = any(
        has_action_capability(
            request.user,
            CapabilityCode.PUBLICATIONS_REVIEW,
            "export",
            unit_id=unit_id,
        )
        for unit_id in scope_ids
    ) or (
        scope_ids == {""}
        and has_action_capability(
            request.user,
            CapabilityCode.PUBLICATIONS_REVIEW,
            "export",
        )
    )
    if can_export_draft:
        payload = publication.draft_payload
    elif can_export_published:
        snapshot = publication.snapshots.filter(withdrawn_at__isnull=True).order_by("-revision").first()
        if snapshot is None:
            raise PermissionDenied
        payload = snapshot.payload
        if not payload:
            raise Http404(gettext("The public PDF to this publication is not available."))
    else:
        raise PermissionDenied
    artifact = get_object_or_404(
        PlanningArtifact,
        pk=payload.get("artifact_id"),
        plan_revision_id=payload.get("plan_revision_id"),
        plan_revision__plan_id=publication.resource_id,
        sha256=payload.get("artifact_sha256"),
        state="READY",
        kind__in={PlanningArtifactKind.GENERATED_PUBLIC, PlanningArtifactKind.SIGNED_PUBLIC},
    )
    if not artifact.file:
        raise Http404(gettext("The public PDF to this publication is not available."))
    response = FileResponse(
        artifact.file.open("rb"),
        as_attachment=True,
        filename=artifact.filename,
        content_type="application/pdf",
    )
    response["X-Content-Type-Options"] = "nosniff"
    response["Cache-Control"] = "private, no-store"
    return response


# Plans and guiding documents publish their approved revision: its field labels name those keys too.
REVISION_MODELS = {
    PublicationResource.PLAN: ICTPlanRevision,
    PublicationResource.GUIDING_DOCUMENT: GuidingDocumentRevision,
}

# Payload keys that are not fields of the source (or its revision), named for the reviewer.
PAYLOAD_LABELS = {
    "cnpj": gettext_lazy("Tax identifier"),
    "supplier_cnpj": gettext_lazy("Supplier tax identifier"),
    "supplier_tax_country": gettext_lazy("Supplier tax country"),
    "current_value": gettext_lazy("Current value"),
    "start_date": gettext_lazy("Start date"),
    "end_date": gettext_lazy("End date"),
    "source_url": gettext_lazy("Source link"),
    "has_file": gettext_lazy("File attached"),
    "institutional_themes": gettext_lazy("Institutional themes"),
    "institutional_objectives": gettext_lazy("Institutional objectives"),
    "content": gettext_lazy("Content"),
    "service_ids": gettext_lazy("Linked services"),
    "source_sha256": gettext_lazy("Source file (SHA-256)"),
}

# Identifiers and hashes the reviewer cannot read as content: the fields they stand for are shown.
PAYLOAD_HIDDEN = {
    "plan_id",
    "plan_revision_id",
    "revision_id",
    "artifact_id",
    "artifact_sha256",
    "content_hash",
    "snapshot_sha256",
    "kind_code",
}


def _payload_diff(before: dict, after: dict, *models, resource_type=None) -> list[dict]:
    """The public fields that differ, named by the source's field labels (R3-XCUT-08) and, for keys that
    are not fields, by ``PAYLOAD_LABELS``; identifiers and hashes stay out."""

    def label(key):
        for model in models:
            try:
                return capfirst(model._meta.get_field(key).verbose_name)
            except (AttributeError, FieldDoesNotExist):
                continue
        return capfirst(PAYLOAD_LABELS.get(key) or key.replace("_", " "))

    def value(key, raw):
        # Linked services travel as ids: the reviewer reads their names.
        if key == "service_ids" and raw:
            from governance.models import Service

            return ", ".join(sorted(str(service) for service in Service.objects.filter(pk__in=raw)))
        return payload_label(key, raw, resource_type)

    return [
        {"field": label(key), "before": value(key, before.get(key)), "after": value(key, after.get(key))}
        for key in sorted((set(before) | set(after)) - PAYLOAD_HIDDEN)
        # A code and an older payload's label for it are the same value (R4-XCUT-05).
        if payload_code(key, before.get(key), resource_type)
        != payload_code(key, after.get(key), resource_type)
    ]


@login_required
def publication_detail(request: HttpRequest, pk) -> HttpResponse:
    publication = get_object_or_404(
        scoped_publications(request.user)
        .select_related("reviewer", "submitted_by", "returned_by")
        .prefetch_related("snapshots"),
        pk=pk,
    )
    unit_id = publication_unit_id(publication)
    form = PublicationDraftForm(request.POST or None, instance=publication)
    can_override_owner = is_publication_administrator(request.user, publication)
    if request.method == "POST":
        from governance.services.publication_corrections import sync_confirmation_task
        from work.project_services import lock_graph

        with transaction.atomic():
            lock_graph()
            publication = Publication.objects.select_for_update().get(pk=publication.pk)
            form = PublicationDraftForm(request.POST, instance=publication)
            can_override_owner = is_publication_administrator(request.user, publication)
            can_prepare = has_publication_capability(
                request.user,
                CapabilityCode.PUBLICATIONS_PREPARE,
                publication,
                action="update",
            )
            if (
                publication.state not in {PublicationState.DRAFT, PublicationState.RETURNED}
                or not can_prepare
            ):
                raise PermissionDenied
            if publication.updated_by_id != request.user.pk and not can_override_owner:
                raise PermissionDenied(gettext("Only the current editor can change this draft."))
            if form.is_valid():
                item = form.save(commit=False)
                editor_changed = item.updated_by_id != request.user.pk
                item.updated_by = request.user
                item.save(update_fields=["title", "updated_by", "updated_at"])
                if editor_changed:
                    sync_confirmation_task(item, request.user)
                messages.success(request, gettext("Draft updated."))
                return redirect("management:publication-detail", pk=publication.pk)
    workflow = _workflow_actions(
        request.user,
        state=publication.state,
        reviewer=publication.reviewer,
        review_state=PublicationState.REVIEW,
        roles=(CapabilityCode.PUBLICATIONS_REVIEW,),
        unit_id=unit_id,
        can_edit=(
            publication.state in {PublicationState.DRAFT, PublicationState.RETURNED}
            and (publication.updated_by_id == request.user.pk or can_override_owner)
            and has_publication_capability(
                request.user,
                CapabilityCode.PUBLICATIONS_PREPARE,
                publication,
                action="update",
            )
        ),
        can_submit=(
            publication.state in {PublicationState.DRAFT, PublicationState.RETURNED}
            and (publication.updated_by_id == request.user.pk or can_override_owner)
            and has_publication_capability(
                request.user,
                CapabilityCode.PUBLICATIONS_PREPARE,
                publication,
                action="update",
            )
        ),
        exclude_user_ids={publication.submitted_by_id or request.user.pk},
    )
    if publication.resource_type == PublicationResource.PLAN:
        workflow["reviewer_choices"] = [
            user
            for user in get_user_model()
            .objects.filter(is_active=True)
            .exclude(pk=publication.submitted_by_id or request.user.pk)
            if has_publication_capability(
                user,
                CapabilityCode.PUBLICATIONS_REVIEW,
                publication,
            )
        ]
        workflow["can_decide"] = bool(
            publication.state == PublicationState.REVIEW
            and publication.reviewer_id == request.user.pk
            and all(
                has_publication_capability(
                    request.user,
                    CapabilityCode.PUBLICATIONS_REVIEW,
                    publication,
                    action=action,
                )
                for action in ("approve", "publish")
            )
        )
        workflow["can_reassign"] = bool(
            publication.state == PublicationState.REVIEW
            and is_publication_administrator(request.user, publication)
        )
    current_snapshot = publication.snapshots.filter(withdrawn_at__isnull=True).order_by("-revision").first()
    current_payload = current_snapshot.payload if current_snapshot else {}
    source, source_url, source_changed = _publication_source(publication, request.user)
    # A reader without draft rights sees the published version only (scoped_publications keeps no other).
    sees_drafts = can_see_publication_drafts(request.user, publication)
    from governance.services.publication_corrections import can_request_correction, can_view_request

    correction_requests = (
        [
            item
            for item in publication.correction_requests.select_related("assignee").all()[:10]
            if can_view_request(request.user, item)
        ]
        if sees_drafts
        else []
    )
    latest = publication.snapshots.order_by("-published_at").first()
    model = RESOURCE_MODELS.get(publication.resource_type)
    models = (model, REVISION_MODELS.get(publication.resource_type))
    payload_diff = _payload_diff(
        current_payload, publication.draft_payload, *models, resource_type=publication.resource_type
    )
    # A return belongs to the review cycle it interrupted, not to a later publication.
    show_return = sees_drafts and bool(
        publication.return_reason
        and publication.state not in {PublicationState.PUBLISHED, PublicationState.WITHDRAWN}
        and (latest is None or not publication.returned_at or publication.returned_at > latest.published_at)
    )
    # The reviewer of a resubmission sees what the editor changed since the return: not yet on the
    # returned page itself, where nothing can have changed.
    since_return = (
        show_return and bool(publication.returned_payload) and publication.state != PublicationState.RETURNED
    )
    workflow["preselected_reviewer_id"] = publication.reviewer_id
    return render(
        request,
        "management/publication_detail.html",
        {
            "publication": publication,
            "form": form,
            "workflow": workflow,
            "current_snapshot": current_snapshot,
            "can_withdraw": bool(current_snapshot and can_withdraw_publication(request.user, publication)),
            "sees_drafts": sees_drafts,
            "preview_title": publication.title
            if sees_drafts
            else current_snapshot.title
            if current_snapshot
            else "",
            "preview_payload": publication.draft_payload if sees_drafts else current_payload,
            "payload_diff": payload_diff,
            "source_url": source_url,
            "source_restricted": source is not None and not source_url,
            "can_request_correction": can_request_correction(request.user, publication)
            and source is not None,
            "correction_requests": correction_requests,
            "active_correction_requests": [
                item
                for item in correction_requests
                if item.state
                in {PublicationCorrectionRequest.State.OPEN, PublicationCorrectionRequest.State.ANSWERED}
            ],
            "past_correction_requests": [
                item
                for item in correction_requests
                if item.state
                in {PublicationCorrectionRequest.State.CLOSED, PublicationCorrectionRequest.State.CANCELLED}
            ],
            "source_changed": sees_drafts and source_changed,
            # Under review the draft is frozen; the reviewer returns it instead.
            "can_update_draft": source_changed
            and publication.state != PublicationState.REVIEW
            and can_prepare_resource(request.user, source),
            "show_return": show_return,
            "since_return": since_return,
            "changes_since_return": _payload_diff(
                publication.returned_payload,
                publication.draft_payload,
                *models,
                resource_type=publication.resource_type,
            )
            if since_return
            else [],
        },
    )


def _authorized_publication_or_404(user, pk) -> Publication:
    with authorization_only(user):
        return get_object_or_404(scoped_publications(user), pk=pk)


@capabilities_required(CapabilityCode.PUBLICATIONS_PREPARE, action="update")
@require_POST
def publication_submit(request: HttpRequest, pk) -> HttpResponse:
    publication = _authorized_publication_or_404(request.user, pk)
    try:
        if publication.resource_type == PublicationResource.PLAN:
            reviewer = ModelChoiceField(
                queryset=get_user_model().objects.filter(is_active=True),
                label=gettext("Responsible reviewer"),
            ).clean(request.POST.get("reviewer"))
        else:
            reviewer = _posted_reviewer(
                request,
                roles=(CapabilityCode.PUBLICATIONS_REVIEW,),
                unit_id=publication_unit_id(publication),
                exclude_user_ids={request.user.pk},
            )
        submit_for_review(publication, request.user, reviewer)
        messages.success(request, gettext("Draft sent for review."))
    except ValidationError as exc:
        messages.error(request, "; ".join(exc.messages))
    return redirect("management:publication-detail", pk=pk)


@capabilities_required(CapabilityCode.PUBLICATIONS_REVIEW, action="review")
@require_POST
def publication_return(request: HttpRequest, pk) -> HttpResponse:
    publication = _authorized_publication_or_404(request.user, pk)
    try:
        return_for_revision(publication, request.user, reason=_posted_reason(request))
        messages.warning(request, gettext("Publication returned to the editor."))
    except ValidationError as exc:
        messages.error(request, _error_message(exc))
    return redirect("management:publication-detail", pk=pk)


@capabilities_required(CapabilityCode.PUBLICATIONS_REVIEW, action="approve")
@require_POST
def publication_approve(request: HttpRequest, pk) -> HttpResponse:
    publication = _authorized_publication_or_404(request.user, pk)
    try:
        approve(publication, request.user)
        messages.success(request, gettext("Approved and published version."))
    except ValidationError as exc:
        messages.error(request, "; ".join(exc.messages))
    return redirect("management:publication-detail", pk=pk)


@login_required
@require_POST
def publication_reassign(request: HttpRequest, pk) -> HttpResponse:
    publication = _authorized_publication_or_404(request.user, pk)
    if not is_publication_administrator(request.user, publication):
        raise PermissionDenied
    try:
        if publication.resource_type == PublicationResource.PLAN:
            reviewer = ModelChoiceField(
                queryset=get_user_model().objects.filter(is_active=True),
                label=gettext("Responsible reviewer"),
            ).clean(request.POST.get("reviewer"))
            reason = _posted_reason(request)
        else:
            reviewer, reason = _posted_reassignment(
                request,
                roles=(CapabilityCode.PUBLICATIONS_REVIEW,),
                unit_id=publication_unit_id(publication),
                exclude_user_ids={publication.submitted_by_id},
            )
        reassign_publication(publication, request.user, reviewer, reason=reason)
        messages.success(request, gettext("Revision of the amended publication."))
    except ValidationError as exc:
        messages.error(request, _error_message(exc))
    return redirect("management:publication-detail", pk=pk)


@capabilities_required(CapabilityCode.PUBLICATIONS_REVIEW, action="publish")
@require_POST
def publication_withdraw(request: HttpRequest, pk) -> HttpResponse:
    try:
        withdraw(
            _authorized_publication_or_404(request.user, pk),
            request.user,
            reason=_posted_reason(request),
        )
        messages.success(request, gettext("Publication withdrawn from the portal."))
    except ValidationError as exc:
        messages.error(request, _error_message(exc))
    return redirect("management:publication-detail", pk=pk)
