import csv
import io
from functools import partial, wraps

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

from core.models import BackgroundJob
from core.permissions import has_action_capability
from governance.acquisition_forms import CatalogForm, ItemForm, ProfileForm, UploadForm
from governance.acquisition_models import (
    AcquisitionCatalog,
    AcquisitionCatalogItem,
    AcquisitionCatalogVersion,
    AcquisitionClassification,
    AcquisitionCompatibility,
    AcquisitionImportProfile,
    AcquisitionItem,
)
from governance.services import acquisition_execution as execution
from governance.services import acquisitions as service


def catalog_view(fn=None, *, listing=False):
    if fn is None:
        return partial(catalog_view, listing=listing)

    @login_required
    @wraps(fn)
    def wrapped(request, *args, **kwargs):
        if not listing:
            service.require(request.user)
        try:
            return fn(request, *args, **kwargs)
        except ObjectDoesNotExist as exc:
            raise Http404 from exc
        except ValidationError as exc:
            return HttpResponse("; ".join(exc.messages), status=400, content_type="text/plain; charset=utf-8")

    return wrapped


def _form(request, form, title, cancel):
    return render(request, "management/form.html", {"form": form, "title": title, "cancel_url": cancel})


def _permissions(request):
    return {
        f"can_{action}": has_action_capability(
            request.user, service.CAPABILITY, action, unit_id="" if action in ("import", "publish") else None
        )
        for action in ("import", "publish", "execute")
    }


@catalog_view(listing=True)
def catalog_list(request):
    query = request.GET.get("q", "")
    can_read = has_action_capability(request.user, service.CAPABILITY, "read")
    catalogs = AcquisitionCatalog.objects.filter(name__icontains=query)
    profiles = AcquisitionImportProfile.objects.order_by("name")
    if not can_read:
        catalogs = catalogs.none()
        profiles = profiles.none()
    if request.GET.get("nature"):
        catalogs = catalogs.filter(nature=request.GET["nature"])
    return render(
        request,
        "management/acquisition_catalogs.html",
        {
            "page": Paginator(catalogs, 50).get_page(request.GET.get("page")),
            "profiles": profiles,
            "can_read": can_read,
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
        "page": Paginator(items, 50).get_page(request.GET.get("page")),
        "nodes": Paginator(nodes, 50).get_page(request.GET.get("nodes_page")),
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
            "versions": Paginator(catalog.versions.all(), 20).get_page(request.GET.get("versions_page")),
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
    return render(
        request,
        "management/acquisition_version.html",
        {
            "version": version,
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


def _parent(request):
    kind = "contract" if request.GET.get("contract") else "need" if request.GET.get("need") else "action"
    pk = request.GET.get(kind)
    if not pk:
        raise Http404
    return kind, service.parent_for(request.user, kind, pk)


def _can_edit_parent(actor, kind, parent):
    try:
        with transaction.atomic():
            service.parent_for(actor, kind, parent.pk, write=True)
        return True
    except (PermissionDenied, ValidationError):
        return False


@catalog_view(listing=True)
def items(request):
    kind, parent = (
        _parent(request) if any(request.GET.get(k) for k in ("contract", "action", "need")) else ("", None)
    )
    scope = (
        service.scoped_items(request.user)
        if has_action_capability(request.user, service.CAPABILITY, "read")
        else AcquisitionItem.objects.none()
    )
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
    page = Paginator(queryset, 50).get_page(request.GET.get("page"))
    page.object_list = service.attach_current(page.object_list)
    from governance.acquisition_models import AcquisitionOperation

    for record in page.object_list:
        record.operation_label = AcquisitionOperation.Status(record.operational_status).label
    return render(
        request,
        "management/acquisition_items.html",
        {
            "page": page,
            "parent": parent,
            "kind": kind,
            "can_edit": bool(parent) and _can_edit_parent(request.user, kind, parent),
            "totals": execution.totals(queryset),
            "q": query,
            "selected_view": request.GET.get("view", ""),
            "views": [
                ("planning", _("In planning")),
                ("planned", _("Planned")),
                ("contracted", _("Contracted")),
                ("consumed", _("Consumed")),
                ("suspended", _("Suspended")),
                ("cancelled", _("Cancelled")),
                ("closed", _("Closed")),
            ],
        },
    )


@catalog_view
def item_edit(request, pk=None):
    if pk:
        item = get_object_or_404(service.scoped_items(request.user), pk=pk)
        kind = "contract" if item.contract_id else "need" if item.need_id else "action"
        parent = getattr(item, kind)
    else:
        kind, parent = _parent(request)
        item = AcquisitionItem(**{kind: parent})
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

        for field in BOUND_FIELDS:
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

        for field in BOUND_FIELDS:
            form.initial[field] = getattr(selected_planned, field)
    if request.method == "POST" and selected and form.is_valid():
        try:
            # Keep the persisted provenance for updates, despite ModelForm mutation.
            persisted = AcquisitionItem.objects.get(pk=pk) if pk else AcquisitionItem(**{kind: parent})
            values = {**form.cleaned_data}
            if not pk:
                values.update(
                    {
                        kind: parent,
                        "original_item": selected,
                        ("planned_item" if kind == "contract" else "source_item"): selected_planned,
                    }
                )
            service.save_item(request.user, persisted, values)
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
            "page": Paginator(choices, 50).get_page(request.GET.get("page")),
            "planned_page": Paginator(planned, 25).get_page(request.GET.get("planned_page")),
            "planned_q": planned_query,
            "selected_planned": selected_planned,
        },
    )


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
    page = Paginator(records, 50).get_page(request.GET.get("page"))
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
            "targets": Paginator(targets, 50).get_page(request.GET.get("targets_page")),
            "q": query,
            "error": error,
            "selected_ids": ids,
            "reason": request.POST.get("reason", ""),
        },
    )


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
            ("consumptions", "consume", _("Record receipt or acceptance")),
        ]
    for path, capability, label in commands:
        try:
            with transaction.atomic():
                execution.authorize(request.user, item, capability)
            actions.append((path, label))
        except (PermissionDenied, ValidationError):
            pass
    can_reverse = False
    if item.contract_id:
        try:
            with transaction.atomic():
                execution.authorize(request.user, item, "reverse")
            can_reverse = True
        except (PermissionDenied, ValidationError):
            pass
    history = request.GET.get("history", "consumptions")
    sources = {
        "consumptions": item.consumptions,
        "operations": item.operations,
        "supply-terms": item.supply_terms,
    }
    if item.contract_id:
        sources["contract-ceiling"] = item.contract.acquisition_ceilings
    if history not in sources:
        raise Http404
    rows = sources[history].select_related("created_by").order_by("-effective_on", "-created_at")
    return render(
        request,
        "management/acquisition_item_detail.html",
        {
            "item": item,
            "summary": execution.summary(item),
            "coverage": execution.coverage(request.user, item),
            "provenance": service.scoped_items(request.user).filter(
                pk__in=[item.source_item_id, item.planned_item_id, item.predecessor_id]
            ),
            "related": Paginator(
                service.scoped_items(request.user).filter(
                    Q(source_item=item) | Q(planned_item=item) | Q(predecessor=item)
                ),
                20,
            ).get_page(request.GET.get("related_page")),
            "term": execution.at(item.supply_terms, timezone.localdate()),
            "ceiling": execution.at(item.contract.acquisition_ceilings, timezone.localdate())
            if item.contract_id
            else None,
            "commands": actions,
            "can_reverse": can_reverse,
            "history": history,
            "histories": [
                (
                    key,
                    {
                        "consumptions": _("Receipts and acceptances"),
                        "operations": _("Operational events"),
                        "supply-terms": _("Supply conditions"),
                        "contract-ceiling": _("Shared contract ceiling"),
                    }[key],
                )
                for key in sources
            ],
            "page": Paginator(rows, 50).get_page(request.GET.get("page")),
        },
    )


@catalog_view
def execution_command(request, pk, operation):
    from governance.acquisition_forms import (
        ConsumptionForm,
        ContractCeilingForm,
        OperationForm,
        ReversalForm,
        SupplyTermsForm,
    )
    from governance.acquisition_models import (
        AcquisitionConsumption,
        AcquisitionContractCeiling,
        AcquisitionOperation,
        AcquisitionSupplyTerms,
    )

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
            _("Record receipt or acceptance"),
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
                return redirect(cancel)
            except ValidationError as exc:
                form.add_error(None, exc)
        return _form(request, form, _("Reverse receipt or acceptance"), cancel)
    if operation not in configs or (operation != "operations" and not item.contract_id):
        raise Http404
    form_type, instance, command, capability, title = configs[operation]
    with transaction.atomic():
        execution.authorize(request.user, item, capability)
    form = form_type(request.POST or None, instance=instance)
    if request.method == "POST" and form.is_valid():
        try:
            command(request.user, item, form.cleaned_data)
            return redirect(cancel)
        except ValidationError as exc:
            form.add_error(None, exc)
    return _form(request, form, title, cancel)
