from __future__ import annotations

from types import SimpleNamespace

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import BadRequest, PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import (
    ProtectedError,
    Q,
)
from django.forms.models import model_to_dict
from django.http import FileResponse, Http404, HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.http import content_disposition_header
from django.utils.text import format_lazy
from django.utils.translation import gettext, gettext_lazy
from django.views.decorators.http import require_POST

from compliance.models import (
    SCFCatalogRelease,
    SCFControl,
)
from compliance.permissions import can_access_compliance
from core.list_filters import (
    PAGE_SIZE,
    apply_sort,
    choice_filter,
    filter_field,
    filter_options,
    filter_values,
    list_filter_context,
    search_filter,
)
from core.models import CapabilityCode
from core.module_access import availability_for_request
from core.navigation import navigation_read_required
from core.permissions import (
    apply_active_unit_scope,
    has_action_capability,
)
from core.review import REVIEW_STEPS, record_transition
from governance.forms import (
    GuidingDocumentForm,
    GuidingDocumentRevisionForm,
    InstitutionalIndicatorTargetForm,
    InstitutionalObjectiveVersionForm,
    InstitutionalThemeForm,
)
from governance.management_views.common import (
    _check_action_unit,
    _error_message,
    _limit_form_units,
    _page,
    _posted_reason,
    _posted_reassignment,
    _posted_reviewer,
    _workflow_actions,
    capabilities_required,
    scoped_governance_records,
)
from governance.models import (
    GuidingDocument,
    GuidingDocumentKind,
    GuidingDocumentRevision,
    GuidingDocumentRevisionState,
    GuidingDocumentSourceKind,
    IndicatorMeasurement,
    InstitutionalIndicatorTarget,
    InstitutionalObjective,
    InstitutionalObjectiveVersion,
    InstitutionalTheme,
    MeasurementState,
)
from governance.services.guiding_documents import (
    EDITABLE_REVISION_STATES,
    approval_body_choices,
    approve_revision,
    can_download_revision,
    create_revision,
    discard_revision,
    downloadable_revisions,
    guiding_document_next_action,
    has_review_in_progress,
    next_revision_number,
    notify_first_publication,
    reassign_revision,
    return_revision,
    revision_authors,
    revisions_awaiting_review,
    revoke_revision,
    submit_revision,
    update_revision,
)


def _scoped_guiding_document_records(queryset, user):
    scoped = scoped_governance_records(queryset, user)
    authorized = queryset.filter(pk__in=scoped.values("pk")).distinct()
    return apply_active_unit_scope(authorized, user)


class _DocumentsWithCatalog:
    """Paginate a catalog entry and documents without loading the whole queryset."""

    def __init__(self, queryset):
        self.queryset = queryset

    def count(self):
        return self.queryset.count() + 1

    def __getitem__(self, bounds):
        start, stop = bounds.start or 0, bounds.stop
        catalog = [SimpleNamespace(is_scf_catalog=True)] if start == 0 else []
        return catalog + list(self.queryset[max(start - 1, 0) : max(stop - 1, 0)])


GUIDING_DOCUMENT_SORT_FIELDS = {
    "code": "code",
    "kind": "kind",
    "owner": ("owner__first_name", "owner__last_name", "owner__username"),
}


@navigation_read_required("guiding_documents")
def guiding_document_list(request: HttpRequest) -> HttpResponse:
    queryset = _scoped_guiding_document_records(
        GuidingDocument.objects.select_related("unit", "owner", "current_revision"),
        request.user,
    )
    query = request.GET.get("q", "").strip()
    kind = request.GET.get("kind", "").strip()
    status_filter = request.GET.get("status", "").strip()
    focus = request.GET.get("focus", "").strip()
    allowed_kinds = {value for value, _ in GuidingDocument._meta.get_field("kind").choices}
    if kind not in {"", *allowed_kinds}:
        kind = ""
    if status_filter not in {"", *GuidingDocumentRevisionState.values}:
        status_filter = ""
    if focus not in {"", "attention", "review"}:
        focus = ""
    revision_filters = Q()
    if query:
        revision_filters &= (
            Q(code__icontains=query)
            | Q(revisions__title__icontains=query)
            | Q(revisions__reference__icontains=query)
        )

    queryset = filter_field(queryset, request.GET, "kind", "kind", default=kind, allowed={"", *allowed_kinds})
    if status_filter:
        revision_filters &= Q(
            revisions__state__in=filter_values(
                request.GET, "status", allowed=GuidingDocumentRevisionState.values
            )
        )
    queryset = queryset.filter(revision_filters).distinct()

    def _filter_focus(queryset, focus):
        if focus == "review":
            queryset = queryset.filter(pk__in=revisions_awaiting_review(request.user).values("document_id"))
        elif focus == "attention":
            today = timezone.localdate()
            queryset = queryset.filter(
                Q(
                    current_revision__state=GuidingDocumentRevisionState.APPROVED,
                    current_revision__next_review__lte=today,
                )
                | Q(
                    current_revision__state=GuidingDocumentRevisionState.APPROVED,
                    current_revision__effective_to__lt=today,
                )
            )
        return queryset

    queryset = filter_options(
        queryset, request.GET, "focus", focus, _filter_focus, allowed={"", "attention", "review"}
    )
    scf_catalog_is_eligible = (
        not status_filter
        and not focus
        and (
            not filter_values(request.GET, "kind")
            or GuidingDocumentKind.FRAMEWORK in filter_values(request.GET, "kind")
        )
        and can_access_compliance(request.user)
        and availability_for_request(request).route_enabled("compliance:catalog-list")
    )
    latest_scf_catalog = (
        SCFCatalogRelease.objects.select_related("imported_by").first() if scf_catalog_is_eligible else None
    )
    catalog_search_text = gettext("scf catalog scf catalog scf secure controls framework")
    if latest_scf_catalog:
        catalog_search_text = f"{catalog_search_text} scf {latest_scf_catalog.version}"
    request.analysis_extra_counts = {"institutional": int(scf_catalog_is_eligible)}
    show_scf_catalog = (
        scf_catalog_is_eligible
        and request.analysis_scope.content != "local"
        and (not query or query.casefold() in catalog_search_text.casefold())
    )
    queryset = apply_sort(queryset, request, GUIDING_DOCUMENT_SORT_FIELDS)
    page = _page(request, _DocumentsWithCatalog(queryset) if show_scf_catalog else queryset)
    filters = list_filter_context(
        clear_url=reverse("management:guiding-document-list"),
        total=page.paginator.count,
        filter_id="guiding-document-filters",
        controls=[
            search_filter(
                "q",
                gettext("Search"),
                query,
                placeholder=gettext("Code, title or reference"),
            ),
            choice_filter(
                "focus",
                gettext("Focus"),
                focus,
                [("attention", gettext("In attention")), ("review", gettext("Awaiting my review"))],
                empty_label=gettext("All documents"),
            ),
            choice_filter(
                "kind",
                gettext("Type"),
                kind,
                GuidingDocument._meta.get_field("kind").choices,
                empty_label=gettext("All types"),
            ),
            choice_filter(
                "status",
                gettext("Workflow"),
                status_filter,
                GuidingDocumentRevisionState.choices,
                empty_label=gettext("All states"),
            ),
        ],
        active_labels=[
            gettext("search: “{value0}”").format(value0=f"{query}") if query else None,
            {
                "attention": gettext("guiding documents in attention"),
                "review": gettext("awaiting my review"),
            }.get(focus),
            dict(GuidingDocument._meta.get_field("kind").choices).get(kind),
            dict(GuidingDocumentRevisionState.choices).get(status_filter),
        ],
    )
    return render(
        request,
        "management/guiding_document_list.html",
        {
            "page": page,
            "query": query,
            "kind": kind,
            "status_filter": status_filter,
            "focus": focus,
            "show_scf_catalog": show_scf_catalog,
            "latest_scf_catalog": latest_scf_catalog if show_scf_catalog else None,
            **filters,
        },
    )


def _guiding_document_for_user(request, pk, *, action=None):
    queryset = GuidingDocument.objects.select_related("unit", "owner", "current_revision")
    if action:
        item = get_object_or_404(queryset, pk=pk)
        if not has_action_capability(
            request.user,
            CapabilityCode.GUIDING_DOCUMENTS_MANAGE,
            action,
            unit_id=str(item.unit_id or ""),
        ):
            raise PermissionDenied
        return item
    return get_object_or_404(_scoped_guiding_document_records(queryset, request.user), pk=pk)


def can_search_controls(request) -> bool:
    """Who reads the control search: compliance readers, or guiding-document readers, with their module on."""
    available = availability_for_request(request)
    compliance_read = available.enabled("compliance") and can_access_compliance(request.user)
    document_read = available.enabled("guiding_documents") and has_action_capability(
        request.user,
        CapabilityCode.GUIDING_DOCUMENTS_MANAGE,
        "read",
    )
    return compliance_read or document_read


def search_controls(params) -> tuple:
    """The release's current controls matching ?q=, in catalog order; no release when ?release= names none.

    The page and the API share it so they find the same controls.
    """
    release_id = params.get("release") or params.get("catalog_release")
    try:
        release = SCFCatalogRelease.objects.filter(pk=release_id).first() if release_id else None
    except (ValidationError, ValueError):
        release = None
    if release is None:
        return None, "", SCFControl.objects.none()
    query = params.get("q", "").strip()
    controls = SCFControl.objects.filter(release=release, deprecated=False).select_related("domain")
    if query:
        controls = controls.filter(
            Q(code__icontains=query)
            | Q(title__icontains=query)
            | Q(domain__name__icontains=query)
            | Q(domain__code__icontains=query)
        )
    return release, query, controls.order_by("source_order", "code")


@login_required
def control_search(request: HttpRequest) -> HttpResponse:
    if not can_search_controls(request):
        raise PermissionDenied
    release, query, controls = search_controls(request.GET)
    if release is None:
        return render(
            request,
            "management/_control_search_results.html",
            {"missing_release": True},
        )
    page = Paginator(controls, PAGE_SIZE).get_page(request.GET.get("page"))
    selected = set(request.GET.getlist("controls") + request.GET.getlist("control"))
    for item in page.object_list:
        item.selected = str(item.pk) in selected
    return render(
        request,
        "management/_control_search_results.html",
        {
            "page": page,
            "query": query,
            "release_id": release.pk,
            "search_url": reverse("management:control-search"),
        },
    )


@capabilities_required(CapabilityCode.GUIDING_DOCUMENTS_MANAGE)
def guiding_document_edit(request: HttpRequest, pk=None) -> HttpResponse:
    if pk is None and not has_action_capability(
        request.user,
        CapabilityCode.GUIDING_DOCUMENTS_MANAGE,
        "create",
    ):
        raise PermissionDenied
    item = _guiding_document_for_user(request, pk, action="update") if pk else None
    initial = None
    source_id = request.GET.get("source") if item is None else None
    if source_id:
        from compliance.models import SCFReferenceSource

        try:
            source = get_object_or_404(SCFReferenceSource, pk=source_id)
        except ValidationError as exc:
            raise BadRequest(gettext("Invalid reference source.")) from exc
        initial = {
            "code": source.key[:80],
            "kind": "FRAMEWORK",
            "owner": request.user,
        }
    form = GuidingDocumentForm(request.POST or None, instance=item, initial=initial)
    _limit_form_units(
        form,
        request.user,
        CapabilityCode.GUIDING_DOCUMENTS_MANAGE,
        action="update" if item else "create",
    )
    if request.method == "POST" and form.is_valid():
        unit = form.cleaned_data["unit"]
        if not has_action_capability(
            request.user,
            CapabilityCode.GUIDING_DOCUMENTS_MANAGE,
            "create" if item is None else "update",
            unit_id=str(unit.pk) if unit else "",
        ):
            raise PermissionDenied
        document = form.save(commit=False)
        document.full_clean()
        document.save()
        # Made publishable after its approval: the editors hear of it as on approval.
        notify_first_publication(document, request.user)
        messages.success(request, gettext("Guiding document saved."))
        if item is None:
            target = reverse("management:guiding-document-revision-create", args=[document.pk])
            if source_id:
                target = f"{target}?source={source_id}"
            return redirect(target)
        return redirect("management:guiding-document-detail", pk=document.pk)
    return render(
        request,
        "management/form.html",
        {
            "form": form,
            "title": gettext_lazy("Reference document"),
            "cancel_url": (
                reverse("management:guiding-document-detail", args=[item.pk])
                if item
                else reverse("management:guiding-document-list")
            ),
        },
    )


def _latest_approved_measurements_by_year(indicator_ids: list) -> dict:
    """Map (indicator, year) to the latest approved measurement for that year."""
    if not indicator_ids:
        return {}
    latest: dict = {}
    measurements = (
        IndicatorMeasurement.objects.filter(
            indicator_id__in=indicator_ids,
            state=MeasurementState.APPROVED,
        )
        .select_related("indicator")
        .order_by("period_end", "period_start")
    )
    for measurement in measurements:
        anchor = measurement.period_end or measurement.period_start
        if anchor:
            latest[(measurement.indicator_id, anchor.year)] = measurement
    return latest


@login_required
def guiding_document_detail(request: HttpRequest, pk) -> HttpResponse:
    item = _guiding_document_for_user(request, pk)
    from governance.catalog_versions import item_context

    catalog_context = item_context(request, "guiding_document", item)
    if catalog_context["catalog_tab"] == "versions":
        return render(request, "management/catalog_versions.html", catalog_context)
    revisions = list(
        item.revisions.select_related(
            "catalog_release",
            "approval_body",
            "created_by",
            "submitted_by",
            "reviewer",
            "returned_by",
            "approved_by",
        ).prefetch_related(
            "controls",
            "institutional_objective_versions__objective",
            "institutional_objective_versions__theme",
            "institutional_objective_versions__indicator_targets__indicator__unit_of_measure",
            "institutional_themes",
        )
    )
    editable_states = {GuidingDocumentRevisionState.DRAFT, GuidingDocumentRevisionState.RETURNED}
    actions = {
        action: has_action_capability(
            request.user, CapabilityCode.GUIDING_DOCUMENTS_MANAGE, action, unit_id=str(item.unit_id or "")
        )
        for action in ("create", "update", "delete", "publish")
    }
    can_create_revision = actions["create"] and not any(
        revision.state in {*editable_states, GuidingDocumentRevisionState.REVIEW} for revision in revisions
    )
    selected_revision = None
    if request.GET.get("revision"):
        selected_revision = next((r for r in revisions if str(r.pk) == request.GET["revision"]), None)
        if selected_revision is None:
            raise Http404(gettext("Revision missing in this document."))
        revisions = [selected_revision]
    if item.kind == GuidingDocumentKind.INSTITUTIONAL_PLAN:
        objective_ids = {
            version.objective_id
            for revision in revisions
            for version in revision.institutional_objective_versions.all()
        }
        projects_by_objective: dict = {}
        if objective_ids:
            from work.models import ProjectStatus
            from work.permissions import project_queryset_for_user

            for project in (
                project_queryset_for_user(request.user)
                .filter(institutional_objective_id__in=objective_ids)
                .exclude(status=ProjectStatus.CANCELLED)
                .order_by("planned_end")
            ):
                projects_by_objective.setdefault(project.institutional_objective_id, []).append(project)
        # COSO ERM 14: the risks each objective carries, as far as the reader may see them.
        risks_by_objective: dict = {}
        if objective_ids:
            from governance.services.institutional_risks import visible_risks

            for risk in (
                visible_risks(request.user)
                .filter(objectives__in=objective_ids)
                .exclude(status="CLOSED")
                .prefetch_related("objectives")
                .distinct()
                .order_by("code")
            ):
                for objective in risk.objectives.all():
                    if objective.pk in objective_ids:
                        risks_by_objective.setdefault(objective.pk, []).append(risk)
        approved_measurements = _latest_approved_measurements_by_year(
            [
                target.indicator_id
                for revision in revisions
                for version in revision.institutional_objective_versions.all()
                for target in version.indicator_targets.all()
            ]
        )
    else:
        projects_by_objective = {}
        risks_by_objective = {}
        approved_measurements = {}
    for revision in revisions:
        versions = list(revision.institutional_objective_versions.all())
        revision.ui_institutional_objectives = versions
        revision.ui_institutional_themes = list(revision.institutional_themes.all())
        theme_groups: list[tuple] = []
        for theme in revision.ui_institutional_themes:
            themed = [version for version in versions if version.theme_id == theme.pk]
            if themed:
                theme_groups.append((theme, themed))
        unthemed = [version for version in versions if version.theme_id is None]
        if unthemed:
            theme_groups.append((None, unthemed))
        revision.ui_theme_groups = theme_groups
        for version in versions:
            version.ui_targets = []
            for target in version.indicator_targets.all():
                measurement = approved_measurements.get((target.indicator_id, target.fiscal_year))
                version.ui_targets.append(
                    {"target": target, "measurement": measurement, "summary": target.progress(measurement)}
                )
            version.ui_projects = projects_by_objective.get(version.objective_id, [])
            version.ui_risks = risks_by_objective.get(version.objective_id, [])
        revision.workflow = _workflow_actions(
            request.user,
            state=revision.state,
            reviewer=revision.reviewer,
            review_state=GuidingDocumentRevisionState.REVIEW,
            roles=(CapabilityCode.GUIDING_DOCUMENTS_REVIEW,),
            unit_id=item.unit_id,
            can_edit=(
                revision.state
                in {
                    GuidingDocumentRevisionState.DRAFT,
                    GuidingDocumentRevisionState.RETURNED,
                }
                and has_action_capability(
                    request.user,
                    CapabilityCode.GUIDING_DOCUMENTS_MANAGE,
                    "update",
                    unit_id=str(item.unit_id or ""),
                )
            ),
            can_submit=(
                revision.state
                in {
                    GuidingDocumentRevisionState.DRAFT,
                    GuidingDocumentRevisionState.RETURNED,
                }
                and has_action_capability(
                    request.user,
                    CapabilityCode.GUIDING_DOCUMENTS_MANAGE,
                    "publish",
                    unit_id=str(item.unit_id or ""),
                )
            ),
            exclude_user_ids=revision_authors(revision) | {revision.submitted_by_id or request.user.pk},
            approval_action="approve",
        )
        revision.workflow["can_create"] = revision.state in editable_states and actions["create"]
        revision.workflow["can_delete"] = revision.state in editable_states and actions["delete"]
        revision.workflow["can_change_content"] = (
            revision.workflow["can_edit"] or revision.workflow["can_delete"]
        )
    from compliance.services.scf_loader import active_scf_release

    active_release = active_scf_release()
    upgrade_catalog_release = None
    if (
        can_create_revision
        and item.kind != GuidingDocumentKind.INSTITUTIONAL_PLAN
        and item.current_revision_id
        and item.current_revision.catalog_release_id
        and active_release is not None
        and (
            item.current_revision.catalog_release.version_year,
            item.current_revision.catalog_release.version_minor,
        )
        < (active_release.version_year, active_release.version_minor)
    ):
        upgrade_catalog_release = active_release
    return render(
        request,
        "management/guiding_document_detail.html",
        {
            **catalog_context,
            "item": item,
            "selected_revision": selected_revision,
            "display_revision": selected_revision or item.current_revision,
            "revisions": revisions,
            "can_manage": actions["update"],
            "can_create_revision": can_create_revision,
            "upgrade_catalog_release": upgrade_catalog_release,
            # A selected past revision is history: the next action belongs to the full page.
            "next_action": None
            if selected_revision
            else guiding_document_next_action(item, revisions, can_revise=can_create_revision),
            "workflow_steps": REVIEW_STEPS,
            "can_revoke": actions["publish"],
            "downloadable_revisions": downloadable_revisions(request.user, item, revisions),
            "can_publish": has_action_capability(
                request.user,
                CapabilityCode.PUBLICATIONS_PREPARE,
                "update",
                unit_id=str(item.unit_id or ""),
            ),
        },
    )


@capabilities_required(CapabilityCode.GUIDING_DOCUMENTS_MANAGE)
def guiding_document_revision_edit(request: HttpRequest, document_pk, pk=None) -> HttpResponse:
    creating = pk is None
    document = _guiding_document_for_user(
        request,
        document_pk,
        action="create" if creating else "update",
    )
    revision = None if creating else get_object_or_404(document.revisions, pk=pk)
    if revision and revision.state not in EDITABLE_REVISION_STATES:
        raise PermissionDenied(gettext("Only editable revisions can be changed."))
    if revision is None and has_review_in_progress(document):
        messages.error(request, gettext("The document already has a review in progress."))
        return redirect("management:guiding-document-detail", pk=document.pk)
    initial = {}
    if revision is None and request.GET.get("source"):
        from compliance.models import SCFReferenceSource

        try:
            source = get_object_or_404(SCFReferenceSource, pk=request.GET["source"])
        except ValidationError as exc:
            raise BadRequest(gettext("Invalid reference source.")) from exc
        initial = {
            "title": source.name,
            "summary": source.raw_header,
            "issuer": source.name,
            "reference": source.key,
            "catalog_release": source.release,
            "controls": SCFControl.objects.filter(
                release=source.release,
                reference_mappings__reference__source=source,
            ).distinct(),
            "source_kind": GuidingDocumentSourceKind.LINK,
        }
    elif revision is None and document.current_revision_id:
        # A new revision starts from the current one; the file, hashes and approval are its own.
        initial = model_to_dict(
            document.current_revision,
            fields=[
                "title",
                "summary",
                "mission",
                "vision",
                "values",
                "issuer",
                "reference",
                "jurisdiction",
                "approval_body",
                "catalog_release",
                "controls",
                "source_kind",
                "url",
            ],
        )
        if request.GET.get("target_release") and document.kind != GuidingDocumentKind.INSTITUTIONAL_PLAN:
            from compliance.models import SCFCatalogRelease
            from compliance.services.scf_equivalence import resolve_target_control

            try:
                target_release = get_object_or_404(SCFCatalogRelease, pk=request.GET["target_release"])
            except ValidationError as exc:
                raise BadRequest(gettext("Invalid SCF catalog version.")) from exc
            mapped = []
            seen_ids = set()
            renamed_pairs: list[str] = []
            deprecated_codes: list[str] = []
            removed_codes: list[str] = []
            for old_ctrl in document.current_revision.controls.all():
                target_ctrl, _ = resolve_target_control(old_ctrl, target_release)
                if target_ctrl is None:
                    removed_codes.append(old_ctrl.code)
                elif target_ctrl.deprecated:
                    deprecated_codes.append(target_ctrl.code)
                elif target_ctrl.pk not in seen_ids:
                    seen_ids.add(target_ctrl.pk)
                    mapped.append(target_ctrl)
                    if target_ctrl.code != old_ctrl.code:
                        renamed_pairs.append(f"{old_ctrl.code} → {target_ctrl.code}")
            deprecated_codes.sort()
            removed_codes.sort()
            initial["catalog_release"] = target_release
            initial["controls"] = mapped
            if request.method == "GET":
                messages.info(
                    request,
                    gettext(
                        "Pre-mapped {count} controls for SCF {version}. Review and submit for normal governance approval."
                    ).format(count=len(mapped), version=target_release.version),
                )
                if renamed_pairs:
                    messages.info(
                        request,
                        gettext("Controls automatically mapped by identical content: {pairs}.").format(
                            pairs=", ".join(renamed_pairs)
                        ),
                    )
                if deprecated_codes:
                    messages.warning(
                        request,
                        gettext("Deprecated controls excluded in SCF {version}: {codes}.").format(
                            version=target_release.version, codes=", ".join(deprecated_codes)
                        ),
                    )
                if removed_codes:
                    messages.warning(
                        request,
                        gettext("Controls not found in SCF {version}: {codes}.").format(
                            version=target_release.version, codes=", ".join(removed_codes)
                        ),
                    )
    if revision is None:
        revision = GuidingDocumentRevision(
            document=document, revision=next_revision_number(document), created_by=request.user
        )
    form = GuidingDocumentRevisionForm(
        request.POST or None,
        request.FILES or None,
        instance=revision,
        initial=initial,
    )
    form.fields["approval_body"].queryset = approval_body_choices(document, request.user)
    if request.method == "POST" and form.is_valid():
        saved = form.save(commit=False)
        save = create_revision if creating else update_revision
        try:
            save(
                saved,
                request.user,
                controls=form.cleaned_data.get("controls", () if creating else None),
                source_kind=saved.source_kind,
                upload=request.FILES.get("file"),
                # A stale link in the hidden field does not count against a PDF revision.
                url=saved.url if saved.source_kind == GuidingDocumentSourceKind.LINK else "",
            )
        except ValidationError as exc:
            form.add_error(None, exc)
        else:
            messages.success(request, gettext("Review of the document saved as draft."))
            return redirect("management:guiding-document-detail", pk=document.pk)
    return render(
        request,
        "management/form.html",
        {
            "form": form,
            "title": format_lazy(gettext_lazy("Revision of {value0}"), value0=f"{document.code}"),
            "cancel_url": reverse("management:guiding-document-detail", args=[document.pk]),
        },
    )


@login_required
@require_POST
def guiding_document_revision_submit(request: HttpRequest, pk) -> HttpResponse:
    revision = get_object_or_404(GuidingDocumentRevision.objects.select_related("document"), pk=pk)
    _guiding_document_for_user(request, revision.document_id)
    try:
        reviewer = _posted_reviewer(
            request,
            roles=(CapabilityCode.GUIDING_DOCUMENTS_REVIEW,),
            unit_id=revision.document.unit_id,
            exclude_user_ids=revision_authors(revision) | {request.user.pk},
        )
        submit_revision(revision, request.user, reviewer)
    except (ValidationError, PermissionDenied) as exc:
        messages.error(request, _error_message(exc) if isinstance(exc, ValidationError) else str(exc))
    else:
        messages.success(request, gettext("Review sent for independent approval."))
    return redirect("management:guiding-document-detail", pk=revision.document_id)


@login_required
@require_POST
def guiding_document_revision_return(request: HttpRequest, pk) -> HttpResponse:
    revision = get_object_or_404(GuidingDocumentRevision.objects.select_related("document"), pk=pk)
    _guiding_document_for_user(request, revision.document_id)
    try:
        return_revision(revision, request.user, reason=_posted_reason(request))
    except (ValidationError, PermissionDenied) as exc:
        messages.error(request, _error_message(exc) if isinstance(exc, ValidationError) else str(exc))
    else:
        messages.success(request, gettext("Document revision returned for correction."))
    return redirect("management:guiding-document-detail", pk=revision.document_id)


@login_required
@require_POST
def guiding_document_revision_approve(request: HttpRequest, pk) -> HttpResponse:
    revision = get_object_or_404(GuidingDocumentRevision.objects.select_related("document"), pk=pk)
    _guiding_document_for_user(request, revision.document_id)
    try:
        approve_revision(revision, request.user)
    except (ValidationError, PermissionDenied) as exc:
        messages.error(request, _error_message(exc) if isinstance(exc, ValidationError) else str(exc))
    else:
        messages.success(request, gettext("Document revision approved."))
    return redirect("management:guiding-document-detail", pk=revision.document_id)


@login_required
@require_POST
def guiding_document_revision_reassign(request: HttpRequest, pk) -> HttpResponse:
    revision = get_object_or_404(GuidingDocumentRevision.objects.select_related("document"), pk=pk)
    _guiding_document_for_user(request, revision.document_id)
    _check_action_unit(
        request.user,
        revision.document.unit_id,
        "reassign",
        CapabilityCode.GUIDING_DOCUMENTS_REVIEW,
    )
    try:
        reviewer, reason = _posted_reassignment(
            request,
            roles=(CapabilityCode.GUIDING_DOCUMENTS_REVIEW,),
            unit_id=revision.document.unit_id,
            exclude_user_ids=revision_authors(revision),
        )
        reassign_revision(revision, request.user, reviewer, reason=reason)
        messages.success(request, gettext("Reviewer of the revised document."))
    except ValidationError as exc:
        messages.error(request, _error_message(exc))
    return redirect("management:guiding-document-detail", pk=revision.document_id)


@login_required
@require_POST
def guiding_document_revision_discard(request: HttpRequest, pk) -> HttpResponse:
    revision = get_object_or_404(GuidingDocumentRevision.objects.select_related("document"), pk=pk)
    _guiding_document_for_user(request, revision.document_id)
    try:
        discard_revision(revision, request.user)
    except (ValidationError, ProtectedError) as exc:
        messages.error(
            request,
            _error_message(exc)
            if isinstance(exc, ValidationError)
            else gettext("This revision cannot be discarded because other records reference it."),
        )
    else:
        messages.success(request, gettext("Draft revision discarded."))
    return redirect("management:guiding-document-detail", pk=revision.document_id)


@login_required
@require_POST
def guiding_document_revision_revoke(request: HttpRequest, pk) -> HttpResponse:
    revision = get_object_or_404(GuidingDocumentRevision.objects.select_related("document"), pk=pk)
    _guiding_document_for_user(request, revision.document_id)
    try:
        revoke_revision(revision, request.user, reason=_posted_reason(request))
    except (ValidationError, PermissionDenied) as exc:
        messages.error(request, _error_message(exc) if isinstance(exc, ValidationError) else str(exc))
    else:
        messages.success(request, gettext("Revision of the revoked document and publication withdrawn."))
    return redirect("management:guiding-document-detail", pk=revision.document_id)


@login_required
def guiding_document_revision_download(request: HttpRequest, pk) -> HttpResponse:
    revision = get_object_or_404(GuidingDocumentRevision.objects.select_related("document"), pk=pk)
    _guiding_document_for_user(request, revision.document_id)
    if not can_download_revision(request.user, revision):
        raise PermissionDenied
    if not revision.file:
        raise Http404
    from governance.services.artifacts import ArtifactIntegrityError, verified_file

    try:
        snapshot = verified_file(
            revision, expected=revision.source_sha256, actor=request.user, request=request
        )
    except ArtifactIntegrityError:
        return HttpResponse("Artifact integrity verification failed.", status=409)
    response = FileResponse(snapshot, content_type="application/pdf")
    response["Content-Disposition"] = content_disposition_header(
        True, revision.original_name or f"{revision.document.code}.pdf"
    )
    response["X-Content-Type-Options"] = "nosniff"
    response["Cache-Control"] = "private, no-store"
    return response


@login_required
def institutional_objective_version_edit(
    request: HttpRequest,
    revision_pk,
    pk=None,
) -> HttpResponse:
    revision = get_object_or_404(
        GuidingDocumentRevision.objects.select_related("document"),
        pk=revision_pk,
        document__kind=GuidingDocumentKind.INSTITUTIONAL_PLAN,
    )
    document = _guiding_document_for_user(
        request,
        revision.document_id,
        action="update" if pk else "create",
    )
    if revision.state not in {
        GuidingDocumentRevisionState.DRAFT,
        GuidingDocumentRevisionState.RETURNED,
    }:
        raise PermissionDenied(gettext("The organizational objectives of this review are immutable."))
    item = (
        get_object_or_404(
            InstitutionalObjectiveVersion,
            pk=pk,
            document_revision=revision,
        )
        if pk
        else None
    )
    form = InstitutionalObjectiveVersionForm(request.POST or None, instance=item)
    form.fields["theme"].queryset = revision.institutional_themes.order_by("sort_order", "code")
    if item is None:
        used_ids = revision.institutional_objective_versions.values_list("objective_id", flat=True)
        form.fields["existing_objective"].queryset = (
            InstitutionalObjective.objects.filter(document=document).exclude(pk__in=used_ids).order_by("code")
        )
    if request.method == "POST" and form.is_valid():
        try:
            with transaction.atomic():
                saved = form.save(commit=False)
                if item is None:
                    objective = form.cleaned_data.get("existing_objective")
                    if objective is None:
                        objective = InstitutionalObjective.objects.create(
                            document=document,
                            code=form.cleaned_data["new_code"],
                        )
                    saved.objective = objective
                    saved.document_revision = revision
                saved.save()
                record_transition(revision, request.user, "EDIT")
        except ValidationError as exc:
            form.add_error(None, _error_message(exc))
        else:
            messages.success(request, gettext("Organizational strategic goal saved."))
            return redirect("management:guiding-document-detail", pk=document.pk)
    return render(
        request,
        "management/form.html",
        {
            "form": form,
            "title": gettext_lazy("Organizational strategic objective"),
            "cancel_url": reverse("management:guiding-document-detail", args=[document.pk]),
        },
    )


@capabilities_required(CapabilityCode.GUIDING_DOCUMENTS_MANAGE, action="delete")
@require_POST
def institutional_objective_version_delete(request: HttpRequest, pk) -> HttpResponse:
    item = get_object_or_404(
        InstitutionalObjectiveVersion.objects.select_related("document_revision__document"),
        pk=pk,
    )
    document = _guiding_document_for_user(
        request,
        item.document_revision.document_id,
        action="delete",
    )
    try:
        with transaction.atomic():
            item.delete()
            record_transition(item.document_revision, request.user, "EDIT")
    except ValidationError as exc:
        messages.error(request, _error_message(exc))
    except ProtectedError:
        messages.error(
            request,
            gettext(
                "The organizational objective has linked indicators or alignments; unlink them before deleting."
            ),
        )
    else:
        messages.success(request, gettext("Strategic organizational objective removed."))
    return redirect("management:guiding-document-detail", pk=document.pk)


@login_required
def institutional_theme_edit(request: HttpRequest, revision_pk, pk=None) -> HttpResponse:
    revision = get_object_or_404(
        GuidingDocumentRevision.objects.select_related("document"),
        pk=revision_pk,
        document__kind=GuidingDocumentKind.INSTITUTIONAL_PLAN,
    )
    document = _guiding_document_for_user(
        request,
        revision.document_id,
        action="update" if pk else "create",
    )
    if revision.state not in {
        GuidingDocumentRevisionState.DRAFT,
        GuidingDocumentRevisionState.RETURNED,
    }:
        raise PermissionDenied(gettext("The themes of this review are unchangeable."))
    item = get_object_or_404(InstitutionalTheme, pk=pk, document_revision=revision) if pk else None
    form = InstitutionalThemeForm(request.POST or None, instance=item)
    if request.method == "POST" and form.is_valid():
        saved = form.save(commit=False)
        saved.document_revision = revision
        try:
            with transaction.atomic():
                saved.save()
                record_transition(revision, request.user, "EDIT")
        except ValidationError as exc:
            form.add_error(None, _error_message(exc))
        else:
            messages.success(request, gettext("Strategic theme saved."))
            return redirect("management:guiding-document-detail", pk=document.pk)
    return render(
        request,
        "management/form.html",
        {
            "form": form,
            "title": gettext_lazy("Organizational strategic theme or axis"),
            "cancel_url": reverse("management:guiding-document-detail", args=[document.pk]),
        },
    )


@capabilities_required(CapabilityCode.GUIDING_DOCUMENTS_MANAGE, action="delete")
@require_POST
def institutional_theme_delete(request: HttpRequest, pk) -> HttpResponse:
    item = get_object_or_404(
        InstitutionalTheme.objects.select_related("document_revision__document"),
        pk=pk,
    )
    document = _guiding_document_for_user(
        request,
        item.document_revision.document_id,
        action="delete",
    )
    try:
        with transaction.atomic():
            item.delete()
            record_transition(item.document_revision, request.user, "EDIT")
    except ValidationError as exc:
        messages.error(request, _error_message(exc))
    except ProtectedError:
        messages.error(
            request,
            gettext("The theme has linked organizational objectives; unlink them before deleting."),
        )
    else:
        messages.success(request, gettext("Strategic theme removed."))
    return redirect("management:guiding-document-detail", pk=document.pk)


@login_required
def institutional_indicator_target_edit(
    request: HttpRequest,
    version_pk,
    pk=None,
) -> HttpResponse:
    version = get_object_or_404(
        InstitutionalObjectiveVersion.objects.select_related("document_revision__document", "objective"),
        pk=version_pk,
        document_revision__document__kind=GuidingDocumentKind.INSTITUTIONAL_PLAN,
    )
    document = _guiding_document_for_user(
        request,
        version.document_revision.document_id,
        action="update" if pk else "create",
    )
    if version.document_revision.state not in {
        GuidingDocumentRevisionState.DRAFT,
        GuidingDocumentRevisionState.RETURNED,
    }:
        raise PermissionDenied(gettext("The goals of this review are immutable."))
    item = (
        get_object_or_404(
            InstitutionalIndicatorTarget,
            pk=pk,
            institutional_objective_version=version,
        )
        if pk
        else None
    )
    form = InstitutionalIndicatorTargetForm(
        request.POST or None,
        instance=item,
        objective_version=version,
        user=request.user,
    )
    if request.method == "POST" and form.is_valid():
        saved = form.save(commit=False)
        saved.institutional_objective_version = version
        try:
            with transaction.atomic():
                saved.save()
                record_transition(version.document_revision, request.user, "EDIT")
        except ValidationError as exc:
            form.add_error(None, _error_message(exc))
        else:
            messages.success(request, gettext("Annual indicator target saved."))
            return redirect("management:guiding-document-detail", pk=document.pk)
    return render(
        request,
        "management/form.html",
        {
            "form": form,
            "title": format_lazy(
                gettext_lazy("Annual target (KR) of the organizational objective {value0}"),
                value0=f"{version.objective.code}",
            ),
            "cancel_url": reverse("management:guiding-document-detail", args=[document.pk]),
        },
    )


@capabilities_required(CapabilityCode.GUIDING_DOCUMENTS_MANAGE, action="delete")
@require_POST
def institutional_indicator_target_delete(request: HttpRequest, pk) -> HttpResponse:
    item = get_object_or_404(
        InstitutionalIndicatorTarget.objects.select_related(
            "institutional_objective_version__document_revision__document"
        ),
        pk=pk,
    )
    document = _guiding_document_for_user(
        request,
        item.institutional_objective_version.document_revision.document_id,
        action="delete",
    )
    try:
        with transaction.atomic():
            item.delete()
            record_transition(item.institutional_objective_version.document_revision, request.user, "EDIT")
    except ValidationError as exc:
        messages.error(request, _error_message(exc))
    else:
        messages.success(request, gettext("Annual indicator target removed."))
    return redirect("management:guiding-document-detail", pk=document.pk)
