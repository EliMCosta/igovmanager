from __future__ import annotations

from urllib.parse import urlencode
from uuid import UUID

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import (
    Count,
    Q,
)
from django.http import HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.translation import gettext, gettext_lazy, pgettext
from django.views.decorators.http import require_POST

from core.forms import person_label
from core.list_filters import (
    apply_sort,
    choice_filter,
    filter_field,
    filter_options,
    list_filter_context,
    search_filter,
)
from core.localization import format_number, localized_date
from core.models import CapabilityCode
from core.navigation import navigation_read_required
from core.permissions import (
    GOVERNANCE_READ_CAPABILITIES,
    authorized_queryset,
    globally_scoped,
    has_action_capability,
    permitted_unit_ids,
)
from core.review import IN_REVIEW_STEP, REVIEW_STEPS
from governance.forms import (
    IndicatorMeasurementForm,
    PerformanceIndicatorForm,
)
from governance.management_views.common import (
    _check_action_unit,
    _error_message,
    _limit_form_units,
    _limit_linked_choices,
    _page,
    _posted_reason,
    _posted_reassignment,
    _posted_reviewer,
    _process_creation_context,
    _scoped,
    _workflow_actions,
    capabilities_required,
)
from governance.models import (
    IndicatorDirection,
    IndicatorManagementLevel,
    IndicatorMeasurement,
    IndicatorNature,
    MeasurementResult,
    MeasurementState,
    PerformanceIndicator,
    ServiceImprovement,
)
from governance.services.dashboard import (
    _with_indicator_result,
)
from governance.services.oversight import (
    approve_measurement,
    discard_measurement,
    indicator_next_action,
    reassign_measurement,
    return_measurement,
    submit_measurement,
)
from governance.services.planning_access import visible_indicator_commitments, visible_indicator_measurements
from governance.services.planning_value import can_refer
from governance.services.risk_planning import coverage_request_panel
from governance.services.service_management import visible as service_visible
from work.project_configuration import planning_gate
from work.project_services import lock_graph

INDICATOR_WRITE_ROLES = (CapabilityCode.INDICATORS_MANAGE,)


INDICATOR_REVIEW_ROLES = (CapabilityCode.INDICATORS_REVIEW,)

INDICATOR_SORT_FIELDS = {"code": "code", "level": "management_level", "target": "target_value"}
# Portfolio targets the detail page redacts (portfolio_reference); the list and its search follow suit.
INDICATOR_TARGET_SEARCH = {
    "service": ("name",),
    "product": ("name",),
    "application": ("name",),
    "configuration_item": ("name",),
    "process": ("code", "name"),
    "contract": ("number", "object"),
}


def _visible_targets(field, user):
    model = PerformanceIndicator._meta.get_field(field).related_model
    return authorized_queryset(model.objects.all(), user)


@navigation_read_required("indicators")
def indicator_list(request: HttpRequest) -> HttpResponse:
    base_queryset = _scoped(
        PerformanceIndicator.objects.select_related(
            "unit",
            "owner",
            "service",
            "product",
            "application",
            "configuration_item",
            "process",
            "contract",
            "objective",
            "unit_of_measure",
            "institutional_objective",
        ),
        request,
    )
    matrix_counts = {
        (level, nature): total
        for level, nature, total in base_queryset.filter(active=True)
        .values("management_level", "nature")
        .annotate(total=Count("pk"))
        .values_list("management_level", "nature", "total")
    }
    matrix = [
        {
            "code": level,
            "label": label,
            "cells": [
                {
                    "code": nature,
                    "label": nature_label,
                    "count": matrix_counts.get((level, nature), 0),
                    "url": (
                        f"{reverse('management:indicator-list')}?focus=active&level={level}&nature={nature}"
                    ),
                }
                for nature, nature_label in IndicatorNature.choices
            ],
        }
        for level, label in IndicatorManagementLevel.choices
    ]
    queryset = _with_indicator_result(
        base_queryset,
        request.user,
        (
            None
            if globally_scoped(request.user, GOVERNANCE_READ_CAPABILITIES)
            else permitted_unit_ids(request.user, GOVERNANCE_READ_CAPABILITIES)
        ),
    )
    query = request.GET.get("q", "").strip()
    focus = request.GET.get("focus", "").strip()
    result = request.GET.get("result", "").strip()
    level = request.GET.get("level", "").strip()
    nature = request.GET.get("nature", "").strip()
    if focus not in {"", "active", "inactive", "attention", "measured"}:
        focus = ""
    if result not in {"", *MeasurementResult.values, "NO_DATA"}:
        result = ""
    if level not in {"", *IndicatorManagementLevel.values}:
        level = ""
    if nature not in {"", *IndicatorNature.values}:
        nature = ""
    if query:
        target_terms = Q()
        for field, columns in INDICATOR_TARGET_SEARCH.items():
            visible = _visible_targets(field, request.user)
            for column in columns:
                # Restricted targets are not matched, or the search would reveal their names.
                target_terms |= Q(**{f"{field}__in": visible, f"{field}__{column}__icontains": query})
        queryset = queryset.filter(
            Q(code__icontains=query)
            | Q(name__icontains=query)
            | Q(description__icontains=query)
            | Q(unit__code__icontains=query)
            | Q(unit__name__icontains=query)
            | target_terms
            | Q(objective__code__icontains=query)
        )

    def _filter_focus(queryset, focus):
        if focus in {"active", "attention", "measured"}:
            queryset = queryset.filter(active=True)
        elif focus == "inactive":
            queryset = queryset.filter(active=False)
        if focus == "attention":
            queryset = queryset.filter(
                _dashboard_result__in=[MeasurementResult.WARNING, MeasurementResult.MISSED]
            )
        elif focus == "measured":
            queryset = queryset.exclude(_dashboard_result="NO_DATA")
        return queryset

    queryset = filter_options(
        queryset,
        request.GET,
        "focus",
        focus,
        _filter_focus,
        allowed={"", "active", "inactive", "attention", "measured"},
    )

    def _filter_result(queryset, result):
        if result:  # as the overview counts results: active indicators only
            queryset = queryset.filter(active=True, _dashboard_result=result)
        return queryset

    queryset = filter_options(
        queryset,
        request.GET,
        "result",
        result,
        _filter_result,
        allowed={"", *MeasurementResult.values, "NO_DATA"},
    )

    queryset = filter_field(
        queryset,
        request.GET,
        "level",
        "management_level",
        default=level,
        allowed={"", *IndicatorManagementLevel.values},
    )

    queryset = filter_field(
        queryset, request.GET, "nature", "nature", default=nature, allowed={"", *IndicatorNature.values}
    )
    queryset = apply_sort(queryset, request, INDICATOR_SORT_FIELDS)
    page = _page(request, queryset)
    result_labels = {**dict(MeasurementResult.choices), "NO_DATA": gettext("No measurement approved")}
    hidden_targets = set()
    for field in INDICATOR_TARGET_SEARCH:
        ids = {getattr(item, f"{field}_id") for item in page} - {None}
        if ids:
            visible = set(
                _visible_targets(field, request.user).filter(pk__in=ids).values_list("pk", flat=True)
            )
            hidden_targets |= {(field, pk) for pk in ids - visible}
    for item in page:
        item.target_hidden = any(
            (field, getattr(item, f"{field}_id")) in hidden_targets for field in INDICATOR_TARGET_SEARCH
        )
        item.dashboard_actual = item._dashboard_actual
        item.dashboard_period_end = item._dashboard_period_end
        item.dashboard_result = item._dashboard_result
        item.dashboard_result_label = result_labels[item._dashboard_result]
    labels = {
        "active": gettext("active indicators"),
        "inactive": gettext("Inactive indicators"),
        "attention": gettext("active indicators in attention"),
        "measured": gettext("active indicators with approved measurement"),
    }
    filters = list_filter_context(
        clear_url=reverse("management:indicator-list"),
        total=page.paginator.count,
        filter_id="indicator-filters",
        controls=[
            search_filter(
                "q",
                gettext("Search"),
                query,
                placeholder=gettext("Code, indicator or unit"),
            ),
            choice_filter(
                "focus",
                gettext("Focus"),
                focus,
                [
                    ("active", pgettext("indicator focus", "Active")),
                    ("inactive", gettext("Inactive")),
                    ("attention", gettext("Active in attention")),
                    ("measured", gettext("Active with approved measurement")),
                ],
                empty_label=gettext("Full history"),
            ),
            choice_filter(
                "result",
                gettext("Result"),
                result,
                [*MeasurementResult.choices, ("NO_DATA", gettext("No measurement approved"))],
                empty_label=gettext("All results"),
            ),
            choice_filter(
                "level",
                gettext("Level"),
                level,
                IndicatorManagementLevel.choices,
                empty_label=gettext("All levels"),
            ),
            choice_filter(
                "nature",
                gettext("Nature"),
                nature,
                IndicatorNature.choices,
                empty_label=gettext("All natures"),
            ),
        ],
        active_labels=[
            gettext("search: “{value0}”").format(value0=f"{query}") if query else None,
            labels.get(focus),
            result_labels.get(result),
            dict(IndicatorManagementLevel.choices).get(level),
            dict(IndicatorNature.choices).get(nature),
        ],
    )
    return render(
        request,
        "management/indicator_list.html",
        {
            "page": page,
            "query": query,
            "focus": focus,
            "result": result,
            "level": level,
            "nature": nature,
            "matrix": matrix,
            "nature_choices": IndicatorNature.choices,
            **filters,
        },
    )


@capabilities_required(*INDICATOR_WRITE_ROLES)
def indicator_edit(request: HttpRequest, pk=None) -> HttpResponse:
    action = "update" if pk else "create"
    if not any(
        has_action_capability(request.user, capability, action) for capability in INDICATOR_WRITE_ROLES
    ):
        raise PermissionDenied
    indicator = (
        get_object_or_404(authorized_queryset(PerformanceIndicator.objects.all(), request.user), pk=pk)
        if pk
        else None
    )
    if indicator:
        _check_action_unit(
            request.user,
            indicator.unit_id,
            "update",
            *INDICATOR_WRITE_ROLES,
        )
    # A plan whose indicator picker is empty links here with the level and unit it needs.
    initial = (
        {}
        if indicator
        else {key: request.GET[key] for key in ("management_level", "unit") if key in request.GET}
    )
    form = PerformanceIndicatorForm(request.POST or None, instance=indicator, initial=initial)
    _limit_form_units(
        form,
        request.user,
        *INDICATOR_WRITE_ROLES,
        action="update" if indicator else "create",
    )
    _limit_linked_choices(form, request, *INDICATOR_WRITE_ROLES)
    process_context = (
        _process_creation_context(form, request, *INDICATOR_WRITE_ROLES) if not indicator else None
    )
    if request.method == "POST" and form.is_valid():
        _check_action_unit(
            request.user,
            form.cleaned_data["unit"].pk if form.cleaned_data.get("unit") else None,
            action,
            *INDICATOR_WRITE_ROLES,
        )
        protected = {
            "unit",
            "service",
            "product",
            "application",
            "configuration_item",
            "process",
            "contract",
            "objective",
            "institutional_objective",
            "direction",
            "target_value",
            "warning_value",
            "unit_of_measure",
            "periodicity",
            "calculation_method",
        }
        with transaction.atomic():
            if indicator:
                locked = PerformanceIndicator.objects.select_for_update().get(pk=indicator.pk)
                if locked.measurements.filter(state=MeasurementState.APPROVED).exists() and (
                    protected & set(form.changed_data)
                ):
                    form.add_error(
                        None,
                        gettext(
                            "The definition of an indicator with approved measurements is immutable; disable it and create a new version."
                        ),
                    )
                    item = None
                else:
                    item = form.save()
            else:
                item = form.save()
        if item is not None:
            messages.success(request, gettext("Indicator saved."))
            return redirect("management:indicator-detail", pk=item.pk)
    return render(
        request,
        "management/indicator_form.html",
        {
            "form": form,
            "title": gettext_lazy("Indicator"),
            "cancel_url": (
                reverse("management:indicator-detail", args=[indicator.pk])
                if indicator
                else reverse("management:process-detail", args=[process_context.pk])
                if process_context
                else reverse("management:indicator-list")
            ),
            "indicator": indicator,
            "planning_gate": _indicator_form_gate(form, indicator, request.user),
        },
    )


def _indicator_form_gate(form, indicator, actor):
    """The coverage a measurement will need, shown on the indicator form before saving (IND2-03)."""
    if indicator:
        return planning_gate(indicator, actor) if indicator.active else None
    from core.issues import Issue
    from governance.services.pdca import planning_enforced
    from work.project_configuration import PLANNING_GATE_TITLES, planning_contacts

    if not planning_enforced():
        return None
    # A new indicator is never a plan commitment yet: it starts where require_indicator would stop it.
    unit_id = form["unit"].value() if "unit" in form.fields else None
    if unit_id:
        try:
            unit_id = UUID(str(unit_id))
        except (TypeError, ValueError):
            unit_id = None
    return {
        "title": PLANNING_GATE_TITLES["governance.performanceindicator"],
        "issues": [
            Issue(
                gettext("Link this indicator to an authorized planning action to enable monitoring."),
                url=reverse("management:planning-list"),
            )
        ],
        "contacts": planning_contacts(actor, {unit_id}) if unit_id else None,
    }


@login_required
def indicator_detail(request: HttpRequest, pk) -> HttpResponse:
    indicator = get_object_or_404(
        _scoped(
            PerformanceIndicator.objects.select_related(
                "unit",
                "owner",
                "unit_of_measure",
                "service",
                "product",
                "application",
                "configuration_item",
                "process",
                "contract",
                "objective",
                "institutional_objective",
            ),
            request,
        ),
        pk=pk,
    )
    measurements = list(
        visible_indicator_measurements(
            indicator.measurements.select_related(
                "measured_by",
                "reviewer",
                "submitted_by",
                "returned_by",
                "approved_by",
                "source_monitoring_period",
            ),
            request.user,
        )
    )
    for measurement in measurements:
        measurement.workflow = _workflow_actions(
            request.user,
            state=measurement.state,
            reviewer=measurement.reviewer,
            review_state=MeasurementState.REVIEW,
            roles=INDICATOR_REVIEW_ROLES,
            unit_id="" if indicator.unit_id is None else indicator.unit_id,
            can_edit=(
                not measurement.source_monitoring_period_id
                and measurement.state in {MeasurementState.DRAFT, MeasurementState.RETURNED}
                and measurement.measured_by_id == request.user.pk
            ),
            can_submit=(
                not measurement.source_monitoring_period_id
                and measurement.state in {MeasurementState.DRAFT, MeasurementState.RETURNED}
                and measurement.measured_by_id == request.user.pk
            ),
            exclude_user_ids={measurement.measured_by_id},
            approval_action="approve",
        )
    unit_scope = "" if indicator.unit_id is None else str(indicator.unit_id)
    can_measure = indicator.active and any(
        has_action_capability(request.user, capability, "create", unit_id=unit_scope)
        for capability in INDICATOR_WRITE_ROLES
    )
    improvements = list(
        service_visible(request.user, ServiceImprovement).filter(indicator=indicator).order_by("-created_at")
    )
    for improvement in improvements:
        improvement.can_refer = can_refer(request.user, improvement, "source_improvement")
    latest = next((item for item in measurements if item.state == MeasurementState.APPROVED), None)
    improvement_url = ""
    if (
        indicator.active
        and latest is not None
        and latest.result in {MeasurementResult.WARNING, MeasurementResult.MISSED}
        and has_action_capability(
            request.user, CapabilityCode.GOVERNANCE_MANAGE, "create", unit_id=unit_scope
        )
    ):
        query = {
            "indicator": indicator.pk,
            "title": f"{indicator.code} · {latest.result_label} · {localized_date(latest.period_start)}–"
            f"{localized_date(latest.period_end)}",
        }
        for name in ("owner", "unit", "service", "process"):
            if getattr(indicator, f"{name}_id"):
                query[name] = getattr(indicator, f"{name}_id")
        improvement_url = (
            f"{reverse('management:service-management-create', args=['improvements'])}?{urlencode(query)}"
        )
    next_action = indicator_next_action(
        indicator,
        measurements,
        can_measure=can_measure,
        improvements=improvements,
        improvement_url=improvement_url,
    )
    gate = planning_gate(indicator, request.user) if indicator.active else None
    if gate:
        # Submitting runs the planning gate: say so now instead of after the measurement is typed.
        for measurement in measurements:
            if measurement.workflow["can_submit"]:
                measurement.workflow.update(can_submit=False, submit_blocked=True)
        if next_action and next_action["step"] != IN_REVIEW_STEP:
            next_action.update(
                action=gettext("Obtain planning coverage before submitting measurements"),
                responsible=", ".join(gate["contacts"])
                if gate["contacts"] is not None
                else person_label(request.user),
                can_act=gate["contacts"] is None,
                step=0,
                pending=[*gate["issues"], *next_action.get("pending", [])],
            )
    return render(
        request,
        "management/indicator_detail.html",
        {
            "indicator": indicator,
            "planning_gate": gate,
            "coverage_request": coverage_request_panel(request.user, indicator=indicator, blocked=bool(gate)),
            # Inherited read shows child-unit indicators; writing needs the action in their unit.
            "can_edit": any(
                has_action_capability(request.user, capability, "update", unit_id=unit_scope)
                for capability in INDICATOR_WRITE_ROLES
            ),
            "can_measure": can_measure,
            "next_action": next_action,
            "workflow_steps": REVIEW_STEPS,
            "measurements": measurements,
            # One note after the table explains the rows recorded before integrated planning.
            "measurements_legacy": any(item.legacy_unplanned for item in measurements),
            "improvements": improvements,
            "improvement_url": improvement_url,
            "commitments": visible_indicator_commitments(
                indicator.planning_commitments.select_related(
                    "indicator",
                    "objective",
                    "plan_revision__plan__cycle",
                ),
                request.user,
            ),
        },
    )


@capabilities_required(*INDICATOR_WRITE_ROLES)
def measurement_create(request: HttpRequest, pk, measurement_pk=None) -> HttpResponse:
    action = "update" if measurement_pk else "create"
    if not any(
        has_action_capability(request.user, capability, action) for capability in INDICATOR_WRITE_ROLES
    ):
        raise PermissionDenied
    indicator = get_object_or_404(
        authorized_queryset(PerformanceIndicator.objects.all(), request.user), pk=pk
    )
    if measurement_pk is None and not indicator.active:
        raise PermissionDenied(gettext("Unable to measure an inactive indicator."))
    _check_action_unit(
        request.user,
        indicator.unit_id,
        action,
        *INDICATOR_WRITE_ROLES,
    )
    measurement = (
        get_object_or_404(
            visible_indicator_measurements(
                IndicatorMeasurement.objects.filter(indicator=indicator), request.user
            ),
            pk=measurement_pk,
        )
        if measurement_pk
        else None
    )
    if measurement:
        if measurement.source_monitoring_period_id:
            raise PermissionDenied(
                gettext("Measurements originated in the planning are edited in the period.")
            )
        if measurement.state not in {MeasurementState.DRAFT, MeasurementState.RETURNED}:
            raise PermissionDenied(gettext("Only editable measurements can be changed."))
        if measurement.measured_by_id != request.user.pk:
            raise PermissionDenied(gettext("Only those who recorded the measurement can change it."))
    form = IndicatorMeasurementForm(request.POST or None, instance=measurement, indicator=indicator)
    # A returned measurement goes back to its reviewer in one step once corrected (IND2-04).
    resubmit = bool(
        measurement and measurement.state == MeasurementState.RETURNED and measurement.reviewer_id
    )
    if request.method == "POST" and form.is_valid():
        try:
            with transaction.atomic():
                lock_graph()
                PerformanceIndicator.objects.select_for_update().get(pk=indicator.pk)
                if measurement is not None:
                    # Lock and re-verify state under lock so a concurrent submission cannot be overwritten back to draft.
                    locked = get_object_or_404(
                        IndicatorMeasurement.objects.select_for_update(of=("self",)),
                        pk=measurement.pk,
                        indicator=indicator,
                    )
                    if locked.source_monitoring_period_id:
                        raise PermissionDenied(
                            gettext("Measurements originated in the planning are edited in the period.")
                        )
                    if locked.state not in {MeasurementState.DRAFT, MeasurementState.RETURNED}:
                        raise PermissionDenied(gettext("Only editable measurements can be changed."))
                    if locked.measured_by_id != request.user.pk:
                        raise PermissionDenied(
                            gettext("Only those who recorded the measurement can change it.")
                        )
                    form.instance = locked
                    form.full_clean()
                    if not form.is_valid():
                        saved = None
                    else:
                        saved = form.save(commit=False)
                        saved.indicator = indicator
                        saved.full_clean()
                        saved.save()
                else:
                    saved = form.save(commit=False)
                    saved.indicator = indicator
                    saved.measured_by = request.user
                    saved.full_clean()
                    saved.save()
        except ValidationError as exc:
            form.add_error(None, "; ".join(exc.messages))
        else:
            if saved is not None:
                if resubmit and request.POST.get("resubmit"):
                    # The same submission the detail row runs, to the reviewer who returned it.
                    try:
                        submit_measurement(saved, request.user, saved.reviewer)
                    except ValidationError as exc:
                        messages.warning(
                            request,
                            gettext("Measurement saved as editable draft, but not resubmitted: %(reason)s")
                            % {"reason": _error_message(exc)},
                        )
                    else:
                        messages.success(
                            request,
                            gettext("Measurement saved and resubmitted to %(reviewer)s.")
                            % {"reviewer": person_label(saved.reviewer)},
                        )
                else:
                    messages.success(request, gettext("Measurement saved as editable draft."))
                return redirect("management:indicator-detail", pk=indicator.pk)
    gate = planning_gate(indicator, request.user) if indicator.active else None
    return render(
        request,
        "management/form.html",
        {
            "form": form,
            "planning_gate": gate,
            "extra_submit": resubmit
            and not gate
            and {
                "name": "resubmit",
                "label": gettext("Save and resubmit to %(reviewer)s")
                % {"reviewer": person_label(measurement.reviewer)},
            },
            "submit_label": gettext("Save draft") if resubmit else None,
            "return_notice": measurement
            and measurement.state == MeasurementState.RETURNED
            and {
                "reason": measurement.return_reason,
                "actor": measurement.returned_by,
                "at": measurement.returned_at,
            },
            "description": _measurement_context(indicator),
            "title": gettext("Edit measurement") if measurement else gettext("New measurement"),
            "cancel_url": reverse("management:indicator-detail", args=[indicator.pk]),
            "indicator": indicator,
            "measurement": measurement,
            "navigation_measurement_label": (
                gettext("Measurement {value0}–{value1}").format(
                    value0=localized_date(measurement.period_start),
                    value1=localized_date(measurement.period_end),
                )
                if measurement
                else ""
            ),
        },
    )


def _measurement_context(indicator) -> str:
    """What the measurer checks the value against, above the form."""
    unit = indicator.unit_of_measure.display_label
    context = gettext("Target: %(target)s · attention range: %(warning)s · %(periodicity)s") % {
        "target": f"{format_number(indicator.target_value)} {unit} ({indicator.get_direction_display()})",
        "warning": f"{format_number(indicator.warning_value)} {unit}"
        if indicator.warning_value is not None and indicator.direction != IndicatorDirection.EXACT
        else "—",
        "periodicity": indicator.get_periodicity_display(),
    }
    last = indicator.measurements.exclude(state=MeasurementState.CANCELLED).order_by("-period_end").first()
    if last:
        context += " · " + gettext("Last period measured: %(start)s to %(end)s") % {
            "start": localized_date(last.period_start),
            "end": localized_date(last.period_end),
        }
    return context


def _authorized_measurement_or_404(user, pk) -> IndicatorMeasurement:
    indicators = authorized_queryset(PerformanceIndicator.objects.all(), user)
    return get_object_or_404(
        visible_indicator_measurements(
            IndicatorMeasurement.objects.select_related("indicator").filter(indicator__in=indicators),
            user,
        ),
        pk=pk,
    )


@capabilities_required(*INDICATOR_WRITE_ROLES, action="delete")
@require_POST
def measurement_delete(request: HttpRequest, pk) -> HttpResponse:
    measurement = _authorized_measurement_or_404(request.user, pk)
    _check_action_unit(request.user, measurement.indicator.unit_id, "delete", *INDICATOR_WRITE_ROLES)
    try:
        discard_measurement(measurement, request.user)
        messages.success(request, gettext("Measurement deleted."))
    except ValidationError as exc:
        messages.error(request, _error_message(exc))
    return redirect("management:indicator-detail", pk=measurement.indicator_id)


@capabilities_required(*INDICATOR_WRITE_ROLES, action="update")
@require_POST
def measurement_submit(request: HttpRequest, pk) -> HttpResponse:
    measurement = _authorized_measurement_or_404(request.user, pk)
    _check_action_unit(
        request.user,
        measurement.indicator.unit_id,
        "update",
        *INDICATOR_WRITE_ROLES,
    )
    try:
        reviewer = _posted_reviewer(
            request,
            roles=INDICATOR_REVIEW_ROLES,
            unit_id=measurement.indicator.unit_id,
            exclude_user_ids={measurement.measured_by_id},
        )
        submit_measurement(measurement, request.user, reviewer)
        messages.success(request, gettext("Measurement sent to the assigned reviewer."))
    except ValidationError as exc:
        messages.error(request, _error_message(exc))
    return redirect("management:indicator-detail", pk=measurement.indicator_id)


@capabilities_required(*INDICATOR_REVIEW_ROLES, action="review")
@require_POST
def measurement_return(request: HttpRequest, pk) -> HttpResponse:
    measurement = _authorized_measurement_or_404(request.user, pk)
    _check_action_unit(
        request.user,
        measurement.indicator.unit_id,
        "review",
        *INDICATOR_REVIEW_ROLES,
    )
    try:
        return_measurement(measurement, request.user, reason=_posted_reason(request))
        messages.success(request, gettext("Measurement returned for correction."))
    except ValidationError as exc:
        messages.error(request, _error_message(exc))
    return redirect("management:indicator-detail", pk=measurement.indicator_id)


@capabilities_required(*INDICATOR_REVIEW_ROLES, action="approve")
@require_POST
def measurement_approve(request: HttpRequest, pk) -> HttpResponse:
    measurement = _authorized_measurement_or_404(request.user, pk)
    _check_action_unit(
        request.user,
        measurement.indicator.unit_id,
        "approve",
        *INDICATOR_REVIEW_ROLES,
    )
    try:
        approve_measurement(measurement, request.user)
        messages.success(request, gettext("Measurement approved and blocked for editing."))
    except ValidationError as exc:
        messages.error(request, "; ".join(exc.messages))
    return redirect("management:indicator-detail", pk=measurement.indicator_id)


@login_required
@require_POST
def measurement_reassign(request: HttpRequest, pk) -> HttpResponse:
    measurement = _authorized_measurement_or_404(request.user, pk)
    _check_action_unit(
        request.user,
        measurement.indicator.unit_id,
        "reassign",
        *INDICATOR_REVIEW_ROLES,
    )
    try:
        reviewer, reason = _posted_reassignment(
            request,
            roles=INDICATOR_REVIEW_ROLES,
            unit_id=measurement.indicator.unit_id,
            exclude_user_ids={measurement.measured_by_id},
        )
        reassign_measurement(measurement, request.user, reviewer, reason=reason)
        messages.success(request, gettext("Measurement reviewer changed."))
    except ValidationError as exc:
        messages.error(request, _error_message(exc))
    return redirect("management:indicator-detail", pk=measurement.indicator_id)
