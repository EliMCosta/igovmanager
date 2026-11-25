from urllib.parse import urlencode

from django import forms
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import BadRequest, PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Q
from django.http import FileResponse, Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.dateparse import parse_date
from django.utils.translation import gettext, gettext_lazy

from compliance.models import BaselineRevision, ComplianceProgram, SCFCatalogRelease, SCFControl, SCFDomain
from compliance.permissions import scoped_programs
from core.forms import person_label
from core.list_filters import PAGE_SIZE, filter_values
from core.models import CapabilityCode
from core.permissions import CapabilityGrants, authorized_queryset
from governance import models as m
from governance.forms import FieldlessErrorsMixin, PlanningDecisionForm, StyledModelForm
from governance.services import pdca
from governance.services.planning import ensure_cycle_monitor
from governance.services.planning_access import can_view_cycle, ensure_cycle_manager, scoped_planning_cycles


def revision_for_user(user, pk, *, edit=False):
    revision = get_object_or_404(
        m.ICTPlanRevision.objects.select_related("plan__cycle__final_body"),
        pk=pk,
        plan__cycle__in=scoped_planning_cycles(user),
    )
    if edit:
        ensure_cycle_manager(user, revision.plan.cycle)
        if revision.state not in {"DRAFT", "RETURNED"}:
            raise PermissionDenied(gettext("The review is not under preparation."))
    return revision


def visible_actions(revision, user):
    queryset = m.PlanningAction.objects.filter(plan_revision=revision).select_related("annex", "owner")
    if not can_view_cycle(user, revision.plan.cycle, restricted=True):
        queryset = (
            queryset.exclude(visibility="RESTRICTED")
            .exclude(annex__visibility="RESTRICTED")
            .exclude(management_commitments__visibility="RESTRICTED")
        )
    return queryset


def limit_commitment_form(form, revision, user):
    if "annex" in form.fields:
        form.fields["annex"].queryset = pdca.visible_content(
            m.PlanningAnnex.objects.filter(plan_revision=revision),
            restricted=can_view_cycle(user, revision.plan.cycle, restricted=True),
        )
    if "baseline" in form.fields:
        # A discarded baseline (replaced before activation) or an archived program is never committed.
        form.fields["baseline"].queryset = (
            BaselineRevision.objects.filter(program__in=scoped_programs(user).exclude(status="ARCHIVED"))
            .exclude(state="SUPERSEDED", activated_at__isnull=True)
            .select_related("program", "release")
        )
    if "continuity_plan" in form.fields:
        form.fields["continuity_plan"].queryset = authorized_queryset(m.ContinuityPlan.objects.all(), user)


class BaselinePlanningForm(FieldlessErrorsMixin, forms.Form):
    program = forms.ModelChoiceField(label=gettext_lazy("Program"), queryset=ComplianceProgram.objects.none())
    release = forms.ModelChoiceField(
        label=gettext_lazy("SCF version"), queryset=SCFCatalogRelease.objects.all()
    )
    parent_revision = forms.ModelChoiceField(
        label=gettext_lazy("Organizational baseline to inherit"),
        queryset=BaselineRevision.objects.filter(state="ACTIVE", program__unit__isnull=True),
        required=False,
    )
    action = forms.ModelChoiceField(
        label=gettext_lazy("Planned action"), queryset=m.PlanningAction.objects.none()
    )
    scope = forms.CharField(label=gettext_lazy("Scope"), widget=forms.Textarea)
    expected_result = forms.CharField(label=gettext_lazy("Expected result"), widget=forms.Textarea)
    verification_method = forms.CharField(label=gettext_lazy("How to evaluate"), widget=forms.Textarea)
    resources = forms.CharField(
        label=gettext_lazy("Resources or justification for waiver"), widget=forms.Textarea
    )


class CopyControlsForm(FieldlessErrorsMixin, forms.Form):
    controls = forms.ModelMultipleChoiceField(
        label=gettext_lazy("SCF controls"),
        queryset=SCFControl.objects.none(),
        widget=forms.CheckboxSelectMultiple,
    )
    rationale = forms.CharField(label=gettext_lazy("Grounds for adoption"), widget=forms.Textarea)


class AuthorizationForm(FieldlessErrorsMixin, forms.Form):
    action = forms.ModelChoiceField(
        label=gettext_lazy("Commitment / action"), queryset=m.PlanningAction.objects.none()
    )
    justification = forms.CharField(label=gettext_lazy("Justification of urgency"), widget=forms.Textarea)
    scope = forms.CharField(label=gettext_lazy("Authorized scope"), widget=forms.Textarea)
    regularize_by = forms.DateField(
        label=gettext_lazy("Regularize by"), widget=forms.DateInput(attrs={"type": "date"})
    )


class AuthorizationDecisionForm(PlanningDecisionForm):
    outcome = forms.TypedChoiceField(
        label=gettext_lazy("Decision"),
        choices=[("yes", gettext_lazy("Authorize")), ("no", gettext_lazy("Refuse"))],
        coerce=lambda value: value == "yes",
        widget=forms.Select(attrs={"class": "ui-select"}),
    )


class ReviewForm(StyledModelForm):
    class Meta:
        model = m.PlanningManagementReview
        fields = ["action", "analysis", "has_deviation", "disposition", "rationale"]


class ImprovementForm(StyledModelForm):
    field_descriptions = {
        "task": gettext_lazy(
            "A task of the action assigned to the owner. Leave it empty to create one for the owner, due on "
            "the deadline."
        )
    }

    class Meta:
        model = m.PlanningImprovement
        fields = ["description", "owner", "due_date", "task"]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        from work.permissions import eligible_users

        if not self.instance.review_id:
            return
        # The owner works the improvement's task in the action's unit.
        self.fields["owner"].queryset = eligible_users(
            {self.instance.review.action.execution_unit_id} - {None},
            capability=CapabilityCode.TASKS_MANAGE,
            action="execute",
            include=[self.instance.owner_id],
        )


class VerificationForm(FieldlessErrorsMixin, forms.Form):
    verification = forms.CharField(label=gettext_lazy("Checking the result"), widget=forms.Textarea)


def form_response(request, form, title, revision, period_id=None):
    cancel_url = reverse("management:planning-pdca", args=[revision.pk])
    return render(
        request,
        "management/form.html",
        {
            "form": form,
            "title": title,
            "cancel_url": f"{cancel_url}?period={period_id}" if period_id else cancel_url,
            "revision": revision,
            "navigation_cycle": revision.plan.cycle,
            "navigation_plan": revision.plan,
        },
    )


@login_required
def workspace(request, pk):
    from governance.services.planning_workspace import cycle_url, monitoring_context

    revision = revision_for_user(request.user, pk)
    actions = list(visible_actions(revision, request.user))
    # One lineage map per strategic revision, not one per action (R12 review).
    lineage = m.revision_lineage_map(revision) if revision.plan.kind == m.ICTPlanKind.STRATEGIC else None
    for action_item in actions:
        action_item.planning_coverage = pdca.action_coverage(action_item, lineage)
    restricted = can_view_cycle(request.user, revision.plan.cycle, restricted=True)
    commitments = pdca.visible_content(
        m.PlanningManagementCommitment.objects.filter(
            plan_revision=revision, action__in=actions
        ).select_related("action__owner", "baseline__program", "continuity_plan"),
        restricted=restricted,
    )
    # Oldest first, as in the monitoring tab.
    periods = revision.monitoring_periods.order_by("period_end")
    if request.GET.get("period"):
        try:
            period = get_object_or_404(periods, pk=request.GET["period"])
        except ValidationError as exc:
            raise BadRequest(gettext("Invalid period.")) from exc
    else:
        period = (
            periods.filter(
                period_start__lte=timezone.localdate(), period_end__gte=timezone.localdate()
            ).first()
            or periods.filter(state__in=["OPEN", "RETURNED"]).order_by("period_start").first()
            or periods.order_by("-period_end").first()
        )
    reviews = (
        period.management_reviews.filter(action__in=actions).prefetch_related(
            "improvements__owner", "improvements__task"
        )
        if period
        else []
    )
    can_manage = False
    can_monitor = False
    try:
        ensure_cycle_manager(request.user, revision.plan.cycle)
        can_manage = True
    except PermissionDenied:
        pass
    try:
        ensure_cycle_monitor(request.user, revision.plan.cycle)
        can_monitor = True
    except PermissionDenied:
        pass
    from governance.services.planning_workspace import recorders

    cycle = revision.plan.cycle
    authorizations = m.PlanningExecutionAuthorization.objects.filter(action__in=actions).select_related(
        "action", "requested_by", "recorded_by"
    )
    today = timezone.localdate()
    decidable_auth_ids = set()
    first_decidable_auth = None
    eligible_by_requester = {}
    if revision.state in {"DRAFT", "RETURNED"}:
        for auth in authorizations:
            if auth.decision != "PENDING" or auth.regularize_by < today:
                continue
            if auth.requested_by_id == request.user.pk:
                continue
            req_id = auth.requested_by_id
            if req_id not in eligible_by_requester:
                eligible_by_requester[req_id] = {
                    u.pk for u in recorders(auth.requested_by, cycle, cycle.final_body)
                }
            if request.user.pk in eligible_by_requester[req_id]:
                decidable_auth_ids.add(auth.pk)
                if first_decidable_auth is None:
                    first_decidable_auth = auth
    editable = can_manage and revision.state in {"DRAFT", "RETURNED"}
    previous_improvements = [
        {**item, "improvement__due_date": parse_date(item["improvement__due_date"] or "")}
        for item in pdca.management_payload(revision, restricted=restricted)["previous_improvements"]
        # Decided ones, here or in an earlier revision, are not left to re-evaluate (R8-PLAN-04).
        if item["disposition"] == "PENDING"
    ]
    has_open_review_cta = bool(period and can_monitor and period.state in {"OPEN", "RETURNED"})
    pdca_steps = (
        gettext_lazy("Plan commitments"),
        gettext_lazy("Urgent authorizations"),
        gettext_lazy("Check results"),
        gettext_lazy("Act and improve"),
    )
    pending_auth = (
        next(
            (auth for auth in authorizations if auth.decision == "PENDING" and auth.regularize_by >= today),
            None,
        )
        if revision.state in {"DRAFT", "RETURNED"}
        else None
    )
    if first_decidable_auth is not None:
        next_action = {
            "action": gettext("Deliberate urgent start of %(code)s")
            % {"code": first_decidable_auth.action.code},
            "action_label": gettext("Deliberate urgent start"),
            "action_url": reverse(
                "management:planning-authorization-decide", args=[revision.pk, first_decidable_auth.pk]
            ),
            "responsible": person_label(request.user),
            "step": 2,
        }
    elif pending_auth is not None:
        next_action = {
            "action": gettext("Awaiting deliberation on urgent start of %(code)s")
            % {"code": pending_auth.action.code},
            "responsible": gettext("Approving authority other than %(name)s")
            % {"name": person_label(pending_auth.requested_by)},
            "can_act": False,
            "step": 2,
        }
    elif period and period.state in {"OPEN", "RETURNED"}:
        if can_monitor:
            next_action = {
                "action": gettext("Analyze monitoring results and record management review"),
                "responsible": person_label(request.user),
                "step": 3,
            }
        else:
            next_action = {
                "action": gettext("Monitoring and management review in progress for this period."),
                "responsible": gettext("Monitoring team"),
                "can_act": False,
                "step": 3,
            }
    elif previous_improvements and editable:
        next_action = {
            "action": gettext("Re-evaluate pending improvement proposals from previous revisions."),
            "responsible": person_label(cycle.owner),
            "step": 4,
        }
    elif editable:
        next_action = {
            "action": gettext(
                "Define compliance baselines, continuity commitments, or urgent start requests."
            ),
            "responsible": person_label(cycle.owner),
            "step": 1,
        }
    else:
        next_action = {
            "action": gettext("Follow execution, monitoring periods, and improvement actions."),
            "step": 4 if period and period.state == "APPROVED" else 1,
        }
    return render(
        request,
        "management/planning_pdca.html",
        {
            "revision": revision,
            "actions": actions,
            "commitments": commitments,
            "periods": periods,
            "period": period,
            "back_url": cycle_url(cycle, "execution", revision=revision),
            "monitoring_query": urlencode(monitoring_context(period, mine=request.GET.get("mine") == "1"))
            if period
            else "",
            "reviews": reviews,
            "evidence": _labelled_evidence(
                period.snapshot.get("restricted" if restricted else "internal", {}).get(
                    "management_evidence", []
                )
                if period and period.state in {"REVIEW", "APPROVED"}
                else pdca.monitoring_evidence(period, restricted=restricted)
                if period
                else []
            ),
            "authorizations": authorizations,
            "decidable_auth_ids": decidable_auth_ids,
            "has_open_review_cta": has_open_review_cta,
            "next_action": next_action,
            "workflow_steps": pdca_steps,
            # The payload is JSON-ready: its due dates are ISO strings the date filter cannot format.
            "previous_improvements": previous_improvements,
            "can_manage": can_manage,
            "can_monitor": can_monitor,
            "editable": editable,
            "navigation_cycle": cycle,
            "navigation_plan": revision.plan,
        },
    )


def _labelled_evidence(evidence):
    """Copies of the evidence rows with readable labels instead of stored codes."""
    from compliance.models import (
        LEGACY_ASSESSMENT_STATES,
        LEGACY_CONFORMITY_RESULTS,
        AssessmentState,
        ConformityResult,
    )
    from governance.models.oversight import ExerciseOutcome

    states, results, outcomes = (
        dict(choices.choices) for choices in (AssessmentState, ConformityResult, ExerciseOutcome)
    )
    # A period frozen before the compliance codes were renamed keeps the old ones in its snapshot.
    states |= {old: states[new] for old, new in LEGACY_ASSESSMENT_STATES.items()}
    results |= {old: results[new] for old, new in LEGACY_CONFORMITY_RESULTS.items()}
    return [
        {
            **row,
            "assessments": [
                {
                    **item,
                    "state_label": states.get(item.get("state"), item.get("state")),
                    "result_label": results.get(item.get("result"), item.get("result")),
                }
                for item in row.get("assessments", [])
            ],
            "exercises": [
                {**item, "outcome_label": outcomes.get(item.get("outcome"), item.get("outcome"))}
                for item in row.get("exercises", [])
            ],
        }
        for row in evidence
    ]


@login_required
def baseline_create(request, pk):
    from compliance.services.programs import create_next_baseline

    revision = revision_for_user(request.user, pk, edit=True)
    form = BaselinePlanningForm(request.POST or None)
    # The revision is created in the program's unit, so offer only programs the user may create in.
    form.fields["program"].queryset = (
        scoped_programs(request.user)
        .exclude(status="ARCHIVED")
        .filter(CapabilityGrants(request.user).scope_q(CapabilityCode.COMPLIANCE_PROGRAMS_MANAGE, "create"))
    )
    form.fields["action"].queryset = visible_actions(revision, request.user)
    form.fields["parent_revision"].queryset = BaselineRevision.objects.filter(
        program__in=scoped_programs(request.user), state="ACTIVE", program__unit__isnull=True
    )
    if request.method == "POST" and form.is_valid():
        from work.project_services import lock_graph

        values = form.cleaned_data.copy()
        try:
            with transaction.atomic():
                lock_graph()
                locked_revision = m.ICTPlanRevision.objects.select_for_update().get(pk=revision.pk)
                if locked_revision.state not in {"DRAFT", "RETURNED"}:
                    raise ValidationError(gettext("The review is not under preparation."))
                baseline, warnings = create_next_baseline(
                    values.pop("program"),
                    values.pop("release"),
                    request.user,
                    parent_revision=values.pop("parent_revision"),
                )
                m.PlanningManagementCommitment.objects.create(
                    plan_revision=locked_revision, baseline=baseline, **values
                )
        except ValidationError as exc:
            form.add_error(None, exc)
        else:
            messages.success(request, gettext("Baseline created. Select the controls to copy."))
            for warning in warnings:
                messages.warning(request, warning)
            return redirect("management:planning-copy-controls", pk=revision.pk, baseline_pk=baseline.pk)
    return form_response(request, form, gettext("Create baseline of the planned cycle"), revision)


@login_required
def copy_controls(request, pk, baseline_pk):
    revision = revision_for_user(request.user, pk, edit=True)
    baseline = get_object_or_404(
        BaselineRevision.objects.filter(
            program__in=scoped_programs(request.user),
            planning_commitments__plan_revision=revision,
        ).distinct(),
        pk=baseline_pk,
    )
    controls = SCFControl.objects.filter(release=baseline.release).select_related("domain").order_by("code")
    if request.GET.get("q"):
        query = request.GET["q"]
        controls = controls.filter(
            Q(code__icontains=query) | Q(title__icontains=query) | Q(description__icontains=query)
        )
    if request.GET.get("domain"):
        try:
            get_object_or_404(SCFDomain, pk=request.GET["domain"], release=baseline.release)
        except ValidationError as exc:
            raise BadRequest(gettext("Invalid domain.")) from exc
        controls = controls.filter(
            domain_id__in=filter_values(
                request.GET,
                "domain",
                allowed=(
                    str(pk)
                    for pk in SCFDomain.objects.filter(release=baseline.release).values_list("pk", flat=True)
                ),
            )
        )
    page = Paginator(controls, PAGE_SIZE).get_page(request.GET.get("page"))
    form = CopyControlsForm(request.POST or None)
    form.fields["controls"].queryset = SCFControl.objects.filter(release=baseline.release)
    if request.method == "POST" and form.is_valid():
        try:
            result = pdca.copy_catalog_controls(
                actor=request.user,
                revision=revision,
                baseline=baseline,
                control_ids=[item.pk for item in form.cleaned_data["controls"]],
                rationale=form.cleaned_data["rationale"],
            )
        except ValidationError as exc:
            form.add_error(None, exc)
        else:
            messages.success(
                request,
                gettext("{value0} added controls; existing settings preserved.").format(
                    value0=f"{result['created']}"
                ),
            )
            return redirect(request.get_full_path())
    return render(
        request,
        "management/planning_copy_controls.html",
        {
            "revision": revision,
            "baseline": baseline,
            "page": page,
            "form": form,
            "domains": SCFDomain.objects.filter(release=baseline.release),
            "navigation_cycle": revision.plan.cycle,
            "navigation_plan": revision.plan,
        },
    )


@login_required
def authorization_request(request, pk):
    revision = revision_for_user(request.user, pk, edit=True)
    eligible_ids = [
        item.pk
        for item in visible_actions(revision, request.user)
        .select_related("plan_revision__plan", "solution__selected_option")
        .prefetch_related("contributing_goals")
        if pdca.action_executable_prerequisites_met(item)
    ]
    requested_action = request.GET.get("action")
    initial = None
    if request.method != "POST":
        if requested_action and requested_action in {str(item) for item in eligible_ids}:
            initial = {"action": requested_action}
        elif len(eligible_ids) == 1:
            initial = {"action": eligible_ids[0]}
    form = AuthorizationForm(request.POST or None, initial=initial)
    form.fields["action"].queryset = visible_actions(revision, request.user).filter(pk__in=eligible_ids)
    if request.method == "POST" and form.is_valid():
        try:
            pdca.request_authorization(actor=request.user, **form.cleaned_data)
        except ValidationError as exc:
            form.add_error(None, exc)
        else:
            messages.success(request, gettext("Urgent start requested."))
            return redirect("management:planning-pdca", pk=pk)
    return form_response(request, form, gettext("Request urgent start"), revision)


@login_required
def authorization_decide(request, pk, authorization_pk):
    revision = revision_for_user(request.user, pk)
    authorization = get_object_or_404(
        m.PlanningExecutionAuthorization,
        pk=authorization_pk,
        action__in=visible_actions(revision, request.user),
    )
    form = AuthorizationDecisionForm(
        request.POST or None,
        request.FILES or None,
        external=revision.plan.cycle.external_decisions,
    )
    if request.method == "POST" and form.is_valid():
        data = form.cleaned_data.copy()
        try:
            pdca.decide_authorization(
                actor=request.user, authorization=authorization, approve=data.pop("outcome"), **data
            )
        except ValidationError as exc:
            form.add_error(None, exc)
        else:
            messages.success(request, gettext("Decision recorded."))
            return redirect("management:planning-pdca", pk=pk)
    return form_response(request, form, gettext("Deliberate urgent start"), revision)


@login_required
def authorization_evidence(request, pk, authorization_pk):
    revision = revision_for_user(request.user, pk)
    authorization = get_object_or_404(
        m.PlanningExecutionAuthorization,
        pk=authorization_pk,
        action__in=visible_actions(revision, request.user),
    )
    if not authorization.evidence:
        raise Http404(gettext("The authorization has external evidence."))
    response = FileResponse(
        authorization.evidence.open("rb"),
        as_attachment=True,
        filename=authorization.evidence_name or "evidencia.pdf",
        content_type="application/pdf",
    )
    response["X-Content-Type-Options"] = "nosniff"
    response["Cache-Control"] = "private, no-store"
    return response


@login_required
def review_edit(request, pk, period_pk, review_pk=None):
    revision = revision_for_user(request.user, pk)
    ensure_cycle_monitor(request.user, revision.plan.cycle)
    period = get_object_or_404(m.PlanningMonitoringPeriod, pk=period_pk, plan_revision=revision)
    if period.state not in {"OPEN", "RETURNED"}:
        # The model refuses the save; say it before the form is filled in.
        messages.info(request, gettext("The analysis of this period is unchangeable."))
        return redirect(reverse("management:planning-pdca", args=[pk]) + f"?period={period.pk}")
    instance = (
        get_object_or_404(
            m.PlanningManagementReview,
            pk=review_pk,
            period=period,
            action__in=visible_actions(revision, request.user),
        )
        if review_pk
        else m.PlanningManagementReview(period=period, updated_by=request.user)
    )
    # The monitoring page links each missing analysis with its action preselected.
    form = ReviewForm(
        request.POST or None,
        instance=instance,
        initial={"action": request.GET.get("action")} if not review_pk else None,
    )
    form.fields["action"].queryset = visible_actions(revision, request.user)
    if review_pk:
        form.fields["action"].disabled = True
    if request.method == "POST" and form.is_valid():
        try:
            instance = form.save(commit=False)
            instance.updated_by = request.user
            instance.save()
        except ValidationError as exc:
            form.add_error(None, exc)
        else:
            messages.success(request, gettext("Review saved."))
            return redirect(reverse("management:planning-pdca", args=[pk]) + f"?period={period.pk}")
    return form_response(request, form, gettext("Verify results and record decision"), revision, period.pk)


@login_required
def improvement_create(request, pk, review_pk):
    from work.permissions import task_queryset_for_user

    revision = revision_for_user(request.user, pk)
    ensure_cycle_monitor(request.user, revision.plan.cycle)
    review = get_object_or_404(
        m.PlanningManagementReview, pk=review_pk, action__in=visible_actions(revision, request.user)
    )
    form = ImprovementForm(request.POST or None, instance=m.PlanningImprovement(review=review))
    # The action's own work: tasks it links, or of the projects executing it.
    form.fields["task"].queryset = (
        task_queryset_for_user(request.user)
        .filter(
            Q(planning_action_links__action=review.action)
            | Q(project__planning_action_links__action=review.action)
        )
        .distinct()
    )
    # Every project has a "Main delivery": name the project, the assignee and the status too.
    from work.execution_forms import activity_label

    form.fields["task"].label_from_instance = activity_label
    if request.method == "POST" and form.is_valid():
        try:
            pdca.create_improvement(
                actor=request.user,
                review=review,
                description=form.cleaned_data["description"],
                owner=form.cleaned_data["owner"],
                due_date=form.cleaned_data["due_date"],
                task=form.cleaned_data["task"],
            )
        except ValidationError as exc:
            form.add_error(None, exc)
        else:
            messages.success(request, gettext("Improvement created."))
            return redirect(reverse("management:planning-pdca", args=[pk]) + f"?period={review.period_id}")
    return form_response(request, form, gettext("For correction or improvement"), revision, review.period_id)


@login_required
def improvement_verify(request, pk, improvement_pk):
    revision = revision_for_user(request.user, pk)
    item = get_object_or_404(
        m.PlanningImprovement, pk=improvement_pk, review__action__in=visible_actions(revision, request.user)
    )
    form = VerificationForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        try:
            pdca.verify_improvement(actor=request.user, improvement=item, **form.cleaned_data)
        except ValidationError as exc:
            form.add_error(None, exc)
        else:
            messages.success(request, gettext("Improvement verification recorded."))
            return redirect(
                reverse("management:planning-pdca", args=[pk]) + f"?period={item.review.period_id}"
            )
    return form_response(
        request, form, gettext("Check result of improvement"), revision, item.review.period_id
    )
