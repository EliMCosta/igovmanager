from __future__ import annotations

from functools import wraps
from uuid import UUID

from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.db.models import (
    Q,
)
from django.http import Http404, HttpRequest
from django.shortcuts import get_object_or_404

from core.list_filters import PAGE_SIZE
from core.models import CapabilityCode
from core.permissions import (
    action_capability_candidates,
    globally_scoped,
    has_action_capability,
    permitted_unit_ids,
    scope_queryset,
)
from core.review import reviewer_queryset
from governance.forms import (
    ReviewerAssignmentForm,
    WorkflowReasonForm,
    WorkflowReassignForm,
)
from governance.models import (
    Application,
    ConfigurationItem,
    Contract,
    GovernanceBody,
    GuidingDocumentKind,
    ICTStrategicObjective,
    InstitutionalObjective,
    ITProcess,
    Product,
    Service,
)
from governance.services.objectives import objective_catalog
from governance.services.scoped_records import scoped_governance_records


def _is_valid_uuid(value: str) -> bool:
    try:
        UUID(str(value))
    except (ValueError, TypeError, AttributeError):
        return False
    return True


def _error_message(exc: ValidationError) -> str:
    if hasattr(exc, "message_dict"):
        return "; ".join(message for messages_list in exc.message_dict.values() for message in messages_list)
    return "; ".join(exc.messages)


def _flatten_detail(detail) -> list[str]:
    if isinstance(detail, dict):
        return [text for value in detail.values() for text in _flatten_detail(value)]
    if isinstance(detail, (list, tuple)):
        return [text for value in detail for text in _flatten_detail(value)]
    return [str(detail)]


def _api_error_message(exc) -> str:
    """Readable text for a DRF or Django ValidationError, never its repr."""
    if hasattr(exc, "detail"):
        return "; ".join(_flatten_detail(exc.detail))
    return _error_message(exc)


def _form_error_message(form) -> str:
    return "; ".join(str(message) for messages_list in form.errors.values() for message in messages_list)


def _posted_reviewer(request, *, roles, unit_id=None, exclude_user_ids=()):
    form = ReviewerAssignmentForm(
        request.POST,
        reviewer_queryset=reviewer_queryset(
            roles=roles,
            unit_id=unit_id,
            exclude_user_ids=exclude_user_ids,
        ),
    )
    if not form.is_valid():
        raise ValidationError(_form_error_message(form))
    return form.cleaned_data["reviewer"]


def _posted_reason(request) -> str:
    form = WorkflowReasonForm(request.POST)
    if not form.is_valid():
        raise ValidationError(_form_error_message(form))
    return form.cleaned_data["reason"]


def _posted_reassignment(request, *, roles, unit_id=None, exclude_user_ids=()):
    form = WorkflowReassignForm(
        request.POST,
        reviewer_queryset=reviewer_queryset(
            roles=roles,
            unit_id=unit_id,
            exclude_user_ids=exclude_user_ids,
        ),
    )
    if not form.is_valid():
        raise ValidationError(_form_error_message(form))
    return form.cleaned_data["reviewer"], form.cleaned_data["reason"]


def _workflow_actions(
    user,
    *,
    state,
    reviewer,
    review_state,
    roles,
    unit_id=None,
    can_edit=False,
    can_submit=False,
    exclude_user_ids=(),
    approval_action=None,
):
    scope = str(unit_id) if unit_id else ""
    can_decide = bool(
        state == review_state
        and reviewer
        and reviewer.pk == user.pk
        and any(has_action_capability(user, role, "review", unit_id=scope) for role in roles)
    )
    can_reassign = bool(
        state == review_state
        and any(has_action_capability(user, role, "reassign", unit_id=scope) for role in roles)
    )
    choices = reviewer_queryset(
        roles=roles,
        unit_id=unit_id,
        exclude_user_ids=exclude_user_ids,
    )
    return {
        "is_in_review": state == review_state,
        "can_edit": can_edit,
        "can_submit": can_submit,
        "can_decide": can_decide,
        "can_approve": None
        if approval_action is None
        else can_decide
        and any(has_action_capability(user, role, approval_action, unit_id=scope) for role in roles),
        "can_reassign": can_reassign,
        "reviewer": reviewer,
        "reviewer_choices": choices,
    }


def _access_required(check, codes, *, unit_id=None, message=None):
    def decorator(view):
        @login_required
        @wraps(view)
        def wrapped(request, *args, **kwargs):
            if not check(request.user, *codes, unit_id=unit_id):
                raise PermissionDenied(message) if message else PermissionDenied
            return view(request, *args, **kwargs)

        return wrapped

    return decorator


def capabilities_required(*capabilities: str, action: str = "read", message=None):
    return _access_required(
        lambda user, *codes, unit_id=None: any(
            has_action_capability(user, code, action, unit_id=unit_id) for code in codes
        ),
        capabilities,
        message=message,
    )


def global_capabilities_required(*capabilities: str, action: str = "read"):
    return _access_required(
        lambda user, *codes, unit_id=None: any(
            has_action_capability(user, code, action, unit_id=unit_id) for code in codes
        ),
        capabilities,
        unit_id="",
    )


def _page(request: HttpRequest, queryset, per_page: int = PAGE_SIZE):
    return Paginator(queryset, per_page).get_page(request.GET.get("page"))


def _action_capabilities(capabilities: tuple[str, ...], action: str) -> tuple[str, ...]:
    return tuple(
        dict.fromkeys(
            candidate
            for capability in capabilities
            for candidate in action_capability_candidates(capability, action)
        )
    )


def _limit_form_units(form, user, *capabilities: str, action: str) -> None:
    action_capabilities = _action_capabilities(capabilities, action)
    if "unit" not in form.fields:
        return
    if not globally_scoped(user, action_capabilities):
        form.fields["unit"].queryset = form.fields["unit"].queryset.filter(
            id__in=permitted_unit_ids(user, action_capabilities)
        )
    from core.unit_scope import suggest_analysis_unit

    suggest_analysis_unit(form, user)


def _check_action_unit(user, unit_id, action: str, *capabilities: str) -> None:
    scope = "" if unit_id is None else str(unit_id)
    if not any(has_action_capability(user, capability, action, unit_id=scope) for capability in capabilities):
        raise PermissionDenied


GOVERNANCE_WRITE_ROLES = (CapabilityCode.GOVERNANCE_MANAGE,)


def _scoped(queryset, request: HttpRequest, unit_field: str = "unit_id"):
    return scope_queryset(queryset, request.user, unit_field)


def _process_creation_context(form, request, *capabilities):
    """Bind a contextual related record to an authorized process."""
    if not request.GET.get("process"):
        return None

    try:
        pk = UUID(request.GET["process"])
    except ValueError as exc:
        raise Http404 from exc
    process = get_object_or_404(form.fields["process"].queryset, pk=pk)
    _check_action_unit(request.user, process.unit_id, "create", *capabilities)
    form.fields["process"].disabled = True
    form.initial["process"] = process.pk
    if "target_kind" in form.fields:
        form.fields["target_kind"].disabled = True
        form.initial["target_kind"] = "process"
    if "unit" in form.fields:
        form.initial["unit"] = process.unit_id
    return process


def _limit_linked_choices(form, request: HttpRequest, *roles: str) -> None:
    for name, model in (
        ("product", Product),
        ("application", Application),
        ("configuration_item", ConfigurationItem),
    ):
        for field in (name, name + "s"):
            if field in form.fields:
                form.fields[field].queryset = scope_queryset(model.objects.all(), request.user)
    if "services" in form.fields:
        form.fields["services"].queryset = scope_queryset(Service.objects.all(), request.user)
    if "service" in form.fields:
        form.fields["service"].queryset = scope_queryset(Service.objects.all(), request.user)
    if "processes" in form.fields:
        form.fields["processes"].queryset = scope_queryset(ITProcess.objects.all(), request.user)
    if "process" in form.fields:
        form.fields["process"].queryset = scope_queryset(ITProcess.objects.all(), request.user)
    from governance.services.portfolio import hide_retired_choices

    hide_retired_choices(form)
    if "contracts" in form.fields:
        form.fields["contracts"].queryset = scope_queryset(Contract.objects.all(), request.user)
    if "contract" in form.fields:
        form.fields["contract"].queryset = scope_queryset(Contract.objects.all(), request.user)
    if "objective" in form.fields:
        form.fields["objective"].queryset = ICTStrategicObjective.objects.filter(
            pk__in=[item.pk for item in objective_catalog(request.user)]
        )
    if "institutional_objective" in form.fields:
        form.fields["institutional_objective"].queryset = scope_queryset(
            InstitutionalObjective.objects.filter(document__kind=GuidingDocumentKind.INSTITUTIONAL_PLAN),
            request.user,
            field="document__unit_id",
        ).order_by("document__code", "code")
    if "decision_body" in form.fields:
        current_body_id = getattr(form.instance, "decision_body_id", None)
        form.fields["decision_body"].queryset = scoped_governance_records(
            GovernanceBody.objects.filter(Q(active=True) | Q(pk=current_body_id)),
            request.user,
            roles=(CapabilityCode.GOVERNANCE_MANAGE,),
        )
