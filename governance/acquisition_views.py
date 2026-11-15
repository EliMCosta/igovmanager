import csv
import io
from decimal import Decimal, InvalidOperation
from functools import wraps

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ObjectDoesNotExist, PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import F, Q
from django.http import FileResponse, Http404, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext as _
from django.utils.translation import pgettext

from core.forms import person_label
from core.issues import Issue
from core.list_filters import PAGE_SIZE
from core.localization import format_date, format_money, format_quantity
from core.models import BackgroundJob
from core.permissions import has_action_capability
from governance.acquisition_forms import (
    AcceptanceForm,
    CatalogForm,
    ConsumptionForm,
    ContractCeilingForm,
    ItemForm,
    OperationForm,
    ProfileForm,
    ReversalForm,
    SupplyTermsForm,
    UploadForm,
)
from governance.acquisition_models import (
    QUALIFICATION_FIELDS,
    AcquisitionAcceptance,
    AcquisitionCatalog,
    AcquisitionCatalogItem,
    AcquisitionCatalogVersion,
    AcquisitionClassification,
    AcquisitionCompatibility,
    AcquisitionConsumption,
    AcquisitionContractCeiling,
    AcquisitionImportProfile,
    AcquisitionItem,
    AcquisitionItemSource,
    AcquisitionOperation,
    AcquisitionSupplyTerms,
)
from governance.models import PlanningAction, action_lineage
from governance.services import acquisition_execution as execution
from governance.services import acquisitions as service
from governance.services.contracts import ensure_contract_open


def catalog_view(fn):
    @login_required
    @wraps(fn)
    def wrapped(request, *args, **kwargs):
        service.require(request.user)
        try:
            return fn(request, *args, **kwargs)
        except ObjectDoesNotExist as exc:
            raise Http404 from exc
        except ValidationError as exc:
            return HttpResponse("; ".join(exc.messages), status=400, content_type="text/plain; charset=utf-8")

    return wrapped


def _form(request, form, title, cancel, description=""):
    return render(
        request,
        "management/form.html",
        {"form": form, "title": title, "cancel_url": cancel, "description": description},
    )


def _permissions(request):
    return {
        f"can_{action}": has_action_capability(
            request.user, service.CAPABILITY, action, unit_id="" if action in ("import", "publish") else None
        )
        for action in ("import", "publish", "execute")
    }


@catalog_view
def catalog_list(request):
    query = request.GET.get("q", "")
    catalogs = AcquisitionCatalog.objects.filter(name__icontains=query)
    profiles = AcquisitionImportProfile.objects.order_by("name")
    if request.GET.get("nature"):
        catalogs = catalogs.filter(nature=request.GET["nature"])
    return render(
        request,
        "management/acquisition_catalogs.html",
        {
            "page": Paginator(catalogs, PAGE_SIZE).get_page(request.GET.get("page")),
            "profiles": profiles,
            "q": query,
            **_permissions(request),
        },
    )


@catalog_view
def catalog_edit(request, pk=None):
    service.require(request.user, "import", shared=True)
    catalog = get_object_or_404(AcquisitionCatalog, pk=pk) if pk else AcquisitionCatalog()
    form = CatalogForm(request.POST or None, instance=catalog)
    if request.method == "POST" and form.is_valid():
        try:
            # ModelForm has updated its instance; service compares against persisted identity.
            existing = AcquisitionCatalog.objects.get(pk=pk) if pk else AcquisitionCatalog()
            catalog = service.save_catalog(request.user, existing, form.cleaned_data)
            return redirect("management:acquisition-catalog-detail", pk=catalog.pk)
        except ValidationError as exc:
            form.add_error(None, exc)
    return _form(request, form, _("Acquisition catalog"), reverse("management:acquisition-catalog-list"))


@catalog_view
def profile_edit(request, pk=None):
    service.require(request.user, "import", shared=True)
    profile = get_object_or_404(AcquisitionImportProfile, pk=pk) if pk else AcquisitionImportProfile()
    form = ProfileForm(request.POST or None, profile=profile if pk else None)
    if request.method == "POST" and form.is_valid():
        try:
            service.save_profile(request.user, profile, form.cleaned_data)
            return redirect("management:acquisition-catalog-list")
        except ValidationError as exc:
            form.add_error(None, exc)
    return _form(request, form, _("Import profile"), reverse("management:acquisition-catalog-list"))


def _browse(request, version):
    query = request.GET.get("q", "")
    node = (
        get_object_or_404(AcquisitionClassification, pk=request.GET["classification"], version=version)
        if request.GET.get("classification")
        else None
    )
    nodes = AcquisitionClassification.objects.filter(version=version, parent=node).order_by("code", "pk")
    items = AcquisitionCatalogItem.objects.filter(version=version)
    if node:
        items = service.in_classification(items, node)
    if query:
        items = items.filter(Q(normalized_code__icontains=query) | Q(description__icontains=query))
    return {
        "page": Paginator(items, PAGE_SIZE).get_page(request.GET.get("page")),
        "nodes": Paginator(nodes, PAGE_SIZE).get_page(request.GET.get("nodes_page")),
        "node": node,
        "q": query,
    }


@catalog_view
def catalog_detail(request, pk):
    catalog = get_object_or_404(AcquisitionCatalog.objects.select_related("current_version"), pk=pk)
    return render(
        request,
        "management/acquisition_catalog.html",
        {
            "catalog": catalog,
            "versions": Paginator(catalog.versions.all(), PAGE_SIZE).get_page(
                request.GET.get("versions_page")
            ),
            **_browse(request, catalog.current_version),
            **_permissions(request),
        },
    )


@catalog_view
def upload(request, pk):
    service.require(request.user, "import", shared=True)
    catalog = get_object_or_404(AcquisitionCatalog, pk=pk)
    form = UploadForm(request.POST or None, request.FILES or None)
    if request.method == "POST" and form.is_valid():
        try:
            version = service.upload(
                request.user, catalog, form.cleaned_data["file"], form.cleaned_data["profile"]
            )
            return redirect("management:acquisition-version", pk=version.pk)
        except ValidationError as exc:
            form.add_error(None, exc)
    return _form(
        request,
        form,
        _("Upload catalog version"),
        reverse("management:acquisition-catalog-detail", args=[pk]),
    )


def _level_label(label):
    """A built-in profile's level label in the reader's language ("Level 2", "Group"); a custom one as typed."""
    number = label.removeprefix("Level ")
    if number.isdigit():
        return f"{_('Level')} {number}"
    return {"Group": pgettext("catalog classification level", "Group"), "Class": _("Class")}.get(label, label)


@catalog_view
def version_detail(request, pk):
    version = get_object_or_404(AcquisitionCatalogVersion.objects.select_related("catalog"), pk=pk)
    permissions = _permissions(request)
    if request.method == "POST":
        try:
            service.publish(request.user, version)
            messages.success(request, _("Version published. Automatic compatibility has been queued."))
            return redirect("management:acquisition-version", pk=pk)
        except ValidationError as exc:
            messages.error(request, "; ".join(exc.messages))
    impact = (
        service.preview(request.user, version)
        if version.state == "READY" and permissions["can_publish"]
        else None
    )
    pending = AcquisitionCompatibility.objects.filter(
        version=version, result="PENDING", acquisition__in=service.scoped_items(request.user)
    ).count()
    levels = (version.profile_snapshot or {}).get("levels", [])
    # Levels the file leaves out are empty: listing them is noise, as ten unused generic levels were.
    levels = levels[: len(levels) - len((version.report or {}).get("skipped_levels", []))]
    return render(
        request,
        "management/acquisition_version.html",
        {
            "version": version,
            "levels": [(_level_label(level["label"]), level["code"], level["name"]) for level in levels],
            "impact": impact,
            "pending": pending,
            "failed_jobs": BackgroundJob.objects.filter(
                unique_key__in=[
                    f"acquisition.import:{version.pk}",
                    f"acquisition.compatibility:{version.pk}",
                ],
                status__in=["DEAD", "RETRY"],
            ),
            **_browse(request, version),
            **permissions,
        },
    )


@catalog_view
def download(request, pk):
    service.require(request.user, "import", shared=True)
    version = get_object_or_404(AcquisitionCatalogVersion, pk=pk)
    return FileResponse(
        version.source_file.open("rb"),
        as_attachment=True,
        filename=version.source_name,
        content_type="text/csv",
    )


@catalog_view
def template(request):
    output = io.StringIO()
    writer = csv.writer(output, delimiter=";")
    headers = ["code", "description", "nature", "active"]
    for n in range(1, 11):
        headers.extend([f"level_{n}_code", f"level_{n}_name"])
    writer.writerow(headers)
    writer.writerow(
        ["0001", _("Example item"), "GOODS", "true", "01", _("Example classification"), *[""] * 18]
    )
    response = HttpResponse("\ufeff" + output.getvalue(), content_type="text/csv; charset=utf-8")
    response["Content-Disposition"] = 'attachment; filename="acquisition-catalog-template.csv"'
    return response


PARENT_KINDS = ("contract", "need", "lot", "action")


def _kind(item):
    return next(kind for kind in PARENT_KINDS if getattr(item, kind + "_id"))


def _parent(request):
    kind = next((kind for kind in PARENT_KINDS if request.GET.get(kind)), "action")
    pk = request.GET.get(kind)
    if not pk:
        raise Http404
    return kind, service.parent_for(request.user, kind, pk)


def _parent_url(kind, parent):
    """The parent record's page, so an item list opened from it can lead back."""
    from governance.services.planning_workspace import cycle_url

    if kind == "need":
        foundation = parent.campaign.foundation
        return cycle_url(foundation.cycle, "needs", foundation=foundation) + f"#need-{parent.pk}"
    if kind == "action":
        revision = parent.plan_revision
        return (
            cycle_url(revision.plan.cycle, "plan", revision=revision, section="actions")
            + f"#item-{parent.pk}"
        )
    if kind == "lot":
        return reverse("management:planning-value-detail", args=["lots", parent.pk])
    return reverse("management:contract-detail", args=[parent.pk])


def _ensure_can_edit_parent(actor, kind, parent):
    """Refuse a read-only user before the form is filled in; state errors still surface on the form."""
    try:
        with transaction.atomic():
            service.parent_for(actor, kind, parent.pk, write=True)
    except ValidationError:
        pass


def _can_edit_parent(actor, kind, parent):
    try:
        with transaction.atomic():
            parent = service.parent_for(actor, kind, parent.pk, write=True)
            if kind == "contract":
                ensure_contract_open(parent)
        return True
    except (PermissionDenied, ValidationError):
        return False


@catalog_view
def items(request):
    kind, parent = _parent(request) if any(request.GET.get(k) for k in PARENT_KINDS) else ("", None)
    scope = service.scoped_items(request.user)
    queryset = scope
    if parent:
        queryset = queryset.filter(**{kind: parent})
    query = request.GET.get("q", "")
    if query:
        queryset = queryset.filter(
            Q(description__icontains=query)
            | Q(original_item__code__icontains=query)
            | Q(original_item__description__icontains=query)
        )
    queryset = execution.portfolio(
        queryset,
        request.GET.get("view", ""),
        request.GET.get("history") == "1",
        scope=scope,
    )
    page = Paginator(queryset, PAGE_SIZE).get_page(request.GET.get("page"))
    page.object_list = service.attach_current(page.object_list)
    origin_ids = {
        pk for record in page.object_list for pk in (record.source_item_id, record.planned_item_id) if pk
    }
    origins = {item.pk: item for item in scope.filter(pk__in=origin_ids)}
    for record in page.object_list:
        record.operation_label = AcquisitionOperation.Status(record.operational_status).label
        record.visible_origin = origins.get(record.source_item_id or record.planned_item_id)
    return render(
        request,
        "management/acquisition_items.html",
        {
            "page": page,
            "parent": parent,
            "kind": kind,
            "parent_url": _parent_url(kind, parent) if parent else None,
            "can_edit": bool(parent) and _can_edit_parent(request.user, kind, parent),
            "totals": execution.totals(queryset),
            "q": query,
            "selected_view": request.GET.get("view", ""),
            "views": [
                ("planning", _("In planning")),
                ("planned", pgettext("acquisition item view", "Planned")),
                ("procuring", _("In procurement")),
                ("contracted", pgettext("acquisition item view", "Contracted")),
                ("consumed", _("Received (provisional)")),
                ("accepted", _("With definitive acceptance")),
                ("supplied", _("Supplied")),
                ("suspended", _("Suspended")),
                ("cancelled", pgettext("acquisition item view", "Cancelled")),
                ("closed", pgettext("acquisition item view", "Closed")),
            ],
        },
    )


@catalog_view
def item_edit(request, pk=None):
    if pk:
        item = get_object_or_404(service.scoped_items(request.user), pk=pk)
        kind = _kind(item)
        parent = getattr(item, kind)
    else:
        kind, parent = _parent(request)
        item = AcquisitionItem(**{kind: parent})
    _ensure_can_edit_parent(request.user, kind, parent)
    selected = (
        get_object_or_404(
            AcquisitionCatalogItem,
            pk=request.GET["select"],
            selectable=True,
            version_id=F("version__catalog__current_version_id"),
        )
        if request.GET.get("select") and not pk
        else item.original_item
        if pk
        else None
    )
    if selected:
        item.original_item = selected
    form = ItemForm(request.POST or None, instance=item)
    if kind == "contract":
        from governance.acquisition_models import BOUND_FIELDS

        for field in (*BOUND_FIELDS, *QUALIFICATION_FIELDS):
            form.fields.pop(field, None)
    # Optional planned provenance uses a paginated search, never an unbounded dropdown.
    planned_query = request.GET.get("planned_q", "")
    planned = (
        service.scoped_items(request.user).filter(action__isnull=False)
        if kind == "contract"
        else service.scoped_items(request.user).filter(need__in=parent.needs.all())
        if kind == "action"
        else service.scoped_items(request.user).none()
    )
    if planned_query:
        planned = planned.filter(
            Q(description__icontains=planned_query) | Q(original_item__code__icontains=planned_query)
        )
    selected_planned = (
        get_object_or_404(planned, pk=request.GET["planned"])
        if request.GET.get("planned") and kind in ("contract", "action") and not pk
        else None
    )
    if selected_planned and kind == "action" and request.method != "POST":
        from governance.acquisition_models import BOUND_FIELDS

        for field in (*BOUND_FIELDS, *QUALIFICATION_FIELDS):
            form.initial[field] = getattr(selected_planned, field)
    candidates = []
    if kind == "lot":
        for field in ("maximum_state", "maximum_quantity"):
            form.fields.pop(field, None)
        classification = selected
        if pk:
            service.attach_current([item])
            classification = item.current_item
        candidates = _lot_candidates(request, item, parent, classification) if classification else []
    if request.method == "POST" and selected and form.is_valid():
        try:
            # Keep the persisted provenance for updates, despite ModelForm mutation.
            persisted = AcquisitionItem.objects.get(pk=pk) if pk else AcquisitionItem(**{kind: parent})
            values = {**form.cleaned_data}
            if kind == "lot":
                values["sources"] = _posted_sources(request, candidates)
            if not pk:
                values.update(
                    {
                        kind: parent,
                        "original_item": selected,
                        ("planned_item" if kind == "contract" else "source_item"): selected_planned,
                    }
                )
            service.save_item(request.user, persisted, values)
            messages.success(
                request,
                pgettext("acquisition item", "Item saved.")
                if pk
                else pgettext("acquisition item", "Item added."),
            )
            return redirect(reverse("management:acquisition-items") + f"?{kind}={parent.pk}")
        except ValidationError as exc:
            form.add_error(None, exc)
    query = request.GET.get("q", "")
    choices = AcquisitionCatalogItem.objects.filter(
        version_id=F("version__catalog__current_version_id"), selectable=True
    )
    if query:
        choices = choices.filter(Q(normalized_code__icontains=query) | Q(description__icontains=query))
    return render(
        request,
        "management/acquisition_item_form.html",
        {
            "form": form,
            "item": item,
            "editing": bool(pk),
            "selected": selected,
            "kind": kind,
            "parent": parent,
            "q": query,
            "page": Paginator(choices, PAGE_SIZE).get_page(request.GET.get("page")),
            "planned_page": Paginator(planned, PAGE_SIZE).get_page(request.GET.get("planned_page")),
            "planned_q": planned_query,
            "selected_planned": selected_planned,
            "candidates": candidates,
            **_permissions(request),
        },
    )


def _lot_candidates(request, item, lot, selected):
    """Approved planned items allocated to the lot's procurement, with the same classification."""
    allowed = set()
    for action in PlanningAction.objects.filter(procurement_allocations__procurement=lot.procurement_id):
        allowed |= action_lineage(action)
    current = (
        dict(AcquisitionItemSource.objects.filter(item_id=item.pk).values_list("source_id", "quantity"))
        if item.pk
        else {}
    )
    eligible = (
        service.scoped_items(request.user)
        .filter(action_id__in=allowed, action__plan_revision__state="APPROVED")
        .filter(Q(original_item=selected) | Q(compatibilities__target=selected))
        .distinct()
    )
    # ponytail: capped list, add search/pagination if one classification spans hundreds of plan items
    listed = list(eligible[:200])
    # The item's own sources stay listed beyond the cap, so saving the edit keeps them.
    listed += eligible.filter(pk__in=current).exclude(pk__in=[candidate.pk for candidate in listed])
    candidates = service.attach_current(listed)
    for candidate in candidates:
        candidate.consolidated = current.get(candidate.pk)
    return [candidate for candidate in candidates if candidate.current_item == selected]


def _posted_sources(request, candidates):
    rows = []
    for candidate in candidates:
        raw = request.POST.get(f"source_{candidate.pk}", "").strip().replace(",", ".")
        if not raw:
            continue
        try:
            rows.append((candidate, Decimal(raw)))
        except InvalidOperation as exc:
            raise ValidationError(_("Supply a positive quantity for each planned item.")) from exc
    return rows


@catalog_view
def resolve(request, pk):
    service.require(request.user, "execute")
    version = get_object_or_404(AcquisitionCatalogVersion.objects.select_related("catalog"), pk=pk)
    ids = request.POST.getlist("acquisitions")
    error = ""
    if request.method == "POST":
        try:
            target = (
                get_object_or_404(AcquisitionCatalogItem, pk=request.POST["target"], version=version)
                if request.POST.get("target")
                else None
            )
            service.resolve(request.user, version, ids, target, request.POST.get("reason", ""))
            messages.success(request, _("Compatibility decisions recorded."))
            return redirect("management:acquisition-resolve", pk=pk)
        except ValidationError as exc:
            error = "; ".join(exc.messages)
    records = service.scoped_items(request.user).filter(original_item__version__catalog=version.catalog)
    if request.GET.get("all") != "1":
        records = records.filter(compatibilities__version=version, compatibilities__result="PENDING")
    if request.GET.get("code"):
        records = records.filter(original_item__normalized_code=request.GET["code"])
    page = Paginator(records, PAGE_SIZE).get_page(request.GET.get("page"))
    page.object_list = service.attach_current(page.object_list)
    query = request.GET.get("q", "")
    targets = AcquisitionCatalogItem.objects.filter(version=version, selectable=True)
    if query:
        targets = targets.filter(Q(normalized_code__icontains=query) | Q(description__icontains=query))
    return render(
        request,
        "management/acquisition_resolve.html",
        {
            "version": version,
            "page": page,
            "targets": Paginator(targets, PAGE_SIZE).get_page(request.GET.get("targets_page")),
            "q": query,
            "error": error,
            "selected_ids": ids,
            "reason": request.POST.get("reason", ""),
        },
    )


def _item_pending(request, item, who_acts, commands, allowed):
    """What the contract item waits for, and from whom; linked for whoever can do it."""
    if not item.contract_id:
        return []

    def names(users):
        return ", ".join(person_label(user) for user in users) or _("No one yet")

    def command_url(path):
        return reverse("management:acquisition-execution-command", args=[item.pk, path])

    (_terms, managers), _receivers, (_acceptance, acceptors) = who_acts
    pending = [
        Issue(
            _("Pending before receipt: {value0} — {value1}").format(value0=text, value1=names(managers)),
            url=command_url(path) if path in commands else None,
            section="receipt",
        )
        for path, text in execution.receipt_blockers(item)
    ]
    waiting = item.consumptions.filter(
        reversal_of__isnull=True, reversal__isnull=True, acceptance__isnull=True
    ).order_by("effective_on", "created_at")
    for receipt in waiting[:10]:
        pending.append(
            Issue(
                _("Awaiting acceptance: receipt of {value0} · {value1} — {value2}").format(
                    value0=format_date(receipt.effective_on),
                    value1=format_quantity(receipt.quantity, receipt.unit),
                    value2=names(acceptors),
                ),
                url=f"{command_url('acceptances')}?receipt={receipt.pk}"
                if "accept" in allowed and receipt.created_by_id != request.user.pk
                else None,
            )
        )
    return pending


def _item_next_action(item, summary, actions, who_acts, pending):
    if not item.contract_id:
        return {
            "action": _("Use planning bounds as reference until contracted or formalized"),
            "responsible": "",
            "step": 1,
        }
    managers = who_acts[0][1] if len(who_acts) == 3 else ()
    receivers = who_acts[1][1] if len(who_acts) == 3 else ()
    acceptors = who_acts[2][1] if len(who_acts) == 3 else ()

    def _names(users):
        return ", ".join(person_label(user) for user in users)

    if any(issue.section == "receipt" for issue in pending):
        can_formalize = any(path == "supply-terms" and not blocked for path, _label, blocked in actions)
        return {
            "action": _("Formalize supply conditions before recording receipts"),
            "action_url": reverse("management:acquisition-execution-command", args=[item.pk, "supply-terms"])
            if can_formalize
            else None,
            "action_label": _("Formalize / revise supply conditions") if can_formalize else "",
            "responsible": _names(managers),
            "can_act": can_formalize,
            "step": 2,
        }
    pending_acceptance = Decimal(str(summary.get("pending_acceptance") or "0"))
    if pending_acceptance > 0:
        accept_issue = next((issue for issue in pending if issue.section != "receipt" and issue.url), None)
        return {
            "action": _("Record definitive acceptance of pending provisional receipts"),
            "action_url": accept_issue.url if accept_issue else None,
            "action_label": _("Record acceptance") if accept_issue else "",
            "responsible": _names(acceptors),
            "can_act": bool(accept_issue),
            "step": 3,
        }
    receipt_action = next(
        ((path, label) for path, label, blocked in actions if path == "consumptions" and not blocked), None
    )
    return {
        "action": _("Record provisional receipts or operational events as deliveries occur"),
        "action_url": reverse("management:acquisition-execution-command", args=[item.pk, "consumptions"])
        if receipt_action
        else None,
        "action_label": receipt_action[1] if receipt_action else "",
        "responsible": _names(receivers),
        "can_act": bool(receipt_action),
        "step": 3,
    }


@catalog_view
def item_detail(request, pk):
    item = get_object_or_404(service.scoped_items(request.user), pk=pk)
    service.attach_current([item])
    actions = []
    commands = [("operations", "operate", _("Record operational event"))]
    if item.contract_id:
        commands += [
            ("supply-terms", "terms", _("Formalize / revise supply conditions")),
            ("contract-ceiling", "terms", _("Declare / revise shared contract ceiling")),
            ("consumptions", "consume", _("Record provisional receipt")),
        ]
    for path, capability, label in commands:
        try:
            with transaction.atomic():
                execution.authorize(request.user, item, capability)
            actions.append((path, label))
        except (PermissionDenied, ValidationError):
            pass
    allowed = set()
    if item.contract_id:
        for capability in ("reverse", "accept"):
            try:
                with transaction.atomic():
                    execution.authorize(request.user, item, capability)
                allowed.add(capability)
            except (PermissionDenied, ValidationError):
                pass
    who_acts = execution.contract_actors(item) if item.contract_id else []
    pending = _item_pending(request, item, who_acts, {path for path, _label in actions}, allowed)
    # A receipt that the ledger would refuse is not offered: the pending block says what it waits for.
    blockers = [issue for issue in pending if issue.section == "receipt"]
    actions = [
        (path, label, blockers[0] if path == "consumptions" and blockers else "") for path, label in actions
    ]
    history = request.GET.get("history", "consumptions")
    sources = {
        "consumptions": item.consumptions.select_related("acceptance"),
        "acceptances": AcquisitionAcceptance.objects.filter(receipt__item=item).select_related("receipt"),
        "operations": item.operations,
        "supply-terms": item.supply_terms,
    }
    if item.contract_id:
        sources["contract-ceiling"] = item.contract.acquisition_ceilings
    if history not in sources:
        raise Http404
    rows = sources[history].select_related("created_by").order_by("-effective_on", "-created_at")

    # Contract items keep the qualification of the planned source they fulfil.
    qualified = (
        service.scoped_items(request.user).filter(pk=item.planned_item_id).first()
        if item.contract_id
        else item
    )
    qualification = [
        (
            AcquisitionItem._meta.get_field(name).verbose_name,
            f"{qualified.estimated_unit_price} {qualified.currency}"
            if name == "estimated_unit_price"
            else getattr(qualified, name),
        )
        for name in QUALIFICATION_FIELDS
        if qualified and getattr(qualified, name) not in (None, "")
    ]
    summary_data = execution.summary(item)
    return render(
        request,
        "management/acquisition_item_detail.html",
        {
            "item": item,
            "list_url": reverse("management:acquisition-items")
            + f"?{_kind(item)}={getattr(item, _kind(item) + '_id')}",
            "qualification": qualification,
            "summary": summary_data,
            "coverage": execution.coverage(request.user, item),
            "provenance": service.scoped_items(request.user).filter(
                pk__in=[item.source_item_id, item.planned_item_id, item.predecessor_id]
            ),
            "sources": item.sources.filter(source__in=service.scoped_items(request.user)).select_related(
                "source__action", "source__original_item"
            ),
            "related": Paginator(
                service.scoped_items(request.user).filter(
                    Q(source_item=item) | Q(planned_item=item) | Q(predecessor=item)
                ),
                PAGE_SIZE,
            ).get_page(request.GET.get("related_page")),
            "term": execution.at(item.supply_terms, timezone.localdate()),
            "ceiling": execution.at(item.contract.acquisition_ceilings, timezone.localdate())
            if item.contract_id
            else None,
            "commands": actions,
            "pending": pending,
            "next_action": _item_next_action(item, summary_data, actions, who_acts, pending),
            "workflow_steps": (_("Plan"), _("Formalize supply"), _("Receive and accept")),
            "who_acts": who_acts,
            "can_reverse": "reverse" in allowed,
            "can_accept": "accept" in allowed,
            "history": history,
            # The forms name each record's date (a receipt's, an acceptance's): the history says the same.
            "date_label": {"consumptions": _("Receipt date"), "acceptances": _("Acceptance date")}.get(
                history, _("Effective date")
            ),
            "histories": [
                (
                    key,
                    {
                        "consumptions": _("Provisional receipts"),
                        "acceptances": _("Definitive acceptances"),
                        "operations": _("Operational events"),
                        "supply-terms": _("Supply conditions"),
                        "contract-ceiling": _("Shared contract ceiling"),
                    }[key],
                )
                for key in sources
            ],
            "page": Paginator(rows, PAGE_SIZE).get_page(request.GET.get("page")),
        },
    )


@catalog_view
def execution_command(request, pk, operation):
    item = get_object_or_404(service.scoped_items(request.user), pk=pk)
    configs = {
        "supply-terms": (
            SupplyTermsForm,
            AcquisitionSupplyTerms(item=item),
            execution.supply_terms,
            "terms",
            _("Formalize / revise supply conditions"),
        ),
        "operations": (
            OperationForm,
            AcquisitionOperation(item=item),
            execution.operate,
            "operate",
            _("Record operational event"),
        ),
        "consumptions": (
            ConsumptionForm,
            AcquisitionConsumption(item=item),
            execution.consume,
            "consume",
            _("Record provisional receipt"),
        ),
        "contract-ceiling": (
            ContractCeilingForm,
            AcquisitionContractCeiling(contract=item.contract),
            execution.contract_ceiling,
            "terms",
            _("Declare / revise shared contract ceiling"),
        ),
    }
    cancel = reverse("management:acquisition-item-detail", args=[pk])
    if operation == "reversals":
        with transaction.atomic():
            execution.authorize(request.user, item, "reverse")
        original = get_object_or_404(
            item.consumptions, pk=request.GET.get("original"), reversal_of__isnull=True
        )
        form = ReversalForm(request.POST or None)
        if request.method == "POST" and form.is_valid():
            try:
                execution.reverse(request.user, item, original, form.cleaned_data)
                messages.success(
                    request,
                    _("Receipt reversed: %(quantity)s.")
                    % {
                        "quantity": format_quantity(original.quantity, original.unit),
                    },
                )
                return redirect(cancel + "?history=consumptions")
            except ValidationError as exc:
                form.add_error(None, exc)
        return _form(request, form, _("Reverse provisional receipt"), cancel)
    if operation == "acceptances":
        with transaction.atomic():
            execution.authorize(request.user, item, "accept")
        receipt = get_object_or_404(
            item.consumptions, pk=request.GET.get("receipt"), reversal_of__isnull=True
        )
        form = AcceptanceForm(request.POST or None, instance=AcquisitionAcceptance(receipt=receipt))
        if request.method == "POST" and form.is_valid():
            try:
                execution.accept(request.user, item, receipt, form.cleaned_data)
                messages.success(
                    request,
                    _("Definitive acceptance recorded: %(quantity)s.")
                    % {
                        "quantity": format_quantity(receipt.quantity, receipt.unit),
                    },
                )
                return redirect(cancel + "?history=acceptances")
            except ValidationError as exc:
                form.add_error(None, exc)
        # The acceptance covers this whole receipt: say which one it is.
        received = _(
            "Provisional receipt of {value0} by {value1}: {value2}{value3}. Evidence: {value4}."
        ).format(
            value0=format_date(receipt.effective_on),
            value1=person_label(receipt.created_by),
            value2=format_quantity(receipt.quantity, receipt.unit),
            value3=f" · {format_money(receipt.amount, receipt.currency)}"
            if receipt.amount is not None
            else "",
            value4=receipt.evidence,
        )
        return _form(request, form, _("Record definitive acceptance"), cancel, description=received)
    if operation not in configs or (operation != "operations" and not item.contract_id):
        raise Http404
    form_type, instance, command, capability, title = configs[operation]
    done = {
        "supply-terms": _("Supply conditions recorded."),
        "operations": _("Operational event recorded."),
        "consumptions": _("Receipt recorded."),
        "contract-ceiling": _("Contract ceiling recorded."),
    }[operation]
    with transaction.atomic():
        execution.authorize(request.user, item, capability)
    form = form_type(request.POST or None, instance=instance)
    if request.method == "POST" and form.is_valid():
        try:
            command(request.user, item, form.cleaned_data)
            messages.success(request, done)
            return redirect(cancel)
        except ValidationError as exc:
            form.add_error(None, exc)
    return _form(
        request,
        form,
        title,
        cancel,
        description=_receipt_context(item) if operation == "consumptions" else "",
    )


def _receipt_context(item):
    """Which item the receipt is for, and what it may still take."""
    facts = execution.summary(item)
    parts = [f"{_('Acquisition item')}: {item.original_item.code} — {item.description}"]
    if facts["available_quantity"] is not None:
        parts.append(
            f"{_('Available quantity')}: {format_quantity(facts['available_quantity'], facts['unit'])}"
        )
    if facts["available_amount"] is not None:
        parts.append(
            f"{_('Available item amount')}: {format_money(facts['available_amount'], facts['currency'])}"
        )
    if facts["shared_available_amount"] is not None:
        parts.append(
            f"{_('Available shared contract amount')}: "
            f"{format_money(facts['shared_available_amount'], facts['shared_currency'])}"
        )
    return " · ".join(parts) + "."
