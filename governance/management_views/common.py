from __future__ import annotations

from functools import wraps

from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.db.models import (
    Q,
)
from django.http import HttpRequest

from core.models import (
    CapabilityCode,
    Role,
)
from core.permissions import (
    GOVERNANCE_READ_CAPABILITIES,
    apply_active_unit_scope,
    globally_scoped,
    has_any_capability,
    has_role,
    permitted_unit_ids,
    scope_queryset,
)
from governance.forms import (
    ReviewerAssignmentForm,
    WorkflowReasonForm,
    WorkflowReassignForm,
)
from governance.models import (
    Contract,
    GovernanceBody,
    GuidingDocumentKind,
    ICTStrategicObjective,
    InstitutionalObjective,
    ITProcess,
    Service,
)
from governance.services.objectives import objective_catalog
from governance.services.review_support import reviewer_queryset


def _error_message(exc: ValidationError) -> str:
    if hasattr(exc, "message_dict"):
        return "; ".join(message for messages_list in exc.message_dict.values() for message in messages_list)
    return "; ".join(exc.messages)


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
):
    scope = str(unit_id) if unit_id else ""
    can_decide = bool(
        state == review_state
        and reviewer
        and reviewer.pk == user.pk
        and has_any_capability(user, *roles, unit_id=scope)
    )
    can_reassign = bool(state == review_state and has_role(user, Role.ADMIN, unit_id=scope))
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
        "can_reassign": can_reassign,
        "reviewer": reviewer,
        "reviewer_choices": choices,
    }


def _access_required(check, codes, *, unit_id=None):
    def decorator(view):
        @login_required
        @wraps(view)
        def wrapped(request, *args, **kwargs):
            if not check(request.user, *codes, unit_id=unit_id):
                raise PermissionDenied
            return view(request, *args, **kwargs)

        return wrapped

    return decorator


def roles_required(*roles: str):
    return _access_required(has_role, roles)


def global_roles_required(*roles: str):
    return _access_required(has_role, roles, unit_id="")


def capabilities_required(*capabilities: str):
    return _access_required(has_any_capability, capabilities)


def global_capabilities_required(*capabilities: str):
    return _access_required(has_any_capability, capabilities, unit_id="")


def _page(request: HttpRequest, queryset, per_page: int = 30):
    return Paginator(queryset, per_page).get_page(request.GET.get("page"))


def _limit_form_units(form, user, *roles: str) -> None:
    write_roles = roles if all(role in CapabilityCode.values for role in roles) else (Role.ADMIN, *roles)
    if "unit" not in form.fields or globally_scoped(user, write_roles):
        return
    form.fields["unit"].queryset = form.fields["unit"].queryset.filter(
        id__in=permitted_unit_ids(user, write_roles)
    )


def _check_unit(user, unit_id, *capabilities: str) -> None:
    if not has_any_capability(user, *capabilities, unit_id="" if unit_id is None else str(unit_id)):
        raise PermissionDenied


def _check_role_unit(user, unit_id, *roles: str) -> None:
    if not has_role(user, *roles, unit_id="" if unit_id is None else str(unit_id)):
        raise PermissionDenied


GOVERNANCE_WRITE_ROLES = (CapabilityCode.GOVERNANCE_MANAGE,)


def _scoped(queryset, request: HttpRequest, unit_field: str = "unit_id"):
    return scope_queryset(queryset, request.user, unit_field)


def _scoped_governance_records(queryset, user, *, roles=None):
    selected_roles = roles or GOVERNANCE_READ_CAPABILITIES
    if globally_scoped(user, selected_roles):
        authorized = queryset
    else:
        unit_ids = permitted_unit_ids(user, selected_roles)
        authorized = queryset.filter(Q(unit__isnull=True) | Q(unit_id__in=unit_ids))
    return apply_active_unit_scope(authorized, user)


def _limit_linked_choices(form, request: HttpRequest, *roles: str) -> None:
    role_scope = roles if all(role in CapabilityCode.values for role in roles) else (Role.ADMIN, *roles)
    if "services" in form.fields:
        form.fields["services"].queryset = scope_queryset(
            Service.objects.all(), request.user, roles=role_scope
        )
    if "service" in form.fields:
        form.fields["service"].queryset = scope_queryset(
            Service.objects.all(), request.user, roles=role_scope
        )
    if "processes" in form.fields:
        form.fields["processes"].queryset = scope_queryset(
            ITProcess.objects.all(), request.user, roles=role_scope
        )
    if "process" in form.fields:
        form.fields["process"].queryset = scope_queryset(
            ITProcess.objects.all(), request.user, roles=role_scope
        )
    if "contracts" in form.fields:
        form.fields["contracts"].queryset = scope_queryset(
            Contract.objects.all(), request.user, roles=role_scope
        )
    if "contract" in form.fields:
        form.fields["contract"].queryset = scope_queryset(
            Contract.objects.all(), request.user, roles=role_scope
        )
    if "objective" in form.fields:
        form.fields["objective"].queryset = ICTStrategicObjective.objects.filter(
            pk__in=[item.pk for item in objective_catalog(request.user)]
        )
    if "institutional_objective" in form.fields:
        form.fields["institutional_objective"].queryset = InstitutionalObjective.objects.filter(
            document__kind=GuidingDocumentKind.INSTITUTIONAL_PLAN
        ).order_by("document__code", "code")
    if "decision_body" in form.fields:
        current_body_id = getattr(form.instance, "decision_body_id", None)
        form.fields["decision_body"].queryset = _scoped_governance_records(
            GovernanceBody.objects.filter(Q(active=True) | Q(pk=current_body_id)),
            request.user,
            roles=role_scope,
        )
