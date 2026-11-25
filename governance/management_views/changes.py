from __future__ import annotations

from uuid import UUID

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import (
    Q,
)
from django.forms.models import model_to_dict
from django.http import Http404, HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.dateparse import parse_date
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
from core.models import CapabilityCode
from core.navigation import navigation_read_required
from core.permissions import (
    authorized_queryset,
    has_action_capability,
)
from governance.forms import (
    ChangeAssessmentForm,
)
from governance.management_views.common import (
    _check_action_unit,
    _error_message,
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
    ChangeAssessment,
    ChangeStatus,
)
from governance.service_management_models import ChangeReview
from governance.services.oversight import (
    CHANGE_STEPS,
    assess_change,
    board_member_ids,
    change_board,
    change_next_action,
    close_change,
    decide_change,
    own_withdrawal,
    reassign_change,
    return_change,
)
from governance.services.service_management import visible as service_visible
from governance.services.topology import (
    scoped_topology_nodes,
)
from work.project_configuration import planning_gate
from work.project_services import lock_graph

CHANGE_WRITE_ROLES = (CapabilityCode.CHANGES_MANAGE,)


CHANGE_REVIEW_ROLES = (CapabilityCode.CHANGES_REVIEW,)


def _query_uuid(request: HttpRequest, name: str) -> UUID:
    try:
        return UUID(request.GET[name])
    except ValueError as exc:
        raise Http404 from exc


def _parse_optional_date(raw: str):
    value = raw.strip()
    if not value:
        return None
    parsed = parse_date(value)
    if parsed is None:
        raise ValueError("Invalid date.")
    return parsed


CHANGE_SORT_FIELDS = {"reference": "external_reference", "window": "planned_start", "status": "status"}


@navigation_read_required("changes")
def change_list(request: HttpRequest) -> HttpResponse:
    queryset = _scoped(
        ChangeAssessment.objects.select_related("unit", "owner", "change_type", "decision_by"),
        request,
    )
    query = request.GET.get("q", "").strip()
    focus = request.GET.get("focus", "").strip()
    status = request.GET.get("status", "").strip()
    if focus not in {"", "action-required"}:
        focus = ""
    if status not in {"", *ChangeStatus.values}:
        status = ""
    if query:
        queryset = queryset.filter(
            Q(external_reference__icontains=query)
            | Q(title__icontains=query)
            | Q(description__icontains=query)
            | Q(change_type__label__icontains=query)
            | Q(unit__code__icontains=query)
            | Q(unit__name__icontains=query)
        )

    queryset = filter_field(
        queryset, request.GET, "status", "status", default=status, allowed={"", *ChangeStatus.values}
    )

    def _filter_focus(queryset, focus):
        if focus == "action-required":
            queryset = queryset.filter(status=ChangeStatus.ASSESSED)
        return queryset

    queryset = filter_options(
        queryset, request.GET, "focus", focus, _filter_focus, allowed={"", "action-required"}
    )
    queryset = apply_sort(queryset, request, CHANGE_SORT_FIELDS)
    page = _page(request, queryset)
    focus_label = gettext("changes awaiting decision") if focus else None
    filters = list_filter_context(
        clear_url=reverse("management:change-list"),
        total=page.paginator.count,
        filter_id="change-filters",
        controls=[
            search_filter(
                "q",
                gettext("Search"),
                query,
                placeholder=gettext("Reference, change, type or unit"),
            ),
            choice_filter(
                "focus",
                gettext("Focus"),
                focus,
                [("action-required", gettext("Awaiting decision"))],
                empty_label=gettext("Full history"),
            ),
            choice_filter(
                "status",
                gettext("Status"),
                status,
                ChangeStatus.choices,
                empty_label=gettext("All statuses"),
            ),
        ],
        active_labels=[
            gettext("search: “{value0}”").format(value0=f"{query}") if query else None,
            focus_label,
            dict(ChangeStatus.choices).get(status),
        ],
    )
    return render(
        request,
        "management/change_list.html",
        {
            "page": page,
            "query": query,
            "focus": focus,
            "status": status,
            **filters,
        },
    )


@capabilities_required(*CHANGE_WRITE_ROLES)
def change_edit(request: HttpRequest, pk=None) -> HttpResponse:
    action = "update" if pk else "create"
    if not any(has_action_capability(request.user, role, action) for role in CHANGE_WRITE_ROLES):
        raise PermissionDenied
    change = (
        get_object_or_404(authorized_queryset(ChangeAssessment.objects.all(), request.user), pk=pk)
        if pk
        else None
    )
    if change:
        _check_action_unit(
            request.user,
            change.unit_id,
            "update",
            *CHANGE_WRITE_ROLES,
        )
        if change.status not in {ChangeStatus.DRAFT, ChangeStatus.RETURNED}:
            raise PermissionDenied(gettext("Replan the change before changing the scope or window."))
    source = None
    stage = None
    topology_node = None
    initial = {}
    if not change and request.GET.get("stage"):
        from governance.release_models import ReleaseStage
        from governance.services.releases import can_create_change_from_stage, impacted_nodes, stage_versions

        stage = get_object_or_404(ReleaseStage, pk=_query_uuid(request, "stage"))
        if not can_create_change_from_stage(request.user, stage):
            raise PermissionDenied
        if stage.change_id:
            return redirect("management:release-record", "releases", stage.release_id)
        initial = {
            "title": stage.title,
            "unit": stage.unit_id,
            "owner": request.user.pk,
            "requester": request.user.pk,
            "planned_start": stage.planned_start,
            "planned_end": stage.planned_end,
            "target_nodes": list(impacted_nodes(stage_versions(stage))),
        }
    elif not change and request.GET.get("topology_node"):
        topology_node = get_object_or_404(
            scoped_topology_nodes(request.user, roles=(CapabilityCode.CHANGES_MANAGE,)),
            pk=_query_uuid(request, "topology_node"),
        )
        _check_action_unit(request.user, topology_node.unit_id, "create", *CHANGE_WRITE_ROLES)
        initial = {
            "unit": topology_node.unit_id,
            "owner": request.user.pk,
            "requester": request.user.pk,
            "target_nodes": [topology_node.pk],
        }
    elif not change and request.GET.get("source"):
        from governance.services.service_management import visible
        from integrations.operational_models import OperationalRecord

        source = get_object_or_404(
            visible(request.user, OperationalRecord),
            pk=_query_uuid(request, "source"),
            kind__in=["PROBLEM", "REQUEST"],
        )
        if not has_action_capability(
            request.user, CapabilityCode.SERVICES_MANAGE, "update", unit_id=str(source.unit_id)
        ):
            raise PermissionDenied
        if source.change_id:
            return redirect("management:change-detail", pk=source.change_id)
        initial = {
            "title": source.title,
            "description": source.title + "\n" + source.source_url,
            "glpi_url": source.source_url,
            "unit": source.unit_id,
            "owner": request.user.pk,
            "requester": request.user.pk,
        }
        if source.component_id:
            initial["target_nodes"] = [source.component_id]
        elif source.service_id:
            from governance.models import TopologyNode

            initial["target_nodes"] = list(
                TopologyNode.objects.filter(service_id=source.service_id).values_list("pk", flat=True)
            )
    elif not change and request.GET.get("copy"):
        rejected = get_object_or_404(
            _scoped(ChangeAssessment.objects.all(), request),
            pk=_query_uuid(request, "copy"),
            status=ChangeStatus.REJECTED,
        )
        initial = model_to_dict(
            rejected,
            fields=[name for name in ChangeAssessmentForm.base_fields if name != "external_reference"],
        )
        # Whoever duplicates owns and requests the copy, so they cannot decide it either.
        initial |= {"owner": request.user.pk, "requester": request.user.pk}
    form = ChangeAssessmentForm(request.POST or None, instance=change, initial=initial)
    _limit_form_units(
        form,
        request.user,
        *CHANGE_WRITE_ROLES,
        action="update" if change else "create",
    )
    if stage or source:
        form.fields["unit"].disabled = True
    from governance.service_management_models import ChangePolicy
    from governance.services.service_management import visible

    form.fields["policy"].queryset = visible(request.user, ChangePolicy)
    hidden_policy = bool(
        change
        and change.policy_id
        and not form.fields["policy"].queryset.filter(pk=change.policy_id).exists()
    )
    if hidden_policy:
        del form.fields["policy"]
    else:
        approved = form.fields["policy"].queryset.filter(
            approved_by__isnull=False, revoked_at__isnull=True, valid_until__gt=timezone.now()
        )
        if change:
            approved = approved.filter(unit_id=change.unit_id)
        form.fields["policy"].help_text = format_html(
            "{} {}",
            format_html(
                gettext("Required for a standard change. Policies are kept in {link}."),
                link=format_html(
                    '<a href="{}">{}</a>',
                    reverse("management:service-management-list", args=["policies"]),
                    gettext("Service management › Change policies"),
                ),
            ),
            ""
            if approved.exists()
            else gettext("No approved policy is available yet; a policy needs independent approval."),
        )
    form.fields["target_nodes"].queryset = scoped_topology_nodes(
        request.user, roles=(CapabilityCode.CHANGES_MANAGE,)
    )
    if request.method == "POST" and form.is_valid():
        try:
            with transaction.atomic():
                # The change and the stage are task sources whose saves take the graph lock: before rows.
                lock_graph()
                if change:
                    locked_change = ChangeAssessment.objects.select_for_update().get(pk=change.pk)
                    _check_action_unit(
                        request.user,
                        locked_change.unit_id,
                        "update",
                        *CHANGE_WRITE_ROLES,
                    )
                    if locked_change.status not in {ChangeStatus.DRAFT, ChangeStatus.RETURNED}:
                        raise PermissionDenied(
                            gettext("Replan the change before changing the scope or window.")
                        )
                    if hidden_policy:
                        form.instance.policy_id = locked_change.policy_id
                _check_action_unit(
                    request.user,
                    form.cleaned_data["unit"].pk,
                    "update" if change else "create",
                    *CHANGE_WRITE_ROLES,
                )
                if source:
                    source = type(source).objects.select_for_update().get(pk=source.pk)
                    if source.change_id:
                        return redirect("management:change-detail", pk=source.change_id)
                elif stage:
                    stage = type(stage).objects.select_for_update().get(pk=stage.pk)
                    if stage.change_id:
                        return redirect("management:release-record", "releases", stage.release_id)
                item = form.save()
                if source:
                    from integrations.operations import refer_to_change

                    refer_to_change(actor=request.user, record=source, change=item)
                elif stage:
                    stage.change = item
                    stage.save()
            messages.success(request, gettext("Change saved. Submit it for decision when it is ready."))
            if stage:
                return redirect("management:release-record", "releases", stage.release_id)
            destination = reverse("management:change-detail", args=[item.pk])
            if topology_node and item.target_nodes.filter(pk=topology_node.pk).exists():
                destination += f"?topology_node={topology_node.pk}"
            return redirect(destination)
        except ValidationError as exc:
            form.add_error(None, exc)
    return render(
        request,
        "management/form.html",
        {
            "form": form,
            "return_notice": change
            and change.status == ChangeStatus.RETURNED
            and {"reason": change.return_reason, "actor": change.returned_by, "at": change.returned_at},
            "title": gettext_lazy("Change assessment"),
            "cancel_url": (
                reverse("management:change-detail", args=[change.pk])
                if change
                else reverse("management:topology") + f"?root={topology_node.pk}"
                if topology_node
                else reverse("management:change-list")
            ),
        },
    )


def _change_gate(change, actor):
    """The plan coverage completing the change needs, shown from the draft on (XCUT-02)."""
    if change.status not in {
        ChangeStatus.DRAFT,
        ChangeStatus.ASSESSED,
        ChangeStatus.RETURNED,
        ChangeStatus.APPROVED,
    }:
        return None
    # Closing as completed runs the planning gate on the change's activity.
    if (gate := planning_gate(change, actor)) or change.status == ChangeStatus.APPROVED:
        return gate
    from core.issues import Issue
    from governance.services.execution_authority import source_policy, source_tasks
    from governance.services.pdca import planning_enforced
    from work.models import PlanningActionTaskLink
    from work.project_configuration import (
        PLANNING_GATE_LINK_WORDING,
        PLANNING_GATE_TITLES,
        plan_action_links,
        planning_contacts,
    )

    tasks = list(source_tasks(change))
    # The gate passed on the owner's task; no task yet, or the decider's review, which it skips,
    # still show what completing will need, until the task holds a plan link.
    if (
        not planning_enforced()
        or any(source_policy(task) == "EXECUTION" for task in tasks)
        or PlanningActionTaskLink.objects.filter(task__in=tasks).exists()
    ):
        return None
    label = change._meta.label_lower
    contacts = planning_contacts(actor, {change.unit_id})
    return {
        "title": PLANNING_GATE_TITLES[label],
        "issues": [Issue(PLANNING_GATE_LINK_WORDING[label])],
        "contacts": contacts,
        # No execution task to preselect yet: the actions it will be linked to.
        "link_actions": plan_action_links(actor, {change.unit_id}) if contacts is None else None,
    }


@login_required
def change_detail(request: HttpRequest, pk) -> HttpResponse:
    change = get_object_or_404(
        _scoped(
            ChangeAssessment.objects.select_related(
                "unit",
                "owner",
                "requester",
                "change_type",
                "assessed_by",
                "decision_reviewer",
                "returned_by",
                "decision_by",
                "committee_decision__decision_body",
            ).prefetch_related("target_nodes"),
            request,
        ),
        pk=pk,
    )
    from governance.services.service_management import authorization_blockers, change_context, scope_changes

    # A scope edit after approval (a release stage's items, executor...) asks for a new decision (XCUT-01).
    authorization_issues = (
        authorization_blockers(change, request.user) if change.status == ChangeStatus.APPROVED else []
    )
    # Under decision again after an approval, the decider reads what changed since (R3-XCUT-02).
    snapshot = change.authorization_snapshot
    reauthorization = (
        (
            scope_changes(snapshot["context"], change_context(change), request.user)
            if snapshot.get("context")
            else []
        )
        if change.status == ChangeStatus.ASSESSED and snapshot
        else None
    )
    may_update = any(
        has_action_capability(request.user, role, "update", unit_id=str(change.unit_id))
        for role in CHANGE_WRITE_ROLES
    )
    may_execute = any(
        has_action_capability(request.user, role, "execute", unit_id=str(change.unit_id))
        for role in CHANGE_WRITE_ROLES
    )
    editable = change.status in {ChangeStatus.DRAFT, ChangeStatus.RETURNED}
    workflow = _workflow_actions(
        request.user,
        state=change.status,
        reviewer=change.decision_reviewer,
        review_state=ChangeStatus.ASSESSED,
        roles=CHANGE_REVIEW_ROLES,
        unit_id=change.unit_id,
        can_edit=editable and may_update,
        can_submit=(editable or bool(authorization_issues)) and may_execute,
        exclude_user_ids={change.requester_id, change.owner_id, request.user.pk},
    )
    board = change_board(change.unit_id) if change.operational_class == "NORMAL" else None
    if board:
        # The change advisory board's members record its deliberation.
        workflow["reviewer_choices"] = workflow["reviewer_choices"].filter(pk__in=board_member_ids(board))
    # The first submission preselects the one eligible decider, as a resubmission keeps its own (R5-XCUT-04).
    deciders = list(workflow["reviewer_choices"][:2]) if workflow["can_submit"] else []
    workflow["preselected_reviewer_id"] = change.decision_reviewer_id or (
        deciders[0].pk if len(deciders) == 1 else None
    )
    can_execute = change.status == ChangeStatus.APPROVED and may_execute
    gate = _change_gate(change, request.user)
    from governance.services.releases import RELEASE_CAP

    plan_stages_url = (
        reverse("management:release-create", args=["stages"]) + f"?change={change.pk}"
        if has_action_capability(request.user, RELEASE_CAP, "create", unit_id=str(change.unit_id))
        else None
    )
    topology_return = None
    if request.GET.get("topology_node"):
        # A stale or unreadable node only drops the way back; the change itself stays readable.
        node = (
            scoped_topology_nodes(
                request.user,
                roles=(CapabilityCode.TOPOLOGY_MANAGE, CapabilityCode.CHANGES_MANAGE),
            )
            .filter(pk__in=change.target_nodes.values("pk"), pk=_query_uuid(request, "topology_node"))
            .first()
        )
        if node:
            topology_return = reverse("management:topology") + f"?root={node.pk}"
    return render(
        request,
        "management/change_detail.html",
        {
            "change": change,
            "board": board,
            "today": timezone.localdate(),
            "topology_return": topology_return,
            "workflow": workflow,
            "can_execute": can_execute,
            "can_withdraw": change.status in {ChangeStatus.DRAFT, ChangeStatus.RETURNED}
            and (
                may_execute
                or (request.user.pk in {change.owner_id, change.requester_id} and workflow["can_edit"])
            ),
            "can_duplicate": change.status == ChangeStatus.REJECTED
            and has_action_capability(request.user, CapabilityCode.CHANGES_MANAGE, "create"),
            "window_pending": timezone.now() < change.planned_start,
            # consolidate_change closes it once they are accepted: "Completed" waits for them (R3-XCUT-07).
            "stages_pending": can_execute
            and change.release_stages.filter(required=True).exclude(state="ACCEPTED").exists(),
            "planning_gate": gate,
            "authorization_issues": authorization_issues,
            "reauthorization": reauthorization,
            "next_action": change_next_action(
                change,
                workflow,
                can_execute=can_execute,
                gate=gate,
                stale=authorization_issues,
                reauthorization=reauthorization,
                plan_stages_url=plan_stages_url,
            ),
            "workflow_steps": CHANGE_STEPS,
            # Every stage is planned before the one decision, not only the first (R4-XCUT-01).
            "add_stage_url": plan_stages_url if editable else None,
            "post_review": service_visible(request.user, ChangeReview).filter(change=change).first(),
        },
    )


@capabilities_required(*CHANGE_WRITE_ROLES, action="execute")
@require_POST
def change_assess(request: HttpRequest, pk) -> HttpResponse:
    change = get_object_or_404(authorized_queryset(ChangeAssessment.objects.all(), request.user), pk=pk)
    _check_action_unit(
        request.user,
        change.unit_id,
        "execute",
        *CHANGE_WRITE_ROLES,
    )
    try:
        if change.operational_class == "STANDARD":
            from governance.services.service_management import authorize_standard

            authorize_standard(actor=request.user, change=change)
            messages.success(request, gettext("Policy evaluation recorded."))
            return redirect("management:change-detail", pk=change.pk)
        reviewer = _posted_reviewer(
            request,
            roles=CHANGE_REVIEW_ROLES,
            unit_id=change.unit_id,
            exclude_user_ids={request.user.pk, change.requester_id, change.owner_id},
        )
        assess_change(change, request.user, reviewer)
        messages.success(request, gettext("Impact and risk calculated; the change was sent for decision."))
    except ValidationError as exc:
        messages.error(request, "; ".join(exc.messages))
    return redirect("management:change-detail", pk=pk)


@capabilities_required(CapabilityCode.CHANGES_REVIEW, action="review")
@require_POST
def change_return(request: HttpRequest, pk) -> HttpResponse:
    change = get_object_or_404(authorized_queryset(ChangeAssessment.objects.all(), request.user), pk=pk)
    _check_action_unit(
        request.user,
        change.unit_id,
        "review",
        *CHANGE_REVIEW_ROLES,
    )
    try:
        return_change(change, request.user, reason=_posted_reason(request))
        messages.success(request, gettext("Change returned to correct its assessment."))
    except ValidationError as exc:
        messages.error(request, _error_message(exc))
    return redirect("management:change-detail", pk=pk)


@capabilities_required(CapabilityCode.CHANGES_REVIEW, action="approve")
@require_POST
def change_decide(request: HttpRequest, pk, decision: str) -> HttpResponse:
    if decision not in {"approve", "reject"}:
        raise Http404
    change = get_object_or_404(authorized_queryset(ChangeAssessment.objects.all(), request.user), pk=pk)
    _check_action_unit(
        request.user,
        change.unit_id,
        "approve",
        *CHANGE_REVIEW_ROLES,
    )
    try:
        decide_change(
            change,
            request.user,
            approve=decision == "approve",
            notes=request.POST.get("notes", ""),
            meeting_date=_parse_optional_date(request.POST.get("meeting_date", "")),
            minutes_url=request.POST.get("minutes_url", ""),
        )
        messages.success(request, gettext("Decision recorded."))
    except ValueError:
        messages.error(request, gettext("Enter a valid meeting date."))
    except ValidationError as exc:
        messages.error(request, "; ".join(exc.messages))
    return redirect("management:change-detail", pk=pk)


@login_required
@require_POST
def change_reassign(request: HttpRequest, pk) -> HttpResponse:
    change = get_object_or_404(authorized_queryset(ChangeAssessment.objects.all(), request.user), pk=pk)
    _check_action_unit(
        request.user,
        change.unit_id,
        "reassign",
        CapabilityCode.CHANGES_REVIEW,
    )
    try:
        reviewer, reason = _posted_reassignment(
            request,
            roles=CHANGE_REVIEW_ROLES,
            unit_id=change.unit_id,
            exclude_user_ids={change.requester_id, change.assessed_by_id, change.owner_id},
        )
        reassign_change(change, request.user, reviewer, reason=reason)
        messages.success(request, gettext("Decision reassigned."))
    except ValidationError as exc:
        messages.error(request, _error_message(exc))
    return redirect("management:change-detail", pk=pk)


@login_required  # The unit check below picks update (own withdrawal) or execute.
@require_POST
def change_close(request: HttpRequest, pk, outcome: str) -> HttpResponse:
    states = {
        "implemented": ChangeStatus.IMPLEMENTED,
        "failed": ChangeStatus.FAILED,
        "cancelled": ChangeStatus.CANCELLED,
        "replan": ChangeStatus.RETURNED,
    }
    if outcome not in states:
        raise Http404
    # Withdrawing a draft or returned change is a cancellation; close_change checks the state.
    change = get_object_or_404(authorized_queryset(ChangeAssessment.objects.all(), request.user), pk=pk)
    _check_action_unit(
        request.user,
        change.unit_id,
        "update" if own_withdrawal(change, request.user, states[outcome]) else "execute",
        *CHANGE_WRITE_ROLES,
    )
    try:
        close_change(change, request.user, outcome=states[outcome], notes=request.POST.get("notes", ""))
        messages.success(request, gettext("Result of the change recorded."))
    except ValidationError as exc:
        messages.error(request, "; ".join(exc.messages))
    return redirect("management:change-detail", pk=pk)
