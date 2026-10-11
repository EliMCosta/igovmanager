from datetime import timedelta
from urllib.parse import urlencode

from django import forms
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.db import models
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext as _
from rest_framework.exceptions import ValidationError as APIValidationError

from core.list_filters import PAGE_SIZE, list_filter_context, search_filter
from core.localization import display_value, format_date
from core.models import AuditEvent, CapabilityCode
from core.navigation import navigation_read_required
from core.permissions import has_action_capability
from core.review import record_transition
from governance.forms import StyledModelForm
from governance.management_views.common import _api_error_message, _limit_form_units
from governance.service_management_api import RESOURCES, related_queryset, serializer_for
from governance.services import service_management as services


def definition(kind):
    if kind not in RESOURCES:
        raise Http404
    return RESOURCES[kind]


def navigation(actor, service="", *, current_kind=None):
    return [
        {
            "key": key,
            "active": key == current_kind,
            "label": title,
            "url": reverse("management:service-management-list", args=[key])
            + (f"?service={service}" if service else ""),
        }
        for key, (model, title) in RESOURCES.items()
        if services.can_read(actor, model)
    ]


@navigation_read_required("service-management")
def workspace(request, kind="improvements"):
    model, title = definition(kind)
    if not services.can_read(request.user, model):
        tabs = navigation(request.user, request.GET.get("service", ""))
        if not tabs:
            raise PermissionDenied
        return redirect(tabs[0]["url"])
    rows = services.visible(request.user, model)
    query = request.GET.get("q", "").strip()
    if query:
        rows = rows.filter(title__icontains=query)
    service = request.GET.get("service", "")
    if service and any(f.name == "service" for f in model._meta.fields):
        try:
            rows = rows.filter(service_id=service)
        except ValidationError:
            raise Http404 from None
    page = Paginator(rows.select_related("unit", "owner"), PAGE_SIZE).get_page(request.GET.get("page"))
    can_create = kind not in {"operations", "reviews"} and has_action_capability(
        request.user, services.CAPABILITIES[model], "create"
    )

    from governance.services.service_outcomes import agreement_coverage, improvement_queue, outcomes

    coverage = (
        agreement_coverage(request.user, timezone.now() - timedelta(days=30), timezone.now())
        if kind == "agreements"
        else []
    )
    metrics = outcomes(request.user) if kind == "improvements" else {}
    metric_labels = {
        "standard_percent": _("Standard changes (%)"),
        "change_failure_percent": _("Failed changes (%)"),
        "authorization_to_availability_hours": _("Authorization to availability (hours)"),
        "confirmed_incidents": _("Confirmed associated incidents"),
        "measurement_coverage_percent": _("Complete measurements (%)"),
        "agreement_compliance_percent": _("Service level compliance (%)"),
        "effective_improvements_percent": _("Effective improvements (%)"),
    }
    return render(
        request,
        "management/service_management_list.html",
        {
            "title": title,
            "kind": kind,
            "page": page,
            "query": query,
            "service_filter": service,
            "resource_navigation": navigation(request.user, service, current_kind=kind),
            "can_create": can_create,
            "coverage": coverage,
            "metrics": [(label, metrics[key]) for key, label in metric_labels.items()] if metrics else [],
            "latest_measurement": metrics.get("latest_measurement"),
            "improvement_queue": improvement_queue(request.user) if kind == "improvements" else [],
            **list_filter_context(
                clear_url=reverse("management:service-management-list", args=[kind])
                + (f"?{urlencode({'service': service})}" if service else ""),
                total=page.paginator.count,
                filter_id="service-record-filters",
                controls=[search_filter("q", _("Search"), query)],
                active_labels=[_("search: “{value0}”").format(value0=query) if query else None],
                hidden={"service": service},
            ),
        },
    )


@login_required
def edit(request, kind, pk=None):
    model, title = definition(kind)
    obj = get_object_or_404(services.visible(request.user, model), pk=pk) if pk else None
    if not obj and kind in {"operations", "reviews"}:
        raise PermissionDenied
    if not has_action_capability(
        request.user,
        services.CAPABILITIES[model],
        "update" if obj else "create",
        **({"unit_id": str(obj.unit_id)} if obj else {}),
    ):
        raise PermissionDenied
    serializer_class = serializer_for(model)
    readonly = serializer_class.Meta.read_only_fields
    field_names = [f.name for f in model._meta.fields if f.editable and f.name not in readonly] + [
        f.name for f in model._meta.many_to_many
    ]
    widgets = {
        f.name: forms.DateTimeInput(attrs={"type": "datetime-local"}, format="%Y-%m-%dT%H:%M")
        if isinstance(f, models.DateTimeField)
        else forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d")
        for f in model._meta.fields
        if isinstance(f, models.DateField) and f.name in field_names
    }
    form_class = forms.modelform_factory(model, form=StyledModelForm, fields=field_names, widgets=widgets)
    # A source record (an indicator in attention...) opens the form prefilled; scoping below still applies.
    initial = (
        {}
        if obj
        else {
            f.name: request.GET[f.name]
            for f in model._meta.fields
            if f.name in field_names and f.name in request.GET
        }
    )
    form = form_class(request.POST or None, instance=obj, initial=initial)
    for field in form.fields.values():
        field.label = _(str(field.label))
        if hasattr(field, "queryset"):
            field.queryset = related_queryset(request.user, field.queryset.model)
    # The unit owns the record, so offer only units where the action is allowed.
    _limit_form_units(form, request.user, services.CAPABILITIES[model], action="update" if obj else "create")
    # Prefill only records the user may pick here, or the form would refuse its own defaults.
    for name, value in initial.items():
        queryset = getattr(form.fields[name], "queryset", None)
        try:
            allowed = queryset is None or queryset.filter(pk=value).exists()
        except (ValidationError, ValueError):
            allowed = False
        if not allowed:
            form.initial.pop(name)
    if request.method == "POST" and form.is_valid():
        data = {
            name: [str(v.pk) for v in value]
            if isinstance(value, models.QuerySet)
            else str(value.pk)
            if isinstance(value, models.Model)
            else value
            for name, value in form.cleaned_data.items()
        }
        serializer = serializer_class(obj, data=data, context={"request": request})
        try:
            serializer.is_valid(raise_exception=True)
            record = serializer.save()
            record_transition(record, request.user, "UPDATE" if obj else "CREATE")
            messages.success(request, _("Record saved."))
            return redirect("management:service-management-detail", kind=kind, pk=record.pk)
        except (ValidationError, APIValidationError) as exc:
            form.add_error(None, _api_error_message(exc))
    return render(
        request,
        "management/form.html",
        {
            "title": title,
            "form": form,
            "cancel_url": reverse("management:service-management-list", args=[kind]),
        },
    )


@login_required
def detail(request, kind, pk):
    model, title = definition(kind)
    obj = get_object_or_404(services.visible(request.user, model), pk=pk)
    actions = []
    if kind in {"policies", "agreements"}:
        actions = (
            [("approve", _("Approve revision"))]
            if not obj.approved_at
            else [("revoke", _("Revoke policy"))]
            if kind == "policies" and not obj.revoked_at
            else []
        )
    if kind == "agreements" and obj.approved_at and obj.contract_id:
        actions.append(("prepare-contract-review", _("Prepare monitoring record")))
    if (kind == "improvements" and obj.effective is not True) or (kind == "reviews" and not obj.verified_at):
        actions = [("verify", _("Verify effectiveness"))]
    if kind == "improvements" and not obj.task_id and obj.effective is not True:
        actions.append(("create-task", _("Create execution task")))
    if kind == "operations" and obj.stage_id and not obj.correlation_confirmed:
        actions = [("correlate", _("Confirm incident association"))]
    allowed = []
    for key, label in actions:
        try:
            services.require(
                request.user,
                obj,
                "review"
                if key == "verify"
                else "update"
                if key in {"correlate", "create-task", "prepare-contract-review"}
                else "approve",
            )
            allowed.append((key, label))
        except PermissionDenied:
            pass
    action_form = forms.Form(request.POST or None)
    action_form.fields["notes"] = forms.CharField(
        label=_("Reason and evidence"), widget=forms.Textarea(attrs={"rows": 3, "class": "ui-input"})
    )
    if kind == "improvements":
        action_form.fields["effective"] = forms.ChoiceField(
            label=_("Result"),
            choices=[("true", _("Effective")), ("false", _("Further improvement required"))],
        )
    if kind == "agreements" and obj.approved_at and obj.contract_id:
        from governance.models import AcceptanceRecommendation

        action_form.fields["reference_month"] = forms.DateField(
            label=_("Reference month"), widget=forms.DateInput(attrs={"type": "date"})
        )
        action_form.fields["gross_amount"] = forms.DecimalField(
            label=_("Gross value of the period"), max_digits=20, decimal_places=4, min_value=0
        )
        action_form.fields["recommendation"] = forms.ChoiceField(
            label=_("Recommendation for acceptance"), choices=AcceptanceRecommendation.choices
        )
    action_form.fields["notes"].required = any(
        key in {"verify", "revoke", "correlate", "prepare-contract-review"} for key, label in allowed
    )
    for field in action_form.fields.values():
        field.widget.attrs.setdefault("class", "ui-input")
    if request.method == "POST":
        action = request.POST.get("operation")
        if action not in dict(allowed):
            raise PermissionDenied
        if action_form.is_valid():
            try:
                if action == "prepare-contract-review":
                    review = services.prepare_contract_review(
                        actor=request.user, agreement=obj, **action_form.cleaned_data
                    )
                    return redirect(
                        "management:contract-review-edit", pk=review.contract_id, review_pk=review.pk
                    )
                elif action == "create-task":
                    services.create_improvement_task(actor=request.user, record=obj)
                elif action == "approve":
                    services.approve_record(actor=request.user, record=obj)
                elif action == "revoke":
                    services.revoke_policy(
                        actor=request.user, record=obj, notes=action_form.cleaned_data["notes"]
                    )
                elif action == "correlate":
                    from integrations.operations import confirm_correlation

                    confirm_correlation(
                        actor=request.user, record=obj, notes=action_form.cleaned_data["notes"]
                    )
                else:
                    services.verify_record(
                        actor=request.user,
                        record=obj,
                        notes=action_form.cleaned_data["notes"],
                        effective=action_form.cleaned_data.get("effective", "true") == "true",
                    )
                messages.success(request, _("Action recorded."))
                return redirect(request.path)
            except ValidationError as exc:
                action_form.add_error(None, exc)

    history = AuditEvent.objects.filter(object_type=obj._meta.label_lower, object_id=str(obj.pk)).order_by(
        "-occurred_at"
    )[:30]
    relation_routes = {
        "governance.service": "service-detail",
        "governance.itprocess": "process-detail",
        "work.project": "project-detail",
        "work.task": "task-detail",
        "governance.performanceindicator": "indicator-detail",
        "governance.changeassessment": "change-detail",
        "governance.contract": "contract-detail",
    }
    fields = []
    if kind == "observations" and obj.measurement_pending:
        fields.append(
            (
                _("Indicator measurement"),
                _("This observation requires reconciliation with the existing indicator measurement."),
                "",
            )
        )
    for field in model._meta.fields:
        if field.name in {"id", "source_key", "digest", "observation_digest"}:
            continue
        value = getattr(obj, field.name)
        if value is None or value == "":
            continue
        if (
            isinstance(value, models.Model)
            and not related_queryset(request.user, type(value)).filter(pk=value.pk).exists()
        ):
            value = _("Restricted record")
        url = ""
        if isinstance(value, models.Model):
            resource = next(
                (key for key, (related_model, title) in RESOURCES.items() if related_model is type(value)),
                None,
            )
            if resource:
                url = reverse("management:service-management-detail", args=[resource, value.pk])
            elif value._meta.label_lower in relation_routes:
                url = reverse("management:" + relation_routes[value._meta.label_lower], args=[value.pk])
        fields.append(
            (
                _(str(field.verbose_name).capitalize()),
                display_value(field, value),
                url,
            )
        )
    for field in model._meta.many_to_many:
        values = getattr(obj, field.name).filter(pk__in=related_queryset(request.user, field.related_model))
        fields.append((field.verbose_name, ", ".join(str(value) for value in values), ""))
    if kind == "capacity-metrics":
        latest = obj.observations.order_by("-measured_at").first()
        if latest:
            fields.append(
                (_("Latest utilization (%)"), f"{latest.utilization} ({format_date(latest.measured_at)})", "")
            )
        reached = services.forecast_capacity(obj)
        fields.append(
            (_("Warning threshold forecast"), format_date(reached) if reached else _("No rising trend"), "")
        )
    operational_context = None
    if kind == "operations":
        operational_context = serializer_for(model)(obj, context={"request": request}).data
    can_edit = (
        kind
        not in {
            "reviews",
            "observations",
            "capacity-observations",
            "capability",
            "configuration-observations",
        }
        and not getattr(obj, "approved_at", None)
        and not getattr(obj, "effective", False)
        and has_action_capability(
            request.user, services.CAPABILITIES[model], "update", unit_id=str(obj.unit_id)
        )
    )
    from governance.models import PlanningResultReview
    from governance.services.planning_value import visible as visible_value

    return render(
        request,
        "management/service_management_detail.html",
        {
            "title": title,
            "record": obj,
            "history": history,
            "result_reviews": visible_value(request.user, PlanningResultReview).filter(benefit=obj)
            if kind == "benefits"
            else [],
            "operational_context": operational_context,
            "can_create_change": kind == "operations"
            and obj.kind in {"PROBLEM", "REQUEST"}
            and not obj.change_id
            and has_action_capability(
                request.user, CapabilityCode.CHANGES_MANAGE, "create", unit_id=str(obj.unit_id)
            )
            and has_action_capability(
                request.user, CapabilityCode.SERVICES_MANAGE, "update", unit_id=str(obj.unit_id)
            ),
            "kind": kind,
            "fields": fields,
            "actions": allowed,
            "form": action_form,
            "can_edit": can_edit,
            "resource_navigation": navigation(request.user, current_kind=kind),
        },
    )
