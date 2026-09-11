from __future__ import annotations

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
from django.views.decorators.http import require_POST

from core.list_filters import choice_filter, list_filter_context, search_filter
from core.models import CapabilityCode
from core.permissions import (
    GOVERNANCE_READ_CAPABILITIES,
    globally_scoped,
    has_action_capability,
    permitted_unit_ids,
)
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
    _scoped,
    _workflow_actions,
    capabilities_required,
)
from governance.models import (
    IndicatorManagementLevel,
    IndicatorMeasurement,
    IndicatorNature,
    MeasurementResult,
    MeasurementState,
    PerformanceIndicator,
)
from governance.services.dashboard import (
    _with_indicator_result,
)
from governance.services.oversight import (
    approve_measurement,
    reassign_measurement,
    return_measurement,
    submit_measurement,
)
from governance.services.planning import (
    visible_indicator_commitments,
    visible_indicator_measurements,
)

INDICATOR_WRITE_ROLES = (CapabilityCode.INDICATORS_MANAGE,)


INDICATOR_REVIEW_ROLES = (CapabilityCode.INDICATORS_REVIEW,)


@login_required
def indicator_list(request: HttpRequest) -> HttpResponse:
    base_queryset = _scoped(
        PerformanceIndicator.objects.select_related(
            "unit", "owner", "unit_of_measure", "institutional_objective"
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
        queryset = queryset.filter(
            Q(code__icontains=query)
            | Q(name__icontains=query)
            | Q(description__icontains=query)
            | Q(unit__code__icontains=query)
            | Q(unit__name__icontains=query)
            | Q(service__name__icontains=query)
            | Q(process__code__icontains=query)
            | Q(process__name__icontains=query)
            | Q(contract__number__icontains=query)
            | Q(contract__object__icontains=query)
            | Q(objective__code__icontains=query)
        )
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
    if result:
        queryset = queryset.filter(_dashboard_result=result)
    if level:
        queryset = queryset.filter(management_level=level)
    if nature:
        queryset = queryset.filter(nature=nature)
    page = _page(request, queryset)
    result_labels = {**dict(MeasurementResult.choices), "NO_DATA": "Sem medição aprovada"}
    for item in page:
        item.dashboard_actual = item._dashboard_actual
        item.dashboard_period_end = item._dashboard_period_end
        item.dashboard_result = item._dashboard_result
        item.dashboard_result_label = result_labels[item._dashboard_result]
    labels = {
        "active": "indicadores ativos",
        "inactive": "indicadores inativos",
        "attention": "indicadores ativos em atenção",
        "measured": "indicadores ativos com medição aprovada",
    }
    filters = list_filter_context(
        clear_url=reverse("management:indicator-list"),
        total=page.paginator.count,
        filter_id="indicator-filters",
        controls=[
            search_filter(
                "q",
                "Pesquisar",
                query,
                placeholder="Código, indicador ou unidade",
            ),
            choice_filter(
                "focus",
                "Foco",
                focus,
                [
                    ("active", "Ativos"),
                    ("inactive", "Inativos"),
                    ("attention", "Ativos em atenção"),
                    ("measured", "Ativos com medição aprovada"),
                ],
                empty_label="Histórico completo",
            ),
            choice_filter(
                "result",
                "Resultado",
                result,
                [*MeasurementResult.choices, ("NO_DATA", "Sem medição aprovada")],
                empty_label="Todos os resultados",
            ),
            choice_filter(
                "level",
                "Nível",
                level,
                IndicatorManagementLevel.choices,
                empty_label="Todos os níveis",
            ),
            choice_filter(
                "nature",
                "Natureza",
                nature,
                IndicatorNature.choices,
                empty_label="Todas as naturezas",
            ),
        ],
        active_labels=[
            f"busca: “{query}”" if query else None,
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
    indicator = get_object_or_404(PerformanceIndicator, pk=pk) if pk else None
    if indicator:
        _check_action_unit(
            request.user,
            indicator.unit_id,
            "update",
            *INDICATOR_WRITE_ROLES,
        )
    form = PerformanceIndicatorForm(request.POST or None, instance=indicator)
    _limit_form_units(
        form,
        request.user,
        *INDICATOR_WRITE_ROLES,
        action="update" if indicator else "create",
    )
    _limit_linked_choices(form, request, *INDICATOR_WRITE_ROLES)
    if request.method == "POST" and form.is_valid():
        _check_action_unit(
            request.user,
            form.cleaned_data["unit"].pk if form.cleaned_data.get("unit") else None,
            action,
            *INDICATOR_WRITE_ROLES,
        )
        if indicator and indicator.measurements.filter(state=MeasurementState.APPROVED).exists():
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
            if protected & set(form.changed_data):
                form.add_error(
                    None,
                    "A definição de um indicador com medições aprovadas é imutável; desative-o e crie uma nova versão.",
                )
            else:
                item = form.save()
                messages.success(request, "Indicador salvo.")
                return redirect("management:indicator-detail", pk=item.pk)
        else:
            item = form.save()
            messages.success(request, "Indicador salvo.")
            return redirect("management:indicator-detail", pk=item.pk)
    return render(
        request,
        "management/indicator_form.html",
        {
            "form": form,
            "title": "Indicador",
            "cancel_url": (
                reverse("management:indicator-detail", args=[indicator.pk])
                if indicator
                else reverse("management:indicator-list")
            ),
            "indicator": indicator,
        },
    )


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
        )
    return render(
        request,
        "management/indicator_detail.html",
        {
            "indicator": indicator,
            "measurements": measurements,
            "commitments": visible_indicator_commitments(
                indicator.planning_commitments.select_related(
                    "indicator",
                    "objective",
                    "plan_revision__plan__cycle",
                ),
                request.user,
            ),
            "can_publish": has_action_capability(
                request.user,
                CapabilityCode.PUBLICATIONS_PREPARE,
                "update",
                unit_id="" if indicator.unit_id is None else str(indicator.unit_id),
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
    indicator = get_object_or_404(PerformanceIndicator, pk=pk)
    if measurement_pk is None and not indicator.active:
        raise PermissionDenied("Não é possível medir um indicador inativo.")
    _check_action_unit(
        request.user,
        indicator.unit_id,
        action,
        *INDICATOR_WRITE_ROLES,
    )
    measurement = (
        get_object_or_404(IndicatorMeasurement, pk=measurement_pk, indicator=indicator)
        if measurement_pk
        else None
    )
    if measurement:
        if measurement.source_monitoring_period_id:
            raise PermissionDenied("Medições originadas no planejamento são editadas no período.")
        if measurement.state not in {MeasurementState.DRAFT, MeasurementState.RETURNED}:
            raise PermissionDenied("Somente medições editáveis podem ser alteradas.")
        if measurement.measured_by_id != request.user.pk:
            raise PermissionDenied("Somente quem registrou a medição pode alterá-la.")
    form = IndicatorMeasurementForm(request.POST or None, instance=measurement)
    if request.method == "POST" and form.is_valid():
        saved = form.save(commit=False)
        saved.indicator = indicator
        if measurement is None:
            saved.measured_by = request.user
        try:
            with transaction.atomic():
                PerformanceIndicator.objects.select_for_update().get(pk=indicator.pk)
                saved.full_clean()
                saved.save()
        except ValidationError as exc:
            form.add_error(None, "; ".join(exc.messages))
        else:
            messages.success(request, "Medição salva como rascunho editável.")
            return redirect("management:indicator-detail", pk=indicator.pk)
    return render(
        request,
        "management/form.html",
        {
            "form": form,
            "title": "Editar medição" if measurement else "Nova medição",
            "cancel_url": reverse("management:indicator-detail", args=[indicator.pk]),
            "indicator": indicator,
            "measurement": measurement,
            "navigation_measurement_label": (
                f"Medição {measurement.period_start:%d/%m/%Y}–{measurement.period_end:%d/%m/%Y}"
                if measurement
                else ""
            ),
        },
    )


@capabilities_required(*INDICATOR_WRITE_ROLES, action="update")
@require_POST
def measurement_submit(request: HttpRequest, pk) -> HttpResponse:
    measurement = get_object_or_404(IndicatorMeasurement.objects.select_related("indicator"), pk=pk)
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
        messages.success(request, "Medição enviada ao revisor responsável.")
    except ValidationError as exc:
        messages.error(request, _error_message(exc))
    return redirect("management:indicator-detail", pk=measurement.indicator_id)


@capabilities_required(*INDICATOR_REVIEW_ROLES, action="review")
@require_POST
def measurement_return(request: HttpRequest, pk) -> HttpResponse:
    measurement = get_object_or_404(IndicatorMeasurement.objects.select_related("indicator"), pk=pk)
    _check_action_unit(
        request.user,
        measurement.indicator.unit_id,
        "review",
        *INDICATOR_REVIEW_ROLES,
    )
    try:
        return_measurement(measurement, request.user, reason=_posted_reason(request))
        messages.success(request, "Medição devolvida para correção.")
    except ValidationError as exc:
        messages.error(request, _error_message(exc))
    return redirect("management:indicator-detail", pk=measurement.indicator_id)


@capabilities_required(*INDICATOR_REVIEW_ROLES, action="approve")
@require_POST
def measurement_approve(request: HttpRequest, pk) -> HttpResponse:
    measurement = get_object_or_404(IndicatorMeasurement.objects.select_related("indicator"), pk=pk)
    _check_action_unit(
        request.user,
        measurement.indicator.unit_id,
        "approve",
        *INDICATOR_REVIEW_ROLES,
    )
    try:
        approve_measurement(measurement, request.user)
        messages.success(request, "Medição aprovada e bloqueada para edição.")
    except ValidationError as exc:
        messages.error(request, "; ".join(exc.messages))
    return redirect("management:indicator-detail", pk=measurement.indicator_id)


@login_required
@require_POST
def measurement_reassign(request: HttpRequest, pk) -> HttpResponse:
    measurement = get_object_or_404(IndicatorMeasurement.objects.select_related("indicator"), pk=pk)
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
        messages.success(request, "Revisor da medição alterado.")
    except ValidationError as exc:
        messages.error(request, _error_message(exc))
    return redirect("management:indicator-detail", pk=measurement.indicator_id)
