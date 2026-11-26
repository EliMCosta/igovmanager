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
from django.utils.translation import gettext, gettext_lazy
from django.views.decorators.http import require_http_methods, require_POST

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
from core.review import reviewer_queryset
from core.unit_scope import scope_url
from governance.forms import (
    SupplierActionCompletionForm,
    SupplierEvaluationForm,
)
from governance.management_views.common import (
    _check_action_unit,
    _error_message,
    _form_error_message,
    _limit_form_units,
    _page,
    _posted_reason,
    _posted_reassignment,
    _posted_reviewer,
    _scoped,
    _workflow_actions,
    capabilities_required,
)
from governance.models import (
    Contract,
    EvaluationState,
    Supplier,
    SupplierEvaluation,
)
from governance.services.contracts import scoped_suppliers
from governance.services.finance import _is_uuid
from governance.services.oversight import (
    approve_supplier_evaluation,
    complete_supplier_action,
    discard_supplier_evaluation,
    reassign_supplier_evaluation,
    reassign_supplier_evaluator,
    return_supplier_evaluation,
    submit_supplier_evaluation,
)
from governance.services.supplier_evidence import latest_approved_evaluations, supplier_period_evidence
from work.project_services import lock_graph

SUPPLIER_EVALUATION_ROLES = (CapabilityCode.SUPPLIER_EVALUATIONS_MANAGE,)

# Fiscal follow-up of a contract is a different grant from evaluating its supplier:
# say which one is missing instead of leaving a bare denial to be guessed at.
SUPPLIER_EVALUATION_DENIED = gettext_lazy(
    "Creating or changing a supplier evaluation requires the supplier evaluation "
    "management role in the unit. Contract inspection alone does not grant it; "
    "ask a contracts manager to record the evaluation or to assign an evaluator."
)


SUPPLIER_EVALUATION_REVIEW_ROLES = (CapabilityCode.SUPPLIER_EVALUATIONS_REVIEW,)

SUPPLIER_EVALUATION_STEPS = (
    gettext_lazy("Draft and submit"),
    gettext_lazy("Review and approve"),
    gettext_lazy("Action plan"),
)


def _supplier_evaluation_next_action(
    evaluation: SupplierEvaluation, workflow: dict, can_complete_action: bool
) -> dict:
    def _name(person):
        return (person.get_full_name() or person.username) if person else ""

    if evaluation.state in {EvaluationState.DRAFT, EvaluationState.RETURNED}:
        return {
            "action": gettext("Complete and submit the supplier evaluation"),
            "action_url": reverse("management:supplier-evaluation-edit", args=[evaluation.pk])
            if workflow.get("can_edit")
            else None,
            "action_label": gettext("Edit evaluation") if workflow.get("can_edit") else "",
            "responsible": _name(evaluation.evaluator),
            "can_act": bool(workflow.get("can_edit")),
            "step": 1,
        }
    if evaluation.state == EvaluationState.REVIEW:
        can_decide = bool(workflow.get("can_decide"))
        return {
            "action": gettext("Review, approve or return the supplier evaluation"),
            "responsible": _name(evaluation.reviewer),
            "can_act": can_decide,
            "step": 2,
        }
    if evaluation.action_pending:
        detail_url = reverse("management:supplier-evaluation-detail", args=[evaluation.pk])
        return {
            "action": gettext("Execute and conclude the corrective action plan"),
            "action_url": f"{detail_url}#action-completion" if can_complete_action else None,
            "action_label": gettext("Conclude plan") if can_complete_action else "",
            "responsible": _name(evaluation.action_responsible or evaluation.evaluator),
            "deadline": evaluation.action_due,
            "can_act": can_complete_action,
            "step": 3,
        }
    return {
        "action": gettext("Evaluation approved and completed"),
        "responsible": "",
        "step": 4,
    }


SUPPLIER_EVALUATION_SORT_FIELDS = {
    "supplier": "supplier__legal_name",
    "period": "period_start",
    "status": "state",
}


@navigation_read_required("supplier-performance")
@require_http_methods(["GET", "HEAD"])
def supplier_evaluation_list(request: HttpRequest) -> HttpResponse:
    queryset = _scoped(
        SupplierEvaluation.objects.select_related(
            "unit", "supplier", "evaluator", "reviewer", "approved_by", "action_responsible"
        ),
        request,
    )
    query = request.GET.get("q", "").strip()
    focus = request.GET.get("focus", "").strip()
    state = request.GET.get("state", "").strip()
    if focus not in {"", "action-required", "overdue", "latest-approved"}:
        focus = ""
    if state not in {"", *EvaluationState.values}:
        state = ""
    if query:
        queryset = queryset.filter(
            Q(supplier__legal_name__icontains=query)
            | Q(supplier__trade_name__icontains=query)
            | Q(unit__code__icontains=query)
            | Q(unit__name__icontains=query)
            | Q(evaluator__first_name__icontains=query)
            | Q(evaluator__last_name__icontains=query)
            | Q(evaluator__username__icontains=query)
        )

    queryset = filter_field(
        queryset, request.GET, "state", "state", default=state, allowed={"", *EvaluationState.values}
    )
    supplier_label = ""
    if supplier_id := request.GET.get("supplier", "").strip():
        # Reached from the supplier page; an unknown value lists nothing.
        if _is_uuid(supplier_id):
            queryset = queryset.filter(supplier_id=supplier_id)
            supplier_obj = scoped_suppliers(request.user).filter(pk=supplier_id).first()
            supplier_label = (
                gettext("supplier: {value0}").format(value0=supplier_obj.legal_name)
                if supplier_obj
                else gettext("supplier filter")
            )
        else:
            queryset = queryset.none()
            supplier_label = gettext("supplier filter")
    contract_label = ""
    if contract_id := request.GET.get("contract", "").strip():
        # Reached from the contract page; an unknown value lists nothing.
        if _is_uuid(contract_id):
            queryset = queryset.filter(contract_id=contract_id)
            contract_obj = scope_queryset(Contract.objects.all(), request.user).filter(pk=contract_id).first()
            contract_label = (
                gettext("contract: {value0}").format(value0=contract_obj.display_number)
                if contract_obj
                else gettext("contract filter")
            )
        else:
            queryset = queryset.none()
            contract_label = gettext("contract filter")

    def _filter_focus(queryset, focus):
        if focus == "latest-approved":
            queryset = latest_approved_evaluations(queryset)
        elif focus in {"action-required", "overdue"}:
            queryset = queryset.filter(
                state=EvaluationState.APPROVED,
                action_completed_at__isnull=True,
            ).exclude(action_plan="")
            if focus == "overdue":
                queryset = queryset.filter(action_due__lt=timezone.localdate())
        return queryset

    queryset = filter_options(
        queryset,
        request.GET,
        "focus",
        focus,
        _filter_focus,
        allowed={"", "action-required", "overdue", "latest-approved"},
    )
    score_rows = (
        list(
            queryset.values_list(
                "quality_score",
                "timeliness_score",
                "support_score",
                "compliance_score",
            )
        )
        if focus == "latest-approved"
        else []
    )
    average_score = sum(sum(values) / 4 for values in score_rows) / len(score_rows) if score_rows else None
    queryset = apply_sort(queryset, request, SUPPLIER_EVALUATION_SORT_FIELDS)
    page = _page(request, queryset)
    labels = {
        "action-required": gettext("Approved evaluations pending action"),
        "overdue": gettext("overdue supplier actions"),
        "latest-approved": gettext("last evaluation approved by supplier, unit and contract"),
    }
    filters = list_filter_context(
        clear_url=reverse("management:supplier-evaluation-list"),
        total=page.paginator.count,
        filter_id="supplier-evaluation-filters",
        controls=[
            search_filter(
                "q",
                gettext("Search"),
                query,
                placeholder=gettext("Supplier, unit or evaluator"),
            ),
            choice_filter(
                "focus",
                gettext("Focus"),
                focus,
                [
                    ("action-required", gettext("Pending action")),
                    ("overdue", gettext("Overdue action")),
                    ("latest-approved", gettext("Last approved by supplier, unit and contract")),
                ],
                empty_label=gettext("Full history"),
            ),
            choice_filter(
                "state",
                gettext("Status"),
                state,
                EvaluationState.choices,
                empty_label=gettext("All statuses"),
            ),
        ],
        active_labels=[
            gettext("search: “{value0}”").format(value0=f"{query}") if query else None,
            labels.get(focus),
            dict(EvaluationState.choices).get(state),
            supplier_label or None,
            contract_label or None,
        ],
        hidden={"supplier": supplier_id, "contract": contract_id},
    )
    return render(
        request,
        "management/supplier_evaluation_list.html",
        {
            "page": page,
            "query": query,
            "focus": focus,
            "state": state,
            "filter_summary": average_score,
            "filter_summary_label": gettext("Average score of the set"),
            "filter_summary_format": "decimal",
            "has_filter_summary": focus == "latest-approved",
            **filters,
        },
    )


@login_required
@require_http_methods(["GET", "HEAD"])
def supplier_evaluation_detail(request: HttpRequest, pk) -> HttpResponse:
    evaluation = get_object_or_404(
        authorized_queryset(
            SupplierEvaluation.objects.select_related(
                "unit",
                "supplier",
                "contract",
                "evaluator",
                "reviewer",
                "submitted_by",
                "returned_by",
                "approved_by",
                "action_responsible",
                "action_completed_by",
            ),
            request.user,
        ),
        pk=pk,
    )
    editable = evaluation.state in {EvaluationState.DRAFT, EvaluationState.RETURNED}
    can_update = has_action_capability(
        request.user, CapabilityCode.SUPPLIER_EVALUATIONS_MANAGE, "update", unit_id=str(evaluation.unit_id)
    )
    can_delete = has_action_capability(
        request.user, CapabilityCode.SUPPLIER_EVALUATIONS_MANAGE, "delete", unit_id=str(evaluation.unit_id)
    )
    workflow = _workflow_actions(
        request.user,
        state=evaluation.state,
        reviewer=evaluation.reviewer,
        review_state=EvaluationState.REVIEW,
        roles=SUPPLIER_EVALUATION_REVIEW_ROLES,
        unit_id=evaluation.unit_id,
        can_edit=(editable and evaluation.evaluator_id == request.user.pk and can_update),
        can_submit=(editable and evaluation.evaluator_id == request.user.pk and can_update),
        exclude_user_ids={evaluation.evaluator_id},
        approval_action="approve",
    )
    can_complete_action = bool(
        evaluation.state == EvaluationState.APPROVED
        and evaluation.action_plan
        and not evaluation.action_completed_at
        and (
            any(
                has_action_capability(request.user, role, "execute", unit_id=str(evaluation.unit_id))
                for role in SUPPLIER_EVALUATION_REVIEW_ROLES
            )
        )
    )
    can_change_evaluator = editable and has_action_capability(
        request.user, CapabilityCode.SUPPLIER_EVALUATIONS_MANAGE, "reassign", unit_id=str(evaluation.unit_id)
    )
    return render(
        request,
        "management/supplier_evaluation_detail.html",
        {
            "evaluation": evaluation,
            "can_discard": editable and evaluation.evaluator_id == request.user.pk and can_delete,
            "evaluator_choices": _evaluator_choices(evaluation) if can_change_evaluator else None,
            "contract_readable": bool(evaluation.contract_id)
            and authorized_queryset(Contract.objects.filter(pk=evaluation.contract_id), request.user).exists(),
            "evidence": supplier_period_evidence(evaluation, request.user),
            "workflow": workflow,
            "next_action": _supplier_evaluation_next_action(evaluation, workflow, can_complete_action),
            "workflow_steps": SUPPLIER_EVALUATION_STEPS,
            "can_complete_action": can_complete_action,
            "action_form": (
                SupplierActionCompletionForm(
                    responsible_queryset=reviewer_queryset(
                        roles=SUPPLIER_EVALUATION_REVIEW_ROLES,
                        unit_id=evaluation.unit_id,
                    )
                )
                if can_complete_action
                else None
            ),
        },
    )


def _past_deadline_warning(evaluation) -> str:
    return gettext("The action deadline ({value0}) has already passed: the action plan is overdue.").format(
        value0=localized_date(evaluation.action_due)
    )


def _draft_evidence(form, user) -> dict:
    """Measured evidence for the contract or supplier and the period typed so far, within what the user may pick."""
    try:
        dates = [form.fields[name].to_python(form[name].value()) for name in ("period_start", "period_end")]
        contract_id = form["contract"].value() or None
        contract = form.fields["contract"].queryset.filter(pk=contract_id).first() if contract_id else None
        supplier_id = form["supplier"].value() or (contract.supplier_id if contract else None)
        supplier = form.fields["supplier"].queryset.filter(pk=supplier_id or None).first()
        unit_id = form["unit"].value() or None
        # Only a unit the user may pick: the preview must not aggregate another unit's contracts.
        if not contract and not unit_id:
            return {}
        if not contract and unit_id and not form.fields["unit"].queryset.filter(pk=unit_id).exists():
            return {}
    except (ValidationError, ValueError):
        return {}
    if supplier is None or not all(dates) or dates[0] > dates[1] or (contract_id and contract is None):
        return {}
    draft = SupplierEvaluation(
        supplier=supplier,
        contract=contract,
        # A contract is evaluated in its own unit.
        unit_id=contract.unit_id if contract else unit_id,
        evaluator=user,
        period_start=dates[0],
        period_end=dates[1],
    )
    return {"evaluation": draft, "evidence": supplier_period_evidence(draft, user)}


def _check_editable(evaluation, user) -> None:
    if evaluation.state not in {EvaluationState.DRAFT, EvaluationState.RETURNED}:
        raise PermissionDenied(gettext("Only editable evaluations can be changed."))
    if evaluation.evaluator_id != user.pk:
        raise PermissionDenied(gettext("Only the assigned evaluator can change the evaluation."))


@capabilities_required(*SUPPLIER_EVALUATION_ROLES, message=SUPPLIER_EVALUATION_DENIED)
@require_http_methods(["GET", "HEAD", "POST"])
def supplier_evaluation_edit(request: HttpRequest, pk=None) -> HttpResponse:
    action = "update" if pk else "create"
    if not any(has_action_capability(request.user, role, action) for role in SUPPLIER_EVALUATION_ROLES):
        raise PermissionDenied(SUPPLIER_EVALUATION_DENIED)
    evaluation = (
        get_object_or_404(authorized_queryset(SupplierEvaluation.objects.all(), request.user), pk=pk)
        if pk
        else None
    )
    if evaluation:
        _check_action_unit(
            request.user,
            evaluation.unit_id,
            "update",
            *SUPPLIER_EVALUATION_ROLES,
        )
        _check_editable(evaluation, request.user)
    # "Create an evaluation of this contract" arrives with the contract, supplier and unit; the
    # supplier picker re-requests the page with its choice to narrow the contracts.
    initial = {
        k: request.GET[k]
        for k in ("contract", "supplier", "unit", "period_start", "period_end")
        if k in request.GET
    }
    form = SupplierEvaluationForm(request.POST or None, instance=evaluation, initial=initial)
    _limit_form_units(
        form,
        request.user,
        *SUPPLIER_EVALUATION_ROLES,
        action="update" if evaluation else "create",
    )
    supplier_field = form.fields["supplier"]
    suppliers = scoped_suppliers(request.user, CapabilityCode.SUPPLIER_EVALUATIONS_MANAGE)
    if evaluation is not None:
        suppliers = (suppliers | Supplier.objects.filter(pk=evaluation.supplier_id)).distinct()
    supplier_field.queryset = suppliers
    if not supplier_field.queryset.exists():
        supplier_field.disabled = True
        supplier_field.help_text = gettext(
            "No supplier is available to you: suppliers appear here when they have a contract in a unit "
            "where you manage supplier evaluations, or when you can read suppliers or contracts. Ask an "
            "administrator for that access."
        )
    contracts = authorized_queryset(Contract.objects.select_related("supplier"), request.user)
    # An evaluator who cannot read the stored contract keeps it: it stays valid and the field is locked,
    # as an option they cannot see would be posted blank and detach it.
    stored = evaluation.contract_id if evaluation else None
    locked = (
        bool(stored) and not authorized_queryset(Contract.objects.filter(pk=stored), request.user).exists()
    )
    if supplier_id := form["supplier"].value():
        try:
            contracts = contracts.filter(supplier_id=supplier_id)
            # Contract read is its own grant: say why the supplier's contracts are not offered.
            hidden = not contracts.exists() and Contract.objects.filter(supplier_id=supplier_id).exists()
        except ValidationError:
            contracts, hidden = contracts.none(), False
        if hidden:
            form.fields["contract"].help_text = gettext(
                "You have no access to this supplier's contracts, so none can be linked here. Ask an "
                "administrator for contract read access, or evaluate the supplier without a contract."
            )
    if locked:
        contracts = Contract.objects.select_related("supplier").filter(pk=stored)
        supplier_field.disabled = True
        form.fields["contract"].disabled = True
        form.fields["contract"].help_text = gettext(
            "You cannot read this contract, so it stays linked and cannot be changed here."
        )
    form.fields["contract"].queryset = contracts.order_by("-year", "number")
    # A contract fixes the unit (SupplierEvaluation.clean): show it rather than offer another one.
    try:
        chosen = contracts.filter(pk=form["contract"].value() or None).first()
    except (ValidationError, ValueError):
        chosen = None
    if chosen is not None:
        form.fields["unit"].disabled = True
        if not locked and (evaluation is None or chosen.pk != evaluation.contract_id):
            form.initial["unit"] = chosen.unit_id
    # The whole field is refreshed, so its explanation follows the chosen supplier.
    contract_field = "[data-field-name=contract]"
    evidence_slot = "#evaluation-evidence-slot"
    evidence_indicator = "#evaluation-evidence-loading"
    refresh = {
        "hx-get": scope_url(request, request.path),
        "hx-trigger": "change",
        "hx-swap": "outerHTML",
        "hx-indicator": evidence_indicator,
    }
    include = ",".join(
        f"#{form[name].auto_id}" for name in ("supplier", "contract", "unit", "period_start", "period_end")
    )
    supplier_field.widget.attrs.update(
        {
            **refresh,
            "hx-include": include,
            "hx-target": contract_field,
            "hx-select": contract_field,
            "hx-select-oob": evidence_slot,
        }
    )
    # The measured evidence shows before the scores are typed.
    for name in ("contract", "unit", "period_start", "period_end"):
        form.fields[name].widget.attrs.update(
            {**refresh, "hx-include": include, "hx-target": evidence_slot, "hx-select": evidence_slot}
        )
    # The contract also fixes the unit: refresh that field, and the evidence out of band.
    unit_field = "[data-field-name=unit]"
    form.fields["contract"].widget.attrs.update(
        {"hx-target": unit_field, "hx-select": unit_field, "hx-select-oob": evidence_slot}
    )
    from work.permissions import eligible_users

    # SupplierEvaluation.clean() requires the evaluator to manage evaluations in the unit.
    form.fields["evaluator"].queryset = eligible_users(
        form.fields["unit"].queryset.values("pk"),
        capability=CapabilityCode.SUPPLIER_EVALUATIONS_MANAGE,
        action=action,
        include=[evaluation.evaluator_id if evaluation else None],
    )
    if evaluation is not None:
        # Another evaluator takes over only via the change-evaluator action (with RBAC, reason & audit).
        form.fields["evaluator"].disabled = True
    if request.method == "POST" and form.is_valid():
        with transaction.atomic():
            if evaluation:
                # Lock, then re-read and validate again: the form saves every column, and a submit
                # committed while this request waited must not be written back to a draft.
                lock_graph()
                form.instance = get_object_or_404(
                    SupplierEvaluation.objects.select_for_update(), pk=evaluation.pk
                )
                _check_action_unit(request.user, form.instance.unit_id, "update", *SUPPLIER_EVALUATION_ROLES)
                _check_editable(form.instance, request.user)
                form.full_clean()
            saved = form.save() if form.is_valid() else None
        if saved:
            messages.success(
                request,
                gettext("Supplier evaluation saved as draft.")
                if saved.state == EvaluationState.DRAFT
                else gettext("Supplier evaluation saved. Submit it again for review."),
            )
            return redirect("management:supplier-evaluation-detail", pk=saved.pk)
    return render(
        request,
        "management/form.html",
        {
            "form": form,
            **_draft_evidence(form, request.user),
            "title": gettext_lazy("Supplier evaluation"),
            "cancel_url": (
                reverse("management:supplier-evaluation-detail", args=[evaluation.pk])
                if evaluation
                else reverse("management:supplier-evaluation-list")
            ),
        },
    )


@capabilities_required(*SUPPLIER_EVALUATION_ROLES, action="update")
@require_POST
def supplier_evaluation_submit(request: HttpRequest, pk) -> HttpResponse:
    evaluation = get_object_or_404(authorized_queryset(SupplierEvaluation.objects.all(), request.user), pk=pk)
    _check_action_unit(
        request.user,
        evaluation.unit_id,
        "update",
        *SUPPLIER_EVALUATION_ROLES,
    )
    try:
        reviewer = _posted_reviewer(
            request,
            roles=SUPPLIER_EVALUATION_REVIEW_ROLES,
            unit_id=evaluation.unit_id,
            exclude_user_ids={evaluation.evaluator_id},
        )
        submit_supplier_evaluation(evaluation, request.user, reviewer)
        messages.success(request, gettext("Evaluation sent to the assigned reviewer."))
        if evaluation.action_deadline_past:
            messages.warning(request, _past_deadline_warning(evaluation))
    except ValidationError as exc:
        messages.error(request, _error_message(exc))
    return redirect("management:supplier-evaluation-detail", pk=pk)


@capabilities_required(*SUPPLIER_EVALUATION_REVIEW_ROLES, action="review")
@require_POST
def supplier_evaluation_return(request: HttpRequest, pk) -> HttpResponse:
    evaluation = get_object_or_404(authorized_queryset(SupplierEvaluation.objects.all(), request.user), pk=pk)
    _check_action_unit(
        request.user,
        evaluation.unit_id,
        "review",
        *SUPPLIER_EVALUATION_REVIEW_ROLES,
    )
    try:
        return_supplier_evaluation(evaluation, request.user, reason=_posted_reason(request))
        messages.success(request, gettext("Evaluation returned for correction."))
    except ValidationError as exc:
        messages.error(request, _error_message(exc))
    return redirect("management:supplier-evaluation-detail", pk=pk)


@capabilities_required(*SUPPLIER_EVALUATION_REVIEW_ROLES, action="approve")
@require_POST
def supplier_evaluation_approve(request: HttpRequest, pk) -> HttpResponse:
    evaluation = get_object_or_404(authorized_queryset(SupplierEvaluation.objects.all(), request.user), pk=pk)
    _check_action_unit(
        request.user,
        evaluation.unit_id,
        "approve",
        *SUPPLIER_EVALUATION_REVIEW_ROLES,
    )
    try:
        approve_supplier_evaluation(evaluation, request.user)
        messages.success(request, gettext("Evaluation approved."))
        if evaluation.action_deadline_past:
            messages.warning(request, _past_deadline_warning(evaluation))
    except ValidationError as exc:
        messages.error(request, "; ".join(exc.messages))
    return redirect("management:supplier-evaluation-detail", pk=pk)


@login_required
@require_POST
def supplier_evaluation_reassign(request: HttpRequest, pk) -> HttpResponse:
    evaluation = get_object_or_404(authorized_queryset(SupplierEvaluation.objects.all(), request.user), pk=pk)
    _check_action_unit(
        request.user,
        evaluation.unit_id,
        "reassign",
        *SUPPLIER_EVALUATION_REVIEW_ROLES,
    )
    try:
        reviewer, reason = _posted_reassignment(
            request,
            roles=SUPPLIER_EVALUATION_REVIEW_ROLES,
            unit_id=evaluation.unit_id,
            exclude_user_ids={evaluation.evaluator_id},
        )
        reassign_supplier_evaluation(evaluation, request.user, reviewer, reason=reason)
        messages.success(request, gettext("Reviewer changed."))
    except ValidationError as exc:
        messages.error(request, _error_message(exc))
    return redirect("management:supplier-evaluation-detail", pk=pk)


@login_required
@require_POST
def supplier_evaluation_delete(request: HttpRequest, pk) -> HttpResponse:
    evaluation = get_object_or_404(authorized_queryset(SupplierEvaluation.objects.all(), request.user), pk=pk)
    _check_action_unit(request.user, evaluation.unit_id, "delete", *SUPPLIER_EVALUATION_ROLES)
    try:
        discard_supplier_evaluation(evaluation, request.user)
    except ValidationError as exc:
        messages.error(request, _error_message(exc))
        return redirect("management:supplier-evaluation-detail", pk=pk)
    messages.success(request, gettext("Draft evaluation discarded."))
    return redirect("management:supplier-evaluation-list")


@login_required
@require_POST
def supplier_evaluation_evaluator(request: HttpRequest, pk) -> HttpResponse:
    evaluation = get_object_or_404(authorized_queryset(SupplierEvaluation.objects.all(), request.user), pk=pk)
    _check_action_unit(request.user, evaluation.unit_id, "reassign", *SUPPLIER_EVALUATION_ROLES)
    value = request.POST.get("evaluator", "")
    evaluator = (
        _evaluator_choices(evaluation).filter(pk=value).first()
        if 0 < len(value) <= 18 and value.isascii() and value.isdigit()
        else None
    )
    try:
        if evaluator is None:
            raise ValidationError(gettext("Select a valid evaluator."))
        reassign_supplier_evaluator(
            evaluation, request.user, evaluator, reason=request.POST.get("reason", "")
        )
        messages.success(request, gettext("Evaluator changed."))
    except ValidationError as exc:
        messages.error(request, _error_message(exc))
    return redirect("management:supplier-evaluation-detail", pk=pk)


def _evaluator_choices(evaluation):
    """Who may take over the evaluation: those managing supplier evaluations in its unit."""
    from work.permissions import eligible_users

    return eligible_users(
        {evaluation.unit_id}, capability=CapabilityCode.SUPPLIER_EVALUATIONS_MANAGE, action="update"
    ).exclude(pk=evaluation.evaluator_id)


@login_required
@require_POST
def supplier_evaluation_complete_action(request: HttpRequest, pk) -> HttpResponse:
    evaluation = get_object_or_404(authorized_queryset(SupplierEvaluation.objects.all(), request.user), pk=pk)
    _check_action_unit(
        request.user,
        evaluation.unit_id,
        "execute",
        *SUPPLIER_EVALUATION_REVIEW_ROLES,
    )
    form = SupplierActionCompletionForm(
        request.POST,
        responsible_queryset=reviewer_queryset(
            roles=SUPPLIER_EVALUATION_REVIEW_ROLES,
            unit_id=evaluation.unit_id,
        ),
    )
    if form.is_valid():
        try:
            complete_supplier_action(
                evaluation,
                request.user,
                responsible=form.cleaned_data["action_responsible"],
                notes=form.cleaned_data["action_completion_notes"],
                evidence_url=form.cleaned_data["action_evidence_url"],
            )
        except ValidationError as exc:
            messages.error(request, _error_message(exc))
        else:
            messages.success(request, gettext("Action plan completed with registered evidence."))
    else:
        messages.error(request, _form_error_message(form))
    return redirect("management:supplier-evaluation-detail", pk=pk)
