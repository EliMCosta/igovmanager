from __future__ import annotations

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.db.models import (
    Q,
)
from django.http import HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_POST

from core.list_filters import choice_filter, list_filter_context, search_filter
from core.models import CapabilityCode
from core.permissions import (
    has_action_capability,
)
from governance.forms import (
    ContinuityExerciseCompletionForm,
    ContinuityExerciseForm,
    ContinuityPlanForm,
)
from governance.management_views.common import (
    _check_action_unit,
    _error_message,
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
    ContinuityExercise,
    ContinuityPlan,
    ContinuityPlanStatus,
)
from governance.services.oversight import (
    approve_continuity_plan,
    cancel_continuity_exercise,
    complete_continuity_exercise,
    reassign_continuity_plan,
    retire_continuity_plan,
    return_continuity_plan,
    submit_continuity_plan,
)

CONTINUITY_WRITE_ROLES = (CapabilityCode.CONTINUITY_MANAGE,)


CONTINUITY_REVIEW_ROLES = (CapabilityCode.CONTINUITY_REVIEW,)


@login_required
def continuity_list(request: HttpRequest) -> HttpResponse:
    queryset = _scoped(
        ContinuityPlan.objects.select_related("unit", "service", "process", "owner", "strategy"),
        request,
    )
    query = request.GET.get("q", "").strip()
    focus = request.GET.get("focus", "").strip()
    status = request.GET.get("status", "").strip()
    if focus not in {"", "active", "attention", "overdue"}:
        focus = ""
    if status not in {"", *ContinuityPlanStatus.values}:
        status = ""
    if query:
        queryset = queryset.filter(
            Q(code__icontains=query)
            | Q(title__icontains=query)
            | Q(service__name__icontains=query)
            | Q(process__code__icontains=query)
            | Q(process__name__icontains=query)
            | Q(strategy__label__icontains=query)
            | Q(unit__code__icontains=query)
        )
    if status:
        queryset = queryset.filter(status=status)
    if focus in {"active", "attention", "overdue"}:
        queryset = queryset.filter(
            status__in=[ContinuityPlanStatus.APPROVED, ContinuityPlanStatus.REVIEW_REQUIRED]
        )
    if focus == "attention":
        queryset = queryset.filter(
            Q(next_review__lt=timezone.localdate()) | Q(status=ContinuityPlanStatus.REVIEW_REQUIRED)
        )
    elif focus == "overdue":
        queryset = queryset.filter(next_review__lt=timezone.localdate())
    page = _page(request, queryset)
    labels = {
        "active": "planos de continuidade vigentes",
        "attention": "planos de continuidade em atenção",
        "overdue": "planos de continuidade com revisão vencida",
    }
    filters = list_filter_context(
        clear_url=reverse("management:continuity-list"),
        total=page.paginator.count,
        filter_id="continuity-filters",
        controls=[
            search_filter(
                "q",
                "Pesquisar",
                query,
                placeholder="Código, plano, escopo, estratégia ou unidade",
            ),
            choice_filter(
                "focus",
                "Foco",
                focus,
                [
                    ("active", "Vigentes"),
                    ("attention", "Em atenção"),
                    ("overdue", "Revisão vencida"),
                ],
                empty_label="Histórico completo",
            ),
            choice_filter(
                "status",
                "Situação",
                status,
                ContinuityPlanStatus.choices,
                empty_label="Todas as situações",
            ),
        ],
        active_labels=[
            f"busca: “{query}”" if query else None,
            labels.get(focus),
            dict(ContinuityPlanStatus.choices).get(status),
        ],
    )
    return render(
        request,
        "management/continuity_list.html",
        {
            "page": page,
            "query": query,
            "focus": focus,
            "status": status,
            **filters,
        },
    )


@capabilities_required(*CONTINUITY_WRITE_ROLES)
def continuity_edit(request: HttpRequest, pk=None) -> HttpResponse:
    action = "update" if pk else "create"
    if not any(
        has_action_capability(request.user, role, action)
        for role in CONTINUITY_WRITE_ROLES
    ):
        raise PermissionDenied
    plan = get_object_or_404(ContinuityPlan, pk=pk) if pk else None
    if plan:
        _check_action_unit(
            request.user,
            plan.unit_id,
            "update",
            *CONTINUITY_WRITE_ROLES,
        )
        if plan.status not in {
            ContinuityPlanStatus.DRAFT,
            ContinuityPlanStatus.RETURNED,
            ContinuityPlanStatus.REVIEW_REQUIRED,
            ContinuityPlanStatus.APPROVED,
        }:
            raise PermissionDenied("O plano não está disponível para alteração.")
    form = ContinuityPlanForm(request.POST or None, instance=plan)
    _limit_linked_choices(form, request, *CONTINUITY_WRITE_ROLES)
    if request.method == "POST" and form.is_valid():
        item = form.save(commit=False)
        item.unit = item.target.unit
        _check_action_unit(
            request.user,
            item.unit_id,
            action,
            *CONTINUITY_WRITE_ROLES,
        )
        if plan and plan.status == ContinuityPlanStatus.APPROVED and form.changed_data:
            item.status = ContinuityPlanStatus.REVIEW_REQUIRED
            item.approved_by = None
            item.approved_at = None
        item.full_clean()
        item.save()
        messages.success(request, "Plano de continuidade salvo.")
        return redirect("management:continuity-detail", pk=item.pk)
    return render(
        request,
        "management/form.html",
        {
            "form": form,
            "title": "Plano de continuidade",
            "cancel_url": (
                reverse("management:continuity-detail", args=[plan.pk])
                if plan
                else reverse("management:continuity-list")
            ),
            "plan": plan,
        },
    )


@login_required
def continuity_detail(request: HttpRequest, pk) -> HttpResponse:
    plan = get_object_or_404(
        _scoped(
            ContinuityPlan.objects.select_related(
                "unit",
                "service",
                "process",
                "owner",
                "strategy",
                "reviewer",
                "submitted_by",
                "returned_by",
                "approved_by",
            ).prefetch_related("exercises__exercise_type", "exercises__led_by"),
            request,
        ),
        pk=pk,
    )
    workflow = _workflow_actions(
        request.user,
        state=plan.status,
        reviewer=plan.reviewer,
        review_state=ContinuityPlanStatus.REVIEW,
        roles=CONTINUITY_REVIEW_ROLES,
        unit_id=plan.unit_id,
        can_edit=(
            plan.status
            in {
                ContinuityPlanStatus.DRAFT,
                ContinuityPlanStatus.RETURNED,
                ContinuityPlanStatus.REVIEW_REQUIRED,
                ContinuityPlanStatus.APPROVED,
            }
            and any(
                has_action_capability(request.user, role, "update", unit_id=str(plan.unit_id))
                for role in CONTINUITY_WRITE_ROLES
            )
        ),
        can_submit=(
            plan.status
            in {
                ContinuityPlanStatus.DRAFT,
                ContinuityPlanStatus.RETURNED,
                ContinuityPlanStatus.REVIEW_REQUIRED,
            }
            and any(
                has_action_capability(request.user, role, "update", unit_id=str(plan.unit_id))
                for role in CONTINUITY_WRITE_ROLES
            )
        ),
        exclude_user_ids={request.user.pk, plan.owner_id},
    )
    return render(
        request,
        "management/continuity_detail.html",
        {
            "plan": plan,
            "workflow": workflow,
            "can_operate": bool(
                plan
                and plan.status != ContinuityPlanStatus.RETIRED
                and any(
                    has_action_capability(request.user, role, "update", unit_id=str(plan.unit_id))
                    for role in CONTINUITY_WRITE_ROLES
                )
            ),
        },
    )


@capabilities_required(*CONTINUITY_WRITE_ROLES)
def continuity_exercise_edit(
    request: HttpRequest,
    pk,
    exercise_pk=None,
) -> HttpResponse:
    action = "update" if exercise_pk else "create"
    plan = get_object_or_404(ContinuityPlan, pk=pk)
    _check_action_unit(
        request.user,
        plan.unit_id,
        action,
        *CONTINUITY_WRITE_ROLES,
    )
    if plan.status == ContinuityPlanStatus.RETIRED:
        raise PermissionDenied("Planos retirados não recebem novos exercícios.")
    exercise = get_object_or_404(ContinuityExercise, pk=exercise_pk, plan=plan) if exercise_pk else None
    if exercise and exercise.outcome != "PLANNED":
        raise PermissionDenied("Somente exercícios planejados podem ser alterados.")
    form = ContinuityExerciseForm(request.POST or None, instance=exercise)
    if request.method == "POST" and form.is_valid():
        saved = form.save(commit=False)
        saved.plan = plan
        saved.full_clean()
        saved.save()
        messages.success(request, "Planejamento do exercício salvo.")
        return redirect("management:continuity-detail", pk=plan.pk)
    return render(
        request,
        "management/form.html",
        {
            "form": form,
            "title": "Planejar exercício de continuidade",
            "cancel_url": reverse("management:continuity-detail", args=[plan.pk]),
            "plan": plan,
            "exercise": exercise,
            "navigation_exercise_label": (f"Exercício {exercise.scheduled_for:%d/%m/%Y}" if exercise else ""),
        },
    )


@capabilities_required(*CONTINUITY_WRITE_ROLES, action="execute")
def continuity_exercise_complete(request: HttpRequest, pk) -> HttpResponse:
    exercise = get_object_or_404(
        ContinuityExercise.objects.select_related("plan"),
        pk=pk,
    )
    _check_action_unit(
        request.user,
        exercise.plan.unit_id,
        "execute",
        *CONTINUITY_WRITE_ROLES,
    )
    if exercise.outcome != "PLANNED":
        raise PermissionDenied("O exercício já foi encerrado.")
    form = ContinuityExerciseCompletionForm(
        request.POST or None,
        instance=exercise,
        initial={"occurred_on": timezone.localdate()},
    )
    if request.method == "POST" and form.is_valid():
        try:
            complete_continuity_exercise(
                exercise,
                request.user,
                outcome=form.cleaned_data["outcome"],
                occurred_on=form.cleaned_data["occurred_on"],
                achieved_rto_hours=form.cleaned_data["achieved_rto_hours"],
                achieved_rpo_hours=form.cleaned_data["achieved_rpo_hours"],
                findings=form.cleaned_data["findings"],
                corrective_actions=form.cleaned_data["corrective_actions"],
                action_due=form.cleaned_data["action_due"],
            )
        except ValidationError as exc:
            form.add_error(None, _error_message(exc))
        else:
            messages.success(request, "Exercício concluído e encerramento preenchido automaticamente.")
            return redirect("management:continuity-detail", pk=exercise.plan_id)
    return render(
        request,
        "management/form.html",
        {
            "form": form,
            "title": "Concluir exercício de continuidade",
            "submit_label": "Concluir exercício",
            "cancel_url": reverse("management:continuity-detail", args=[exercise.plan_id]),
            "plan": exercise.plan,
            "exercise": exercise,
            "navigation_exercise_label": f"Exercício {exercise.scheduled_for:%d/%m/%Y}",
        },
    )


@capabilities_required(*CONTINUITY_WRITE_ROLES, action="update")
@require_POST
def continuity_exercise_cancel(request: HttpRequest, pk) -> HttpResponse:
    exercise = get_object_or_404(
        ContinuityExercise.objects.select_related("plan"),
        pk=pk,
    )
    _check_action_unit(
        request.user,
        exercise.plan.unit_id,
        "update",
        *CONTINUITY_WRITE_ROLES,
    )
    try:
        cancel_continuity_exercise(
            exercise,
            request.user,
            reason=_posted_reason(request),
        )
        messages.success(request, "Exercício cancelado com histórico preservado.")
    except ValidationError as exc:
        messages.error(request, _error_message(exc))
    return redirect("management:continuity-detail", pk=exercise.plan_id)


@capabilities_required(*CONTINUITY_WRITE_ROLES, action="update")
@require_POST
def continuity_retire(request: HttpRequest, pk) -> HttpResponse:
    plan = get_object_or_404(ContinuityPlan, pk=pk)
    _check_action_unit(
        request.user,
        plan.unit_id,
        "update",
        *CONTINUITY_WRITE_ROLES,
    )
    try:
        retire_continuity_plan(plan, request.user, reason=_posted_reason(request))
        messages.success(request, "Plano retirado; seu histórico permanece disponível.")
    except ValidationError as exc:
        messages.error(request, _error_message(exc))
    return redirect("management:continuity-detail", pk=pk)


@capabilities_required(*CONTINUITY_WRITE_ROLES, action="update")
@require_POST
def continuity_submit(request: HttpRequest, pk) -> HttpResponse:
    plan = get_object_or_404(ContinuityPlan, pk=pk)
    _check_action_unit(
        request.user,
        plan.unit_id,
        "update",
        *CONTINUITY_WRITE_ROLES,
    )
    try:
        reviewer = _posted_reviewer(
            request,
            roles=CONTINUITY_REVIEW_ROLES,
            unit_id=plan.unit_id,
            exclude_user_ids={request.user.pk, plan.owner_id},
        )
        submit_continuity_plan(plan, request.user, reviewer)
        messages.success(request, "Plano enviado ao revisor responsável.")
    except ValidationError as exc:
        messages.error(request, _error_message(exc))
    return redirect("management:continuity-detail", pk=pk)


@capabilities_required(CapabilityCode.CONTINUITY_REVIEW, action="review")
@require_POST
def continuity_return(request: HttpRequest, pk) -> HttpResponse:
    plan = get_object_or_404(ContinuityPlan, pk=pk)
    _check_action_unit(
        request.user,
        plan.unit_id,
        "review",
        *CONTINUITY_REVIEW_ROLES,
    )
    try:
        return_continuity_plan(plan, request.user, reason=_posted_reason(request))
        messages.success(request, "Plano devolvido para correção.")
    except ValidationError as exc:
        messages.error(request, _error_message(exc))
    return redirect("management:continuity-detail", pk=pk)


@capabilities_required(CapabilityCode.CONTINUITY_REVIEW, action="approve")
@require_POST
def continuity_approve(request: HttpRequest, pk) -> HttpResponse:
    plan = get_object_or_404(ContinuityPlan, pk=pk)
    _check_action_unit(
        request.user,
        plan.unit_id,
        "approve",
        *CONTINUITY_REVIEW_ROLES,
    )
    try:
        approve_continuity_plan(plan, request.user)
        messages.success(request, "Plano aprovado.")
    except ValidationError as exc:
        messages.error(request, "; ".join(exc.messages))
    return redirect("management:continuity-detail", pk=pk)


@login_required
@require_POST
def continuity_reassign(request: HttpRequest, pk) -> HttpResponse:
    plan = get_object_or_404(ContinuityPlan, pk=pk)
    _check_action_unit(
        request.user,
        plan.unit_id,
        "reassign",
        CapabilityCode.CONTINUITY_REVIEW,
    )
    try:
        reviewer, reason = _posted_reassignment(
            request,
            roles=CONTINUITY_REVIEW_ROLES,
            unit_id=plan.unit_id,
            exclude_user_ids={plan.owner_id, plan.submitted_by_id},
        )
        reassign_continuity_plan(plan, request.user, reviewer, reason=reason)
        messages.success(request, "Revisor do plano alterado.")
    except ValidationError as exc:
        messages.error(request, _error_message(exc))
    return redirect("management:continuity-detail", pk=pk)
