from __future__ import annotations

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import (
    Q,
)
from django.http import HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.html import format_html
from django.utils.translation import gettext, gettext_lazy
from django.views.decorators.http import require_POST

from core.list_filters import (
    apply_sort,
    choice_filter,
    filter_field,
    filter_options,
    list_filter_context,
    search_filter,
)
from core.localization import localized_date
from core.models import CapabilityCode
from core.navigation import navigation_read_required
from core.permissions import (
    authorized_queryset,
    has_action_capability,
    scope_queryset,
)
from core.review import REVIEW_STEPS, record_transition
from governance.forms import (
    ContinuityExerciseCompletionForm,
    ContinuityExerciseForm,
    ContinuityPlanForm,
)
from governance.management_views.common import (
    _action_capabilities,
    _check_action_unit,
    _error_message,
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
    ContinuityExercise,
    ContinuityPlan,
    ContinuityPlanStatus,
    ExerciseOutcome,
)
from governance.services import pdca
from governance.services.oversight import (
    EXERCISABLE_PLAN_STATUSES,
    approve_continuity_plan,
    cancel_continuity_exercise,
    complete_continuity_exercise,
    continuity_attention,
    continuity_next_action,
    reassign_continuity_plan,
    require_exercisable_plan,
    require_exercise_lead,
    retire_continuity_plan,
    return_continuity_plan,
    submit_continuity_plan,
)
from work.project_configuration import planning_gate
from work.project_services import lock_graph

CONTINUITY_WRITE_ROLES = (CapabilityCode.CONTINUITY_MANAGE,)


CONTINUITY_REVIEW_ROLES = (CapabilityCode.CONTINUITY_REVIEW,)


CONTINUITY_SORT_FIELDS = {"code": "code", "title": "title", "review": "next_review", "status": "status"}


@navigation_read_required("continuity")
def continuity_list(request: HttpRequest) -> HttpResponse:
    queryset = _scoped(
        ContinuityPlan.objects.select_related(
            "unit", "service", "product", "application", "configuration_item", "process", "owner", "strategy"
        ),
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
            | Q(product__name__icontains=query)
            | Q(application__name__icontains=query)
            | Q(configuration_item__name__icontains=query)
            | Q(process__code__icontains=query)
            | Q(process__name__icontains=query)
            | Q(strategy__label__icontains=query)
            | Q(unit__code__icontains=query)
        )

    queryset = filter_field(
        queryset, request.GET, "status", "status", default=status, allowed={"", *ContinuityPlanStatus.values}
    )

    def _filter_focus(queryset, focus):
        if focus in {"active", "overdue"}:
            queryset = queryset.filter(
                status__in=[ContinuityPlanStatus.APPROVED, ContinuityPlanStatus.REVIEW_REQUIRED]
            )
        if focus == "attention":
            queryset = queryset.filter(continuity_attention(timezone.localdate()))
        elif focus == "overdue":
            queryset = queryset.filter(next_review__lt=timezone.localdate())
        return queryset

    queryset = filter_options(
        queryset, request.GET, "focus", focus, _filter_focus, allowed={"", "active", "attention", "overdue"}
    )
    queryset = apply_sort(queryset, request, CONTINUITY_SORT_FIELDS)
    page = _page(request, queryset)
    labels = {
        "active": gettext("current continuity plans"),
        "attention": gettext("Continuity plans in attention"),
        "overdue": gettext("Continuity plans with expired review"),
    }
    filters = list_filter_context(
        clear_url=reverse("management:continuity-list"),
        total=page.paginator.count,
        filter_id="continuity-filters",
        controls=[
            search_filter(
                "q",
                gettext("Search"),
                query,
                placeholder=gettext("Code, plan, scope, strategy or unit"),
            ),
            choice_filter(
                "focus",
                gettext("Focus"),
                focus,
                [
                    ("active", gettext("Active")),
                    ("attention", gettext("In attention")),
                    ("overdue", gettext("Review overdue")),
                ],
                empty_label=gettext("Full history"),
            ),
            choice_filter(
                "status",
                gettext("Status"),
                status,
                ContinuityPlanStatus.choices,
                empty_label=gettext("All statuses"),
            ),
        ],
        active_labels=[
            gettext("search: “{value0}”").format(value0=f"{query}") if query else None,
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
    if not any(has_action_capability(request.user, role, action) for role in CONTINUITY_WRITE_ROLES):
        raise PermissionDenied
    plan = (
        get_object_or_404(authorized_queryset(ContinuityPlan.objects.all(), request.user), pk=pk)
        if pk
        else None
    )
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
            raise PermissionDenied(gettext("The plan is not available for change."))
    was_approved = plan is not None and plan.status == ContinuityPlanStatus.APPROVED
    form = ContinuityPlanForm(request.POST or None, instance=plan)
    _limit_linked_choices(form, request, *CONTINUITY_WRITE_ROLES)
    # The target sets the plan's unit, so offer only units where the action is allowed.
    writable = _action_capabilities(CONTINUITY_WRITE_ROLES, action)
    for name in ("service", "process", "product", "application", "configuration_item"):
        if name in form.fields:
            qs = scope_queryset(form.fields[name].queryset, request.user, roles=writable)
            if plan and (current_target_id := getattr(plan, f"{name}_id")):
                qs = (qs | form.fields[name].queryset.model.objects.filter(pk=current_target_id)).distinct()
            form.fields[name].queryset = qs
    process_context = _process_creation_context(form, request, *CONTINUITY_WRITE_ROLES) if not plan else None
    if request.method == "POST" and form.is_valid():
        try:
            with transaction.atomic():
                lock_graph()
                locked = (
                    ContinuityPlan.objects.select_for_update(of=("self",)).filter(pk=plan.pk).first()
                    if plan
                    else None
                )
                if plan is not None:
                    if locked is None:
                        raise ValidationError(gettext("This continuity plan no longer exists."))
                    _check_action_unit(request.user, locked.unit_id, "update", *CONTINUITY_WRITE_ROLES)
                    if locked.status not in {
                        ContinuityPlanStatus.DRAFT,
                        ContinuityPlanStatus.RETURNED,
                        ContinuityPlanStatus.REVIEW_REQUIRED,
                        ContinuityPlanStatus.APPROVED,
                    }:
                        raise PermissionDenied(gettext("The plan is not available for change."))
                    item = form.save(commit=False)
                    # Keep server-authoritative workflow fields from the locked row.
                    for attr in (
                        "status",
                        "last_review",
                        "reviewer_id",
                        "submitted_by_id",
                        "submitted_at",
                        "returned_by_id",
                        "returned_at",
                        "return_reason",
                        "approved_by_id",
                        "approved_at",
                        "retired_by_id",
                        "retired_at",
                        "retire_reason",
                    ):
                        setattr(item, attr, getattr(locked, attr))
                else:
                    item = form.save(commit=False)
                item.unit = item.target.unit
                _check_action_unit(
                    request.user,
                    item.unit_id,
                    action,
                    *CONTINUITY_WRITE_ROLES,
                )
                was_approved = locked is not None and locked.status == ContinuityPlanStatus.APPROVED
                if was_approved and form.changed_data:
                    # approved_by/approved_at stay: the last approval the review compares with (R3-XCUT-01).
                    item.status = ContinuityPlanStatus.REVIEW_REQUIRED
                item.full_clean()
                item.save()
                if was_approved and item.status == ContinuityPlanStatus.REVIEW_REQUIRED:
                    # The detail names what was edited as the reason for the new review.
                    record_transition(
                        item, request.user, "REVIEW_REQUIRED", metadata={"fields": form.changed_data}
                    )
        except ValidationError as exc:
            form.add_error(None, _error_message(exc))
        else:
            messages.success(request, gettext("Continuity plan saved."))
            return redirect("management:continuity-detail", pk=item.pk)
    return render(
        request,
        "management/form.html",
        {
            "form": form,
            "title": gettext_lazy("Continuity plan"),
            "return_notice": plan
            and plan.status == ContinuityPlanStatus.RETURNED
            and {"reason": plan.return_reason, "actor": plan.returned_by, "at": plan.returned_at},
            "cancel_url": (
                reverse("management:continuity-detail", args=[plan.pk])
                if plan
                else reverse("management:process-detail", args=[process_context.pk])
                if process_context
                else reverse("management:continuity-list")
            ),
            "plan": plan,
        },
    )


@navigation_read_required("continuity")
def continuity_detail(request: HttpRequest, pk) -> HttpResponse:
    plan = get_object_or_404(
        authorized_queryset(
            ContinuityPlan.objects.select_related(
                "unit",
                "service",
                "process",
                "product",
                "application",
                "configuration_item",
                "owner",
                "strategy",
                "reviewer",
                "submitted_by",
                "returned_by",
                "approved_by",
            ).prefetch_related("exercises__exercise_type", "exercises__led_by"),
            request.user,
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
        approval_action="approve",
    )
    # "Send for review" goes back to the plan's reviewer, else its last approver (R4-XCUT-07).
    workflow["preselected_reviewer_id"] = plan.reviewer_id or plan.approved_by_id
    can_operate = plan.status != ContinuityPlanStatus.RETIRED and any(
        has_action_capability(request.user, role, "update", unit_id=str(plan.unit_id))
        for role in CONTINUITY_WRITE_ROLES
    )
    # Completing an exercise runs the planning gate: show it before one is planned.
    gate = planning_gate(plan, request.user) if plan.status != ContinuityPlanStatus.RETIRED else None
    from governance.services.risk_planning import coverage_request_panel

    # Each exercise links the improvements its result opened (R4-XCUT-03).
    exercises = list(plan.exercises.all())
    improvements = _exercise_improvements(request.user, exercises)
    for exercise in exercises:
        exercise.improvement_links = improvements.get(exercise.pk, [])
    show_rto = plan.target.rto_hours is not None or any(ex.achieved_rto_hours is not None for ex in exercises)
    show_rpo = plan.target.rpo_hours is not None or any(ex.achieved_rpo_hours is not None for ex in exercises)
    return render(
        request,
        "management/continuity_detail.html",
        {
            "plan": plan,
            "show_rto": show_rto,
            "show_rpo": show_rpo,
            "exercise_colspan": 4 + int(show_rto) + int(show_rpo),
            # One note after the table explains the rows recorded before integrated planning.
            "exercises_legacy": any(item.legacy_unplanned for item in exercises),
            "workflow": workflow,
            "next_action": continuity_next_action(plan, workflow, can_operate=can_operate, gate=gate),
            "workflow_steps": REVIEW_STEPS,
            "planning_gate": gate,
            "coverage_request": coverage_request_panel(
                request.user, continuity_plan=plan, blocked=bool(gate)
            ),
            "approval_changes": _changes_since_approval(plan),
            "planning_notice": pdca.CONTINUITY_CHANGED
            if plan.status != ContinuityPlanStatus.RETIRED and pdca.continuity_changed(plan)
            else "",
            "can_operate": can_operate,
            "can_exercise": plan.status in EXERCISABLE_PLAN_STATUSES,
        },
    )


def _changes_since_approval(plan):
    """Form fields that differ from the plan's last approved state, read from the audit trail.

    None while the plan is approved or was never approved; ``{"fields": None}`` when the trail
    holds no approved state to compare with (the page then points to the history).
    """
    if plan.status == ContinuityPlanStatus.APPROVED:
        return None
    from core.audit import serialize_instance
    from core.models import AuditEvent

    approved = (
        AuditEvent.objects.filter(
            object_type=plan._meta.label_lower,
            object_id=str(plan.pk),
            action="UPDATE",
            after__status=ContinuityPlanStatus.APPROVED,
        )
        .order_by("-id")
        .values_list("after", flat=True)
        .first()
    )
    if approved is None:
        return {"fields": None} if plan.approved_at else None
    current = serialize_instance(plan)
    return {
        "fields": [
            field.label
            for name, field in ContinuityPlanForm.base_fields.items()
            if name in current and current[name] != approved.get(name)
        ]
    }


@capabilities_required(*CONTINUITY_WRITE_ROLES)
def continuity_exercise_edit(
    request: HttpRequest,
    pk,
    exercise_pk=None,
) -> HttpResponse:
    action = "update" if exercise_pk else "create"
    plan = get_object_or_404(authorized_queryset(ContinuityPlan.objects.all(), request.user), pk=pk)
    _check_action_unit(
        request.user,
        plan.unit_id,
        action,
        *CONTINUITY_WRITE_ROLES,
    )
    require_exercisable_plan(plan)
    exercise = get_object_or_404(ContinuityExercise, pk=exercise_pk, plan=plan) if exercise_pk else None
    if exercise and exercise.outcome != ExerciseOutcome.PLANNED:
        raise PermissionDenied(gettext("Only planned exercises can be altered."))
    approval = plan.approved_at.isoformat() if plan.approved_at else ""
    form = ContinuityExerciseForm(
        request.POST or None, instance=exercise, plan=plan, initial={"plan_approval": approval}
    )
    if request.method == "POST" and form.is_valid():
        try:
            with transaction.atomic():
                lock_graph()
                plan = ContinuityPlan.objects.select_for_update(of=("self",)).get(pk=plan.pk)
                _check_action_unit(request.user, plan.unit_id, action, *CONTINUITY_WRITE_ROLES)
                require_exercisable_plan(plan)
                if exercise is not None:
                    locked_exercise = (
                        ContinuityExercise.objects.select_for_update(of=("self",))
                        .filter(pk=exercise.pk, plan=plan)
                        .first()
                    )
                    if locked_exercise is None or locked_exercise.outcome != ExerciseOutcome.PLANNED:
                        raise PermissionDenied(gettext("Only planned exercises can be altered."))
                current_approval = plan.approved_at.isoformat() if plan.approved_at else ""
                if "plan_approval" in request.POST and form.cleaned_data["plan_approval"] != current_approval:
                    form.add_error(
                        None,
                        gettext(
                            "The approved revision changed. Review the plan before scheduling the exercise."
                        ),
                    )
                else:
                    saved = form.save(commit=False)
                    saved.plan = plan
                    require_exercise_lead(plan, saved.led_by)
                    saved.full_clean()
                    saved.save()
                    if not exercise and current_approval:
                        record_transition(
                            saved,
                            request.user,
                            "PLAN_EXERCISE",
                            metadata={"plan_approved_at": current_approval},
                        )
                    messages.success(request, gettext("Exercise planning saved."))
                    return redirect("management:continuity-detail", pk=plan.pk)
        except ValidationError as exc:
            form.add_error(None, _error_message(exc))
    return render(
        request,
        "management/continuity_exercise_form.html",
        {
            "form": form,
            "planning_gate": planning_gate(plan, request.user),
            "title": gettext_lazy("Planning continuity exercise"),
            "cancel_url": reverse("management:continuity-detail", args=[plan.pk]),
            "plan": plan,
            "exercise": exercise,
            "navigation_exercise_label": (
                gettext("Exercise {value0}").format(value0=localized_date(exercise.scheduled_for))
                if exercise
                else ""
            ),
        },
    )


def _exercise_improvements(user, exercises):
    """The improvements opened for each exercise that the user may open, by exercise id."""
    from governance.service_management_models import ServiceImprovement
    from governance.services.service_management import visible_or_owned

    rows = {}
    for improvement in (
        visible_or_owned(user, ServiceImprovement)
        .filter(continuity_exercise__in=exercises)
        .order_by("created_at")
    ):
        rows.setdefault(improvement.continuity_exercise_id, []).append(
            {
                "title": improvement.title,
                "url": reverse("management:service-management-detail", args=["improvements", improvement.pk]),
            }
        )
    return rows


def _exercise_result_message(user, exercise):
    """The result recorded, and the improvement its deviation opened, named and linked (R4-XCUT-03)."""
    from core.forms import person_label
    from governance.service_management_models import ServiceImprovement

    improvement = (
        ServiceImprovement.objects.filter(source_key=f"continuity:{exercise.pk}")
        .select_related("owner")
        .first()
    )
    if improvement is None:
        return gettext("Exercise result recorded.")
    values = {"title": improvement.title, "person": person_label(improvement.owner)}
    if link := _exercise_improvements(user, [exercise]).get(exercise.pk):
        return format_html(
            gettext('Exercise result recorded. Improvement <a href="{url}">{title}</a> opened for {person}.'),
            url=link[0]["url"],
            **values,
        )
    return gettext("Exercise result recorded. Improvement {title} opened for {person}.").format(**values)


@capabilities_required(*CONTINUITY_WRITE_ROLES, action="execute")
def continuity_exercise_complete(request: HttpRequest, pk) -> HttpResponse:
    exercise = get_object_or_404(
        ContinuityExercise.objects.select_related("plan").filter(
            plan__in=authorized_queryset(ContinuityPlan.objects.all(), request.user)
        ),
        pk=pk,
    )
    _check_action_unit(
        request.user,
        exercise.plan.unit_id,
        "execute",
        *CONTINUITY_WRITE_ROLES,
    )
    require_exercisable_plan(exercise.plan)
    if exercise.outcome != ExerciseOutcome.PLANNED:
        raise PermissionDenied(gettext("The exercise has already been terminated."))
    form = ContinuityExerciseCompletionForm(
        request.POST or None,
        instance=exercise,
        # Exercises usually run on the planned day.
        initial={"occurred_on": min(exercise.scheduled_for, timezone.localdate())},
    )
    if request.method == "POST" and form.is_valid():
        try:
            complete_continuity_exercise(
                exercise,
                request.user,
                outcome=form.cleaned_data["outcome"],
                occurred_on=form.cleaned_data["occurred_on"],
                achieved_rto_hours=form.cleaned_data.get("achieved_rto_hours"),
                achieved_rpo_hours=form.cleaned_data.get("achieved_rpo_hours"),
                findings=form.cleaned_data["findings"],
                corrective_actions=form.cleaned_data["corrective_actions"],
                action_due=form.cleaned_data["action_due"],
            )
        except ValidationError as exc:
            form.add_error(None, _error_message(exc))
        else:
            messages.success(request, _exercise_result_message(request.user, exercise))
            return redirect("management:continuity-detail", pk=exercise.plan_id)
    gate = planning_gate(exercise.plan, request.user)
    return render(
        request,
        "management/form.html",
        {
            "form": form,
            "planning_gate": gate,
            "submit_blocked": bool(gate),
            "title": gettext_lazy("Conclude continuity exercise"),
            "submit_label": gettext("Complete exercise"),
            "cancel_url": reverse("management:continuity-detail", args=[exercise.plan_id]),
            "plan": exercise.plan,
            "exercise": exercise,
            "navigation_exercise_label": gettext("Exercise {value0}").format(
                value0=localized_date(exercise.scheduled_for)
            ),
        },
    )


@capabilities_required(*CONTINUITY_WRITE_ROLES, action="update")
@require_POST
def continuity_exercise_cancel(request: HttpRequest, pk) -> HttpResponse:
    exercise = get_object_or_404(
        ContinuityExercise.objects.select_related("plan").filter(
            plan__in=authorized_queryset(ContinuityPlan.objects.all(), request.user)
        ),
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
        messages.success(request, gettext("Exercise cancelled with preserved history."))
    except ValidationError as exc:
        messages.error(request, _error_message(exc))
    return redirect("management:continuity-detail", pk=exercise.plan_id)


@capabilities_required(*CONTINUITY_WRITE_ROLES, action="update")
@require_POST
def continuity_retire(request: HttpRequest, pk) -> HttpResponse:
    plan = get_object_or_404(authorized_queryset(ContinuityPlan.objects.all(), request.user), pk=pk)
    _check_action_unit(
        request.user,
        plan.unit_id,
        "update",
        *CONTINUITY_WRITE_ROLES,
    )
    try:
        retire_continuity_plan(plan, request.user, reason=_posted_reason(request))
        messages.success(request, gettext("Plan withdrawn; its history remains available."))
    except ValidationError as exc:
        messages.error(request, _error_message(exc))
    return redirect("management:continuity-detail", pk=pk)


@capabilities_required(*CONTINUITY_WRITE_ROLES, action="update")
@require_POST
def continuity_submit(request: HttpRequest, pk) -> HttpResponse:
    plan = get_object_or_404(authorized_queryset(ContinuityPlan.objects.all(), request.user), pk=pk)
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
        messages.success(request, gettext("Plan sent to the assigned reviewer."))
        return redirect(reverse("management:continuity-detail", args=[pk], fragment="continuity-review"))
    except ValidationError as exc:
        messages.error(request, _error_message(exc))
    return redirect("management:continuity-detail", pk=pk)


@capabilities_required(CapabilityCode.CONTINUITY_REVIEW, action="review")
@require_POST
def continuity_return(request: HttpRequest, pk) -> HttpResponse:
    plan = get_object_or_404(authorized_queryset(ContinuityPlan.objects.all(), request.user), pk=pk)
    _check_action_unit(
        request.user,
        plan.unit_id,
        "review",
        *CONTINUITY_REVIEW_ROLES,
    )
    try:
        return_continuity_plan(plan, request.user, reason=_posted_reason(request))
        messages.success(request, gettext("Plan returned for correction."))
    except ValidationError as exc:
        messages.error(request, _error_message(exc))
    return redirect("management:continuity-detail", pk=pk)


@capabilities_required(CapabilityCode.CONTINUITY_REVIEW, action="approve")
@require_POST
def continuity_approve(request: HttpRequest, pk) -> HttpResponse:
    plan = get_object_or_404(authorized_queryset(ContinuityPlan.objects.all(), request.user), pk=pk)
    _check_action_unit(
        request.user,
        plan.unit_id,
        "approve",
        *CONTINUITY_REVIEW_ROLES,
    )
    try:
        approve_continuity_plan(plan, request.user)
        messages.success(request, gettext("Plan approved."))
    except ValidationError as exc:
        messages.error(request, _error_message(exc))
    return redirect("management:continuity-detail", pk=pk)


@login_required
@require_POST
def continuity_reassign(request: HttpRequest, pk) -> HttpResponse:
    plan = get_object_or_404(authorized_queryset(ContinuityPlan.objects.all(), request.user), pk=pk)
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
        messages.success(request, gettext("Reviewer changed."))
    except ValidationError as exc:
        messages.error(request, _error_message(exc))
    return redirect("management:continuity-detail", pk=pk)
